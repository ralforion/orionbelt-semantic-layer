# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Core semantic model types: facts, dimensions, measures, metrics, relationships."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import cache
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

from pydantic import (
    BaseModel,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    field_validator,
    model_validator,
)

from orionbelt.models.expressions import (
    find_placeholders,
    find_qualified_refs,
)
from orionbelt.models.types import parse_data_type


class DataType(StrEnum):
    """An OBML value type.

    ``float`` is a binary floating-point number, ``decimal`` an exact one: a
    money column or a measure summing one. The compiler aligns, pads and
    defaults the two alike; ``decimal`` additionally renders as an exact
    ``DECIMAL`` wherever an abstract type becomes a SQL type.
    """

    STRING = "string"
    JSON = "json"
    INT = "int"
    FLOAT = "float"
    DECIMAL = "decimal"
    DATE = "date"
    TIME = "time"
    TIME_TZ = "time_tz"
    TIMESTAMP = "timestamp"
    TIMESTAMP_TZ = "timestamp_tz"
    BOOLEAN = "boolean"


class AggregationType(StrEnum):
    SUM = "sum"
    COUNT = "count"
    COUNT_DISTINCT = "count_distinct"
    AVG = "avg"
    MIN = "min"
    MAX = "max"
    ANY_VALUE = "any_value"
    MEDIAN = "median"
    PERCENTILE_CONT = "percentile_cont"
    PERCENTILE_DISC = "percentile_disc"
    FIRST = "first"
    LAST = "last"
    MODE = "mode"
    LISTAGG = "listagg"
    # Statistical aggregates (v2.6+) — spread, association, regression
    STDDEV = "stddev"
    STDDEV_POP = "stddev_pop"
    VARIANCE = "variance"
    VAR_POP = "var_pop"
    CORR = "corr"
    COVAR_POP = "covar_pop"
    COVAR_SAMP = "covar_samp"
    REGR_SLOPE = "regr_slope"
    REGR_INTERCEPT = "regr_intercept"
    # Vendor delegation (v2.7.7+) — emit ``MEASURE(...)`` and let the engine
    # resolve the aggregation via its metric-view machinery: of the one column
    # in ``columns``, the metric view's measure column, else of the measure's
    # own name. Only Databricks Metric Views accept this; every other dialect
    # raises UNSUPPORTED_AGGREGATION_FOR_DIALECT. ``AGG`` and ``AGGREGATE`` are
    # accepted as aliases on input via the normalizing validator. Snowflake
    # Semantic Views use a different construct (``SEMANTIC_VIEW(...)``);
    # publishing into Snowflake is not in scope here.
    MEASURE = "measure"


# Aggregations that take two columns. Compiled to ``AGG(col_a, col_b)`` —
# the order in ``Measure.columns`` is significant.
TWO_COLUMN_AGGREGATIONS: frozenset[str] = frozenset(
    {
        AggregationType.CORR.value,
        AggregationType.COVAR_POP.value,
        AggregationType.COVAR_SAMP.value,
        AggregationType.REGR_SLOPE.value,
        AggregationType.REGR_INTERCEPT.value,
    }
)

# Aggregations that require exactly one column.
SINGLE_COLUMN_STATISTICAL_AGGREGATIONS: frozenset[str] = frozenset(
    {
        AggregationType.STDDEV.value,
        AggregationType.STDDEV_POP.value,
        AggregationType.VARIANCE.value,
        AggregationType.VAR_POP.value,
    }
)


#: Aggregations that take a ``percentile`` fraction.
PERCENTILE_AGGREGATIONS: frozenset[str] = frozenset(
    {AggregationType.PERCENTILE_CONT.value, AggregationType.PERCENTILE_DISC.value}
)

#: The most decimal places a ``percentile`` may have. Positions in the sorted
#: values are worked out in 64-bit integers from the fraction as a ratio of
#: ``10 ** places``, which this keeps far from overflowing.
PERCENTILE_MAX_PLACES = 9


def check_percentile(aggregation: str, percentile: float | None) -> None:
    """Refuse a ``percentile`` that is missing, stray, or not a usable fraction."""
    if aggregation not in PERCENTILE_AGGREGATIONS:
        if percentile is not None:
            raise ValueError(
                "'percentile' is only valid with aggregation 'percentile_cont' or 'percentile_disc'"
            )
        return
    if percentile is None:
        raise ValueError(f"Aggregation '{aggregation}' requires 'percentile' (e.g. 0.9)")
    if isinstance(percentile, bool) or not 0 < percentile < 1:
        raise ValueError(f"'percentile' must be between 0 and 1 (exclusive), got {percentile}")
    exponent = Decimal(str(percentile)).as_tuple().exponent
    if isinstance(exponent, int) and -exponent > PERCENTILE_MAX_PLACES:
        raise ValueError(
            f"'percentile' takes at most {PERCENTILE_MAX_PLACES} decimal places, got {percentile}"
        )


#: Aggregations that take the value at the least / greatest ``withinGroup`` key.
ORDERED_VALUE_AGGREGATIONS: frozenset[str] = frozenset(
    {AggregationType.FIRST.value, AggregationType.LAST.value}
)


class JoinType(StrEnum):
    LEFT = "left"
    INNER = "inner"
    RIGHT = "right"
    FULL = "full"


class Cardinality(StrEnum):
    MANY_TO_ONE = "many-to-one"
    ONE_TO_ONE = "one-to-one"
    MANY_TO_MANY = "many-to-many"


class TimeGrain(StrEnum):
    YEAR = "year"
    QUARTER = "quarter"
    MONTH = "month"
    WEEK = "week"
    DAY = "day"
    HOUR = "hour"
    MINUTE = "minute"
    SECOND = "second"
    #: The quarter and the year of the model's fiscal calendar, which start in
    #: ``settings.fiscalYearStartMonth``. A bucket is the period's first day.
    FISCAL_QUARTER = "fiscal_quarter"
    FISCAL_YEAR = "fiscal_year"


#: Grains whose bucket carries a time of day, which a ``date`` cannot hold.
SUB_DAY_GRAINS = frozenset({TimeGrain.HOUR, TimeGrain.MINUTE, TimeGrain.SECOND})

#: The grains every period of which is as long, in seconds.
GRAIN_SECONDS = {
    TimeGrain.SECOND: 1,
    TimeGrain.MINUTE: 60,
    TimeGrain.HOUR: 3600,
    TimeGrain.DAY: 86400,
    TimeGrain.WEEK: 604800,
}

#: The calendar grains every period of which is as many months long.
GRAIN_MONTHS = {TimeGrain.MONTH: 1, TimeGrain.QUARTER: 3, TimeGrain.YEAR: 12}

#: The fiscal grains, each a calendar grain of the same length shifted to the
#: month the fiscal year starts in.
FISCAL_GRAINS = frozenset({TimeGrain.FISCAL_QUARTER, TimeGrain.FISCAL_YEAR})
FISCAL_UNITS = frozenset(grain.value for grain in FISCAL_GRAINS)

_CALENDAR_GRAIN = {
    TimeGrain.FISCAL_QUARTER: TimeGrain.QUARTER,
    TimeGrain.FISCAL_YEAR: TimeGrain.YEAR,
}


def calendar_grain(grain: TimeGrain) -> TimeGrain:
    """The calendar grain of *grain*'s length: a fiscal quarter is three months
    long like a quarter, so counting, stepping or shifting by one is the same."""
    return _CALENDAR_GRAIN.get(grain, grain)


def calendar_unit(unit: str) -> str:
    """:func:`calendar_grain` for a grain spelled as a string."""
    return _CALENDAR_GRAIN[TimeGrain(unit)].value if unit in FISCAL_UNITS else unit


def fiscal_shift(grain: TimeGrain, start_month: int) -> int:
    """How many months a fiscal *grain*'s periods start after the calendar's.

    ``0`` when they coincide: a fiscal year starting in July has its quarters
    start in July, October, January and April, the calendar quarters.
    """
    length = 3 if calendar_grain(grain) is TimeGrain.QUARTER else 12
    return (start_month - 1) % length


#: Temporal declarations OBML can cast to. ``timestamp_tz`` and ``time_tz`` are
#: absent because the format has no cast target for them, so a dimension
#: declaring one is projected as whatever the engine's truncation returns.
CASTABLE_TEMPORAL_TYPES = frozenset({DataType.DATE, DataType.TIMESTAMP, DataType.TIME})

#: Types that carry a date, read two ways: a column must carry one to be
#: truncated to a grain at all, and a dimension's ``resultType`` must carry one
#: to hold the bucket that truncation makes.
DATE_BEARING_TYPES = frozenset({DataType.DATE, DataType.TIMESTAMP, DataType.TIMESTAMP_TZ})

#: The types whose values are numbers.
NUMBER_TYPES = frozenset({DataType.INT, DataType.FLOAT, DataType.DECIMAL})

#: The narrower set that carries a time of day as well.
_TIMESTAMP_TYPES = frozenset({DataType.TIMESTAMP, DataType.TIMESTAMP_TZ})

#: Every declaration that names a point in time, cast target or not.
_TEMPORAL_TYPES = DATE_BEARING_TYPES | {DataType.TIME, DataType.TIME_TZ}


def result_type_holds_grain(grain: TimeGrain, declared: DataType) -> bool:
    """Whether a dimension declaring *declared* can carry a bucket of *grain*.

    A temporal ``resultType`` is emitted as a CAST around the truncation, and
    that cast sits in the GROUP BY as well as in the projection. A declaration
    narrower than the grain therefore does not relabel the column, it merges
    buckets and changes the measures, silently, because nothing about it is a
    SQL error. A grain always carries a date, so ``time`` never holds one; a
    sub-day bucket carries a time of day as well, which a ``date`` drops.

    The wide direction is harmless and allowed: a month grain declared
    ``timestamp`` is a date at midnight, and carrying the zeros costs nothing.

    A non-temporal declaration holds anything: it is not cast at all, so no part
    of the bucket is dropped, and MySQL's month grain is a ``DATE_FORMAT`` --
    a string by construction. A temporal one is held to the rule whether or not
    OBML can cast to it: ``time_tz`` is not a cast target, so it merges no
    buckets, but a dimension declaring it over a grain answers a date-bearing
    value under a label that cannot describe one.

    One rule with two readers, because a grain reaches a dimension two ways: the
    model validator checks what a dimension declares, and the query resolver
    checks the grain a ``dimension:grain`` override names, which the model never
    saw.
    """
    if declared not in _TEMPORAL_TYPES:
        return True
    allowed = _TIMESTAMP_TYPES if grain in SUB_DAY_GRAINS else DATE_BEARING_TYPES
    return declared in allowed


#: Grains from finest to coarsest. A week sits between day and month, but it
#: nests in neither month nor quarter nor year. A fiscal grain ranks with the
#: calendar grain of its length (:func:`grain_rank`).
_GRAIN_ORDER = (
    TimeGrain.SECOND,
    TimeGrain.MINUTE,
    TimeGrain.HOUR,
    TimeGrain.DAY,
    TimeGrain.WEEK,
    TimeGrain.MONTH,
    TimeGrain.QUARTER,
    TimeGrain.YEAR,
)


def grain_rank(grain: TimeGrain) -> int:
    """*grain*'s place from finest (0) to coarsest; a fiscal grain shares its
    calendar grain's place, being as long."""
    return _GRAIN_ORDER.index(calendar_grain(grain))


def _months(grain: TimeGrain, start_month: int) -> tuple[int, int] | None:
    """A month-based grain's period length in months and the month (0 = January)
    its periods start on, modulo that length; ``None`` for a grain finer than a
    month or a week."""
    length = GRAIN_MONTHS.get(calendar_grain(grain))
    if length is None:
        return None
    shift = fiscal_shift(grain, start_month) if grain in FISCAL_GRAINS else 0
    return length, shift


