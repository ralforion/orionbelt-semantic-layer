# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter value that names an offset (``2024-03-31T22:00:00Z``), on every engine.

The rows are checked live (``vendor_exec/test_filter_value_offset_exec.py``);
here the SQL: the column is compared with the moment as it is stored, and a
period, a computed column, a measure or what ``having`` compares with the clock
time the moment has in the query's zone.
"""

from __future__ import annotations

from functools import partial
from typing import Any

import pytest

from orionbelt.ast.nodes import (
    Between,
    ColumnRef,
    InList,
    Literal,
    Moment,
    MomentClock,
    WallClock,
)
from orionbelt.ast.visitor import ASTVisitor
from orionbelt.compiler import filters
from orionbelt.compiler.filters import _moment_of
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import datasource_selection
from orionbelt.service.model_store import ModelStore

VALUE = "2024-03-31T22:00:00Z"
SHIFTED = "2024-04-01T00:30:00.1234567+0200"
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
#: The moment as a timestamp that knows its instant, per engine.
MOMENTS = {
    "bigquery": "CAST('2024-03-31 22:00:00+00:00' AS TIMESTAMP)",
    "clickhouse": "parseDateTime64BestEffort('2024-03-31 22:00:00+00:00', 6, 'UTC')",
    "databricks": "CAST('2024-03-31 22:00:00+00:00' AS TIMESTAMP)",
    "dremio": "CONVERT_TIMEZONE('+00:00', 'UTC', CAST('2024-03-31 22:00:00' AS TIMESTAMP))",
    "duckdb": "CAST('2024-03-31 22:00:00+00:00' AS TIMESTAMPTZ)",
    "mysql": "CONVERT_TZ('2024-03-31 22:00:00', '+00:00', @@session.time_zone)",
    "postgres": "CAST('2024-03-31 22:00:00+00:00' AS TIMESTAMPTZ)",
    "snowflake": "CAST('2024-03-31 22:00:00+00:00' AS TIMESTAMP_TZ)",
}


def _in(dialect: str, zone: str) -> str:
    """Its clock time in *zone*, per engine."""
    moment = MOMENTS[dialect]
    epoch = "TIMESTAMP_NTZ'1970-01-01 00:00:00'"
    clock = "CAST('2024-03-31 22:00:00' AS TIMESTAMP)"
    return {
        "bigquery": f"DATETIME({moment}, '{zone}')",
        "clickhouse": f"addSeconds(toTimeZone({moment}, 'UTC'), "
        f"timeZoneOffset(toTimeZone({moment}, '{zone}')))",
        "databricks": f"convert_timezone('UTC', '{zone}', "
        f"timestampadd(MICROSECOND, unix_micros({moment}), {epoch}))",
        "dremio": f"CONVERT_TIMEZONE('+00:00', '{zone}', {clock})",
        "duckdb": f"({moment} AT TIME ZONE '{zone}')",
        "mysql": f"CONVERT_TZ('2024-03-31 22:00:00', '+00:00', '{zone}')",
        "postgres": f"({moment} AT TIME ZONE '{zone}')",
        "snowflake": f"CAST(CONVERT_TIMEZONE('{zone}', {moment}) AS TIMESTAMP_NTZ)",
    }[dialect]


CLOCKS = {dialect: _in(dialect, "Europe/Berlin") for dialect in DIALECTS}
#: How the engines whose time read in a zone keeps an offset of its own begin its
#: clock time.
OWN_OFFSET = {"clickhouse": "addSeconds(", "snowflake": "CAST("}


def _yaml(
    *,
    settings: str = "queryTimezone: Europe/Berlin",
    column: str = "timestamp_tz",
    result_type: str = "timestamp_tz",
    grain: str = "month",
    operator: str = "gte",
    values: tuple[str, ...] = (VALUE,),
    later: str = "timestamp_tz",
    static: bool = False,
    federated: bool = False,
) -> str:
    facts, shops = ("dataSource: facts", "dataSource: shops") if federated else ("", "")
    listed = ", ".join(f"{{dataType: string, valueString: '{v}'}}" for v in values)
    static_filter = f"filters: [{{dataObject: Events, column: At, operator: '>=', value: {VALUE}}}]"
    return f"""
