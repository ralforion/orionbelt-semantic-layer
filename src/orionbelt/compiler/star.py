# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Star schema planner: single fact table with dimension joins → AST."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from orionbelt.ast.builder import QueryBuilder
from orionbelt.ast.nodes import (
    AliasedExpr,
    ColumnRef,
    Expr,
    FunctionCall,
    Select,
)
from orionbelt.compiler.anchored import conformed_join_type, plan_conformed_facts
from orionbelt.compiler.expr_rewrite import inline_measure_aliases, map_nodes
from orionbelt.compiler.graph import JoinGraph, JoinStep
from orionbelt.compiler.metric_expansion import exact_components, expand_metric_expression
from orionbelt.compiler.nested import emit_join_step
from orionbelt.compiler.resolution import (
    ResolvedFilter,
    ResolvedMeasure,
    ResolvedQuery,
    apart_period,
    make_dimension_expr,
    make_filter_subject_expr,
)
from orionbelt.compiler.type_resolver import (
    cast_measure_to_resolved_type,
    resolve_metric_data_type,
)
from orionbelt.models.query import NullsPosition
from orionbelt.models.semantic import DataObject, SemanticModel

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect


_GROUPING_FLAG_PREFIX = "_g_"


def _nulls_last(nulls: NullsPosition | None) -> bool | None:
    """Map a QueryOrderBy.nulls value to the AST's ``nulls_last`` flag.

    ``None`` keeps the dialect default; explicit ``FIRST`` / ``LAST``
    forces the corresponding ``NULLS FIRST`` / ``NULLS LAST`` clause.
    """
    if nulls is None:
        return None
    return nulls == NullsPosition.LAST


def grouping_flag_alias(dim_alias: str) -> str:
    """Build the GROUPING() flag column alias for a dimension.

    Per PLAN_with_rollup.md §"Output: GROUPING() flag columns" — convention is
    ``_g_<dim>`` with a stable prefix so callers can filter on detail vs
    subtotal vs grand-total rows.
    """
    return f"{_GROUPING_FLAG_PREFIX}{dim_alias}"


def grouped_by_name(
    resolved: ResolvedQuery, model: SemanticModel, dialect: Dialect | None
) -> Callable[[Expr], Expr]:
    """A ``HAVING`` predicate, with each dimension it compares named by its column
    where the engine sees the grouped value no other way.

    A ``having`` filter on a dimension compares its period or column, written
    again (:func:`~orionbelt.compiler.resolution.make_filter_subject_expr`).
    Some engines do not see that as what they group by
    (:meth:`~orionbelt.dialect.base.Dialect.names_grouped_in_having`); every one
    of them reads the name of a column the query selects. Only a dimension the
    query selects at its own grain, from its own column, is the same value.

    Applied before a measure's aggregate is written into the predicate: an
    aggregate of the same expression (``SUM(ABS(x))`` beside a dimension
    ``ABS(x)``) is no grouped value, and named it would read a column of the
    table of that name.
    """
    named: list[tuple[Expr, Expr]] = []
    for dim in resolved.dimensions:
        declared = model.dimensions.get(dim.dimension)
        if dialect is None or declared is None:
            continue
        if (dim.object_name, dim.column_name, dim.grain) != (
            declared.view,
            declared.column,
            declared.time_grain,
        ):
            continue
        grouped = apart_period(model, declared) or make_filter_subject_expr(model, declared)
        if dialect.names_grouped_in_having(grouped):
            named.append((grouped, ColumnRef(name=dim.name)))

    def name(node: Expr) -> Expr | None:
        return next((column for grouped, column in named if node == grouped), None)

    return lambda predicate: map_nodes(predicate, name) if named else predicate


def _substitute_measure_refs(
    expr: Expr,
    components: dict[str, ResolvedMeasure],
    model: SemanticModel,
    dialect: Dialect | None,
) -> Expr:
    """Inline each of a metric's components into its formula.

    A component that is another *derived* metric is expanded in turn, so
    ``Margin Pct: '{[Margin]} / {[Revenue]}'`` over ``Margin: '{[Revenue]} -
    {[Cost]}'`` resolves down to real aggregates. A cumulative, window, or
    period-over-period component stays a named reference for its own wrapper to
    resolve — see :mod:`orionbelt.compiler.metric_expansion`. A measure is read
    as exactly as its own column, without its cast (:func:`exact_components`).
    """
    return expand_metric_expression(
        expr, components, exact_components(model, dialect, lambda comp: comp.expression)
    )


@dataclass
class CflLegInfo:
    """Information about a single CFL leg for explain output."""

    measure_source: str
    common_root: str
    reason: str
    measures: list[str]
    joins: list[str]
    #: The same joins as ``joins``, as the planner's steps.
    join_steps: list[JoinStep] = field(default_factory=list)


@dataclass
class QueryPlan:
    """A planned query ready for AST construction."""

    ast: Select
    cfl_legs: list[CflLegInfo] = field(default_factory=list)


