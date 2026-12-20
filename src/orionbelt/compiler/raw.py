# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Raw-mode planner: project physical columns without aggregation.

Two strategies:

* Single-fact: all field source objects reachable from one base via directed
  joins → flat ``SELECT [DISTINCT] ... FROM base LEFT JOIN ... WHERE ...``.
* Multi-fact (raw CFL): fields span independent facts → one UNION ALL leg
  per leg-root with NULL-padding for fields not reachable from that leg.
  Outer wrapper: ``SELECT [DISTINCT] * FROM (composite) ORDER BY ... LIMIT ...``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from orionbelt.ast.builder import QueryBuilder
from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    Cast,
    ColumnRef,
    Expr,
    Literal,
    Select,
    UnionAll,
)
from orionbelt.compiler.expr_rewrite import collect_referenced_tables
from orionbelt.compiler.filter_resolution import (
    ambiguous_leg_route,
    leg_filter_tables,
    report_unapplied_query_filter,
    report_unapplied_static_filter,
)
from orionbelt.compiler.filters import static_filter_unreachable_error
from orionbelt.compiler.graph import JoinGraph
from orionbelt.compiler.nested import emit_join_step
from orionbelt.compiler.resolution import (
    ResolutionError,
    ResolvedField,
    ResolvedQuery,
    column_union_integer_type,
    make_column_expr,
    make_raw_field_expr,
)
from orionbelt.compiler.star import CflLegInfo, QueryPlan, _nulls_last
from orionbelt.compiler.union_integers import cast_padded_integers
from orionbelt.models.semantic import DataObject, DataObjectColumn, SemanticModel

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect


