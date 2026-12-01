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
from orionbelt.compiler import cumulative_wrap, period_offset, resolution, span_window
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.compiler.filters import _OFFSET, _moment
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
metrics:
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
    raw, source_map = TrackedLoader().load_string(_yaml(**asked))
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
OWN = """DATE_TRUNC('month', CAST("Events"."at" AS TIMESTAMP_NTZ))"""


def _with_offset(period: str) -> str:
    day = f"YEAR({period}), MONTH({period}), DAY({period})"
    return f"TIMESTAMP_TZ_FROM_PARTS({day}, 0, 0, 0, 0, '{ZONE}')"


@pytest.mark.parametrize("result_type", ["timestamp_tz", "string"])
def test_a_period_is_the_query_zones_clock_time(result_type: str) -> None:
    sql = _sql(_model(result_type=result_type), select=_select("Period", "Revenue"))
    assert f'SELECT {_with_offset(PERIOD)} AS "Period"' in sql
    assert sql.endswith("GROUP BY ALL")


def test_without_a_query_zone_it_is_the_values_own() -> None:
    sql = _sql(
        _model(zone=None),
        select=_select("Period", "Revenue"),
        where=_where("Period"),
    )
    assert f'CAST({OWN} AS TIMESTAMP_TZ) AS "Period"' in sql
    assert f"WHERE {OWN} >= '2024-04-01'" in sql


@pytest.mark.parametrize("result_type", ["timestamp", "date"])
def test_a_declared_clock_time_is_cast_once(result_type: str) -> None:
    """It is grouped and filtered by the cast, which drops the offset already."""
    model = _model(result_type=result_type)
    sql = _sql(model, select=_select("Period", "Revenue"), where=_where("Period"))
    assert "TIMESTAMP_TZ" not in sql
    assert "CAST(CONVERT_TIMEZONE" not in sql


@pytest.mark.parametrize("zone", [ZONE, None])
def test_an_hour_stays_a_moment(zone: str | None) -> None:
    sql = _sql(_model(zone=zone), select=_select("Hour", "Revenue"))
    assert "TIMESTAMP_NTZ" not in sql
    assert "TIMESTAMP_TZ" not in sql


@pytest.mark.parametrize("field", ["Period", "Hour", "At", "Events.At", "Later"])
def test_a_filter_compares_the_query_zones_clock_time(field: str) -> None:
    sql = _sql(_model(), select=_select("Revenue"), where=_where(field))
    where = sql.split("WHERE ")[1]
    assert re.search(r"AS TIMESTAMP_NTZ\)+ >= '2024-04-01'", where)


@pytest.mark.parametrize("field", ["Hour", "At", "Events.At"])
def test_without_a_query_zone_a_time_is_compared_as_the_moment(field: str) -> None:
    sql = _sql(_model(zone=None), select=_select("Revenue"), where=_where(field))
    assert "TIMESTAMP_NTZ" not in sql


@pytest.mark.parametrize("name", ["Since", "Scoped", "Scoped Column"])
def test_a_measures_filter(name: str) -> None:
    assert f"{CLOCK} >= '2024-04-01'" in _sql(_model(), select=_select(name))


def test_a_static_filter() -> None:
    sql = _sql(_model(static=True), select=_select("Revenue"))
    assert f"{CLOCK} >= '2024-04-01'" in sql


def test_raw_rows() -> None:
    """The filter compares the clock time; the value shown keeps its offset."""
    sql = _sql(_model(), select={"fields": ["Events.At"]}, where=_where("Events.At"))
    select, where = sql.split("WHERE ")
    assert "TIMESTAMP_NTZ" not in select
    assert f"{CLOCK} >= '2024-04-01'" in where


@pytest.mark.parametrize("field", ["Back", "Returns.Back"])
def test_a_filter_inside_exists(field: str) -> None:
    subquery = {"dataObject": "Returns", "filter": _where(field)}
    where = [{"field": "Region", "op": "exists", "subquery": subquery}]
    sql = _sql(_model(), select=_select("Region", "Revenue"), where=where)
    assert re.search(r"AS TIMESTAMP_NTZ\)+ >= '2024-04-01'", sql)


MOMENT = "2024-03-31T22:00:00Z"


