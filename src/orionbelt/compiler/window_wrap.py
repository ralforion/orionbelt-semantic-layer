# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Wrapper CTE for ``MetricType.WINDOW``: rank, lag, lead, ntile, first/last
value, and moving aggregates (sum, avg, min, max, count) over a row frame.

The wrap mirrors :mod:`orionbelt.compiler.cumulative_wrap`: the planner
output becomes a base CTE, and the outer query applies the window functions
over the already-aggregated rows.

Window metrics never resize the result set — every row gets one ranking,
prior-value, bucket assignment or moving aggregate. They compose naturally
with ``DERIVED`` metrics, so the outer query exposes them by their declared
metric name.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    ColumnRef,
    Expr,
    From,
    Literal,
    OrderByItem,
    Select,
    WindowFrame,
    WindowFunction,
)
from orionbelt.compiler.metric_expansion import (
    expand_metric_expression,
    metric_leaf_components,
)
from orionbelt.compiler.metric_resolution import _GRAIN_RANK
from orionbelt.compiler.outer_order_by import outer_order_by
from orionbelt.compiler.resolution import ResolvedMeasure, ResolvedQuery
from orionbelt.compiler.type_resolver import (
    cast_measure_to_resolved_type,
    resolve_metric_cast_type,
    resolve_metric_data_type,
)
from orionbelt.models.semantic import FRAME_WINDOW_FUNCTIONS, DataType, WindowFunctionKind

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect
    from orionbelt.models.semantic import SemanticModel


_WINDOW_FUNCTION_NAMES: dict[WindowFunctionKind, str] = {
    WindowFunctionKind.RANK: "RANK",
    WindowFunctionKind.DENSE_RANK: "DENSE_RANK",
    WindowFunctionKind.ROW_NUMBER: "ROW_NUMBER",
    WindowFunctionKind.NTILE: "NTILE",
    WindowFunctionKind.LAG: "LAG",
    WindowFunctionKind.LEAD: "LEAD",
    WindowFunctionKind.FIRST_VALUE: "FIRST_VALUE",
    WindowFunctionKind.LAST_VALUE: "LAST_VALUE",
}


def partition_keys(
    dim_names: list[str],
    model: SemanticModel | None,
    dialect: Dialect | None,
    column: Callable[[str], str] | None = None,
) -> list[Expr]:
    """``PARTITION BY`` keys for the dimension aliases *dim_names*.

    A float dimension goes through :meth:`Dialect.float_partition_key`, since
    not every engine partitions by a float. A non-temporal dimension projects
    its column as it is, so the column's ``abstractType`` is the type the
    window sees; a declared ``resultType: float`` counts as well.

    *column* names the column a dimension is read from where that is not its
    own name (a coalesce group's alias, :meth:`ResolvedQuery.dimension_column`),
    each once; its type is still the dimension's.
    """
    keys: list[Expr] = []
    seen: set[str] = set()
    for name in dim_names:
        read = column(name) if column is not None else name
        if read in seen:
            continue
        seen.add(read)
        key: Expr = ColumnRef(name=read)
        if dialect is not None and model is not None and _is_float_dimension(model, name):
            key = dialect.float_partition_key(key)
        keys.append(key)
    return keys


_FRACTIONAL_TYPES = frozenset({DataType.FLOAT, DataType.DECIMAL})


def _is_float_dimension(model: SemanticModel, name: str) -> bool:
    dim = model.dimensions.get(name)
    if dim is None:
        return False
    # ``decimal`` too: it is a declaration, and a column declared one can
    # still be FLOAT64 in BigQuery, which refuses to partition by it.
    if dim.result_type in _FRACTIONAL_TYPES:
        return True
    obj = model.data_objects.get(dim.view)
    column = obj.columns.get(dim.column) if obj is not None else None
    return column is not None and column.abstract_type in _FRACTIONAL_TYPES


# Window functions ordered by time whenever they have a time dimension, and
# those ordered by their measure, by time only without one.
_BY_TIME = frozenset(
    {
        WindowFunctionKind.LAG,
        WindowFunctionKind.LEAD,
        WindowFunctionKind.FIRST_VALUE,
        WindowFunctionKind.LAST_VALUE,
    }
)
_BY_MEASURE = frozenset(
    {
        WindowFunctionKind.RANK,
        WindowFunctionKind.DENSE_RANK,
        WindowFunctionKind.ROW_NUMBER,
        WindowFunctionKind.NTILE,
    }
)