class RawPlanner:
    """Plans raw-mode queries: flat projection of physical columns.

    Routes to single-fact or CFL strategy based on ``resolved.requires_cfl``.
    """

    def plan(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None = None,
        dialect: Dialect | None = None,
        union_by_name: bool = False,
    ) -> QueryPlan:
        resolved = _named_by(resolved, dialect)
        if resolved.requires_cfl:
            return self._plan_cfl(
                resolved, model, qualify_table, union_by_name=union_by_name, dialect=dialect
            )
        return self._plan_single_fact(resolved, model, qualify_table, dialect)

    # ------------------------------------------------------------------
    # Single-fact path
    # ------------------------------------------------------------------

    def _plan_single_fact(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None,
        dialect: Dialect | None = None,
    ) -> QueryPlan:
        builder = QueryBuilder()
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)

        def qualify(obj: DataObject) -> str:
            return qualify_table(obj) if qualify_table else obj.qualified_code

        base_object = model.data_objects.get(resolved.base_object)
        if not base_object:
            return QueryPlan(ast=builder.build())

        base_alias = resolved.base_object

        for f in resolved.fields:
            builder.select(
                AliasedExpr(
                    expr=make_raw_field_expr(model, f.object_name, f.column_name, dialect),
                    alias=f.alias,
                )
            )

        if resolved.distinct:
            builder.distinct(True)

        builder.from_(qualify(base_object), alias=base_alias)

        joined = {base_alias}
        for step in resolved.join_steps:
            if step.to_object not in joined:
                new_object = step.to_object
            elif step.from_object not in joined:
                new_object = step.from_object
            else:
                continue
            obj = model.data_objects.get(new_object)
            if not obj:
                continue
            emit_join_step(
                builder=builder,
                step=step,
                new_object=new_object,
                obj=obj,
                graph=graph,
                qualify=qualify,
                dialect=dialect,
                warnings=resolved.warnings,
            )
            joined.add(new_object)

        for wf in resolved.where_filters:
            builder.where(wf.expression)

        for expr, desc, nulls in resolved.order_by_exprs:
            builder.order_by(
                self._remap_order_by(expr, resolved, model),
                desc=desc,
                nulls_last=_nulls_last(nulls),
            )

        if resolved.limit is not None:
            builder.limit(resolved.limit)
        if resolved.offset is not None:
            builder.offset(resolved.offset)

        return QueryPlan(ast=builder.build())

    # ------------------------------------------------------------------
    # Multi-fact (raw CFL) path
    # ------------------------------------------------------------------

    def _plan_cfl(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None,
        *,
        union_by_name: bool = False,
        dialect: Dialect | None = None,
    ) -> QueryPlan:
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)

        def qualify(obj: DataObject) -> str:
            return qualify_table(obj) if qualify_table else obj.qualified_code

        # Field source objects are the candidate set. A "leg root" is one
        # that is not a directed descendant of any other source — i.e. it
        # cannot be reached from another field's source via m:1 joins.
        field_objects = {f.object_name for f in resolved.fields}
        leg_roots = self._identify_leg_roots(field_objects, graph)

        union_legs: list[Select] = []
        leg_infos: list[CflLegInfo] = []

        for root in sorted(leg_roots):
            reachable = graph.descendants_without_unnest(root) | {root}
            leg_required = {f.object_name for f in resolved.fields if f.object_name in reachable}
            leg_required.add(root)
            # The tables of the filter conditions this leg applies only: one it
            # skips joins nothing, or a ``required`` join would drop its rows.
            leg_required |= leg_filter_tables(
                (wf for wf in resolved.where_filters if not wf.static),
                reachable,
                self._collect_table_refs,
            )
            static_only = (
                leg_filter_tables(
                    (wf for wf in resolved.where_filters if wf.static),
                    reachable,
                    self._collect_table_refs,
                )
                - leg_required
            )
            leg_required |= static_only

            leg = self._build_cfl_leg(
                root,
                leg_required,
                static_only,
                resolved,
                model,
                graph,
                qualify,
                union_by_name=union_by_name,
                dialect=dialect,
            )
            union_legs.append(leg)

            vias = resolved.via_constraints or None
            steps = (
                graph.find_join_path({root}, leg_required, via_constraints=vias, after=static_only)
                if len(leg_required) > 1
                else []
            )
            null_strategy = (
                "non-reachable fields omitted (UNION ALL BY NAME fills them)"
                if union_by_name
                else "non-reachable fields NULL-padded"
            )
            leg_infos.append(
                CflLegInfo(
                    measure_source=root,
                    common_root=root,
                    reason=(
                        f'"{root}" is a leg root — fields from this fact + '
                        f"reachable dim objects projected; {null_strategy}"
                    ),
                    measures=[],
                    joins=[f"{s.from_object} → {s.to_object}" for s in steps],
                )
            )

        # Build the composite CTE and the outer wrapper.
        cte_name = "composite_raw_01"
        # An integer field the union would widen beside another leg's NULL is
        # cast alike in every leg.
        union_legs = cast_padded_integers(
            union_legs,
            {
                f.alias: as_integer
                for f in resolved.fields
                if (as_integer := column_union_integer_type(_column_of(model, f), dialect))
                is not None
            },
        )
        union_cte = CTE(name=cte_name, query=UnionAll(queries=union_legs))

        outer = QueryBuilder()
        # Re-emit fields by alias from the CTE
        for f in resolved.fields:
            outer.select(AliasedExpr(expr=ColumnRef(name=f.alias), alias=f.alias))
        if resolved.distinct:
            outer.distinct(True)
        outer.from_(cte_name, alias=cte_name)

        # ORDER BY remapped to alias-only refs (CTE has no table qualifier).
        for expr, desc, nulls in resolved.order_by_exprs:
            outer.order_by(
                self._remap_order_by(expr, resolved, model),
                desc=desc,
                nulls_last=_nulls_last(nulls),
            )

        if resolved.limit is not None:
            outer.limit(resolved.limit)
        if resolved.offset is not None:
            outer.offset(resolved.offset)

        outer_select = outer.build()
        final = Select(
            columns=outer_select.columns,
            from_=outer_select.from_,
            joins=outer_select.joins,
            where=outer_select.where,
            group_by=outer_select.group_by,
            having=outer_select.having,
            order_by=outer_select.order_by,
            limit=outer_select.limit,
            offset=outer_select.offset,
            ctes=[union_cte],
            distinct=outer_select.distinct,
        )
        return QueryPlan(ast=final, cfl_legs=leg_infos)

    # ------------------------------------------------------------------
    # CFL helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _identify_leg_roots(field_objects: set[str], graph: JoinGraph) -> set[str]:
        """Maximal elements under directed reachability.

        A source is a leg root iff no other source can reach it via directed
        m:1 joins. With strict m:1 joins, leg roots are the "deepest fact"
        nodes — they have descendants but no field-set ancestors.
        """
        roots = set(field_objects)
        for src in field_objects:
            for other in field_objects:
                if other != src and src in graph.descendants_without_unnest(other):
                    roots.discard(src)
                    break
        return roots

    def _build_cfl_leg(
        self,
        root: str,
        leg_required: set[str],
        static_only: set[str],
        resolved: ResolvedQuery,
        model: SemanticModel,
        graph: JoinGraph,
        qualify: Callable[[DataObject], str],
        *,
        union_by_name: bool = False,
        dialect: Dialect | None = None,
    ) -> Select:
        """Construct a single UNION ALL leg rooted at *root*.

        When *union_by_name* is True (DuckDB, Snowflake) the leg only emits
        the fields it actually has — the database fills missing columns with
        NULL automatically via ``UNION ALL BY NAME``. Otherwise each leg
        emits a typed ``CAST(NULL AS <type>)`` for non-reachable fields so
        positional UNION ALL line-up is unambiguous.
        """
        builder = QueryBuilder()

        for f in resolved.fields:
            if f.object_name in leg_required:
                builder.select(
                    AliasedExpr(
                        expr=make_raw_field_expr(model, f.object_name, f.column_name, dialect),
                        alias=f.alias,
                    )
                )
            elif not union_by_name:
                builder.select(
                    AliasedExpr(
                        expr=self._null_cast_for_field(f, model),
                        alias=f.alias,
                    )
                )

        # FROM the leg root
        root_obj = model.data_objects.get(root)
        if root_obj is not None:
            builder.from_(qualify(root_obj), alias=root)

        # JOINs to all other required objects in this leg. Track every object
        # that ends up in the leg's FROM/JOIN graph so filter applicability is
        # judged against what's actually available — this includes objects
        # joined solely to satisfy a WHERE filter (e.g. a dim object referenced
        # by a filter but not by any projected field).
        leg_objects: set[str] = {root} | {o for o in leg_required if o in model.data_objects}
        if len(leg_required) > 1:
            ties: dict[str, list[list[str]]] = {}
            steps = graph.find_join_path(
                {root},
                leg_required,
                via_constraints=resolved.via_constraints or None,
                ambiguous=ties,
                after=static_only,
            )
            if ties:
                raise ResolutionError(
                    [ambiguous_leg_route(name, paths, root) for name, paths in sorted(ties.items())]
                )
            for step in steps:
                target = model.data_objects.get(step.reached)
                if target is None:
                    continue
                on_expr = graph.build_join_condition(step)
                builder.join(
                    table=qualify(target),
                    on=on_expr,
                    join_type=step.join_type,
                    alias=step.reached,
                )
                leg_objects.add(step.from_object)
                leg_objects.add(step.to_object)
        # The leg reads its root and every table on its joins, a bridge on the
        # way included, and the result cache is invalidated by them.
        resolved.subquery_objects.update(leg_objects)
        resolved.leg_objects.update(leg_objects)

        # WHERE — apply filters whose referenced objects are in this leg.
        # Filters that touch objects unreachable from this leg are skipped
        # because the columns they reference don't exist here, and the query
        # says so: a query filter with ``FILTER_NOT_APPLIED`` naming the leg's
        # rows, a static one with ``STATIC_FILTER_NOT_APPLIED``. A static
        # filter declared ``enforce: always`` is not skipped: listing this
        # leg's rows without it is what it exists to prevent, so the query is
        # refused.
        for wf in resolved.where_filters:
            missing: set[str] = set()
            # The roles a condition tests too: a leg without the waypoint reads
            # the table in another role.
            for condition, ref_objects in wf.conditions():
                self._collect_table_refs(condition, ref_objects)
                if ref_objects <= leg_objects:
                    builder.where(condition)
                else:
                    missing |= ref_objects - leg_objects
            if not missing:
                continue
            unreachable = ", ".join(sorted(missing))
            # Enforcement first: a query repeating an enforced static filter
            # makes it the query's, and it stays enforced.
            if not wf.enforced and not wf.static:
                report_unapplied_query_filter(
                    resolved.warnings, unreachable, f"the rows of '{root}'"
                )
            elif not wf.enforced:
                report_unapplied_static_filter([], resolved.warnings, None, unreachable)
            else:
                raise ResolutionError(
                    [
                        static_filter_unreachable_error(
                            f"static filter on '{unreachable}'",
                            unreachable,
                            f"the rows of '{root}'",
                        )
                    ]
                )

        return builder.build()

    @staticmethod
    def _null_cast_for_field(field: ResolvedField, model: SemanticModel) -> Expr:
        """Return a typed ``CAST(NULL AS <type>)`` for the column's abstract type.

        Falls back to a bare NULL when the column or its type cannot be
        resolved — keeps codegen working without a hard error.
        """
        obj = model.data_objects.get(field.object_name)
        if obj is None:
            return Literal.null()
        column = obj.columns.get(field.column_name)
        if column is None:
            return Literal.null()
        type_name = column.abstract_type.value
        return Cast(Literal.null(), type_name=type_name)

    @staticmethod
    def _remap_order_by(expr: Expr, resolved: ResolvedQuery, model: SemanticModel) -> Expr:
        """Convert column references to the field alias for the CTE outer query.

        The CFL outer query selects from the composite CTE — original
        ``"DataObject"."COLUMN"`` references (and inlined computed-column
        expressions) are out of scope. Match each field by structural equality
        with its column expression so plain *and* computed columns map back
        to the field alias.

        A query of one object sorts by the alias too: by what the field shows
        (:func:`~orionbelt.compiler.resolution.make_raw_field_expr`), not the
        column read as its clock time, which sorted the hour the clocks go back
        over by its clock time where the model keeps its moments apart; and by
        the column ``SELECT DISTINCT`` returns, which PostgreSQL requires ('ORDER
        BY expressions must appear in select list').
        """
        for f in resolved.fields:
            if expr == make_column_expr(model, f.object_name, f.column_name):
                return ColumnRef(name=f.alias)
        return expr

    @staticmethod
    def _collect_table_refs(expr: Expr, tables: set[str]) -> None:
        """Collect the data object every column reference in *expr* belongs to.

        The complete walk in :mod:`expr_rewrite`, which is what the CFL planner
        asks too. This used to be a hand-rolled ``isinstance`` chain over the
        node types raw-mode filters "can produce", and the whole point of the
        shared walk is that such a list is never right for long: it covered
        neither ``CASE`` nor ``CAST``, and a node it does not name contributes
        no objects at all rather than failing loudly.
        """
        collect_referenced_tables(expr, tables)


