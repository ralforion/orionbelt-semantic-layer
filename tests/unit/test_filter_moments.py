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
from orionbelt.compiler.filter_moments import _jump, _moments
from orionbelt.compiler.pipeline import CompilationPipeline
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
