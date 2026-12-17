# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Wrapper CTEs for period-over-period (PoP) metrics.

Generates four CTEs using the synthetical date pattern:

| CTE           | Purpose                                                 |
|---------------|---------------------------------------------------------|
| date_range    | The extent of the time dimension over the query's rows  |
| date_spine    | The periods, with spine_date / spine_date_prev          |
| pop_base      | Aggregate measures onto the spine, every period kept    |
| pop_compare   | Self-join pop_base via spine_date_prev for comparison   |

The wrapper follows the same CTE pattern as ``total_wrap.py`` and
``cumulative_wrap.py``: the planner output is restructured into a
date-spine-driven query, and the comparison layer is added on top.

``date_range`` and ``pop_base`` read their rows through one derived table,
:func:`_source_tree_sql`, which is the query's own join tree filtered by the
query's own filters. Building it once is what keeps the two CTEs agreeing about
which rows the query is over, and what lets the spine join a plain column rather
than an expression over tables it has not joined yet.

By the hour, minute or second there is no ``date_range``, and ``date_spine``
holds the periods the rows are in rather than a generated series
(:func:`_build_period_spine_sql`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from textwrap import indent
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    BinaryOp,
    CaseExpr,
    ColumnRef,
    Expr,
    From,
    FunctionCall,
    Literal,
    OffsetShift,
    RawSQL,
    Select,
)
from orionbelt.compiler import condition_order
from orionbelt.compiler.expr_rewrite import collect_column_refs, map_column_refs
from orionbelt.compiler.filters import build_exists_filter_expr
from orionbelt.compiler.grain_dedup import GrainDedupUnsupportedError, dedup_identity
from orionbelt.compiler.graph import JoinStep, joined_beneath, query_route
from orionbelt.compiler.having_hoist import windowed_aliases
from orionbelt.compiler.metric_expansion import expand_metric_expression
from orionbelt.compiler.outer_order_by import outer_order_by
from orionbelt.compiler.resolution import (
    ChildlessLeg,
    ResolutionError,
    ResolvedDimension,
    ResolvedMeasure,
    ResolvedQuery,
    clock_of_utc,
    join_key_type,
    keeps_times_apart,
    make_column_expr,
    make_dimension_expr,
    query_timezone,
    utc_period,
)
from orionbelt.compiler.time_lookback import time_filters
from orionbelt.compiler.type_resolver import (
    apply_exact_integer_avg,
    apply_exact_integer_sum,
    cast_measure_to_resolved_type,
    resolve_metric_cast_type,
    unwrap_default,
)
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import FilterOperator, QueryFilter, Subquery
from orionbelt.models.semantic import (
    FISCAL_GRAINS,
    GRAIN_MONTHS,
    GRAIN_SECONDS,
    SUB_DAY_GRAINS,
    AggregationType,
    DataType,
    PeriodOverPeriodComparison,
    SemanticModel,
    TimeGrain,
    calendar_grain,
    calendar_unit,
    result_type_holds_grain,
)

if TYPE_CHECKING:
    from orionbelt.dialect.base import Dialect
    from orionbelt.models.semantic import DataObject