OTHER_MOMENT = "2024-10-27 02:30:00+01:00"
ZONED = f"""CONVERT_TIMEZONE('{ZONE}', "Events"."at")"""
#: How a comparison of the column reads, where each value names an offset or not.
COMPARED = [
    ("=", MOMENT, f"{ZONED} = '{MOMENT}'"),
    ("!=", MOMENT, f"{ZONED} <> '{MOMENT}'"),
    (">=", MOMENT, f"{ZONED} >= '{MOMENT}'"),
    ("<", MOMENT, f"{ZONED} < '{MOMENT}'"),
    (">=", "2024-04-01", f"{CLOCK} >= '2024-04-01'"),
    ("between", [MOMENT, OTHER_MOMENT], f"{ZONED} BETWEEN '{MOMENT}' AND '{OTHER_MOMENT}'"),
    (
        "between",
        ["2024-04-01", "2024-07-01"],
        f"{CLOCK} BETWEEN '2024-04-01' AND '2024-07-01'",
    ),
    ("between", [MOMENT, "2024-07-01"], f"{ZONED} >= '{MOMENT}' AND {CLOCK} <= '2024-07-01'"),
    ("between", ["2024-04-01", MOMENT], f"{CLOCK} >= '2024-04-01' AND {ZONED} <= '{MOMENT}'"),
    (
        "notbetween",
        [MOMENT, OTHER_MOMENT],
        f"{ZONED} NOT BETWEEN '{MOMENT}' AND '{OTHER_MOMENT}'",
    ),
    (
        "notbetween",
        [MOMENT, "2024-07-01"],
        f"NOT ({ZONED} >= '{MOMENT}' AND {CLOCK} <= '2024-07-01')",
    ),
    ("in", [MOMENT, OTHER_MOMENT], f"{ZONED} IN ('{MOMENT}', '{OTHER_MOMENT}')"),
    ("in", ["2024-04-01", "2024-07-01"], f"{CLOCK} IN ('2024-04-01', '2024-07-01')"),
    (
        "in",
        [MOMENT, "2024-04-01"],
        f"{CLOCK} IN ('2024-04-01') OR {ZONED} IN ('{MOMENT}')",
    ),
    (
        "not_in",
        [MOMENT, "2024-04-01"],
        f"{CLOCK} NOT IN ('2024-04-01') AND {ZONED} NOT IN ('{MOMENT}')",
    ),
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


@pytest.mark.parametrize("grain", ["hour", "minute", "second"])
def test_a_period_shorter_than_a_day_is_compared_as_the_moment(grain: str) -> None:
    model = _model(grain=grain)
    for value, read in ((MOMENT, ZONED), ("2024-04-01", CLOCK)):
        sql = _sql(model, select=_select("Revenue"), where=_where("Period", value))
        assert sql.endswith(f"WHERE DATE_TRUNC('{grain}', {read}) >= '{value}'")


def test_a_period_literal_beside_a_moment() -> None:
    where = _where("At", [MOMENT, "2024-Q3"], "in")
    sql = _sql(_model(), select=_select("Revenue"), where=where)
    assert f"{ZONED} = '{MOMENT}' OR " in sql
    assert f"{CLOCK} >= '2024-07-01'" in sql


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("=", MOMENT),
        (">=", MOMENT),
        ("in", [MOMENT, "2024-04-01"]),
        ("between", [MOMENT, "2024-07-01"]),
    ],
)
@pytest.mark.parametrize("grain", ["day", "month", "fiscal_quarter", "year"])
def test_a_period_of_a_day_or_longer_has_the_moments_clock_time(
    grain: str, op: str, value: Any
) -> None:
    sql = _sql(_model(grain=grain), select=_select("Revenue"), where=_where("Period", value, op))
    moment = f"CAST('{MOMENT}' AS TIMESTAMP_TZ)"
    assert f"CAST(CONVERT_TIMEZONE('{ZONE}', {moment}) AS TIMESTAMP_NTZ)" in sql
    assert sql.count("AS TIMESTAMP_TZ)") == 1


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
        subject = (
            resolution.make_filter_subject_expr(model, model.dimensions["Later"])
            if field == "Later"
            else resolution.make_filter_column_expr(model, "Events", "Later")
        )
        moment = _moment(subject)
        shown = [dialect.compile_expr(s) for s in (subject, moment) if s is not None]
        assert any(s in where for s in shown)
        for s in shown:
            where = where.replace(s, "")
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
    assert f"CASE WHEN COALESCE({ZONED}, {OWN_LITERAL}) >= '{MOMENT}' THEN" in sql


def test_without_a_query_zone_it_is_the_moment_in_the_sessions() -> None:
    model = _model(zone=None)
    sql = _sql(model, select=_select("Revenue"), where=_where("Period", MOMENT))
    assert f"CAST(CAST('{MOMENT}' AS TIMESTAMP_LTZ) AS TIMESTAMP_NTZ)" in sql
    assert "LTZ" not in _sql(model, select=_select("Revenue"), where=_where("At", MOMENT))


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
    assert _OFFSET.search(value)


