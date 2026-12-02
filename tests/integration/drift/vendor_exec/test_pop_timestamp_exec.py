"""Period-over-period over each type of time, by the day and longer, on every engine.

The spine holds dates, so each row's period has to compare with one: BigQuery
refused to, for every timestamp type, and Snowflake compared a ``TIMESTAMP_TZ``
as an instant. Its periods before a clock change were then not on the spine, and
their rows missing from the result. The rows here lie on both sides of the clock
changes, and the expected values are computed from them, never from SQL.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_fill_exec import TIMESTAMP
from .test_pop_sub_day_exec import OTHER_TIMESTAMP, VENDORS
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

GRAINS = ["day", "week", "month", "quarter", "year", "fiscal_quarter", "fiscal_year"]
FISCAL_START = 2

#: The engine's types of time: its date, its plain timestamp, its other one, and
#: the one that is neither.
TYPES: dict[str, list[tuple[str, str]]] = {
    vendor: [
        ("date", "Nullable(Date)" if vendor == "clickhouse" else "DATE"),
        ("timestamp", TIMESTAMP[vendor]),
        *([("timestamp_tz", OTHER_TIMESTAMP[vendor])] if vendor in OTHER_TIMESTAMP else []),
    ]
    for vendor in VENDORS
}
TYPES["snowflake"].append(("timestamp_tz", "TIMESTAMP_LTZ"))
TYPES["clickhouse"].append(("timestamp", "Nullable(DateTime('America/New_York'))"))
COLUMNS = [(vendor, *column) for vendor in VENDORS for column in TYPES[vendor]]

#: (id, region, time, amount). Each amount is a bit of its own, so a sum names
#: the rows it adds up.
ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("e01", "north", "2022-11-30 08:00:00", 1),
    ("e02", "north", "2023-10-15 10:00:00", 2),
    ("e03", "south", "2023-12-04 10:00:00", 4),
    ("e04", "north", "2023-12-30 00:00:00", 8),
    ("e05", "north", "2023-12-31 23:59:59", 16),
    ("e06", "north", "2024-01-31 10:00:00", 32),
    ("e07", None, "2024-02-29 23:00:00", 64),
    ("e08", "north", "2024-03-01 00:30:00", 128),
    ("e09", "north", "2024-03-31 23:30:00", 256),
    ("e10", "south", "2024-06-01 00:30:00", 512),
    ("e11", "north", "2024-10-31 12:00:00", 1024),
    ("e12", "north", "2024-11-20 10:00:00", 2048),
    ("e13", "south", None, 4096),
    ("e14", "north", "2023-01-01 00:00:00", 8192),
]

TABLE = "pop_timestamp"
#: The engines that take a time with its offset as a value of a zoned column.
UTC_SPELLED = {"duckdb", "postgres", "snowflake", "bigquery", "databricks"}
SINCE = "2024-01-01"


def _year_ago(grain: str) -> tuple[str, int]:
    """The unit and count of the ``Change`` metric's comparison with a year
    before: a year is no whole number of weeks, so a week compares with the one
    52 weeks (364 days) before."""
    return ("week", 52) if grain == "week" else ("year", 1)


def _model(target: VendorTarget, grain: str, column_type: str, table: str = TABLE) -> SemanticModel:
    unit = grain.removeprefix("fiscal_")
    year_unit, years = _year_ago(grain)
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
name: pop_timestamp
settings:
  fiscalYearStartMonth: {FISCAL_START}
dataObjects:
  Events:
    code: {table}
    schema: '{SCHEMAS.get(target.dialect, "")}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Region: {{code: region, abstractType: string}}
      Event Time: {{code: event_time, abstractType: {column_type}}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Region: {{dataObject: Events, column: Region, resultType: string}}
  Period: {{dataObject: Events, column: Event Time, resultType: {column_type}, timeGrain: {grain}}}
measures:
  Revenue:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      {{timeDimension: Period, grain: {grain}, offset: -1, offsetGrain: {unit},
        comparison: previousValue}}
  Change:
    type: period_over_period
    expression: '{{[Events Count]}}'
    periodOverPeriod:
      {{timeDimension: Period, grain: {grain}, offset: -{years}, offsetGrain: {year_unit},
        comparison: difference}}
  Running: {{type: cumulative, measure: Revenue, timeDimension: Period}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _floor(day: date, grain: str) -> date:
    if grain == "day":
        return day
    if grain == "week":
        return day - timedelta(days=day.weekday())
    start = FISCAL_START if grain.startswith("fiscal_") else 1
    length = {"month": 1, "quarter": 3, "year": 12}[grain.removeprefix("fiscal_")]
    months = (day.year * 12 + day.month - start) // length * length + start - 1
    return date(months // 12, months % 12 + 1, 1)


def _back(period: date, unit: str, count: int = 1) -> date:
    """The date *count* *unit*s before: the last day of the month where it has no such day."""
    if unit in ("day", "week"):
        return period - timedelta(days=count * (7 if unit == "week" else 1))
    months = period.year * 12 + period.month - 1
    months -= count * {"month": 1, "quarter": 3, "year": 12}[unit]
    for days in range(4):
        try:
            return date(months // 12, months % 12 + 1, period.day - days)
        except ValueError:
            continue
    raise AssertionError(period)


Row = tuple[date | None, str | None, int, int | None, int | None]


def _expected(
    grain: str,
    by_region: bool,
    since: date | None = None,
    rows: list[tuple[str, str | None, str | None, int]] = ROWS,
) -> list[Row]:
    """(period, region, revenue, prior revenue, change of the count from a year
    before, or 52 weeks for a week), of *rows* whose times are UTC's clock times."""
    revenue: dict[tuple[date | None, str | None], int] = defaultdict(int)
    count: dict[tuple[date | None, str | None], int] = defaultdict(int)
    for _, region, time, amount in rows:
        period = _floor(datetime.fromisoformat(time).date(), grain) if time else None
        key = (period, region if by_region else None)
        revenue[key] += amount
        count[key] += 1
    periods = [period for period, _ in revenue if period is not None]
    first, last = min(periods), max(periods)
    compared: list[Row] = []
    for (period, region), value in revenue.items():
        if since and (period is None or period < since):
            continue
        if period is None:
            compared.append((None, region, value, None, None))
            continue
        prior = _back(period, grain.removeprefix("fiscal_"))
        year_ago = _back(period, *_year_ago(grain))
        # A period without rows counts 0; one out of the range is unknown.
        known = first <= year_ago <= last
        change = count[period, region] - count.get((year_ago, region), 0) if known else None
        compared.append((period, region, value, revenue.get((prior, region)), change))
    return compared