def grain_derives(requested: TimeGrain, held: TimeGrain, start_month: int = 1) -> bool:
    """Whether buckets of *requested* can be read from values that hold *held*.

    A column of month starts answers a quarter or a year: each is a set of
    whole months. It cannot answer a day or a week: truncating a month start
    to a day returns the month start, under a label that says day, one row
    per month where the query asked for one per day. A week is no set of whole
    months either, and a month is no set of whole weeks (a week spans two), so
    weeks derive only weeks, and a week bucket only from a grain finer than it.

    A fiscal grain (*start_month* is the month its year starts in) is a set of
    whole months, and of whole calendar quarters only when its quarters start
    in a calendar quarter's month: a fiscal year starting in July is four
    calendar quarters, one starting in February is not. Likewise a fiscal year
    is a calendar year only when it starts in January.
    """
    if TimeGrain.WEEK in (requested, held):
        return requested == held or (
            requested is TimeGrain.WEEK and grain_rank(held) < grain_rank(requested)
        )
    asked, holding = _months(requested, start_month), _months(held, start_month)
    if asked is None or holding is None:
        # A day or finer on either side: a finer value answers any coarser grain.
        return grain_rank(requested) >= grain_rank(held)
    (asked_length, asked_start), (held_length, held_start) = asked, holding
    return asked_length % held_length == 0 and (asked_start - held_start) % held_length == 0


def held_grain_cost(grain: TimeGrain, held: TimeGrain) -> str:
    """Why *grain* cannot be read from values holding *held*, and what to ask
    for instead: the tail of a ``GRAIN_FINER_THAN_DECLARED`` message."""
    asked, holding = _label(grain), _label(held)
    if TimeGrain.WEEK in (grain, held) or grain_rank(grain) >= grain_rank(held):
        # A week, or a grain as coarse but not made of whole periods of *held*.
        why = (
            f"a {asked} is no set of whole {holding}s, so a '{held.value}' "
            f"value would land in one '{grain.value}' bucket it only partly belongs to."
        )
    else:
        why = (
            f"truncating a '{held.value}' value to a {asked} returns it "
            f"unchanged, one row per {holding} labelled as a {asked}."
        )
    return (
        f"{why} Ask for '{held.value}' or a grain it divides into, or use the "
        f"column the values were truncated from."
    )


def _label(grain: TimeGrain) -> str:
    """*grain* in a sentence: ``fiscal quarter`` for ``fiscal_quarter``."""
    return grain.value.replace("_", " ")


#: ``date_trunc('<grain>', ...)`` at the start of an expression.
_TRUNCATION = re.compile(r"\s*date_trunc\s*\(\s*'(\w+)'\s*,", re.IGNORECASE)


def _closing_parenthesis(expression: str, opening: int) -> int | None:
    """The index of the parenthesis closing the one at *opening*, ``None`` when
    it never closes. String literals and ``{Column}`` / ``{[Object].[Column]}``
    references are skipped whole, as ``find_function_calls`` skips them: a
    column named ``Order Date)`` is a name, not a parenthesis."""
    depth = 0
    quote: str | None = None
    position = opening
    while position < len(expression):
        char = expression[position]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "{":
            end = expression.find("}", position)
            if end == -1:
                return None
            position = end
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return position
        position += 1
    return None


