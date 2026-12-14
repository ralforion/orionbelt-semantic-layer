# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Wrapper CTE for cumulative (running/rolling/grain-to-date) metrics.

Cumulative metrics aggregate already-aggregated measures along a time
dimension. Three core patterns:

| Pattern        | SQL                                                          |
|----------------|--------------------------------------------------------------|
| Running total  | ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW             |
| Rolling window | self-join on ``date_diff(grain, prior, current) <= N - 1``   |
| Grain-to-date  | PARTITION BY TRUNC(grain) + ROWS UNBOUNDED PRECEDING         |

A rolling window counts calendar periods, so it cannot be a ``ROWS`` frame (a
gap would make it reach too far back), and Dremio rejects ``RANGE`` frames with
an offset; see :func:`_rolling_query`.

A query that does not select a metric's time dimension evaluates it *as of*
one period, per group: the value the row for that period would show with the
time dimension selected. See :func:`_as_of_ctes`.

The wrapper follows the same CTE pattern as ``total_wrap.py``:
the planner output becomes a base CTE, and an outer query applies
the cumulative window functions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    From,
    FunctionCall,
    InTimeZone,
    IsNull,
    Join,
    JoinType,
    Literal,
    OrderByItem,
    Select,
    Unnest,
    WallClock,
    WindowFrame,
    WindowFunction,
)
from orionbelt.compiler.count_zero import counts, zero_if_missing
from orionbelt.compiler.outer_order_by import outer_order_by
from orionbelt.compiler.resolution import (
    ResolutionError,
    ResolvedMeasure,
    ResolvedQuery,
    clock_of_utc,
    dimension_value_types,
    has_a_zone,
    keeps_times_apart,
    query_timezone,
)
from orionbelt.compiler.span_window import span_value_ctes
from orionbelt.compiler.time_lookback import lookback_query, null_safe_eq, time_filters
from orionbelt.compiler.type_resolver import (
    cast_measure_to_resolved_type,
    resolve_metric_cast_type,
)
from orionbelt.compiler.window_wrap import (
    axis_dimensions,
    group_dimensions,
    partition_keys,
    wraps_a_cte,
)
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import QueryObject, QuerySelect
from orionbelt.models.semantic import (
    FISCAL_GRAINS,
    CumulativeAggType,
    GrainToDate,
    TimeGrain,
    calendar_unit,
)

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect
    from orionbelt.models.semantic import DataObject, SemanticModel

# Map CumulativeAggType → SQL window function name
_CUMULATIVE_AGG_MAP: dict[CumulativeAggType, str] = {
    CumulativeAggType.SUM: "SUM",
    CumulativeAggType.AVG: "AVG",
    CumulativeAggType.MIN: "MIN",
    CumulativeAggType.MAX: "MAX",
    CumulativeAggType.COUNT: "COUNT",
}

#: Grains whose period can start before the day a date names.
_COARSER_THAN_A_DAY = frozenset(
    {TimeGrain.WEEK, TimeGrain.MONTH, TimeGrain.QUARTER, TimeGrain.YEAR, *FISCAL_GRAINS}
)

# Map GrainToDate → DATE_TRUNC grain string
_GRAIN_TRUNC_MAP: dict[GrainToDate, str] = {
    GrainToDate.YEAR: "year",
    GrainToDate.QUARTER: "quarter",
    GrainToDate.MONTH: "month",
    GrainToDate.WEEK: "week",
    GrainToDate.FISCAL_YEAR: "fiscal_year",
    GrainToDate.FISCAL_QUARTER: "fiscal_quarter",
}


def _ours(m: ResolvedMeasure) -> bool:
    """A cumulative metric this pass computes: one over a reaggregate metric is
    computed after the reaggregate pass (``late_window``), its column passing
    through here like any measure's."""
    return m.is_cumulative and not m.cumulative_over_reaggregate


def _on_the_clock(time: Expr, time_dim_name: str, model: SemanticModel | None) -> Expr:
    """*time*, the time dimension's column, as what its truncation reads: of a
    timestamp with a zone the clock time, so that a month to date reaches across
    the day the clocks change. Where the dimension keeps the two times the clocks
    show twice apart, its column is their UTC time, read in the query's zone."""
    dim = model.dimensions.get(time_dim_name) if model is not None else None
    if model is None or dim is None or not has_a_zone(model, dim.view, dim.column):
        return time
    zone = query_timezone(model)
    if zone is not None and keeps_times_apart(model, dim, dim.time_grain):
        return clock_of_utc(time, zone)
    return WallClock(expr=time)


