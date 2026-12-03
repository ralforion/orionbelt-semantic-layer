# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Compiler pass ordering and feature-compatibility matrix.

Covers ``compiler/passes.py``: the declared pass order, the totals
incompatibility metadata, and :func:`evaluate_compatibility` across the
combinations of grouping / totals / PoP / cumulative / window that the
pipeline previously handled with inline ``if`` blocks. The end-to-end SQL
equality is covered by the existing drift and compilation tests; these
tests lock the orchestration contract itself.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from orionbelt.compiler.passes import (
    PASS_COLUMN_ORDER,
    PASS_CUMULATIVE,
    PASS_FILL,
    PASS_FILTER_CONTEXT,
    PASS_GRAIN_DEDUP,
    PASS_HAVING_CLEANUP,
    PASS_HAVING_WINDOW,
    PASS_LATE_WINDOW,
    PASS_ORDER_ONLY,
    PASS_PERIOD_OVER_PERIOD,
    PASS_REAGGREGATE,
    PASS_REAGGREGATE_COMPONENTS,
    PASS_TOTALS,
    PASS_WINDOW,
    build_default_passes,
    evaluate_compatibility,
)
from orionbelt.compiler.resolution import ResolvedQuery

_GROUPING_MARKER = "GROUPING() flag columns"
_TOTALS_MARKER = "ignored when combined"


def _resolved(**attrs: object) -> ResolvedQuery:
    """Build a stub with just the attributes the passes read.

    Accepts ``grouping`` (str or None), ``having_only_measures`` (set),
    ``dedup_measures`` / ``dedup_components`` (dicts, merged into the
    ``dedup_targets`` the real ``ResolvedQuery`` derives), ``having_filters``
    (list), and the ``has_*`` feature flags (bool). Anything unset defaults
    to off.

    ``has_window=True`` also seeds a window measure so the window pass's
    predicate (``window_pass_applies``, which inspects ``measures`` /
    ``metric_components``) sees it.
    """
    grouping = attrs.get("grouping")
    has_window = bool(attrs.get("has_window", False))
    measures = (
        [
            SimpleNamespace(
                is_window=True,
                window_over_reaggregate=False,
                is_derived_metric=False,
                component_measures=[],
                filter_context=None,
            )
        ]
        if has_window
        else []
    )
    ns = SimpleNamespace(
        grouping=SimpleNamespace(value=grouping) if grouping is not None else None,
        has_totals=attrs.get("has_totals", False),
        has_pop=attrs.get("has_pop", False),
        has_cumulative=attrs.get("has_cumulative", False),
        has_window=has_window,
        has_filter_context=attrs.get("has_filter_context", False),
        having_only_measures=attrs.get("having_only_measures") or set(),
        dedup_measures=attrs.get("dedup_measures") or {},
        dedup_components=attrs.get("dedup_components") or {},
        dedup_targets={
            **(attrs.get("dedup_measures") or {}),  # type: ignore[dict-item]
            **(attrs.get("dedup_components") or {}),  # type: ignore[dict-item]
        },
        having_filters=attrs.get("having_filters") or [],
        measures=measures,
        metric_components={},
        composite_cte=attrs.get("composite_cte"),
        dimensions=[],
        coalesce_aliases=set(),
    )
    return cast(ResolvedQuery, ns)


def test_pass_order_is_declared_once() -> None:
    names = [p.name for p in build_default_passes()]
    assert names == [
        # Takes what it needs from the plan before any wrapper rewrites it.
        PASS_REAGGREGATE_COMPONENTS,
        PASS_GRAIN_DEDUP,
        PASS_FILTER_CONTEXT,
        PASS_PERIOD_OVER_PERIOD,
        PASS_TOTALS,
        PASS_CUMULATIVE,
        PASS_WINDOW,
        # Wraps whatever the wrappers before it built.
        PASS_REAGGREGATE,
        # Windows over a reaggregate metric, over the rows it finished.
        PASS_LATE_WINDOW,
        # Adds the empty periods to the rows the query computed.
        PASS_FILL,
        # Runs after every wrapper: the filtering query it adds needs all of
        # their aliases in scope at once.
        PASS_HAVING_WINDOW,
        # Sorts the finished rows by a measure the query does not return,
        # while a HAVING-only measure is still a column to sort by.
        PASS_ORDER_ONLY,
        PASS_HAVING_CLEANUP,
        # Puts the measures of the projection the query returns in its order.
        PASS_COLUMN_ORDER,
    ]