@pytest.mark.parametrize(
    "value",
    ["2024-04-01", "2024-04-01T00:00:00", "2024-Q2", "FY2027", "2024-04", "month", "12:30", "Z"],
)
def test_a_value_without_an_offset_is_left_alone(value: str) -> None:
    assert not _OFFSET.search(value)


def test_a_wrapped_query_restores_the_offset_once() -> None:
    sql = _sql(_model(), select=_select("Period", "Revenue", "Running", "Rolling"))
    assert sql.count("TIMESTAMP_TZ_FROM_PARTS") == 1
    assert f'{_with_offset(chr(34) + "Period" + chr(34))} AS "Period"' in sql


def test_the_legs_of_two_facts_group_by_the_clock_time() -> None:
    sql = _sql(_model(), select=_select("Region", "Period", "Back", "Revenue", "Quantity"))
    legs, outer = sql.rsplit("SELECT ", 1)
    assert "TIMESTAMP_TZ_FROM_PARTS" not in legs
    assert outer.count("TIMESTAMP_TZ_FROM_PARTS") == 2
    assert outer.count("GROUP BY") == 1


def test_a_rollup_groups_by_the_clock_time() -> None:
    sql = _sql(_model(), select=_select("Period", "Revenue"), grouping="rollup")
    assert f"GROUP BY ROLLUP({PERIOD})" in sql
    assert f"GROUPING({PERIOD})" in sql


@pytest.mark.parametrize(("metric", "read"), [("Hours Back", True), ("Days Back", False)])
def test_a_span_reads_an_hour_by_the_clock(metric: str, read: bool) -> None:
    """The periods are clock times, and a row's hour a moment."""
    sql = _sql(_model(), select=_select("Period", "Revenue", metric))
    on = sql.split('"span_keys_1"\nLEFT JOIN', 1)[1].split("GROUP BY")[0]
    assert on.count('"Period" AS TIMESTAMP_NTZ) ') == (2 if read else 0)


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
        "where": [*_where("Period", MOMENT), *_where("At"), *_where("Events.At", MOMENT)],
    },
    "moments": {
        "select": _select("Since"),
        "where": [
            *_where("At", [MOMENT, OTHER_MOMENT], "between"),
            *_where("Hour", [MOMENT, OTHER_MOMENT], "in"),
            *_where("Hour", MOMENT, "<"),
        ],
    },
    "wrapped": {"select": _select("Period", "Revenue", "Running", "Rolling")},
    "hours": {"select": _select("Hour", "Revenue", "Hours To Date")},
    "span": {"select": _select("Period", "Revenue", "Hours Back")},
    "facts": {"select": _select("Period", "Back", "Revenue", "Quantity")},
}


@pytest.mark.parametrize("zone", [ZONE, None])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
@pytest.mark.parametrize("dialect", OTHERS)
def test_the_other_engines_sql_is_as_it_was(
    dialect: str, body: dict[str, Any], zone: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their type has one zone for every value, and the query zone's time none."""
    model = _model(zone=zone, since=("gte", [MOMENT]))
    sql = _sql(model, dialect, **body)
    for name in ("period_is_wall_clock", "compares_wall_clock"):
        monkeypatch.setattr(resolution, name, lambda *args: False)
    monkeypatch.setattr(span_window, "period_is_wall_clock", lambda *args: False)
    monkeypatch.setattr(period_offset, "period_is_wall_clock", lambda *args: False)
    monkeypatch.setattr(cumulative_wrap, "has_a_zone", lambda *args: False)
    assert sql == _sql(model, dialect, **body)


def test_the_nodes_are_walked() -> None:
    column = ColumnRef(name="at", table="events")
    for node in (WallClock(expr=column, zone=ZONE), PeriodOffset(expr=column, zone=ZONE)):
        replaced = map_nodes(node, lambda n: Literal.number(1) if n == column else None)
        assert replaced == type(node)(expr=Literal.number(1), zone=ZONE)
        assert ASTVisitor().visit(node) == node


@pytest.mark.parametrize("dialect", OTHERS)
def test_only_snowflake_restores_an_offset(dialect: str) -> None:
    other = DialectRegistry.get(dialect)
    assert not other.offset_is_the_values_own
    column = ColumnRef(name="at", table="events")
    assert other.compile_expr(WallClock(expr=column, zone=ZONE)) == other.compile_expr(column)
