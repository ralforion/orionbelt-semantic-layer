# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``repeatedDSTHour: separate``: the SQL, the reader and pgwire.

The live suite (``test_repeated_hour_apart_exec.py``) runs it on every engine;
here, what the compiler writes and how a result is read.
"""

from __future__ import annotations

import asyncio
import struct
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import (
    RepeatedDSTHour,
    SemanticModel,
    TimeGrain,
    changes_offset_within,
)
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.pgwire import protocol
from orionbelt.pgwire.extended import ExtendedSession, _split_simple_reply
from orionbelt.pgwire.router import _reported_zone
from orionbelt.pgwire.session import begin_connection
from orionbelt.pgwire.types import OID_TIMESTAMPTZ, encode_value, oid_for_type_hint
from orionbelt.service.result_schema import (
    declared_arrow_types,
    declared_result_schema,
    reconcile_to_declared,
    utc_time_labels,
)

ZONE = "Europe/Berlin"
DIALECTS = [
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "postgres",
    "snowflake",
]


def _model(
    repeated: str | None = "separate", column: str = "timestamp_tz", zone: str = ZONE
) -> SemanticModel:
    setting = f", repeatedDSTHour: {repeated}" if repeated else ""
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
name: apart
settings: {{queryTimezone: {zone}{setting}}}
dataObjects:
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: at, abstractType: {column}}}
      Later: {{code: later, abstractType: {column}}}
      Either: {{expression: 'COALESCE({{At}}, {{Later}})', abstractType: {column}}}
      Later On: {{expression: "date_add('minute', 30, {{At}})", abstractType: {column}}}
      Early:
        expression: "CASE WHEN extract('hour', {{At}}) < 2 THEN {{At}} ELSE {{Later}} END"
        abstractType: {column}
      Last: {{expression: 'GREATEST({{At}}, {{Later}})', abstractType: {column}}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  At: {{dataObject: Events, column: At, resultType: {column}}}
  Hour: {{dataObject: Events, column: At, resultType: {column}, timeGrain: hour}}
  Day: {{dataObject: Events, column: At, resultType: {column}, timeGrain: day}}
  Either: {{dataObject: Events, column: Either, resultType: {column}, timeGrain: hour}}
  Later On: {{dataObject: Events, column: Later On, resultType: {column}, timeGrain: hour}}
  Early: {{dataObject: Events, column: Early, resultType: {column}}}
  Last: {{dataObject: Events, column: Last, resultType: {column}}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
metrics:
  Prior Day:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod: {{timeDimension: Hour, grain: hour, offset: -1, offsetGrain: day,
      comparison: previousValue}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _sql(model: SemanticModel, dialect: str = "duckdb", **body: Any) -> str:
    return CompilationPipeline().compile(QueryObject.model_validate(body), model, dialect).sql


def _by(dimension: str, **rest: Any) -> dict[str, Any]:
    return {"select": {"dimensions": [dimension], "measures": ["Revenue"]}, **rest}


CLOCK = f"""("Events"."at" AT TIME ZONE '{ZONE}')"""
UTC_TIME = """("Events"."at" AT TIME ZONE 'UTC')"""
LATER_CLOCK = f"""("Events"."later" AT TIME ZONE '{ZONE}')"""
LATER_UTC = """("Events"."later" AT TIME ZONE 'UTC')"""
HOUR = f"(DATE_TRUNC('hour', {CLOCK}) - ({CLOCK} - {UTC_TIME}))"


def test_the_setting_defaults_to_merge() -> None:
    model = _model(None)
    assert model.settings is not None
    assert model.settings.repeated_dst_hour is RepeatedDSTHour.MERGE
    raw, source_map = TrackedLoader().load_string(
        "version: '1.0'\nsettings: {repeatedDSTHour: apart}\ndataObjects: {}\n"
    )
    _, result = ReferenceResolver().resolve(raw, source_map)
    assert [e.code for e in result.errors] == ["INVALID_SETTING"]
    assert "repeatedDSTHour" in result.errors[0].message


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("dimension", ["At", "Hour", "Day"])
def test_merge_writes_the_sql_it_wrote(dialect: str, dimension: str) -> None:
    """Said or left out, ``merge`` is the SQL every query had."""
    assert _sql(_model("merge"), dialect, **_by(dimension)) == _sql(
        _model(None), dialect, **_by(dimension)
    )


def test_the_time_and_its_hour_are_grouped_by_their_utc_time() -> None:
    sql = _sql(_model(), **_by("At"))
    assert f"SELECT ({UTC_TIME} AT TIME ZONE 'UTC') AS \"At\"," in sql
    assert sql.endswith(f"\nGROUP BY {UTC_TIME}")
    sql = _sql(_model(), **_by("Hour"))
    assert f"SELECT ({HOUR} AT TIME ZONE 'UTC') AS \"Hour\"," in sql
    assert sql.endswith(f"\nGROUP BY {HOUR}")


#: (dialect, how the period is shown, the start of how it is grouped).
SHOWN = [
    ("bigquery", "SELECT DATETIME_SUB(DATE_TRUNC(DATETIME(`Events`.`at`", "GROUP BY DATETIME_SUB("),
    ("clickhouse", "SELECT toTimeZone(addSeconds(dateTrunc('hour'", "GROUP BY addSeconds("),
    ("databricks", "SELECT timestamp_micros(timestampdiff(MICROSECOND,", "GROUP BY timestampadd("),
    ("dremio", "SELECT TIMESTAMPADD(SECOND, -TIMESTAMPDIFF(SECOND,", "GROUP BY TIMESTAMPADD("),
    ("mysql", "SELECT (CAST(DATE_FORMAT(CONVERT_TZ(", "GROUP BY (CAST(DATE_FORMAT("),
    ("postgres", f"SELECT ({HOUR} AT TIME ZONE 'UTC')", f"GROUP BY {HOUR}"),
    (
        "snowflake",
        f"SELECT CONVERT_TIMEZONE('{ZONE}', TIMESTAMP_TZ_FROM_PARTS(",
        "GROUP BY DATEADD(",
    ),
]


@pytest.mark.parametrize(("dialect", "shown", "grouped"), SHOWN)
def test_every_engine_groups_an_hour_by_its_utc_time(
    dialect: str, shown: str, grouped: str
) -> None:
    """Shown as the moment where the engine has a type for one; MySQL, Dremio and
    BigQuery return the UTC time, which the result reads as UTC's."""
    sql = _sql(_model(), dialect, **_by("Hour"))
    assert sql.startswith(shown)
    assert f"\n{grouped}" in sql


