# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A period of a timestamp with a zone, on Snowflake and on the other engines.

The rows are checked live (``vendor_exec/test_zoned_period_exec.py``); here the
SQL that decides them, on every route a period or a filter reaches it by.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from orionbelt.ast.nodes import ColumnRef, Literal, PeriodOffset, WallClock
from orionbelt.ast.visitor import ASTVisitor
from orionbelt.compiler import (
    cumulative_wrap,
    period_offset,
    resolution,
)
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.compiler.filters import _moment_of
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import datasource_selection
from orionbelt.service.model_store import ModelStore

ZONE = "Europe/Berlin"
OTHERS = ["bigquery", "clickhouse", "databricks", "dremio", "duckdb", "mysql", "postgres"]
#: The engines whose time read in a zone is its clock time already.
CLOCKS = [dialect for dialect in OTHERS if dialect != "clickhouse"]


def _yaml(
    *,
    zone: str | None = ZONE,
    column: str = "timestamp_tz",
    result_type: str = "timestamp_tz",
    grain: str = "month",
    static: bool = False,
    since: tuple[str, list[str]] = ("gte", ["2024-04-01"]),
) -> str:
    since_values = ", ".join(f"{{dataType: string, valueString: '{v}'}}" for v in since[1])
    static_filter = "filters: [{dataObject: Events, column: At, operator: '>=', value: 2024-04-01}]"
    return f"""
version: "1.0"
name: zoned_period
{f"settings: {{queryTimezone: {zone}}}" if zone else ""}
dataObjects:
  Stores:
    code: stores
    columns:
      Store: {{code: id, abstractType: string, primaryKey: true}}
      Region: {{code: region, abstractType: string}}
  Events:
    code: events
    columns:
      Event: {{code: id, abstractType: string, primaryKey: true}}
      Event Store: {{code: store, abstractType: string}}
      At: {{code: at, abstractType: {column}}}
      Later: {{expression: 'COALESCE({{At}}, {{At}})', abstractType: {column}}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Stores, columnsFrom: [Event Store], columnsTo: [Store]}}
  Returns:
    code: returns
    columns:
      Return: {{code: id, abstractType: string, primaryKey: true}}
      Return Store: {{code: store, abstractType: string}}
      Back: {{code: at, abstractType: {column}}}
      Quantity: {{code: quantity, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Stores, columnsFrom: [Return Store], columnsTo: [Store]}}
dimensions:
  Region: {{dataObject: Stores, column: Region, resultType: string}}
  At: {{dataObject: Events, column: At, resultType: {result_type}}}
  Hour: {{dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: hour}}
  Period: {{dataObject: Events, column: At, resultType: {result_type}, timeGrain: {grain}}}
  Later: {{dataObject: Events, column: Later, resultType: {result_type}, timeGrain: {grain}}}
  Back: {{dataObject: Returns, column: Back, resultType: {result_type}, timeGrain: {grain}}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
  Quantity:
    columns: [{{dataObject: Returns, column: Quantity}}]
    aggregation: sum
    resultType: float
  Since:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filters:
      - column: {{dataObject: Events, column: At}}
        operator: {since[0]}
        values: [{since_values}]
  Scoped:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filterContext: {{include: [{{field: At, op: '>=', value: '2024-04-01'}}]}}
  Scoped Column:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filterContext: {{include: [{{field: Events.At, op: '>=', value: '2024-04-01'}}]}}
  All Time:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    total: true
  Regions:
    columns: [{{dataObject: Stores, column: Region}}]
    aggregation: count_distinct
    resultType: int
metrics:
  Share: {{expression: '{{[Revenue]}} / {{[All Time]}}'}}
  Running: {{type: cumulative, measure: Revenue, timeDimension: Period}}
  Rolling: {{type: cumulative, measure: Revenue, timeDimension: Period, window: 3}}
  Hours To Date: {{type: cumulative, measure: Revenue, timeDimension: Hour, grainToDate: month}}
  Hours Fiscal:
    {{type: cumulative, measure: Revenue, timeDimension: Hour, grainToDate: fiscal_year}}
  Hours Back:
    type: cumulative
    measure: Revenue
    timeDimension: Period
    windowSpan: {{count: 36, unit: hour}}
  Days Back:
    type: cumulative
    measure: Revenue
    timeDimension: Period
    windowSpan: {{count: 36, unit: day}}
{static_filter if static else ""}
"""


def _model(**asked: Any) -> SemanticModel:
    return _loaded(_yaml(**asked))


