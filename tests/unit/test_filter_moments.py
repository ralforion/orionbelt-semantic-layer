# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter on a timestamp read in the query's zone compares the column as stored.

The moments are computed when the query is compiled, so the engine compares
the stored column with constants and can skip partitions. Each form here is
run on DuckDB beside the clock form it replaces: the same rows, around every
kind of clock change (Berlin's at 02:00, Santiago's at midnight, Lord Howe
Island's half hour).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import pytest

from orionbelt.compiler import filters
from orionbelt.compiler.filter_moments import _back_over_midnight, _jump, _moments
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.mark.parametrize(
    ("clock", "moments"),
    [
        ("2024-04-01 00:00", ["2024-03-31 22:00"]),
        ("2024-03-31 02:30", []),  # skipped
        ("2024-10-27 02:30", ["2024-10-27 00:30", "2024-10-27 01:30"]),  # shown twice
    ],
)
def test_the_moments_a_clock_time_is(clock: str, moments: list[str]) -> None:
    got = _moments(datetime.fromisoformat(clock), BERLIN)
    assert got == tuple(datetime.fromisoformat(m).replace(tzinfo=UTC) for m in moments)


@pytest.mark.parametrize(
    ("zone", "clock", "jump"),
    [
        ("Europe/Berlin", "2024-03-31 02:30", "2024-03-31 01:00"),
        ("America/Santiago", "2024-09-08 00:00", "2024-09-08 04:00"),
        ("Australia/Lord_Howe", "2024-10-06 02:15", "2024-10-05 15:30"),
    ],
)
def test_a_skipped_time_is_where_the_clocks_jump(zone: str, clock: str, jump: str) -> None:
    got = _jump(datetime.fromisoformat(clock), ZoneInfo(zone))
    assert got == datetime.fromisoformat(jump).replace(tzinfo=UTC)


# -- the same rows as the clock form, on DuckDB ---------------------------------

#: Where each zone's clocks change in 2024, and a quiet time of the year.
CHANGES = {
    "Europe/Berlin": ["2024-03-31 01:00", "2024-10-27 01:00", "2024-06-15 10:00"],
    "America/Santiago": ["2024-04-07 03:00", "2024-09-08 04:00", "2024-06-30 23:00"],
    "Australia/Lord_Howe": ["2024-04-06 15:00", "2024-10-05 15:30", "2024-12-31 13:00"],
}
GRAINS = ["hour", "day", "week", "month", "quarter", "fiscal_quarter", "year", "fiscal_year"]
OPS = ["=", "!=", ">", ">=", "<", "<=", "in", "not_in", "between", "notbetween"]


def _rows(zone: str) -> list[datetime]:
    """Every quarter of an hour for a day around each change, in UTC."""
    times = []
    for change in CHANGES[zone]:
        middle = datetime.fromisoformat(change).replace(tzinfo=UTC)
        times += [middle + timedelta(minutes=15 * step) for step in range(-48, 49)]
    return sorted(set(times))


def _values(zone: str) -> list[str]:
    """Clock times around each change: on the quarter hours the clocks skip or
    repeat, the midnights, and a time inside a period."""
    values: set[str] = set()
    for change in CHANGES[zone]:
        middle = datetime.fromisoformat(change).replace(tzinfo=UTC).astimezone(ZoneInfo(zone))
        local = middle.replace(tzinfo=None)
        for minutes in (-90, -60, -45, -30, 0, 15, 30, 60, 90):
            values.add(str(local + timedelta(minutes=minutes)))
        values.add(str(local.replace(hour=0, minute=0)))
        values.add(str(local.date()))
        values.add(f"{local.date():%Y-%m-01}")
    return sorted(values)


def _model(zone: str, grain: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(f"""
version: 1.0
settings: {{queryTimezone: {zone}, fiscalYearStartMonth: 2, weekStart: sunday}}
dataObjects:
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: int, primaryKey: true}}
      At: {{code: stamp, abstractType: timestamp_tz}}
dimensions:
  At: {{dataObject: Events, column: At, resultType: timestamp_tz}}
  Period: {{dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: {grain}}}
  Day: {{dataObject: Events, column: At, resultType: date, timeGrain: day}}
measures:
  Ids: {{columns: [{{dataObject: Events, column: Event}}], aggregation: listagg, delimiter: ','}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _filter(field: str, op: str, values: list[str]) -> list[dict[str, Any]]:
    if op in ("in", "not_in"):
        return [{"field": field, "op": op, "value": values[:3]}]
    if op in ("between", "notbetween"):
        return [{"field": field, "op": op, "value": sorted(values[:2])}]
    return [{"field": field, "op": op, "value": values[0]}]


@pytest.fixture(scope="module")
def connection() -> Any:
    con = duckdb.connect()
    yield con
    con.close()


def _ids(con: Any, sql: str) -> list[int]:
    return sorted(int(row[0]) for row in con.execute(sql).fetchall())


@pytest.mark.parametrize("zone", list(CHANGES))
@pytest.mark.parametrize("field", ["At", "Day", *(f"Period:{g}" for g in GRAINS)])
def test_the_rows_are_the_clock_forms(
    connection: Any, zone: str, field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows(zone)
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        + ", ".join(f"({i}, TIMESTAMPTZ '{t.isoformat()}')" for i, t in enumerate(rows))
        + ") v(id, stamp)"
    )
    name, _, grain = field.partition(":")
    model = _model(zone, grain or "day")
    values = _values(zone)
    compared = 0
    for op in OPS:
        for start in range(len(values)):
            asked = values[start:] + values[:start]
            body = {"select": {"fields": ["Events.Event"]}, "where": _filter(name, op, asked)}
            query = QueryObject.model_validate(body)
            moments = CompilationPipeline().compile(query, model, "duckdb").sql
            with monkeypatch.context() as clock_form:
                clock_form.setattr(filters, "as_moments", lambda predicate, *a, **k: predicate)
                clocks = CompilationPipeline().compile(query, model, "duckdb").sql
            assert _ids(connection, moments) == _ids(connection, clocks), (op, asked[:3])
            compared += moments != clocks
    assert compared  # the moment form was written, not only the clock form


# -- where the clock form stays -------------------------------------------------


def _both_forms(
    model: SemanticModel, where: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """The query's SQL as moments, and in the clock form."""
    query = QueryObject.model_validate({"select": {"fields": ["Events.Event"]}, "where": where})
    moments = CompilationPipeline().compile(query, model, "duckdb").sql
    with monkeypatch.context() as clock_form:
        clock_form.setattr(filters, "as_moments", lambda predicate, *a, **k: predicate)
        clocks = CompilationPipeline().compile(query, model, "duckdb").sql
    return moments, clocks


def _naive_model(stored_in: str, query_zone: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(f"""
version: 1.0
settings: {{queryTimezone: {query_zone}, defaultTimezone: {stored_in}}}
dataObjects:
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: int, primaryKey: true}}
      At: {{code: stamp, abstractType: timestamp}}
dimensions:
  At: {{dataObject: Events, column: At, resultType: timestamp}}
  Hour: {{dataObject: Events, column: At, resultType: timestamp, timeGrain: hour}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.mark.parametrize(
    ("stored_in", "query_zone", "rewritten"),
    [
        # Berlin's stored clock times skip 02:00 in March and show it twice in
        # October, out of order with the moments: no range of them is one.
        ("Europe/Berlin", "UTC", False),
        # UTC's clock times are the moments, in order.
        ("UTC", "Europe/Berlin", True),
    ],
)
def test_a_column_stored_without_a_zone(
    connection: Any,
    stored_in: str,
    query_zone: str,
    rewritten: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stamps = [
        datetime(2024, month, day) + timedelta(minutes=15 * step)
        for month, day in ((3, 31), (10, 27))
        for step in range(-8, 24)
    ]
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        + ", ".join(f"({i}, TIMESTAMP '{t}')" for i, t in enumerate(stamps))
        + ") v(id, stamp)"
    )
    model = _naive_model(stored_in, query_zone)
    for field, op, value in [
        ("At", "=", "2024-10-27 00:30:00"),
        ("At", ">=", "2024-10-27 00:30"),
        ("At", "<", "2024-03-31 01:15"),
        ("Hour", ">=", "2024-03-31 01:00"),
        ("Hour", "=", "2024-10-27 01:00"),
    ]:
        moments, clocks = _both_forms(
            model, [{"field": field, "op": op, "value": value}], monkeypatch
        )
        assert (moments != clocks) is rewritten, (field, op, value)
        assert _ids(connection, moments) == _ids(connection, clocks), (field, op, value)


@pytest.mark.parametrize(
    ("field", "op", "value"),
    [
        # Finer than the microseconds a datetime holds, which would round it.
        ("At", "=", "2024-01-01 00:00:00.000000001"),
        ("At", ">=", "2024-01-01 00:00:00.1234567"),
        ("Period:second", "=", "2024-01-01 00:00:00.000000001"),
        ("Period:second", "=", "2024-01-01T00:00:00.000000001Z"),
        # A period past the calendar's ends.
        ("Day", "<", "9999-12-31"),
        ("Day", "=", "9999-12-31"),
        ("Period:year", ">", "9999-12-31"),
        ("At", ">=", "0001-01-01"),
        ("At", "<=", "9999-12-31 23:59:59"),
    ],
)
def test_a_value_no_moment_holds_keeps_its_clock_form(
    connection: Any, field: str, op: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        "(1, TIMESTAMPTZ '2024-01-01 00:00:00+00'), (2, TIMESTAMPTZ '2024-06-15 10:00:00+00')"
        ") v(id, stamp)"
    )
    name, _, grain = field.partition(":")
    model = _model("America/New_York" if op != ">=" else "Asia/Kolkata", grain or "day")
    where = [{"field": name, "op": op, "value": value}]
    moments, clocks = _both_forms(model, where, monkeypatch)
    assert moments == clocks
    assert _ids(connection, moments) == _ids(connection, clocks)


@pytest.mark.parametrize(("count", "rewritten"), [(100, True), (600, False)])
def test_a_list_of_periods(
    connection: Any, count: int, rewritten: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Up to 100 are as many ranges of moments, joined as a balanced tree; a
    longer list is compared as written, which every engine reads."""
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT i AS id, "
        "TIMESTAMPTZ '2020-01-01 00:00:00+00' + i * INTERVAL 7 HOUR AS stamp "
        "FROM range(4000) t(i)"
    )
    model = _model("Europe/Berlin", "day")
    days = [str(datetime(2020, 1, 1).date() + timedelta(days=2 * n)) for n in range(count)]
    for op in ("in", "not_in"):
        where = [{"field": "Day", "op": op, "value": days}]
        moments, clocks = _both_forms(model, where, monkeypatch)
        assert (moments != clocks) is rewritten
        assert _ids(connection, moments) == _ids(connection, clocks)


def test_a_computed_period_in_capitals(connection: Any) -> None:
    """``DATE_TRUNC('DAY', ...)`` is a day, as the expression's check reads it."""
    raw, source_map = TrackedLoader().load_string("""
version: 1.0
settings: {queryTimezone: Europe/Berlin}
dataObjects:
  Events:
    code: events
    columns:
      Event: {code: id, abstractType: int, primaryKey: true}
      At: {code: stamp, abstractType: timestamp_tz}
      Shouted: {expression: "date_trunc('DAY', {[Events].[At]})", abstractType: timestamp}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    body = {
        "select": {"fields": ["Events.Event"]},
        "where": [{"field": "Events.Shouted", "op": "=", "value": "2024-06-15"}],
    }
    sql = CompilationPipeline().compile(QueryObject.model_validate(body), model, "duckdb").sql
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        "(1, TIMESTAMPTZ '2024-06-14 21:59:00+00'), (2, TIMESTAMPTZ '2024-06-14 22:00:00+00')"
        ") v(id, stamp)"
    )
    assert _ids(connection, sql) == [2]


@pytest.mark.parametrize("unit", ["hour", "minute", "second"])
def test_a_shorter_period_cast_to_a_date_is_its_day(
    connection: Any, unit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``CAST(date_trunc('hour', at) AS DATE)`` is the day the hour is in: its
    filter spans the day, not the hour from midnight."""
    raw, source_map = TrackedLoader().load_string(f"""
version: 1.0
settings: {{queryTimezone: Europe/Berlin}}
dataObjects:
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: int, primaryKey: true}}
      At: {{code: stamp, abstractType: timestamp_tz}}
      Day: {{expression: "date_trunc('{unit}', {{[Events].[At]}})", abstractType: date}}
dimensions:
  Day: {{dataObject: Events, column: Day, resultType: date}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        "(1, TIMESTAMPTZ '2024-03-31 21:59:00+00'), (2, TIMESTAMPTZ '2024-03-31 22:00:00+00'), "
        "(3, TIMESTAMPTZ '2024-04-01 09:30:00+00'), (4, TIMESTAMPTZ '2024-04-01 21:59:59+00'), "
        "(5, TIMESTAMPTZ '2024-04-01 22:00:00+00')) v(id, stamp)"
    )
    for field in ("Day", "Events.Day"):
        for op, value in [
            ("=", "2024-04-01"),
            ("!=", "2024-04-01"),
            ("<=", "2024-04-01"),
            (">", "2024-04-01"),
            (">=", "2024-04-01"),
            ("<", "2024-04-01"),
            ("in", ["2024-04-01", "2024-04-02"]),
        ]:
            where = [{"field": field, "op": op, "value": value}]
            moments, clocks = _both_forms(model, where, monkeypatch)
            assert moments != clocks, (field, op)
            assert _ids(connection, moments) == _ids(connection, clocks), (field, op)


# -- relative filters -------------------------------------------------------------

#: Relative ranges of every kind: rolling and whole periods, back and ahead, to date.
RELATIVE: list[dict[str, Any]] = [
    {"unit": "day", "count": 7},
    {"unit": "day", "count": 10, "direction": "future", "include_current": False},
    {"unit": "week", "count": 2},
    {"unit": "month", "count": 3},
    {"unit": "week", "count": 1, "calendar": True},
    {"unit": "month", "count": 1, "calendar": True, "include_current": False},
    {"unit": "quarter", "count": 2, "calendar": True},
    {"unit": "fiscal_quarter", "count": 1, "calendar": True, "direction": "future"},
    {"unit": "year", "count": 1, "calendar": True, "to_date": True},
    {"unit": "fiscal_year", "count": 1, "calendar": True, "to_date": True},
]


def _first_moment(day: datetime, zone: ZoneInfo) -> datetime:
    """The first moment the clock in *zone* shows *day*'s midnight or later."""
    moments = _moments(day, zone)
    return moments[0] if moments else _jump(day, zone)


def _around_midnights(zone: ZoneInfo) -> list[datetime]:
    """A second before, at, and half an hour after each midnight from 420 days
    back to 100 ahead: every bound a relative range has today, in UTC."""
    today = datetime.now(zone).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    times: set[datetime] = set()
    for days in range(-420, 101):
        moment = _first_moment(today + timedelta(days=days), zone)
        times |= {moment - timedelta(seconds=1), moment, moment + timedelta(minutes=30)}
    return sorted(times)


@pytest.mark.parametrize("zone", [*CHANGES, "America/Havana"])
@pytest.mark.parametrize("field", ["At", "Day", *(f"Period:{g}" for g in GRAINS)])
def test_a_relative_range_is_the_clock_forms(
    connection: Any, zone: str, field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today is the engine's, so both forms run the same day; the rows lie on
    every bound either has."""
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        + ", ".join(
            f"({i}, TIMESTAMPTZ '{t.isoformat()}')"
            for i, t in enumerate(_around_midnights(ZoneInfo(zone)))
        )
        + ") v(id, stamp)"
    )
    name, _, grain = field.partition(":")
    model = _model(zone, grain or "day")
    for value in RELATIVE:
        where = [{"field": name, "op": "relative", "value": value}]
        moments, clocks = _both_forms(model, where, monkeypatch)
        assert moments != clocks, value
        assert _ids(connection, moments) == _ids(connection, clocks), value


@pytest.mark.parametrize(
    ("zone", "day"),
    [
        ("Europe/Berlin", "2024-04-01"),
        ("Europe/Berlin", "2024-10-28"),  # the day after the clocks went back
        ("America/Santiago", "2024-09-08"),  # midnight skipped
        ("America/Havana", "2024-11-03"),  # midnight shown twice
        ("America/Havana", "2024-03-10"),  # midnight skipped
        ("Australia/Lord_Howe", "2024-10-06"),
        ("Asia/Kolkata", "2024-04-01"),
    ],
)
def test_the_moment_a_date_starts_at(connection: Any, zone: str, day: str) -> None:
    """Where the clocks skip midnight, the moment they jump; where they show it
    twice, the first. DuckDB's ``AT TIME ZONE`` alone takes the second."""
    dialect = DialectRegistry.get("duckdb")
    sql = dialect._render_date_moment(f"DATE '{day}'", zone)
    (got,) = connection.execute(f"SELECT {sql}").fetchone()
    assert got == _first_moment(datetime.fromisoformat(day), ZoneInfo(zone))


@pytest.mark.parametrize(
    ("stored_in", "rewritten"),
    [("UTC", True), ("Etc/GMT-5", True), ("Europe/Berlin", False)],
)
def test_a_relative_range_on_a_column_stored_without_a_zone(
    connection: Any, stored_in: str, rewritten: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compared with the clock time each moment has where the column was
    written, unless that zone's clocks change."""
    zone = ZoneInfo(stored_in)
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        + ", ".join(
            f"({i}, TIMESTAMP '{t.astimezone(zone).replace(tzinfo=None)}')"
            for i, t in enumerate(_around_midnights(BERLIN))
        )
        + ") v(id, stamp)"
    )
    model = _naive_model(stored_in, "Europe/Berlin")
    for field in ("At", "Hour"):
        for value in RELATIVE:
            where = [{"field": field, "op": "relative", "value": value}]
            moments, clocks = _both_forms(model, where, monkeypatch)
            assert (moments != clocks) is rewritten, (field, value)
            assert _ids(connection, moments) == _ids(connection, clocks), (field, value)


#: How each engine writes the moment a date starts at in Berlin.
DATE_MOMENTS = {
    "duckdb": "LEAST((CAST(",
    "postgres": "LEAST((CAST(",
    "mysql": "CONVERT_TZ(CAST(",
    "clickhouse": "toDateTime64(",
    "snowflake": "TIMESTAMP_TZ_FROM_PARTS(YEAR(",
    "bigquery": "TIMESTAMP(DATE_ADD(",
    "databricks": "make_timestamp(year(",
    "dremio": "CONVERT_TIMEZONE('Europe/Berlin', 'UTC', CAST(",
}


@pytest.mark.parametrize("dialect", sorted(DATE_MOMENTS))
def test_each_engine_compares_the_column_as_stored(dialect: str) -> None:
    model = _model("Europe/Berlin", "month")
    for field in ("At", "Period"):
        where = [{"field": field, "op": "relative", "value": {"unit": "day", "count": 7}}]
        body = {"select": {"fields": ["Events.Event"]}, "where": where}
        sql = CompilationPipeline().compile(QueryObject.model_validate(body), model, dialect).sql
        where_sql = sql.split("WHERE", 1)[1]
        stamp = DialectRegistry.get(dialect).quote_identifier("stamp")
        assert f"{stamp} >= " in where_sql and f"{stamp} < " in where_sql, where_sql
        assert DATE_MOMENTS[dialect] in where_sql, where_sql


@pytest.mark.parametrize(
    ("zone", "last"),
    [
        ("America/St_Johns", "2010-11-07"),  # from 00:01 back to 23:01
        ("Antarctica/Casey", "2010-03-05"),  # from 02:00 back to 23:00
        ("America/Phoenix", "1944-10-01"),
        ("America/Havana", None),  # back from 01:00 onto midnight: still the date
        ("America/Santiago", None),  # back from midnight: never showed the date
        ("Europe/Berlin", None),
    ],
)
def test_the_last_date_the_clocks_went_back_from(zone: str, last: str | None) -> None:
    got = _back_over_midnight(zone)
    assert got == (None if last is None else datetime.fromisoformat(last).date())


def test_a_relative_range_reaching_such_a_date_keeps_its_clock_form(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In St. John's on 2009-11-01 the clocks went from 00:01 back to 23:01: from
    03:00Z they showed October 31 again, which no range from that day keeps."""
    connection.execute(
        "CREATE OR REPLACE TABLE events AS SELECT * FROM (VALUES "
        "(1, TIMESTAMPTZ '2009-11-01 02:30:30+00'), (2, TIMESTAMPTZ '2009-11-01 03:00:00+00'), "
        "(3, TIMESTAMPTZ '2009-11-01 04:00:00+00')) v(id, stamp)"
    )
    model = _model("America/St_Johns", "day")
    today = datetime.now(ZoneInfo("America/St_Johns")).date()
    since = {"unit": "day", "count": (today - datetime(2009, 11, 1).date()).days + 1}
    for value, rewritten in ((since, False), ({"unit": "day", "count": 7}, True)):
        where = [{"field": "At", "op": "relative", "value": value}]
        moments, clocks = _both_forms(model, where, monkeypatch)
        assert (moments != clocks) is rewritten, value
    where = [{"field": "At", "op": "relative", "value": since}]
    assert _ids(connection, _both_forms(model, where, monkeypatch)[0]) == [1, 3]


def test_clickhouse_compares_a_column_stored_without_a_zone_as_its_moment() -> None:
    """A ClickHouse ``DateTime64`` holds an instant whatever zone the model says it
    was written in, as :meth:`render_moment` compares a value."""
    model = _naive_model("Etc/GMT-5", "Europe/Berlin")
    where = [{"field": "At", "op": "relative", "value": {"unit": "day", "count": 7}}]
    body = {"select": {"fields": ["Events.Event"]}, "where": where}
    sql = CompilationPipeline().compile(QueryObject.model_validate(body), model, "clickhouse").sql
    where_sql = sql.split("WHERE", 1)[1]
    assert '"stamp" >= toDateTime64(' in where_sql, where_sql
    assert "Etc/GMT-5" not in where_sql, where_sql