def _apply_metric_cast(
    expr: Expr,
    metric_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Wrap a PoP projection with the metric's declared dataType cast.

    Same shape as ``cumulative_wrap._apply_metric_cast`` and
    ``window_wrap._apply_metric_cast``. PoP was the only metric wrapper that
    never applied the declared type, so its output scale was whatever each
    engine's decimal division produced.

    The cast governs the *result*; it cannot recover precision the engine
    already discarded mid-division. That is what
    ``Dialect.render_decimal_division_sql`` is for, and why ClickHouse still
    widens its operands before dividing - see the note there.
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
    """Wrap a base aggregate with the measure's declared dataType cast.

    ``pop_base`` rebuilds the aggregation itself rather than reusing the
    planner's projection, so without this it emitted a bare ``SUM(...)`` where
    every other plan emits ``CAST(SUM(...) AS DECIMAL(18, 2))``. A PoP query
    therefore returned a *different type* for the same measure than the same
    query without a PoP metric, and the ``difference`` / ``previousValue``
    comparisons built on top had no declared type to inherit.
    """
    if model is None or dialect is None:
        return expr
    measure = model.effective_measures.get(measure_name)
    if measure is None:
        return expr
    return cast_measure_to_resolved_type(expr, measure, model.settings, dialect, model)


def _apply_base_measure_rewrite(
    expr: Expr,
    metric_name: str,
    model: SemanticModel | None,
    dialect: Dialect | None,
) -> Expr:
    """Make a wrapper metric's base aggregate exact, without casting it.

    A window or cumulative metric's placeholder column holds the *base
    measure's* aggregate, so the exactness rule is the base measure's too. The
    cast is deliberately withheld here - it would truncate the window's input -
    but the rewrite is not, and withholding both is what left an integer AVG
    reaching the window as a raw floating average on the rewrite-only dialects.

    Both rewrites apply. Only the average was applied at first, so a query
    selecting a period-over-period metric *and* a cumulative one over the same
    integer ``SUM`` put a raw ``SUM(qty)`` in ``pop_base`` for the cumulative
    placeholder - the 64-bit accumulator this exists to avoid, reached by
    composing two wrappers rather than by using either alone.
    """
    if model is None or dialect is None:
        return expr
    metric = model.metrics.get(metric_name)
    base_name = getattr(metric, "measure", None) if metric else None
    if not base_name:
        return expr
    base = model.effective_measures.get(base_name)
    if base is None:
        return expr
    expr = apply_exact_integer_avg(expr, base, model.settings, dialect, model)
    return apply_exact_integer_sum(expr, base, dialect)


def _resolve_col_code(model: SemanticModel, obj_name: str, display_name: str) -> str:
    """Resolve a column display name to its physical code."""
    obj = model.data_objects.get(obj_name)
    if obj and display_name in obj.columns:
        return obj.columns[display_name].code
    return display_name


def wrap_with_pop(
    ast: Select,
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
) -> Select:
    """Wrap a planner AST with PoP CTEs if any period-over-period metrics are present.

    If no PoP metrics are present, returns ``ast`` unchanged.
    """
    if not resolved.has_pop:
        return ast

    pop_measures = [m for m in resolved.measures if m.is_pop]
    _reject_multi_fact(resolved, pop_measures)
    _reject_engine_evaluated(resolved, pop_measures, model)

    # PoP metrics in one query may use different comparison offsets (e.g. MoM
    # + YoY), but they share a single date spine, so they must agree on the
    # time dimension and the base grain (the spine's bucket size). Offsets are
    # handled per-metric in ``_build_pop_compare_sql``.
    pop_config = pop_measures[0]
    for other in pop_measures[1:]:
        if (
            other.pop_time_dimension != pop_config.pop_time_dimension
            or other.pop_grain != pop_config.pop_grain
        ):
            raise ResolutionError(
                [
                    SemanticError(
                        code="INVALID_METRIC",
                        message=(
                            "Cannot combine period-over-period metrics computed at "
                            f"different time grains: '{pop_config.name}' compares over "
                            f"{pop_config.pop_time_dimension} ({pop_config.pop_grain}), "
                            f"but '{other.name}' compares over "
                            f"{other.pop_time_dimension} ({other.pop_grain}). Metrics "
                            "that compare across time must share one time dimension and "
                            "grain (only the comparison offset may differ). Keep metrics "
                            "of one grain per query, or query each separately."
                        ),
                        path="metrics",
                        hint=(
                            "Remove one of the conflicting metrics, or run a separate "
                            "query per time grain."
                        ),
                        context={
                            "metricA": pop_config.name,
                            "timeDimensionA": pop_config.pop_time_dimension,
                            "grainA": pop_config.pop_grain,
                            "metricB": other.name,
                            "timeDimensionB": other.pop_time_dimension,
                            "grainB": other.pop_grain,
                        },
                    )
                ]
            )
    if pop_config.pop_time_dimension is None:
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_METRIC",
                    message="PoP metric missing required timeDimension",
                    path="metrics",
                )
            ]
        )
    if pop_config.pop_grain is None:
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_METRIC",
                    message="PoP metric missing required grain",
                    path="metrics",
                )
            ]
        )
    if pop_config.pop_offset_grain is None:
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_METRIC",
                    message="PoP metric missing required offsetGrain",
                    path="metrics",
                )
            ]
        )

    # The comparison buckets its time dimension at its own grain, the column
    # read from the date spine, so a second grain of it has no value to show.
    twice = [
        d.name
        for d in resolved.dimensions
        if d.dimension == pop_config.pop_time_dimension and d.name != d.dimension
    ]
    if twice:
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_METRIC",
                    message=(
                        f"Period-over-period metric '{pop_config.name}' compares over "
                        f"{pop_config.pop_time_dimension} at its own grain "
                        f"({pop_config.pop_grain}), so the query cannot select that "
                        f"dimension at a second grain: {twice}."
                    ),
                    path="select.dimensions",
                    hint=f"Select {pop_config.pop_time_dimension} once.",
                )
            ]
        )

    for m in pop_measures:
        _reject_partial_periods(m)
    _reject_dateless_grain(pop_config, pop_config.pop_grain, model)

    grain = pop_config.pop_grain.value
    time_dim_name = pop_config.pop_time_dimension

    # A time filter picks the periods shown, not the ones compared against: the
    # prior periods come from a look-back, the same date range, spine and
    # aggregation with the time filters left out. Its own spine keeps the empty
    # periods, whose values (a count of 0) a comparison reads like any other.
    time_predicates = time_filters(resolved, time_dim_name)
    variants = [_PopVariant("", "pop_base", "pop_compare", None)]
    if time_predicates:
        variants.append(
            _PopVariant("_lookback", "pop_lookback", "pop_compare_lookback", time_predicates)
        )
    prior = variants[-1]

    # --- CTEs 1-3 per variant: date_range, date_spine, pop_base ---
    variant_ctes: list[CTE] = []
    for variant in variants:
        if pop_config.pop_grain in SUB_DAY_GRAINS:
            spine_sql = _build_period_spine_sql(
                resolved,
                model,
                dialect,
                qualify_table,
                grain,
                time_dim_name,
                pop_config,
                variant.without,
            )
        else:
            # RawSQL: dialect-specific date aggregation/casts the SQL AST does not
            # model. Covered by the PoP drift snapshots. See
            # tests/architecture/test_rawsql_guard.py.
            date_range_sql = _build_date_range_sql(
                resolved, model, dialect, qualify_table, grain, time_dim_name, variant.without
            )
            variant_ctes.append(CTE(name=variant.date_range, query=RawSQL(sql=date_range_sql)))

            # Use scalar subqueries so every dialect can resolve date_range
            # references without needing date_range in their FROM clause
            # (universally compatible). Quote the CTE name so it matches the quoted
            # declaration on case-folding dialects (Snowflake folds a bare
            # ``date_range`` to ``DATE_RANGE``).
            date_range_ref = dialect.quote_identifier(variant.date_range)
            offset, offset_unit = _offset(pop_config)
            spine_sql = dialect.render_date_spine_cte_sql(
                min_date=f"(SELECT min_date FROM {date_range_ref})",
                max_date=f"(SELECT max_date FROM {date_range_ref})",
                # The spine starts at a bucket, so a fiscal one steps by its length.
                grain=calendar_unit(grain),
                offset=offset,
                offset_grain=offset_unit,
            )
        # RawSQL: per-dialect date-spine generator (recursive CTE /
        # generate_series / sequence), or the rows' periods and timestamp
        # arithmetic — not expressible as a typed Select. Covered by PoP drift
        # snapshots and the sub-day PoP tests.
        variant_ctes.append(CTE(name=variant.date_spine, query=RawSQL(sql=spine_sql)))

        # RawSQL: restructured join tree anchored on the date spine with dialect
        # date arithmetic; not the planner's Select shape. Covered by PoP drift
        # snapshots and, for the look-back, the look-back tests.
        base_sql = _build_pop_base_sql(
            resolved, model, dialect, qualify_table, grain, time_dim_name, variant
        )
        variant_ctes.append(CTE(name=variant.base, query=RawSQL(sql=base_sql)))

    # --- CTE 4: pop_compare, each period against its prior one. A cumulative
    # metric in the same query reads past the time filters too, so it gets the
    # look-back's own comparison to run its windows over. ---
    compared = [(variants[0], prior)]
    if time_predicates and resolved.has_cumulative:
        compared.append((prior, prior))
        resolved.lookback_ctes[variants[0].compare] = (time_predicates, prior.compare)
    # RawSQL: dynamic self-joins (one per distinct PoP offset) with inline date
    # arithmetic; not a fixed typed Select. Covered by PoP drift snapshots.
    compare_ctes = [
        CTE(
            name=shown.compare,
            query=RawSQL(
                sql=_build_pop_compare_sql(resolved, model, dialect, pop_measures, shown, against)
            ),
        )
        for shown, against in compared
    ]

    # --- Final SELECT from pop_compare ---
    outer_columns: list[Expr] = []
    for dim in resolved.dimensions:
        outer_columns.append(AliasedExpr(expr=ColumnRef(name=dim.name), alias=dim.name))
    for m in resolved.measures:
        column: Expr = ColumnRef(name=m.name)
        if m.is_pop:
            # The comparison is assembled as raw SQL inside ``pop_compare``, so
            # the metric's declared dataType has to be applied here, over the
            # materialised column. Without it the ratio carries whatever scale
            # the engine's decimal division happens to produce, which differs
            # per engine: for a metric declared ``decimal(18, 4)`` DuckDB
            # returned 0.9931620307032472, BigQuery 0.993162031 and Snowflake
            # 0.99316203, none of them the declared 0.9932. ``cumulative_wrap``
            # and ``window_wrap`` already cast their own projections this way.
            column = _apply_metric_cast(column, m.name, model, dialect)
        outer_columns.append(AliasedExpr(expr=column, alias=m.name))

    # Remap ORDER BY to alias-only refs (dimension/measure names, not physical codes)
    order_by = outer_order_by(resolved, model)

    # Apply HAVING filters here. In a PoP query the measures and PoP metrics are
    # materialised columns in ``pop_compare``, so a HAVING predicate on them
    # becomes a plain WHERE over that CTE (the metric is already computed, so the
    # filter references it by alias). The star planner applies these at GROUP BY
    # level, which the PoP rewrite bypasses entirely — without this they were
    # silently dropped, returning unfiltered rows.
    # Two independent rules apply to the predicates this wrapper emits, and
    # they do not overlap: ``windowed_aliases`` never contains a PoP metric.
    #
    # 1. A predicate on a *windowed* alias belongs to ``PASS_HAVING_WINDOW``,
    #    which applies it after the wrapper nesting this one has run.
    # 2. A PoP metric's declared dataType governs its value, so the filter has
    #    to see the same value the projection returns. Both live in this one
    #    SELECT, and WHERE is evaluated before the select list, so a bare alias
    #    reference would read ``pop_compare``'s *uncast* column: with a metric
    #    declared decimal(18, 4), `> 0.99318` dropped a row whose returned
    #    value is 0.9932, because the underlying ratio is 0.9931620307.
    deferred = windowed_aliases(resolved)
    pop_metrics = {m.name for m in resolved.measures if m.is_pop}

    def _typed(ref: ColumnRef) -> Expr:
        if ref.table is None and ref.name in pop_metrics:
            return _apply_metric_cast(ref, ref.name, model, dialect)
        return ref

    outer_where: Expr | None = None
    for hf in resolved.having_filters:
        if hf.referenced_fields & deferred:
            continue
        predicate = map_column_refs(hf.expression, _typed)
        outer_where = (
            predicate
            if outer_where is None
            else BinaryOp(left=outer_where, op="AND", right=predicate)
        )

    all_ctes = [*ast.ctes, *variant_ctes, *compare_ctes]

    return Select(
        columns=outer_columns,
        from_=From(source="pop_compare", alias="pop_compare"),
        joins=[],
        where=outer_where,
        group_by=[],
        having=None,
        order_by=order_by,
        limit=ast.limit,
        offset=ast.offset,
        ctes=all_ctes,
    )