version: "1.0"
name: offsets
settings: {{{settings}}}
dataObjects:
  Shops:
    code: shops
    {shops}
    columns:
      Shop: {{code: id, abstractType: string, primaryKey: true}}
      Opened: {{code: opened, abstractType: {column}}}
  Events:
    code: events
    {facts}
    columns:
      Event: {{code: id, abstractType: string, primaryKey: true}}
      Event Shop: {{code: shop, abstractType: string}}
      At: {{code: at, abstractType: {column}}}
      Day: {{code: day, abstractType: date}}
      Note: {{code: note, abstractType: string}}
      Later: {{expression: 'COALESCE({{At}}, {{At}})', abstractType: {later}}}
      Text: {{expression: 'CONCAT({{At}}, {{Note}})', abstractType: string}}
      Day Read: {{expression: "date_trunc('day', {{At}})", abstractType: date}}
      Fallback:
        {{expression: "COALESCE({{At}}, '2024-01-01T00:00:00Z')", abstractType: {column}}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Shops, columnsFrom: [Event Shop], columnsTo: [Shop]}}
dimensions:
  Shop: {{dataObject: Shops, column: Shop, resultType: string}}
  Opened: {{dataObject: Shops, column: Opened, resultType: {column}}}
  Opened Month:
    {{dataObject: Shops, column: Opened, resultType: {result_type}, timeGrain: month}}
  At: {{dataObject: Events, column: At, resultType: {column}}}
  As Text: {{dataObject: Events, column: At, resultType: string}}
  Hour: {{dataObject: Events, column: At, resultType: {column}, timeGrain: hour}}
  Period: {{dataObject: Events, column: At, resultType: {result_type}, timeGrain: {grain}}}
  Later: {{dataObject: Events, column: Later, resultType: {later}}}
  Day Month: {{dataObject: Events, column: Day, resultType: date, timeGrain: month}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
  All Time:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    total: true
  Latest:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, resultType: {column}}}
  Latest Read: {{expression: '{{[Events].[At]}}', aggregation: max, resultType: {column}}}
  Latest Text:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, resultType: string}}
  Kind:
    expression: "CASE WHEN {{[Events].[At]}} IS NULL THEN '{VALUE}' ELSE 'other' END"
    aggregation: max
    resultType: string
  First Day:
    {{columns: [{{dataObject: Events, column: Day}}], aggregation: min, resultType: date}}
  Latest Day:
    {{columns: [{{dataObject: Events, column: Day Read}}], aggregation: max, resultType: date}}
  Latest Day Text:
    {{columns: [{{dataObject: Events, column: Day Read}}], aggregation: max, resultType: string}}
  Latest Date:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, dataType: date}}
  Since:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filters:
      - column: {{dataObject: Events, column: At}}
        operator: {operator}
        values: [{listed}]
  Later Since:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filters:
      - column: {{dataObject: Events, column: Later}}
        operator: gte
        values: [{{dataType: string, valueString: '{VALUE}'}}]
  Scoped:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filterContext: {{include: [{{field: Opened, op: '>=', value: '{VALUE}'}}]}}
{static_filter if static else ""}
"""


def _model(**asked: Any) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(_yaml(**asked))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _body(dimensions: tuple[str, ...] = (), measures: tuple[str, ...] = ("Revenue",), **body: Any):
    return {"select": {"dimensions": list(dimensions), "measures": list(measures)}, **body}


def _filter(field: str, op: str = ">=", value: Any = VALUE) -> list[dict[str, Any]]:
    return [{"field": field, "op": op, "value": value}]


def _sql(model: SemanticModel, dialect: str, **body: Any) -> str:
    """The SQL, with every quote a double one."""
    query = QueryObject.model_validate(_body(**body))
    return CompilationPipeline().compile(query, model, dialect).sql.replace("`", '"')


def _where(model: SemanticModel, dialect: str, *where: Any) -> str:
    sql = _sql(model, dialect, where=_filter(*where))
    return sql.split("\nWHERE ")[1].split("\nSETTINGS")[0]


AT = '"Events"."at"'


@pytest.mark.parametrize("field", ["At", "Events.At", "As Text"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_the_column_is_compared_as_it_is_stored(dialect: str, field: str) -> None:
    moment = MOMENTS[dialect]
    other = moment.replace("22:00:00", "23:00:00")
    model = _model()
    later = "2024-03-31T23:00:00Z"
    for op in ("=", "<>", "<", "<=", ">", ">="):
        assert _where(model, dialect, field, "!=" if op == "<>" else op) == f"{AT} {op} {moment}"
    for op, sql in (("in", "IN"), ("not_in", "NOT IN")):
        where = _where(model, dialect, field, op, [VALUE, later])
        assert where == f"{AT} {sql} ({moment}, {other})"
    for op, sql in (("between", "BETWEEN"), ("notbetween", "NOT BETWEEN")):
        where = _where(model, dialect, field, op, [VALUE, later])
        assert where == f"{AT} {sql} {moment} AND {other}"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_column_declared_without_a_zone_is_compared_where_it_was_written(dialect: str) -> None:
    """Except on ClickHouse, whose every timestamp is an instant."""
    settings = "queryTimezone: Europe/Berlin, defaultTimezone: Asia/Kolkata"
    model = _model(settings=settings, column="timestamp", later="timestamp")
    stored = MOMENTS[dialect] if dialect == "clickhouse" else _in(dialect, "Asia/Kolkata")
    assert _where(model, dialect, "At") == f"{AT} >= {stored}"


@pytest.mark.parametrize("grain", ["hour", "day", "week", "month", "fiscal_quarter", "year"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_period_is_the_moments_it_spans(dialect: str, grain: str) -> None:
    """The moment's clock time in Berlin is what the period holds: midnight on
    April 1, as ``2024-04-01`` is. The column as stored is compared with the
    moments the periods start at (``filter_moments``)."""
    model = _model(grain=grain)
    for op in (">=", ">", "<", "<="):
        where = _where(model, dialect, "Period", op)
        assert where == _where(model, dialect, "Period", op, "2024-04-01")
        assert where.startswith(f"{AT} {'>=' if op[0] == '>' else '<'} ")


@pytest.mark.parametrize("result_type", ["date", "timestamp", "string"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_declared_period_is_too(dialect: str, result_type: str) -> None:
    where = _where(_model(result_type=result_type), dialect, "Period")
    assert where.startswith(f"{AT} >= ")


def test_a_fraction_stays_in_clickhouses_text() -> None:
    """In ``having``, which compares the period shown, by its clock time."""
    model = _model(result_type="timestamp")
    having = _filter("Period", ">=", "2024-03-31T22:00:00.5Z")
    sql = _sql(model, "clickhouse", dimensions=("Period",), measures=("Revenue",), having=having)
    assert "'Europe/Berlin'))), '%Y-%m-%d %H:%i:%S.%f')" in sql


@pytest.mark.parametrize("later", ["timestamp_tz", "timestamp", "date"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_computed_column_is_compared_by_its_clock_time(dialect: str, later: str) -> None:
    where = _where(_model(later=later), dialect, "Events.Later")
    assert where.endswith(f" >= {CLOCKS[dialect]}")
    assert AT in where
    if later != "date":
        # A time read in a zone may keep an offset of its own, which a clock time has not.
        assert where.startswith(OWN_OFFSET.get(dialect, "(")) is (dialect in OWN_OFFSET)


@pytest.mark.parametrize("later", ["timestamp_tz", "timestamp"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_measures_filter_on_a_computed_column(dialect: str, later: str) -> None:
    model = _model(later=later)
    sql = _sql(model, dialect, measures=("Later Since",))
    assert f"CASE WHEN {_where(model, dialect, 'Events.Later')} THEN" in sql


@pytest.mark.parametrize("field", ["Events.Text", "Events.Note"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_text_is_compared_with_the_value_as_it_is(dialect: str, field: str) -> None:
    assert _where(_model(), dialect, field, "=").endswith(f" = '{VALUE}'")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_column_that_is_not_read_in_a_zone_is_left_alone(dialect: str) -> None:
    assert _where(_model(), dialect, "Events.Day") == f'"Events"."day" >= \'{VALUE}\''
    naive = _model(column="timestamp", later="timestamp")
    assert _where(naive, dialect, "At") == f"{AT} >= '{VALUE}'"


@pytest.mark.parametrize(
    "settings",
    [
        "defaultTimezone: Europe/Berlin",
        "queryTimezone: Europe/Berlin, defaultTimezone: Europe/Berlin",
    ],
)
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_value_with_an_offset_on_a_column_read_in_its_own_zone(
    dialect: str, settings: str
) -> None:
    """The column is left as it is stored, a clock time there already, and the
    value read there as its moment: not compared as the text it is."""
    model = _model(column="timestamp", later="timestamp", settings=settings)
    where = _where(model, dialect, "At").replace("`", '"')
    assert where.startswith(f"{AT} >= ")
    assert f"'{VALUE}'" not in where
    assert "TIME ZONE" not in where.split(" >= ")[0]


@pytest.mark.parametrize("field", ["At", "Period", "Hour", "Events.Later"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_without_a_query_zone_a_value_is_read_in_the_default_zone(dialect: str, field: str) -> None:
    """The zone the model's timestamps were written in, written into the SQL."""
    default = _model(settings="defaultTimezone: Asia/Kolkata")
    stated = _model(settings="queryTimezone: Asia/Kolkata, defaultTimezone: Asia/Kolkata")
    body = {"measures": ("Since",), "where": _filter(field)}
    assert _sql(default, dialect, **body) == _sql(stated, dialect, **body)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_list_of_both_kinds_is_moments(dialect: str) -> None:
    """A value that names its offset and one that does not are both moments: of
    the column, one list of them; of a period, the range of each."""
    model, both = _model(), [VALUE, "2024-07-01"]
    july = MOMENTS[dialect].replace("2024-03-31 22:00:00", "2024-06-30 22:00:00")
    assert _where(model, dialect, "At", "in", both) == f"{AT} IN ({MOMENTS[dialect]}, {july})"
    assert (
        _where(model, dialect, "At", "not_in", both) == f"{AT} NOT IN ({MOMENTS[dialect]}, {july})"
    )
    first, second = (_where(model, dialect, "Period", "=", value) for value in both)
    assert _where(model, dialect, "Period", "in", both) == f"{first} OR {second}"
    first, second = (_where(model, dialect, "Period", "!=", value) for value in both)
    assert _where(model, dialect, "Period", "not_in", both) == f"{first} AND {second}"
    assert _where(model, dialect, "At", "between", both) == (
        f"{AT} BETWEEN {MOMENTS[dialect]} AND {july}"
    )
    low = _where(model, dialect, "Period", ">=")
    high = _where(model, dialect, "Period", "<=", "2024-07-01")
    assert _where(model, dialect, "Period", "between", both) == f"{low} AND {high}"
    assert _where(model, dialect, "Period", "notbetween", both) == f"NOT ({low} AND {high})"


