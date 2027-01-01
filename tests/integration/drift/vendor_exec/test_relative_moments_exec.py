# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A relative filter on a timestamp compares the column as stored, on every engine.

Its dates are today's in the query's zone, and the SQL compares the column with
the moment each starts at there (:mod:`orionbelt.compiler.filter_moments`). The
rows lie a second either side of every bound the filters have today, so a bound
a moment off finds or loses one; what each filter keeps is computed here from
the rows, by the clock in the zone.

Berlin, and Santiago, whose clocks skip midnight in September. Not Havana, whose
midnight the clocks show twice: from November 2026 the engines' zone data
disagree on its offset, so its rows would differ between them whatever the
SQL. The moment a date starts at is checked there at fixed dates instead.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from orionbelt.ast.nodes import InTimeZone, RawSQL
from orionbelt.compiler.filter_moments import _jump, _moments
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_reaggregate_exec import SCHEMAS, _create, _run
from .test_zoned_period_exec import MOMENT, UNZONED

pytestmark = pytest.mark.docker

ZONES = ["Europe/Berlin", "America/Santiago"]
#: Where a column without a zone was written: none for a ``timestamp_tz``.
STORED = [None, "UTC", "Etc/GMT-5"]
FISCAL_START = 2
#: A column stored without a zone, as each engine spells one; the rest as MOMENT.
NAIVE = {
    "duckdb": "TIMESTAMP",
    "mssql": "DATETIME2",
    "postgres": "TIMESTAMP",
    "databricks": "TIMESTAMP_NTZ",
    "bigquery": "DATETIME",
    "snowflake": "TIMESTAMP_NTZ",
    "oracle": "TIMESTAMP",
}
#: The period each dimension is, and the months a period of it lasts.
GRAINS = {"At": None, "Day": "day", "Week": "week", "Month": "month", "Fiscal": "fiscal_quarter"}
MONTHS = {"month": 1, "quarter": 3, "fiscal_quarter": 3, "year": 12, "fiscal_year": 12}

FILTERS: list[tuple[str, dict[str, Any]]] = [
    ("At", {"unit": "day", "count": 7}),
    ("At", {"unit": "day", "count": 10, "direction": "future", "include_current": False}),
    ("At", {"unit": "month", "count": 1, "calendar": True, "include_current": False}),
    ("At", {"unit": "week", "count": 1, "calendar": True}),
    ("At", {"unit": "month", "count": 3}),
    ("At", {"unit": "fiscal_quarter", "count": 1, "calendar": True}),
    ("Day", {"unit": "day", "count": 30}),
    ("Month", {"unit": "day", "count": 45}),
    ("Week", {"unit": "month", "count": 1, "calendar": True}),
    ("Month", {"unit": "year", "count": 1, "calendar": True, "to_date": True}),
    ("Week", {"unit": "week", "count": 2}),
    ("Fiscal", {"unit": "month", "count": 2}),
]


# -- what the clock in the zone keeps ---------------------------------------------