#: The units an offset is counted in, coarsest first. A fiscal unit is as long
#: as its calendar one.
_UNITS = tuple(grain for grain in TimeGrain if grain not in FISCAL_GRAINS)


def _whole_periods(grain: TimeGrain, unit: TimeGrain, offset: int) -> bool:
    """Whether *offset* *unit*s from the start of a *grain* is the start of one.

    Two grains of a fixed length (a week and shorter) are compared in seconds,
    two of a month and longer in months: the offset is whole when it is a
    multiple of the period. A fiscal quarter starts every three months wherever
    its year starts, so it is counted as a quarter.

    Months are no fixed number of days, so an offset in days, weeks or less is
    never whole months. An offset in months keeps the time of day, so it is
    whole for a day and shorter, but not the weekday, so it is not for a week.
    """
    period, step = calendar_grain(grain), calendar_grain(unit)
    for lengths in (GRAIN_SECONDS, GRAIN_MONTHS):
        if period in lengths and step in lengths:
            return offset * lengths[step] % lengths[period] == 0
    return step in GRAIN_MONTHS and period is not TimeGrain.WEEK


def _whole_offsets(grain: TimeGrain) -> str:
    """The hint naming the offsets that are a whole number of *grain*s.

    The units any offset in which is whole, then the multiple of each shorter
    unit of the grain's own kind that is: 7 days for a week, 3 months for a
    quarter. Hours and less are named only for a grain shorter than a day.
    """
    period = calendar_grain(grain)
    lengths = GRAIN_SECONDS if period in GRAIN_SECONDS else GRAIN_MONTHS
    every = [f"{unit.value}s" for unit in reversed(_UNITS) if _whole_periods(grain, unit, 1)]
    multiples = [
        f"{lengths[period] // lengths[unit]} {unit.value}s"
        for unit in _UNITS
        if unit in lengths
        and lengths[unit] < lengths[period]
        and (unit not in SUB_DAY_GRAINS or period in SUB_DAY_GRAINS)
    ]
    *rest, last = every
    hint = f"Use any offset in {', '.join(rest)} or {last}" if rest else f"Use any offset in {last}"
    return hint + (f", or a multiple of {' or of '.join(multiples)}." if multiples else ".")


def _reject_partial_periods(measure: ResolvedMeasure) -> None:
    """Refuse an offset that is not a whole number of periods.

    The offset moves the start of each period to the start of the one it is
    compared with. Where it lands between two, no period starts there, and the
    comparison reads the prior value as empty without an error: 90 minutes
    before an hour, 10 days before a month, a month before a week. What whole
    means between days and months is :func:`_whole_periods`.
    """
    grain, unit = measure.pop_grain, measure.pop_offset_grain
    if grain is None or unit is None or _whole_periods(grain, unit, measure.pop_offset):
        return
    raise ResolutionError(
        [
            SemanticError(
                code="INVALID_METRIC",
                message=(
                    f"Period-over-period metric '{measure.name}' compares each "
                    f"{grain.value} with the one {abs(measure.pop_offset)} {unit.value}(s) "
                    f"away, which is not a whole number of {grain.value}s: the prior value "
                    f"would be empty wherever no {grain.value} starts there."
                ),
                path="metrics",
                hint=_whole_offsets(grain),
                context={
                    "metric": measure.name,
                    "grain": grain.value,
                    "offset": measure.pop_offset,
                    "offsetGrain": unit.value,
                },
            )
        ]
    )


def _reject_dateless_grain(
    measure: ResolvedMeasure, grain: TimeGrain, model: SemanticModel
) -> None:
    """Refuse hours, minutes or seconds of a time dimension that holds none.

    A ``date`` column has no time of day: not every engine truncates one to an
    hour, and where one does, each day is its midnight. A dimension declared
    ``resultType: date`` would answer a timestamp under that label, which is
    the rule its own ``timeGrain`` is held to.
    """
    if grain not in SUB_DAY_GRAINS:
        return
    name = measure.pop_time_dimension or ""
    dim = model.dimensions[name]
    column = model.data_objects[dim.view].columns.get(dim.column) if dim.view else None
    if column is not None and column.abstract_type is DataType.DATE:
        code = "INVALID_METRIC"
        why = f"column '{dim.view}.{dim.column}' is a date, which has no time of day."
        hint = "Compare over a timestamp column, or by the day."
    elif not result_type_holds_grain(grain, dim.result_type):
        code = "RESULT_TYPE_LOSES_GRAIN"
        why = f"it declares resultType '{dim.result_type.value}', which cannot hold it."
        hint = "Declare the dimension's resultType as timestamp, or compare by the day."
    else:
        return
    raise ResolutionError(
        [
            SemanticError(
                code=code,
                message=(
                    f"Period-over-period metric '{measure.name}' compares over the "
                    f"{grain.value}s of dimension '{name}', but {why}"
                ),
                path="metrics",
                hint=hint,
                context={"metric": measure.name, "grain": grain.value, "timeDimension": name},
            )
        ]
    )


def _offset(measure: ResolvedMeasure) -> tuple[int, str]:
    """How far *measure*'s prior period is: a count, and the unit it counts.

    An offset in hours between days (24 hours, 168) is counted in days, which
    is what it is a whole number of: adding hours to a ``DATE`` is not an
    operation every engine has.
    """
    unit = measure.pop_offset_grain or TimeGrain.MONTH
    if unit in SUB_DAY_GRAINS and measure.pop_grain not in SUB_DAY_GRAINS:
        seconds = measure.pop_offset * GRAIN_SECONDS[unit]
        return seconds // GRAIN_SECONDS[TimeGrain.DAY], TimeGrain.DAY.value
    return measure.pop_offset, calendar_unit(unit.value)


def _prior_period_sql(
    period: ColumnRef, measure: ResolvedMeasure, dialect: Dialect, model: SemanticModel
) -> str:
    """The period *measure* compares the one in the column *period* with."""
    count, unit = _offset(measure)
    zone = _apart_zone(model, measure)
    if zone is not None and unit not in _SUB_DAY_UNITS:
        return dialect.compile_expr(_same_clock_time(period, unit, count, zone))
    period_sql = dialect.compile_expr(period)
    if measure.pop_grain in SUB_DAY_GRAINS:
        return dialect.timestamp_add_sql(period_sql, unit, count)
    return dialect.date_add_sql(period_sql, unit, count)


_SUB_DAY_UNITS = frozenset(grain.value for grain in SUB_DAY_GRAINS)


def _apart_zone(model: SemanticModel, measure: ResolvedMeasure) -> str | None:
    """The query's zone, where *measure*'s periods keep the two times the clocks
    show twice apart: they are UTC times then (:func:`_bucket_sql`)."""
    dim = model.dimensions.get(measure.pop_time_dimension or "")
    zone = query_timezone(model)
    grain = measure.pop_grain
    if dim is None or zone is None or grain is None or not keeps_times_apart(model, dim, grain):
        return None
    return zone


def _same_clock_time(period: Expr, unit: str, count: int, zone: str) -> Expr:
    """The UTC time of the period *count* *unit* (a day or longer) from *period*,
    a UTC time: the same clock time in *zone*, as a calendar steps, at the offset
    *period* has where that clock time has it, else at its other one.

    Moved by the offset of *period*, the clock time is the right one unless the
    zone changed its offset in between; moved by the offset that has then, it
    is. A clock time the clocks skip on that day is none, and so no prior
    period: as where the rows are grouped by the clock time. The hour the clocks
    go back over a week later compares with the one at the same offset.
    """
    shown = clock_of_utc(period, zone)
    target = FunctionCall(
        name="date_add", args=[Literal.string(unit), Literal.number(count), shown]
    )
    first = OffsetShift(value=target, utc=period, clock=shown)
    second = OffsetShift(value=target, utc=first, clock=clock_of_utc(first, zone))
    return CaseExpr(
        when_clauses=[
            (BinaryOp(left=clock_of_utc(first, zone), op="=", right=target), first),
            (BinaryOp(left=clock_of_utc(second, zone), op="=", right=target), second),
        ]
    )


