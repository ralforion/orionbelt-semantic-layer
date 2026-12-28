# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Metric resolution extracted from ``QueryResolver``.

Covers derived, window, cumulative, period-over-period, and reaggregate metrics plus the
shared ``partitionBy`` validation. Functions take the owning
``QueryResolver`` as their first argument (``resolver``); ``QueryResolver``
keeps one-line delegators so its public surface is unchanged. Pure code
movement — no behaviour change.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from orionbelt.ast.nodes import ColumnRef, FunctionCall, Literal
from orionbelt.compiler.expr_parser import (
    parse_expression,
    tokenize_metric_formula,
)
from orionbelt.models.errors import SemanticError
from orionbelt.models.expressions import find_measure_refs
from orionbelt.models.query import DimensionRef
from orionbelt.models.semantic import (
    Metric,
    MetricType,
    ReaggregatePopulation,
    SemanticModel,
    TimeGrain,
    WindowFunctionKind,
    grain_derives,
    grain_rank,
)
from orionbelt.models.warnings import WarningCode, warning

if TYPE_CHECKING:
    from orionbelt.compiler.resolution import (
        QueryResolver,
        ResolvedDimension,
        ResolvedMeasure,
        _ResolutionContext,
    )

#: Finest (0) to coarsest; a fiscal grain ranks with the calendar grain of its length.
_GRAIN_RANK = {grain: grain_rank(grain) for grain in TimeGrain}


def _nests_in(inner: TimeGrain | None, outer: TimeGrain | None, start_month: int) -> bool:
    """Whether every *inner* bucket lies within one *outer* bucket.

    ``None`` is the dimension's value itself, which lies within any bucket. A
    week crosses month, quarter and year boundaries, so it nests only in
    itself, and only days and finer nest in it. A calendar quarter nests in a
    fiscal year only when the fiscal year starts in a quarter's month
    (*start_month*): it is the outer bucket made of whole inner ones.
    """
    if inner == outer or inner is None:
        return True
    if outer is None:
        return False
    return grain_derives(outer, inner, start_month)


def _metric_input_error(kind: str, name: str, ref: str, ctx: _ResolutionContext) -> SemanticError:
    """Refuse a cumulative or window metric's ``measure`` that is not a base,
    naming a metric there as one rather than reporting it unknown."""
    if ref in ctx.model.metrics:
        return SemanticError(
            code=f"{kind.upper()}_MEASURE_ONLY",
            message=(
                f"{kind} metric '{name}' references metric '{ref}'; 'measure' must "
                f"name a measure or a reaggregate metric."
            ),
            path=f"metrics.{name}.measure",
        )
    return SemanticError(
        code="UNKNOWN_MEASURE",
        message=f"{kind} metric '{name}' references unknown measure '{ref}'",
        path=f"metrics.{name}.measure",
    )


def reaggregate_per_ref(model: SemanticModel, entry: str) -> DimensionRef:
    """A ``per`` entry as a dimension at the grain it groups by.

    A bare name groups by the dimension's declared ``timeGrain``, as a query
    naming it does.
    """
    declared = model.dimensions.get(entry)
    if declared is not None:
        return DimensionRef(name=entry, grain=declared.time_grain)
    return DimensionRef.parse(entry)


def reaggregate_per_covered(
    model: SemanticModel, ref: DimensionRef, dims: list[ResolvedDimension]
) -> bool:
    """Whether the query's own grouping already splits rows as finely as *ref*.

    It does when the query has the same dimension at a grain that nests in the
    ``per`` bucket - by day under a ``per`` of month, each day's rows are
    already one month's - so grouping by *ref* as well changes nothing.
    """
    for d in dims:
        if d.dimension != ref.name:
            continue
        declared = model.dimensions.get(d.dimension)
        grain = d.grain or (declared.time_grain if declared else None)
        if _nests_in(grain, ref.grain, model.fiscal_start_month):
            return True
    return False