def truncation_grain(expression: str) -> TimeGrain | None:
    """The grain of an expression that is one ``date_trunc('<grain>', ...)`` call.

    Only the whole expression counts: ``date_trunc('month', d) + INTERVAL 1 DAY``
    is no month start, so its call has to close at the expression's end.
    Parentheses around the whole expression change nothing and are looked
    through: ``(date_trunc('month', d))`` holds months as well.
    """
    text = expression.strip()
    while text.startswith("(") and _closing_parenthesis(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    match = _TRUNCATION.match(text)
    # A fiscal grain is no unit of the expression catalog's date_trunc.
    if (
        match is None
        or match.group(1).lower() not in TimeGrain
        or match.group(1).lower() in FISCAL_UNITS
    ):
        return None
    # The match starts the expression, so its first parenthesis is the call's.
    if _closing_parenthesis(text, text.index("(")) != len(text) - 1:
        return None
    return TimeGrain(match.group(1).lower())


class ExpressionMode(StrEnum):
    """How strictly an expression's function calls are held to the catalog.

    ``permissive`` is the default and keeps the escape hatch open: a function
    the catalog does not carry is emitted verbatim, with a warning naming it,
    so an author can see what ties the model to a particular engine. A model
    that has to run anywhere sets ``portable`` and those calls become errors.
    """

    PERMISSIVE = "permissive"
    PORTABLE = "portable"


class WeekStart(StrEnum):
    """Which day a week begins on, for week truncation.

    ISO 8601 says Monday, and that is the default. Retail calendars in the US
    commonly start on Sunday, and a model pinned to Monday would disagree with
    every other tool that customer uses, so it is a model-level setting rather
    than a constant.
    """

    MONDAY = "monday"
    SUNDAY = "sunday"


class RepeatedDSTHour(StrEnum):
    """How the hour the clocks go back over is grouped, at the hour and finer.

    In that hour a zone's clocks show each time twice: Berlin's show 02:30 at
    00:30 and at 01:30 UTC. ``merge``, the default, groups a time by the clock
    time it shows, so each is one row, labelled with its first offset, as the
    day it is in is one day. ``separate`` groups it by the moment it is, so each
    is two rows, ``02:30+02:00`` and ``02:30+01:00``. Only a ``timestamp_tz``
    can be told apart: a ``timestamp`` holds no offset, so its two 02:30s are
    one value either way.
    """

    MERGE = "merge"
    SEPARATE = "separate"


class NumClass(StrEnum):
    CATEGORICAL = "categorical"
    ADDITIVE = "additive"
    NON_ADDITIVE = "non-additive"


class MetricType(StrEnum):
    DERIVED = "derived"
    CUMULATIVE = "cumulative"
    PERIOD_OVER_PERIOD = "period_over_period"
    WINDOW = "window"
    REAGGREGATE = "reaggregate"


class WindowFunctionKind(StrEnum):
    """SQL window-function family for ``MetricType.WINDOW``.

    Ranking, offsetting and positional functions read one row each. The
    aggregating ones (``sum``, ``avg``, ``min``, ``max``, ``count``) read a
    ``frame`` of the result's rows: a moving aggregate over the rows the query
    returns, ordered by time, where ``MetricType.CUMULATIVE`` windows count
    calendar periods.
    """

    RANK = "rank"
    DENSE_RANK = "dense_rank"
    ROW_NUMBER = "row_number"
    NTILE = "ntile"
    LAG = "lag"
    LEAD = "lead"
    FIRST_VALUE = "first_value"
    LAST_VALUE = "last_value"
    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"
    COUNT = "count"


#: The window functions that aggregate over a ``frame`` of rows.
FRAME_WINDOW_FUNCTIONS = frozenset(
    {
        WindowFunctionKind.SUM,
        WindowFunctionKind.AVG,
        WindowFunctionKind.MIN,
        WindowFunctionKind.MAX,
        WindowFunctionKind.COUNT,
    }
)


class PeriodOverPeriodComparison(StrEnum):
    RATIO = "ratio"
    DIFFERENCE = "difference"
    PREVIOUS_VALUE = "previousValue"
    PERCENT_CHANGE = "percentChange"


class CumulativeAggType(StrEnum):
    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"
    COUNT = "count"


class ReaggregateAggType(StrEnum):
    """Second-stage aggregation of a ``reaggregate`` metric.

    Applied to the measure's per-group values, so ``avg`` is the unweighted
    mean of those values, not the row-weighted mean of the measure,
    ``median`` is the exact, continuous median of them,
    ``percentile_cont`` / ``percentile_disc`` their percentile at
    ``percentile``, and ``first`` / ``last`` the value of the earliest / latest
    group, ordered by the one time dimension in ``per``.
    """

    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"
    COUNT = "count"
    MEDIAN = "median"
    PERCENTILE_CONT = "percentile_cont"
    PERCENTILE_DISC = "percentile_disc"
    FIRST = "first"
    LAST = "last"


class ReaggregatePopulation(StrEnum):
    """Where a reaggregate metric's first-stage groups come from.

    ``facts``: the groups the measure has rows for. ``dimension``: every member
    of the ``per`` dimensions, read from their own data object; a member
    without rows takes the measure's ``defaultValue``, 0 for a count, else NULL.
    """

    FACTS = "facts"
    DIMENSION = "dimension"


class GrainToDate(StrEnum):
    YEAR = "year"
    QUARTER = "quarter"
    MONTH = "month"
    WEEK = "week"
    FISCAL_YEAR = "fiscal_year"
    FISCAL_QUARTER = "fiscal_quarter"


class GrainMode(StrEnum):
    RELATIVE = "RELATIVE"
    FIXED = "FIXED"


class FilterContextMode(StrEnum):
    RELATIVE = "RELATIVE"
    FIXED = "FIXED"


class FilterLogic(StrEnum):
    AND = "and"
    OR = "or"


class RuleType(StrEnum):
    """What a business rule is for.

    ``classification`` and ``eligibility`` rules describe members: the rows
    or groups the condition holds for. ``validation`` and ``constraint``
    rules state an invariant: the condition should hold everywhere, and an
    evaluation reports where it does not.
    """

    CLASSIFICATION = "classification"
    VALIDATION = "validation"
    CONSTRAINT = "constraint"
    ELIGIBILITY = "eligibility"


class RuleSeverity(StrEnum):
    """How serious a violated validation or constraint rule is."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ExternalConceptRelation(StrEnum):
    """How an OBML artifact relates to an external ontology concept.

    The values follow the SKOS mapping vocabulary and read in the SKOS
    direction, artifact first: ``exact`` is ``skos:exactMatch``, ``close`` is
    ``skos:closeMatch``, ``broader`` is ``skos:broadMatch`` (the external
    concept is the *broader* one, so the artifact is a narrower notion of it),
    ``narrower`` is ``skos:narrowMatch`` (the external concept is the
    *narrower* one) and ``related`` is ``skos:relatedMatch``. A measure
    ``Net Revenue`` mapped ``broader`` to ``corp:Revenue`` says corp:Revenue
    is broader than Net Revenue.
    """

    EXACT = "exact"
    CLOSE = "close"
    BROADER = "broader"
    NARROWER = "narrower"
    RELATED = "related"


class MappingJustification(StrEnum):
    """How an external concept mapping came to exist.

    ``curated`` is a human decision; ``imported`` came from another catalog
    or format (an OSI / Ossie ``maps_to_concept``); ``generated`` and
    ``inferred`` were produced by tooling, from structure or from reasoning;
    ``lexical`` rests on a name match only.
    """

    CURATED = "curated"
    IMPORTED = "imported"
    GENERATED = "generated"
    INFERRED = "inferred"
    LEXICAL = "lexical"


class CustomExtension(BaseModel):
    """Vendor-keyed extension data — opaque to OrionBelt.

    Used for preserving metadata from external formats (e.g. OSI ``ai_context``),
    governance tags, lineage information, or other vendor-specific data.
    """

    vendor: str
    data: str

    model_config = {"populate_by_name": True, "extra": "forbid"}


class RuleCondition(BaseModel):
    """One node of a rule's condition tree.

    Exactly one form per node: a comparison (``field`` + ``op`` + optional
    ``value``, the same shape as a query filter), a Boolean composition
    (``all`` / ``any`` over child nodes, ``not`` over one), or a reference to
    another rule (``rule``), which is inlined when the rule compiles. No SQL,
    no code.
    """

    field: str | None = None
    op: str | None = None
    value: Any = None
    all_: list[RuleCondition] | None = Field(None, alias="all")
    any_: list[RuleCondition] | None = Field(None, alias="any")
    not_: RuleCondition | None = Field(None, alias="not")
    rule: str | None = None

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @model_validator(mode="after")
    def _exactly_one_form(self) -> RuleCondition:
        from orionbelt.models.query import FilterOperator

        forms = [
            name
            for name, present in (
                ("field", self.field is not None),
                ("all", self.all_ is not None),
                ("any", self.any_ is not None),
                ("not", self.not_ is not None),
                ("rule", self.rule is not None),
            )
            if present
        ]
        if len(forms) != 1:
            raise ValueError(
                "a condition is exactly one of: a comparison (field + op), all, any, not, rule"
                + (f"; got {forms}" if forms else "")
            )
        if self.field is not None:
            if self.op is None:
                raise ValueError(f"comparison on '{self.field}' needs an 'op'")
            try:
                op = FilterOperator(self.op)
            except ValueError:
                raise ValueError(f"unknown operator '{self.op}'") from None
            if op in (FilterOperator.EXISTS, FilterOperator.NONEXISTS):
                raise ValueError(f"operator '{self.op}' is not allowed in a rule condition")
        elif self.op is not None or self.value is not None:
            raise ValueError("'op' and 'value' belong to a comparison (with 'field')")
        for name, children in (("all", self.all_), ("any", self.any_)):
            if children is not None and not children:
                raise ValueError(f"'{name}' needs at least one condition")
        return self

    @property
    def kind(self) -> str:
        """``comparison``, ``all``, ``any``, ``not`` or ``rule``."""
        if self.field is not None:
            return "comparison"
        if self.all_ is not None:
            return "all"
        if self.any_ is not None:
            return "any"
        if self.not_ is not None:
            return "not"
        return "rule"


class Rule(BaseModel):
    """A declarative business rule over the model's dimensions, measures and metrics.

    A rule whose condition reads only dimensions is *row-level*: it compiles
    to a WHERE predicate. One that reads a measure or metric is *aggregate*:
    it must declare the ``grain`` (dimensions) it is evaluated at and
    compiles to a query with the condition as HAVING. Rules reference other
    rules of the same level (and, for aggregate rules, the same grain);
    references form a DAG.
    """

    name: str
    type: RuleType = RuleType.CLASSIFICATION
    condition: RuleCondition
    grain: list[str] = Field(default_factory=list)
    severity: RuleSeverity | None = None
    description: str | None = None
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}


class OntologyConfig(BaseModel):
    """Model-level ontology settings: the prefixes compact concept IRIs expand with.

    ``prefixes`` maps a prefix name to an absolute namespace IRI. A mapping's
    ``concept: "corp:NetRevenue"`` expands to the namespace followed by the
    local name. The RDF, RDFS, OWL, SKOS and XSD prefixes are built in
    (:data:`orionbelt.models.concept_links.BUILTIN_PREFIXES`) and cannot be
    rebound to another namespace.
    """

    prefixes: dict[str, str] = Field(default_factory=dict)

    model_config = {"populate_by_name": True, "extra": "forbid"}


class ExternalConceptMapping(BaseModel):
    """A qualified link from an OBML artifact to a concept in an external ontology.

    Descriptive metadata only: it says what governed business concept a
    model, data object, dimension, measure or metric stands for. It never
    changes SQL planning, execution, join selection or metric expansion.
    (A shared model id is a content hash, so editing a mapping is a model
    edit for the result cache like any other.)

    ``concept`` is the authored value, a compact IRI (``corp:NetRevenue``,
    expanded with the model's ``ontology.prefixes``) or a full IRI. The
    resolver stores the absolute form in ``expanded_iri``; it is derived, so
    authoring ``expandedIri`` in YAML is an ``UNKNOWN_PROPERTY`` error.
    ``relation`` is required (there is no implicit ``exact``) and reads in the
    SKOS direction, see :class:`ExternalConceptRelation`.
    """

    concept: str
    expanded_iri: str | None = Field(None, alias="expandedIri")
    relation: ExternalConceptRelation
    justification: MappingJustification | None = None
    source: str | None = None
    ontology_version: str | None = Field(None, alias="ontologyVersion")
    confidence: float | None = Field(None, ge=0.0, le=1.0)
    comment: str | None = None

    model_config = {"populate_by_name": True, "extra": "forbid"}


class GrainOverride(BaseModel):
    """Grain override for a measure — controls aggregation grain independently from query."""

    mode: GrainMode = GrainMode.RELATIVE
    exclude: list[str] = Field(default_factory=list)
    include: list[str] = Field(default_factory=list)
    keep_only: list[str] = Field(default_factory=list, alias="keepOnly")

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @model_validator(mode="after")
    def _validate_grain_override(self) -> GrainOverride:
        if self.mode == GrainMode.FIXED and self.exclude:
            raise ValueError("grain.mode FIXED cannot have 'exclude' (nothing to exclude from)")
        return self


class FilterContextFilter(BaseModel):
    """A static filter to include in a filterContext — same shape as a query filter."""

    field: str
    op: str
    value: object = None

    model_config = {"populate_by_name": True, "extra": "forbid"}


class FilterContext(BaseModel):
    """Filter context override for a measure — controls which query WHERE filters apply."""

    mode: FilterContextMode = FilterContextMode.RELATIVE
    exclude: list[str] = Field(default_factory=list)
    include: list[FilterContextFilter] = Field(default_factory=list)
    keep_only: list[str] = Field(default_factory=list, alias="keepOnly")

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @model_validator(mode="after")
    def _validate_filter_context(self) -> FilterContext:
        if self.mode == FilterContextMode.FIXED and self.exclude:
            raise ValueError(
                "filterContext.mode FIXED cannot have 'exclude' (nothing to exclude from)"
            )
        return self


class DataColumnRef(BaseModel):
    """Reference to a data object column by dataObject + column pair."""

    view: str | None = Field(None, alias="dataObject")
    column: str | None = None

    model_config = {"populate_by_name": True, "extra": "forbid"}


class DataObjectColumn(BaseModel):
    """A column within a data object (maps to a database column or expression).

    When ``expression`` is set, the column is **computed** — the column's
    ``code`` is ignored and the SQL expression is inlined wherever the
    column is referenced. ``{name}`` placeholders inside the expression
    refer to other columns of the same data object (by their label) and
    are substituted with the referenced column's physical ``code``,
    table-qualified at codegen time.

    Example::

        columns:
          reportingdateyear:  { code: reportingdateyear, abstractType: int }
          reportingdatemonth: { code: reportingdatemonth, abstractType: int }
          reporting_period:
            expression: "({reportingdateyear} * 100 + {reportingdatemonth})"
            abstractType: int

    Note that an expression is dialect-leaky — pin the model's
    ``settings.defaultDialect`` if your expression uses vendor-specific
    syntax (``regexp_replace``, ``btrim``, etc.).
    """

    name: str
    code: str = ""
    abstract_type: DataType = Field(alias="abstractType")
    sql_type: str | None = Field(None, alias="sqlType")
    sql_precision: int | None = Field(None, alias="sqlPrecision")
    sql_scale: int | None = Field(None, alias="sqlScale")
    num_class: NumClass | None = Field(None, alias="numClass")
    primary_key: bool = Field(False, alias="primaryKey")
    description: str | None = None
    comment: str | None = None
    owner: str | None = None
    expression: str | None = None
    grain: TimeGrain | None = None
    """The time grain the column's values already hold: a column of month
    starts declares ``month``. A finer grain asked of it is refused
    (``GRAIN_FINER_THAN_DECLARED``) rather than answered with month starts
    labelled as days. A computed column that is one ``date_trunc`` call needs
    no declaration; see :attr:`held_grain`."""
    synonyms: list[str] = Field(default_factory=list)
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @property
    def is_computed(self) -> bool:
        """True when the column is defined by an inline SQL expression."""
        return self.expression is not None

    @property
    def held_grain(self) -> TimeGrain | None:
        """The declared ``grain``, else the one a ``date_trunc('<grain>', ...)``
        expression truncates to, else ``None`` (any grain)."""
        if self.grain is not None:
            return self.grain
        return truncation_grain(self.expression) if self.expression else None


class DataObjectJoin(BaseModel):
    """Join definition on a data object, connecting it to another data object."""

    join_type: Cardinality = Field(alias="joinType")
    join_to: str = Field(alias="joinTo")
    columns_from: list[str] = Field(alias="columnsFrom")
    columns_to: list[str] = Field(alias="columnsTo")
    secondary: bool = False
    path_name: str | None = Field(None, alias="pathName")
    required: bool = False
    """Whether a row without a match on the other side should survive the join.

    Joins compile to ``LEFT JOIN`` by default, which keeps such rows. Set this
    when the foreign key is mandatory in the data and an unmatched row is
    meaningless: the join becomes an ``INNER JOIN``, and the rows drop.

    It says something ``joinType`` does not. That is a
    :class:`Cardinality` — how many rows meet how many — and carries nothing
    about whether the match is optional.

    Stating it here rather than filtering per query matters because the filter
    that stands in for it is not portable: ``WHERE right.key IS NOT NULL``
    works on most engines and silently fails on ClickHouse, where an unmatched
    right-side column comes back as the type's default rather than NULL, so
    the predicate keeps every row. Which side to test is not something a model
    author should have to know.
    """

    model_config = {"populate_by_name": True, "extra": "forbid"}


class RefreshPolicy(BaseModel):
    """Source-table freshness contract.

    Lives on the :class:`DataObject` that maps to a physical table. See
    ``design/PLAN_freshness_driven_cache.md`` §5 for the full design and §8
    for how multiple contracts compose at query time.

    Modes:
    - ``interval``: table refreshes on a fixed cadence; ``interval`` required.
    - ``heartbeat``: table refreshes irregularly; ``max_staleness`` required.
    - ``static``: table effectively never changes (lookup tables).
    """

    mode: str = Field(description="One of: interval | heartbeat | static")
    interval: str | None = Field(
        default=None,
        description="ISO 8601 duration or shorthand (e.g. '1h', '15m', '1d')",
    )
    anchor: str | None = Field(
        default=None,
        description="Optional time-of-day anchor 'HH:MM' for interval mode",
    )
    timezone: str | None = Field(
        default=None,
        description="IANA TZ name. Used only when anchor is set. Default UTC.",
    )
    max_staleness: str | None = Field(
        default=None,
        alias="maxStaleness",
        description="Max time between heartbeats before the table is stale",
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}


class UnrenderableDataObjectError(Exception):
    """A data object cannot be rendered as a FROM target.

    Raised at compile time rather than load time: the model is well formed, and
    which objects a *query* touches is what decides whether the gap is reached.
    """


class NestedSource(BaseModel):
    """Where a nested data object's rows come from: an array column on a parent.

    A repeated column is a table - one nested table per parent row - so it is
    modelled as a data object rather than reached through an accessor. That is
    what lets its fields be ordinary columns, its keys stay data rather than
    model-time constants, and a measure live on it at its own grain.

    There is no ``columnsFrom``/``columnsTo`` because there is no key to join
    on. The correlation is *containment*: an unnest pairs each parent row with
    the elements of its own array, so the association exists before any SQL
    runs. A flattening view has to manufacture a key precisely because it
    destroys that containment; inline, there is nothing to recover.
    """

    data_object: str = Field(
        alias="dataObject",
        description="The parent data object whose array column supplies these rows.",
    )
    column: str = Field(
        description=(
            "The parent's array column. A dotted path addresses an array nested "
            "inside a struct, such as ``x_Project.Ancestors``."
        ),
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}


class DataObject(BaseModel):
    """A database table or view with its columns and joins."""

    name: str
    code: str
    database: str
    schema_name: str = Field(alias="schema")
    columns: dict[str, DataObjectColumn] = {}
    joins: list[DataObjectJoin] = []
    description: str | None = None
    comment: str | None = None
    owner: str | None = None
    data_source: str | None = Field(
        None,
        alias="dataSource",
        description=(
            "Name of the configured data source (OBSL_DATABASES) this data object's "
            "table is read from, overriding ``settings.defaultDataSource``. A name "
            "only, never credentials. A query reading data objects of several data "
            "sources runs as a federated query: one query per source, combined in "
            "DuckDB."
        ),
    )
    countable: bool = Field(
        True,
        description=(
            "When true (default), the model synthesizes a grain-anchored row-count "
            "measure for this data object (name == label, e.g. 'Sales Count'). Set "
            "false to opt out (no count measure is added to the model's measure list)."
        ),
    )
    count_label: str | None = Field(
        None,
        alias="countLabel",
        description=(
            "Optional name/label for this object's synthesized count measure (the "
            "count's id is its label). Overrides the model-level ``countLabelPattern``. "
            "The ``{object}`` token interpolates the object's display label. Ignored "
            "when ``countable`` is false."
        ),
    )
    synonyms: list[str] = Field(default_factory=list)
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )
    refresh: RefreshPolicy | None = Field(
        default=None,
        description=(
            "Optional freshness contract for the physical table this dataObject maps to. "
            "Drives result-cache TTL composition. PLAN_freshness_driven_cache.md §5."
        ),
    )
    nested_in: NestedSource | None = Field(
        default=None,
        alias="nestedIn",
        description=(
            "Take this object's rows by unnesting an array column on another object "
            "rather than from a table of its own. Declared alongside ``code`` rather "
            "than instead of it: where both are present the unnest is used and the "
            "table is the fallback, which is what makes moving a model off a "
            "hand-written flattening view incremental."
        ),
    )

    @property
    def is_nested(self) -> bool:
        """Whether this object's rows come from unnesting a parent's column."""
        return self.nested_in is not None

    @property
    def qualified_code(self) -> str:
        """Full qualified table reference: database.schema.code."""
        self.require_table_source()
        return f"{self.database}.{self.schema_name}.{self.code}"

    def require_table_source(self) -> None:
        """Raise unless this object has a table a FROM clause can name.

        A ``nestedIn`` object without ``code`` has no table: its rows are an
        array column on its parent, reached by an unnest that names the parent
        rather than by selecting from anything. The planner puts it in the FROM
        clause that way and never asks for a table, so reaching here means
        something tried to *select from* it - which is what this refuses, rather
        than falling through to an empty ``code`` and emitting
        ``FROM "" AS "Charge Labels"``.
        """
        if self.code:
            return
        source = self.nested_in
        raise UnrenderableDataObjectError(
            f"Data object '{self.name}' takes its rows by unnesting "
            f"'{source.data_object}.{source.column}', so it has no table to select "
            f"from - its rows exist only inside its parent's. Reach it through "
            f"'{source.data_object}', or declare 'code' alongside 'nestedIn' to read "
            f"a flattening view."
            if source is not None
            else f"Data object '{self.name}' has no 'code' to select from."
        )

    @model_validator(mode="after")
    def _validate_has_a_source(self) -> DataObject:
        """An object needs somewhere for its rows to come from.

        ``code`` or ``nestedIn``, and both together is the supported case rather
        than an error: an object that can be unnested *and* has a flattening
        view behind it stays queryable on an engine that cannot unnest, and
        lets a model migrate one object at a time instead of all at once.
        """
        if not self.code and self.nested_in is None:
            raise ValueError(
                f"Data object '{self.name}' declares neither 'code' nor 'nestedIn', "
                "so it has no rows. Give it a table name, or nest it in a parent "
                "object's array column."
            )
        return self

    @model_validator(mode="after")
    def _validate_count_label(self) -> DataObject:
        """``countLabel`` only has an effect when the object is countable.

        Warn (do not error) so a stray override on a non-countable object is
        surfaced without breaking model load.
        """
        if self.count_label is not None and not self.countable:
            import warnings

            warnings.warn(
                f"Data object '{self.name}' sets 'countLabel' but 'countable' is false; "
                "the label is ignored because no count measure is synthesized.",
                stacklevel=2,
            )
        return self

    @field_validator("data_source", mode="before")
    @classmethod
    def _validate_data_source(cls, v: str | None) -> str | None:
        if v is not None and (not isinstance(v, str) or not v.strip()):
            raise ValueError(f"dataSource must be a data source name, got {v!r}")
        return v.strip() if isinstance(v, str) else v

    model_config = {"populate_by_name": True, "extra": "forbid"}


class Dimension(BaseModel):
    """A named dimension referencing a data object column."""

    name: str
    view: str = Field(alias="dataObject")
    column: str = ""
    result_type: DataType = Field(DataType.STRING, alias="resultType")
    time_grain: TimeGrain | None = Field(None, alias="timeGrain")
    description: str | None = None
    format: str | None = None
    via: str | None = None
    path_name: str | None = Field(None, alias="pathName")
    """The ``pathName`` of the join from ``via`` to ``dataObject`` this dimension reads through.

    Pins the dimension to one role of a data object that ``via`` joins more
    than once, such as the sales and the support employee of an order. Each
    role compiles to its own aliased join of the table, so several roles can
    appear in one query, which the query-level ``usePathNames`` cannot do: it
    swaps the pair's join for every dimension at once.

    The join must be declared on ``via`` and target ``dataObject`` directly;
    it may be the primary join or a secondary one.
    """
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    value_search: bool = Field(True, alias="valueSearch")
    """Whether the value search (``/values``) may list this dimension's values.

    A query may still filter on it; ``false`` only keeps its values from being
    enumerated, for a column such as an email address or a national ID.
    """
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}


class FilterValue(BaseModel):
    """A typed value used in measure filters."""

    data_type: DataType = Field(alias="dataType")
    is_null: bool | None = Field(None, alias="isNull")
    value_string: str | None = Field(None, alias="valueString")
    value_int: int | None = Field(None, alias="valueInt")
    value_float: float | None = Field(None, alias="valueFloat")
    value_date: str | None = Field(None, alias="valueDate")
    value_boolean: bool | None = Field(None, alias="valueBoolean")

    _decimal: Decimal | None = PrivateAttr(None)

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @model_validator(mode="wrap")
    @classmethod
    def _hold_a_decimal_exactly(
        cls, data: Any, handler: ModelWrapValidatorHandler[FilterValue]
    ) -> FilterValue:
        """Keep a ``decimal`` value as the number written, not as its double.

        ``valueFloat`` is a ``float``, and 9007199254740993 coerced to one is
        9007199254740992: an equality filter would match the wrong row. The
        exact value is taken from the input before that coercion, or from
        ``valueString``, the digits as text, which no JSON or YAML writer
        rounds.
        """
        value = handler(data)
        if value.data_type is DataType.DECIMAL and isinstance(data, dict):
            raw = data.get("valueFloat", data.get("value_float"))
            if raw is None:
                raw = value.value_string
            value._decimal = exact_decimal(raw)
        return value

    @property
    def decimal_value(self) -> Decimal | None:
        """The exact value of a ``decimal`` filter value.

        ``None`` when there is none, or when the number arrived as a double
        with nothing left to say what was written (see :func:`exact_decimal`).
        """
        return self._decimal

    @property
    def is_inexact_decimal(self) -> bool:
        """A ``decimal`` value given that no exact number can be read from."""
        return (
            self.data_type is DataType.DECIMAL
            and not self.is_null
            and (self.value_float is not None or self.value_string is not None)
            and self._decimal is None
        )


#: Attribute the YAML loader sets on a float to the digits it was written
#: with. A double has already rounded them: ``1.0000000000000001`` is 1.0.
SOURCE_TEXT_ATTR = "source_text"


def exact_decimal(raw: object) -> Decimal | None:
    """The decimal *raw* names exactly, or ``None`` when it cannot say.

    An integer is exact, and so is text spelling a finite number. So is a
    float the YAML loader parsed, read from
    the digits it was written with (:data:`SOURCE_TEXT_ATTR`). A float that
    arrived without them - a JSON body, a fragment merged in as plain YAML -
    is not: any double, 1.0 included, may be the rounding of what was
    written (``1.0000000000000001``), and nothing left says.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, str):
        return _decimal_from_text(raw)
    if not isinstance(raw, float) or not math.isfinite(raw):
        return None
    text = getattr(raw, SOURCE_TEXT_ATTR, None)
    return _decimal_from_text(text.replace("_", "")) if isinstance(text, str) else None


def _decimal_from_text(text: str) -> Decimal | None:
    try:
        exact = Decimal(text.strip())
    except InvalidOperation:
        return None
    return exact if exact.is_finite() else None


class MeasureFilter(BaseModel):
    """Filter applied to a measure."""

    column: DataColumnRef | None = None
    operator: str
    values: list[FilterValue] = []

    model_config = {"populate_by_name": True, "extra": "forbid"}


class MeasureFilterGroup(BaseModel):
    """A group of measure filters combined with AND or OR logic.

    Supports recursive nesting for complex boolean expressions like
    ``(country = 'US' OR country = 'CA') AND status = 'Active'``.
    """

    logic: FilterLogic = FilterLogic.AND
    filters: list[MeasureFilter | MeasureFilterGroup] = []
    negated: bool = False

    model_config = {"populate_by_name": True, "extra": "forbid"}


# Resolve forward reference for recursive MeasureFilterGroup
MeasureFilterGroup.model_rebuild()

# Union type for measure filter items (leaf or group)
MeasureFilterItem = MeasureFilter | MeasureFilterGroup


class WithinGroup(BaseModel):
    """WITHIN GROUP ordering clause: of a LISTAGG measure, and the key a
    ``first`` / ``last`` measure takes its value at."""

    column: DataColumnRef
    order: str = "ASC"

    model_config = {"populate_by_name": True, "extra": "forbid"}


class PeriodOverPeriod(BaseModel):
    """Configuration for period-over-period metric comparison.

    Defines how to shift time and compare measure values between
    the current period and a previous period.
    """

    time_dimension: str = Field(alias="timeDimension")
    grain: TimeGrain
    offset: int = -1
    offset_grain: TimeGrain = Field(alias="offsetGrain")
    comparison: PeriodOverPeriodComparison = PeriodOverPeriodComparison.PERCENT_CHANGE

    model_config = {"populate_by_name": True, "extra": "forbid"}


class Measure(BaseModel):
    """An aggregation measure with optional expression template."""

    name: str
    columns: list[DataColumnRef] = []
    # The loader infers an omitted ``resultType``; a measure built without one
    # takes the inference's answer when nothing is known.
    result_type: DataType = Field(DataType.DECIMAL, alias="resultType")
    aggregation: AggregationType
    expression: str | None = None
    distinct: bool = False
    total: bool = False
    default_value: str | int | float | bool | None = Field(None, alias="defaultValue")
    """Value to report when the aggregate has nothing to add up.

    An aggregate over no rows is NULL in standard SQL, and a filtered measure
    reaches that state routinely — the group exists, the filter matches none of
    it. Whether the answer should read as NULL or as zero is the modeller's
    call, not the engine's, and engines disagree: ClickHouse returns 0 where
    Postgres, DuckDB and the rest return NULL for an aggregate over an empty
    row set. Setting this pins the value on every dialect; leaving it unset
    keeps the SQL-standard NULL.

    Same slot as :attr:`Metric.default_value`, which does the same job for a
    window function with nothing to look at.
    """
    anchor: str | None = None
    """Data object whose grain this measure's expression is evaluated at.

    Only meaningful for an expression reading columns from *independent facts*
    — objects no single join path reaches together. Without it such a measure
    has no defined value: ``UNION ALL`` stacks the facts rather than joining
    them, so no row carries both columns. Naming an anchor says which fact's
    rows the expression runs over; the other facts are aggregated to the key
    they share with it and joined on many-to-one, so nothing fans out.

    It cannot be inferred. ``{[Returns].[Qty]} / {[Sales].[Qty]}`` is symmetric,
    and anchoring it on Returns rather than the shared calendar key changes
    ``AVG`` from 0.5 to 0.3333 (different row populations), so a wrong guess is
    a wrong number rather than an error.

    A bare data-object name, like :attr:`Dimension.via`.
    """

    grain: GrainOverride | None = None
    filter_context: FilterContext | None = Field(None, alias="filterContext")
    filters: list[MeasureFilterItem] = []
    data_type: str | None = Field(None, alias="dataType")
    description: str | None = None
    format: str | None = None
    allow_fan_out: bool = Field(False, alias="allowFanOut")
    delimiter: str | None = None
    within_group: WithinGroup | None = Field(None, alias="withinGroup")
    percentile: float | None = None
    """The fraction of ``percentile_cont`` / ``percentile_disc``, between 0 and
    1 (0.9 for the 90th percentile)."""
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("aggregation", mode="before")
    @classmethod
    def _normalize_aggregation(cls, v: object) -> object:
        """Lowercase aggregation names so ``SUM`` / ``Sum`` / ``sum`` all
        resolve to the same ``AggregationType.SUM``. The enum's canonical
        spelling is lowercase, but uppercase SQL-style is a common BI/LLM
        convention that pre-v2.7.5 worked by accident (``aggregation``
        was a plain ``str``) — keep accepting it now that the field is
        a validated enum.

        ``AGG`` and ``AGGREGATE`` are accepted as aliases for ``MEASURE``
        (v2.7.7+) so OBML reads naturally for users coming from
        Databricks (``measure``), older Spark docs (``aggregate``), or
        the shorthand most BI tools default to (``agg``).
        """
        if isinstance(v, str):
            lowered = v.lower()
            if lowered in ("agg", "aggregate"):
                return "measure"
            return lowered
        return v

    @field_validator("data_type", mode="before")
    @classmethod
    def _validate_data_type(cls, v: str | None) -> str | None:
        if v is not None:
            parse_data_type(v)
        return v

    @property
    def source_objects(self) -> set[str]:
        """Data objects whose columns this measure reads.

        Covers both declaration forms: the structured ``columns:`` list and
        ``{[Object].[Column]}`` references inside ``expression:``.
        """
        return set(self.referenced_objects)

    @property
    def referenced_objects(self) -> list[str]:
        """:attr:`source_objects`, in the order the declaration mentions them.

        Ordered for determinism, not for meaning. An earlier design used the
        first entry as the default :attr:`anchor` and was removed: it made a
        commutative rewrite change the answer, since
        ``{[Sales].[Qty]} * {[Returns].[Qty]}`` and the operands swapped would
        anchor on different facts and return different averages. Nothing reads
        position now, and nothing should.
        """
        ordered: list[str] = []
        for cref in self.columns:
            if cref.view and cref.view not in ordered:
                ordered.append(cref.view)
        if self.expression:
            for obj, _col in find_qualified_refs(self.expression):
                if obj not in ordered:
                    ordered.append(obj)
        return ordered

    @model_validator(mode="after")
    def _validate_total_grain_exclusion(self) -> Measure:
        if self.total and self.grain is not None:
            raise ValueError("'total: true' and 'grain' are mutually exclusive")
        return self

    @model_validator(mode="after")
    def _validate_measure_delegation(self) -> Measure:
        """``aggregation: measure`` delegates the aggregation to the
        engine's metric-view resolver. ``columns:`` may name one column, the
        metric view's measure column: it says which data object holds the
        measure and which measure the engine evaluates, ``MEASURE(<column>)``.
        Without it the engine evaluates the measure of the OBML measure's own
        name. ``expression:`` is refused: the engine reads no row values, so
        there is nothing for an expression to compute. Rejected at model-load
        time rather than emitting SQL that would silently ignore it.
        """
        if self.aggregation == AggregationType.MEASURE:
            if len(self.columns) > 1:
                raise ValueError(
                    "aggregation: measure delegates resolution to the engine "
                    "(Databricks Metric View); 'columns:' names at most one column, "
                    "the metric view's measure column."
                )
            if self.expression is not None:
                raise ValueError(
                    "aggregation: measure delegates resolution to the engine "
                    "(Databricks Metric View); 'expression:' must be omitted. "
                    "Name the metric view's measure column in 'columns:', or "
                    "omit both and the engine resolves the measure by its OBML name."
                )
            if self.filters:
                raise ValueError(
                    "aggregation: measure delegates resolution to the engine "
                    "(Databricks Metric View); 'filters:' is not applicable. "
                    "Define the filter inside the metric view itself."
                )
            if self.total:
                raise ValueError(
                    "aggregation: measure cannot be combined with 'total: true' "
                    "(OBSL cannot wrap the engine-resolved aggregation in "
                    "a window function — define the total at the metric-view level)."
                )
            if self.default_value is not None:
                raise ValueError(
                    "aggregation: measure cannot be combined with 'defaultValue' "
                    "(the engine resolves the aggregation, so OBSL never sees "
                    "the empty set it would substitute for — declare the "
                    "default in the metric view itself)."
                )
        return self

    @model_validator(mode="after")
    def _validate_statistical_aggregation_arity(self) -> Measure:
        """Reject malformed statistical aggregates at model-load time.

        Two-column aggregates (``corr``, ``covar_*``, ``regr_*``) require
        exactly two entries in ``columns``. Single-column statistical
        aggregates (``stddev``, ``stddev_pop``, ``variance``, ``var_pop``)
        require exactly one.

        ``expression:`` form is **not allowed** for two-column
        aggregates — a single expression string collapses to one scalar
        argument, producing invalid SQL like ``CORR((a + b))`` instead
        of ``CORR(a, b)``. To express per-argument transformations on
        two-column aggregates, define the inputs as computed columns on
        the data object and reference them via ``columns:``.

        Single-column statistical aggregates (``stddev`` etc.) DO accept
        ``expression:`` — the result ``STDDEV(<scalar expression>)`` is
        valid SQL.
        """
        agg = self.aggregation.lower()
        if self.expression is not None:
            if agg in TWO_COLUMN_AGGREGATIONS:
                raise ValueError(
                    f"Aggregation '{agg}' requires exactly 2 columns and cannot be "
                    "combined with 'expression:'. Use the 'columns:' list with two "
                    "entries (define computed columns on the data object if you need "
                    "per-argument transformations) so the aggregate's argument order "
                    "is explicit."
                )
            return self
        if agg in TWO_COLUMN_AGGREGATIONS and len(self.columns) != 2:
            raise ValueError(
                f"Aggregation '{agg}' requires exactly 2 columns, got {len(self.columns)}"
            )
        if agg in SINGLE_COLUMN_STATISTICAL_AGGREGATIONS and len(self.columns) != 1:
            raise ValueError(
                f"Aggregation '{agg}' requires exactly 1 column, got {len(self.columns)}"
            )
        return self

    @model_validator(mode="after")
    def _validate_ordered_value(self) -> Measure:
        """``first`` / ``last`` read one value per row at a key they require.

        The direction is the aggregation's own (``last`` is the greatest key),
        so a ``withinGroup.order`` would contradict it or say nothing.
        """
        agg = self.aggregation.lower()
        if agg not in ORDERED_VALUE_AGGREGATIONS:
            return self
        if self.within_group is None:
            raise ValueError(
                f"Aggregation '{agg}' requires 'withinGroup' with the column to order by"
            )
        if "order" in self.within_group.model_fields_set:
            raise ValueError(
                f"Aggregation '{agg}' takes no 'withinGroup.order': 'last' is the value at "
                "the greatest key, 'first' at the least"
            )
        if self.expression is None and len(self.columns) != 1:
            raise ValueError(
                f"Aggregation '{agg}' requires exactly 1 column, got {len(self.columns)}"
            )
        if self.distinct:
            raise ValueError(f"Aggregation '{agg}' does not take 'distinct'")
        return self

    @model_validator(mode="after")
    def _validate_percentile(self) -> Measure:
        """A percentile orders one value per row, at a fraction it requires."""
        agg = self.aggregation.lower()
        check_percentile(agg, self.percentile)
        if agg in PERCENTILE_AGGREGATIONS:
            if self.expression is None and len(self.columns) != 1:
                raise ValueError(
                    f"Aggregation '{agg}' requires exactly 1 column, got {len(self.columns)}"
                )
            if self.distinct:
                raise ValueError(f"Aggregation '{agg}' does not take 'distinct'")
        return self


class ReaggregateHaving(BaseModel):
    """A condition on the first stage of a ``reaggregate`` metric.

    Applied like a query's HAVING to each group of the first stage, at the
    query grain plus ``per``: only the groups it keeps are aggregated again.
    ``field`` names a measure, ``op`` and ``value`` are a query filter's.
    """

    field: str
    op: str
    value: Any = None

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("op")
    @classmethod
    def _validate_op(cls, v: str) -> str:
        from orionbelt.models.query import FilterOperator

        try:
            op = FilterOperator(v)
        except ValueError:
            raise ValueError(f"unknown operator '{v}'") from None
        if op in (FilterOperator.EXISTS, FilterOperator.NONEXISTS):
            raise ValueError(f"operator '{v}' is not allowed in a reaggregate 'having'")
        return v

    @property
    def text(self) -> str:
        """The condition as one line, e.g. ``Order Count > 5``."""
        return f"{self.field} {self.op}" + ("" if self.value is None else f" {self.value}")


#: The ``Metric`` fields a reaggregate metric may set; any other is refused.
_REAGGREGATE_FIELDS = frozenset(
    {
        "name",
        "type",
        "measure",
        "per",
        "aggregation",
        "having",
        "percentile",
        "population",
        "carry_forward",
        "data_type",
        "description",
        "format",
        "owner",
        "synonyms",
        "custom_extensions",
        "external_concept_mappings",
    }
)


class WindowSpan(BaseModel):
    """The span of time a rolling cumulative metric covers, ending at each period's end.

    ``{count: 90, unit: day}``: for the month of March, the 90 days up to the end
    of March. The metric's measure is evaluated over its source rows in that
    span, so any aggregation is right, a distinct count included.
    """

    count: int
    unit: TimeGrain

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("count")
    @classmethod
    def _positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("'windowSpan.count' must be >= 1")
        return value


class RowFrame(BaseModel):
    """The rows an aggregating window metric reads: the current row and the
    ``preceding`` rows before it, in the result ordered by time.

    ``{preceding: 2}`` is ``ROWS BETWEEN 2 PRECEDING AND CURRENT ROW``: a
    three-row moving aggregate. It counts the rows the query returns, so a
    period with no rows is skipped rather than counted.
    """

    preceding: int

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("preceding")
    @classmethod
    def _positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("'frame.preceding' must be >= 1")
        return value


class Metric(BaseModel):
    """A metric: derived expression, cumulative window, or period-over-period comparison.

    **Derived** (default): references measures by name using ``{[Measure Name]}`` syntax.
    **Cumulative**: applies a window function to an existing measure, ordered by a time
    dimension.  Supports running totals, rolling windows, and grain-to-date resets.
    **Period-over-Period**: compares a measure's value against a prior time period using
    a synthetical date spine.  Supports ratio, difference, previous value, and percent change.
    **Reaggregate**: aggregates a measure at the query grain plus the ``per`` dimensions,
    then aggregates those values again to the query grain (e.g. average revenue per
    customer, by country).
    """

    name: str
    type: MetricType = MetricType.DERIVED
    # Derived metrics
    expression: str | None = None
    # Cumulative metrics
    measure: str | None = None
    time_dimension: str | None = Field(None, alias="timeDimension")
    cumulative_type: CumulativeAggType = Field(CumulativeAggType.SUM, alias="cumulativeType")
    window: int | None = None
    grain_to_date: GrainToDate | None = Field(None, alias="grainToDate")
    window_span: WindowSpan | None = Field(None, alias="windowSpan")
    """A rolling window over a span of time (``{count: 90, unit: day}``) rather
    than ``window`` periods: the measure over its rows in the span ending at
    each period's end. Cumulative metrics only."""
    # Per-dimension partitioning for cumulative + window metrics. Each entry
    # must be a model dimension reachable from the measure's source object.
    partition_by: list[str] = Field(default_factory=list, alias="partitionBy")
    # Period-over-Period metrics
    period_over_period: PeriodOverPeriod | None = Field(None, alias="periodOverPeriod")
    # Window metrics (rank / lag / lead / ntile / first_value / last_value)
    window_function: WindowFunctionKind | None = Field(None, alias="windowFunction")
    offset: int | None = None
    buckets: int | None = None
    order_direction: str = Field("desc", alias="orderDirection")
    default_value: str | int | float | bool | None = Field(None, alias="defaultValue")
    frame: RowFrame | None = None
    """The rows a ``sum`` / ``avg`` / ``min`` / ``max`` / ``count`` window
    metric aggregates over. Window metrics only."""
    # Reaggregate metrics: dimensions added to the query grain for the first
    # stage (``name`` or ``name:grain``), and the second-stage aggregation.
    per: list[str] = Field(default_factory=list)
    aggregation: ReaggregateAggType | None = None
    # Conditions on the first-stage groups; only those meeting all of them are
    # aggregated again.
    having: list[ReaggregateHaving] = Field(default_factory=list)
    # The fraction of a ``percentile_cont`` / ``percentile_disc`` second stage.
    percentile: float | None = None
    # Where the first-stage groups come from: the facts (default) or every
    # member of the ``per`` dimensions.
    population: ReaggregatePopulation | None = None
    # With population: dimension, a member with no row in a period takes its
    # latest earlier value (a semi-additive balance between snapshots).
    carry_forward: bool = Field(False, alias="carryForward")
    # Common
    data_type: str | None = Field(None, alias="dataType")
    description: str | None = None
    format: str | None = None
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("data_type", mode="before")
    @classmethod
    def _validate_data_type(cls, v: str | None) -> str | None:
        if v is not None:
            parse_data_type(v)
        return v

    @model_validator(mode="after")
    def _validate_metric_type(self) -> Metric:
        if self.window_span is not None and self.type != MetricType.CUMULATIVE:
            raise ValueError("'windowSpan' is only valid on cumulative metrics")
        if self.frame is not None and self.type != MetricType.WINDOW:
            raise ValueError("'frame' is only valid on window metrics")
        if self.type == MetricType.REAGGREGATE:
            self._validate_reaggregate()
            return self
        if (
            self.per
            or self.aggregation is not None
            or self.having
            or self.percentile is not None
            or self.population is not None
            or self.carry_forward
        ):
            raise ValueError(
                "'per', 'aggregation', 'having', 'percentile', 'population' and "
                "'carryForward' are only valid on reaggregate metrics"
            )
        if self.type == MetricType.DERIVED:
            if not self.expression:
                raise ValueError("Derived metrics require 'expression'")
            if self.partition_by:
                raise ValueError("Derived metrics must not have 'partitionBy'")
        elif self.type == MetricType.CUMULATIVE:
            if not self.measure:
                raise ValueError("Cumulative metrics require 'measure'")
            if not self.time_dimension:
                raise ValueError("Cumulative metrics require 'timeDimension'")
            if self.expression:
                raise ValueError("Cumulative metrics must not have 'expression'")
            if self.window is not None and self.grain_to_date is not None:
                raise ValueError("'window' and 'grainToDate' are mutually exclusive")
            if self.window is not None and self.window < 1:
                raise ValueError("'window' must be >= 1")
            if self.window_span is not None:
                # The span re-aggregates the measure's rows: there is no
                # per-period value to combine, and the groups are the query's.
                if self.window is not None or self.grain_to_date is not None:
                    raise ValueError("'windowSpan' is exclusive with 'window' and 'grainToDate'")
                if "cumulative_type" in self.model_fields_set:
                    raise ValueError(
                        "'cumulativeType' does not apply with 'windowSpan': the measure's "
                        "own aggregation is evaluated over the span"
                    )
                if self.partition_by:
                    raise ValueError("'partitionBy' does not apply with 'windowSpan'")
        elif self.type == MetricType.PERIOD_OVER_PERIOD:
            if not self.expression:
                raise ValueError("Period-over-period metrics require 'expression'")
            if not self.period_over_period:
                raise ValueError("Period-over-period metrics require 'periodOverPeriod'")
            if self.measure:
                raise ValueError(
                    "Period-over-period metrics must not have 'measure' "
                    "(use 'expression' to reference measures)"
                )
            if self.window is not None or self.grain_to_date is not None:
                raise ValueError(
                    "Period-over-period metrics must not have 'window' or 'grainToDate'"
                )
            if self.partition_by:
                raise ValueError("Period-over-period metrics must not have 'partitionBy'")
        elif self.type == MetricType.WINDOW:
            if self.window_function is None:
                raise ValueError("Window metrics require 'windowFunction'")
            if not self.measure and self.window_function not in {
                WindowFunctionKind.ROW_NUMBER,
                WindowFunctionKind.NTILE,
            }:
                # row_number / ntile can rank without an explicit measure, falling back
                # to ordering on the time dimension. All other window functions take
                # the measure as their argument or ORDER BY input.
                raise ValueError(
                    f"Window metric with function '{self.window_function.value}' requires 'measure'"
                )
            if self.expression:
                raise ValueError("Window metrics must not have 'expression'")
            if self.window is not None or self.grain_to_date is not None:
                raise ValueError("Window metrics must not have 'window' or 'grainToDate'")
            if self.window_function in {WindowFunctionKind.LAG, WindowFunctionKind.LEAD}:
                if self.offset is None or self.offset < 1:
                    raise ValueError(
                        f"Window metric with function '{self.window_function.value}' "
                        f"requires positive 'offset'"
                    )
                if not self.time_dimension:
                    raise ValueError(
                        f"Window metric with function '{self.window_function.value}' "
                        f"requires 'timeDimension'"
                    )
            if self.window_function == WindowFunctionKind.NTILE and (
                self.buckets is None or self.buckets < 2
            ):
                raise ValueError("Window metric with function 'ntile' requires 'buckets' >= 2")
            self._validate_frame(self.window_function)
            if self.order_direction.lower() not in {"asc", "desc"}:
                raise ValueError("'orderDirection' must be 'asc' or 'desc'")
        return self

    def _validate_frame(self, function: WindowFunctionKind) -> None:
        if function not in FRAME_WINDOW_FUNCTIONS:
            if self.frame is not None:
                raise ValueError(
                    f"'frame' applies to the aggregating window functions "
                    f"(sum, avg, min, max, count), not '{function.value}'"
                )
            return
        if self.frame is None:
            raise ValueError(f"Window metric with function '{function.value}' requires 'frame'")
        if not self.time_dimension:
            raise ValueError(
                f"Window metric with function '{function.value}' requires 'timeDimension'"
            )
        # Settings of the single-row functions would have no effect here.
        written = [
            alias
            for alias, value in (
                ("offset", self.offset),
                ("buckets", self.buckets),
                ("defaultValue", self.default_value),
            )
            if value is not None
        ]
        if "order_direction" in self.model_fields_set:
            written.append("orderDirection")
        if written:
            raise ValueError(
                f"Window metric with function '{function.value}' does not take "
                f"{', '.join(written)}: its frame is ordered by time, ascending"
            )

    def _validate_reaggregate(self) -> None:
        if not self.measure:
            raise ValueError("Reaggregate metrics require 'measure'")
        if not self.per:
            raise ValueError("Reaggregate metrics require at least one 'per' dimension")
        if len(set(self.per)) != len(self.per):
            raise ValueError("Reaggregate metric 'per' entries must be unique")
        if self.aggregation is None:
            raise ValueError("Reaggregate metrics require 'aggregation'")
        check_percentile(self.aggregation.value, self.percentile)
        # Checked against what was supplied, not against values: a default such
        # as cumulativeType 'sum' is fine, an explicit one is a setting that
        # would have no effect.
        foreign = sorted(
            Metric.model_fields[field].alias or field
            for field in self.model_fields_set - _REAGGREGATE_FIELDS
        )
        if foreign:
            raise ValueError(f"Reaggregate metrics must not have {', '.join(foreign)}")


class ModelSettings(BaseModel):
    """Model-level settings controlling compilation and execution behavior."""

    default_numeric_data_type: str | None = Field(None, alias="defaultNumericDataType")
    default_timezone: str | None = Field(None, alias="defaultTimezone")
    override_database_timezone: bool = Field(False, alias="overrideDatabaseTimezone")
    default_dialect: str | None = Field(None, alias="defaultDialect")
    default_data_source: str | None = Field(
        None,
        alias="defaultDataSource",
        description=(
            "Name of the configured data source (OBSL_DATABASES) the model's "
            "queries run on. A name only, never credentials: the server's "
            "environment says where that source is and how to connect. Unset, "
            "a query runs on the sole data source of its dialect."
        ),
    )
    expression_mode: ExpressionMode = Field(
        ExpressionMode.PERMISSIVE,
        alias="expressionMode",
        description=(
            "How function calls in expressions are held to the portable "
            "catalog (GET /v1/reference/functions). 'permissive' (default) "
            "emits an uncatalogued call verbatim and warns with "
            "NON_PORTABLE_FUNCTION; 'portable' rejects it, so the model cannot "
            "acquire a dependency on one engine's SQL by accident."
        ),
    )
    query_timezone: str | None = Field(
        None,
        alias="queryTimezone",
        description=(
            "IANA zone the model's timestamps are bucketed and reported in. A "
            "timestamp column is converted to it in the SQL, so which week or day "
            "a row falls in is the model's decision rather than the warehouse "
            "session's. Unset, it is ``defaultTimezone``, else UTC; a request's "
            "own zone wins over it (:func:`query_zone`). A naive column is first "
            "read as ``defaultTimezone``, which is what that setting states it "
            "means; a column that already carries a zone needs no such hint. Date "
            "and time columns are never converted: a date has no instant to convert."
        ),
    )
    repeated_dst_hour: RepeatedDSTHour = Field(
        RepeatedDSTHour.MERGE,
        alias="repeatedDSTHour",
        description=(
            "How a timestamp_tz is grouped in the hour the clocks go back over, "
            "without a grain or by the hour, minute or second. 'merge' (default): "
            "by the clock time in the query zone, one row per time, with its first "
            "offset. 'separate': by the moment, two rows, one per offset "
            "(02:30+02:00 and 02:30+01:00 in Berlin). A day and longer is one "
            "period either way, and a timestamp without a zone has no two moments "
            "to tell apart."
        ),
    )
    week_start: WeekStart = Field(
        WeekStart.MONDAY,
        alias="weekStart",
        description=(
            "Which day a week begins on, for date_trunc('week', ...) and the "
            "week boundaries date_diff('week', ...) counts. ISO 8601 (Monday) "
            "by default; 'sunday' for a US retail calendar. Week *numbering* "
            "from extract('week', ...) stays ISO either way: a Sunday-start "
            "week number has no definition the engines agree on."
        ),
    )
    fiscal_year_start_month: int = Field(
        1,
        alias="fiscalYearStartMonth",
        ge=1,
        le=12,
        strict=True,
        description=(
            "The month (1-12) the fiscal year starts in, for the fiscal_quarter and "
            "fiscal_year grains, fiscal relative filters and fiscal grain-to-date. "
            "1 (January, the calendar year) by default. A fiscal year is named after "
            "the year it ends in: with 7, FY2027 runs from July 2026 to June 2027."
        ),
    )
    default_locale: str | None = Field(
        None,
        alias="defaultLocale",
        description=(
            "BCP-47 locale tag (e.g. 'en-US', 'de-DE'). Default locale for result "
            "value formatting (thousand/decimal separators) when a request omits "
            "?locale=. Resolution order: request ?locale= -> settings.defaultLocale "
            "-> DEFAULT_LOCALE env."
        ),
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("default_numeric_data_type", mode="before")
    @classmethod
    def _validate_default_type(cls, v: str | None) -> str | None:
        if v is not None:
            from orionbelt.models.types import DecimalType

            parsed = parse_data_type(v)
            if not isinstance(parsed, DecimalType):
                raise ValueError(f"defaultNumericDataType must be a decimal(p, s) type, got '{v}'")
        return v

    @field_validator("default_timezone", "query_timezone", mode="before")
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        if v is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, KeyError):
                raise ValueError(
                    f"defaultTimezone must be a valid IANA timezone, got '{v}'"
                ) from None
        return v

    @field_validator("default_dialect", mode="before")
    @classmethod
    def _validate_default_dialect(cls, v: str | None) -> str | None:
        if v is None:
            return v
        # Importing the dialect package triggers the 8 self-registrations as
        # a side effect; deferred here to avoid a parser → dialect import
        # dependency at module load time.
        import orionbelt.dialect  # noqa: F401
        from orionbelt.dialect.registry import DialectRegistry

        registered = DialectRegistry.available()
        if v not in registered:
            raise ValueError(f"defaultDialect must be one of: {', '.join(registered)} — got '{v}'")
        return v

    @field_validator("default_data_source", mode="before")
    @classmethod
    def _validate_default_data_source(cls, v: str | None) -> str | None:
        if v is not None and (not isinstance(v, str) or not v.strip()):
            raise ValueError(f"defaultDataSource must be a data source name, got {v!r}")
        return v.strip() if isinstance(v, str) else v

    @field_validator("default_locale", mode="before")
    @classmethod
    def _validate_default_locale(cls, v: str | None) -> str | None:
        """Lenient BCP-47 shape check (language[-Script][-REGION][-variant...]).

        The value drives result value formatting (separator selection); the
        formatter tolerates unknown tags by falling back to en-style
        separators, so we only reject obviously malformed strings here.
        """
        if v is None:
            return v
        if not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", v):
            raise ValueError(
                f"defaultLocale must be a BCP-47 tag (e.g. 'en-US', 'de-DE'), got '{v}'"
            )
        return v


def query_zone(settings: ModelSettings | None, requested: str | None = None) -> str:
    """The zone a query reads and reports its timestamps in, written into its SQL.

    The zone its request names, else the model's ``queryTimezone``, else its
    ``defaultTimezone``, else UTC. Never the warehouse session's or the
    server's, so a query answers the same rows wherever it runs.
    """
    if requested:
        return requested
    if settings is None:
        return "UTC"
    return settings.query_timezone or settings.default_timezone or "UTC"


#: The zones outside ``Etc/`` whose clocks never change: UTC's names.
_UTC_NAMES = frozenset(
    {"UTC", "UCT", "GMT", "GMT0", "GMT+0", "GMT-0", "Greenwich", "Universal", "Zulu"}
)


def is_fixed_offset(zone: str) -> bool:
    """Whether *zone*'s clocks never change: UTC, or an ``Etc/`` offset such as
    ``Etc/GMT-2``. Read in it, no two moments show the same clock time."""
    return zone in _UTC_NAMES or zone.startswith("Etc/")


@cache
def changes_offset_within(zone: str, grain: TimeGrain) -> bool:
    """Whether *zone* changes its offset, from 1970 to 2100, within a period at
    *grain*, an hour, a minute or a second: by part of one, or at a clock time
    that does not start one.

    Lord Howe Island's clocks go back from 02:00 to 01:30, so its second 01:00
    hour starts at 01:30; the Chatham Islands' go back from 03:45 to 02:45. Such
    a period starts at a time the zone does not have with the period's offset,
    and its start moved back by that offset is no time of its own: on the
    Chatham Islands it is the start of the 03:00 hour before. Every zone changes
    its offset at a whole second. The time zone database is accurate from 1970,
    and before it most zones' first offsets were their cities' own.
    """
    step = timedelta(seconds=GRAIN_SECONDS[grain])
    if step <= timedelta(seconds=1):
        return False
    tz = ZoneInfo(zone)
    day = timedelta(days=1)
    moment = datetime(1970, 1, 1, tzinfo=UTC)
    offset = moment.astimezone(tz).utcoffset()
    while moment.year < 2100:
        following = moment + day
        changed = following.astimezone(tz).utcoffset()
        if changed != offset:
            earlier, later = int(moment.timestamp()), int(following.timestamp())
            while later - earlier > 1:  # the second it changed at
                middle = (earlier + later) // 2
                if datetime.fromtimestamp(middle, tz).utcoffset() == offset:
                    earlier = middle
                else:
                    later = middle
            assert offset is not None and changed is not None
            clock = datetime.fromtimestamp(later, tz).replace(tzinfo=None)
            if (changed - offset) % step or (clock - datetime(1970, 1, 1)) % step:
                return True
            offset = changed
        moment = following
    return False


@cache
def _known_zones() -> dict[str, str]:
    """Every IANA zone's name, by its name in lower case."""
    return {zone.lower(): zone for zone in available_timezones()}


def requested_zone(name: str | None) -> str | None:
    """*name*, the zone a request asks its query to be in, as IANA spells it.

    ``None`` for none. It is written into the query's SQL, so it must name an
    IANA zone (``Europe/Berlin``, ``UTC``); any case is read, as Postgres
    reads ``SET TIME ZONE``. Raises ``ValueError`` otherwise.
    """
    if not name:
        return None
    zone = _known_zones().get(name.strip().lower())
    if zone is None:
        raise ValueError(
            f"timezone must be an IANA time zone such as 'Europe/Berlin' or 'UTC', got '{name}'"
        )
    return zone


class FilterEnforcement(StrEnum):
    """When a static model filter must hold.

    ``relevant`` (default): applied to every query that reads its data object;
    a query, or a union leg, that cannot reach the object skips it with a
    ``STATIC_FILTER_NOT_APPLIED`` warning. ``always``: a query or leg that cannot
    reach it is refused, and no ``filterContext`` drops it. For tenant and other
    row-level restrictions that must never fail open.
    """

    RELEVANT = "relevant"
    ALWAYS = "always"


class ModelFilter(BaseModel):
    """Static WHERE filter applied to every query against this model."""

    data_object: str = Field(alias="dataObject")
    column: str
    operator: str
    value: str | int | float | bool | None = None
    values: list[str | int | float | bool] = Field(default_factory=list)
    enforce: FilterEnforcement = FilterEnforcement.RELEVANT

    model_config = {"populate_by_name": True, "extra": "forbid"}


class Perspective(BaseModel):
    """A named subset of a model: the dimensions, measures, metrics and rules
    an agent or a BI tool working in it sees.

    A query in it that names anything else is refused (``NOT_IN_PERSPECTIVE``),
    and the listings, ``find`` and ACR list only its members. The measures and
    metrics it lists still read what they are built on. Not a security
    boundary: a caller may query the whole model, or another perspective.
    """

    description: str | None = Field(
        default=None,
        description=(
            "What the perspective is for, written for agents: e.g. 'revenue here "
            "means net of returns'"
        ),
    )
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(
        default_factory=list, description="Measures, synthesized counts included"
    )
    metrics: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True, "extra": "forbid"}

    def has(self, kind: str, name: str) -> bool:
        """Whether the perspective lists *name* as a *kind* (``"dimension"``, ...)."""
        return name in getattr(self, f"{kind}s")