def _build_cumulative_window(
    measure: ResolvedMeasure,
    time_dim_name: str,
    dialect: Dialect | None = None,
    group_dims: list[str] | None = None,
    model: SemanticModel | None = None,
    axis_dims: list[str] | None = None,
) -> Expr:
    """Build the window function expression for a cumulative metric.

    ``group_dims`` (the query's other dimensions, see :func:`group_dimensions`)
    and ``cumulative_partition_by`` are ``PARTITION BY`` keys, after the
    implicit ``DATE_TRUNC(grain, time)`` partition for grain-to-date. They are
    dimension names: the underlying ``base`` CTE exposes them as bare aliases.
    """
    func_name = _CUMULATIVE_AGG_MAP[measure.cumulative_type]
    base_ref = ColumnRef(name=measure.cumulative_measure or measure.name)
    time_ref = ColumnRef(name=time_dim_name)
    # The time dimension, then the query's other dimensions on the same date
    # column (*axis_dims*): rows of a finer or overlapping bucket of it (a day
    # beside its month, a week split across two months) would otherwise tie in
    # the ``ROWS`` frame, and the running value would depend on the order the
    # rows arrived in.
    # NULLs last, said rather than left to the engine: MySQL, BigQuery and
    # Databricks sort them first, and a running total there added a row
    # without a date to January's.
    order_by = [
        OrderByItem(expr=time_ref, nulls_last=True),
        *(OrderByItem(expr=ColumnRef(name=d), nulls_last=True) for d in axis_dims or []),
    ]
    # The query's other dimensions partition the window, so the metric
    # accumulates per group (per country, per product, ...), then any
    # metric-level ``partitionBy`` keys that the query did not already add.
    partition_names = list(dict.fromkeys([*(group_dims or []), *measure.cumulative_partition_by]))
    extra_partitions = partition_keys(partition_names, model, dialect)

    if measure.cumulative_grain_to_date is not None:
        # Grain-to-date: PARTITION BY <truncated time_dim>, unbounded frame.
        # Use the dialect's typed time-grain node (the same one time-grain
        # dimensions use) so each engine emits valid truncation SQL — a hardcoded
        # DATE_TRUNC() fails on engines without it (MySQL) or with different
        # syntax (BigQuery). Fall back to the literal form only for legacy callers
        # that pass no dialect.
        grain = _GRAIN_TRUNC_MAP[measure.cumulative_grain_to_date]
        partition_expr: Expr
        if dialect is not None:
            partition_expr = dialect.render_time_grain(
                _on_the_clock(time_ref, time_dim_name, model), TimeGrain(grain)
            )
        else:
            partition_expr = FunctionCall(name="DATE_TRUNC", args=[Literal.string(grain), time_ref])
        return WindowFunction(
            func_name=func_name,
            args=[base_ref],
            partition_by=[partition_expr, *extra_partitions],
            order_by=order_by,
            frame=WindowFrame(
                mode="ROWS",
                start="UNBOUNDED PRECEDING",
                end="CURRENT ROW",
            ),
        )

    if measure.cumulative_window is not None:
        # Rolling window over rows: only under ROLLUP / CUBE, where there is
        # no single group to join a calendar window back to. Everywhere else
        # ``_rolling_query`` counts calendar periods instead.
        preceding = measure.cumulative_window - 1
        return WindowFunction(
            func_name=func_name,
            args=[base_ref],
            partition_by=extra_partitions,
            order_by=order_by,
            frame=WindowFrame(
                mode="ROWS",
                start=f"{preceding} PRECEDING",
                end="CURRENT ROW",
            ),
        )

    # Running total (unbounded): ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    return WindowFunction(
        func_name=func_name,
        args=[base_ref],
        partition_by=extra_partitions,
        order_by=order_by,
        frame=WindowFrame(
            mode="ROWS",
            start="UNBOUNDED PRECEDING",
            end="CURRENT ROW",
        ),
    )