def orders_by_time(measure: ResolvedMeasure) -> bool:
    """Whether the window of metric *measure* is ordered by its time dimension,
    and so by the :func:`axis_dimensions` beside it: a framed window, ``lag``
    and ``lead`` always; ``first_value`` and ``last_value`` with a time
    dimension; a rank, row number or ntile only without a measure to order
    by, as :func:`_build_window_call` orders them."""
    kind = measure.window_function
    if measure.window_time_dimension is None or kind is None:
        return False
    if kind in FRAME_WINDOW_FUNCTIONS or kind in _BY_TIME:
        return True
    return kind in _BY_MEASURE and measure.window_base_measure is None


def axis_dimensions(resolved: ResolvedQuery, time_dim_name: str) -> list[str]:
    """The query's other dimensions on the time dimension's date column,
    coarsest grain first: positions on the time axis that break its ties."""
    time_dim = next((d for d in resolved.dimensions if d.name == time_dim_name), None)
    if time_dim is None:
        return []
    axis = (time_dim.object_name, time_dim.column_name, time_dim.via)
    same = [
        d
        for d in resolved.dimensions
        if d.name != time_dim_name and (d.object_name, d.column_name, d.via) == axis
    ]
    # Coarsest first; a dimension with no grain is the column itself, finest.
    return [d.name for d in sorted(same, key=lambda d: -_GRAIN_RANK[d.grain] if d.grain else 1)]


def group_dimensions(resolved: ResolvedQuery, time_dim_name: str) -> list[str]:
    """The query's dimensions that split the result into groups for a cumulative or
    framed window metric.

    Every selected dimension except the time dimension itself and dimensions
    over the same date column at another grain (``Sales Year`` next to
    ``Sales Month``): those are positions on the time axis, and partitioning
    by them would restart a running total at each year. "Same column" is the
    logical column reached the same way: the physical name is empty for every
    computed column, and one calendar column reached through two join paths
    (``via``) is two time axes.
    """
    time_dim = next((d for d in resolved.dimensions if d.name == time_dim_name), None)
    groups: list[str] = []
    for dim in resolved.dimensions:
        if dim.name == time_dim_name:
            continue
        if time_dim is not None and (dim.object_name, dim.column_name, dim.via) == (
            time_dim.object_name,
            time_dim.column_name,
            time_dim.via,
        ):
            continue
        groups.append(dim.name)
    return groups


