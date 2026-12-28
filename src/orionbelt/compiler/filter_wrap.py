# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""CTE isolation for measures with filterContext overrides.

When a measure has ``filterContext``, it needs its own query context (different
WHERE clause).  This module wraps the planner output with:

- A ``main`` CTE for inline measures (no filter context)
- Isolated CTEs for filter-contexted measures (grouped by effective filter set)
- An outer SELECT that JOINs all CTEs together

Strategy selection per the design doc:

| Grain          | Filter context | Result                         |
|----------------|----------------|--------------------------------|
| Same as query  | Different      | CTE + LEFT JOIN on all dims    |
| Subset of dims | Different      | CTE + LEFT JOIN on subset dims |
| Empty (scalar) | Different      | CTE + CROSS JOIN               |
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    BinaryOp,
    ColumnRef,
    Expr,
    From,
    Join,
    JoinType,
    OrderByItem,
    Select,
    Unnest,
)
from orionbelt.compiler.count_zero import counts, zero_if_missing
from orionbelt.compiler.expr_rewrite import map_column_refs, map_nodes
from orionbelt.compiler.filters import (
    build_filter_expr,
    column_holds_numbers,
    dimension_holds_numbers,
)
from orionbelt.compiler.having_hoist import windowed_aliases
from orionbelt.compiler.metric_expansion import metric_leaf_components, metric_over_components
from orionbelt.compiler.period_literals import column_is_date_bearing, dimension_is_date_bearing
from orionbelt.compiler.resolution import (
    ResolutionError,
    ResolvedFilter,
    ResolvedMeasure,
    ResolvedQuery,
    dimension_reference,
    join_key_types,
    make_column_expr,
    make_dimension_expr,
)
from orionbelt.compiler.star import grouped_by_name, grouping_flag_alias
from orionbelt.compiler.time_lookback import null_safe_eq
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import (
    FilterOperator,
    QueryFilter,
    QueryFilterGroup,
    QueryFilterItem,
    QueryObject,
    QuerySelect,
)
from orionbelt.models.semantic import (
    DataObject,
    FilterContext,
    FilterContextMode,
    SemanticModel,
)

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect


#: The CTE holding the plan's own groups, the query's filters and its
#: measures without a filter context; ``total_wrap`` reads its rows.
MAIN_CTE = "main"


def kept_by_context[T](
    fc: FilterContext, filters: list[T], fields_of: Callable[[T], frozenset[str]]
) -> list[T]:
    """The filters a filter context keeps, matched on the fields each one reads."""
    if fc.mode == FilterContextMode.FIXED:
        return []
    kept = list(filters)
    if fc.exclude:
        exclude_set = set(fc.exclude)
        kept = [f for f in kept if not (fields_of(f) & exclude_set)]
    if fc.keep_only:
        keep_set = set(fc.keep_only)
        kept = [f for f in kept if fields_of(f) & keep_set]
    return kept


def _compute_effective_filters(
    fc: FilterContext,
    where_filters: list[ResolvedFilter],
) -> list[ResolvedFilter]:
    """Determine which WHERE filters apply given a filter context override.

    A static filter declared ``enforce: always`` applies whatever the context
    says: a measure's ``FIXED`` scan of every tenant's rows is exactly what
    such a filter exists to prevent.
    """
    kept = {id(f) for f in kept_by_context(fc, where_filters, lambda f: f.referenced_fields)}
    return [f for f in where_filters if f.enforced or id(f) in kept]


def query_item_fields(item: QueryFilterItem) -> frozenset[str]:
    """The fields a query WHERE item reads, as resolution records them: a leaf
    its own field, a group the union of its children's."""
    if isinstance(item, QueryFilterGroup):
        return frozenset().union(*(query_item_fields(child) for child in item.filters))
    return frozenset({item.field})