def resolve_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a metric to its combined expression."""
    if metric.type == MetricType.CUMULATIVE:
        return resolver._resolve_cumulative_metric(ctx, name, metric)
    if metric.type == MetricType.PERIOD_OVER_PERIOD:
        return resolver._resolve_pop_metric(ctx, name, metric)
    if metric.type == MetricType.WINDOW:
        return resolver._resolve_window_metric(ctx, name, metric)
    if metric.type == MetricType.REAGGREGATE:
        return resolve_reaggregate_metric(resolver, ctx, name, metric)
    return resolver._resolve_derived_metric(ctx, name, metric)


def validate_partition_dimensions(
    resolver: QueryResolver,
    ctx: _ResolutionContext,
    metric_name: str,
    partition_by: list[str],
    path_template: str,
) -> bool:
    """Validate every partitionBy entry references a model dimension
    present in the query's SELECT. Returns False (and accumulates errors)
    on any failure. Reachability to the measure source is enforced
    transitively by ``required_objects`` reachability later in resolution.
    """
    if not partition_by:
        return True
    dim_names = {d.name for d in ctx.result.dimensions}
    for dim_name in partition_by:
        if dim_name not in ctx.model.dimensions:
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_PARTITION_DIMENSION",
                    message=(
                        f"Metric '{metric_name}' references unknown partition "
                        f"dimension '{dim_name}'"
                    ),
                    path=path_template.format(metric_name),
                )
            )
            return False
        if dim_name not in dim_names:
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_PARTITION_DIMENSION",
                    message=(
                        f"Metric '{metric_name}' requires partitionBy dimension "
                        f"'{dim_name}' to be in the query's selected dimensions"
                    ),
                    path=path_template.format(metric_name),
                )
            )
            return False
    return True


def resolve_window_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a window metric (rank/lag/lead/ntile/first_value/last_value)."""
    from orionbelt.compiler.resolution import ResolvedMeasure

    if metric.window_function is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"Window metric '{name}' missing required 'windowFunction'",
                path=f"metrics.{name}",
            )
        )
        return None

    wf = metric.window_function
    base_measure_name = metric.measure
    base_aggregation = ""

    # A reaggregate metric as the base: its value exists only once the
    # reaggregate pass has run, so the window is computed after it.
    base_metric = ctx.model.metrics.get(base_measure_name) if base_measure_name else None
    over_reaggregate = base_metric is not None and base_metric.type is MetricType.REAGGREGATE
    if over_reaggregate:
        assert base_measure_name is not None and base_metric is not None
        if base_measure_name not in ctx.result.metric_components:
            comp = resolver._resolve_metric(ctx, base_measure_name, base_metric)
            if comp is None:
                return None
            ctx.result.metric_components[base_measure_name] = comp
    # Validate referenced measure (if any) exists
    elif base_measure_name is not None:
        base_measure = ctx.model.effective_measures.get(base_measure_name)
        if base_measure is None:
            ctx.errors.append(_metric_input_error("Window", name, base_measure_name, ctx))
            return None
        base_aggregation = base_measure.aggregation
        if base_measure_name not in ctx.result.metric_components:
            comp = resolver._resolve_measure(ctx, base_measure_name)
            if comp:
                ctx.result.metric_components[base_measure_name] = comp

    # timeDimension is required for LAG/LEAD, optional otherwise (RANK uses measure value)
    if metric.time_dimension is not None:
        dim = ctx.model.dimensions.get(metric.time_dimension)
        if dim is None:
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_DIMENSION",
                    message=(
                        f"Window metric '{name}' references unknown "
                        f"timeDimension '{metric.time_dimension}'"
                    ),
                    path=f"metrics.{name}.timeDimension",
                )
            )
            return None
        dim_names = {d.name for d in ctx.result.dimensions}
        if metric.time_dimension not in dim_names:
            ctx.errors.append(
                SemanticError(
                    code="WINDOW_TIME_DIMENSION_NOT_IN_SELECT",
                    message=(
                        f"Window metric '{name}' requires timeDimension "
                        f"'{metric.time_dimension}' to be in the query's selected dimensions"
                    ),
                    path=f"metrics.{name}.timeDimension",
                    hint=f"Add '{metric.time_dimension}' to select.dimensions.",
                    context={"metric": name, "timeDimension": metric.time_dimension},
                )
            )
            return None
    elif wf in {WindowFunctionKind.LAG, WindowFunctionKind.LEAD}:
        ctx.errors.append(
            SemanticError(
                code="INVALID_LAG_LEAD",
                message=(
                    f"Window metric '{name}' with function '{wf.value}' requires 'timeDimension'"
                ),
                path=f"metrics.{name}",
            )
        )
        return None

    if wf == WindowFunctionKind.NTILE and (metric.buckets is None or metric.buckets < 2):
        ctx.errors.append(
            SemanticError(
                code="INVALID_NTILE_BUCKETS",
                message=(f"Window metric '{name}' with function 'ntile' requires 'buckets' >= 2"),
                path=f"metrics.{name}.buckets",
            )
        )
        return None

    if wf in {WindowFunctionKind.LAG, WindowFunctionKind.LEAD} and (
        metric.offset is None or metric.offset < 1
    ):
        ctx.errors.append(
            SemanticError(
                code="INVALID_LAG_LEAD",
                message=(
                    f"Window metric '{name}' with function '{wf.value}' requires positive 'offset'"
                ),
                path=f"metrics.{name}.offset",
            )
        )
        return None

    if not resolver._validate_partition_dimensions(
        ctx, name, metric.partition_by, "metrics.{}.partitionBy"
    ):
        return None

    # A frame reads the rows before each one in time; under ROLLUP / CUBE the
    # subtotal rows would be read as periods of their own.
    if metric.frame is not None and ctx.result.grouping is not None:
        ctx.errors.append(
            SemanticError(
                code="WINDOW_FRAME_NOT_SUPPORTED",
                message=(
                    f"Window metric '{name}' aggregates a frame of the result's rows, "
                    "which is not supported with ROLLUP / CUBE"
                ),
                path=f"metrics.{name}.frame",
            )
        )
        return None

    return ResolvedMeasure(
        name=name,
        aggregation=base_aggregation,
        # A window metric stands in the projection for whatever its window
        # function will be computed over: its base measure, which the planner
        # inlines and ``window_wrap`` then lifts into ``window_base`` by alias.
        # ``row_number`` and a bucket-only ``ntile`` have no base measure, and
        # naming the metric itself made the planner emit ``"Row Num" AS
        # "Row Num"`` — a self-reference that only survived because the window
        # pass dropped the column before anything read it. Any wrapper running
        # in between materialized it into its own CTE, where it bound to
        # nothing. NULL carries through every wrapper harmlessly instead; the
        # window pass drops it just the same and builds the call from the
        # metric's own definition.
        expression=ColumnRef(name=base_measure_name) if base_measure_name else Literal(value=None),
        is_expression=True,
        component_measures=[base_measure_name] if base_measure_name else [],
        is_window=True,
        window_function=wf,
        window_base_measure=base_measure_name,
        window_time_dimension=metric.time_dimension,
        window_partition_by=list(metric.partition_by),
        window_offset=metric.offset,
        window_buckets=metric.buckets,
        window_order_direction=metric.order_direction.lower(),
        window_default_value=metric.default_value,
        window_frame_preceding=metric.frame.preceding if metric.frame is not None else None,
        window_over_reaggregate=over_reaggregate,
    )