class ModelExample(BaseModel):
    """Canonical example query authored alongside a model.

    See ``design/PLAN_agent_api_improvements.md`` §5. Stored on the
    :class:`SemanticModel` and surfaced via the examples endpoints so agents
    can discover the kinds of questions a model is designed to answer.
    """

    name: str = Field(description="Snake_case identifier, unique within the model")
    description: str = Field(description="One- or two-sentence explanation")
    intent_tags: list[str] = Field(
        default_factory=list,
        alias="intentTags",
        description="Free-form tags used by ?intent= filters",
    )
    query: dict[str, object] = Field(
        description="Full QueryObject payload, valid against this model"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}


# Effective measures computed inside a ``reuse_effective_measures()`` block,
# keyed by model identity. Each entry keeps its model alive, so an ``id`` is
# never reused by another model while the block lasts.
_effective_measures_scope: ContextVar[
    dict[int, tuple[SemanticModel, dict[str, Measure]]] | None
] = ContextVar("effective_measures_scope", default=None)


@contextmanager
def reuse_effective_measures() -> Iterator[None]:
    """Compute each model's effective measures once for the duration of the block.

    ``SemanticModel.effective_measures`` rebuilds the synthesized counts on
    every access, and one compilation reads it hundreds of times. Inside this
    block the first access per model instance is kept and returned again, so a
    role-expanded copy still gets its own namespace. The block is context-local
    (thread and task safe) and nothing outlives it; a nested block reuses the
    outer one. Callers must not mutate the model or the returned mapping.
    """
    if _effective_measures_scope.get() is not None:
        yield
        return
    token = _effective_measures_scope.set({})
    try:
        yield
    finally:
        _effective_measures_scope.reset(token)


