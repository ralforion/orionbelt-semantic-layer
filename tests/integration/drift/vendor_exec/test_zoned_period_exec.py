# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Periods of a timestamp with a zone, read in the model's query zone, on every engine.

The rows lie on both sides of midnight in Berlin and of the days its clocks
change, so each grain has a period with two offsets. Snowflake keeps an offset
for each value and compares values as moments: such a period was two rows there,
and a filter on it read its date in the session's zone. One table of expected
values, computed from the rows and never from SQL, holds for all eight engines.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from orionbelt.compiler.federation import FederatedLeg
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.validator import format_sql
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import datasource_selection
from orionbelt.service.federated_executor import combine, injected_fact_leg, normalize_leg
from orionbelt.service.model_store import ModelStore

from .conftest import VendorTarget
from .test_pop_sub_day_exec import OTHER_TIMESTAMP, VENDORS
from .test_pop_timestamp_exec import FISCAL_START, GRAINS, _floor
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

BERLIN = ZoneInfo("Europe/Berlin")
TABLE = "zoned_period"
RETURNS = "zoned_period_returns"

#: The type a moment is stored in, and whether its literal names an offset.
MOMENT = {**OTHER_TIMESTAMP, "mysql": "DATETIME", "dremio": "TIMESTAMP"}
UNZONED = ("clickhouse", "mysql", "dremio")

#: (id, region, moment in UTC, amount). Each amount is a bit of its own, so a sum
#: names the rows it adds up.
ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("e01", "north", "2022-12-31 22:30:00", 1),
    ("e02", "north", "2022-12-31 23:30:00", 2),
    ("e03", "south", "2023-03-25 10:00:00", 4),
    ("e04", "north", "2023-03-31 22:30:00", 8),
    ("e05", None, "2023-07-01 10:00:00", 16),
    ("e06", "south", "2023-10-28 10:00:00", 32),
    ("e07", "north", "2023-10-30 10:00:00", 64),
    ("e08", "north", "2023-12-31 23:00:00", 128),
    ("e09", "south", "2024-03-30 23:00:00", 256),
    ("e10", "north", "2024-03-31 21:59:59", 512),
    ("e11", "north", "2024-03-31 22:00:00", 1024),
    ("e12", None, None, 2048),
    ("e13", "south", "2024-10-26 22:00:00", 4096),
    ("e14", "north", "2024-10-27 22:59:59", 8192),
]
RETURN_ROWS = [
    ("r1", "north", "2023-03-31 22:30:00", 1),
    ("r2", "south", "2024-03-31 21:59:59", 2),
    ("r3", "north", "2024-10-27 22:59:59", 4),
]
SINCE = "2024-04-01"


def _yaml(
    target: VendorTarget,
    grain: str,
    *,
    zone: str | None = "Europe/Berlin",
    default_zone: str | None = None,
    result_type: str = "timestamp_tz",
    static: bool = False,
    table: str = TABLE,
    federated: bool = False,
    since: tuple[str, list[str]] = ("gte", [SINCE]),
) -> str:
    since_values = ", ".join(f"{{dataType: string, valueString: '{v}'}}" for v in since[1])
    static_filter = (
        f"filters: [{{dataObject: Events, column: At, operator: '>=', value: '{SINCE}'}}]"
    )
    unit = grain.removeprefix("fiscal_")
    to_date = "quarter" if unit in ("day", "week", "month") else "year"
    schema = SCHEMAS.get(target.dialect, "")
    facts, regions = (
        ("dataSource: facts", "dataSource: regions") if federated else ("countable: true",) * 2
    )
    return f"""
version: "1.0"
name: zoned_period
settings:
  fiscalYearStartMonth: {FISCAL_START}
  {f"queryTimezone: {zone}" if zone else ""}
  {f"defaultTimezone: {default_zone}" if default_zone else ""}
dataObjects:
  Regions:
    code: {table}_regions
    schema: '{schema}'
    {regions}
    columns:
      Region: {{code: region, abstractType: string, primaryKey: true}}
  Events:
    code: {table}
    schema: '{schema}'
    {facts}
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Event Region: {{code: region, abstractType: string}}
      At: {{code: event_time, abstractType: timestamp_tz}}
      Later: {{expression: 'COALESCE({{At}}, {{At}})', abstractType: timestamp_tz}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Regions, columnsFrom: [Event Region], columnsTo: [Region]}}
  Returns:
    code: {table}_returns
    schema: '{schema}'
    {facts}
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Return Region: {{code: region, abstractType: string}}
      Back: {{code: event_time, abstractType: timestamp_tz}}
      Quantity: {{code: amount, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Regions
        columnsFrom: [Return Region]
        columnsTo: [Region]
dimensions:
  Event Region: {{dataObject: Events, column: Event Region, resultType: string}}
  Region: {{dataObject: Regions, column: Region, resultType: string}}
  At: {{dataObject: Events, column: At, resultType: timestamp_tz}}
  Period: {{dataObject: Events, column: At, resultType: {result_type}, timeGrain: {grain}}}
  Hour: {{dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: hour}}
  Hour At: {{dataObject: Events, column: At, resultType: timestamp, timeGrain: hour}}
  Later: {{dataObject: Events, column: Later, resultType: timestamp_tz, timeGrain: {grain}}}
  Later Time: {{dataObject: Events, column: Later, resultType: timestamp_tz}}
  Back: {{dataObject: Returns, column: Back, resultType: {result_type}, timeGrain: {grain}}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
  Quantity:
    {{columns: [{{dataObject: Returns, column: Quantity}}], aggregation: sum, resultType: float}}
  Since:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filters:
      - column: {{dataObject: Events, column: At}}
        operator: {since[0]}
        values: [{since_values}]
  Regions:
    columns: [{{dataObject: Regions, column: Region}}]
    aggregation: count_distinct
    resultType: int
  All Time:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    total: true
  Scoped:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filterContext: {{include: [{{field: Period, op: '>=', value: '{SINCE}'}}]}}
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      {{timeDimension: Period, grain: {grain}, offset: -1, offsetGrain: {unit},
        comparison: previousValue}}
  Share: {{expression: '{{[Revenue]}} / {{[All Time]}}'}}
  Running: {{type: cumulative, measure: Revenue, timeDimension: Period}}
  Rolling: {{type: cumulative, measure: Revenue, timeDimension: Period, window: 3}}
  To Date: {{type: cumulative, measure: Revenue, timeDimension: Period, grainToDate: {to_date}}}
  Hours To Date: {{type: cumulative, measure: Revenue, timeDimension: Hour, grainToDate: quarter}}
  Days Back:
    type: cumulative
    measure: Revenue
    timeDimension: Period
    windowSpan: {{count: 40, unit: day}}
  Hours Back:
    type: cumulative
    measure: Revenue
    timeDimension: Period
    windowSpan: {{count: 36, unit: hour}}
{static_filter if static else ""}
"""