def _loaded(yaml_text: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _sql(model: SemanticModel, dialect: str = "snowflake", **body: Any) -> str:
    return CompilationPipeline().compile(QueryObject.model_validate(body), model, dialect).sql


def _select(*names: str) -> dict[str, list[str]]:
    dimensions = ("Region", "At", "Hour", "Period", "Later", "Back")
    return {
        "dimensions": [n for n in names if n in dimensions],
        "measures": [n for n in names if n not in dimensions],
    }


def _where(field: str, value: Any = "2024-04-01", op: str = ">=") -> list[dict[str, Any]]:
    return [{"field": field, "op": op, "value": value}]


CLOCK = f"""CAST(CONVERT_TIMEZONE('{ZONE}', "Events"."at") AS TIMESTAMP_NTZ)"""
PERIOD = f"DATE_TRUNC('month', {CLOCK})"
HOUR = f"DATE_TRUNC('hour', {CLOCK})"


def _with_offset(period: str, *, time_of_day: bool = False) -> str:
    parts = ["YEAR", "MONTH", "DAY", *(["HOUR", "MINUTE", "SECOND"] if time_of_day else [])]
    shown = ", ".join(f"{part}({period})" for part in parts)
    return f"TIMESTAMP_TZ_FROM_PARTS({shown}{'' if time_of_day else ', 0, 0, 0'}, 0, '{ZONE}')"


@pytest.mark.parametrize("result_type", ["timestamp_tz", "string"])
def test_a_period_is_the_query_zones_clock_time(result_type: str) -> None:
    sql = _sql(_model(result_type=result_type), select=_select("Period", "Revenue"))
    assert f'SELECT {_with_offset(PERIOD)} AS "Period"' in sql
    assert sql.endswith(f"\nGROUP BY {PERIOD}")


def test_a_period_is_grouped_by_its_clock_time() -> None:
    """Not by the offset it is shown with, nor by a constant, whose number names a column."""
    yaml_text = _yaml().replace(
        "      At: {code: at,",
        "      Two: {expression: '2', abstractType: int}\n      At: {code: at,",
    )
    yaml_text = yaml_text.replace(
        "dimensions:\n", "dimensions:\n  Two: {dataObject: Events, column: Two, resultType: int}\n"
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    select = {"dimensions": ["Two", "Region", "Period"], "measures": ["Revenue"]}
    assert _sql(model, select=select).endswith(f"""\nGROUP BY "Stores"."region", {PERIOD}""")
    select = {"dimensions": ["Two", "Region"], "measures": ["Revenue"]}
    assert _sql(model, select=select).endswith("\nGROUP BY ALL")


@pytest.mark.parametrize(("op", "value"), [(">=", "2024-04-01"), ("in", ["2024-04-01"])])
def test_having_compares_the_grouped_period(op: str, value: Any) -> None:
    sql = _sql(_model(), select=_select("Period", "Revenue"), having=_where("Period", value, op))
    assert f"\nGROUP BY {PERIOD}\nHAVING {PERIOD} " in sql


def test_having_compares_the_grouped_hour() -> None:
    """The clock time it is grouped by. ``where`` compares the column as stored,
    from the moment the hour starts at."""
    select = _select("Hour", "Revenue")
    for value, compared in (("2024-04-01", "'2024-04-01'"), (MOMENT, MOMENTS_CLOCK)):
        sql = _sql(_model(), select=select, having=_where("Hour", value))
        assert sql.endswith(f"\nGROUP BY {HOUR}\nHAVING {HOUR} >= {compared}")
    sql = _sql(_model(), select=select, where=_where("Hour"))
    assert sql.endswith(f"\nWHERE {STORED} >= {FIRST}\nGROUP BY {HOUR}")


@pytest.mark.parametrize("measure", ["Share", "All Time", "Regions"])
@pytest.mark.parametrize(
    ("dialect", "dimension", "compared"),
    [
        ("snowflake", "Period", "DATE_TRUNC('month', {}) >= '2024-04-01'"),
        ("snowflake", "Hour", "DATE_TRUNC('hour', {}) >= '2024-04-01'"),
        ("snowflake", "At", "{} >= '2024-04-01'"),
        ("postgres", "Period", "DATE_TRUNC('month', {}) >= '2024-04-01'"),
        ("postgres", "At", "{} >= '2024-04-01'"),
        ("clickhouse", "Period", "dateTrunc('month', toDate32({})) >= '2024-04-01'"),
        (
            "clickhouse",
            "Hour",
            "dateTrunc('hour', toStartOfSecond({} + toIntervalMicrosecond(0))) >= '2024-04-01'",
        ),
        ("clickhouse", "At", "{} >= '2024-04-01'"),
        ("duckdb", "Hour", "DATE_TRUNC('hour', {}) >= '2024-04-01'"),
        ("mysql", "Period", "CAST(DATE_FORMAT({}, '%Y-%m-01') AS DATE) >= '2024-04-01'"),
    ],
)
def test_having_past_a_window_does_not_convert_again(
    dialect: str, dimension: str, compared: str, measure: str
) -> None:
    """The column it compares is in the query zone, and a second conversion would
    move midnight into the period before. A period is a clock time already, and
    so is the time itself where the engine projects its clock time (Snowflake,
    ClickHouse)."""
    sql = _sql(
        _model(), dialect, select=_select(dimension, "Revenue", measure), having=_where(dimension)
    )
    moved = sql.rsplit("WHERE ", 1)[1].replace("`", '"').split("\nSETTINGS")[0]
    column = r'("\w+"\.)?"' + dimension + '"'
    assert re.fullmatch(re.escape(compared).replace(re.escape("{}"), column), moved.strip())


@pytest.mark.parametrize("via", [", via: Events", ""])
@pytest.mark.parametrize(
    ("grain", "compared"),
    [
        ("", '"totals_having"."Opened" >= \'2024-04-01\''),
        (", timeGrain: month", "DATE_TRUNC('month', \"totals_having\".\"Opened\") >= '2024-04-01'"),
    ],
)
def test_having_past_a_window_on_a_joined_objects_time(grain: str, compared: str, via: str) -> None:
    yaml_text = _yaml().replace(
        "      Region: {code: region,",
        "      Opened: {code: opened, abstractType: timestamp_tz}\n      Region: {code: region,",
    )
    opened = f"Opened: {{dataObject: Stores, column: Opened, resultType: timestamp_tz{grain}{via}}}"
    yaml_text = yaml_text.replace("dimensions:\n", f"dimensions:\n  {opened}\n")
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    select = {"dimensions": ["Opened"], "measures": ["Revenue", "Share"]}
    sql = _sql(model, "postgres", select=select, having=_where("Opened"))
    assert sql.rsplit("WHERE ", 1)[1] == compared


@pytest.mark.parametrize(
    ("dimensions", "read"),
    [(("Period", "Hour"), "Hour"), (("Period", "Hour", "At"), "At"), (("Period",), "Period")],
)
def test_having_past_a_window_reads_the_finest_grain(
    dimensions: tuple[str, ...], read: str
) -> None:
    """Each column holds its clock time, which the month is truncated from."""
    sql = _sql(_model(), select=_select(*dimensions, "Revenue", "Share"), having=_where("Period"))
    moved = sql.rsplit("WHERE ", 1)[1]
    assert moved == f"DATE_TRUNC('month', \"totals_having\".\"{read}\") >= '2024-04-01'"
    if read == "At":
        sql = _sql(
            _model(),
            "clickhouse",
            select=_select(*dimensions, "Revenue", "Share"),
            having=_where("Period"),
        )
        moved = sql.rsplit("WHERE ", 1)[1].split("\nSETTINGS")[0]
        assert moved == "dateTrunc('month', toDate32(\"totals_having\".\"At\")) >= '2024-04-01'"


def test_having_compares_the_grouped_time() -> None:
    """Its clock time, which it is grouped by, as on the other engines."""
    for value, compared in (("2024-04-01", "'2024-04-01'"), (MOMENT, MOMENTS_CLOCK)):
        sql = _sql(_model(), select=_select("At", "Revenue"), having=_where("At", value))
        assert sql.endswith(f"\nGROUP BY {CLOCK}\nHAVING {CLOCK} >= {compared}")


def _having(dialect: str, model: SemanticModel, dimensions: list[str], field: str) -> str:
    """What a ``having`` on *field* compares, with backticks as double quotes."""
    select = {"dimensions": dimensions, "measures": ["Revenue"]}
    sql = _sql(model, dialect, select=select, having=_where(field))
    return sql.split("\nHAVING ")[1].split("\nSETTINGS ")[0].replace("`", '"')


@pytest.mark.parametrize("dialect", ["mysql", "bigquery"])
@pytest.mark.parametrize("dimension", ["Period", "Hour", "At", "Later"])
def test_having_names_the_column_where_the_engine_sees_no_grouped_expression(
    dialect: str, dimension: str
) -> None:
    """MySQL and BigQuery match no expression in ``having`` with the one grouped
    by, and refuse the column inside it. The column selected is the same value."""
    having = _having(dialect, _model(), [dimension], dimension)
    assert having == f"\"{dimension}\" >= '2024-04-01'"


@pytest.mark.parametrize(
    ("result_type", "named"),
    [("timestamp", True), ("date", True), ("timestamp_tz", False), ("string", False)],
)
def test_clickhouse_names_a_period_cast_to_its_type(result_type: str, named: bool) -> None:
    """Grouped by ``toDate32`` and compared as the portable truncation, a day cast
    to the type it declares is written in two ways; one not cast is grouped by
    what the comparison reads."""
    model = _model(grain="day", result_type=result_type)
    having = _having("clickhouse", model, ["Period"], "Period")
    assert (having == "\"Period\" >= '2024-04-01'") is named


@pytest.mark.parametrize("dialect", ["mysql", "bigquery", "clickhouse"])
def test_having_compares_a_plain_column_as_grouped(dialect: str) -> None:
    having = _having(dialect, _model(), ["Region"], "Region")
    assert having == '"Stores"."region" >= \'2024-04-01\''


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake", "databricks", "dremio"])
def test_the_other_engines_compare_the_grouped_expression(dialect: str) -> None:
    for dimension in ("Period", "At"):
        assert not _having(dialect, _model(), [dimension], dimension).startswith(f'"{dimension}"')


BUCKET_MODEL = """
version: "1.0"
name: bucket
dataObjects:
  T:
    code: t
    columns:
      Id: {code: id, abstractType: string, primaryKey: true}
      X: {code: x, abstractType: int}
      Stored Bucket: {code: Bucket, abstractType: int}
      Abs X: {expression: 'ABS({X})', abstractType: int}
dimensions:
  Bucket: {dataObject: T, column: Abs X, resultType: int}
measures:
  Total: {columns: [{dataObject: T, column: Abs X}], aggregation: sum, resultType: int}
"""


@pytest.mark.parametrize("dialect", ["mysql", "bigquery"])
def test_having_names_no_value_inside_an_aggregate(dialect: str) -> None:
    """``SUM(ABS(x))`` is no grouped value: written ``SUM(Bucket)`` it read the
    table's own ``Bucket`` column on MySQL."""
    select = {"dimensions": ["Bucket"], "measures": ["Total"]}
    having = [*_where("Total", 1, ">"), *_where("Bucket", 0, ">")]
    sql = _sql(_loaded(BUCKET_MODEL), dialect, select=select, having=having)
    compared = sql.split("\nHAVING ")[1]
    assert "SUM(ABS(`T`.`x`))" in compared
    assert compared.endswith(" AND `Bucket` > 0")


@pytest.mark.parametrize("dialect", ["mysql", "bigquery"])
def test_having_beside_a_scoped_measure_names_the_period(dialect: str) -> None:
    """The scoped measure's predicate moves out, and the rest of ``having`` is
    written again in the grouped query: named there as the planner names it."""
    select = _select("Period", "Revenue", "Scoped")
    having = [*_where("Period"), *_where("Scoped", 0, ">")]
    sql = _sql(_model(), dialect, select=select, having=having)
    assert "\nHAVING `Period` >= '2024-04-01'" in sql


def test_having_names_only_the_column_at_the_dimensions_own_grain() -> None:
    """``Period:year`` is another period than the month a filter on Period compares."""
    model = _model()
    both = _having("mysql", model, ["Period", "Period:year"], "Period")
    assert both == "\"Period\" >= '2024-04-01'"
    assert not _having("mysql", model, ["Period:year"], "Period").startswith('"Period')


@pytest.mark.parametrize("result_type", ["timestamp", "date"])
def test_a_declared_clock_time_is_cast_once(result_type: str) -> None:
    """It is grouped by the cast, which drops the offset already; the filter
    compares the column as stored."""
    model = _model(result_type=result_type)
    sql = _sql(model, select=_select("Period", "Revenue"), where=_where("Period"))
    grouped, where = sql.split("\nWHERE ")
    assert "TIMESTAMP_TZ" not in grouped + where.split("\nGROUP BY")[1]
    assert "CAST(CONVERT_TIMEZONE" not in sql
    assert where.startswith(f"{STORED} >= {FIRST}")


#: ClickHouse's clock time in Berlin, labelled UTC, which has no clock change: the
#: moment widened to a ``DateTime64``, as a ``DateTime`` ends in 1970.
ZONED_AT = f"""toTimeZone("Events"."at", '{ZONE}')"""
CH_CLOCK = (
    f"addSeconds(toTimeZone({ZONED_AT} + toIntervalMicrosecond(0), 'UTC'),"
    f" timeZoneOffset({ZONED_AT}))"
)
CH_HOUR = f"dateTrunc('hour', toStartOfSecond({CH_CLOCK} + toIntervalMicrosecond(0)))"


def test_clickhouse_groups_an_hour_by_its_clock_time() -> None:
    """And shows it in Berlin: the one the clocks go back over with the first offset."""
    sql = _sql(_model(), "clickhouse", select=_select("Hour", "Revenue"), having=_where("Hour"))
    parts = ("toYear", "toMonth", "toDayOfMonth", "toHour", "toMinute", "toSecond")
    shown = ", ".join(f"{part}({CH_HOUR})" for part in parts)
    assert f"""SELECT makeDateTime64({shown}, 0, 6, '{ZONE}') AS "Hour",""" in sql
    assert sql.endswith(f"\nGROUP BY {CH_HOUR}\nHAVING {CH_HOUR} >= '2024-04-01'")


ALL_DIALECTS = sorted([*OTHERS, "snowflake", "oracle"])


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
@pytest.mark.parametrize(
    ("having", "cte"),
    [
        # Moved past the total's window, as it is.
        (_where("At"), "totals_having"),
        # Moved past a window with the total it is tested beside.
        (
            [{"logic": "or", "filters": [*_where("At"), *_where("All Time", 0, ">")]}],
            "having_window",
        ),
    ],
)
def test_a_time_compared_past_a_window_reads_its_column(
    dialect: str, having: list[dict[str, Any]], cte: str
) -> None:
    """The column holds the clock time the filter compares. Read again,
    ClickHouse's moved by the offset a second time, and nothing was kept."""
    sql = _sql(_model(), dialect, select=_select("At", "Revenue", "All Time"), having=having)
    where = sql[sql.rindex("\nWHERE ") :].replace("`", '"')
    value = "DATE '2024-04-01'" if dialect == "oracle" else "'2024-04-01'"
    assert where.startswith(f'\nWHERE "{cte}"."At" >= {value}'), where


def test_clickhouse_groups_a_time_by_its_clock_time() -> None:
    """A filter compares the column as stored, from the moment midnight is in Berlin."""
    sql = _sql(_model(), "clickhouse", select=_select("Revenue"), where=_where("At"))
    moment = "parseDateTime64BestEffort('2024-03-31 22:00:00+00:00', 6, 'UTC')"
    assert sql.endswith(f'\nWHERE "Events"."at" >= {moment}')
    sql = _sql(_model(), "clickhouse", select=_select("Period", "Revenue"))
    assert f"""SELECT dateTrunc('month', toDate32({CH_CLOCK})) AS "Period",""" in sql
    assert sql.endswith("\nGROUP BY ALL")


@pytest.mark.parametrize(
    ("dialect", "shown"),
    [
        (
            "snowflake",
            f"TIMESTAMP_TZ_FROM_PARTS({{}}, DATE_PART(NANOSECOND, {CLOCK}), '{ZONE}')",
        ),
        (
            "clickhouse",
            f"toTimeZone(addSeconds({CH_CLOCK}, -timeZoneOffset(makeDateTime64({{}}, 0, 0,"
            f" '{ZONE}'))), '{ZONE}')",
        ),
    ],
)
def test_a_time_is_grouped_by_its_clock_time(dialect: str, shown: str) -> None:
    """The column itself as an hour is: each time in the hour the clocks go back
    over is one row, shown as its first moment, with every digit of its second.
    Snowflake and ClickHouse kept its two moments apart."""
    sql = _sql(_model(), dialect, select=_select("At", "Revenue"))
    clock = CLOCK if dialect == "snowflake" else CH_CLOCK
    names = ["YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND"]
    if dialect == "clickhouse":
        names = ["toYear", "toMonth", "toDayOfMonth", "toHour", "toMinute", "toSecond"]
    parts = ", ".join(f"{name}({clock})" for name in names)
    assert f"SELECT {shown.format(parts)} AS " in sql
    assert sql.endswith(f"\nGROUP BY {clock}")


def test_an_hour_is_the_query_zones_clock_time() -> None:
    """The one the clocks go back over is one row, shown with the first offset."""
    sql = _sql(_model(), select=_select("Hour", "Revenue"))
    assert f'SELECT {_with_offset(HOUR, time_of_day=True)} AS "Hour"' in sql
    assert sql.endswith(f"\nGROUP BY {HOUR}")


@pytest.mark.parametrize("field", ["Period", "Hour", "At", "Events.At"])
def test_a_filter_compares_the_column_as_stored(field: str) -> None:
    """From the moment midnight on April 1 is in Berlin, so the engine can skip
    the partitions before it."""
    sql = _sql(_model(), select=_select("Revenue"), where=_where(field))
    assert sql.endswith(f"WHERE {STORED} >= {FIRST}")


def test_a_computed_columns_filter_compares_its_clock_time() -> None:
    """Which no moment of a stored column stands for."""
    where = _sql(_model(), select=_select("Revenue"), where=_where("Later")).split("WHERE ")[1]
    assert re.search(r"AS TIMESTAMP_NTZ\)+ >= '2024-04-01'", where)


@pytest.mark.parametrize("name", ["Since", "Scoped", "Scoped Column"])
def test_a_measures_filter(name: str) -> None:
    assert f"{STORED} >= {FIRST}" in _sql(_model(), select=_select(name))


def test_a_static_filter() -> None:
    sql = _sql(_model(static=True), select=_select("Revenue"))
    assert f"{STORED} >= {FIRST}" in sql


def test_raw_rows() -> None:
    """The filter compares the column as stored. The value is shown as the
    dimension over the column shows it (``repeatedDSTHour: merge``): its clock
    time in Berlin with that time's offset, so the two 02:30s are one moment, as
    on every engine. It kept each value's own offset here and on ClickHouse
    alone."""
    sql = _sql(_model(), select={"fields": ["Events.At"]}, where=_where("Events.At"))
    select, where = sql.split("WHERE ")
    assert f"{STORED} >= {FIRST}" in where
    dimension = _sql(_model(), select={"dimensions": ["At"]})
    assert select.split(' AS "Events.At"')[0] == dimension.split(' AS "At"')[0]


@pytest.mark.parametrize("field", ["Back", "Returns.Back"])
def test_a_filter_inside_exists(field: str) -> None:
    subquery = {"dataObject": "Returns", "filter": _where(field)}
    where = [{"field": "Region", "op": "exists", "subquery": subquery}]
    sql = _sql(_model(), select=_select("Region", "Revenue"), where=where)
    assert re.search(r'"at" >= ' + re.escape(FIRST), sql)


MOMENT = "2024-03-31T22:00:00Z"


OTHER_MOMENT = "2024-10-27 02:30:00+01:00"
ZONED = f"""CONVERT_TIMEZONE('{ZONE}', "Events"."at")"""
STORED = '"Events"."at"'
FIRST, LAST = (f"CAST('{m}' AS TIMESTAMP_TZ)" for m in ("2024-03-31 22:00:00+00:00", OTHER_MOMENT))
#: The moment of midnight on July 1 in Berlin.
JULY = "CAST('2024-06-30 22:00:00+00:00' AS TIMESTAMP_TZ)"
#: How a comparison of the column reads: the column as stored, and each value a
#: moment, as written where it names its offset, else its clock time in Berlin
#: (midnight on April 1 is FIRST either way).
COMPARED = [
    ("=", MOMENT, f"{STORED} = {FIRST}"),
    ("!=", MOMENT, f"{STORED} <> {FIRST}"),
    (">=", MOMENT, f"{STORED} >= {FIRST}"),
    ("<", MOMENT, f"{STORED} < {FIRST}"),
    (">=", "2024-04-01", f"{STORED} >= {FIRST}"),
    ("between", [MOMENT, OTHER_MOMENT], f"{STORED} BETWEEN {FIRST} AND {LAST}"),
    ("between", ["2024-04-01", "2024-07-01"], f"{STORED} BETWEEN {FIRST} AND {JULY}"),
    ("between", [MOMENT, "2024-07-01"], f"{STORED} BETWEEN {FIRST} AND {JULY}"),
    ("notbetween", [MOMENT, OTHER_MOMENT], f"{STORED} NOT BETWEEN {FIRST} AND {LAST}"),
    ("notbetween", [MOMENT, "2024-07-01"], f"{STORED} NOT BETWEEN {FIRST} AND {JULY}"),
    ("in", [MOMENT, OTHER_MOMENT], f"{STORED} IN ({FIRST}, {LAST})"),
    ("in", ["2024-04-01", "2024-07-01"], f"{STORED} IN ({FIRST}, {JULY})"),
    ("in", [MOMENT, "2024-04-01"], f"{STORED} IN ({FIRST})"),
    ("not_in", [MOMENT, "2024-04-01"], f"{STORED} NOT IN ({FIRST})"),
]


@pytest.mark.parametrize(("op", "value", "compared"), COMPARED)
@pytest.mark.parametrize("field", ["At", "Events.At"])
def test_a_time_is_compared_as_the_moment_a_value_names(
    field: str, op: str, value: Any, compared: str
) -> None:
    """The hour the clocks go back over is one clock time and two moments."""
    where = _sql(_model(), select=_select("Revenue"), where=_where(field, value, op))
    assert where.split("WHERE ")[1] == compared


MEASURE_OPERATORS = {
    "=": "equals",
    "!=": "notequals",
    ">=": "gte",
    "<": "lt",
    "in": "inlist",
    "not_in": "notinlist",
    "between": "between",
    "notbetween": "notbetween",
}


@pytest.mark.parametrize(("op", "value", "compared"), COMPARED)
def test_a_measures_filter_compares_as_where_does(op: str, value: Any, compared: str) -> None:
    since = (MEASURE_OPERATORS[op], value if isinstance(value, list) else [value])
    sql = _sql(_model(since=since), select=_select("Since"))
    assert f"CASE WHEN {compared} THEN" in sql


MOMENTS_CLOCK = f"CAST(CONVERT_TIMEZONE('{ZONE}', {FIRST}) AS TIMESTAMP_NTZ)"


@pytest.mark.parametrize("grain", ["hour", "minute", "second"])
def test_a_period_shorter_than_a_day_is_the_moments_it_spans(grain: str) -> None:
    """From the moment the first period from midnight on April 1 starts at."""
    model = _model(grain=grain)
    for value in (MOMENT, "2024-04-01"):
        sql = _sql(model, select=_select("Revenue"), where=_where("Period", value))
        assert sql.endswith(f"WHERE {STORED} >= {FIRST}")


def test_a_period_literal_beside_a_moment() -> None:
    where = _where("At", [MOMENT, "2024-Q3"], "in")
    sql = _sql(_model(), select=_select("Revenue"), where=where)
    assert f"{STORED} = {FIRST} OR " in sql
    assert f"{STORED} >= {JULY}" in sql


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("=", MOMENT),
        (">=", MOMENT),
        ("in", [MOMENT, "2024-04-01"]),
        ("between", [MOMENT, "2024-07-01"]),
    ],
)
@pytest.mark.parametrize("grain", ["day", "month", "fiscal_quarter"])
def test_a_period_of_a_day_or_longer_is_the_moments_it_spans(
    grain: str, op: str, value: Any
) -> None:
    """April 1 starts each such period, at the moment FIRST in Berlin."""
    sql = _sql(_model(grain=grain), select=_select("Revenue"), where=_where("Period", value, op))
    where = sql.split("WHERE ")[1]
    assert f"{STORED} >= {FIRST}" in where
    assert "CONVERT_TIMEZONE" not in where


