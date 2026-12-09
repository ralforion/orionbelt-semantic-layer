# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A computed column declaring a date or time is that type, on every engine.

``date_trunc`` and ``date_add`` over a DATE return a timestamp on DuckDB and
PostgreSQL (a timestamptz there), a DATETIME from BigQuery's ``date_add`` and a
TIMESTAMP from Databricks' ``date_trunc``. A computed column declared
``abstractType: date`` came back as a timestamp on those engines and as a date
on the others. It is cast to its declared type now, the way a grained
dimension already was.
"""

from __future__ import annotations

import datetime
import re

import duckdb
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

MODEL_YAML = """
version: "1.0"
dataObjects:
  Orders:
    code: orders
    columns:
      Id: {code: id, abstractType: string, primaryKey: true}
      Order Date: {code: order_date, abstractType: date}
      Amount: {code: amount, abstractType: float}
      Order Month: {expression: "date_trunc('month', {Order Date})", abstractType: date}
      Next Day: {expression: "date_add('day', 1, {Order Date})", abstractType: date}
      Same Day: {expression: "{Order Date}", abstractType: date}
      Order Label: {expression: "concat('#', {Id})", abstractType: string}
      Placed At: {code: placed_at, abstractType: timestamp}
      Placed At Again: {expression: "coalesce({Placed At}, {Placed At})", abstractType: timestamp}
      Placed Day: {expression: "{Placed At}", abstractType: date}
      Placed Day Again: {expression: "{Placed Day}", abstractType: date}
dimensions:
  Order Month: {dataObject: Orders, column: Order Month, resultType: date}
  Next Day: {dataObject: Orders, column: Next Day, resultType: date}
  Same Day: {dataObject: Orders, column: Same Day, resultType: date}
  Order Label: {dataObject: Orders, column: Order Label, resultType: string}
  Placed At Again: {dataObject: Orders, column: Placed At Again, resultType: timestamp}
  Placed Day Again: {dataObject: Orders, column: Placed Day Again, resultType: date}
measures:
  Revenue: {columns: [{dataObject: Orders, column: Amount}], aggregation: sum,
            resultType: float}
  Last Day: {columns: [{dataObject: Orders, column: Placed Day}], aggregation: max,
             resultType: date}
  Last Day Expr: {expression: "{[Orders].[Placed Day]}", aggregation: max, resultType: date}
  Common Day: {columns: [{dataObject: Orders, column: Placed Day}], aggregation: mode,
               resultType: date}
  Common Day Expr: {expression: "{[Orders].[Placed Day]}", aggregation: mode, resultType: date}
"""


def _sql(query: dict[str, object], dialect: str = "duckdb") -> str:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return CompilationPipeline().compile(QueryObject.model_validate(query), model, dialect).sql


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("CREATE TABLE orders (id VARCHAR, order_date DATE, amount DOUBLE)")
    con.execute(
        "INSERT INTO orders VALUES ('a', DATE '2026-08-15', 10), ('b', DATE '2026-08-31', 5)"
    )
    return con


@pytest.mark.parametrize(
    ("dimension", "values"),
    [
        ("Order Month", [datetime.date(2026, 8, 1)]),
        ("Next Day", [datetime.date(2026, 8, 16), datetime.date(2026, 9, 1)]),
    ],
)
def test_a_computed_date_column_returns_dates(
    con: duckdb.DuckDBPyConnection, dimension: str, values: list[datetime.date]
) -> None:
    sql = _sql({"select": {"dimensions": [dimension], "measures": ["Revenue"]}})
    got = sorted(row[0] for row in con.execute(sql).fetchall())
    assert got == values, sql
    assert all(type(v) is datetime.date for v in got), got


def test_a_filter_compares_the_date(con: duckdb.DuckDBPyConnection) -> None:
    sql = _sql(
        {
            "select": {"dimensions": ["Next Day"], "measures": ["Revenue"]},
            "where": [{"field": "Next Day", "op": "=", "value": "2026-09-01"}],
        }
    )
    assert con.execute(sql).fetchall() == [(datetime.date(2026, 9, 1), 5.0)], sql


@pytest.mark.parametrize(
    "dialect",
    ["bigquery", "clickhouse", "databricks", "dremio", "duckdb", "mysql", "postgres", "snowflake"],
)
def test_every_dialect_casts_it(dialect: str) -> None:
    sql = _sql({"select": {"dimensions": ["Order Month", "Next Day"], "measures": []}}, dialect)
    date_type = "Nullable\\(Date32\\)" if dialect == "clickhouse" else "DATE"
    for alias in ("Order Month", "Next Day"):
        assert re.search(rf"AS {date_type}\) AS [`\"]{alias}[`\"]", sql), sql


@pytest.mark.parametrize("dimension", ["Same Day", "Order Label"])
def test_a_column_already_of_its_type_is_not_cast(dimension: str) -> None:
    sql = _sql({"select": {"dimensions": [dimension], "measures": []}})
    assert "CAST(" not in sql, sql


def test_a_computed_timestamp_keeps_its_precision() -> None:
    """Not cast: ClickHouse's ``DateTime64(3)`` merged ``.123456`` and
    ``.123789`` into one group, and MySQL's ``DATETIME`` keeps no fraction."""
    for dialect in ("clickhouse", "mysql", "duckdb"):
        sql = _sql({"select": {"dimensions": ["Placed At Again"], "measures": []}}, dialect)
        assert "CAST(" not in sql, sql