def _reject_multi_fact(resolved: ResolvedQuery, pop_measures: list[ResolvedMeasure]) -> None:
    """Refuse a period-over-period metric in a query the CFL planner unioned.

    This wrapper does not read the plan it wraps: it rebuilds a FROM of its own
    from ``resolved.join_steps``, around a date spine, and that shape holds one
    join tree. Given two independent facts it applied *every* leg's joins to
    *every* leg and emitted `LEFT JOIN "calendar" ON "Returns"."returned_on" =
    "Calendar"."day"` inside a leg selecting from ``sales``, leaving the
    composite CTE the planner had already built declared and never referenced.
    The database rejected it by naming a data object from the model, so it read
    as a modelling defect (#366).

    ``composite_cte`` rather than ``requires_cfl``, because the CFL planner
    delegates back to the star planner whenever the measures turn out to reach a
    single leg: what makes this unbuildable is a union that was actually
    produced, not one that was asked for.

    Supporting the shape means the spine joining a source that is itself a
    ``UNION ALL`` with NULL padding per leg. That is real work, and this is the
    other two multi-fact-plus-wrapper combinations' answer already: ``passes.py``
    declares grain dedup incompatible with this pass, and totals declares itself
    incompatible with it. Multi-fact CFL was the one that was neither supported
    nor refused.
    """
    if resolved.composite_cte is None:
        return
    facts = ", ".join(f"'{name}'" for name in resolved.fact_tables)
    metric = pop_measures[0].name if pop_measures else "period-over-period"
    raise ResolutionError(
        [
            SemanticError(
                code="INVALID_METRIC",
                message=(
                    f"Period-over-period metric '{metric}' cannot be combined with "
                    f"measures from independent facts ({facts}) in one query. The "
                    "comparison is built around a date spine over a single join "
                    "tree, and those measures are stacked into a UNION ALL that "
                    "has no such tree."
                ),
                path="metrics",
                hint=(
                    "Query the period-over-period metric with measures from its own "
                    "fact, and the other facts' measures separately."
                ),
                context={
                    "metric": metric,
                    "factTables": list(resolved.fact_tables),
                    "compositeCte": resolved.composite_cte,
                },
            )
        ]
    )


def _reject_engine_evaluated(
    resolved: ResolvedQuery, pop_measures: list[ResolvedMeasure], model: SemanticModel
) -> None:
    """Refuse period-over-period metrics in a query with a measure the engine evaluates.

    ``pop_base`` aggregates every measure of the query, the compared ones and
    those selected beside them, over the rows of a derived table, which
    :func:`_source_tree_sql` selects around the date spine. ``MEASURE()``
    evaluates a metric view's measure over the view itself, so over that table
    the engine has no measure to evaluate.
    """
    names = [m.name for m in resolved.measures]
    names += list(resolved.metric_components)
    names += [m.pop_base_measure for m in pop_measures if m.pop_base_measure]
    for name in dict.fromkeys(names):
        measure = model.effective_measures.get(name)
        if measure is None or measure.aggregation != AggregationType.MEASURE:
            continue
        pop = pop_measures[0].name
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_METRIC",
                    message=(
                        f"Period-over-period metric '{pop}' aggregates the query's measures "
                        f"over rows it selects around a date spine, and measure '{name}' is "
                        f"evaluated by the engine as MEASURE() over its metric view, which "
                        f"those rows are not."
                    ),
                    path="metrics",
                    hint=(
                        f"Query '{name}' apart from '{pop}', by the time dimension, or "
                        f"define the comparison in the metric view."
                    ),
                    context={"metric": pop, "measure": name},
                )
            ]
        )


def _time_column_sql(time_dim: ResolvedDimension, model: SemanticModel, dialect: Dialect) -> str:
    """The SQL that reads a PoP metric's time dimension.

    Through ``make_column_expr`` rather than the dimension's physical column
    name, for the reason the projection goes through it: a computed dimension
    has no physical name, and quoting the empty string produced
    ``MIN("Event".""``) in the date-range scan and the same in the spine join.
    A computed column is as valid a time dimension as any other, and the model
    that declares one validates clean.

    Rendered inside the source tree, where every object the expression names is
    joined, so it may read more than its own data object.
    """
    return dialect.compile_expr(make_column_expr(model, time_dim.object_name, time_dim.column_name))


@dataclass(frozen=True)
class _PopVariant:
    """One set of PoP CTEs: the query's own, or its look-back.

    The look-back is the same date range, spine and aggregation with the time
    filters (*without*) left out, under its own names, so both sets sit in one
    statement.
    """

    suffix: str
    base: str
    compare: str
    without: list[Expr] | None

    @property
    def date_range(self) -> str:
        return f"date_range{self.suffix}"

    @property
    def date_spine(self) -> str:
        return f"date_spine{self.suffix}"


#: The derived table both PoP CTEs read their source rows from, and the column
#: it projects the time dimension's bucket as. Prefixed like every other name
#: the compiler invents, so it cannot collide with a modelled alias.
_SRC_ALIAS = "__ob_pop_src"
_BUCKET_COLUMN = "__ob_bucket"
#: The distinct buckets a sub-day spine reads; see ``_build_period_spine_sql``.
_PERIODS_ALIAS = "__ob_pop_periods"
#: Prefix of the column flagging the first source row of each row of a
#: replicated object, per period and group; see ``_build_pop_base_sql``.
_FIRST_FLAG = "__ob_first_"
#: The source rows' part of the union: 0 for the join tree's rows, ``n`` for
#: the rows of the n-th parent without children; see ``_source_tree_sql``.
_BRANCH_COLUMN = "__ob_branch"
#: The rows the first-row flags are computed over, and the prefix of the
#: columns carrying their partition keys out of the union to them.
_ROWS_ALIAS = "__ob_pop_rows"
_FLAG_KEY = "__ob_flag_key_"


@dataclass(frozen=True)
class _FirstFlag:
    """A first-row flag: *name*, over the rows of *object_name*, preferring a
    row where *input_expr* is not NULL and the union part is none of
    *skipped*, when the measure's input can differ between a row's copies."""

    name: str
    object_name: str
    input_expr: Expr | None
    skipped: list[int]


def _flat_alias(table: str | None, name: str, taken: dict[str, tuple[str | None, str]]) -> str:
    """A name for ``table.name`` that survives being projected through a subquery.

    Two objects can carry the same column code, so the object is part of the
    name. The suffix is for the collision that spelling leaves - an object
    literally named ``A__b`` beside ``A`` with a column ``b`` - which is
    astronomically unlikely and silently wrong if it happens.
    """
    base = f"{table}__{name}" if table else name
    candidate = base
    index = 2
    while candidate in taken and taken[candidate] != (table, name):
        candidate = f"{base}_{index}"
        index += 1
    taken[candidate] = (table, name)
    return candidate


def _bucket_sql(
    time_dim: ResolvedDimension, model: SemanticModel, dialect: Dialect, grain: str
) -> str:
    """The time dimension, truncated to the spine's bucket size.

    A day or longer is compared with the spine's dates; an hour or finer is the
    spine's own period (:func:`_build_period_spine_sql`).
    """
    zone = query_timezone(model)
    declared = model.dimensions.get(time_dim.dimension)
    if zone and declared and keeps_times_apart(model, declared, TimeGrain(grain)):
        # The UTC time each period starts at: the hour the clocks go back over
        # is two periods (:class:`~orionbelt.ast.nodes.UtcPeriod`).
        column_expr = make_column_expr(model, time_dim.object_name, time_dim.column_name)
        return dialect.compile_expr(utc_period(column_expr, zone, TimeGrain(grain)))
    column = _time_column_sql(time_dim, model, dialect)
    if TimeGrain(grain) in SUB_DAY_GRAINS:
        return dialect.render_date_trunc_sql(column, grain)
    return dialect.render_spine_period_sql(column, grain)