def _resolve_include_filters(
    fc: FilterContext,
    model: SemanticModel,
) -> list[ResolvedFilter]:
    """Resolve filterContext.include items to physical filter expressions."""
    results: list[ResolvedFilter] = []
    errors: list[SemanticError] = []
    # Route every column reference through ``make_filter_column_expr`` so static
    # / filterContext include items work on computed (``expression:``)
    # columns — without this the empty ``code:`` slot leaks into the SQL
    # and the database errors on the zero-length identifier.
    # A dimension goes through ``make_filter_subject_expr``, so a grained one
    # compares its period here as in ``where``.
    from orionbelt.compiler.resolution import make_filter_column_expr, make_filter_subject_expr

    for incl in fc.include:
        dim = model.dimensions.get(incl.field)
        if dim:
            obj = model.data_objects.get(dim.view)
            if obj and dim.column in obj.columns:
                col_expr: Expr = make_filter_subject_expr(model, dim)
                try:
                    op = FilterOperator(incl.op)
                except ValueError:
                    continue
                qf = QueryFilter(field=incl.field, op=op, value=incl.value)
                filter_expr = build_filter_expr(
                    col_expr,
                    qf,
                    errors,
                    date_bearing=dimension_is_date_bearing(dim),
                    fiscal_start=model.fiscal_start_month,
                    week_start=model.week_start,
                    numeric=dimension_holds_numbers(model, dim),
                )
                if filter_expr:
                    results.append(
                        ResolvedFilter(
                            expression=filter_expr,
                            referenced_fields=frozenset({incl.field}),
                        )
                    )
        elif "." in incl.field:
            parts = incl.field.split(".", 1)
            obj_name, col_name = parts[0].strip(), parts[1].strip()
            obj = model.data_objects.get(obj_name)
            if obj and col_name in obj.columns:
                col_expr = make_filter_column_expr(model, obj_name, col_name)
                try:
                    op = FilterOperator(incl.op)
                except ValueError:
                    continue
                qf = QueryFilter(field=incl.field, op=op, value=incl.value)
                filter_expr = build_filter_expr(
                    col_expr,
                    qf,
                    errors,
                    date_bearing=column_is_date_bearing(model, obj_name, col_name),
                    fiscal_start=model.fiscal_start_month,
                    week_start=model.week_start,
                    numeric=column_holds_numbers(model, obj_name, col_name),
                )
                if filter_expr:
                    results.append(
                        ResolvedFilter(
                            expression=filter_expr,
                            referenced_fields=frozenset({incl.field}),
                        )
                    )
    # An include item that cannot be built is refused, not left out: without
    # it the measure reads rows its filter context excludes.
    if errors:
        raise ResolutionError(errors)
    return results


def _effective_grain_dims(measure: ResolvedMeasure, query_dims: list[str]) -> list[str]:
    """The dimensions a filter-isolated measure's own CTE groups by.

    ``total: true`` is the same claim as ``grain: {mode: FIXED}`` with nothing
    kept - a grand total - but only the grain override reaches
    ``effective_grain``. Read from the query grain instead, the measure came
    back per group, and ``total_wrap`` was never going to correct it: it skips
    filter-contexted measures on the grounds that this wrapper owns them.
    """
    if measure.total:
        return []
    if measure.effective_grain is not None:
        return measure.effective_grain
    return query_dims


def filter_context_key(
    fc: FilterContext,
    effective_grain: list[str],
) -> tuple[str, ...]:
    """Build a hashable key for grouping measures with identical filter context + grain."""
    parts: list[str] = [fc.mode.value]
    parts.append("excl:" + ",".join(sorted(fc.exclude)))
    parts.append("keep:" + ",".join(sorted(fc.keep_only)))
    parts.append("incl:" + ",".join(f"{i.field}:{i.op}:{i.value}" for i in fc.include))
    parts.append("grain:" + ",".join(effective_grain))
    return tuple(parts)


def _get_alias(expr: Expr) -> str | None:
    if isinstance(expr, AliasedExpr):
        return expr.alias
    return None