def resolve_derived_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a derived metric to its combined expression."""
    from orionbelt.compiler.resolution import ResolvedMeasure

    formula = metric.expression

    # Extract and resolve each component measure
    component_names = find_measure_refs(formula or "")
    for comp_name in component_names:
        if comp_name not in ctx.result.metric_components:
            comp = resolver._resolve_measure(ctx, comp_name)
            if comp:
                ctx.result.metric_components[comp_name] = comp

    # Parse the formula into an AST tree
    try:
        tokens = tokenize_metric_formula(formula or "")
        parsed_expr = parse_expression(tokens)
    except Exception as exc:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC_EXPRESSION",
                message=f"Metric '{name}' has invalid expression: {exc}",
                path=f"metrics.{name}.expression",
            )
        )
        return None

    return ResolvedMeasure(
        name=name,
        aggregation="",
        expression=parsed_expr,
        component_measures=component_names,
        is_expression=True,
    )


def resolve_cumulative_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a cumulative metric referencing an existing measure."""
    from orionbelt.compiler.resolution import ResolvedMeasure

    if metric.measure is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"Cumulative metric '{name}' missing required 'measure' field",
                path=f"metrics.{name}",
            )
        )
        return None
    if metric.time_dimension is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"Cumulative metric '{name}' missing required 'timeDimension' field",
                path=f"metrics.{name}",
            )
        )
        return None

    # A reaggregate metric as the base: its values exist only once the
    # reaggregate pass has run, so the window is computed after it, over the
    # finished rows or, past a time filter, the query planned without it.
    base_metric = ctx.model.metrics.get(metric.measure)
    over_reaggregate = base_metric is not None and base_metric.type is MetricType.REAGGREGATE
    base_measure = ctx.model.effective_measures.get(metric.measure)
    if base_measure is None and not over_reaggregate:
        ctx.errors.append(_metric_input_error("Cumulative", name, metric.measure, ctx))
        return None

    # Validate timeDimension is a known dimension
    dim = ctx.model.dimensions.get(metric.time_dimension)
    if dim is None:
        ctx.errors.append(
            SemanticError(
                code="UNKNOWN_DIMENSION",
                message=(
                    f"Cumulative metric '{name}' references unknown "
                    f"timeDimension '{metric.time_dimension}'"
                ),
                path=f"metrics.{name}.timeDimension",
            )
        )
        return None

    # Without its timeDimension selected, the metric is evaluated as of one
    # period (``cumulative_wrap``). A rolled-up query has subtotal rows, which
    # have no single group to evaluate it for.
    dim_names = {d.name for d in ctx.result.dimensions}
    if over_reaggregate and metric.time_dimension not in dim_names:
        ctx.errors.append(
            SemanticError(
                code="CUMULATIVE_TIME_DIMENSION_NOT_IN_SELECT",
                message=(
                    f"Cumulative metric '{name}' over the reaggregate metric "
                    f"'{metric.measure}' requires timeDimension '{metric.time_dimension}' "
                    f"to be in the query's selected dimensions"
                ),
                path=f"metrics.{name}.timeDimension",
                hint="Select the time dimension; as of one period is not available here.",
            )
        )
        return None
    if metric.time_dimension not in dim_names and ctx.result.grouping is not None:
        ctx.errors.append(
            SemanticError(
                code="CUMULATIVE_TIME_DIMENSION_NOT_IN_SELECT",
                message=(
                    f"Cumulative metric '{name}' requires timeDimension "
                    f"'{metric.time_dimension}' to be in the query's selected dimensions "
                    f"under grouping '{ctx.result.grouping.value}'"
                ),
                path=f"metrics.{name}.timeDimension",
                hint=(
                    "Select the time dimension, or drop the grouping to evaluate the "
                    "metric as of one period."
                ),
            )
        )
        return None

    # A span window is evaluated per shown period from the measure's rows: it
    # needs the period, and a rolled-up subtotal row has none.
    if metric.window_span is not None and (
        metric.time_dimension not in dim_names or ctx.result.grouping is not None
    ):
        ctx.errors.append(
            SemanticError(
                code="WINDOW_SPAN_NOT_SUPPORTED",
                message=(
                    f"Cumulative metric '{name}' has a windowSpan, which is evaluated "
                    f"for each period of '{metric.time_dimension}': select it, "
                    "without ROLLUP / CUBE"
                ),
                path=f"metrics.{name}.windowSpan",
            )
        )
        return None

    # Validate partitionBy dimensions
    if not resolver._validate_partition_dimensions(
        ctx, name, metric.partition_by, "metrics.{}.partitionBy"
    ):
        return None

    # Resolve the base measure as a component (reuse existing resolution)
    if metric.measure not in ctx.result.metric_components:
        comp = (
            resolver._resolve_metric(ctx, metric.measure, base_metric)
            if over_reaggregate and base_metric is not None
            else resolver._resolve_measure(ctx, metric.measure)
        )
        if comp:
            ctx.result.metric_components[metric.measure] = comp

    # The cumulative metric's expression is a placeholder ColumnRef to the base measure
    # The actual window function is built during the cumulative_wrap phase
    return ResolvedMeasure(
        name=name,
        aggregation=base_measure.aggregation if base_measure is not None else "",
        expression=ColumnRef(name=metric.measure),
        is_expression=True,
        component_measures=[metric.measure],
        is_cumulative=True,
        cumulative_over_reaggregate=over_reaggregate,
        cumulative_measure=metric.measure,
        cumulative_time_dimension=metric.time_dimension,
        cumulative_type=metric.cumulative_type,
        cumulative_window=metric.window,
        cumulative_grain_to_date=metric.grain_to_date,
        cumulative_window_span=metric.window_span,
        cumulative_partition_by=list(metric.partition_by),
    )