def _model(
    target: VendorTarget, grain: str, *, later: str | None = None, **asked: Any
) -> SemanticModel:
    yaml_text = _yaml(target, grain, **asked)
    if later is not None:
        yaml_text = yaml_text.replace("COALESCE({At}, {At})", later)
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _clock(moment: str, zone: ZoneInfo = BERLIN) -> datetime:
    return datetime.fromisoformat(moment).replace(tzinfo=UTC).astimezone(zone).replace(tzinfo=None)


def _periods(grain: str, zone: ZoneInfo = BERLIN) -> dict[date | None, int]:
    sums: dict[date | None, int] = defaultdict(int)
    for _, _, moment, amount in ROWS:
        sums[_floor(_clock(moment, zone).date(), grain) if moment else None] += amount
    return dict(sums)


def _day(value: Any) -> date | None:
    return None if value is None else date.fromisoformat(str(value)[:10])


def _whole(value: Any) -> int:
    return 0 if value is None else int(Decimal(str(value)))


def _run(target: VendorTarget, model: SemanticModel, **body: Any) -> list[dict[str, Any]]:
    sql = CompilationPipeline().compile(QueryObject.model_validate(body), model, target.dialect).sql
    return [{str(k).lower(): v for k, v in row.items()} for row in target.execute(sql)]


def _revenue(target: VendorTarget, model: SemanticModel, *where: tuple[str, str, Any]) -> int:
    """The revenue of the rows a filter keeps: each one's bit."""
    rows = _run(
        target,
        model,
        select={"measures": ["Revenue"]},
        where=[{"field": field, "op": op, "value": value} for field, op, value in where],
    )
    return _whole(rows[0]["revenue"])


def _load(target: VendorTarget, moment_type: str, table: str = TABLE) -> None:
    suffix = "" if target.dialect in UNZONED else "+00:00"
    columns = [("id", 0), ("region", 0), ("event_time", moment_type), ("amount", 1)]
    for name, rows in ((table, ROWS), (f"{table}_returns", RETURN_ROWS)):
        _create(target, name, columns, [(i, r, t and f"{t}{suffix}", a) for i, r, t, a in rows])
    _create(target, f"{table}_regions", [("region", 0)], [("north",), ("south",)])