def test_totals_incompatibility_metadata() -> None:
    totals = next(p for p in build_default_passes() if p.name == PASS_TOTALS)
    assert totals.incompatible_with == frozenset({PASS_PERIOD_OVER_PERIOD, PASS_CUMULATIVE})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"has_pop": True},
        {"has_cumulative": True},
        {"has_window": True},
    ],
)
def test_grouping_with_any_aggregate_feature_warns(kwargs: dict[str, bool]) -> None:
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(grouping="rollup", **kwargs), passes)
    assert any(_GROUPING_MARKER in w.message for w in result.warnings)


def test_grouping_with_totals_keeps_the_flags() -> None:
    """The totals wrapper carries the GROUPING() flags through."""
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(grouping="rollup", has_totals=True), passes)
    assert not any(_GROUPING_MARKER in w.message for w in result.warnings)


def test_grouping_alone_does_not_warn() -> None:
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(grouping="rollup"), passes)
    assert result.warnings == []
    assert result.suppressed == frozenset()


@pytest.mark.parametrize("conflict", ["has_pop", "has_cumulative"])
def test_totals_suppressed_when_combined_with_pop_or_cumulative(conflict: str) -> None:
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(has_totals=True, **{conflict: True}), passes)
    assert result.suppressed == frozenset({PASS_TOTALS})
    assert any(_TOTALS_MARKER in w.message for w in result.warnings)


def test_totals_alone_is_not_suppressed() -> None:
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(has_totals=True), passes)
    assert result.suppressed == frozenset()
    assert result.warnings == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"has_pop": True},
        {"has_cumulative": True},
        {"has_window": True},
        {"has_filter_context": True},
    ],
)
def test_no_warnings_without_grouping_or_totals_conflict(kwargs: dict[str, bool]) -> None:
    passes = build_default_passes()
    result = evaluate_compatibility(_resolved(**kwargs), passes)
    assert result.warnings == []
    assert result.suppressed == frozenset()


def test_warning_order_grouping_before_totals() -> None:
    """When both rules fire, the grouping advisory precedes the totals notice."""
    passes = build_default_passes()
    result = evaluate_compatibility(
        _resolved(grouping="rollup", has_totals=True, has_pop=True), passes
    )
    assert len(result.warnings) == 2
    assert _GROUPING_MARKER in result.warnings[0].message
    assert _TOTALS_MARKER in result.warnings[1].message
    assert result.suppressed == frozenset({PASS_TOTALS})


@pytest.mark.parametrize(
    ("name", "flag"),
    [
        (PASS_FILTER_CONTEXT, "has_filter_context"),
        (PASS_PERIOD_OVER_PERIOD, "has_pop"),
        (PASS_TOTALS, "has_totals"),
        (PASS_CUMULATIVE, "has_cumulative"),
    ],
)
def test_applies_predicates_track_flags(name: str, flag: str) -> None:
    # The window pass uses a richer predicate (it also fires when a derived
    # metric transitively references a window metric); it is covered by the
    # window/trend integration tests rather than this flag-based stub.
    pass_ = next(p for p in build_default_passes() if p.name == name)
    assert pass_.applies(_resolved(**{flag: True})) is True
    assert pass_.applies(_resolved()) is False


def test_having_cleanup_applies_on_having_only_measures() -> None:
    cleanup = next(p for p in build_default_passes() if p.name == PASS_HAVING_CLEANUP)
    assert cleanup.applies(_resolved(having_only_measures={"revenue"})) is True
    assert cleanup.applies(_resolved()) is False