def _whole(value: Any) -> int | None:
    return None if value is None else int(Decimal(str(value)))


def _run(
    target: VendorTarget, column: tuple[str, str], grain: str, **body: Any
) -> list[dict[str, Any]]:
    declared, _ = column
    query = QueryObject.model_validate(body)
    sql = CompilationPipeline().compile(query, _model(target, grain, declared), target.dialect).sql
    return [{str(k).lower(): v for k, v in row.items()} for row in target.execute(sql)]


def _compared(rows: list[dict[str, Any]]) -> list[Row]:
    return [
        (
            None if r["period"] is None else date.fromisoformat(str(r["period"])[:10]),
            r.get("region"),
            _whole(r["revenue"]) or 0,
            _whole(r["prior"]),
            _whole(r["change"]),
        )
        for r in rows
    ]


def _sorted(rows: list[Row]) -> list[Row]:
    return sorted(rows, key=lambda row: tuple(str(value) for value in row))


@pytest.fixture(scope="module", params=COLUMNS, ids=lambda c: f"{c[0]}-{c[2]}")
def column(request: pytest.FixtureRequest) -> tuple[VendorTarget, tuple[str, str]]:
    """The engine with the rows in a table, their time in one of its types."""
    vendor, declared, column_type = request.param
    target: VendorTarget = request.getfixturevalue(f"vendor_{vendor}")
    columns = [("id", 0), ("region", 0), ("event_time", column_type), ("amount", 1)]
    rows = ROWS
    if declared == "date":
        rows = [(i, r, t and t[:10], a) for i, r, t, a in ROWS]
    elif declared == "timestamp_tz" and vendor in UTC_SPELLED:
        # The moments themselves, not clock times the session's zone would read:
        # a model setting no zone reads them in UTC, whatever zone that is.
        rows = [(i, r, t and f"{t}+00:00", a) for i, r, t, a in ROWS]
    _create(target, TABLE, columns, rows)
    return target, (declared, column_type)


