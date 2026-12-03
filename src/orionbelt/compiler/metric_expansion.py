# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Expanding a metric's ``{[Name]}`` placeholders into the values they name.

A metric formula parses to an AST whose leaves are table-less ``ColumnRef``
nodes carrying component names. Turning that into SQL means replacing each leaf
with the component's value — its aggregate for the star planner, a CTE column
for the wrappers that computed it earlier.

Two rules make that replacement correct, and both are the reason this lives in
one place rather than being re-derived per pass:

* A component that is itself a **derived** metric is expanded *recursively*.
  Substituting one level only left the inner metric's own placeholders in the
  output as bare column names, which no engine can bind.
* A component that is a **cumulative**, **window**, **period-over-period** or
  **reaggregate** metric is not. Those are computed by their own wrapper, which projects the
  value under the component's name in a CTE beneath the current query, so the
  reference has to survive as a name for that wrapper to resolve.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import ColumnRef, Expr
from orionbelt.compiler.expr_rewrite import map_column_refs
from orionbelt.compiler.type_resolver import (
    apply_exact_statistic,
    apply_float_input,
    resolve_metric_data_type,
)
from orionbelt.models.semantic import SemanticModel

if TYPE_CHECKING:
    from orionbelt.compiler.resolution import ResolvedMeasure
    from orionbelt.dialect.base import Dialect


def expand_metric_expression(
    expr: Expr,
    components: Mapping[str, ResolvedMeasure],
    value_of: Callable[[ResolvedMeasure], Expr],
    _seen: frozenset[str] = frozenset(),
) -> Expr:
    """Replace every component placeholder in *expr* with its value.

    *value_of* supplies the value for a component the expansion stops at: the
    star planner passes the component's aggregate expression, a wrapper passes
    the CTE column it projected. Nested derived metrics are expanded first, so
    *value_of* only ever sees a measure or a wrapper-computed metric.

    *_seen* guards a metric that reaches itself. The parser cannot express one
    (a reference must name a metric already defined above it), so this only
    keeps a hand-built model from hanging the compiler.
    """

    def visit(ref: ColumnRef) -> Expr:
        if ref.table is not None:
            return ref
        component = components.get(ref.name)
        if component is None:
            return ref
        if component.is_derived_metric:
            if ref.name in _seen:
                return ref
            return expand_metric_expression(
                component.expression, components, value_of, _seen | {ref.name}
            )
        return value_of(component)

    return map_column_refs(expr, visit)


def metric_leaf_measure_names(
    measure: ResolvedMeasure,
    components: Mapping[str, ResolvedMeasure],
) -> list[str]:
    """Names of the *measures* a metric ultimately reads.

    Goes one step further than :func:`metric_leaf_components`: a cumulative,
    window, or period-over-period component resolves to the base measure it is
    computed over, since that is the measure a caller checking against the model
    cares about. ``fanout`` is that caller — a metric's window component is not
    in ``effective_measures``, so stopping at its name skipped the base measure
    entirely and the query's row multiplication went unreported.

    A name the resolver never put in *components* is kept as-is rather than
    dropped, so an incomplete map cannot silently shrink the checked set.
    """
    out: list[str] = []
    seen: set[str] = set()

    def walk(current: ResolvedMeasure) -> None:
        for name in current.component_measures:
            if name in seen:
                continue
            seen.add(name)
            component = components.get(name)
            if component is None:
                out.append(name)
            elif component.is_derived_metric:
                walk(component)
            elif component.component_measures:
                # Wrapper-computed: recurse into whichever measure it wraps.
                walk(component)
            else:
                out.append(name)

    walk(measure)
    return out


def metric_leaf_components(
    measure: ResolvedMeasure,
    components: Mapping[str, ResolvedMeasure],
) -> list[ResolvedMeasure]:
    """Components *measure* ultimately reads, following nested derived metrics.

    Stops at the same boundary :func:`expand_metric_expression` does: a measure,
    or a metric a wrapper computes. Order is first-seen, so callers that project
    these get a stable column order.
    """
    out: list[ResolvedMeasure] = []
    seen: set[str] = set()

    def walk(current: ResolvedMeasure) -> None:
        for name in current.component_measures:
            component = components.get(name)
            if component is None or name in seen:
                continue
            seen.add(name)
            if component.is_derived_metric:
                walk(component)
            else:
                out.append(component)

    walk(measure)
    return out


def exact_components(
    model: SemanticModel,
    dialect: Dialect | None,
    value_of: Callable[[ResolvedMeasure], Expr],
) -> Callable[[ResolvedMeasure], Expr]:
    """*value_of*, reading a measure's variance and doubles as its own column does.

    For the passes that inline a component's aggregate into the formula,
    without the measure's cast, which would round it first. Read bare, a
    component skipped two rewrites its own column gets, which keep every digit
    a double has: Dremio's exact ``variance`` and ``stddev``
    (:func:`apply_exact_statistic`; its standard deviation of 10^9 + 0..9 was 0
    in a metric), and a ``float`` measure's sum or average taken over doubles
    (:func:`apply_float_input`; an integer sum past 9.2e18 wrapped on
    ClickHouse and Dremio).

    The others are left out, since a formula computes on with what they keep:
    the exact ``AVG`` stops at the measure's own places, so the average of 1,
    1 and 2 times 3 came back 3.99, where a double reads 4; and Dremio divides
    the ``DECIMAL(38, 0)`` an integer ``SUM`` is widened to at 6 places, so
    2 / 600,000 came back 0.0000030000.
    """

    def exact(component: ResolvedMeasure) -> Expr:
        value = value_of(component)
        measure = model.effective_measures.get(component.name)
        if measure is None or dialect is None:
            return value
        value = apply_exact_statistic(value, measure, dialect, model)
        return apply_float_input(value, measure, model.settings, dialect, model)

    return exact


def metric_over_components(
    metric: ResolvedMeasure,
    components: dict[str, ResolvedMeasure],
    measure_ref: Callable[[str], Expr],
    model: SemanticModel,
    dialect: Dialect,
) -> Expr:
    """Rebuild a metric's expression from its components' finished values.

    The planner inlines each component's aggregate into the metric's column,
    which is right only while every component belongs in that column. A pass
    that computes one somewhere else - ``grain_dedup`` in a deduplicated CTE,
    ``filter_wrap`` in a differently filtered one - has to re-expand the formula
    instead, reading each component from whichever CTE holds it via
    *measure_ref*. Nested derived metrics are expanded on the way, exactly as
    the planner expands them, and the declared ``dataType`` cast is reapplied as
    ``star.py`` applies it, since the column it wrapped no longer exists.
    """
    expr = expand_metric_expression(
        metric.expression, components, lambda comp: measure_ref(comp.name)
    )
    metric_def = model.metrics.get(metric.name)
    if metric_def is None:
        return expr
    result_type = resolve_metric_data_type(metric_def, model.settings)
    return dialect.cast_to_obml_type(expr, result_type) if result_type else expr