class StarSchemaPlanner:
    """Plans star-schema queries: single fact base with dimension joins."""

    def plan(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None = None,
        dialect: Dialect | None = None,
        where_filters: list[ResolvedFilter] | None = None,
    ) -> QueryPlan:
        """Plan the star. *where_filters*, where given, are the query's filters
        it applies: those of the one union leg it stands in for."""
        builder = QueryBuilder()
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)

        def qualify(obj: DataObject) -> str:
            return qualify_table(obj) if qualify_table else obj.qualified_code

        base_object = model.data_objects.get(resolved.base_object)
        if not base_object:
            return QueryPlan(ast=builder.build())

        base_alias = resolved.base_object

        # Anchored measures: aggregate each independent fact they read to the
        # key it shares with the anchor, so it joins back many-to-one instead of
        # pairing rows that do not correspond. Planned up front because the
        # measure projection below has to read the conformed columns rather than
        # the foreign fact's own, which this plan is what renames.
        conformed_facts, conformed_exprs = plan_conformed_facts(resolved, model, qualify)
        # Recorded for the wrappers that run after planning: each re-projects a
        # measure's aggregate into its own CTE, and the resolved expression they
        # would otherwise use still names the foreign fact's table.
        resolved.projected_expressions = conformed_exprs

        # SELECT: dimensions (apply time grain truncation if specified)
        grouping_dim_aliases: list[str] = []
        for dim in resolved.dimensions:
            col: Expr = make_dimension_expr(model, dim, dialect)
            builder.select(AliasedExpr(expr=col, alias=dim.name))
            if resolved.grouping is not None:
                grouping_dim_aliases.append(dim.name)

        # SELECT: measures (aggregated) — for metrics, substitute component refs
        settings = model.settings
        measure_exprs: dict[str, Expr] = {}
        # A metric inlines its components' expressions, so a conformed component
        # has to be substituted in its rewritten form - the raw one still names
        # the foreign fact's own table, which the conformed plan does not join.
        metric_components = {
            name: (
                replace(component, expression=conformed_exprs[name])
                if name in conformed_exprs
                else component
            )
            for name, component in resolved.metric_components.items()
        }
        for measure in resolved.measures:
            if measure.component_measures:
                expr: Expr = _substitute_measure_refs(
                    measure.expression, metric_components, model, dialect
                )
                metric = model.metrics.get(measure.name)
                if metric and dialect:
                    resolved_type = resolve_metric_data_type(metric, settings)
                    if resolved_type:
                        expr = dialect.cast_to_obml_type(expr, resolved_type)
                builder.select(AliasedExpr(expr=expr, alias=measure.name))
            else:
                expr = conformed_exprs.get(measure.name, measure.expression)
                model_measure = model.effective_measures.get(measure.name)
                if model_measure and dialect:
                    expr = cast_measure_to_resolved_type(
                        expr, model_measure, settings, dialect, model
                    )
                builder.select(AliasedExpr(expr=expr, alias=measure.name))
            measure_exprs[measure.name] = expr

        # FROM: base fact table
        builder.from_(qualify(base_object), alias=base_alias)

        # Conformed facts join first: one row per shared key, so many-to-one and
        # no fanout onto the anchor's grain.
        for fact in conformed_facts:
            builder.join(
                table=fact.select,
                on=fact.on,
                join_type=conformed_join_type(),
                alias=fact.alias,
            )

        # JOINs: dimension and intermediate tables
        joined = {base_alias}
        for step in resolved.join_steps:
            # Determine which side of the step needs to be joined
            if step.to_object not in joined:
                new_object = step.to_object
            elif step.from_object not in joined:
                new_object = step.from_object
            else:
                continue  # both already joined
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

        # WHERE
        for wf in resolved.where_filters if where_filters is None else where_filters:
            builder.where(wf.expression)

        # GROUP BY (all dimension columns, with time grain if applicable).
        # Stash the per-dim group-by expression by alias so GROUPING() below
        # can reuse the SAME expression — Postgres rejects GROUPING(<alias>)
        # with "column does not exist" and requires the group-key expression.
        group_by_exprs: dict[str, Expr] = {}
        for dim in resolved.dimensions:
            gb_col: Expr = make_dimension_expr(model, dim, dialect)
            builder.group_by(gb_col)
            group_by_exprs[dim.name] = gb_col

        # GROUPING() flag columns + grouping modifier (rollup/cube)
        if resolved.grouping is not None and grouping_dim_aliases:
            builder.grouping(resolved.grouping.value)
            for alias in grouping_dim_aliases:
                gb_arg = group_by_exprs.get(alias) or ColumnRef(name=alias)
                flag_col = FunctionCall(name="GROUPING", args=[gb_arg])
                builder.select(AliasedExpr(expr=flag_col, alias=grouping_flag_alias(alias)))

        # HAVING — expand alias references to actual CAST'd aggregate expressions.
        # A predicate on a measure some later wrapper finishes with a window
        # function is left out entirely: at this level only the pre-window
        # aggregate exists, so evaluating it here filters the wrong value.
        # ``PASS_HAVING_WINDOW`` applies those once, over the windowed rows.
        # Withholding them here rather than stripping them per wrapper is what
        # keeps every wrapper composition correct — each one copies or rebuilds
        # ``ast.having`` differently, and any that kept a stale copy would
        # filter pre-window behind the pass's back.
        from orionbelt.compiler.having_hoist import windowed_aliases

        deferred = windowed_aliases(resolved)
        named = grouped_by_name(resolved, model, dialect)
        for hf in resolved.having_filters:
            if hf.referenced_fields & deferred:
                continue
            builder.having(inline_measure_aliases(named(hf.expression), measure_exprs))

        # ORDER BY: a time-grained dimension is already its alias
        # (:func:`~orionbelt.compiler.filter_resolution.resolve_order_by_field`).
        for expr, desc, nulls in resolved.order_by_exprs:
            builder.order_by(expr, desc=desc, nulls_last=_nulls_last(nulls))

        # LIMIT / OFFSET
        if resolved.limit is not None:
            builder.limit(resolved.limit)
        if resolved.offset is not None:
            builder.offset(resolved.offset)

        return QueryPlan(ast=builder.build())