def _source_tree_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    projections: list[str],
    without: list[Expr] | None = None,
    branch_column: str | None = None,
) -> str:
    """The query's own join tree, as a subquery projecting *projections*.

    One tree rooted at the base object, joined by ``resolved.join_steps`` and
    filtered by ``resolved.where_filters``: the same rows the star planner reads
    for the same query. Both PoP CTEs read from it - ``date_range`` scans it for
    the extent of the time dimension, ``pop_base`` joins the date spine to it -
    and building it once is what keeps those two from disagreeing about which
    rows the query is over. The filters used to reach only the first, so the
    spine covered the filtered range while the measures aggregated every row
    (#365).

    It also puts the tree *below* the spine join rather than beside it, which is
    what lets the time dimension be an expression over more than its own object:
    the bucket is computed here, where everything it names is in scope, and the
    spine joins a plain column (#358 review).

    *without* drops filters from the tree: the time filters, for the look-back
    that reads the prior periods past them.

    With ``childless_legs`` each parent's rows without child rows follow, one
    ``UNION ALL`` branch each (:func:`_childless_branch_sql`). *branch_column*
    names a column numbering the branches, 0 for the tree's own rows.
    """
    root = resolved.base_object or next(iter(resolved.required_objects), "")
    root_obj = model.data_objects[root]
    clauses = [
        f"  FROM {dialect.alias_relation(qualify_table(root_obj), dialect.quote_identifier(root))}"
    ]

    joined = {root}
    for step in resolved.join_steps:
        to_obj = model.data_objects.get(step.reached)
        if to_obj is None or step.reached in joined:
            continue
        clauses.append(_join_clause(step, to_obj, model, dialect, qualify_table))
        joined.add(step.reached)

    # In the order the result-cache key puts them (``compiler/condition_order``):
    # the key cannot reorder conditions written as text, so filters given in
    # another order would not share an entry.
    kept = condition_order.sorted_conjuncts(
        (rf.expression for rf in resolved.where_filters if rf.expression not in (without or [])),
        dialect,
    )
    if kept:
        clauses.append(f"  WHERE {_conjunction(dialect.compile_expr(e) for e in kept)}")

    def select_clause(branch: int) -> str:
        numbered = (
            [f"{branch} AS {dialect.quote_identifier(branch_column)}"] if branch_column else []
        )
        return ",\n       ".join([*projections, *numbered])

    branches = ["SELECT " + select_clause(0) + "\n" + "\n".join(clauses)]
    branches.extend(
        _childless_branch_sql(
            leg, resolved, model, dialect, qualify_table, select_clause(number), kept
        )
        for number, leg in enumerate(resolved.childless_legs, 1)
    )
    return "\nUNION ALL\n".join(branches)


def _conjunction(conditions: Iterable[str]) -> str:
    """*conditions* joined with AND, each parenthesised: a filter group renders
    ``a OR b`` bare, and next to another condition AND binds tighter."""
    return " AND ".join(f"({condition})" for condition in conditions)


def _join_clause(
    step: JoinStep,
    reached: DataObject,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
) -> str:
    to_alias = dialect.quote_identifier(step.to_object)
    from_alias = dialect.quote_identifier(step.from_object)
    on_parts = []
    for fc, tc in zip(step.from_columns, step.to_columns, strict=True):
        fc_code = _resolve_col_code(model, step.from_object, fc)
        tc_code = _resolve_col_code(model, step.to_object, tc)
        on_parts.append(
            f"{from_alias}.{dialect.quote_identifier(fc_code)}"
            f" = {to_alias}.{dialect.quote_identifier(tc_code)}"
        )
    # The table the step brings in: ``to_object``, or ``from_object`` for a
    # step walked against its declared direction. The ON keeps the declared
    # columns either way.
    joined = dialect.alias_relation(qualify_table(reached), dialect.quote_identifier(step.reached))
    return f"  LEFT JOIN {joined} ON {' AND '.join(on_parts)}"


def _childless_branch_sql(
    leg: ChildlessLeg,
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    select_clause: str,
    kept: list[Expr],
) -> str:
    """The rows of *leg*'s parent with no child row, shaped like the tree's.

    Rooted at the parent, with the joins the query makes beneath it. Every other
    object of the tree - the child, and what the query reaches through it - is
    joined on ``1 = 0``: its columns are NULL, typed as in the tree, so the same
    projections compile and the union lines up on every engine. The query's
    WHERE is evaluated as it reads for such a row, beside ``NOT EXISTS`` a
    child row, so the two branches do not overlap.
    """
    beneath = joined_beneath(resolved.join_steps, leg.parent)
    parent_obj = model.data_objects[leg.parent]
    parent = dialect.alias_relation(qualify_table(parent_obj), dialect.quote_identifier(leg.parent))
    clauses = [f"  FROM {parent}"]
    joined = {leg.parent}
    for step in resolved.join_steps:
        origin = step.to_object if step.reversed else step.from_object
        to_obj = model.data_objects.get(step.reached)
        if to_obj is None or step.reached in joined or origin not in beneath:
            continue
        if step.reached in beneath:
            clauses.append(_join_clause(step, to_obj, model, dialect, qualify_table))
            joined.add(step.reached)
    root = resolved.base_object or next(iter(resolved.required_objects), "")
    for name in [root, *(step.reached for step in resolved.join_steps)]:
        obj = model.data_objects.get(name)
        if obj is None or name in joined:
            continue
        unjoined = dialect.alias_relation(qualify_table(obj), dialect.quote_identifier(name))
        clauses.append(f"  LEFT JOIN {unjoined} ON 1 = 0")
        joined.add(name)

    errors: list[SemanticError] = []
    no_child = build_exists_filter_expr(
        QueryFilter(
            field=leg.parent,
            op=FilterOperator.NONEXISTS,
            subquery=Subquery(data_object=leg.child),
        ),
        model,
        leg.parent,
        qualify_table,
        errors,
        use_path_names=resolved.use_path_names or None,
        # The parents without a child the query's joins would reach, as the
        # deduplicating plan counts them (``grain_dedup``).
        route=query_route(resolved.join_steps, leg.parent, leg.child),
    )
    if no_child is None:
        raise ResolutionError(errors)
    conditions = [dialect.compile_expr(no_child), *(dialect.compile_expr(e) for e in kept)]
    clauses.append(f"  WHERE {_conjunction(conditions)}")
    return "SELECT " + select_clause + "\n" + "\n".join(clauses)


def _build_date_range_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    grain: str,
    time_dim_name: str,
    without: list[Expr] | None = None,
) -> str:
    """Build the raw SQL body for the date_range CTE.

    The extent of the time dimension over the rows the query asks for, which is
    what the spine is generated across. *without* drops filters from those
    rows: the time filters, for the look-back's range.

    ``MIN`` of the bucket rather than the bucket of ``MIN``: truncation is
    monotonic, so the two are the same value, and reading the column the source
    already projects keeps this and ``pop_base`` reading one definition of the
    bucket.
    """
    bucket_ref, source = _buckets_sql(
        resolved, model, dialect, qualify_table, grain, time_dim_name, without
    )
    return f"SELECT MIN({bucket_ref}) AS min_date,\n       MAX({bucket_ref}) AS max_date\n{source}"


def _buckets_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    grain: str,
    time_dim_name: str,
    without: list[Expr] | None,
) -> tuple[str, str]:
    """The time dimension's bucket on each source row: the column, and its FROM."""
    time_dim = next(d for d in resolved.dimensions if d.name == time_dim_name)
    bucket_q = dialect.quote_identifier(_BUCKET_COLUMN)
    src_q = dialect.quote_identifier(_SRC_ALIAS)
    source = _source_tree_sql(
        resolved,
        model,
        dialect,
        qualify_table,
        [f"{_bucket_sql(time_dim, model, dialect, grain)} AS {bucket_q}"],
        without,
    )
    return f"{src_q}.{bucket_q}", "  FROM " + dialect.alias_relation(
        f"(\n{indent(source, '    ')}\n  )", src_q
    )