def _combine_where(filters: list[ResolvedFilter]) -> Expr | None:
    """Combine a list of resolved filters into a single WHERE expression."""
    if not filters:
        return None
    combined: Expr = filters[0].expression
    for f in filters[1:]:
        combined = BinaryOp(left=combined, op="AND", right=f.expression)
    return combined


def _substitute_aliases(expr: Expr, by_alias: dict[str, Expr]) -> Expr:
    """Replace every bare (unqualified) ``ColumnRef`` that names a mapped alias.

    A HAVING predicate references a measure as a table-less ``ColumnRef``
    carrying its name, so this turns one into whichever expression the target
    scope projects under that name.
    """
    return map_column_refs(
        expr, lambda ref: by_alias.get(ref.name, ref) if ref.table is None else ref
    )


def _outer_predicate(
    expr: Expr,
    by_alias: dict[str, Expr],
    dim_map: dict[tuple[str, str | None], str],
    dim_exprs: list[tuple[Expr, str]],
    dim_ref: Callable[[str], Expr],
) -> Expr:
    """A HAVING predicate rewritten for the outer query's scope.

    Measures arrive as bare ``ColumnRef`` placeholders and become whatever the
    projection holds. A *dimension* does not: a predicate grouping one with a
    measure (``Unfiltered Revenue > 10 OR Month = 2``) carries the physical
    column the planner referenced, and out here the table it names is no longer
    in the FROM. It reads by the alias the CTEs projected it under instead -
    matched on that physical reference, or structurally for a computed
    dimension, whose source is an inlined expression rather than a column.
    """

    def rewrite(node: Expr) -> Expr | None:
        for dim_expr, name in dim_exprs:
            if node == dim_expr:
                return dim_ref(name)
        if isinstance(node, ColumnRef):
            if node.table is None:
                return by_alias.get(node.name)
            mapped = dim_map.get((node.name, node.table))
            if mapped is not None:
                return dim_ref(mapped)
        return None

    return map_nodes(expr, rewrite)


def _combine_exprs(exprs: Iterable[Expr]) -> Expr | None:
    """AND a run of predicates together, or ``None`` if there are none."""
    combined: Expr | None = None
    for expr in exprs:
        combined = expr if combined is None else BinaryOp(left=combined, op="AND", right=expr)
    return combined


def _component_expr(measure: ResolvedMeasure, resolved: ResolvedQuery) -> Expr:
    """The aggregate to project for *measure*, in a CTE of this wrapper's own.

    ``projected_expressions`` when the plan rewrote it - an anchored measure
    reads a conformed subquery rather than its own fact - and the resolved
    expression otherwise. Same rule every pass that re-projects an aggregate
    follows; see ``ResolvedQuery.projected_expressions``.
    """
    return resolved.projected_expressions.get(measure.name, measure.expression)


def _measure_source_objects(measure: ResolvedMeasure, model: SemanticModel) -> set[str]:
    model_measure = model.effective_measures.get(measure.name)
    return set(model_measure.source_objects) if model_measure else set()