def _component_base_column(
    col_node: Expr,
    comp: ResolvedMeasure,
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
    over_cte: bool = False,
) -> AliasedExpr:
    """Project a cumulative metric's base measure into the base CTE.

    Normally that means re-deriving the component's aggregate from the fact
    tables, which is what the planner would have emitted for it.

    That does not survive ``compiler.grain_dedup``. It rewrites the query into
    CTEs, so this wrapper's FROM is the dedup output rather than the fact
    tables, and ``SUM("Sales"."quantity")`` re-projected there fails to bind.
    The metric's own column already holds that aggregate, computed at the query
    grain before the rewrite, so it is re-aliased to the component's name
    instead of rebuilt — the same alias-not-expression rule that lets
    ``total_wrap`` compose.
    """
    # An anchored measure's aggregate reads conformed subquery columns, not the
    # foreign fact's own, so re-deriving it here would name a table this CTE
    # joins a GROUP BY subquery in place of.
    rebuilt = resolved.projected_expressions.get(comp.name, comp.expression)
    # Taking the column by alias is required whenever the input is already a
    # CTE, not only after grain dedup: a CFL composite holds the aggregate too,
    # and neither the fact tables nor an anchored measure's conformed
    # subqueries are in scope out there.
    source = (
        col_node.expr
        if (resolved.dedup_targets or over_cte) and isinstance(col_node, AliasedExpr)
        else rebuilt
    )
    # The declared dataType cast belongs on whichever form is projected. Taking
    # the column by alias without it silently widened the result — a measure
    # declared decimal(18, 2) came back HUGEINT once a deduplicated measure
    # pulled this path.
    return AliasedExpr(
        expr=_apply_measure_cast(source, comp.name, model, dialect),
        alias=comp.name,
    )


def wrap_with_cumulative(
    ast: Select,
    resolved: ResolvedQuery,
    *,
    model: SemanticModel | None = None,
    dialect: Dialect | None = None,
    qualify_table: Callable[[DataObject], str] | None = None,
    query: QueryObject | None = None,
) -> Select:
    """Wrap a planner AST with a CTE + outer query for cumulative metrics.

    If no cumulative metrics are present, returns ``ast`` unchanged.

    ``model`` and ``dialect`` are used to wrap the base measure expression
    (inside ``cumulative_base``) and the outer windowed aggregate with
    ``CAST`` to the declared dataType, mirroring what ``star.py`` and
    ``cfl.py`` already do for non-cumulative measures. Without those
    casts, the cumulative_base CTE carries unwrapped DOUBLE values and
    accumulates float drift through the window — a precision bug that
    silently violates the metric's declared ``dataType``. Both kwargs
    are optional so legacy callers continue to compile (without the
    casts).

    ``qualify_table`` and ``query`` plan the periods a metric evaluated as of
    one period reads, and are required when the query does not select a
    cumulative metric's time dimension.
    """
    if not resolved.has_cumulative:
        return ast

    selected = {d.name for d in resolved.dimensions}
    cumulative_measures: list[ResolvedMeasure] = [
        m for m in resolved.measures if _ours(m) and m.cumulative_time_dimension in selected
    ]
    as_of_measures = [m for m in resolved.measures if _ours(m) and m not in cumulative_measures]

    cte_name = "cumulative_base"
    over_cte = wraps_a_cte(ast)
    # ``_value_ctes`` repoints a metric whose windows read a look-back copy.
    resolved.cumulative_sources.update((m.name, cte_name) for m in cumulative_measures)
    base_cte = CTE(name=cte_name, query=_base_query(ast, resolved, model, dialect, over_cte))
    # A span window re-aggregates the measure's rows (``span_window.py``)
    # rather than windowing the per-period values.
    spans = [m for m in cumulative_measures if m.cumulative_window_span is not None]
    value_ctes = _value_ctes(
        ast,
        resolved,
        [m for m in cumulative_measures if m not in spans],
        model,
        dialect,
        cte_name,
        over_cte,
        joined=bool(as_of_measures or spans),
    )
    if spans:
        if model is None or dialect is None or qualify_table is None or query is None:
            raise ValueError(
                "A windowSpan metric needs the model, dialect, table qualifier and query "
                "to plan the rows its windows read"
            )
        value_ctes += span_value_ctes(
            resolved,
            spans,
            model=model,
            dialect=dialect,
            qualify_table=qualify_table,
            query=query,
            base_name=cte_name,
        )
    if as_of_measures:
        if model is None or dialect is None or qualify_table is None or query is None:
            raise ValueError(
                "A cumulative metric without its time dimension selected needs the "
                "model, dialect, table qualifier and query to plan its periods"
            )
        as_of = _as_of_ctes(query, resolved, as_of_measures, model, dialect, qualify_table)
        resolved.as_of_values.update((m.name, name) for name, _, metrics in as_of for m in metrics)
        value_ctes += as_of
    order_by = outer_order_by(resolved, model)

    if not value_ctes:
        outer_columns: list[Expr] = []
        for dim in resolved.dimensions:
            outer_columns.append(AliasedExpr(expr=ColumnRef(name=dim.name), alias=dim.name))
        for m in resolved.measures:
            if _ours(m):
                window_expr = _window_for(m, resolved, model, dialect)
                window_expr = _apply_metric_cast(window_expr, m.name, model, dialect)
                outer_columns.append(AliasedExpr(expr=window_expr, alias=m.name))
            else:
                outer_columns.append(AliasedExpr(expr=ColumnRef(name=m.name), alias=m.name))
        return Select(
            columns=outer_columns,
            from_=From(source=cte_name, alias=cte_name),
            order_by=order_by,
            limit=ast.limit,
            offset=ast.offset,
            ctes=[*ast.ctes, base_cte],
        )

    # A time filter selects the rows shown; the windows read past it, and a
    # rolling window reads calendar periods rather than rows. Each value CTE
    # carries one row per group with the metric's value, and the rows the
    # query asked for pick theirs up by their dimensions.
    joined_name = "cumulative_joined"
    joined_columns: list[Expr] = [
        AliasedExpr(expr=ColumnRef(table=cte_name, name=d.name), alias=d.name)
        for d in resolved.dimensions
    ]
    window_of = {m.name: name for name, _, metrics in value_ctes for m in metrics}
    for m in resolved.measures:
        table = window_of.get(m.name, cte_name)
        value: Expr = ColumnRef(table=table, name=m.name)
        if table != cte_name and model is not None and dialect is not None and counts(m, model):
            # A count is never NULL: a group with no period in reach (none up
            # to the as-of one, none left in a rolling window) counts 0.
            value = zero_if_missing(value, m, model, dialect)
        joined_columns.append(AliasedExpr(expr=value, alias=m.name))
    # Without dimensions every value CTE is one row, the query's own total.
    key_types = dimension_value_types(model, resolved.dimensions)
    joins: list[Join | Unnest] = [
        Join(
            join_type=JoinType.LEFT if resolved.dimensions else JoinType.CROSS,
            source=name,
            alias=name,
            on=_all_of(
                null_safe_eq(
                    ColumnRef(table=cte_name, name=d.name),
                    ColumnRef(table=name, name=d.name),
                    dialect,
                    key_types.get(d.name),
                )
                for d in resolved.dimensions
            ),
        )
        for name, _, _ in value_ctes
    ]
    joined_cte = CTE(
        name=joined_name,
        query=Select(
            columns=joined_columns,
            from_=From(source=cte_name, alias=cte_name),
            joins=joins,
        ),
    )
    outer: list[Expr] = [
        AliasedExpr(expr=ColumnRef(name=d.name), alias=d.name) for d in resolved.dimensions
    ]
    for m in resolved.measures:
        column: Expr = ColumnRef(name=m.name)
        if _ours(m):
            column = _apply_metric_cast(column, m.name, model, dialect)
        outer.append(AliasedExpr(expr=column, alias=m.name))
    return Select(
        columns=outer,
        from_=From(source=joined_name, alias=joined_name),
        order_by=order_by,
        limit=ast.limit,
        offset=ast.offset,
        ctes=[
            *ast.ctes,
            base_cte,
            *(cte for _, ctes, _ in value_ctes for cte in ctes),
            joined_cte,
        ],
    )