def _build_period_spine_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    grain: str,
    time_dim_name: str,
    measure: ResolvedMeasure,
    without: list[Expr] | None = None,
) -> str:
    """Build the raw SQL body for the date_spine CTE of a sub-day grain.

    The periods the rows are in, not a generated series. A year has 31 million
    seconds, past what an engine's series holds (1000 periods on Dremio and
    MySQL, 100000 on Snowflake), and a series is of dates on most of them,
    where an hour is a timestamp of the column's own type. Nothing needs the
    periods without rows: ``pop_base`` has none, and the comparison reads a
    prior period as empty when it lies between the first and the last.
    ``spine_date_prev`` is *measure*'s prior period, also where it lies before
    the first: no row joins it there, and the comparison tests the range.
    """
    bucket_ref, source = _buckets_sql(
        resolved, model, dialect, qualify_table, grain, time_dim_name, without
    )
    bucket_q = dialect.quote_identifier(_BUCKET_COLUMN)
    periods_q = dialect.quote_identifier(_PERIODS_ALIAS)
    period = f"{periods_q}.{bucket_q}"
    prior_of = ColumnRef(name=_BUCKET_COLUMN, table=_PERIODS_ALIAS)
    periods = (
        f"SELECT DISTINCT {bucket_ref} AS {bucket_q}\n{source}\n WHERE {bucket_ref} IS NOT NULL"
    )
    return (
        f"SELECT {period} AS spine_date,\n"
        f"       {_prior_period_sql(prior_of, measure, dialect, model)} AS spine_date_prev\n"
        "  FROM " + dialect.alias_relation(f"(\n{indent(periods, '    ')}\n  )", periods_q)
    )