def _build_window_call(
    measure: ResolvedMeasure,
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> WindowFunction:
    """Build the window-function AST node for a ``MetricType.WINDOW`` metric.

    Ordered by the time dimension, the window also orders by the query's other
    dimensions on its date column (see :func:`axis_dimensions`): by year and
    month, the months of a year are not ties. A NULL is ordered last, up or
    down, as a cumulative or framed window orders it: engines put it first or
    last on their own (PostgreSQL first descending, MySQL first ascending), so
    a month without revenue ranked first on some and a row without a date was
    the prior period of January on others."""
    assert measure.window_function is not None
    kind = measure.window_function
    if kind in FRAME_WINDOW_FUNCTIONS:
        return _framed_window_call(measure, resolved, model, dialect)
    func_name = _WINDOW_FUNCTION_NAMES[kind]

    base_ref: Expr | None = (
        ColumnRef(name=measure.window_base_measure) if measure.window_base_measure else None
    )
    desc = measure.window_order_direction.lower() == "desc"

    args: list[Expr] = []
    order_by: list[OrderByItem] = []

    def by_time(descending: bool) -> list[OrderByItem]:
        assert measure.window_time_dimension is not None
        names = [
            measure.window_time_dimension,
            *axis_dimensions(resolved, measure.window_time_dimension),
        ]
        return [
            OrderByItem(expr=ColumnRef(name=n), desc=descending, nulls_last=True) for n in names
        ]

    if kind in {WindowFunctionKind.RANK, WindowFunctionKind.DENSE_RANK}:
        # RANK() ordered by the base measure (or the time dimension if no measure)
        if base_ref is not None:
            order_by = [OrderByItem(expr=base_ref, desc=desc, nulls_last=True)]
        elif measure.window_time_dimension:
            order_by = by_time(desc)
    elif kind == WindowFunctionKind.ROW_NUMBER:
        # ROW_NUMBER() — order by the measure if given, otherwise by time dim
        if base_ref is not None:
            order_by = [OrderByItem(expr=base_ref, desc=desc, nulls_last=True)]
        elif measure.window_time_dimension:
            order_by = by_time(desc)
    elif kind == WindowFunctionKind.NTILE:
        assert measure.window_buckets is not None
        args = [Literal.number(measure.window_buckets)]
        if base_ref is not None:
            order_by = [OrderByItem(expr=base_ref, desc=desc, nulls_last=True)]
        elif measure.window_time_dimension:
            order_by = by_time(desc)
    elif kind in {WindowFunctionKind.LAG, WindowFunctionKind.LEAD}:
        assert base_ref is not None
        assert measure.window_offset is not None
        assert measure.window_time_dimension is not None
        args = [base_ref, Literal.number(measure.window_offset)]
        if measure.window_default_value is not None:
            args.append(Literal(value=measure.window_default_value))
        # LAG/LEAD always order ascending by time (semantics: prior/next in time)
        order_by = by_time(False)
    elif kind in {WindowFunctionKind.FIRST_VALUE, WindowFunctionKind.LAST_VALUE}:
        assert base_ref is not None
        args = [base_ref]
        if measure.window_time_dimension:
            order_by = by_time(desc)

    return WindowFunction(
        func_name=func_name,
        args=args,
        partition_by=partition_keys(
            measure.window_partition_by, model, dialect, resolved.dimension_column
        ),
        order_by=order_by,
    )


def _framed_window_call(
    measure: ResolvedMeasure,
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> WindowFunction:
    """A moving aggregate: the base measure over the current row and the
    ``frame.preceding`` rows before it.

    Partitioned and ordered as a cumulative metric's window is
    (``cumulative_wrap._build_cumulative_window``): per group of the query's other
    dimensions and ``partitionBy``, by time ascending and then the query's
    other dimensions on the time's date column, NULLs last, so the frame does
    not depend on the order the rows arrived in. The frame counts the result's
    rows, not calendar periods: a period with no rows is not in the result.
    """
    assert measure.window_function is not None and measure.window_base_measure is not None
    assert measure.window_time_dimension is not None
    assert measure.window_frame_preceding is not None
    time_name = measure.window_time_dimension
    partitions = list(
        dict.fromkeys([*group_dimensions(resolved, time_name), *measure.window_partition_by])
    )
    return WindowFunction(
        func_name=measure.window_function.value.upper(),
        args=[ColumnRef(name=measure.window_base_measure)],
        partition_by=partition_keys(partitions, model, dialect, resolved.dimension_column),
        order_by=[
            OrderByItem(expr=ColumnRef(name=n), nulls_last=True)
            for n in [time_name, *axis_dimensions(resolved, time_name)]
        ],
        frame=WindowFrame(
            mode="ROWS",
            start=f"{measure.window_frame_preceding} PRECEDING",
            end="CURRENT ROW",
        ),
    )


def _apply_metric_cast(
    expr: Expr,
    metric_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Wrap a window expression with the metric's declared dataType cast.

    Same shape as ``cumulative_wrap._apply_metric_cast``: honours an
    explicit ``dataType:`` on the window metric so the projected column
    matches what the model declares (avoids INT/FLOAT confusion when a
    user declares ``dataType: integer`` on a RANK metric).
    """
    if model is None or dialect is None:
        return expr
    metric = model.metrics.get(metric_name)
    if metric is None:
        return expr
    resolved_type = resolve_metric_cast_type(metric, model.settings, dialect, model)
    if resolved_type is None:
        return expr
    return dialect.cast_to_obml_type(expr, resolved_type)


def _apply_measure_cast(
    expr: Expr,
    measure_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Wrap the base aggregate with the base measure's declared dataType cast.

    Mirrors ``cumulative_wrap._apply_measure_cast``: the ``window_base``
    CTE must carry the same precision the base measure declares, so a
    ``LAG`` / ``LEAD`` / ``RANK`` over a ``decimal(18, 2)`` measure
    operates on the cast value rather than the uncast aggregate. No-op
    when either ``model`` or ``dialect`` is missing or the measure has
    no resolvable declared type.
    """
    if model is None or dialect is None:
        return expr
    base_meas = model.effective_measures.get(measure_name)
    if base_meas is None:
        return expr
    return cast_measure_to_resolved_type(expr, base_meas, model.settings, dialect, model)


def _get_alias(expr: Expr) -> str | None:
    if isinstance(expr, AliasedExpr):
        return expr.alias
    return None


def wraps_a_cte(ast: Select) -> bool:
    """Whether *ast* selects from a CTE the pipeline itself built.

    True once any earlier pass — grain dedup, cumulative, totals, PoP — has
    replaced the planner's FROM with its own output. Everything downstream then
    has to reference columns by alias, because the fact tables are no longer in
    scope. The planner's own output never matches: it declares no CTEs, so its
    qualified table name cannot collide with one.
    """
    source = ast.from_.source if ast.from_ is not None else None
    return isinstance(source, str) and any(cte.name == source for cte in ast.ctes)


def _ddm_window_components(
    measure: ResolvedMeasure,
    metric_components: dict[str, ResolvedMeasure],
) -> list[ResolvedMeasure]:
    """Return the window-metric components this derived measure references.

    A "deferred derived metric" (DDM) is a non-window measure whose components
    include at least one window metric — the derived expression cannot be
    computed inside the CTE because the window function lives in the outer
    SELECT.

    Components are followed through nested derived metrics, since those are
    expanded in place: a derived metric over a derived metric over a window
    metric ends up carrying the window call just the same, and missing it left
    the base measure unbound in the projection.
    """
    if measure.is_window or not measure.component_measures:
        return []
    leaves = metric_leaf_components(measure, metric_components)
    # A formula reading a window over a reaggregate metric is computed after
    # the reaggregate pass, every window in it with it (``late_window``).
    if any(comp.window_over_reaggregate for comp in leaves):
        return []
    return [comp for comp in leaves if comp.is_window]


def _base_measure_column(
    col_node: Expr,
    comp: ResolvedMeasure,
    over_cte: bool,
    model: SemanticModel | None,
    dialect: Dialect | None,
    conformed: dict[str, Expr] | None = None,
) -> AliasedExpr:
    """Project a window metric's base measure into ``window_base``.

    Normally the component's aggregate is re-derived from the fact tables. That
    only works while this wrapper still sits directly on the planner's output.
    Any pass that ran first — grain dedup, cumulative, totals, PoP — replaced
    the FROM with its own CTE, where ``SUM("Sales"."amount")`` has nothing to
    bind to (``Referenced table "Sales" not found``).

    The window metric's own column carries that aggregate: the planner projects
    a window metric as its *base measure's* expression, computed at the query
    grain, and each wrapper passes it through by alias. So when the input is a
    CTE the column is re-aliased to the base measure's name rather than rebuilt.

    Only the direct window-metric column can be re-aliased this way. A derived
    metric over a window metric carries the whole derived expression instead, so
    there is no base value to lift out; over a CTE, the pass that built it
    projects that base measure under its own name (see ``wrap_with_window``).
    """
    # An anchored measure's aggregate reads conformed subquery columns, not the
    # foreign fact's own, so re-deriving it here would name a table this CTE
    # joins a GROUP BY subquery in place of.
    rebuilt = (conformed or {}).get(comp.name, comp.expression)
    source = col_node.expr if over_cte and isinstance(col_node, AliasedExpr) else rebuilt
    # The declared dataType cast belongs on whichever form is projected. Taking
    # the column by alias without it silently widened the result — a measure
    # declared decimal(18, 2) came back HUGEINT once a deduplicated measure
    # pulled this path.
    return AliasedExpr(
        expr=_apply_measure_cast(source, comp.name, model, dialect),
        alias=comp.name,
    )


def window_pass_applies(resolved: ResolvedQuery) -> bool:
    """True when :func:`wrap_with_window` will transform the AST.

    The wrap runs when a window metric is selected directly *or* when a
    derived metric in the SELECT transitively references one (a DDM). This
    is the single source of truth for the window pass's ``applies``
    predicate — the wrapper's own guard delegates to it.
    """
    if any(m.is_window and not m.window_over_reaggregate for m in resolved.measures):
        return True
    return any(_ddm_window_components(m, resolved.metric_components) for m in resolved.measures)


def _substitute_for_outer(
    expr: Expr,
    metric_components: dict[str, ResolvedMeasure],
    direct_measure_names: set[str],
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Substitute metric refs for use in the OUTER SELECT post-wrap.

    The DDM's expression carries bare ``ColumnRef(name=<component>)``
    references — at the outer SELECT level we need:

    * Window-metric refs → the inline ``LAG`` / ``RANK`` / etc. call,
      computed against the base measure projected by the CTE.
    * Non-window refs → a bare ``ColumnRef`` to the measure's alias,
      which the CTE projects (the outer SELECT picks it up by name).

    A nested derived metric is expanded in place first, so a window call it
    wraps still reaches the outer SELECT.
    """

    def value_of(comp: ResolvedMeasure) -> Expr:
        if comp.is_window:
            return _apply_metric_cast(
                _build_window_call(comp, resolved, model, dialect), comp.name, model, dialect
            )
        return ColumnRef(name=comp.name)

    return expand_metric_expression(expr, metric_components, value_of)


def wrap_with_window(
    ast: Select,
    resolved: ResolvedQuery,
    *,
    model: SemanticModel | None = None,
    dialect: Dialect | None = None,
) -> Select:
    """Wrap a planner AST with a CTE + outer query for ``MetricType.WINDOW`` metrics.

    Runs after ``cumulative_wrap`` so window metrics can reference cumulative
    or derived metrics declared in the same model (the outer wrap selects
    every measure / metric alias from the base CTE by name).

    Returns ``ast`` unchanged when no window metrics are present and no
    derived metric in the SELECT transitively references one.
    """
    # A window over a reaggregate metric is computed after the reaggregate pass
    # (``late_window``); here its column passes through like any measure's.
    direct_window_measures: list[ResolvedMeasure] = [
        m for m in resolved.measures if m.is_window and not m.window_over_reaggregate
    ]

    # Find derived metrics that *transitively* reference a window metric.
    # Even if no window metric is directly in the SELECT, the wrap must
    # run so the inline LAG / RANK / etc. expression can be assembled at
    # the outer level — without this, the substituted derived expression
    # carries an unbound reference to the window's base measure.
    ddm_window_refs: dict[str, list[ResolvedMeasure]] = {}
    for m in resolved.measures:
        comps = _ddm_window_components(m, resolved.metric_components)
        if comps:
            ddm_window_refs[m.name] = comps

    if not window_pass_applies(resolved):
        return ast

    # Every window metric the wrap needs to expose — direct + transitive.
    effective_window: dict[str, ResolvedMeasure] = {m.name: m for m in direct_window_measures}
    for comps in ddm_window_refs.values():
        for c in comps:
            effective_window.setdefault(c.name, c)

    direct_measure_names = {m.name for m in resolved.measures if not m.component_measures}
    window_names = set(effective_window)
    ddm_names = set(ddm_window_refs)
    # Whether an earlier pass already replaced the FROM with its own CTE, which
    # decides how a window metric's base measure can be projected below.
    over_cte = wraps_a_cte(ast)
    # Base measures that CTE already carries under their own name (grain dedup
    # projects them for a metric over a window metric). Each is passed through
    # once, with its declared cast, rather than rebuilt.
    carried = (
        {
            name
            for w in effective_window.values()
            if (name := w.window_base_measure) is not None
            and name not in direct_measure_names
            and any(_get_alias(c) == name for c in ast.columns)
        }
        if over_cte
        else set()
    )

    # --- Build base CTE columns ---
    base_columns: list[Expr] = []
    for col_node in ast.columns:
        alias = _get_alias(col_node)
        # Direct window-metric column: drop here; the outer SELECT emits
        # the LAG/RANK call; the CTE only carries its BASE measure.
        if alias and alias in window_names and alias not in ddm_names:
            win_metric = effective_window[alias]
            base_name = win_metric.window_base_measure
            if base_name and base_name not in direct_measure_names and base_name not in carried:
                comp = resolved.metric_components.get(base_name)
                if comp:
                    already_in_base = any(_get_alias(c) == base_name for c in base_columns)
                    if not already_in_base:
                        base_columns.append(
                            _base_measure_column(
                                col_node,
                                comp,
                                over_cte,
                                model,
                                dialect,
                                resolved.projected_expressions,
                            )
                        )
        elif alias and alias in ddm_names:
            # DDM: drop the (incorrectly-pre-substituted) column; compute
            # it at the outer level. Make sure each window component's
            # base measure lands in the CTE.
            for comp in ddm_window_refs[alias]:
                base_name = comp.window_base_measure
                if not base_name or base_name in direct_measure_names:
                    continue
                base_comp = resolved.metric_components.get(base_name)
                if base_comp is None:
                    continue
                already_in_base = any(_get_alias(c) == base_name for c in base_columns)
                if already_in_base or base_name in carried:
                    continue
                comp_expr = _apply_measure_cast(
                    resolved.projected_expressions.get(base_comp.name, base_comp.expression),
                    base_comp.name,
                    model,
                    dialect,
                )
                base_columns.append(AliasedExpr(expr=comp_expr, alias=base_comp.name))
        elif alias in carried and isinstance(col_node, AliasedExpr):
            # The declared cast, as a rebuilt base measure gets it: a ranking
            # over decimal(18, 0) ranks the rounded values.
            base_columns.append(
                AliasedExpr(
                    expr=_apply_measure_cast(col_node.expr, alias, model, dialect), alias=alias
                )
            )
        else:
            base_columns.append(col_node)

    base_cte_query = Select(
        columns=base_columns,
        from_=ast.from_,
        joins=ast.joins,
        where=ast.where,
        group_by=ast.group_by,
        having=ast.having,
        order_by=[],
        limit=None,
        offset=None,
        ctes=[],
        grouping=ast.grouping,
    )

    cte_name = "window_base"
    base_cte = CTE(name=cte_name, query=base_cte_query)

    # --- Build outer SELECT ---
    outer_columns: list[Expr] = []

    for column in resolved.dimension_columns:
        outer_columns.append(AliasedExpr(expr=ColumnRef(name=column), alias=column))

    for m in resolved.measures:
        if m.is_window and not m.window_over_reaggregate:
            window_expr: Expr = _build_window_call(m, resolved, model, dialect)
            window_expr = _apply_metric_cast(window_expr, m.name, model, dialect)
            outer_columns.append(AliasedExpr(expr=window_expr, alias=m.name))
        elif m.name in ddm_names:
            # DDM: substitute the parsed metric expression so every
            # window component becomes an inline window-function call
            # and every non-window component becomes a bare ColumnRef
            # to the CTE-projected column. The OUTER SELECT computes
            # the DDM directly; no third CTE layer needed.
            ddm_expr = _substitute_for_outer(
                m.expression,
                resolved.metric_components,
                direct_measure_names,
                resolved,
                model,
                dialect,
            )
            if model is not None and dialect is not None:
                metric = model.metrics.get(m.name)
                if metric is not None:
                    resolved_type = resolve_metric_data_type(metric, model.settings)
                    if resolved_type is not None:
                        ddm_expr = dialect.cast_to_obml_type(ddm_expr, resolved_type)
            outer_columns.append(AliasedExpr(expr=ddm_expr, alias=m.name))
        else:
            outer_columns.append(AliasedExpr(expr=ColumnRef(name=m.name), alias=m.name))

    # --- ORDER BY remapping ---
    order_by = outer_order_by(resolved, model)

    all_ctes = list(ast.ctes) + [base_cte]

    return Select(
        columns=outer_columns,
        from_=From(source=cte_name, alias=cte_name),
        joins=[],
        where=None,
        group_by=[],
        having=None,
        order_by=order_by,
        limit=ast.limit,
        offset=ast.offset,
        ctes=all_ctes,
    )


__all__ = ["wrap_with_window"]