def test_a_period_no_value_starts_keeps_its_clock_time() -> None:
    """No year starts on April 1: that filter keeps no row, as written."""
    sql = _sql(_model(grain="year"), select=_select("Revenue"), where=_where("Period", MOMENT, "="))
    assert MOMENTS_CLOCK in sql


OWN_LITERAL = "'2024-03-31T22:00:00Z'"
#: Every form a filter takes: compared, listed, ranged, in a period literal, by shape.
SHAPES: list[tuple[str, Any]] = [
    ("=", "2024-03-01"),
    ("!=", MOMENT),
    (">=", MOMENT),
    ("<", "2024-Q2"),
    ("in", [MOMENT, "2024-04-01"]),
    ("not_in", [MOMENT, "2024-04-01"]),
    ("in", [MOMENT, "2024-Q3"]),
    ("between", [MOMENT, OTHER_MOMENT]),
    ("between", [MOMENT, "2024-07-01"]),
    ("notbetween", ["2024-04-01", "2024-07-01"]),
    ("set", None),
    ("blank", None),
    ("like", "2024%"),
    ("relative", {"unit": "month", "count": 3, "direction": "past"}),
]


def _with_literals(yaml_text: str, expression: str) -> SemanticModel:
    """The model with literals that name an offset inside the column's own expression."""
    yaml_text = yaml_text.replace("COALESCE({At}, {At})", expression.replace("'", "''"))
    assert expression.replace("'", "''") in yaml_text
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.mark.parametrize(
    "expression",
    [
        f"COALESCE({{At}}, {OWN_LITERAL})",
        f"CASE WHEN {{At}} = {OWN_LITERAL} THEN {{At}} ELSE {OWN_LITERAL} END",
        f"CASE WHEN {{At}} IN ({OWN_LITERAL}, '2024-04-01') THEN {{At}} END",
    ],
)
@pytest.mark.parametrize("zone", [ZONE, None])
@pytest.mark.parametrize("grain", ["month", "hour"])
@pytest.mark.parametrize(("op", "value"), SHAPES)
def test_the_columns_own_literals_are_not_the_filters(
    op: str, value: Any, grain: str, zone: str | None, expression: str
) -> None:
    """What is filtered is what is shown: the literal means the same in both."""
    model = _with_literals(_yaml(grain=grain, zone=zone), expression)
    dialect = DialectRegistry.get("snowflake")
    for field in ("Later", "Events.Later"):
        sql = _sql(model, select=_select("Revenue"), where=_where(field, value, op))
        where = sql.split("WHERE ")[1]
        # As the compile reads it: in the query's zone, UTC where the model sets none.
        zoned = resolution.in_query_zone(model)
        subject = (
            resolution.make_filter_subject_expr(zoned, zoned.dimensions["Later"])
            if field == "Later"
            else resolution.make_filter_column_expr(zoned, "Events", "Later")
        )
        shown = dialect.compile_expr(subject)
        assert shown in where
        where = where.replace(shown, "")
        assert "COALESCE" not in where
        assert "CASE" not in where