class SemanticModel(BaseModel):
    """Complete semantic model parsed from OBML YAML."""

    version: float = 1.0
    name: str | None = Field(
        default=None,
        description=(
            "Optional addressing identifier for multi-model mode (v2.4.0+). "
            "When unset, the multi-model loader uses the filename stem. "
            "After normalization (lowercase + spaces/dots/dashes → "
            "underscores + trim) must match ``^[a-z][a-z0-9_]{0,62}$``. "
            "BI tools select this model via the Flight `database` catalog "
            "or pgwire `database=` URL parameter."
        ),
    )
    description: str | None = None
    settings: ModelSettings | None = None
    data_objects: dict[str, DataObject] = Field(default={}, alias="dataObjects")
    dimensions: dict[str, Dimension] = {}
    measures: dict[str, Measure] = {}
    metrics: dict[str, Metric] = {}
    filters: list[ModelFilter] = Field(default_factory=list)
    rules: dict[str, Rule] = {}
    perspectives: dict[str, Perspective] = {}
    examples: list[ModelExample] = Field(default_factory=list)
    extends_sources: list[str] = Field(default_factory=list)
    inherits_source: str | None = None
    owner: str | None = None
    expose_counts: bool = Field(
        True,
        alias="exposeCounts",
        description=(
            "When true (default), synthesize a row-count measure for every countable "
            "data object. Set false to suppress all synthesized counts (e.g. wide "
            "models where N facts would balloon the measure list). Declared measures "
            "are unaffected."
        ),
    )
    count_label_pattern: str = Field(
        "{object} Count",
        alias="countLabelPattern",
        description=(
            "Name/label template for synthesized count measures (the count's id is "
            "its label). The only valid token is ``{object}``, which interpolates each "
            "object's display label (e.g. 'Sales' -> 'Sales Count'). A per-object "
            "``countLabel`` overrides it."
        ),
    )
    custom_extensions: list[CustomExtension] = Field(default_factory=list, alias="customExtensions")
    ontology: OntologyConfig | None = Field(
        default=None,
        description=(
            "Ontology settings: the prefixes that compact concept IRIs in "
            "externalConceptMappings expand with."
        ),
    )
    external_concept_mappings: list[ExternalConceptMapping] = Field(
        default_factory=list, alias="externalConceptMappings"
    )

    model_config = {"populate_by_name": True, "extra": "forbid"}

    @field_validator("count_label_pattern", mode="before")
    @classmethod
    def _validate_count_label_pattern(cls, v: object) -> object:
        """The pattern may reference only the ``{object}`` token.

        Reject any other field access (``{name}``, ``{object.__class__}``, ...) —
        cheap insurance even though OBML is author-controlled. Bare/escaped braces
        and positional ``{}`` are rejected too; only the named ``{object}`` field
        is allowed. Delegates to the shared ``count_pattern_error`` so the OBML
        resolver reports the same rule as a structured error.
        """
        from orionbelt.models.synthesis import count_pattern_error

        if not isinstance(v, str):
            return v
        msg = count_pattern_error(v)
        if msg is not None:
            raise ValueError(msg)
        return v

    def effective_joins(
        self,
        object_name: str,
        path_overrides: dict[tuple[str, str], str] | None = None,
    ) -> list[DataObjectJoin]:
        """The joins of *object_name* that are active under *path_overrides*.

        One named secondary path per ``(source, target)`` pair replaces that
        pair's primary join; every other pair keeps its primary. This is the
        rule :class:`~orionbelt.compiler.graph.JoinGraph` traverses by, and
        anything deriving join columns has to use the same one. Filtering
        secondary joins out unconditionally instead read a conformed subquery's
        key off the primary join even when the query had asked for the secondary
        path, which silently answered at the wrong grain.

        Takes a plain mapping rather than the query's ``usePathNames`` because
        ``models.query`` imports this module, not the other way round.
        """
        overrides = path_overrides or {}
        active: list[DataObjectJoin] = []
        obj = self.data_objects.get(object_name)
        for join in obj.joins if obj else []:
            pair = (object_name, join.join_to)
            if join.secondary:
                if overrides.get(pair) == join.path_name:
                    active.append(join)
            elif pair not in overrides:
                active.append(join)
        return active

    def column_reference_objects(self, object_name: str, column_label: str) -> set[str]:
        """Other data objects a column's ``expression`` reads.

        A computed column names a sibling with ``{Column}`` and a column of
        another data object with the qualified ``{[Data Object].[Column]}``
        form. Reading the latter means joining that object in, so callers add
        what this returns to a query's join requirements — it is deliberately
        *not* part of ``measure_source_objects``, which drives multi-fact
        detection: a cross-object computed column is one row of a star, not a
        second fact.

        Follows nested computed columns, across objects as well as within one,
        and returns every object involved except the owning one — which stays
        out however many hops away the walk reaches it again, because it is
        joined already by virtue of owning the column.

        Empty for a plain column and for a computed one that reads only
        siblings, which is what makes this cheap to call on every column.
        """
        found: set[str] = set()
        seen: set[tuple[str, str]] = set()

        def walk(obj_name: str, col_label: str) -> None:
            key = (obj_name, col_label)
            if key in seen:
                return
            seen.add(key)
            obj = self.data_objects.get(obj_name)
            column = obj.columns.get(col_label) if obj else None
            if obj is None or column is None or not column.expression:
                return
            for sibling in find_placeholders(column.expression):
                if sibling in obj.columns:
                    walk(obj_name, sibling)
            for ref_object, ref_column in find_qualified_refs(column.expression):
                if ref_object not in self.data_objects:
                    continue
                if ref_object != object_name:
                    found.add(ref_object)
                walk(ref_object, ref_column)

        walk(object_name, column_label)
        return found

    def measure_join_objects(self, name: str) -> set[str]:
        """Objects a measure needs *joined* without sourcing values from them.

        Two kinds. A ``withinGroup`` column becomes the aggregate's ORDER BY,
        so it has to resolve while contributing no value. And any column the
        measure touches — its own, its filters', its filter context's — may be
        computed from another data object, which the expression names directly
        and so has to be joined.

        Deliberately separate from the objects a measure *sources*: that set
        drives multi-fact detection, and neither an ordering column nor an
        expression's neighbour is a second fact.

        Lives on the model because two callers need the same answer — the
        planner, which adds these to a query's join requirements, and
        composability, which must not advertise a measure the planner will
        then refuse. Computed independently, they drifted.
        """
        measure = self.effective_measures.get(name)
        if measure is None:
            return set()

        result: set[str] = set()
        columns: list[tuple[str, str]] = [
            (c.view, c.column) for c in measure.columns if c.view and c.column
        ]

        within = measure.within_group.column if measure.within_group is not None else None
        if within is not None and within.view:
            result.add(within.view)
            if within.column:
                columns.append((within.view, within.column))

        def collect(item: MeasureFilterItem) -> None:
            if isinstance(item, MeasureFilter):
                if item.column and item.column.view and item.column.column:
                    columns.append((item.column.view, item.column.column))
            elif isinstance(item, MeasureFilterGroup):
                for child in item.filters:
                    collect(child)

        for fi in measure.filters:
            collect(fi)

        # filterContext.include is resolved by a wrapper that runs after join
        # planning, over the joins planning chose — so its dependencies have to
        # be known here. Both field forms the wrapper accepts.
        if measure.filter_context is not None:
            for incl in measure.filter_context.include:
                dim = self.dimensions.get(incl.field)
                if dim is not None:
                    if dim.view and dim.column:
                        result.add(dim.view)
                        columns.append((dim.view, dim.column))
                    continue
                obj_name, _, col_name = incl.field.partition(".")
                obj_name, col_name = obj_name.strip(), col_name.strip()
                obj = self.data_objects.get(obj_name)
                if obj is not None and col_name in obj.columns:
                    result.add(obj_name)
                    columns.append((obj_name, col_name))

        if measure.expression:
            columns.extend(find_qualified_refs(measure.expression))

        for object_name, column_label in columns:
            result |= self.column_reference_objects(object_name, column_label)
        return result

    def dimension_join_objects(self, name: str) -> set[str]:
        """Objects a dimension needs joined besides the one it belongs to.

        Its column may be computed from another data object's column, which is
        inlined wherever the dimension is projected or filtered.
        """
        dim = self.dimensions.get(name)
        if dim is None or not dim.view or not dim.column:
            return set()
        return self.column_reference_objects(dim.view, dim.column)

    def common_join_targets(
        self,
        objects: list[str],
        path_overrides: dict[tuple[str, str], str] | None = None,
    ) -> list[str]:
        """Every data object all of *objects* join to directly, in name order.

        The candidates for conforming independent facts to a shared grain. More
        than one is an ambiguity rather than a tie to break: two facts sharing
        both a calendar and a store conform to different numbers depending which
        is used, so callers refuse rather than pick.

        Which joins count depends on the query's active ``usePathNames``: see
        :meth:`effective_joins`.
        """
        reachable_targets = {
            name: {join.join_to for join in self.effective_joins(name, path_overrides)}
            for name in objects
        }
        # A candidate has to be reached by every object, and counts as reaching
        # itself: an expression may read a column of the very object the facts
        # conform to (``Sales.Qty * Returns.Qty * Calendar.Factor``), and
        # intersecting Calendar's own join targets in would leave nothing, since
        # a conformed dimension typically joins to nothing.
        pool = set(objects) | {
            target for targets in reachable_targets.values() for target in targets
        }
        return sorted(
            candidate
            for candidate in pool
            if all(name == candidate or candidate in reachable_targets[name] for name in objects)
        )

    def unnest_root(self, name: str) -> str:
        """The nearest ancestor of *name* that a FROM clause can actually name.

        A ``nestedIn`` object's rows are an array column on its parent, so they
        exist only inside the parent's row: it can never be a query's base
        object nor a CFL leg's root, and it is never what a plan selects *from*.
        Walking up gives the object that can be, and it always covers what the
        nested one does, since the parent reaches the child and not the reverse.

        Returns *name* unchanged for an ordinary object, and stops on a chain
        that loops - the semantic validator refuses one, but this is reached
        from the compiler, which must terminate on any model it is handed.
        """
        seen: set[str] = set()
        cursor = name
        while cursor not in seen:
            obj = self.data_objects.get(cursor)
            if obj is None or obj.nested_in is None:
                return cursor
            seen.add(cursor)
            cursor = obj.nested_in.data_object
        return cursor

    @property
    def fiscal_start_month(self) -> int:
        """The month (1-12) the fiscal year starts in: ``settings.fiscalYearStartMonth``."""
        return self.settings.fiscal_year_start_month if self.settings else 1

    @property
    def week_start(self) -> WeekStart:
        """The day a week begins on: ``settings.weekStart``."""
        return self.settings.week_start if self.settings else WeekStart.MONDAY

    @property
    def effective_measures(self) -> dict[str, Measure]:
        """Declared measures plus synthesized row-count measures (declared win).

        The single source of truth for the model's queryable measure namespace.
        Synthesized counts are *not* persisted on ``measures`` (they never
        roundtrip through YAML/OSI) — they are computed on demand here so every
        read/resolve surface sees them as ordinary named measures.
        """
        from orionbelt.models.synthesis import synthesize_count_measures

        scope = _effective_measures_scope.get()
        if scope is not None:
            entry = scope.get(id(self))
            if entry is not None and entry[0] is self:
                return entry[1]
        merged = dict(self.measures)
        merged.update(synthesize_count_measures(self))
        if scope is not None:
            scope[id(self)] = (self, merged)
        return merged

    def reaggregated_measure(self, name: str) -> tuple[str, Measure] | None:
        """The measure a reaggregate metric's first stage reads, with its name.

        Follows ``measure`` through nested reaggregate metrics, and a cumulative
        metric a first stage reads, down to the measure at the bottom: that is
        the fact every stage reads and the source of the values each one
        aggregates again. ``None`` when the chain ends anywhere else.
        """
        seen: set[str] = set()
        measures = self.effective_measures
        while name not in measures:
            metric = self.metrics.get(name)
            if (
                metric is None
                or metric.type not in (MetricType.REAGGREGATE, MetricType.CUMULATIVE)
                or metric.measure is None
                or name in seen
            ):
                return None
            seen.add(name)
            name = metric.measure
        return name, measures[name]

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        """Reject invalid names early. Pydantic validators raise ValueError
        which the loader turns into a model-validation error.

        Empty / whitespace-only strings are treated as ``None`` rather than
        passed through, so an empty ``name:`` in YAML falls back to the
        filename stem at startup.
        """
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("name must be a string")
        if not v.strip():
            return None
        # Use the same normalization pipeline the loader uses, so an OBML
        # `name:` that's invalid surfaces during parse-time rather than
        # only at startup. The normalized value is stored on the model.
        from orionbelt.models.identifiers import (
            ModelNameError,
            normalize_model_name,
        )

        try:
            return normalize_model_name(v, source="OBML `name:` field")
        except ModelNameError as exc:
            raise ValueError(str(exc)) from None