@pytest.mark.parametrize(
    ("dimension", "apart"),
    [("Day", False), ("Either", True), ("Later On", False)],
)
def test_what_tells_the_two_times_apart(dimension: str, apart: bool) -> None:
    """A day is one period either way; a column chosen among two is the moment it
    was, and another expression's result is a clock time already."""
    sql = _sql(_model(), **_by(dimension))
    assert ("AT TIME ZONE 'UTC'" in sql) is apart


def _grouped_by(dimension: str) -> str:
    return _sql(_model(), **_by(dimension)).split("\nGROUP BY ")[1]


def test_a_case_chooses_by_the_clock_time() -> None:
    """Only the time a ``CASE`` results in is read in UTC: its conditions read
    their times in the query's zone, as written, so that the setting never
    changes which time it chooses. The hour of 02:30+02:00 is 2, not 0."""
    assert _grouped_by("Early") == (
        f"CASE WHEN EXTRACT(HOUR FROM {CLOCK}) < 2 THEN {UTC_TIME} ELSE {LATER_UTC} END"
    )


def test_greatest_chooses_by_the_clock_time() -> None:
    """``GREATEST`` compares the clock times, as it does in ``merge``; the UTC time
    is then the chosen one's."""
    grouped = _grouped_by("Last")
    chosen = f"= {CLOCK} THEN {UTC_TIME} WHEN CASE WHEN"
    assert grouped.startswith("CASE WHEN CASE WHEN") and chosen in grouped
    assert grouped.endswith(f"= {LATER_CLOCK} THEN {LATER_UTC} END")


def test_a_coalesce_group_keeps_the_times_apart_only_together() -> None:
    """A member grouped by its clock time would put clock times beside UTC times
    in the one column: then every member is grouped by its clock time."""
    mixed = {"coalesce": ["Hour", "Later On"], "as": "When"}
    sql = _sql(_model(), select={"dimensions": [mixed], "measures": ["Revenue"]})
    assert "AT TIME ZONE 'UTC'" not in sql
    query = QueryObject.model_validate({"select": {"dimensions": [mixed]}})
    assert utc_time_labels(_model(), query) == frozenset()
    both = {"coalesce": ["Hour", "Either"], "as": "When"}
    sql = _sql(_model(), select={"dimensions": [both], "measures": ["Revenue"]})
    assert "AT TIME ZONE 'UTC'" in sql
    query = QueryObject.model_validate({"select": {"dimensions": [both]}})
    assert utc_time_labels(_model(), query) == {"When"}