def test_a_measures_filter_keeps_the_columns_own_literals() -> None:
    expression = f"COALESCE({{At}}, {OWN_LITERAL})"
    yaml_text = _yaml(since=("gte", [MOMENT]))
    yaml_text = yaml_text.replace(
        "- column: {dataObject: Events, column: At}",
        "- column: {dataObject: Events, column: Later}",
    )
    sql = _sql(_with_literals(yaml_text, expression), select=_select("Since"))
    later = f"CAST(COALESCE({ZONED}, {OWN_LITERAL}) AS TIMESTAMP_NTZ)"
    assert f"CASE WHEN {later} >= {MOMENTS_CLOCK} THEN" in sql


@pytest.mark.parametrize(
    "value",
    [
        "2024-04-01T00:00:00Z",
        "2024-04-01 00:00:00+02:00",
        "2024-04-01T00:00:00.123456-0330",
        "2024-04-01T00:00:00 +02",
        "2024-04-01T00:00z",
        "2024-04-01 00:00:00,5+00:00",
    ],
)
def test_an_offset_is_recognised(value: str) -> None:
    assert _moment_of(Literal.string(value)) is not None


@pytest.mark.parametrize(
    "value",
    ["2024-04-01", "2024-04-01T00:00:00", "2024-Q2", "FY2027", "2024-04", "month", "12:30", "Z"],
)
def test_a_value_without_an_offset_is_left_alone(value: str) -> None:
    assert _moment_of(Literal.string(value)) is None