__all__ = ["RawPlanner"]


def _column_of(model: SemanticModel, field: ResolvedField) -> DataObjectColumn | None:
    """The column *field* reads, ``None`` where the model has no such column."""
    obj = model.data_objects.get(field.object_name)
    return obj.columns.get(field.column_name) if obj is not None else None


def _named_by(resolved: ResolvedQuery, dialect: Dialect | None) -> ResolvedQuery:
    """*resolved* with each field's column named as *dialect* names it
    (:meth:`~orionbelt.dialect.base.Dialect.raw_field_names`), and the default
    ordering by those columns renamed with it: ``Events__Event`` on BigQuery,
    which takes no dot in any column's name. The SQL names the column so, and
    OBSL returns it under that name. The query's own names, which its
    ``orderBy`` was matched against, stay on *resolved* itself.
    """
    if dialect is None:
        return resolved
    aliases = [f.alias for f in resolved.fields]
    named = dialect.raw_field_names(aliases)
    if named == aliases:
        return resolved
    # An ordering by a field named twice is by its first column.
    names: dict[str, str] = {}
    for alias, name in zip(aliases, named, strict=True):
        names.setdefault(alias, name)

    def renamed(expr: Expr) -> Expr:
        match expr:
            case ColumnRef(name=name, table=None) if name in names:
                return ColumnRef(name=names[name])
        return expr

    return replace(
        resolved,
        fields=[replace(f, alias=name) for f, name in zip(resolved.fields, named, strict=True)],
        order_by_exprs=[(renamed(e), desc, nulls) for e, desc, nulls in resolved.order_by_exprs],
    )