@pytest.fixture(scope="module", params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    vendor: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    _load(vendor, MOMENT[vendor.dialect])
    return vendor


@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", GRAINS)
def test_a_period_is_one_row(target: VendorTarget, grain: str, result_type: str) -> None:
    model = _model(target, grain, result_type=result_type)
    rows = _run(target, model, select={"dimensions": ["Period"], "measures": ["Revenue"]})
    assert [len(rows), {_day(r["period"]): _whole(r["revenue"]) for r in rows}] == [
        len(_periods(grain)),
        _periods(grain),
    ]


@pytest.mark.parametrize("grain", GRAINS)
def test_a_filter_on_a_period(target: VendorTarget, grain: str) -> None:
    model = _model(target, grain)
    sums = {period: revenue for period, revenue in _periods(grain).items() if period}
    first, *_, last = sorted(sums)
    middle = sorted(sums)[len(sums) // 2]

    def kept(admits: Any) -> int:
        return sum(revenue for period, revenue in sums.items() if admits(period))

    for period in (first, middle, last):
        got = _revenue(target, model, ("Period", "=", str(period)))
        assert got == sums[period], period
    assert _revenue(target, model, ("Period", ">=", str(middle))) == kept(lambda p: p >= middle)
    assert _revenue(target, model, ("Period", ">", str(middle))) == kept(lambda p: p > middle)
    assert _revenue(target, model, ("Period", "<", str(middle))) == kept(lambda p: p < middle)
    between = ("Period", "between", [str(first), str(middle)])
    assert _revenue(target, model, between) == kept(lambda p: first <= p <= middle)
    several = ("Period", "in", [str(first), str(last)])
    assert _revenue(target, model, several) == kept(lambda p: p in (first, last))
    shown = _run(
        target,
        model,
        select={"dimensions": ["Period"], "measures": ["Revenue"]},
        where=[{"field": "Period", "op": ">=", "value": str(middle)}],
    )
    assert {_day(r["period"]): _whole(r["revenue"]) for r in shown} == {
        period: revenue for period, revenue in sums.items() if period >= middle
    }


#: The zone a model setting no queryTimezone is read in: its defaultTimezone, else UTC.
MODEL_ZONES = {"utc": (None, ZoneInfo("UTC")), "default": ("Europe/Berlin", BERLIN)}


@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("settings", MODEL_ZONES)
def test_without_a_query_zone_a_period_is_the_model_zones(
    target: VendorTarget, grain: str, settings: str
) -> None:
    """Written into the SQL, so every engine answers the same, whatever zone
    its session runs in; a filter compares the period there too."""
    default_zone, zone = MODEL_ZONES[settings]
    model = _model(target, grain, zone=None, default_zone=default_zone)
    want = _periods(grain, zone)
    rows = _run(target, model, select={"dimensions": ["Period"], "measures": ["Revenue"]})
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == want
    middle = sorted(p for p in want if p)[len(want) // 2]
    assert _revenue(target, model, ("Period", "=", str(middle))) == want[middle]
    since = sum(v for p, v in want.items() if p and p >= middle)
    assert _revenue(target, model, ("Period", ">=", str(middle))) == since


@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", GRAINS)
def test_having_on_a_period(target: VendorTarget, grain: str, result_type: str) -> None:
    """It compares what the rows are grouped by, and keeps the rows ``where`` would."""
    model = _model(target, grain, result_type=result_type)
    sums = {period: revenue for period, revenue in _periods(grain).items() if period}
    middle = sorted(sums)[len(sums) // 2]
    for op, value, admits in (
        (">=", str(middle), lambda p: p >= middle),
        ("<", str(middle), lambda p: p < middle),
        ("in", [str(middle)], lambda p: p == middle),
    ):
        rows = _run(
            target,
            model,
            select={"dimensions": ["Period"], "measures": ["Revenue"]},
            having=[{"field": "Period", "op": op, "value": value}],
        )
        assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == {
            period: revenue for period, revenue in sums.items() if admits(period)
        }, op


@pytest.mark.parametrize("extra", ["Running", "Share", "Scoped", "Regions"])
@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", ["day", "month", "quarter", "fiscal_quarter"])
def test_having_beside_another_query(
    target: VendorTarget, grain: str, result_type: str, extra: str
) -> None:
    """Moved past a window, it compares the period shown, which is in the zone already."""
    rows = _run(
        target,
        _model(target, grain, result_type=result_type),
        select={"dimensions": ["Period"], "measures": ["Revenue", extra]},
        having=[{"field": "Period", "op": ">=", "value": "2024-01-01"}],
    )
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == {
        p: v for p, v in _periods(grain).items() if p and str(p) >= "2024-01-01"
    }


@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", ["day", "month", "quarter", "fiscal_quarter"])
def test_having_on_a_period_and_a_scoped_measure(
    target: VendorTarget, grain: str, result_type: str
) -> None:
    """The predicate on the scoped measure moves out of the grouped query, and
    the rest of its ``having`` is written again there: the period named as the
    planner names it, or MySQL and ClickHouse refused it."""
    rows = _run(
        target,
        _model(target, grain, result_type=result_type),
        select={"dimensions": ["Period"], "measures": ["Revenue", "Scoped"]},
        having=[
            {"field": "Period", "op": ">=", "value": "2024-01-01"},
            {"field": "Scoped", "op": ">", "value": 0},
        ],
    )
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == {
        p: v for p, v in _periods(grain).items() if p and str(p) >= SINCE
    }


def _regions(grain: str) -> dict[date | None, int]:
    """The regions each period's events name, counted once."""
    named: dict[date | None, set[str]] = defaultdict(set)
    for _, region, moment, _ in ROWS:
        period = _floor(_clock(moment).date(), grain) if moment else None
        named[period].update([region] if region else [])
    return {period: len(regions) for period, regions in named.items()}


@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", ["day", "month", "quarter", "fiscal_quarter"])
def test_having_on_a_period_and_a_deduplicated_measure(
    target: VendorTarget, grain: str, result_type: str
) -> None:
    """As beside a scoped measure: the predicate on the deduplicated count moves
    out, and the period's is written again in the grouped query."""
    rows = _run(
        target,
        _model(target, grain, result_type=result_type),
        select={"dimensions": ["Period"], "measures": ["Revenue", "Regions"]},
        having=[
            {"field": "Period", "op": ">=", "value": "2024-01-01"},
            {"field": "Regions", "op": ">", "value": 0},
        ],
    )
    regions = _regions(grain)
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == {
        p: v
        for p, v in _periods(grain).items()
        if p and str(p) >= "2024-01-01" and regions.get(p, 0) > 0
    }


def _kind(value: Any) -> tuple[str, bool]:
    """A value's Python type, and whether it carries an offset."""
    return type(value).__name__, getattr(value, "tzinfo", None) is not None


@pytest.mark.parametrize("filtered", [False, True], ids=["all", "where"])
@pytest.mark.parametrize("grain", GRAINS)
def test_a_deduplicated_measure_by_the_period(
    target: VendorTarget, grain: str, filtered: bool
) -> None:
    """Regions is counted once per period, and the regions without events are
    added with no period. MySQL writes a quarter, and every engine a week, as
    SQL text around the column: those rows read it from the events, which they
    never join. Their NULL period leaves the type of every period as it is
    without them: on DuckDB and Postgres it made each one a moment."""
    since = "2024-01-01"
    model = _model(target, grain)
    where = [{"field": "Period", "op": ">=", "value": since}] if filtered else []
    rows = _run(
        target,
        model,
        select={"dimensions": ["Period"], "measures": ["Revenue", "Regions"]},
        where=where,
    )
    regions = _regions(grain)
    assert {_day(r["period"]): (_whole(r["revenue"]), _whole(r["regions"])) for r in rows} == {
        p: (v, regions[p])
        for p, v in _periods(grain).items()
        if not filtered or (p and str(p) >= since)
    }
    alone = _run(
        target, model, select={"dimensions": ["Period"], "measures": ["Revenue"]}, where=where
    )
    assert {_kind(r["period"]) for r in rows} == {_kind(r["period"]) for r in alone}


@pytest.mark.parametrize("field", ["Hour", "At"])
def test_having_on_the_time(target: VendorTarget, field: str) -> None:
    rows = _run(
        target,
        _model(target, "month"),
        select={"dimensions": [field], "measures": ["Revenue"]},
        having=[{"field": field, "op": ">=", "value": SINCE}],
    )
    assert sum(_whole(r["revenue"]) for r in rows) == SINCE_SUM


SINCE_SUM = sum(a for _, _, t, a in ROWS if t and str(_clock(t)) >= SINCE)


@pytest.mark.parametrize("field", ["At", "Events.At", "Hour", "Later"])
def test_a_filter_on_the_time(target: VendorTarget, field: str) -> None:
    """By the clock the period is read by: its date starts at Berlin's midnight."""
    model = _model(target, "day")
    total = sum(a for _, _, t, a in ROWS if t)
    assert _revenue(target, model, (field, ">=", SINCE)) == SINCE_SUM
    assert _revenue(target, model, (field, "<", SINCE)) == total - SINCE_SUM
    assert _revenue(target, model, (field, "=", f"{SINCE} 00:00:00")) == 1024


def test_a_period_literal(target: VendorTarget) -> None:
    model = _model(target, "month")
    second = sum(a for _, _, t, a in ROWS if t and "2024-04-01" <= str(_clock(t)) < "2024-07-01")
    assert _revenue(target, model, ("Period", "=", "2024-Q2")) == second
    assert _revenue(target, model, ("At", "=", "2024-Q2")) == second


@pytest.mark.parametrize("measure", ["Since", "Scoped"])
def test_a_measure_s_own_filter(target: VendorTarget, measure: str) -> None:
    rows = _run(target, _model(target, "month"), select={"measures": [measure]})
    assert _whole(rows[0][measure.lower()]) == SINCE_SUM


def test_a_static_filter(target: VendorTarget) -> None:
    assert _revenue(target, _model(target, "month", static=True)) == SINCE_SUM


@pytest.mark.parametrize("field", ["Back", "Returns.Back"])
def test_a_filter_inside_exists(target: VendorTarget, field: str) -> None:
    """Only the north returned something from October on, only the south in March."""
    for since, until, regions in (
        ("2024-10-01", "2024-11-01", {"north"}),
        ("2024-03-01", "2024-04-01", {"south"}),
    ):
        inner = [
            {"field": field, "op": ">=", "value": since},
            {"field": field, "op": "<", "value": until},
        ]
        rows = _run(
            target,
            _model(target, "month"),
            select={"dimensions": ["Region"], "measures": ["Revenue"]},
            where=[
                {
                    "field": "Region",
                    "op": "exists",
                    "subquery": {"dataObject": "Returns", "filter": inner},
                }
            ],
        )
        assert {r["region"] for r in rows} == regions


def test_a_filter_on_raw_rows(target: VendorTarget, request: pytest.FixtureRequest) -> None:
    if target.dialect == "bigquery":
        reason = "BigQuery takes no dot in a column's name, 'Events.Event ID'"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    rows = _run(
        target,
        _model(target, "day"),
        select={"fields": ["Events.Event ID"]},
        where=[{"field": "Events.At", "op": ">=", "value": SINCE}],
    )
    got = {value for row in rows for value in row.values()}
    assert got == {i for i, _, t, _ in ROWS if t and str(_clock(t)) >= SINCE}


@pytest.mark.parametrize("grain", ["month", "quarter", "fiscal_quarter", "year"])
def test_metrics_across_periods(target: VendorTarget, grain: str) -> None:
    select = {
        "dimensions": ["Period"],
        "measures": ["Revenue", "Running", "Rolling", "To Date"],
    }
    rows = _run(target, _model(target, grain), select=select)
    got = {
        _day(r["period"]): tuple(_whole(r[m]) for m in ("running", "rolling", "to date"))
        for r in rows
        if r["period"] is not None
    }
    sums = {period: revenue for period, revenue in _periods(grain).items() if period}
    months = {"month": 1, "quarter": 3, "fiscal_quarter": 3, "year": 12}[grain]
    to_date = "quarter" if grain == "month" else "year"

    def back(later: date, earlier: date) -> int:
        return ((later.year - earlier.year) * 12 + later.month - earlier.month) // months

    def total(period: date, admits: Any) -> int:
        return sum(v for p, v in sums.items() if p <= period and admits(p))

    assert got == {
        period: (
            total(period, lambda p: True),
            total(period, lambda p, period=period: back(period, p) <= 2),
            total(period, lambda p, period=period: _floor(p, to_date) == _floor(period, to_date)),
        )
        for period in sums
    }


@pytest.mark.parametrize("grain", ["day", "month"])
def test_a_span_of_time(target: VendorTarget, grain: str) -> None:
    """The rows of the days, or the hours, up to the end of the period."""
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Days Back", "Hours Back"]}
    rows = _run(target, _model(target, grain), select=select)
    got = {
        _day(r["period"]): (_whole(r["days back"]), _whole(r["hours back"]))
        for r in rows
        if r["period"] is not None
    }

    def spanned(period: date, span: timedelta) -> int:
        after = _floor(period + timedelta(days=1 if grain == "day" else 31), grain)
        end = datetime(after.year, after.month, after.day)
        return sum(a for _, _, t, a in ROWS if t and end - span <= _clock(t) < end)

    assert got == {
        p: (spanned(p, timedelta(days=40)), spanned(p, timedelta(hours=36)))
        for p in _periods(grain)
        if p
    }


def test_hours_to_date(target: VendorTarget) -> None:
    """A quarter to date by the hour reaches across the day the clocks change."""
    select = {"dimensions": ["Hour", "Hour At"], "measures": ["Revenue", "Hours To Date"]}
    rows = _run(target, _model(target, "month"), select=select)
    got = {str(r["hour at"])[:13]: _whole(r["hours to date"]) for r in rows if r["hour at"]}
    clocks = {i: (_clock(t), a) for i, _, t, a in ROWS if t}

    def to_date(hour: datetime) -> int:
        quarter = _floor(hour.date(), "quarter")
        last = hour + timedelta(hours=1)
        return sum(
            a for t, a in clocks.values() if t < last and _floor(t.date(), "quarter") == quarter
        )

    hours = {t.replace(minute=0, second=0) for t, _ in clocks.values()}
    assert got == {str(hour)[:13]: to_date(hour) for hour in hours}


@pytest.mark.parametrize("grain", GRAINS)
def test_the_prior_period(target: VendorTarget, grain: str) -> None:
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Prior"]}
    rows = _run(target, _model(target, grain), select=select)
    got = {_day(r["period"]): (_whole(r["revenue"]), _whole(r["prior"])) for r in rows}
    sums = _periods(grain)

    def prior(period: date) -> int:
        day = period - timedelta(days=1)
        return sums.get(_floor(day, grain), 0)

    assert got == {p: (v, prior(p) if p else 0) for p, v in sums.items()}


@pytest.mark.parametrize("result_type", ["timestamp_tz", "string"])
@pytest.mark.parametrize("grain", ["month", "quarter"])
def test_two_facts(target: VendorTarget, grain: str, result_type: str) -> None:
    """The union of the two facts' legs groups by the same period. A leg pads the
    other fact's period with a NULL of the type it is projected as, a clock time."""
    select = {"dimensions": ["Region", "Period", "Back"], "measures": ["Revenue", "Quantity"]}
    rows = _run(target, _model(target, grain, result_type=result_type), select=select)
    for column, measure, source in (
        ("period", "revenue", ROWS),
        ("back", "quantity", RETURN_ROWS),
    ):
        want: dict[date, int] = defaultdict(int)
        for _, _, moment, amount in source:
            if moment:
                want[_floor(_clock(moment).date(), grain)] += amount
        shown = [r for r in rows if r[column] is not None]
        keys = [(r["region"], _day(r[column])) for r in shown]
        assert len(keys) == len(set(keys))
        got: dict[date | None, int] = defaultdict(int)
        for r in shown:
            got[_day(r[column])] += _whole(r[measure])
        assert dict(got) == dict(want)


#: A time from a number, which no zone is applied to: each engine's own function.
FROM_SECONDS = {
    "bigquery": "TIMESTAMP_SECONDS(1700000000 + LENGTH({Event}))",
    "clickhouse": "toDateTime(1700000000 + length({Event}))",
    "databricks": "timestamp_seconds(1700000000 + length({Event}))",
    "dremio": "TO_TIMESTAMP(1700000000 + LENGTH({Event}))",
    "duckdb": "TO_TIMESTAMP(1700000000 + LENGTH({Event}))",
    "mysql": "FROM_UNIXTIME(1700000000 + LENGTH({Event}))",
    "oracle": (
        "TO_TIMESTAMP('1970-01-01', 'YYYY-MM-DD')"
        " + NUMTODSINTERVAL(1700000000 + LENGTH({Event}), 'SECOND')"
    ),
    "postgres": "TO_TIMESTAMP(1700000000 + LENGTH({Event}))",
    "snowflake": "TO_TIMESTAMP_TZ(1700000000 + LENGTH({Event}))",
}


def test_two_facts_beside_a_computed_time_read_in_no_zone(target: VendorTarget) -> None:
    """A computed column converting no time keeps its own type, which the other
    fact's leg pads it with: BigQuery took no ``DATETIME`` NULL beside the
    ``TIMESTAMP`` of ``TIMESTAMP_SECONDS``. Every event's is a few seconds past
    2023-11-14 22:13:20 UTC, in November in any zone."""
    model = _model(target, "month", later=FROM_SECONDS[target.dialect].replace("'", "''"))
    select = {"dimensions": ["Later", "Back"], "measures": ["Revenue", "Quantity"]}
    rows = _run(target, model, select=select)
    later = [r for r in rows if r["later"] is not None]
    assert {_day(r["later"]) for r in later} == {date(2023, 11, 1)}
    assert sum(_whole(r["revenue"]) for r in later) == sum(a for *_, a in ROWS)
    assert sum(_whole(r["quantity"]) for r in rows if r["back"] is not None) == sum(
        q for *_, q in RETURN_ROWS
    )


#: Computed times moved on from the time read in the zone, so clock times there
#: too, and the hours they show for a clock time.
MOVED_ON = {
    "date_add('minute', 0, {At})": lambda clock: clock,
    "date_add('hour', 1, date_trunc('hour', {At}))": lambda clock: (
        clock.replace(minute=0, second=0) + timedelta(hours=1)
    ),
}


def _shown_clock(value: Any) -> datetime:
    """A value as the clock time it shows in Berlin: one without a zone is one."""
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    return value.astimezone(BERLIN).replace(tzinfo=None) if value.tzinfo else value


def _beside_back(target: VendorTarget, model: SemanticModel, dimension: str, key: Any) -> None:
    """*dimension* and the other fact's ``Back``: the other fact's leg pads each
    with a NULL of the type the first projects it as. *key* is the value a row
    of ``ROWS`` is in, by its clock time in Berlin."""
    select = {"dimensions": [dimension, "Back"], "measures": ["Revenue", "Quantity"]}
    rows = _run(target, model, select=select)
    want: dict[Any, int] = defaultdict(int)
    for _, _, moment, amount in ROWS:
        if moment:
            want[key(_clock(moment))] += amount
    got: dict[Any, int] = defaultdict(int)
    for r in rows:
        if r[dimension.lower()] is not None:
            got[_shown_clock(r[dimension.lower()]).replace(microsecond=0)] += _whole(r["revenue"])
    assert dict(got) == dict(want)
    assert sum(_whole(r["quantity"]) for r in rows if r["back"] is not None) == sum(
        q for *_, q in RETURN_ROWS
    )


@pytest.mark.parametrize("later", list(MOVED_ON))
@pytest.mark.parametrize("dimension", ["Later", "Later Time"])
def test_two_facts_beside_a_time_moved_on(target: VendorTarget, later: str, dimension: str) -> None:
    """``date_add`` of a time read in the zone is a clock time too, by the month
    and without a grain: the other fact's leg pads it with a NULL ``timestamp``.
    BigQuery refused a ``TIMESTAMP`` NULL beside its ``DATETIME``, and Databricks
    read the clock time as a moment in UTC beside a ``TIMESTAMP`` NULL."""
    model = _model(target, "month", later=later.replace("'", "''"))
    shown = MOVED_ON[later]

    def month(clock: datetime) -> datetime:
        return datetime.combine(_floor(shown(clock).date(), "month"), datetime.min.time())

    _beside_back(target, model, dimension, month if dimension == "Later" else shown)


def test_two_facts_beside_the_time_itself(target: VendorTarget) -> None:
    """The time itself is the clock time read in the zone as well, which the other
    fact's leg pads with a NULL ``timestamp`` as it does a period."""
    _beside_back(target, _model(target, "month"), "At", lambda clock: clock)


#: A moment made of the time read in the zone: each engine's own function, whose
#: result is no clock time though it reads one.
FROM_A_CLOCK = {
    "bigquery": "TIMESTAMP(date_trunc('day', {At}), 'Europe/Berlin')",
    "clickhouse": "toTimeZone({At}, 'UTC')",
    "databricks": "to_utc_timestamp({At}, 'Europe/Berlin')",
    "dremio": "CONVERT_TIMEZONE('Europe/Berlin', 'UTC', {At})",
    "duckdb": "timezone('Europe/Berlin', {At})",
    "mysql": "TIMESTAMP({At})",
    "oracle": "FROM_TZ({At}, 'Europe/Berlin')",
    "postgres": "timezone('Europe/Berlin', {At})",
    "snowflake": "CONVERT_TIMEZONE('UTC', {At})",
}


def test_two_facts_beside_a_moment_made_of_a_clock_time(target: VendorTarget) -> None:
    """The type is the one its outermost function returns: BigQuery's
    ``TIMESTAMP(datetime, zone)`` is a moment, and a ``DATETIME`` NULL beside it
    was refused although it reads the time in the zone."""
    model = _model(target, "month", later=FROM_A_CLOCK[target.dialect].replace("'", "''"))
    select = {"dimensions": ["Later", "Back"], "measures": ["Revenue", "Quantity"]}
    rows = _run(target, model, select=select)
    timed = sum(a for _, _, t, a in ROWS if t)
    assert sum(_whole(r["revenue"]) for r in rows if r["later"] is not None) == timed
    assert sum(_whole(r["quantity"]) for r in rows if r["back"] is not None) == sum(
        q for *_, q in RETURN_ROWS
    )


@pytest.mark.parametrize("grain", ["month", "quarter"])
def test_subtotals(target: VendorTarget, grain: str) -> None:
    select = {"dimensions": ["Period", "Event Region"], "measures": ["Revenue"]}
    rows = _run(target, _model(target, grain), select=select, grouping="rollup")
    totals = [r for r in rows if _whole(r["_g_event region"]) and not _whole(r["_g_period"])]
    assert [len(totals), {_day(r["period"]): _whole(r["revenue"]) for r in totals}] == [
        len(_periods(grain)),
        _periods(grain),
    ]
    assert sum(_whole(r["revenue"]) for r in rows if _whole(r["_g_period"])) == sum(
        _periods(grain).values()
    )


@pytest.mark.parametrize("grain", ["month", "quarter"])
def test_a_federated_leg(target: VendorTarget, grain: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The regions on a data source of their own, the engine itself both times."""
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    store = ModelStore()
    model_id = store.load_model(_yaml(target, grain, federated=True)).model_id

    def rows(dimensions: list[str], **where: Any) -> list[dict[str, Any]]:
        body = {"select": {"dimensions": dimensions, "measures": ["Revenue"]}, **where}
        query = QueryObject.model_validate(body)
        plan = store.compile_query(model_id, query, target.dialect).federation
        assert plan is not None

        def run(leg: FederatedLeg) -> pa.Table:
            return normalize_leg(leg, pa.Table.from_pylist(target.execute(leg.sql)))

        tables = {leg.name: run(leg) for leg in plan.legs[1:]}
        fact, maps = injected_fact_leg(plan, tables, 100)
        tables.update(maps)
        tables["leg_0"] = run(fact)
        return combine(plan, tables, None).arrow_table.to_pylist()

    want: dict[Any, int] = defaultdict(int)
    for _, region, moment, amount in ROWS:
        day = moment and _floor(_clock(moment).date(), grain)
        want[day or None, region] += amount
    got = rows(["Period", "Region"])
    assert [len(got), {(_day(r["Period"]), r["Region"]): _whole(r["Revenue"]) for r in got}] == [
        len(want),
        dict(want),
    ]
    for field in ("Period", "At"):
        since = rows(["Region"], where=[{"field": field, "op": ">=", "value": SINCE}])
        assert sum(_whole(r["Revenue"]) for r in since) == SINCE_SUM, field


def test_sorted_limited_and_alone(target: VendorTarget) -> None:
    model = _model(target, "month")
    order = [{"field": "Period", "direction": "desc", "nulls": "last"}]
    rows = _run(
        target,
        model,
        select={"dimensions": ["Period"], "measures": ["Revenue"]},
        order_by=order,
        limit=3,
    )
    newest = sorted((p for p in _periods("month") if p), reverse=True)[:3]
    assert [_day(r["period"]) for r in rows] == newest
    rows = _run(target, model, select={"dimensions": ["Period"], "measures": []})
    assert sorted(map(str, (_day(r["period"]) for r in rows))) == sorted(
        map(str, _periods("month"))
    )


def test_sorted_by_the_time(target: VendorTarget) -> None:
    """By the time itself, which Snowflake and ClickHouse group by its clock time:
    they refused to sort by the column they no longer group by."""
    model = _model(target, "month")
    order = [{"field": "At", "direction": "desc", "nulls": "last"}]
    rows = _run(
        target, model, select={"dimensions": ["At"], "measures": ["Revenue"]}, order_by=order
    )
    moments = [datetime.fromisoformat(f"{t}+00:00") for _, _, t, _ in ROWS if t]
    want = sorted({m.astimezone(BERLIN).replace(tzinfo=None) for m in moments}, reverse=True)
    shown = [r["at"] for r in rows if r["at"] is not None]
    got = [v.astimezone(BERLIN).replace(tzinfo=None) if v.tzinfo else v for v in shown]
    assert got == want


@pytest.mark.parametrize("grain", ["day", "quarter"])
def test_the_sql_shown_is_the_sql_run(target: VendorTarget, grain: str) -> None:
    """A user who runs the SQL the API shows gets the rows OBSL returns."""
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Period"], "measures": ["Revenue"]},
            "where": [{"field": "Period", "op": ">=", "value": SINCE}],
        }
    )
    sql = CompilationPipeline().compile(query, _model(target, grain), target.dialect).sql

    def rows(statement: str) -> list[str]:
        return sorted(str(list(row.values())) for row in target.execute(statement))

    assert rows(format_sql(sql, target.dialect)) == rows(sql)


# -- Snowflake, whose values keep an offset of their own -------------------------


@pytest.fixture(scope="module", params=["TIMESTAMP_TZ", "TIMESTAMP_LTZ"])
def snowflake(request: pytest.FixtureRequest, vendor_snowflake: VendorTarget) -> VendorTarget:
    _load(vendor_snowflake, request.param, f"{TABLE}_own")
    return vendor_snowflake


SESSIONS = ["UTC", "America/Los_Angeles", "Asia/Kolkata"]


@pytest.fixture
def session(request: pytest.FixtureRequest, vendor_snowflake: VendorTarget) -> Any:
    before = vendor_snowflake.execute("SHOW PARAMETERS LIKE 'TIMEZONE'")[0]["value"]
    vendor_snowflake.execute(f"ALTER SESSION SET TIMEZONE = '{request.param}'")
    yield request.param
    vendor_snowflake.execute(f"ALTER SESSION SET TIMEZONE = '{before}'")


@pytest.mark.parametrize("result_type", ["timestamp_tz", "string"])
@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_the_offset_a_period_returns(
    snowflake: VendorTarget, session: str, grain: str, result_type: str
) -> None:
    """Berlin's, at the period's start, whatever the session's zone is."""
    model = _model(snowflake, grain, result_type=result_type, table=f"{TABLE}_own")
    select = {"dimensions": ["Period"], "measures": ["Revenue"]}
    rows = _run(snowflake, model, select=select)
    got = {r["period"] and r["period"].isoformat(): _whole(r["revenue"]) for r in rows}
    assert got == {
        period and datetime(period.year, period.month, period.day, tzinfo=BERLIN).isoformat(): sums
        for period, sums in _periods(grain).items()
    }
    assert _revenue(snowflake, model, ("Period", ">=", SINCE)) == sum(
        v for p, v in _periods(grain).items() if p and str(p) >= SINCE
    )


@pytest.mark.parametrize("extra", ["Running", "Share", "Scoped", "Regions"])
@pytest.mark.parametrize("grain", ["day", "month", "quarter"])
@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_having_in_every_session(
    snowflake: VendorTarget, session: str, grain: str, extra: str
) -> None:
    """The period shown is a clock time: the session's zone must not move it."""
    rows = _run(
        snowflake,
        _model(snowflake, grain, table=f"{TABLE}_own"),
        select={"dimensions": ["Period"], "measures": ["Revenue", extra]},
        having=[{"field": "Period", "op": ">=", "value": "2024-01-01"}],
    )
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == {
        p: v for p, v in _periods(grain).items() if p and str(p) >= "2024-01-01"
    }


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_a_value_that_names_an_offset(snowflake: VendorTarget, session: str) -> None:
    """The same moment, in whatever zone a client shows it, finds the period."""
    model = _model(snowflake, "quarter", table=f"{TABLE}_own")
    revenue = _periods("quarter")[date(2024, 4, 1)]
    moment = datetime(2024, 4, 1, tzinfo=BERLIN)
    for zone in (BERLIN, UTC, ZoneInfo("America/Los_Angeles"), ZoneInfo("Asia/Kolkata")):
        value = moment.astimezone(zone).isoformat()
        for spelled in (value, value.replace("+00:00", "Z"), value.replace("T", " ")):
            assert _revenue(snowflake, model, ("Period", "=", spelled)) == revenue, spelled
            assert _revenue(snowflake, model, ("Period", "in", [spelled])) == revenue, spelled
        value = moment.astimezone(zone).isoformat()
        assert _revenue(snowflake, model, ("At", ">=", value)) == SINCE_SUM
        assert _revenue(snowflake, model, ("Period", "between", [value, value])) == revenue


@pytest.mark.parametrize("grain", ["month", "quarter", "year"])
@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_a_literal_in_the_columns_own_expression(
    snowflake: VendorTarget, session: str, grain: str
) -> None:
    """The fallback of a row without a time is shown and filtered as the same."""
    fallback = "COALESCE({At}, ''2024-03-31T22:00:00Z'')"
    model = _model(snowflake, grain, later=fallback, table=f"{TABLE}_own")
    want = dict(_periods(grain))
    want[_floor(date(2024, 3, 31), grain)] += want.pop(None)
    select = {"dimensions": ["Later"], "measures": ["Revenue"]}
    rows = _run(snowflake, model, select=select)
    assert {_day(r["later"]): _whole(r["revenue"]) for r in rows} == want
    for row in rows:
        revenue = _whole(row["revenue"])
        for value in (str(_day(row["later"])), row["later"].isoformat()):
            for op, filtered in (("=", value), ("in", [value]), ("between", [value, value])):
                assert _revenue(snowflake, model, ("Later", op, filtered)) == revenue, value


#: Around the hour Berlin's clocks go back over, 02:30 twice, and its midnight of April 1.
MOMENT_ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("m1", "north", "2024-10-27 00:30:00", 1),
    ("m2", "north", "2024-10-27 01:30:00", 2),
    ("m3", "south", "2024-10-27 02:30:00", 4),
    ("m4", "south", "2024-03-31 21:30:00", 8),
    ("m5", "north", "2024-03-31 22:30:00", 16),
    ("m6", None, None, 32),
]
FIRST, SECOND = "2024-10-27T00:30:00Z", "2024-10-27T02:30:00+01:00"
MOMENT_FILTERS: list[tuple[str, str, list[str]]] = [
    ("=", "equals", [FIRST]),
    ("=", "equals", [SECOND]),
    ("=", "equals", ["2024-10-27 02:30:00"]),
    ("!=", "notequals", [SECOND]),
    (">", "gt", [FIRST]),
    (">=", "gte", [SECOND]),
    (">=", "gte", ["2024-03-31T22:00:00Z"]),
    ("<", "lt", [SECOND]),
    ("<=", "lte", [FIRST]),
    ("in", "inlist", [FIRST, SECOND]),
    ("in", "inlist", [SECOND, "2024-04-01 00:30:00"]),
    ("not_in", "notinlist", [SECOND, "2024-04-01 00:30:00"]),
    ("between", "between", [SECOND, "2024-10-27T02:30:00Z"]),
    ("between", "between", [SECOND, "2024-10-27 03:30:00"]),
    ("between", "between", ["2024-10-27 02:00:00", FIRST]),
    ("notbetween", "notbetween", [SECOND, "2024-10-27 03:30:00"]),
]


def _kept(op: str, values: list[str], shown: Any = None) -> int:
    """The rows' amounts a filter keeps: of the column's moments, a value without an
    offset read as the clock's time, or, with *shown*, of the clock time a row is
    shown at."""

    def clock(moment: datetime) -> datetime:
        return moment.astimezone(BERLIN).replace(tzinfo=None) if moment.tzinfo else moment

    def compare(moment: datetime, value: str, op: str) -> bool:
        named = datetime.fromisoformat(value)
        left, wanted = (moment, named) if named.tzinfo else (clock(moment), named)
        if shown is not None:
            left, wanted = shown(clock(moment)), clock(named)
        return {"=": left == wanted, "<": left < wanted, ">": left > wanted}[op]

    def keeps(moment: datetime) -> bool:
        if op in ("in", "not_in"):
            return any(compare(moment, v, "=") for v in values) is (op == "in")
        if op in ("between", "notbetween"):
            outside = compare(moment, values[0], "<") or compare(moment, values[1], ">")
            return outside is (op == "notbetween")
        found = [compare(moment, values[0], o) for o in op.replace("!", "")]
        return any(found) is not op.startswith("!")

    moments = [(datetime.fromisoformat(f"{t}+00:00"), a) for _, _, t, a in MOMENT_ROWS if t]
    return sum(amount for moment, amount in moments if keeps(moment))


@pytest.fixture(scope="module", params=["TIMESTAMP_TZ", "TIMESTAMP_LTZ"])
def moments(request: pytest.FixtureRequest, vendor_snowflake: VendorTarget) -> VendorTarget:
    """The moments, each stored with another offset."""
    columns = [("id", 0), ("region", 0), ("event_time", request.param), ("amount", 1)]
    zones = [UTC, BERLIN, ZoneInfo("Asia/Kolkata"), ZoneInfo("America/Los_Angeles")]

    def stored(i: int, time: str) -> str:
        moment = datetime.fromisoformat(f"{time}+00:00")
        return moment.astimezone(zones[i % len(zones)]).isoformat(sep=" ")

    rows = [(k, r, t and stored(i, t), a) for i, (k, r, t, a) in enumerate(MOMENT_ROWS)]
    _create(vendor_snowflake, f"{TABLE}_moments", columns, rows)
    return vendor_snowflake


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
@pytest.mark.parametrize(("op", "operator", "values"), MOMENT_FILTERS)
def test_a_moment_in_the_hour_the_clocks_go_back_over(
    moments: VendorTarget, session: str, op: str, operator: str, values: list[str]
) -> None:
    table = f"{TABLE}_moments"
    model = _model(moments, "month", table=table, since=(operator, values))
    value = values if len(values) > 1 or op in ("in", "not_in") else values[0]
    want = _kept(op, values)
    for field in ("At", "Events.At"):
        assert _revenue(moments, model, (field, op, value)) == want, field
    rows = _run(
        moments,
        model,
        select={"dimensions": ["At"], "measures": ["Revenue"]},
        having=[{"field": "At", "op": op, "value": value}],
    )
    assert sum(_whole(r["revenue"]) for r in rows) == _kept(op, values, lambda clock: clock)
    assert _whole(_run(moments, model, select={"measures": ["Since"]})[0]["since"]) == want


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
@pytest.mark.parametrize(("op", "operator", "values"), MOMENT_FILTERS)
def test_an_hour_the_clocks_go_back_over(
    moments: VendorTarget, session: str, op: str, operator: str, values: list[str]
) -> None:
    model = _model(moments, "month", table=f"{TABLE}_moments")
    hours = [v.replace(":30:00", ":00:00") for v in values]
    value = hours if len(hours) > 1 or op in ("in", "not_in") else hours[0]
    want = _kept(op, hours, lambda clock: clock.replace(minute=0))
    assert _revenue(moments, model, ("Hour", op, value)) == want
    rows = _run(
        moments,
        model,
        select={"dimensions": ["Hour"], "measures": ["Revenue"]},
        having=[{"field": "Hour", "op": op, "value": value}],
    )
    assert sum(_whole(r["revenue"]) for r in rows) == want


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_the_hour_the_clocks_go_back_over_is_one_row(moments: VendorTarget, session: str) -> None:
    """With Berlin's first offset, whatever the session's zone and the values' own."""
    model = _model(moments, "month", table=f"{TABLE}_moments")
    rows = _run(moments, model, select={"dimensions": ["Hour"], "measures": ["Revenue"]})
    want: dict[str | None, int] = defaultdict(int)
    for _, _, moment, amount in MOMENT_ROWS:
        hour = moment and _clock(moment).replace(minute=0, fold=0, tzinfo=BERLIN)
        want[hour and hour.isoformat()] += amount
    assert {r["hour"] and r["hour"].isoformat(): _whole(r["revenue"]) for r in rows} == want


#: Two times a tenth of a microsecond apart, in a ``DateTime64(9)``.
NANO_ROWS = [
    ("n1", "north", "2024-04-15 10:00:00.123456100", 1),
    ("n2", "north", "2024-04-15 10:00:00.123456900", 2),
]


def test_the_time_itself_keeps_every_digit_of_its_second(vendor_clickhouse: VendorTarget) -> None:
    """Two times a tenth of a microsecond apart are two rows, shown apart, alone and
    beside a second fact, whose legs are combined by the time shown. Cut to the
    microsecond, they were shown alike, and beside a second fact added up."""
    table = f"{TABLE}_nanos"
    columns = [("id", 0), ("region", 0), ("event_time", "Nullable(DateTime64(9))"), ("amount", 1)]
    for name in (table, f"{table}_returns"):
        _create(vendor_clickhouse, name, columns, NANO_ROWS)
    _create(vendor_clickhouse, f"{table}_regions", [("region", 0)], [("north",)])
    model = _model(vendor_clickhouse, "month", table=table)
    want = {"2024-04-15 12:00:00.123456100": 1, "2024-04-15 12:00:00.123456900": 2}
    for measures in (["Revenue"], ["Revenue", "Quantity"]):
        query = QueryObject.model_validate({"select": {"dimensions": ["At"], "measures": measures}})
        sql = CompilationPipeline().compile(query, model, "clickhouse").sql
        shown = f'SELECT toString("At") AS at, "Revenue" AS revenue FROM ({sql})'
        rows = [r for r in vendor_clickhouse.execute(shown) if r["at"] is not None]
        assert {r["at"]: _whole(r["revenue"]) for r in rows} == want, measures
        assert len(rows) == len(want), measures


@pytest.mark.parametrize("session", ["UTC"], indirect=True)
def test_a_naive_column_declared_with_a_zone(vendor_snowflake: VendorTarget, session: str) -> None:
    """Snowflake reads a time without a zone in its session's, here UTC, the zone
    a model setting none is read in: the period is its clock's."""
    columns = [("id", 0), ("region", 0), ("event_time", "TIMESTAMP_NTZ"), ("amount", 1)]
    _create(vendor_snowflake, f"{TABLE}_naive", columns, ROWS)
    model = _model(vendor_snowflake, "quarter", zone=None, table=f"{TABLE}_naive")
    select = {"dimensions": ["Period"], "measures": ["Revenue"]}
    rows = _run(vendor_snowflake, model, select=select)
    want = _periods("quarter", ZoneInfo("UTC"))
    assert {_day(r["period"]): _whole(r["revenue"]) for r in rows} == want


OFFSETS = ["+05:30", "-08:00", "+00:00", "+09:00", "-03:00", "+13:00", "-11:00"]


def _with_offsets_of_their_own(target: VendorTarget) -> str:
    """The rows' times as clock times, each with another offset."""
    table = f"{TABLE}_clock"
    columns = [("id", 0), ("region", 0), ("event_time", "TIMESTAMP_TZ"), ("amount", 1)]
    rows = [
        (key, region, time and f"{time} {OFFSETS[i % len(OFFSETS)]}", amount)
        for i, (key, region, time, amount) in enumerate(ROWS)
    ]
    _create(target, table, columns, rows)
    return table


def _moments_of_their_own() -> list[tuple[datetime | None, int]]:
    """The moments :func:`_with_offsets_of_their_own` stores, in UTC."""
    return [
        (time and datetime.fromisoformat(time + OFFSETS[i % len(OFFSETS)]).astimezone(UTC), amount)
        for i, (_, _, time, amount) in enumerate(ROWS)
    ]


@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_without_a_query_zone_a_period_is_utc_s(
    vendor_snowflake: VendorTarget, session: str, grain: str
) -> None:
    """Whatever offset each value has and whatever zone the session runs in: the
    period is UTC's, with UTC's offset, and a filter finds it there."""
    table = _with_offsets_of_their_own(vendor_snowflake)
    model = _model(vendor_snowflake, grain, zone=None, table=table)
    want: dict[str | None, int] = defaultdict(int)
    for moment, amount in _moments_of_their_own():
        period = moment and _floor(moment.date(), grain)
        want[
            period and datetime(period.year, period.month, period.day, tzinfo=UTC).isoformat()
        ] += amount
    select = {"dimensions": ["Period"], "measures": ["Revenue"]}
    got = _run(vendor_snowflake, model, select=select)
    assert {r["period"] and r["period"].isoformat(): _whole(r["revenue"]) for r in got} == want
    first = min(p for p in want if p)
    assert _revenue(vendor_snowflake, model, ("Period", "=", first[:10])) == want[first]
    assert _revenue(vendor_snowflake, model, ("Period", "=", first)) == want[first]


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_without_a_query_zone_an_hour_is_utc_s(
    vendor_snowflake: VendorTarget, session: str
) -> None:
    """As a day is: the hour each moment is in UTC, with UTC's offset."""
    table = _with_offsets_of_their_own(vendor_snowflake)
    model = _model(vendor_snowflake, "day", zone=None, table=table)
    want: dict[str | None, int] = defaultdict(int)
    for moment, amount in _moments_of_their_own():
        want[moment and moment.replace(minute=0, second=0).isoformat()] += amount
    rows = _run(vendor_snowflake, model, select={"dimensions": ["Hour"], "measures": ["Revenue"]})
    assert {r["hour"] and r["hour"].isoformat(): _whole(r["revenue"]) for r in rows} == want