def test_clickhouse_compares_a_lists_clock_times_one_by_one() -> None:
    """Its period is a date by the week and longer, which IN refuses a time for."""
    model, values = _model(), [VALUE, "2024-04-30T22:00:00Z"]
    first, second = (_where(model, "clickhouse", "Period", "=", v) for v in values)
    assert _where(model, "clickhouse", "Period", "in", values) == f"{first} OR {second}"
    first, second = (_where(model, "clickhouse", "Period", "!=", v) for v in values)
    assert _where(model, "clickhouse", "Period", "not_in", values) == f"{first} AND {second}"
    both = _sql(
        model,
        "clickhouse",
        where=[*_filter("Period", "in", values), *_filter("Events.Note", "=", "x")],
    )
    assert f"({_where(model, 'clickhouse', 'Period', 'in', values)}) AND " in both


@pytest.mark.parametrize(
    ("operator", "values"),
    [
        ("equals", [VALUE]),
        ("notequals", [VALUE]),
        ("gt", [VALUE]),
        ("lte", [VALUE]),
        ("inlist", [VALUE, "2024-07-01"]),
        ("notinlist", [VALUE]),
        ("between", [VALUE, "2024-07-01"]),
        ("notbetween", [VALUE, SHIFTED]),
    ],
)
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_measures_own_filter_compares_as_where_does(
    dialect: str, operator: str, values: list[str]
) -> None:
    op = {
        "equals": "=",
        "notequals": "!=",
        "gt": ">",
        "lte": "<=",
        "inlist": "in",
        "notinlist": "not_in",
    }.get(operator, operator)
    value = values if op in ("in", "not_in", "between", "notbetween") else values[0]
    model = _model(operator=operator, values=tuple(values))
    sql = _sql(model, dialect, measures=("Since",))
    assert f"CASE WHEN {_where(model, dialect, 'At', op, value)} THEN" in sql


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_static_filter_and_a_filter_context(dialect: str) -> None:
    assert f"WHERE {AT} >= {MOMENTS[dialect]}" in _sql(_model(static=True), dialect)
    scoped = _sql(_model(), dialect, measures=("Scoped",))
    assert f'"Shops"."opened" >= {MOMENTS[dialect]}' in scoped


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_filter_inside_exists(dialect: str) -> None:
    subquery = {"dataObject": "Events", "filter": _filter("Events.At")}
    where = [{"field": "Shop", "op": "exists", "subquery": subquery}]
    assert f"{AT} >= {MOMENTS[dialect]}" in _sql(
        _model(), dialect, dimensions=("Shop",), where=where
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_having_compares_the_clock_time_the_rows_are_grouped_by(dialect: str) -> None:
    for dimension in ("At", "As Text", "Hour", "Period"):
        for measures in (("Revenue",), ("Revenue", "All Time")):
            sql = _sql(
                _model(),
                dialect,
                dimensions=(dimension,),
                measures=measures,
                having=_filter(dimension),
            )
            compared = sql.rsplit("HAVING " if len(measures) == 1 else "WHERE ", 1)[1]
            assert compared.split("\nSETTINGS")[0].endswith(f" >= {CLOCKS[dialect]}")
            assert MOMENTS[dialect] not in compared.replace(CLOCKS[dialect], "")


@pytest.mark.parametrize("measure", ["Latest", "Latest Read", "Latest Text"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_having_compares_a_measures_clock_time(dialect: str, measure: str) -> None:
    """Whatever type it declares: MAX of a time read in Berlin is a clock time there."""
    sql = _sql(
        _model(), dialect, dimensions=("Shop",), measures=(measure,), having=_filter(measure)
    )
    having = sql.split("HAVING ")[1].split("\nSETTINGS")[0]
    assert having.endswith(f" >= {CLOCKS[dialect]}")
    assert having.startswith(OWN_OFFSET.get(dialect, "(")) is (dialect in OWN_OFFSET)


@pytest.mark.parametrize("measure", ["Latest Day", "Latest Day Text", "Latest Date"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_having_compares_a_measure_of_dates_as_it_is(dialect: str, measure: str) -> None:
    """MAX of a day read in Berlin, or of a time its ``dataType`` casts to a date: a
    date, with no offset to drop, compared with the value's clock time there.
    ClickHouse refused ``toTimeZone`` of a ``Date32``."""
    sql = _sql(
        _model(), dialect, dimensions=("Shop",), measures=(measure,), having=_filter(measure)
    )
    having = sql.split("HAVING ")[1].split("\nSETTINGS")[0]
    assert having.endswith(f" >= {CLOCKS[dialect]}")
    assert having.startswith("CAST(MAX(" if measure == "Latest Date" else "MAX(")


@pytest.mark.parametrize("measure", ["First Day", "Revenue", "Kind"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_measure_whose_values_are_no_times_read_in_a_zone_is_left_alone(
    dialect: str, measure: str
) -> None:
    """Kind reads a time, and its values are text."""
    sql = _sql(
        _model(), dialect, dimensions=("Shop",), measures=(measure,), having=_filter(measure)
    )
    assert sql.split("HAVING ")[1].split("\nSETTINGS")[0].endswith(f">= '{VALUE}'")


def test_nor_in_the_combine_step(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    sql = _combine_sql(_body(("Shop",), ("Kind",), having=_filter("Kind", "=")))
    assert sql.endswith(f"= '{VALUE}'")


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("2024-04-01T00:00:00Z", ("2024-04-01 00:00:00", "+00:00")),
        ("2024-04-01 00:00:00z", ("2024-04-01 00:00:00", "+00:00")),
        ("2024-04-01T00:00+02:00", ("2024-04-01 00:00:00", "+02:00")),
        ("2024-04-01 00:00:00 -0330", ("2024-04-01 00:00:00", "-03:30")),
        ("2024-04-01T00:00:00,25+02", ("2024-04-01 00:00:00.25", "+02:00")),
        (" 2024-04-01T00:00:00.123456789+14:00 ", ("2024-04-01 00:00:00.123456789", "+14:00")),
    ],
)
def test_an_offset_is_read_however_it_is_spelled(written: str, read: tuple[str, str]) -> None:
    assert _moment_of(Literal.string(written)) == Moment(*read)


@pytest.mark.parametrize(
    "value",
    [
        "2024-02-30T00:00:00Z",
        "2024-04-01T25:00:00Z",
        "2024-04-01T00:00:00+99:00",
        "2024-04-01",
        "2024-04-01T00:00:00",
        "x 2024-04-01T00:00:00Z",
        "2024-04-01T00:00:00Z x",
        "2024-04-01T00:00:00+02:00:30",
        "2024-Q2",
        "00:00:00Z",
    ],
)
def test_what_is_no_moment_is_left_as_it_is(value: str) -> None:
    assert _moment_of(Literal.string(value)) is None
    assert _moment_of(Literal.number(1)) is None


@pytest.mark.parametrize(
    ("dialect", "digits"),
    [(d, {"dremio": 3, "snowflake": 9}.get(d, 6)) for d in DIALECTS],
)
def test_a_fraction_is_cut_to_the_digits_the_engine_keeps(dialect: str, digits: int) -> None:
    where = _where(_model(), dialect, "At", "=", "2024-03-31T22:00:00.123456789Z")
    assert f"22:00:00.{'123456789'[:digits]}" in where
    assert f"22:00:00.{'123456789'[: digits + 1]}" not in where or digits == 9
    assert "22:00:00'" in _where(_model(), dialect, "At", "=", "2024-03-31T22:00:00.000Z") or (
        "22:00:00+00:00'" in _where(_model(), dialect, "At", "=", "2024-03-31T22:00:00.000Z")
    )


@pytest.mark.parametrize("op", ["set", "notset", "contains", "like"])
def test_other_operators_are_left_alone(op: str) -> None:
    where = _where(_model(), "duckdb", "At", op, None if "set" in op else VALUE)
    assert "AT TIME ZONE 'Europe/Berlin'" in where
    assert "TIMESTAMPTZ" not in where


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "snowflake"])
def test_fill_reaches_to_the_moments_period(dialect: str) -> None:
    """A filter on the column bounds the periods as one without an offset does."""
    settings = "queryTimezone: Europe/Berlin, defaultTimezone: UTC"
    naive = {"column": "timestamp", "later": "timestamp", "result_type": "timestamp"}
    model = _model(settings=settings, **naive)
    clock = CLOCKS[dialect]
    for op, value in ((">=", VALUE), ("between", [VALUE, VALUE]), ("<", VALUE)):
        sql = _sql(
            model, dialect, dimensions=("Period",), fill=True, where=_filter("At", op, value)
        )
        assert clock in sql.split("WHERE ", 1)[1]


FEDERATED = {
    "either": _body(
        ("Shop",), where=[{"logic": "or", "filters": [*_filter("At"), *_filter("Opened")]}]
    ),
    "either period": _body(
        ("Shop",),
        where=[{"logic": "or", "filters": [*_filter("Period"), *_filter("Opened Month")]}],
    ),
    "context": _body(("Shop",), ("Scoped",)),
    "having": _body(("Shop", "At"), having=_filter("At")),
    "having a measure": _body(("Shop",), ("Latest",), having=_filter("Latest")),
    "having a computed measure": _body(("Shop",), ("Latest Read",), having=_filter("Latest Read")),
}


def _combine_sql(body: dict[str, Any], **asked: Any) -> str:
    store = ModelStore()
    model_id = store.load_model(_yaml(federated=True, **asked)).model_id
    plan = store.compile_query(model_id, QueryObject.model_validate(body), "mysql").federation
    assert plan is not None
    return plan.combine_sql


@pytest.mark.parametrize("result_type", ["timestamp_tz", "date"])
@pytest.mark.parametrize("body", FEDERATED.values(), ids=FEDERATED)
def test_the_combine_step_compares_the_clock_time_its_legs_return(
    body: dict[str, Any], result_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    sql = _combine_sql(body, result_type=result_type)
    assert f"'{VALUE}'" not in sql
    assert CLOCKS["duckdb"] in sql
    # Without a queryTimezone the legs return UTC's clock times, which it compares too.
    in_utc = _combine_sql(body, result_type=result_type, settings="queryTimezone: UTC")
    assert _combine_sql(body, result_type=result_type, settings="") == in_utc


@pytest.mark.parametrize("column", ["timestamp_tz", "timestamp"])
def test_beside_a_filled_period_the_legs_columns_are_found_by_their_type(
    column: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There the combine step reads them by names of its own."""
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    either = {"logic": "or", "filters": [*_filter("At"), *_filter("Opened")]}
    body = _body(("Day Month", "At", "Opened"), where=[either], fill=True)
    settings = "queryTimezone: Europe/Berlin, defaultTimezone: UTC"
    sql = _combine_sql(body, column=column, later=column, settings=settings)
    assert f"'{VALUE}'" not in sql
    assert sql.count(CLOCKS["duckdb"]) == 2


def test_a_source_is_asked_for_its_zone_only_for_such_a_value() -> None:
    asked: list[int] = []

    def shown() -> None:
        asked.append(1)

    with filters.clock_times_shown(shown):
        for field in ("Events.Note", "Events.Fallback"):  # the latter's own literal names one
            _sql(_model(), "duckdb", where=_filter(field, "=", "2024-04-01"))
        assert not asked
        _sql(_model(), "duckdb", where=_filter("Events.Note", "=", VALUE))
    assert asked


def test_a_list_or_range_without_such_a_value_is_left_as_it_is() -> None:
    """In a filter that holds one elsewhere."""
    col = ColumnRef(name="at", table="Events")
    read = partial(filters._clock_of, zone="Europe/Berlin", naive=False)
    first, last = Literal.string("2024-04-01"), Literal.string("2024-05-01")
    for node in (InList(expr=col, values=[first, last]), Between(expr=col, low=first, high=last)):
        assert filters._compared_apart(node, col, WallClock(expr=col), read) is node


def test_the_nodes_are_walked() -> None:
    moment = Moment("2024-03-31 22:00:00", "+00:00")
    for node in (moment, MomentClock(moment, "Europe/Berlin")):
        assert ASTVisitor().visit(node) == node
        for dialect in DIALECTS:
            assert DialectRegistry.get(dialect).compile_expr(node)