def _add(day: date, unit: str, count: int) -> date:
    if unit == "day":
        return day + timedelta(days=count)
    if unit == "week":
        return day + timedelta(days=7 * count)
    # Months ahead, the day kept where the month has it, else its last day.
    year, month = divmod(day.year * 12 + day.month - 1 + count * MONTHS[unit], 12)
    following = date(year + (month + 1) // 12, (month + 1) % 12 + 1, 1)
    return date(year, month + 1, min(day.day, (following - timedelta(days=1)).day))


def _floor(day: date, unit: str) -> date:
    if unit == "day":
        return day
    if unit == "week":
        return day - timedelta(days=day.weekday())
    shift = FISCAL_START - 1 if unit.startswith("fiscal") else 0
    length = MONTHS[unit]
    months = (day.year * 12 + day.month - 1 - shift) // length * length + shift
    return date(months // 12, months % 12 + 1, 1)


def _dates(value: dict[str, Any], today: date) -> tuple[date, date]:
    """The first date a relative filter takes and the date after its last."""
    unit, count = value["unit"], value["count"]
    future = value.get("direction", "past") == "future"
    current = value.get("include_current", True)
    step = unit.removeprefix("fiscal_")
    if value.get("calendar"):
        start_of = _floor(today, unit)
        first = (0 if current else 1) if future else -count + (1 if current else 0)
        end = today + timedelta(days=1) if value.get("to_date") else None
        return _add(start_of, step, first), end or _add(start_of, step, first + count)
    if future:
        start = today if current else today + timedelta(days=1)
        return start, _add(start, step, count)
    end = today + timedelta(days=1) if current else today
    return _add(end, step, -count), end


def _first_moment(day: date, zone: ZoneInfo) -> datetime:
    """The first moment the clock in *zone* shows *day*'s midnight or later."""
    midnight = datetime(day.year, day.month, day.day)
    moments = _moments(midnight, zone)
    return moments[0] if moments else _jump(midnight, zone)


def _on_or_after(day: date, grain: str | None) -> date:
    if grain in (None, "day") or _floor(day, grain) == day:
        return day
    return _add(_floor(day, grain), grain.removeprefix("fiscal_"), 1)


def _rows(zone: ZoneInfo, today: date) -> list[datetime]:
    """A second before and at the moment of every bound, and an hour after."""
    moments: set[datetime] = set()
    for field, value in FILTERS:
        for day in _dates(value, today):
            moment = _first_moment(_on_or_after(day, GRAINS[field]), zone)
            moments |= {moment - timedelta(seconds=1), moment, moment + timedelta(hours=1)}
    return sorted(moments)


def _kept(
    field: str, value: dict[str, Any], rows: list[datetime], zone: ZoneInfo, today: date
) -> list[str]:
    start, end = _dates(value, today)
    grain = GRAINS[field]
    kept = []
    for i, moment in enumerate(rows):
        clock = moment.astimezone(zone).replace(tzinfo=None)
        day = clock.date() if grain is None else _floor(clock.date(), grain)
        shown = clock if grain is None else datetime(day.year, day.month, day.day)
        if (
            datetime(start.year, start.month, start.day)
            <= shown
            < datetime(end.year, end.month, end.day)
        ):
            kept.append(f"r{i:03d}")
    return kept


# -- the model ------------------------------------------------------------------


def _model(target: VendorTarget, zone: str, table: str, stored_in: str | None) -> SemanticModel:
    column = "timestamp_tz" if stored_in is None else "timestamp"
    written = "" if stored_in is None else f", defaultTimezone: {stored_in}"
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
name: relative_moments
settings: {{queryTimezone: {zone}, fiscalYearStartMonth: {FISCAL_START}{written}}}
dataObjects:
  Events:
    code: {table}
    schema: '{SCHEMAS.get(target.dialect, "")}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: event_time, abstractType: {column}}}
dimensions:
  Event: {{dataObject: Events, column: Event ID, resultType: string}}
  At: {{dataObject: Events, column: At, resultType: {column}}}
  Day: {{dataObject: Events, column: At, resultType: date, timeGrain: day}}
  Week: {{dataObject: Events, column: At, resultType: date, timeGrain: week}}
  Month: {{dataObject: Events, column: At, resultType: date, timeGrain: month}}
  Fiscal: {{dataObject: Events, column: At, resultType: date, timeGrain: fiscal_quarter}}
measures:
  Rows: {{columns: [{{dataObject: Events, column: Event ID}}], aggregation: count, resultType: int}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.fixture(scope="module", params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    vendor: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    return vendor


@pytest.mark.parametrize("zone_name", ZONES)
@pytest.mark.parametrize("stored_in", STORED, ids=["zoned", "utc", "gmt5"])
def test_a_relative_filter_keeps_the_clocks_rows(
    target: VendorTarget, zone_name: str, stored_in: str | None
) -> None:
    """On a ``timestamp_tz`` column, and on a ``timestamp`` the model says was
    written in UTC or five hours ahead of it: there its clock times are stored,
    except on ClickHouse, whose ``DateTime64`` holds the moment whatever zone."""
    zone = ZoneInfo(zone_name)
    today = datetime.now(zone).date()
    rows = _rows(zone, today)
    naive = stored_in is not None
    kind = NAIVE.get(target.dialect, MOMENT[target.dialect]) if naive else MOMENT[target.dialect]
    suffix = "" if naive or target.dialect in UNZONED else "+00:00"
    written = ZoneInfo("UTC" if stored_in is None or target.dialect == "clickhouse" else stored_in)
    table = f"relative_moments_{ZONES.index(zone_name)}_{STORED.index(stored_in)}"
    stamps = [
        (f"r{i:03d}", f"{m.astimezone(written):%Y-%m-%d %H:%M:%S}{suffix}")
        for i, m in enumerate(rows)
    ]
    _create(target, table, [("id", 0), ("event_time", kind)], stamps)
    model = _model(target, zone_name, table, stored_in)
    for field, value in FILTERS:
        query = QueryObject.model_validate(
            {
                "select": {"dimensions": ["Event"], "measures": ["Rows"]},
                "where": [{"field": field, "op": "relative", "value": value}],
            }
        )
        got = sorted(str(row["event"]) for row in _run(target, model, query))
        if datetime.now(zone).date() != today:
            pytest.skip("midnight passed in the zone during the test")
        assert got == _kept(field, value, rows, zone, today), (field, value)


# -- the moment a date starts at --------------------------------------------------

#: Dates whose midnight the clocks skip, show twice, or show once.
DATES = [
    ("Europe/Berlin", "2024-04-01"),
    ("America/Santiago", "2024-09-08"),
    ("America/Havana", "2024-11-03"),
    ("America/Havana", "2024-03-10"),
    ("Australia/Lord_Howe", "2024-10-06"),
]
TEXT = {
    "duckdb": "CAST({} AS VARCHAR)",
    "mssql": "CONVERT(VARCHAR(19), {}, 120)",
    "postgres": "CAST({} AS TEXT)",
    "mysql": "CAST({} AS CHAR)",
    "clickhouse": "toString({})",
    "snowflake": "TO_VARCHAR({}, 'YYYY-MM-DD HH24:MI:SS')",
    "bigquery": "CAST({} AS STRING)",
    "databricks": "CAST({} AS STRING)",
    "dremio": "CAST({} AS VARCHAR)",
    "oracle": "TO_CHAR({}, 'YYYY-MM-DD HH24:MI:SS')",
}
DATE_LITERAL = {"clickhouse": "toDate('{}')", "mssql": "CAST('{}' AS DATE)"}


@pytest.mark.parametrize(("zone_name", "day"), DATES)
def test_the_moment_a_date_starts_at(target: VendorTarget, zone_name: str, day: str) -> None:
    """By the engine's own clock: the moment shows the date or later, a second
    before it does not; and stored without a zone in UTC, it is that moment
    (on ClickHouse the moment itself, read in UTC here)."""
    dialect = DialectRegistry.get(target.dialect)
    literal = DATE_LITERAL.get(target.dialect, "DATE '{}'").format(day)
    moment = dialect._render_date_moment(literal, zone_name)
    before = dialect.timestamp_add_sql(moment, "second", -1)

    def clock(value: str) -> str:
        read = dialect.compile_expr(InTimeZone(expr=RawSQL(sql=f"({value})"), zone=zone_name))
        return TEXT[target.dialect].format(read)

    stored = dialect._render_date_moment_in(literal, zone_name, "UTC")
    if target.dialect == "clickhouse":
        stored = f"toTimeZone({stored}, 'UTC')"
    in_utc = TEXT[target.dialect].format(stored)
    (row,) = target.execute(f"SELECT {clock(moment)} AS c0, {clock(before)} AS c1, {in_utc} AS u")
    shown = {key.lower(): str(value)[:19] for key, value in row.items()}
    assert shown["c0"] >= f"{day} 00:00:00" > shown["c1"], shown
    expected = _first_moment(date.fromisoformat(day), ZoneInfo(zone_name))
    assert shown["u"] == f"{expected:%Y-%m-%d %H:%M:%S}", shown