def _base_query(
    ast: Select,
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
    over_cte: bool,
) -> Select:
    """The planner output re-projected for the windows: each cumulative metric
    replaced by its base measure, unordered.

    *over_cte* says whether the query being wrapped reads a CTE an earlier pass
    built, in which case the base measure is taken by alias. It is the wrapped
    query's, passed in rather than read off *ast*: a look-back body has its
    CTEs split off, and read from that it looked like the planner's own output
    and re-derived the aggregate over tables it does not join.
    """
    cumulative_names = {m.name for m in resolved.measures if _ours(m)}
    direct_measure_names = {m.name for m in resolved.measures if not m.component_measures}
    base_columns: list[Expr] = []
    for col_node in ast.columns:
        alias = _get_alias(col_node)
        if alias and alias in cumulative_names:
            # Replace cumulative metric with its base measure component
            cum_metric = next(m for m in resolved.measures if m.name == alias)
            comp_name = cum_metric.cumulative_measure
            if comp_name and comp_name not in direct_measure_names:
                comp = resolved.metric_components.get(comp_name)
                if comp and not any(_get_alias(c) == comp_name for c in base_columns):
                    base_columns.append(
                        _component_base_column(col_node, comp, resolved, model, dialect, over_cte)
                    )
            # If the base measure is already a direct measure, it's already in the columns
        else:
            base_columns.append(col_node)
    return Select(
        columns=base_columns,
        from_=ast.from_,
        joins=ast.joins,
        where=ast.where,
        group_by=ast.group_by,
        having=ast.having,
        grouping=ast.grouping,
    )