def test_a_wrapped_query_restores_the_offset_once() -> None:
    sql = _sql(_model(), select=_select("Period", "Revenue", "Running", "Rolling"))
    assert sql.count("TIMESTAMP_TZ_FROM_PARTS") == 1
    assert f'{_with_offset(chr(34) + "Period" + chr(34))} AS "Period"' in sql


def test_the_legs_of_two_facts_group_by_the_clock_time() -> None:
    sql = _sql(_model(), select=_select("Region", "Period", "Back", "Revenue", "Quantity"))
    legs, outer = sql.rsplit("SELECT ", 1)
    assert "TIMESTAMP_TZ_FROM_PARTS" not in legs
    assert outer.count("TIMESTAMP_TZ_FROM_PARTS") == 2
    assert outer.endswith('\nGROUP BY "Region", "Period", "Back"')


@pytest.mark.parametrize("result_type", ["timestamp_tz", "string"])
@pytest.mark.parametrize(
    ("dialect", "pad"),
    [
        ("bigquery", "DATETIME"),
        ("postgres", "TIMESTAMP"),
        ("clickhouse", "Nullable(DateTime)"),
        ("databricks", "TIMESTAMP_NTZ"),
        ("mysql", "DATETIME"),
        ("dremio", "TIMESTAMP"),
    ],
)
def test_a_leg_pads_the_other_facts_period_as_a_clock_time(
    dialect: str, pad: str, result_type: str
) -> None:
    """Read in the zone, a period is the clock time it starts at, whatever it
    declares: BigQuery took no union of a ``TIMESTAMP`` NULL with a ``DATETIME``,
    PostgreSQL none of a ``VARCHAR`` NULL with a ``timestamp``."""
    model = _model(result_type=result_type)
    sql = _sql(model, dialect, select=_select("Period", "Back", "Revenue", "Quantity"))
    legs = sql.replace("`", '"').split("UNION ALL")
    assert f'CAST(NULL AS {pad}) AS "Back"' in legs[0]
    assert f'CAST(NULL AS {pad}) AS "Period"' in legs[1]