@pytest.mark.parametrize(
    ("zone", "off_the_hour"),
    [
        ("Europe/Berlin", False),
        ("Asia/Kolkata", False),  # +05:30, never changed since 1970
        ("Australia/Adelaide", False),  # +09:30 and +10:30, at 02:00 and 03:00
        ("Australia/Lord_Howe", True),  # back from 02:00 to 01:30
        ("Pacific/Chatham", True),  # back from 03:45 to 02:45
    ],
)
def test_hours_are_kept_apart_where_the_zone_changes_on_the_hour(
    zone: str, off_the_hour: bool
) -> None:
    """Where a zone changes its offset within an hour, the hour is grouped by its
    clock time: its UTC start would be none of its times, on the Chatham Islands
    the start of another hour. Its times and minutes are kept apart."""
    assert changes_offset_within(zone, TimeGrain.HOUR) is off_the_hour
    assert not changes_offset_within(zone, TimeGrain.MINUTE)
    hours = {"At"} if off_the_hour else {"At", "Hour"}
    assert utc_time_labels(_model(zone=zone), _query("At", "Hour")) == hours


def test_a_timestamp_without_a_zone_is_one_value() -> None:
    assert _sql(_model(column="timestamp"), **_by("Hour")) == _sql(
        _model(None, column="timestamp"), **_by("Hour")
    )


def test_having_with_and_without_an_offset() -> None:
    """Without one, the clock time of what the rows are grouped by; with one, the
    UTC time itself, which names one of the two hours."""
    having = [{"field": "Hour", "op": "=", "value": "2024-10-27 02:00:00"}]
    sql = _sql(_model(), **_by("Hour", having=having))
    assert sql.endswith(
        f"\nHAVING ({HOUR} AT TIME ZONE 'UTC' AT TIME ZONE '{ZONE}') = '2024-10-27 02:00:00'"
    )
    having = [{"field": "Hour", "op": "=", "value": "2024-10-27T02:00:00+01:00"}]
    sql = _sql(_model(), **_by("Hour", having=having))
    moment = "(CAST('2024-10-27 02:00:00+01:00' AS TIMESTAMPTZ) AT TIME ZONE 'UTC')"
    assert sql.endswith(f"\nHAVING {HOUR} = {moment}")


def test_where_a_value_with_an_offset_names_one_hour() -> None:
    where = [{"field": "Hour", "op": "=", "value": "2024-10-27T02:00:00+01:00"}]
    sql = _sql(_model(), select={"measures": ["Revenue"]}, where=where)
    first, second = (f"CAST('2024-10-27 0{h}:00:00+00:00' AS TIMESTAMPTZ)" for h in (1, 2))
    assert sql.endswith(f'WHERE "Events"."at" >= {first} AND "Events"."at" < {second}')
    where = [{"field": "Hour", "op": "=", "value": "2024-10-27 02:00:00"}]
    sql = _sql(_model(), select={"measures": ["Revenue"]}, where=where)
    assert "'2024-10-27 00:00:00+00:00'" in sql  # from the first 02:00, both hours


def test_a_day_back_is_the_same_clock_time() -> None:
    sql = _sql(_model(), select={"dimensions": ["Hour"], "measures": ["Revenue", "Prior Day"]})
    assert "CASE WHEN" in sql and "INTERVAL" in sql


def _query(*dimensions: str) -> QueryObject:
    return QueryObject.model_validate({"select": {"dimensions": list(dimensions)}})


def test_the_columns_that_arrive_as_utc_times() -> None:
    assert utc_time_labels(_model(), _query("At", "Hour", "Day")) == {"At", "Hour"}
    assert utc_time_labels(_model("merge"), _query("At", "Hour")) == frozenset()
    schema = declared_result_schema(_query("Hour", "Day"), _model(), ZONE)
    marked = {f.name for f in schema if f.metadata and b"obsl.utc_times" in f.metadata}
    assert marked == {"Hour"}