def _plan_isolated_scan(
    measure_group: list[ResolvedMeasure],
    grain: list[str],
    filters: list[ResolvedFilter],
    query: QueryObject,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    resolved: ResolvedQuery,
) -> Select:
    """Plan a filter-contexted measure's scan as a query in its own right.

    Resolved rather than assembled: the base object, the join path to the grain
    dimensions and the fanout check all have to be derived for *these* measures
    at *this* grain, and the plan they came from was built for different ones.

    The query is resolved carrying the caller's ``where`` items this context
    keeps, so that resolution joins whatever they read, and its resolved
    filters are replaced with the effective set afterwards. The items the
    context drops are not resolved at all: a dropped predicate on an object
    this scan cannot reach is no reason to refuse it.

    It then goes through the phases the pipeline runs between resolving and
    planning, and the wrappers it runs after. Skipping them made this scan the
    one place in the compiler where a measure on the one side of a replicating
    join was summed once per row of the many side, and where a combination the
    single-fact path refuses compiled quietly instead.
    """
    # Named as the query names them: a column's name is no reference for the
    # second of two grains, and names the first at its declared grain.
    references = {d.name: dimension_reference(d) for d in resolved.dimensions}
    context = measure_group[0].filter_context
    assert context is not None
    # Under a rollup or cube the scan rolls up the same dimensions, so each of
    # the query's subtotals has a subtotal of its own to read: grouped by the
    # dimensions alone, a subtotal row met no group, or a NULL member's.
    sub_query = QueryObject(
        select=QuerySelect(
            dimensions=[references.get(g, g) for g in grain],
            measures=[m.name for m in measure_group],
        ),
        where=kept_by_context(context, list(query.where), query_item_fields),
        use_path_names=list(query.use_path_names),
        allow_fan_out=query.allow_fan_out,
        grouping=query.grouping if grain else None,
    )
    # Imported here: the pipeline owns the phase order, and importing it at
    # module scope would be a cycle back through ``compiler.passes``.
    from orionbelt.compiler.pipeline import plan_in_own_right

    def prepare(sub_resolved: ResolvedQuery) -> None:
        # A filter this scan applies inside a conformed subquery stays out of
        # its WHERE, which does not join the conformed fact; the outer plan
        # kept it there only for another leg that reads it natively.
        # A static filter applies where relevant, and this scan's resolution
        # said where: one on another fact, which the outer query's leg for that
        # fact reads, is no table of this scan.
        # Lists, compared by equality: an expression holds lists (an IN's
        # values, an EXISTS body) and cannot be hashed.
        pushed = [wf.expression for kept in sub_resolved.conformed_filters.values() for wf in kept]
        native = [wf.expression for wf in sub_resolved.where_filters]
        sub_resolved.where_filters = [
            f for f in filters if f.expression in native or not (f.static or f.expression in pushed)
        ]
        # Filters applied inside a conformed subquery are WHERE filters all the
        # same: the context drops them as it drops the others. The sub-query
        # was resolved with the model's static filters, which it pushed there.
        sub_resolved.conformed_filters = {
            key: _compute_effective_filters(context, pushed)
            for key, pushed in sub_resolved.conformed_filters.items()
        }
        # The context is this scan's own, not something to apply again inside it.
        sub_resolved.measures = [replace(m, filter_context=None) for m in sub_resolved.measures]

    scan, sub_resolved = plan_in_own_right(sub_query, model, dialect, qualify_table, prepare)
    # The scan is planned in its own right, warnings included - and those are
    # about this query, so they belong to it. Left on the sub-query they went
    # nowhere: the same measure warned of a fan trap when selected plainly and
    # said nothing behind a filterContext.
    resolved.warnings.extend(sub_resolved.warnings)
    return scan