@pytest.mark.parametrize(
    ("dialect", "pad"), [("bigquery", "DATETIME"), ("databricks", "TIMESTAMP_NTZ")]
)
def test_a_leg_pads_a_period_of_a_column_stored_without_a_zone_as_a_clock_time(
    dialect: str, pad: str
) -> None:
    """Read in the zone it was written in, it is not converted, and is a clock
    time as it is stored, whatever type its dimension declares."""
    model = _model(column="timestamp", zone=None)
    sql = _sql(model, dialect, select=_select("Period", "Back", "Revenue", "Quantity"))
    assert f"CAST(NULL AS {pad}) AS `Back`" in sql.split("UNION ALL")[0]


def test_a_leg_pads_a_time_without_a_grain_as_its_clock_time() -> None:
    """The other fact's leg projects the time read in the zone, a ``DATETIME`` on
    BigQuery, which refused a ``TIMESTAMP`` NULL beside it."""
    sql = _sql(_model(), "bigquery", select=_select("At", "Back", "Revenue", "Quantity"))
    first, second = sql.split("UNION ALL")
    assert "SELECT DATETIME(`Events`.`at`, 'Europe/Berlin') AS `At`" in first
    assert "CAST(NULL AS DATETIME) AS `At`" in second


@pytest.mark.parametrize(
    ("expression", "pad"),
    [
        ("TIMESTAMP_SECONDS({Epoch})", "TIMESTAMP"),
        ("TIMESTAMP(date_trunc(''day'', {At}), ''Europe/Berlin'')", "TIMESTAMP"),
        ("COALESCE(TIMESTAMP_SECONDS({Epoch}), {At})", "TIMESTAMP"),
        ("COALESCE({At}, {At})", "DATETIME"),
        ("NULLIF({At}, {At})", "DATETIME"),
        ("CASE WHEN {Epoch} > 1 THEN {At} END", "DATETIME"),
        ("CASE WHEN {Epoch} > 1 THEN {At} ELSE NULL END", "DATETIME"),
        ("date_add(''minute'', 30, {At})", "DATETIME"),
        ("date_add(''day'', 1, date_trunc(''hour'', {At}))", "DATETIME"),
        ("date_add(''day'', 1, TIMESTAMP_SECONDS({Epoch}))", "TIMESTAMP"),
    ],
)
def test_a_leg_pads_a_computed_period_as_its_expression_returns(expression: str, pad: str) -> None:
    """By what produces the result: a time read in the zone, or what passes one
    on, truncates or moves it on (``date_add``), is a clock time; any other
    function's result keeps the declared type, a ``TIMESTAMP`` on BigQuery,
    though it reads a clock time."""
    yaml_text = _yaml().replace(
        "      Later: {expression: 'COALESCE({At}, {At})',",
        f"      Epoch: {{code: epoch, abstractType: int}}\n"
        f"      Later: {{expression: '{expression}',",
    )
    select = _select("Later", "Back", "Revenue", "Quantity")
    sql = _sql(_loaded(yaml_text), "bigquery", select=select)
    assert f"CAST(NULL AS {pad}) AS `Later`" in sql.split("UNION ALL")[1]