DIALECTS = [
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "oracle",
    "postgres",
    "snowflake",
]


class TestAMeasureExpressionNamingIt:
    """``expression: "{[Orders].[Placed Day]}"`` reads the day, as ``columns:`` does.

    The expression form inlined the computed column's body without its cast, so
    ``max`` over a timestamp body returned the latest time rather than its day,
    ``mode`` counted times rather than days, and a ``having`` on the day matched
    nothing.
    """

    @pytest.fixture
    def con(self) -> duckdb.DuckDBPyConnection:
        """One order at midnight on the 15th, two at other times on the 31st."""
        con = duckdb.connect()
        con.execute("CREATE TABLE orders (id VARCHAR, amount DOUBLE, placed_at TIMESTAMP)")
        con.execute(
            "INSERT INTO orders VALUES ('a', 10, TIMESTAMP '2026-08-15 00:00'),"
            " ('b', 5, TIMESTAMP '2026-08-31 08:00'), ('c', 1, TIMESTAMP '2026-08-31 09:00')"
        )
        return con

    @pytest.mark.parametrize(
        ("measure", "dialect"),
        [
            *(("Last Day", d) for d in DIALECTS),
            # Dremio and MySQL have no ``mode`` to compile either form to.
            *(("Common Day", d) for d in DIALECTS if d not in ("dremio", "mysql")),
        ],
    )
    def test_both_forms_compile_alike(self, measure: str, dialect: str) -> None:
        columns = _sql({"select": {"dimensions": [], "measures": [measure]}}, dialect)
        expression = _sql({"select": {"dimensions": [], "measures": [f"{measure} Expr"]}}, dialect)
        assert expression.replace(f"{measure} Expr", measure) == columns

    def test_both_forms_return_the_day(self, con: duckdb.DuckDBPyConnection) -> None:
        sql = _sql(
            {
                "select": {
                    "dimensions": [],
                    "measures": ["Last Day", "Last Day Expr", "Common Day", "Common Day Expr"],
                }
            }
        )
        assert con.execute(sql).fetchall() == [(datetime.date(2026, 8, 31),) * 4], sql

    def test_a_having_on_the_day_matches(self, con: duckdb.DuckDBPyConnection) -> None:
        sql = _sql(
            {
                "select": {"dimensions": [], "measures": ["Last Day Expr", "Revenue"]},
                "having": [{"field": "Last Day Expr", "op": "=", "value": "2026-08-31"}],
            }
        )
        assert con.execute(sql).fetchall() == [(datetime.date(2026, 8, 31), 16.0)], sql

    def test_a_computed_date_naming_one_is_cast_once(self) -> None:
        sql = _sql({"select": {"dimensions": ["Placed Day Again"], "measures": []}})
        assert sql.count("CAST(") == 1, sql