def wrap_with_filter_context(
    ast: Select,
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    query: QueryObject,
) -> Select:
    """Wrap planner AST with CTEs for filter-isolated measures.

    Returns ``ast`` unchanged if no measures have filter context.
    """
    leaf_components = {
        m.name: metric_leaf_components(m, resolved.metric_components) for m in resolved.measures
    }
    # A metric whose formula reads a filter-contexted measure. The planner
    # inlined that component's aggregate into the metric's one column, where the
    # query's WHERE applies to it like any other - so the column is dropped and
    # the formula rebuilt in the outer query over the components' own columns,
    # each read from whichever CTE computed it.
    split_metrics = {
        m.name: m
        for m in resolved.measures
        if m.component_measures
        and any(c.filter_context is not None for c in leaf_components[m.name])
    }

    # Isolated: the filter-contexted measures the query selects, plus the ones
    # it only reads through a metric. Deduplicated by name, since selecting a
    # measure *and* a metric over it must still compute it once.
    isolated: list[ResolvedMeasure] = [m for m in resolved.measures if m.filter_context is not None]
    seen_isolated = {m.name for m in isolated}
    for metric in split_metrics.values():
        for comp in leaf_components[metric.name]:
            if comp.filter_context is not None and comp.name not in seen_isolated:
                seen_isolated.add(comp.name)
                isolated.append(comp)
    if not isolated:
        return ast

    query_dim_names = [d.name for d in resolved.dimensions]

    # Group isolated measures by their filter context + grain key, and by their
    # fact: each group becomes one scan planned over what it reads, and measures
    # on independent facts have no single one to plan against. Sharing a group
    # across facts projected an aggregate over a table the scan's FROM did not
    # have.
    groups: dict[tuple[str, ...], list[ResolvedMeasure]] = {}
    for m in isolated:
        assert m.filter_context is not None
        grain = _effective_grain_dims(m, query_dim_names)
        key = filter_context_key(m.filter_context, grain)
        key = (*key, "fact:" + ",".join(sorted(_measure_source_objects(m, model))))
        groups.setdefault(key, []).append(m)

    inline_measures = [m for m in resolved.measures if m.filter_context is None]
    inline_names = {m.name for m in inline_measures if m.name not in split_metrics}

    # A split metric's other components, when the query beneath already
    # projects them by name: the grain dedup pass does, for the ones it
    # computed in CTEs of its own, which their aggregate could not reach.
    carried = {
        comp.name
        for metric in split_metrics.values()
        for comp in leaf_components[metric.name]
        if comp.filter_context is None
    }

    # --- Build main CTE from planner AST ---
    main_columns: list[Expr] = []
    dim_names = {d.name for d in resolved.dimensions}
    # Under a rollup or cube, each dimension's GROUPING() flag: what tells a
    # subtotal from a NULL member, to the joins below and to the caller.
    flags = (
        [grouping_flag_alias(d.name) for d in resolved.dimensions]
        if resolved.grouping is not None
        else []
    )
    for col_node in ast.columns:
        alias = _get_alias(col_node)
        if alias and alias not in inline_names | dim_names | carried | set(flags):
            continue
        main_columns.append(col_node)

    # A split metric's column is gone, so the components it carried that stay
    # in ``main`` have to be projected in their own right.
    main_aliases = {a for c in main_columns if (a := _get_alias(c)) is not None}
    for metric in split_metrics.values():
        for comp in leaf_components[metric.name]:
            if comp.filter_context is not None or comp.name in main_aliases:
                continue
            main_columns.append(AliasedExpr(expr=_component_expr(comp, resolved), alias=comp.name))
            main_aliases.add(comp.name)

    # A HAVING predicate is evaluated inside the CTE the planner built. For an
    # isolated measure that CTE is ``main``, under the query's filters and over
    # an aggregate that is not the measure's - the predicate read the wrong
    # value and silently kept the wrong groups. Those predicates move to the
    # outer query instead, where every measure is one column of a CTE. The rest
    # stay where the planner put them, expression for expression.
    hoisted = {m.name for m in isolated} | set(split_metrics)
    windowed = windowed_aliases(resolved)
    # A predicate that also names a value a later wrapper windows belongs to
    # neither scope: its window does not exist yet here, and hoisting it would
    # apply it to the pre-window value *and* leave ``PASS_HAVING_WINDOW`` to
    # apply it again over the windowed rows. That pass sees both values, so it
    # is the one place the predicate holds together.
    outer_having = [
        hf
        for hf in resolved.having_filters
        if hf.referenced_fields & hoisted and not hf.referenced_fields & windowed
    ]
    main_having = ast.having
    # After grain dedup the query beneath is its join of CTEs, ungrouped, and
    # it has placed every predicate but this pass's own: rebuilding the rest
    # as a HAVING over it would apply them twice, over columns no longer
    # grouped. Its filter stays as it is.
    if outer_having and not resolved.dedup_targets:
        dimensions = {dim.name for dim in resolved.dimensions}
        planner_exprs = {
            alias: col.expr
            for col in ast.columns
            if isinstance(col, AliasedExpr)
            and (alias := _get_alias(col)) is not None
            and alias not in dimensions
        }
        # A predicate on a measure a *later* wrapper windows stays withheld:
        # the planner left it out deliberately and ``PASS_HAVING_WINDOW``
        # applies it once over the windowed rows. A dimension is named where
        # the engine sees it no other way, as the planner names it.
        deferred = hoisted | windowed
        named = grouped_by_name(resolved, model, dialect)
        main_having = _combine_exprs(
            _substitute_aliases(named(hf.expression), planner_exprs)
            for hf in resolved.having_filters
            if not hf.referenced_fields & deferred
        )

    main_cte_query = Select(
        columns=main_columns,
        from_=ast.from_,
        joins=ast.joins,
        where=ast.where,
        group_by=ast.group_by,
        having=main_having,
        order_by=[],
        limit=None,
        offset=None,
        ctes=[],
        grouping=ast.grouping,
    )
    # With no dimensions and every measure isolated, ``main`` projects nothing
    # and degenerates to ``SELECT *`` - one row per fact row, which the CROSS
    # JOIN below then multiplies the scalar result by. The isolated CTEs are
    # each one row at this grain and stand on their own, so drop it.
    keep_main = bool(main_columns)

    main_cte = CTE(name=MAIN_CTE, query=main_cte_query)

    # --- Build isolated CTEs ---
    all_ctes = list(ast.ctes) + ([main_cte] if keep_main else [])
    isolated_cte_info: list[tuple[str, list[ResolvedMeasure], list[str]]] = []

    for idx, (_key, measure_group) in enumerate(groups.items()):
        representative = measure_group[0]
        assert representative.filter_context is not None
        fc = representative.filter_context
        grain = _effective_grain_dims(representative, query_dim_names)

        effective_where_filters = _compute_effective_filters(fc, resolved.where_filters)
        include_filters = _resolve_include_filters(fc, model)
        all_filters = effective_where_filters + include_filters

        # Build CTE columns: grain dimensions + measures
        cte_columns: list[Expr] = []
        for dim in resolved.dimensions:
            if dim.name in grain:
                col: Expr = make_dimension_expr(model, dim, dialect)
                cte_columns.append(AliasedExpr(expr=col, alias=dim.name))

        for m in measure_group:
            cte_columns.append(AliasedExpr(expr=_component_expr(m, resolved), alias=m.name))

        # GROUP BY
        cte_group_by: list[Expr] = []
        for dim in resolved.dimensions:
            if dim.name in grain:
                gb_col: Expr = make_dimension_expr(model, dim, dialect)
                cte_group_by.append(gb_col)

        cte_name = f"fc_{idx}"
        # Planned as the query it is, rather than assembled from the plan's own
        # FROM with a different WHERE. Borrowing that FROM was right only while
        # the plan was built around the same fact at the same grain, and it
        # skipped every phase between resolving and planning - which is how a
        # measure on the one side of a replicating join came back summed once
        # per row of the many side.
        cte_query = _plan_isolated_scan(
            measure_group, grain, all_filters, query, model, dialect, qualify_table, resolved
        )
        all_ctes.append(CTE(name=cte_name, query=cte_query))
        isolated_cte_info.append((cte_name, measure_group, grain))

    # --- Build outer SELECT ---
    outer_columns: list[Expr] = []
    for dim in resolved.dimensions:
        outer_columns.append(
            AliasedExpr(expr=ColumnRef(name=dim.name, table="main"), alias=dim.name)
        )
    cte_of: dict[str, str] = {
        m.name: cte_name for cte_name, measure_group, _ in isolated_cte_info for m in measure_group
    }
    isolated_measures = {m.name: m for _, group, _ in isolated_cte_info for m in group}
    # Without ``main`` the first isolated CTE anchors the FROM and the rest
    # cross-join onto it, which is what they would have done anyway.
    anchor = "main" if keep_main else isolated_cte_info[0][0]

    def isolated_value(name: str, default_table: str) -> Expr:
        """*name* as the outer query reads it: from its CTE, a count 0 on a
        row that CTE has no group for."""
        table = cte_of.get(name)
        if table is None:
            return ColumnRef(name=name, table=default_table)
        value: Expr = ColumnRef(name=name, table=table)
        measure = isolated_measures[name]
        if table != anchor and counts(measure, model):
            value = zero_if_missing(value, measure, model, dialect)
        return value

    for m in inline_measures:
        if m.name in split_metrics:
            outer_columns.append(
                AliasedExpr(
                    expr=metric_over_components(
                        m,
                        resolved.metric_components,
                        lambda name: isolated_value(name, "main"),
                        model,
                        dialect,
                    ),
                    alias=m.name,
                )
            )
            continue
        outer_columns.append(AliasedExpr(expr=ColumnRef(name=m.name, table="main"), alias=m.name))
    selected_names = {m.name for m in resolved.measures}
    for cte_name, measure_group, _ in isolated_cte_info:
        for m in measure_group:
            # A component the query reads only through a metric is computed in
            # this CTE but is not one of the query's columns - the metric that
            # reads it is.
            if m.name not in selected_names:
                continue
            outer_columns.append(AliasedExpr(expr=isolated_value(m.name, cte_name), alias=m.name))
    # After the measures, as the planner projects them.
    outer_columns += [
        AliasedExpr(expr=ColumnRef(name=flag, table=anchor), alias=flag) for flag in flags
    ]

    # --- JOINs from main to isolated CTEs ---
    outer_joins: list[Join | Unnest] = []
    for cte_name, _, grain in isolated_cte_info:
        if cte_name == anchor:
            continue
        if not grain:
            outer_joins.append(
                Join(
                    join_type=JoinType.CROSS,
                    source=cte_name,
                    alias=cte_name,
                    on=None,
                )
            )
        else:
            # NULL-safe: the row of a NULL member is a group like any other.
            # A subtotal is NULL there too, so it is matched by its flags.
            on_parts: list[Expr] = [
                null_safe_eq(
                    ColumnRef(name=dim_name, table=anchor),
                    ColumnRef(name=dim_name, table=cte_name),
                    dialect,
                    join_key_types(model, resolved.dimensions).get(dim_name),
                )
                for dim_name in grain
            ]
            on_parts += [
                BinaryOp(
                    left=ColumnRef(name=flag, table=anchor),
                    op="=",
                    right=ColumnRef(name=flag, table=cte_name),
                )
                for flag in flags
            ]
            on_expr: Expr = on_parts[0]
            for part in on_parts[1:]:
                on_expr = BinaryOp(left=on_expr, op="AND", right=part)
            outer_joins.append(
                Join(
                    join_type=JoinType.LEFT,
                    source=cte_name,
                    alias=cte_name,
                    on=on_expr,
                )
            )

    # How a dimension reads in the outer query, needed by both the hoisted
    # predicates and the ORDER BY: by the alias the CTEs projected it under,
    # matched either on the physical column the planner referenced or - for a
    # computed dimension, whose source is an inlined expression - structurally.
    dim_map: dict[tuple[str, str | None], str] = {
        (d.source_column, d.object_name): d.name for d in resolved.dimensions
    }
    dim_exprs: list[tuple[Expr, str]] = [
        (make_column_expr(model, d.object_name, d.column_name), d.name) for d in resolved.dimensions
    ]

    # The hoisted predicates, rebuilt over the outer projection. One row per
    # query grain here, so filtering it is exactly what HAVING would have done
    # had the value been available where the planner put the predicate.
    outer_exprs = {
        alias: col.expr
        for col in outer_columns
        if isinstance(col, AliasedExpr) and (alias := _get_alias(col)) is not None
    }
    outer_where = _combine_exprs(
        _outer_predicate(
            hf.expression,
            outer_exprs,
            dim_map,
            dim_exprs,
            lambda name: ColumnRef(name=name, table=anchor),
        )
        for hf in outer_having
    )

    # Recorded for the wrappers that run after this one. Each of them
    # re-projects some measure's aggregate into a CTE of its own, and their CTE
    # selects from what this wrapper built - where the fact tables the resolved
    # expressions name are gone, and every component is one column of ``main``
    # or of an isolated CTE. Without this, a metric mixing a filterContext
    # component with a ``total`` one had the second rebuilt as
    # ``SUM("Sales"."AMOUNT")`` against a FROM that no longer has ``Sales``.
    for cte_name, measure_group, _ in isolated_cte_info:
        for m in measure_group:
            resolved.projected_expressions[m.name] = isolated_value(m.name, cte_name)
    for metric in split_metrics.values():
        for comp in leaf_components[metric.name]:
            if comp.filter_context is None:
                resolved.projected_expressions[comp.name] = ColumnRef(name=comp.name, table=anchor)

    # --- ORDER BY remapping: resolve to CTE aliases ---
    measure_exprs: list[tuple[Expr, str]] = [(m.expression, m.name) for m in resolved.measures]

    def order_ref(name: str) -> Expr:
        """Where to read *name* from in the outer query.

        A rebuilt metric has no CTE column at all - it is assembled in this
        query's own projection - so it orders by its select alias.
        """
        if name in split_metrics:
            return ColumnRef(name=name)
        return isolated_value(name, anchor)

    outer_order_by: list[OrderByItem] = []
    for ob in ast.order_by:
        remapped = _remap_fc_order_expr(
            ob.expr,
            dim_map,
            dim_exprs,
            measure_exprs,
            order_ref,
            lambda name: ColumnRef(name=name, table=anchor),
        )
        outer_order_by.append(OrderByItem(expr=remapped, desc=ob.desc, nulls_last=ob.nulls_last))

    return Select(
        columns=outer_columns,
        from_=From(source=anchor, alias=anchor),
        joins=outer_joins,
        where=outer_where,
        group_by=[],
        having=None,
        order_by=outer_order_by,
        limit=ast.limit,
        offset=ast.offset,
        ctes=all_ctes,
    )