def _window_for(
    m: ResolvedMeasure,
    resolved: ResolvedQuery,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    assert m.cumulative_time_dimension is not None
    return _build_cumulative_window(
        m,
        m.cumulative_time_dimension,
        dialect,
        group_dimensions(resolved, m.cumulative_time_dimension),
        model,
        axis_dimensions(resolved, m.cumulative_time_dimension),
    )


def _value_ctes(
    ast: Select,
    resolved: ResolvedQuery,
    cumulative_measures: list[ResolvedMeasure],
    model: SemanticModel | None,
    dialect: Dialect | None,
    base_name: str,
    over_cte: bool,
    *,
    joined: bool = False,
) -> list[tuple[str, list[CTE], list[ResolvedMeasure]]]:
    """The CTEs that compute the cumulative metrics apart from the shown rows.

    Returns ``(value CTE name, CTEs to add, metrics it computes)``. Needed
    when a metric's time dimension is filtered, so the values read past the
    filter, or when a metric is a rolling window, which reads calendar periods
    (:func:`_rolling_query`). Empty otherwise, and when the query rolls up: a
    subtotal row has no single group to look its value up by, so there every
    metric stays a window over the shown rows.

    Metrics are grouped by their set of time filters, and each group reads
    one source: the look-back copy of the query without those filters, or
    ``base_name`` itself. Within a group the running and grain-to-date metrics
    share one window CTE, and the rolling ones one CTE per time dimension and
    partition.

    ``HAVING`` stays in the look-back: it picks groups, not periods, and
    without a time filter the windows read only the groups it keeps.

    *joined* says the shown rows take values from other CTEs anyway (an as-of
    metric's), so every metric gets one here too.
    """
    if ast.grouping is not None:
        return []
    groups: list[tuple[list[Expr], list[ResolvedMeasure]]] = []
    for m in cumulative_measures:
        assert m.cumulative_time_dimension is not None
        predicates = time_filters(resolved, m.cumulative_time_dimension)
        group = next((g for g in groups if g[0] == predicates), None)
        if group is None:
            groups.append((predicates, [m]))
        else:
            group[1].append(m)
    if (
        not joined
        and all(not predicates for predicates, _ in groups)
        and not any(_is_rolling(m) for m in cumulative_measures)
    ):
        return []

    values: list[tuple[str, list[CTE], list[ResolvedMeasure]]] = []
    rolling_count = 0
    for index, (predicates, metrics) in enumerate(groups, 1):
        suffix = "" if index == 1 else f"_{index}"
        ctes: list[CTE] = []
        source = base_name
        lookback = (
            lookback_query(ast, predicates, f"_lookback{suffix}", resolved) if predicates else None
        )
        if lookback is not None:
            added, body = lookback
            source = f"cumulative_lookback{suffix}"
            base = _base_query(body, resolved, model, dialect, over_cte)
            ctes += [*added, CTE(name=source, query=base)]
        resolved.cumulative_sources.update((m.name, source) for m in metrics)

        windowed = [m for m in metrics if not _is_rolling(m)]
        if windowed:
            name = f"cumulative_window{suffix}"
            columns: list[Expr] = [
                AliasedExpr(expr=ColumnRef(name=d.name), alias=d.name) for d in resolved.dimensions
            ]
            columns += [
                AliasedExpr(expr=_window_for(m, resolved, model, dialect), alias=m.name)
                for m in windowed
            ]
            ctes.append(
                CTE(
                    name=name,
                    query=Select(columns=columns, from_=From(source=source, alias=source)),
                )
            )
            values.append((name, ctes, windowed))
            ctes = []

        rolling: dict[tuple[str, tuple[str, ...]], list[ResolvedMeasure]] = {}
        for m in metrics:
            if _is_rolling(m):
                assert m.cumulative_time_dimension is not None
                key = (m.cumulative_time_dimension, tuple(_partition_names(m, resolved)))
                rolling.setdefault(key, []).append(m)
        for (time_dim_name, partitions), same_axis in rolling.items():
            rolling_count += 1
            name = "cumulative_rolling" + ("" if rolling_count == 1 else f"_{rolling_count}")
            query = _rolling_query(
                source,
                same_axis,
                time_dim_name,
                list(partitions),
                resolved,
                dialect,
                dimension_value_types(model, resolved.dimensions),
            )
            ctes.append(CTE(name=name, query=query))
            values.append((name, ctes, same_axis))
            ctes = []
    return values


def _as_of_ctes(
    query: QueryObject,
    resolved: ResolvedQuery,
    metrics: list[ResolvedMeasure],
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
) -> list[tuple[str, list[CTE], list[ResolvedMeasure]]]:
    """Cumulative metrics evaluated as of one period, per group of the query.

    Without its time dimension selected, a metric has no periods in the result
    to accumulate over. It takes the value the row for the *as-of* period would
    show with that dimension selected: its aggregate over the periods that the
    running total, grain-to-date or rolling window reaches back from there,
    per group. A group without data in that range gets NULL, or 0 for a count
    (see :mod:`~orionbelt.compiler.count_zero`).

    The periods are planned as a query in their own right: the query's
    dimensions plus the time dimension, with the base measures and the query's
    filters. As with the time dimension selected, a time filter picks the
    period shown rather than cutting the history, so the values are read from
    the look-back copy without it.

    The as-of period is the one holding the query's ``asOf`` date, or else the
    latest period with data under all the query's filters: filtered to the
    first half of a year, year-to-date is evaluated as of June.
    """
    # Imported here: the pipeline owns the phase order, and importing it at
    # module scope would be a cycle back through ``compiler.passes``.
    from orionbelt.compiler.pipeline import plan_in_own_right

    by_axis: dict[str, list[ResolvedMeasure]] = {}
    for m in metrics:
        assert m.cumulative_time_dimension is not None
        by_axis.setdefault(m.cumulative_time_dimension, []).append(m)
    values: list[tuple[str, list[CTE], list[ResolvedMeasure]]] = []
    for index, (time_dim_name, same_axis) in enumerate(by_axis.items(), 1):
        suffix = "" if index == 1 else f"_{index}"
        periods_query = QueryObject(
            select=QuerySelect(
                dimensions=[*query.select.dimensions, time_dim_name],
                measures=list(dict.fromkeys(m.cumulative_measure or m.name for m in same_axis)),
            ),
            where=list(query.where),
            use_path_names=list(query.use_path_names),
            allow_fan_out=query.allow_fan_out,
            dimensions_exclude=query.dimensions_exclude,
        )
        shown, periods_resolved = plan_in_own_right(periods_query, model, dialect, qualify_table)
        # Another grain of the same date (``Sales Date`` beside a metric over
        # ``Sales Month``) is a position on the time axis, not a group: the
        # periods would split by it, and every row but the as-of period's
        # would come back NULL.
        on_axis = sorted(
            {d.name for d in resolved.dimensions}
            - set(group_dimensions(periods_resolved, time_dim_name))
        )
        if on_axis:
            raise ResolutionError(
                [
                    SemanticError(
                        code="CUMULATIVE_TIME_DIMENSION_NOT_IN_SELECT",
                        message=(
                            f"Cumulative metric(s) {', '.join(repr(m.name) for m in same_axis)} "
                            f"accumulate over '{time_dim_name}', which the query does not "
                            f"select, while it selects {', '.join(repr(n) for n in on_axis)} "
                            f"over the same date column."
                        ),
                        path="select.dimensions",
                        hint=(
                            f"Select '{time_dim_name}' to show the metric per period, or drop "
                            f"{', '.join(repr(n) for n in on_axis)} to evaluate it as of one "
                            f"period."
                        ),
                    )
                ]
            )
        resolved.warnings.extend(w for w in periods_resolved.warnings if w not in resolved.warnings)
        # The periods may read objects the shown rows do not (a calendar the
        # time dimension comes from); the freshness cache keys on them too.
        resolved.subquery_objects.update(
            periods_resolved.required_objects, periods_resolved.subquery_objects
        )
        ctes: list[CTE] = []
        periods_name = f"cumulative_as_of_periods{suffix}"
        shown_name = periods_name
        predicates = time_filters(periods_resolved, time_dim_name)
        lookback = (
            lookback_query(shown, predicates, "_lookback", periods_resolved) if predicates else None
        )
        periods = shown
        if lookback is not None:
            added, body = lookback
            shown_name = f"cumulative_as_of_shown{suffix}"
            ctes.append(CTE(name=shown_name, query=shown))
            periods = replace(body, ctes=[*shown.ctes, *added])
        ctes.append(CTE(name=periods_name, query=periods))

        time_dim = next(d for d in periods_resolved.dimensions if d.name == time_dim_name)
        joins: list[Join | Unnest] = []
        as_of: Expr
        if query.as_of is not None:
            # The period holding the date, truncated as the time dimension is:
            # a week starting in January is January's, also as of February 1.
            # Cast back, as the dimension is: MySQL truncates to a label. A
            # date already starts its day, hour, minute and second.
            as_of = Cast(expr=Literal.string(query.as_of.isoformat()), type_name="date")
            if time_dim.grain in _COARSER_THAN_A_DAY:
                as_of = Cast(
                    expr=dialect.render_time_grain(as_of, time_dim.grain), type_name="date"
                )
            declared = model.dimensions.get(time_dim.dimension)
            zone = query_timezone(model)
            if zone and declared and keeps_times_apart(model, declared, time_dim.grain):
                # The periods are UTC times, which the date's midnight is one of.
                midnight = Cast(expr=as_of, type_name="timestamp", obml_type=True)
                as_of = WallClock(
                    expr=InTimeZone(expr=midnight, zone="UTC", from_zone=zone), zone="UTC"
                )
        else:
            point_name = f"cumulative_as_of_point{suffix}"
            latest = FunctionCall(name="MAX", args=[ColumnRef(name=time_dim_name)])
            ctes.append(
                CTE(
                    name=point_name,
                    query=Select(
                        columns=[AliasedExpr(expr=latest, alias="as_of")],
                        from_=From(source=shown_name, alias=shown_name),
                    ),
                )
            )
            joins.append(Join(join_type=JoinType.CROSS, source=point_name, alias=point_name))
            as_of = ColumnRef(table=point_name, name="as_of")

        period = ColumnRef(table=periods_name, name=time_dim_name)
        # Fiscal periods start whole quarters (years) apart, so the calendar
        # unit of their length counts them exactly.
        unit = calendar_unit(time_dim.grain.value) if time_dim.grain is not None else "day"
        periods_back = FunctionCall(name="date_diff", args=[Literal.string(unit), period, as_of])
        columns: list[Expr] = [
            AliasedExpr(expr=ColumnRef(table=periods_name, name=d.name), alias=d.name)
            for d in resolved.dimensions
        ]
        for m in same_axis:
            value: Expr = ColumnRef(table=periods_name, name=m.cumulative_measure or m.name)
            reaches = _as_of_reach(
                m,
                periods_back,
                _on_the_clock(period, time_dim_name, model),
                _on_the_clock(as_of, time_dim_name, model),
            )
            if reaches is not None:
                value = CaseExpr(when_clauses=[(reaches, value)])
            aggregate: Expr = FunctionCall(
                name=_CUMULATIVE_AGG_MAP[m.cumulative_type], args=[value]
            )
            columns.append(AliasedExpr(expr=aggregate, alias=m.name))
        name = f"cumulative_as_of{suffix}"
        ctes.append(
            CTE(
                name=name,
                query=Select(
                    columns=columns,
                    from_=From(source=periods_name, alias=periods_name),
                    joins=joins,
                    where=BinaryOp(left=periods_back, op=">=", right=Literal.number(0)),
                    group_by=[
                        ColumnRef(table=periods_name, name=d.name) for d in resolved.dimensions
                    ],
                ),
            )
        )
        values.append((name, ctes, same_axis))
    return values


def _as_of_reach(m: ResolvedMeasure, periods_back: Expr, period: Expr, as_of: Expr) -> Expr | None:
    """Whether a period up to the as-of one is in *m*'s range, if not all of them are.

    Grain-to-date reads the periods in the as-of period's year (quarter, ...),
    a rolling window the N periods ending at it, a running total every one.
    """
    if m.cumulative_grain_to_date is not None:
        grain = _GRAIN_TRUNC_MAP[m.cumulative_grain_to_date]
        if grain != calendar_unit(grain):
            # A fiscal year is no calendar year: compare the fiscal periods.
            return BinaryOp(
                left=FunctionCall(name="date_trunc", args=[Literal.string(grain), period]),
                op="=",
                right=FunctionCall(name="date_trunc", args=[Literal.string(grain), as_of]),
            )
        same = FunctionCall(name="date_diff", args=[Literal.string(grain), period, as_of])
        return BinaryOp(left=same, op="=", right=Literal.number(0))
    if m.cumulative_window is not None:
        return BinaryOp(left=periods_back, op="<=", right=Literal.number(m.cumulative_window - 1))
    return None


def _is_rolling(m: ResolvedMeasure) -> bool:
    """A rolling window: ``window: N``, and no grain-to-date taking precedence."""
    return m.cumulative_window is not None and m.cumulative_grain_to_date is None


def _partition_names(m: ResolvedMeasure, resolved: ResolvedQuery) -> list[str]:
    """The dimensions a cumulative metric accumulates within, as in the window."""
    assert m.cumulative_time_dimension is not None
    groups = group_dimensions(resolved, m.cumulative_time_dimension)
    return list(dict.fromkeys([*groups, *m.cumulative_partition_by]))


def _rolling_query(
    source: str,
    metrics: list[ResolvedMeasure],
    time_dim_name: str,
    partitions: list[str],
    resolved: ResolvedQuery,
    dialect: Dialect | None,
    key_types: Mapping[str, str] | None = None,
) -> Select:
    """Rolling windows of *metrics* over *source*, counting calendar periods.

    A window over the rows counted rows: ``window: 3`` over months with a gap
    reached back past the gap, to a month outside the three. Each row here
    instead reads the rows of its own group whose period lies at most N-1
    periods of the time dimension's grain before its own, which a self-join on
    ``date_diff`` states on every engine (Dremio rejects ``RANGE`` frames with
    an offset). A period without data contributes nothing: the aggregate runs
    over the periods in the window that have a row, so ``avg`` is the average
    of those periods.

    The metrics share one join, as wide as the widest window; a narrower one
    takes only the periods its own window reaches. A time dimension without a
    grain counts days. A row without a date has no periods before it: it reads
    its own value, as a ``RANGE`` frame's NULL peers would, rather than leaving
    the join.
    """
    time_dim = next(d for d in resolved.dimensions if d.name == time_dim_name)
    unit = calendar_unit(time_dim.grain.value) if time_dim.grain is not None else "day"
    current, prior = "cumulative_current", "cumulative_prior"
    periods_back = FunctionCall(
        name="date_diff",
        args=[
            Literal.string(unit),
            ColumnRef(table=prior, name=time_dim_name),
            ColumnRef(table=current, name=time_dim_name),
        ],
    )
    undated = IsNull(expr=ColumnRef(table=prior, name=time_dim_name))
    widest = max(m.cumulative_window or 1 for m in metrics)
    within = BinaryOp(
        left=BinaryOp(left=periods_back, op=">=", right=Literal.number(0)),
        op="AND",
        right=BinaryOp(left=periods_back, op="<=", right=Literal.number(widest - 1)),
    )
    both_undated = BinaryOp(
        left=IsNull(expr=ColumnRef(table=current, name=time_dim_name)), op="AND", right=undated
    )
    on = _all_of(
        [
            *(
                null_safe_eq(
                    ColumnRef(table=current, name=p),
                    ColumnRef(table=prior, name=p),
                    dialect,
                    (key_types or {}).get(p),
                )
                for p in partitions
            ),
            BinaryOp(left=within, op="OR", right=both_undated),
        ]
    )
    columns: list[Expr] = [
        AliasedExpr(expr=ColumnRef(table=current, name=d.name), alias=d.name)
        for d in resolved.dimensions
    ]
    for m in metrics:
        span = m.cumulative_window or 1
        value: Expr = ColumnRef(table=prior, name=m.cumulative_measure or m.name)
        if span < widest:
            reaches = BinaryOp(
                left=BinaryOp(left=periods_back, op="<=", right=Literal.number(span - 1)),
                op="OR",
                right=undated,
            )
            value = CaseExpr(when_clauses=[(reaches, value)])
        aggregate = FunctionCall(name=_CUMULATIVE_AGG_MAP[m.cumulative_type], args=[value])
        columns.append(AliasedExpr(expr=aggregate, alias=m.name))
    return Select(
        columns=columns,
        from_=From(source=source, alias=current),
        joins=[Join(join_type=JoinType.INNER, source=source, alias=prior, on=on)],
        group_by=[ColumnRef(table=current, name=d.name) for d in resolved.dimensions],
    )


def _all_of(predicates: Iterable[Expr]) -> Expr | None:
    result: Expr | None = None
    for predicate in predicates:
        result = predicate if result is None else BinaryOp(left=result, op="AND", right=predicate)
    return result


def _apply_measure_cast(
    expr: Expr,
    measure_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Wrap an aggregate expression with the base measure's declared dataType cast.

    Mirrors the cast pattern in ``compiler/star.py`` so the
    ``cumulative_base`` CTE carries the same precision the metric
    declares. No-op if either ``model`` or ``dialect`` is None, or if
    the measure has no resolvable declared type.
    """
    if model is None or dialect is None:
        return expr
    base_meas = model.effective_measures.get(measure_name)
    if base_meas is None:
        return expr
    return cast_measure_to_resolved_type(expr, base_meas, model.settings, dialect, model)


def _apply_metric_cast(
    expr: Expr,
    metric_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Wrap a windowed cumulative expression with the metric's declared dataType cast.

    Same shape as ``_apply_measure_cast`` but resolves the type from the
    cumulative *metric* definition (e.g. ``Cumulative Sales`` declares
    ``decimal(18, 2)``). Without this the outer windowed aggregate
    propagates the underlying input type, which for DOUBLE columns
    introduces last-bit float drift.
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


def _get_alias(expr: Expr) -> str | None:
    """Extract the alias from an AliasedExpr, or None."""
    if isinstance(expr, AliasedExpr):
        return expr.alias
    return None