def _build_pop_base_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    grain: str,
    time_dim_name: str,
    variant: _PopVariant,
) -> str:
    """Build the raw SQL body for the pop_base CTE.

    Every period with rows, with the query's dimensions and measures aggregated
    onto it, its date read from the spine. A period without rows is no row of
    the result (a plain query has none either); the comparison reads such a
    prior period as empty itself (``_build_pop_compare_sql``). Keeping the
    spine's empty periods here put a row with every dimension NULL in the
    result, indistinguishable from a real NULL group.

    The source rows arrive through one derived table rather than a chain of
    joins hung off the spine. That is what makes the bucket a plain column in
    the ON, so the time dimension may be an expression over more than one object
    (#358 review), and what puts the query's filters where the measures can see
    them (#365).

    *variant* names the spine it joins and the filters it leaves out: none for
    ``pop_base``, the time filters for ``pop_lookback``, which carries the
    periods before the first one shown for a comparison to read.
    """
    spine_cte = dialect.quote_identifier(variant.date_spine)
    src_q = dialect.quote_identifier(_SRC_ALIAS)
    time_dim = next(d for d in resolved.dimensions if d.name == time_dim_name)

    # 1. What this CTE projects, as expressions still naming the model's objects.
    dim_entries: list[tuple[str, Expr | None]] = []
    for dim in resolved.dimensions:
        if dim.name == time_dim_name:
            # ``None`` marks the spine's own column: the period's date at the
            # spine's grain and type.
            dim_entries.append((dim.name, None))
            continue
        # Through ``make_column_expr``, because a dimension is not always a
        # column: a computed one has no physical name at all.
        # The grain is part of the dimension: without it this CTE groups by the
        # raw value and two rows of the same month stay two rows, under a column
        # labelled by the month.
        dim_expr: Expr = make_dimension_expr(model, dim, dialect)
        dim_entries.append((dim.name, dim_expr))

    # A measure reads its input only on the source rows that are rows of its
    # objects, the rest reading NULL, which every aggregate skips. The whole
    # input, as a measure filter wraps it, not the object's columns:
    # ``COUNT(1)`` reads none, and ``COALESCE(x, 0) + 1`` is not NULL where
    # they are.
    #
    # A measure sourced from an object the query's joins replicate counts each
    # row of that object once per period and group: it reads the first source
    # row of each (period, dimensions, object row). The same rows the grain
    # dedup pass keeps with a DISTINCT, without leaving this one GROUP BY.
    #
    # A parent's rows without children feed that parent's own measures only,
    # as its leg feeds only its dedup in a plain query. Not the child's, which
    # has no row there, and not an ancestor's either: a region reached only
    # through a customer without orders is the regions' own row without
    # children, under no customer; read through the customer too, it counted
    # under the customer's tier as well.
    #
    # Where the input can be NULL on some of an object row's copies and not
    # others - a filter reading another object, or a part of the union it
    # reads nothing in - the first row is the first where it is not: Carol,
    # without orders, failing an "has an order" filter must not take the
    # region's flag from Bob's order. Such a measure gets a flag of its own.
    first_flags: dict[tuple[str, str], _FirstFlag] = {}
    branch = ColumnRef(name=_BRANCH_COLUMN, table=_SRC_ALIAS)

    def _deduplicated(name: str, expr: Expr) -> Expr:
        measure = model.effective_measures.get(name)
        sources = set(measure.source_objects) if measure is not None else set()
        skipped = [
            number
            for number, leg in enumerate(resolved.childless_legs, 1)
            if sources != {leg.parent}
        ]
        object_name = resolved.dedup_targets.get(name)
        if object_name is None and not skipped:
            return expr
        aggregate, rewrap = unwrap_default(expr)
        if not isinstance(aggregate, FunctionCall):
            raise GrainDedupUnsupportedError(
                f"Measure '{name}' is not a single aggregate that a period-over-period "
                f"query can restrict to the rows of its own data objects. Query it "
                f"without the period-over-period metric."
            )
        conditions: list[Expr] = []
        if object_name is not None:
            varies = bool(skipped or (measure is not None and measure.filters))
            input_expr = aggregate.args[0] if varies and aggregate.args else None
            key = (object_name, dialect.compile_expr(input_expr) if input_expr else "")
            flag = first_flags.get(key)
            if flag is None:
                flag = first_flags[key] = _FirstFlag(
                    f"{_FIRST_FLAG}{len(first_flags)}", object_name, input_expr, skipped
                )
            conditions.append(
                BinaryOp(ColumnRef(name=flag.name, table=_SRC_ALIAS), "=", Literal.number(1))
            )
        conditions.extend(BinaryOp(branch, "<>", Literal.number(n)) for n in skipped)
        condition = conditions[0]
        for more in conditions[1:]:
            condition = BinaryOp(condition, "AND", more)
        args: list[Expr] = [CaseExpr(when_clauses=[(condition, arg)]) for arg in aggregate.args]
        return rewrap(replace(aggregate, args=args))

    measure_entries: list[tuple[str, Expr]] = []
    seen: set[str] = set()

    def _add_measure(alias: str, expr: Expr) -> None:
        # A PoP metric and a plain measure can name the same component, and the
        # projection carries it once.
        if alias not in seen:
            seen.add(alias)
            measure_entries.append((alias, expr))

    for m in resolved.measures:
        if m.is_pop:
            # A PoP metric is assembled in ``pop_compare`` from the base
            # measure's value, so what this CTE owes it is that measure.
            for comp_name in m.component_measures:
                comp = resolved.metric_components.get(comp_name)
                if comp:
                    comp_expr = _deduplicated(comp_name, comp.expression)
                    _add_measure(
                        comp_name, _apply_measure_cast(comp_expr, comp_name, model, dialect)
                    )
            continue
        # A metric rides along as its components' aggregates, not as its
        # formula: the formula's placeholders are the *aliases* of columns this
        # same SELECT list is producing, which only the dialects with lateral
        # alias references would resolve - and a nested derived metric names a
        # column nothing projects at all.
        expr = (
            expand_metric_expression(
                m.expression,
                resolved.metric_components,
                lambda comp: _deduplicated(comp.name, comp.expression),
            )
            if m.component_measures
            else _deduplicated(m.name, m.expression)
        )
        # Same cast the star planner applies, so a measure keeps its declared
        # type whether or not the query also has a PoP metric.
        #
        # A *wrapper* metric is excluded. Its column here is only a placeholder
        # holding the base measure's aggregate until ``window_wrap`` /
        # ``cumulative_wrap`` builds the real window call, so the metric's own
        # dataType does not describe it yet. Casting it early corrupts the
        # input: a rank declaring ``dataType: integer`` truncated
        # ``SUM(amount)`` to INT, so 1.49 and 1.40 both became 1 and ranked
        # equal. Those wrappers apply the metric's type to the finished window
        # value themselves.
        #
        # The *rewrite* is a separate matter from the cast and does apply here:
        # an integer AVG has to reach the window already exact, or the wrapper
        # carries a raw floating average that no later cast can repair.
        is_wrapper_metric = m.is_window or m.is_cumulative
        if m.component_measures and not is_wrapper_metric:
            expr = _apply_metric_cast(expr, m.name, model, dialect)
        elif not m.component_measures:
            expr = _apply_measure_cast(expr, m.name, model, dialect)
        elif is_wrapper_metric:
            expr = _apply_base_measure_rewrite(expr, m.name, model, dialect)
        _add_measure(m.name, expr)

    # 2. The columns those expressions read, which the source has to carry out.
    refs: list[ColumnRef] = []
    for _, projection in dim_entries:
        if projection is not None:
            collect_column_refs(projection, refs)
    for _, measure_expr in measure_entries:
        collect_column_refs(measure_expr, refs)

    taken: dict[str, tuple[str | None, str]] = {}
    flat_of: dict[tuple[str, str], ColumnRef] = {}
    projections = [
        f"{_bucket_sql(time_dim, model, dialect, grain)} AS "
        f"{dialect.quote_identifier(_BUCKET_COLUMN)}"
    ]
    for ref in refs:
        # A first-row flag is the source's own column, projected below.
        if ref.table in (None, _SRC_ALIAS) or (ref.table, ref.name) in flat_of:
            continue
        alias = _flat_alias(ref.table, ref.name, taken)
        # The declared type travels with the reference. The source projects the
        # column unchanged, so the flat column *is* that column, and a dialect
        # that has to know whether it is looking at a number reads
        # ``abstract_type`` to find out: ClickHouse guards ``MAX`` over an int
        # with ``accurateCast(trunc(...))`` and cannot see the type any other
        # way. Dropping it here left a measure guarded in a plain query and
        # unguarded in the same query with a PoP metric in it, which is where
        # #356 came back.
        flat_of[(ref.table, ref.name)] = ColumnRef(
            name=alias, table=_SRC_ALIAS, abstract_type=ref.abstract_type
        )
        projections.append(f"{dialect.compile_expr(ref)} AS {dialect.quote_identifier(alias)}")

    # The flags are numbered over every part of the union at once: a region
    # reached through a customer with orders and through one without is one
    # region, first in one part only. Their partition keys ride out of the
    # parts as columns of their own.
    rows_q = dialect.quote_identifier(_ROWS_ALIAS)
    key_alias: dict[str, str] = {}

    def _key(sql: str) -> str:
        alias = key_alias.get(sql)
        if alias is None:
            alias = key_alias[sql] = f"{_FLAG_KEY}{len(key_alias)}"
            projections.append(f"{sql} AS {dialect.quote_identifier(alias)}")
        return f"{rows_q}.{dialect.quote_identifier(alias)}"

    flags: list[str] = []
    for flag in first_flags.values():
        object_name = flag.object_name
        names = [n for n, o in resolved.dedup_targets.items() if o == object_name]
        identity = [
            _key(dialect.compile_expr(make_column_expr(model, object_name, key)))
            for key in dedup_identity(object_name, names, resolved, model)
        ]
        partition = [f"{rows_q}.{dialect.quote_identifier(_BUCKET_COLUMN)}"]
        partition.extend(
            _key(dialect.compile_expr(expr)) for _, expr in dim_entries if expr is not None
        )
        partition.extend(identity)
        # A base row the join found no object row for carries a NULL identity:
        # it is not one of the object's rows, so it is never the first of one,
        # or a count of the object would count a phantom.
        present = " AND ".join(f"{key} IS NOT NULL" for key in identity)
        order = list(identity)
        if flag.input_expr is not None:
            branch_ref = f"{rows_q}.{dialect.quote_identifier(_BRANCH_COLUMN)}"
            reads = [f"{_key(dialect.compile_expr(flag.input_expr))} IS NOT NULL"]
            reads.extend(f"{branch_ref} <> {n}" for n in flag.skipped)
            order.insert(0, f"CASE WHEN {' AND '.join(reads)} THEN 0 ELSE 1 END")
        flags.append(
            f"CASE WHEN {present} THEN ROW_NUMBER() OVER (PARTITION BY {', '.join(partition)} "
            f"ORDER BY {', '.join(order)}) END AS {dialect.quote_identifier(flag.name)}"
        )

    def _repoint(expr: Expr) -> Expr:
        """Read the same value from the derived table's projection."""

        def _one(ref: ColumnRef) -> Expr:
            flat = flat_of.get((ref.table, ref.name)) if ref.table else None
            return flat if flat is not None else ref

        return map_column_refs(expr, _one)

    # 3. The CTE, reading its rows through one derived table.
    bucket_ref = f"{src_q}.{dialect.quote_identifier(_BUCKET_COLUMN)}"

    def _selects(period: str) -> str:
        selects: list[str] = []
        for alias, dim_projection in dim_entries:
            if dim_projection is None:
                selects.append(f"{period} AS {dialect.quote_identifier(alias)}")
            else:
                selects.append(
                    f"{dialect.compile_expr(_repoint(dim_projection))} AS "
                    f"{dialect.quote_identifier(alias)}"
                )
        for alias, expr in measure_entries:
            selects.append(
                f"{dialect.compile_expr(_repoint(expr))} AS {dialect.quote_identifier(alias)}"
            )
        return "SELECT " + ",\n       ".join(selects) + "\n"

    source = _source_tree_sql(
        resolved,
        model,
        dialect,
        qualify_table,
        projections,
        variant.without,
        _BRANCH_COLUMN if resolved.childless_legs else None,
    )
    if flags:
        flag_list = ",\n       ".join(flags)
        source = f"SELECT {rows_q}.*,\n       {flag_list}\n  FROM " + dialect.alias_relation(
            f"(\n{indent(source, '    ')}\n  )", rows_q
        )
    from_source = (
        "  FROM " + dialect.alias_relation(f"(\n{indent(source, '    ')}\n  )", src_q) + "\n"
    )
    # The rows without a period (an order without a date, a customer without
    # orders) are the NULL period, as in a plain query. A part of their own
    # rather than a LEFT JOIN onto the spine: Dremio returns garbage dates for
    # a NULL key there. Its period is the spine's column read from no row, a
    # NULL of the spine's type on every engine, and HAVING keeps the part from
    # yielding a row of its own when there are no such rows.
    period = f"{spine_cte}.spine_date"
    dim_keys = [
        (position, period if projection is None else dialect.compile_expr(_repoint(projection)))
        for position, (_, projection) in enumerate(dim_entries, 1)
    ]
    other_keys = [
        key
        for key, (_, projection) in zip(dim_keys, dim_entries, strict=True)
        if projection is not None
    ]
    undated_group = f"  GROUP BY {dialect.group_by_keys(other_keys)}\n" if other_keys else ""
    return (
        _selects(period) + from_source + f"  JOIN {spine_cte}\n"
        f"    ON {bucket_ref} = {period}\n"
        f"  GROUP BY {dialect.group_by_keys(dim_keys)}\n"
        "UNION ALL\n"
        + _selects(dialect.ungrouped_value(f"(SELECT spine_date FROM {spine_cte} WHERE 1 = 0)"))
        + from_source
        + f"  WHERE {bucket_ref} IS NULL\n"
        + undated_group
        + "  HAVING COUNT(*) > 0"
    )


def _prior_value(
    prev: str,
    in_range: str,
    base: ResolvedMeasure | None,
    model: SemanticModel,
    dialect: Dialect,
) -> str:
    """The base measure's prior value, read as empty where the prior period has
    no rows: a count is 0 and a measure with a ``defaultValue`` reads it, as
    each does over no rows in a plain query, typed like the measure. Only
    within the range the query reads; a prior period outside it is unknown and
    stays NULL."""
    if base is None:
        return prev
    if base.aggregation.lower() in ("count", "count_distinct"):
        empty: str | None = "0"
    elif base.default_value is not None:
        # Typed like the measure's own column, which casts it: a default of
        # 1.234 on a decimal(18, 2) measure reads 1.23 in a month with rows.
        empty = dialect.compile_expr(
            _apply_measure_cast(Literal(value=base.default_value), base.name, model, dialect)
        )
    else:
        empty = None
    if empty is None:
        return prev
    return f"(CASE WHEN {in_range} THEN COALESCE({prev}, {empty}) ELSE {prev} END)"