def _remap_fc_order_expr(
    expr: Expr,
    dim_map: dict[tuple[str, str | None], str],
    dim_exprs: list[tuple[Expr, str]],
    measure_exprs: list[tuple[Expr, str]],
    order_ref: Callable[[str], Expr],
    dim_ref: Callable[[str], Expr],
) -> Expr:
    """Remap one ORDER BY expression for the filter-context outer query.

    The planner ordered by the raw expression; here every value is a column of
    one of the CTEs, and *which* CTE depends on the value - a dimension is in
    the anchor, a measure is in whichever CTE computed it. Ordering by the
    measure's aggregate as written would read the wrong scan.
    """
    if isinstance(expr, ColumnRef) and expr.table is None:
        # Already an output alias: kept to it. A derived metric over another
        # (``{[Average Order]}``) has that bare alias as its expression, and
        # matching it would sort by the wrong column.
        if any(expr.name == name for _, name in measure_exprs):
            return order_ref(expr.name)
        if any(expr.name == name for _, name in dim_exprs) or expr.name in dim_map.values():
            return dim_ref(expr.name)
    if isinstance(expr, ColumnRef) and expr.table is not None:
        key = (expr.name, expr.table)
        if key in dim_map:
            return dim_ref(dim_map[key])
        return dim_ref(expr.name)
    # A computed dimension orders by its inlined expression, not by a column
    # reference, so it is matched structurally against the same expression the
    # CTE projected under its alias.
    for dim_expr, name in dim_exprs:
        if expr == dim_expr:
            return dim_ref(name)
    for meas_expr, name in measure_exprs:
        if expr is meas_expr or expr == meas_expr:
            return order_ref(name)
    return expr