def resolve_reaggregate_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a reaggregate metric to a placeholder over its measure.

    The planner projects an aggregate NULL under the metric's name, which the
    components pass types. That value is not the metric: ``reaggregate_wrap``
    replaces it with the second stage, computed over a scan of its own at the
    query grain plus the ``per`` dimensions.

    ``measure`` may itself be a reaggregate metric: the scan plans it as a
    query of its own too, two stages inside the first.

    The base measure is deliberately not a component of this query, and the
    placeholder reads none of its columns. Its ``total``, ``grain``,
    ``filterContext`` and deduplication belong to that scan, which plans the
    measure as a query of its own; as a component here, every wrapper of the
    outer query would compute it too, at the wrong grain, and refuse what the
    scan answers (a ``FIXED`` grain the query's dimensions do not cover, a
    total on a deduplicated measure). Shared with a formula that reads the
    measure itself, those wrappers would take the placeholder for a metric
    over it. The CFL planner places the metric on its measure's leg by
    ``reaggregate_measure``.
    """
    from orionbelt.compiler.resolution import ResolvedMeasure

    path = f"metrics.{name}"
    if metric.measure is None or metric.aggregation is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"Reaggregate metric '{name}' needs 'measure' and 'aggregation'",
                path=path,
            )
        )
        return None
    if ctx.model.reaggregated_measure(metric.measure) is None:
        ctx.errors.append(
            SemanticError(
                code="UNKNOWN_MEASURE",
                message=(
                    f"Reaggregate metric '{name}' references unknown measure '{metric.measure}'"
                ),
                path=f"{path}.measure",
            )
        )
        return None
    # A rolled-up query has subtotal rows, each needing a second stage over its
    # own finer groups; one scan at one grain cannot answer them.
    if ctx.result.grouping is not None:
        ctx.errors.append(
            SemanticError(
                code="REAGGREGATE_WITH_ROLLUP",
                message=(
                    f"Reaggregate metric '{name}' cannot be computed under grouping "
                    f"'{ctx.result.grouping.value}'"
                ),
                path="select.measures",
                hint="Drop the grouping, or select the metric in a query of its own.",
            )
        )
        return None

    # Not with ``population: dimension``: each group still has one value, but
    # the metric lists every member, those without rows too, so it changes
    # which rows the query returns and is no no-op.
    if metric.population is not ReaggregatePopulation.DIMENSION and all(
        reaggregate_per_covered(
            ctx.model, reaggregate_per_ref(ctx.model, entry), ctx.result.dimensions
        )
        for entry in metric.per
    ):
        ctx.result.warnings.append(
            warning(
                WarningCode.REAGGREGATE_NO_OP,
                (
                    f"Every 'per' dimension of reaggregate metric '{name}' is already in the "
                    f"query at its grain or a finer one, so each group has one value of "
                    f"'{metric.measure}' and the metric equals {metric.aggregation.value} "
                    f"of that one value."
                ),
                path=f"{path}.per",
            )
        )

    return ResolvedMeasure(
        name=name,
        aggregation=metric.aggregation.value,
        expression=FunctionCall(name="MAX", args=[Literal(value=None)]),
        is_expression=True,
        is_reaggregate=True,
        reaggregate_measure=metric.measure,
        reaggregate_per=list(metric.per),
        reaggregate_aggregation=metric.aggregation,
        reaggregate_members=metric.population is ReaggregatePopulation.DIMENSION,
    )


def resolve_pop_metric(
    resolver: QueryResolver, ctx: _ResolutionContext, name: str, metric: Metric
) -> ResolvedMeasure | None:
    """Resolve a period-over-period metric."""
    from orionbelt.compiler.resolution import ResolvedMeasure

    if metric.period_over_period is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"PoP metric '{name}' missing required 'periodOverPeriod' field",
                path=f"metrics.{name}",
            )
        )
        return None
    if metric.expression is None:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC",
                message=f"PoP metric '{name}' missing required 'expression' field",
                path=f"metrics.{name}",
            )
        )
        return None

    pop = metric.period_over_period

    # Validate timeDimension is a known dimension
    dim = ctx.model.dimensions.get(pop.time_dimension)
    if dim is None:
        ctx.errors.append(
            SemanticError(
                code="POP_UNKNOWN_TIME_DIMENSION",
                message=(
                    f"Period-over-period metric '{name}' references unknown "
                    f"time dimension '{pop.time_dimension}'"
                ),
                path=f"metrics.{name}.periodOverPeriod.timeDimension",
            )
        )
        return None

    # Validate timeDimension is in the query's selected dimensions
    dim_names = {d.name for d in ctx.result.dimensions}
    if pop.time_dimension not in dim_names:
        ctx.errors.append(
            SemanticError(
                code="POP_TIME_DIMENSION_NOT_IN_SELECT",
                message=(
                    f"Period-over-period metric '{name}' requires time dimension "
                    f"'{pop.time_dimension}' to be in the query's selected dimensions"
                ),
                path=f"metrics.{name}.periodOverPeriod.timeDimension",
                hint=f"Add '{pop.time_dimension}' to select.dimensions.",
                context={"metric": name, "timeDimension": pop.time_dimension},
            )
        )
        return None

    # Validate offset is non-zero
    if pop.offset == 0:
        ctx.errors.append(
            SemanticError(
                code="POP_INVALID_OFFSET",
                message=(
                    f"Period-over-period metric '{name}' has offset=0 "
                    f"(must be non-zero, e.g. -1 for previous period)"
                ),
                path=f"metrics.{name}.periodOverPeriod.offset",
            )
        )
        return None

    # Resolve the expression (same as derived — parse {[Measure Name]} refs)
    component_names = find_measure_refs(metric.expression)

    # PoP comparison logic only supports single-measure expressions
    if len(component_names) > 1:
        ctx.errors.append(
            SemanticError(
                code="POP_MULTI_MEASURE_NOT_SUPPORTED",
                message=(
                    f"Period-over-period metric '{name}' references multiple measures "
                    f"({', '.join(component_names)}). PoP comparison currently supports "
                    f"only single-measure expressions."
                ),
                path=f"metrics.{name}.expression",
            )
        )
        return None

    for comp_name in component_names:
        if comp_name not in ctx.result.metric_components:
            comp = resolver._resolve_measure(ctx, comp_name)
            if comp:
                ctx.result.metric_components[comp_name] = comp

    try:
        tokens = tokenize_metric_formula(metric.expression)
        parsed_expr = parse_expression(tokens)
    except Exception as exc:
        ctx.errors.append(
            SemanticError(
                code="INVALID_METRIC_EXPRESSION",
                message=f"Metric '{name}' has invalid expression: {exc}",
                path=f"metrics.{name}.expression",
            )
        )
        return None

    # Use the first component measure as the base (for single-measure PoP)
    pop_base = component_names[0] if component_names else None

    return ResolvedMeasure(
        name=name,
        aggregation="",
        expression=parsed_expr,
        component_measures=component_names,
        is_expression=True,
        is_pop=True,
        pop_base_measure=pop_base,
        pop_time_dimension=pop.time_dimension,
        pop_grain=pop.grain,
        pop_offset=pop.offset,
        pop_offset_grain=pop.offset_grain,
        pop_comparison=pop.comparison,
    )