@pytest.mark.parametrize(("repeated", "read_in"), [("separate", UTC), ("merge", None)])
def test_a_utc_time_is_read_as_utc_s(repeated: str, read_in: timezone | None) -> None:
    """MySQL, Dremio and BigQuery return the two hours as their UTC times, which
    are read as UTC's: as Berlin's clock times they were the same hour twice."""
    hours = [datetime(2024, 10, 27, 0), datetime(2024, 10, 27, 1)]
    table = pa.table({"Hour": pa.array(hours, pa.timestamp("us"))})
    declared = declared_arrow_types(_model(repeated), _query("Hour"))
    read, _ = reconcile_to_declared(table, declared, ZONE)
    moments = read.column("Hour").to_pylist()
    if read_in is UTC:
        assert [m.astimezone(UTC) for m in moments] == [h.replace(tzinfo=UTC) for h in hours]
    else:
        assert moments[0].astimezone(UTC) == datetime(2024, 10, 27, 0, tzinfo=UTC) - timedelta(
            hours=2
        )


def test_the_request_s_zone_decides_which_columns_are_utc_times() -> None:
    """As the compiler decides: in Lord Howe Island's zone, which a request asks
    for over the model's, hours are grouped by their clock time, and a clock
    time there is read as one, not as a UTC time eleven hours off."""
    lord_howe = "Australia/Lord_Howe"
    query = _query("At", "Hour")
    assert utc_time_labels(_model(), query, lord_howe) == {"At"}
    declared = declared_arrow_types(_model(), query)
    assert declared.utc_times(None) == {"At", "Hour"}
    assert declared.utc_times(lord_howe) == {"At"}
    assert declared_arrow_types(_model(), query, lord_howe).utc_times(None) == {"At"}
    schema = declared_result_schema(_query("Hour"), _model(), lord_howe)
    assert not any(f.metadata and b"obsl.utc_times" in f.metadata for f in schema)
    hours = [datetime(2024, 10, 27, 11), datetime(2024, 10, 27, 12)]
    table = pa.table({"Hour": pa.array(hours, pa.timestamp("us"))})
    read, _ = reconcile_to_declared(table, declared, lord_howe)
    shown = [m.astimezone(ZoneInfo(lord_howe)) for m in read.column("Hour").to_pylist()]
    assert [m.replace(tzinfo=None) for m in shown] == hours


def test_pgwire_sends_a_timestamptz_with_its_offset() -> None:
    second = datetime(2024, 10, 27, 2, tzinfo=timezone(timedelta(hours=1)))
    assert oid_for_type_hint("timestamptz") == OID_TIMESTAMPTZ
    assert encode_value(second, "timestamptz") == "2024-10-27 02:00:00+01:00"
    assert encode_value("2024-10-27T01:00:00Z", "timestamptz") == "2024-10-27 01:00:00+00:00"
    micros = int((second - datetime(2000, 1, 1, tzinfo=UTC)).total_seconds()) * 1_000_000
    assert encode_value(second, "timestamptz", 1) == struct.pack("!q", micros)


def test_pgwire_tells_the_client_the_zone_once() -> None:
    begin_connection()
    status = protocol.build_parameter_status("TimeZone", ZONE)
    assert _reported_zone(False, ZONE) == b""
    assert _reported_zone(True, ZONE) == status
    assert _reported_zone(True, ZONE) == b""
    reply = _split_simple_reply(status + protocol.build_command_complete("SELECT 0"))
    assert reply.parameter_status == status


def test_pgwire_tells_the_zone_with_the_rows_it_sends() -> None:
    """A statement run at Parse and again at a binary Bind: the zone goes with the
    reply sent, once, not with the one run first and never sent."""
    begin_connection()

    async def handler(_sql: str, _database: str, **_options: object) -> bytes:
        return _reported_zone(True, ZONE) + protocol.build_command_complete("SELECT 0")

    session = ExtendedSession(handler=handler, database="")
    parse = protocol.ParseMessage(statement_name="", query="SELECT 1", param_oids=())
    asyncio.run(session.parse(parse))
    bind = protocol.BindMessage(
        portal_name="", statement_name="", param_formats=(), param_values=(), result_formats=(1,)
    )
    asyncio.run(session.bind(bind))
    status = protocol.build_parameter_status("TimeZone", ZONE)
    execute = protocol.ExecuteMessage(portal_name="", max_rows=0)
    assert session.execute(execute).startswith(status)
    assert status not in session.execute(execute)
