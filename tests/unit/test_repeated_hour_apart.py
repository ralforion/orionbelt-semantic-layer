# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``repeatedDSTHour: separate``: the SQL, the reader and pgwire.

The live suite (``test_repeated_hour_apart_exec.py``) runs it on every engine;
here, what the compiler writes and how a result is read.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pyarrow as pa
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import RepeatedDSTHour, SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.pgwire import protocol
from orionbelt.pgwire.extended import _split_simple_reply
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


def _model(repeated: str | None = "separate", column: str = "timestamp_tz") -> SemanticModel:
    setting = f", repeatedDSTHour: {repeated}" if repeated else ""
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
name: apart
settings: {{queryTimezone: {ZONE}{setting}}}
dataObjects:
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: at, abstractType: {column}}}
      Later: {{code: later, abstractType: {column}}}
      Either: {{expression: 'COALESCE({{At}}, {{Later}})', abstractType: {column}}}
      Later On: {{expression: "date_add('minute', 30, {{At}})", abstractType: {column}}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  At: {{dataObject: Events, column: At, resultType: {column}}}
  Hour: {{dataObject: Events, column: At, resultType: {column}, timeGrain: hour}}
  Day: {{dataObject: Events, column: At, resultType: {column}, timeGrain: day}}
  Either: {{dataObject: Events, column: Either, resultType: {column}, timeGrain: hour}}
  Later On: {{dataObject: Events, column: Later On, resultType: {column}, timeGrain: hour}}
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