def test_a_rollup_groups_by_the_clock_time() -> None:
    sql = _sql(_model(), select=_select("Period", "Revenue"), grouping="rollup")
    assert f"GROUP BY ROLLUP({PERIOD})" in sql
    assert f"GROUPING({PERIOD})" in sql


@pytest.mark.parametrize(("metric", "unit"), [("Hours Back", "hour"), ("Days Back", "day")])
def test_a_span_reads_an_hour_by_the_clock(metric: str, unit: str) -> None:
    """A row's hour is a clock time, as the periods are."""
    sql = _sql(_model(), select=_select("Period", "Revenue", metric))
    on = sql.split('"span_keys_1"\nLEFT JOIN', 1)[1].split("GROUP BY")[0]
    end = """DATEADD('month', 1, "span_keys_1"."Period")"""
    row = '"composite_01"."Period"'
    assert f"{row} >= DATEADD('{unit}', -36, {end}) AND {row} < {end}" in on


def test_hours_to_date_are_partitioned_by_the_clock() -> None:
    sql = _sql(_model(), select=_select("Hour", "Revenue", "Hours To Date"))
    assert """DATE_TRUNC('month', CAST("Hour" AS TIMESTAMP_NTZ))""" in sql


def test_fiscal_hours_to_a_date_are_compared_by_the_clock() -> None:
    sql = _sql(_model(), select=_select("Hours Fiscal"))
    period, as_of = (
        f"""DATE_TRUNC('year', CAST({column} AS TIMESTAMP_NTZ))"""
        for column in ('"cumulative_as_of_periods"."Hour"', '"cumulative_as_of_point"."as_of"')
    )
    assert f"{period} = {as_of}" in sql


def test_a_coalesced_period_restores_the_offset() -> None:
    when = {"coalesce": ["Period", "Back"], "as": "When"}
    select = {"dimensions": ["Region", when], "measures": ["Revenue", "Quantity"]}
    coalesced = 'COALESCE("Period", "Back")'
    assert f'{_with_offset(coalesced)} AS "When"' in _sql(_model(), select=select)