@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("by_region", [False, True], ids=["total", "by_region"])
def test_every_period_is_compared(
    column: tuple[VendorTarget, tuple[str, str]],
    grain: str,
    by_region: bool,
    request: pytest.FixtureRequest,
) -> None:
    target, types = column
    by_year = by_region and grain in ("year", "fiscal_year")
    if target.dialect == "dremio" and types[0] == "timestamp" and by_year:
        # The two offsets are one year each, and share the join.
        reason = "Dremio fails two comparisons of one offset: 'Not a valid date value'"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    dimensions = ["Period", *(["Region"] if by_region else [])]
    select = {"dimensions": dimensions, "measures": ["Revenue", "Prior", "Change"]}
    rows = _run(target, types, grain, select=select)
    assert _sorted(_compared(rows)) == _sorted(_expected(grain, by_region))


@pytest.mark.parametrize("grain", GRAINS)
def test_the_prior_period_past_a_time_filter(
    column: tuple[VendorTarget, tuple[str, str]], grain: str
) -> None:
    """BigQuery's fiscal grain over a ``TIMESTAMP`` included: read in UTC, it is a
    ``DATETIME``, to which months are added."""
    target, types = column
    rows = _run(
        target,
        types,
        grain,
        select={"dimensions": ["Period"], "measures": ["Revenue", "Prior", "Change"]},
        where=[{"field": "Period", "op": ">=", "value": SINCE}],
    )
    expected = _expected(grain, False, since=date.fromisoformat(SINCE))
    assert _sorted(_compared(rows)) == _sorted(expected)


@pytest.mark.parametrize("grain", ["week", "month", "fiscal_quarter"])
def test_a_running_total_beside_the_comparison(
    column: tuple[VendorTarget, tuple[str, str]], grain: str
) -> None:
    target, types = column
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Prior", "Running"]}
    rows = _run(target, types, grain, select=select)
    got = {str(r["period"])[:10]: _whole(r["running"]) for r in rows if r["period"] is not None}
    total, want = 0, {}
    for period, _, revenue, *_ in sorted(r for r in _expected(grain, False) if r[0] is not None):
        total += revenue
        want[str(period)] = total
    assert got == want


@pytest.mark.parametrize("grain", GRAINS)
def test_a_time_zone_of_each_value_s_own(vendor_snowflake: VendorTarget, grain: str) -> None:
    """A ``TIMESTAMP_TZ`` is in the period its moment is in UTC, the zone a model
    setting none is read in, whatever offset each value keeps."""
    offsets = ["+05:30", "-08:00", "+00:00", "+09:00", "-03:00", "+13:00", "-11:00"]
    rows = [
        (key, region, time and f"{time} {offsets[i % len(offsets)]}", amount)
        for i, (key, region, time, amount) in enumerate(ROWS)
    ]
    in_utc = [
        (key, region, time and str(datetime.fromisoformat(time).astimezone(UTC))[:19], amount)
        for key, region, time, amount in rows
    ]
    columns = [("id", 0), ("region", 0), ("event_time", "TIMESTAMP_TZ"), ("amount", 1)]
    _create(vendor_snowflake, f"{TABLE}_own", columns, rows)
    model = _model(vendor_snowflake, grain, "timestamp_tz", f"{TABLE}_own")
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Prior", "Change"]}
    query = QueryObject.model_validate({"select": select})
    sql = CompilationPipeline().compile(query, model, "snowflake").sql
    got = [{k.lower(): v for k, v in row.items()} for row in vendor_snowflake.execute(sql)]
    assert _sorted(_compared(got)) == _sorted(_expected(grain, False, rows=in_utc))