def _build_pop_compare_sql(
    resolved: ResolvedQuery,
    model: SemanticModel,
    dialect: Dialect,
    pop_measures: list[ResolvedMeasure],
    shown: _PopVariant,
    prior: _PopVariant,
) -> str:
    """Build the raw SQL body for the pop_compare CTE.

    Joins *shown*'s ``pop_base`` to *prior*'s to compare each period against a
    prior one: the same CTE, or the look-back when a time filter left the prior
    periods out of the shown one. PoP metrics may use *different* comparison
    offsets (e.g. month-over-month and year-over-year in the same query): the
    first measure's offset is served by the spine's precomputed
    ``spine_date_prev`` (so the common single-offset SQL is unchanged), and
    each additional distinct offset gets its own join whose prior date is
    computed inline with ``_prior_period_sql``. The spine is *prior*'s:
    ``spine_date_prev`` is NULL, or joins no row, before the spine's first
    period, and the look-back's spine starts before the first period shown.
    """
    pop_time_dim = pop_measures[0].pop_time_dimension
    time_q = dialect.quote_identifier(pop_time_dim or "")
    non_time_dims = [d for d in resolved.dimensions if d.name != pop_time_dim]

    # Quote the CTE names so references match the quoted declarations on
    # case-folding dialects (Snowflake). The self-join aliases (``pop_prev``)
    # stay bare — they are declared and referenced bare, so they already agree.
    base_cte = dialect.quote_identifier(shown.base)
    prior_q = dialect.quote_identifier(prior.base)
    spine_cte = dialect.quote_identifier(prior.date_spine)

    def _dim_match(alias: str) -> str:
        # NULL-safe: a NULL group (a sale without a region) is a group, and its
        # prior period is its own NULL group's.
        parts = []
        for d in non_time_dims:
            here = f"{base_cte}.{dialect.quote_identifier(d.name)}"
            there = f"{alias}.{dialect.quote_identifier(d.name)}"
            parts.append(dialect.null_safe_equal_sql(here, there, join_key_type(model, d)))
        return (" AND " + " AND ".join(parts)) if parts else ""

    # The periods the comparison can read: a prior period outside them is
    # unknown (NULL), one inside without rows is empty. Both ends, since a
    # positive offset compares with a later period.
    range_start = f"(SELECT MIN(spine_date) FROM {spine_cte})"
    range_end = f"(SELECT MAX(spine_date) FROM {spine_cte})"
    prior_date_of: dict[str, str] = {}

    # Assign one self-join alias per distinct (offset, offset_grain). The
    # offset matching the spine (the first PoP measure's) reuses ``pop_prev``
    # via ``spine_date_prev``; others use ``pop_prev_N`` with an inline offset.
    spine_key = (pop_measures[0].pop_offset, pop_measures[0].pop_offset_grain)
    alias_by_key: dict[tuple[int | None, object], str] = {}
    # Each join twice: for the dated rows, and for the NULL period, which has no
    # prior period and joins every source on ``1 = 0``, so the comparisons
    # compile unchanged and read NULL, typed as in the dated part.
    join_clauses: list[str] = []
    undated_joins: list[str] = [
        "  LEFT JOIN "
        + dialect.alias_relation(f"(SELECT * FROM {spine_cte} WHERE 1 = 0)", spine_cte)
        + " ON 1 = 0"
    ]
    # Dated rows only on either side of a prior-period join: Dremio returns
    # garbage dates for a NULL key in it.
    dated_prior = f"(SELECT * FROM {prior_q} WHERE {time_q} IS NOT NULL)"
    for m in pop_measures:
        key = (m.pop_offset, m.pop_offset_grain)
        if key in alias_by_key:
            continue
        if key == spine_key and "pop_prev" not in alias_by_key.values():
            alias = "pop_prev"
            prior_date_of[alias] = f"{spine_cte}.spine_date_prev"
            join_clauses.append(
                f"  LEFT JOIN {spine_cte} ON {base_cte}.{time_q} = {spine_cte}.spine_date"
            )
            # NB: alias is ``pop_prev`` (not ``prev``) — ``prev`` is a reserved
            # word in Dremio and rejects as an unquoted table alias.
            join_clauses.append(
                f"  LEFT JOIN {dialect.alias_relation(dated_prior, alias)}\n"
                f"    ON {spine_cte}.spine_date_prev = {alias}.{time_q}{_dim_match(alias)}"
            )
        else:
            alias = f"pop_prev_{len(alias_by_key)}"
            prev_date = _prior_period_sql(
                ColumnRef(name=pop_time_dim or "", table=shown.base), m, dialect, model
            )
            prior_date_of[alias] = prev_date
            join_clauses.append(
                f"  LEFT JOIN {dialect.alias_relation(dated_prior, alias)}\n"
                f"    ON {alias}.{time_q} = {prev_date}{_dim_match(alias)}"
            )
        undated_joins.append(
            "  LEFT JOIN "
            + dialect.alias_relation(f"(SELECT * FROM {prior_q} WHERE 1 = 0)", alias)
            + " ON 1 = 0"
        )
        alias_by_key[key] = alias

    # Projections: dimensions, pass-through measures, then PoP comparisons.
    selects: list[str] = []
    for dim in resolved.dimensions:
        q = dialect.quote_identifier(dim.name)
        selects.append(f"{base_cte}.{q} AS {q}")
    for m in resolved.measures:
        if not m.is_pop:
            q = dialect.quote_identifier(m.name)
            selects.append(f"{base_cte}.{q} AS {q}")
    for m in pop_measures:
        if m.pop_comparison is None:
            raise ResolutionError(
                [
                    SemanticError(
                        code="INVALID_METRIC",
                        message=f"PoP measure '{m.name}' missing comparison type",
                        path="metrics",
                    )
                ]
            )
        base_name = m.pop_base_measure or m.component_measures[0]
        q_base = dialect.quote_identifier(base_name)
        q_metric = dialect.quote_identifier(m.name)
        alias = alias_by_key[(m.pop_offset, m.pop_offset_grain)]
        current = f"{base_cte}.{q_base}"
        prev = _prior_value(
            f"{alias}.{q_base}",
            f"{prior_date_of[alias]} BETWEEN {range_start} AND {range_end}",
            resolved.metric_components.get(base_name)
            or next((x for x in resolved.measures if x.name == base_name), None),
            model,
            dialect,
        )

        if m.pop_comparison == PeriodOverPeriodComparison.RATIO:
            expr = dialect.render_decimal_division_sql(current, prev)
        elif m.pop_comparison == PeriodOverPeriodComparison.DIFFERENCE:
            expr = f"{current} - {prev}"
        elif m.pop_comparison == PeriodOverPeriodComparison.PREVIOUS_VALUE:
            expr = dialect.render_pop_previous_value_sql(prev, current)
        elif m.pop_comparison == PeriodOverPeriodComparison.PERCENT_CHANGE:
            expr = dialect.render_decimal_division_sql(current, prev) + " - 1"
        else:
            raise ResolutionError(
                [
                    SemanticError(
                        code="INVALID_METRIC",
                        message=f"Unknown PoP comparison type: {m.pop_comparison}",
                        path="metrics",
                    )
                ]
            )
        selects.append(f"{expr} AS {q_metric}")

    select_clause = ",\n       ".join(selects)
    dated = (
        f"SELECT {select_clause}\n"
        "  FROM "
        + dialect.alias_relation(f"(SELECT * FROM {base_cte} WHERE {time_q} IS NOT NULL)", base_cte)
        + "\n"
        + "\n".join(join_clauses)
    )
    undated = (
        f"SELECT {select_clause}\n"
        "  FROM "
        + dialect.alias_relation(f"(SELECT * FROM {base_cte} WHERE {time_q} IS NULL)", base_cte)
        + "\n"
        + "\n".join(undated_joins)
    )
    return f"{dated}\nUNION ALL\n{undated}"