def test_a_federated_legs_key_is_read_as_it_is_stored() -> None:
    model = _model()
    assert resolution.compares_wall_clock(model, "Events", "At")
    with resolution.columns_in_own_zone([("Events", "At")]):
        assert not resolution.compares_wall_clock(model, "Events", "At")
        assert resolution.make_filter_column_expr(model, "Events", "At") == ColumnRef(
            name="at", table="Events", abstract_type="timestamp_tz"
        )


@pytest.mark.parametrize("zone", [ZONE, None])
def test_a_federated_leg_returns_clock_times_in_the_query_zone(zone: str | None) -> None:
    query = QueryObject.model_validate({"select": _select("Period", "Revenue")})
    sql = CompilationPipeline()._compile(query, _model(zone=zone), "snowflake", as_leg=True).sql
    assert ("TIMESTAMP_TZ" in sql) is (zone is None)


def test_a_federated_plans_legs_are_compiled_as_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    store = ModelStore()
    yaml_text = _yaml().replace("code: stores", "code: stores\n    dataSource: stores")
    yaml_text = yaml_text.replace("code: events", "code: events\n    dataSource: events")
    yaml_text = yaml_text.replace("code: returns", "code: returns\n    dataSource: events")
    model_id = store.load_model(yaml_text).model_id
    query = QueryObject.model_validate({"select": _select("Region", "Period", "Revenue")})
    plan = store.compile_query(model_id, query, "snowflake").federation
    assert plan is not None
    fact = plan.legs[0].sql
    assert PERIOD in fact
    assert "TIMESTAMP_TZ_FROM_PARTS" not in fact


@pytest.mark.parametrize(
    ("column", "result_type"),
    [
        ("timestamp", "timestamp"),
        ("timestamp", "timestamp_tz"),
        ("timestamp", "string"),
        ("date", "date"),
        ("date", "string"),
    ],
)
def test_a_column_without_a_zone_is_left_alone(column: str, result_type: str) -> None:
    model = _model(column=column, result_type=result_type)
    for field in ("Period", "At", "Events.At"):
        sql = _sql(
            model, select=_select("Period", "Revenue", "Running"), where=_where(field, MOMENT)
        )
        assert "CONVERT_TIMEZONE" not in sql
        assert f"'{MOMENT}'" in sql
        assert "TIMESTAMP_TZ" not in sql
    if column == "timestamp":
        to_date = _sql(model, select=_select("Hour", "Revenue", "Hours To Date"))
        assert """DATE_TRUNC('month', "Hour")""" in to_date


BODIES: dict[str, dict[str, Any]] = {
    "period": {"select": _select("Period", "Revenue")},
    "filters": {
        "select": _select("Region", "Since", "Scoped"),
        "where": [*_where("Period"), *_where("At"), *_where("Events.At")],
    },
    "having": {
        "select": _select("Period", "Hour", "At", "Revenue"),
        "having": [*_where("Period"), *_where("Hour"), *_where("At")],
    },
    "wrapped": {"select": _select("Period", "Revenue", "Running", "Rolling")},
    "hours": {"select": _select("Hour", "Revenue", "Hours To Date")},
    "span": {"select": _select("Period", "Revenue", "Hours Back")},
    "facts": {"select": _select("Period", "Back", "Revenue", "Quantity")},
}


@pytest.mark.parametrize(("dialect", "zone"), [(d, z) for d in CLOCKS for z in (ZONE, None)])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
def test_the_other_engines_sql_is_as_it_was(
    dialect: str, body: dict[str, Any], zone: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their type has one zone for every value, and the query zone's time none."""
    model = _model(zone=zone)
    sql = _sql(model, dialect, **body)
    for name in ("period_is_wall_clock", "compares_wall_clock"):
        monkeypatch.setattr(resolution, name, lambda *args: False)
    monkeypatch.setattr(period_offset, "period_is_wall_clock", lambda *args: False)
    monkeypatch.setattr(cumulative_wrap, "has_a_zone", lambda *args: False)
    assert sql == _sql(model, dialect, **body)


@pytest.mark.parametrize("dialect", ["snowflake", *OTHERS])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
def test_without_a_query_zone_the_query_is_in_utc(dialect: str, body: dict[str, Any]) -> None:
    """Written into the SQL, whatever zone the warehouse session runs in."""
    assert _sql(_model(zone=None), dialect, **body) == _sql(_model(zone="UTC"), dialect, **body)


@pytest.mark.parametrize("dialect", ["snowflake", *OTHERS])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
def test_without_a_query_zone_the_query_is_in_the_default_zone(
    dialect: str, body: dict[str, Any]
) -> None:
    """The zone the model's timestamps without one were written in."""
    in_default = _yaml(zone=None).replace(
        "name: zoned_period\n", "name: zoned_period\nsettings: {defaultTimezone: Europe/Berlin}\n"
    )
    both = _yaml().replace(
        f"queryTimezone: {ZONE}", f"queryTimezone: {ZONE}, defaultTimezone: {ZONE}"
    )
    assert _sql(_loaded(in_default), dialect, **body) == _sql(_loaded(both), dialect, **body)


def test_the_nodes_are_walked() -> None:
    column = ColumnRef(name="at", table="events")
    for node in (WallClock(expr=column, zone=ZONE), PeriodOffset(expr=column, zone=ZONE)):
        replaced = map_nodes(node, lambda n: Literal.number(1) if n == column else None)
        assert replaced == type(node)(expr=Literal.number(1), zone=ZONE)
        assert ASTVisitor().visit(node) == node


@pytest.mark.parametrize("dialect", CLOCKS)
def test_the_other_engines_read_a_clock_time_already(dialect: str) -> None:
    other = DialectRegistry.get(dialect)
    assert not other.offset_is_the_values_own
    column = ColumnRef(name="at", table="events")
    assert other.compile_expr(WallClock(expr=column, zone=ZONE)) == other.compile_expr(column)
