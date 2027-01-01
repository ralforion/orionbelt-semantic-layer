# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Totals and grain overrides computed apart, on each of the eight engines.

A total or grain override no window over the grouped rows combines - a
standard deviation, a distinct count, a median - is computed again over the
plan's rows in a CTE of its own and joined back: cross joined for a total, on
the grain's dimensions for a grain override, a NULL member to its own group.
Under ``rollup`` every total is, since the grouped rows include the subtotals.
The reference is the exact value over the rows, computed here.
"""

from __future__ import annotations

import statistics
from fractions import Fraction
from typing import Any

import pytest

from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.service.model_store import ModelStore

from .conftest import VendorTarget

pytestmark = pytest.mark.docker

MODEL = """\
version: 1.0
dataObjects:
  Sales:
    code: t
    columns:
      ID: {code: id, abstractType: int}
      Region: {code: region, abstractType: string}
      City: {code: city, abstractType: string}
      Amount: {code: amount, abstractType: int}
      Price: {code: price, abstractType: decimal, sqlPrecision: 10, sqlScale: 2}
dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
  City: {dataObject: Sales, column: City, resultType: string}
measures:
  Revenue Total: {columns: [{dataObject: Sales, column: Amount}], aggregation: sum, total: true}
  SD Total:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: stddev
    resultType: float
    total: true
  Amounts Total:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: count_distinct
    total: true
  Median Total:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: median
    resultType: float
    total: true
  Price Total:
    columns: [{dataObject: Sales, column: Price}]
    aggregation: sum
    dataType: integer
    total: true
  Price Total Places:
    columns: [{dataObject: Sales, column: Price}]
    aggregation: sum
    dataType: "decimal(18, 0)"
    total: true
  SD Region:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: stddev
    resultType: float
    grain: {mode: FIXED, keepOnly: [Region]}
  Amounts Region:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: count_distinct
    grain: {mode: FIXED, keepOnly: [Region]}
metrics:
  Scaled Price: {expression: "{[Price Total]} * 100", dataType: double}
"""

# id, region, city, amount, price: region n spans two cities, NULL is a region
# of its own, and the amount 10 recurs in another group. Each region and city
# sums its prices to 0.40 or 0, which cast to 0 whether an engine rounds or
# truncates; their total, 1.20, casts to 1 either way.
ROWS: list[tuple[int, str | None, str, int, str]] = [
    (1, "n", "a", 10, "0.40"),
    (2, "n", "b", 20, "0.00"),
    (3, "s", "c", 40, "0.40"),
    (4, "n", "b", 60, "0.00"),
    (5, None, "d", 5, "0.40"),
    (6, None, "d", 7, "0.00"),
    (7, "s", "c", 40, "0.00"),
    (8, "s", "c", 10, "0.00"),
]

# int, string, decimal(10, 2)
TYPES = {
    "mssql": ("BIGINT", "VARCHAR(10)", "DECIMAL(10,2)"),
    "postgres": ("BIGINT", "VARCHAR(10)", "NUMERIC(10,2)"),
    "mysql": ("SIGNED", "CHAR", "DECIMAL(10,2)"),
    "snowflake": ("BIGINT", "VARCHAR", "NUMBER(10,2)"),
    "bigquery": ("INT64", "STRING", "NUMERIC"),
    "clickhouse": ("Nullable(Int64)", "Nullable(String)", "Nullable(Decimal(10,2))"),
    "dremio": ("BIGINT", "VARCHAR", "DECIMAL(10,2)"),
    "databricks": ("BIGINT", "STRING", "DECIMAL(10,2)"),
    "duckdb": ("BIGINT", "VARCHAR", "DECIMAL(10,2)"),
    "oracle": ("NUMBER(19)", "VARCHAR2(10)", "NUMBER(10,2)"),
}


def _with_rows(dialect: str, sql: str) -> str:
    """*sql*, a ``WITH`` query, with the rows as a CTE ``t`` ahead of its own."""
    whole, text, money = TYPES[dialect]
    q = DialectRegistry.get(dialect).quote_identifier

    def value(v: object, kind: str) -> str:
        return f"CAST(NULL AS {kind})" if v is None else f"CAST('{v}' AS {kind})"

    rows = " UNION ALL ".join(
        f"SELECT {value(i, whole)} AS {q('id')}, {value(region, text)} AS {q('region')}, "
        f"{value(city, text)} AS {q('city')}, {value(amount, whole)} AS {q('amount')}, "
        f"{value(price, money)} AS {q('price')}"
        for i, region, city, amount, price in ROWS
    )
    assert sql.startswith("WITH ")
    return f"WITH {q('t')} AS ({rows}), {sql[len('WITH ') :]}"


def _run(target: VendorTarget, query: dict[str, Any]) -> list[dict[str, Any]]:
    store = ModelStore()
    model_id = store.load_model(MODEL).model_id
    sql = store.compile_query(model_id, QueryObject.model_validate(query), target.dialect).sql
    rows = target.execute(_with_rows(target.dialect, sql))
    return [{key.lower(): value for key, value in row.items()} for row in rows]


def _stddev(values: list[int]) -> float | None:
    return statistics.stdev(values) if len(values) > 1 else None


def _close(got: Any, want: float | None) -> bool:
    if want is None or got is None:
        return got is want
    return abs(Fraction(str(got)) - Fraction(want)) <= Fraction(1, 10**9) * max(1, abs(want))


def _mismatches(target: VendorTarget) -> list[str]:
    amounts = [r[3] for r in ROWS]
    wrong: list[str] = []
    median = [] if target.dialect == "mssql" else ["Median Total"]  # it has none
    rows = _run(
        target,
        {
            "select": {
                "dimensions": ["Region", "City"],
                "measures": [
                    "Revenue Total",
                    "SD Total",
                    "Amounts Total",
                    *median,
                    "Price Total",
                    "Price Total Places",
                    "Scaled Price",
                ],
            }
        },
    )
    if len(rows) != 4:
        wrong.append(f"totals: {len(rows)} rows for 4")
    for row in rows:
        if int(row["revenue total"]) != sum(amounts):
            wrong.append(f"revenue total {row['revenue total']}")
        if not _close(row["sd total"], _stddev(amounts)):
            wrong.append(f"sd total {row['sd total']}")
        if int(row["amounts total"]) != len(set(amounts)):
            wrong.append(f"amounts total {row['amounts total']}")
        if median and not _close(row["median total"], statistics.median(amounts)):
            wrong.append(f"median total {row['median total']}")
        # Cast once, from 1.20; cast per group first, the window summed zeros.
        for measure in ("price total", "price total places"):
            if Fraction(str(row[measure])) != 1:
                wrong.append(f"{measure} {row[measure]}")
        if not _close(row["scaled price"], 120.0):
            wrong.append(f"scaled price {row['scaled price']}")

    rows = _run(
        target,
        {"select": {"dimensions": ["Region", "City"], "measures": ["SD Region", "Amounts Region"]}},
    )
    for row in rows:
        mine = [r for r in ROWS if r[1] == row["region"]]
        if not _close(row["sd region"], _stddev([r[3] for r in mine])):
            wrong.append(f"sd region {row['region']}: {row['sd region']}")
        if int(row["amounts region"]) != len({r[3] for r in mine}):
            wrong.append(f"amounts region {row['region']}: {row['amounts region']}")

    rows = _run(
        target,
        {
            "select": {"dimensions": ["Region", "City"], "measures": ["Revenue Total", "SD Total"]},
            "grouping": "rollup",
        },
    )
    if len(rows) != 8:
        wrong.append(f"rollup: {len(rows)} rows for 8")
    for row in rows:
        if int(row["revenue total"]) != sum(amounts):
            wrong.append(f"rollup revenue total {row['revenue total']}")
        if not _close(row["sd total"], _stddev(amounts)):
            wrong.append(f"rollup sd total {row['sd total']}")
    return wrong


def _assert_apart(target: VendorTarget) -> None:
    assert _mismatches(target) == [], target.name


def test_duckdb_total_apart(vendor_duckdb: VendorTarget) -> None:
    _assert_apart(vendor_duckdb)


def test_postgres_total_apart(vendor_postgres: VendorTarget) -> None:
    _assert_apart(vendor_postgres)


def test_oracle_total_apart(vendor_oracle: VendorTarget) -> None:
    _assert_apart(vendor_oracle)


def test_mssql_total_apart(vendor_mssql: VendorTarget) -> None:
    _assert_apart(vendor_mssql)


def test_mysql_total_apart(vendor_mysql: VendorTarget) -> None:
    _assert_apart(vendor_mysql)


def test_clickhouse_total_apart(vendor_clickhouse: VendorTarget) -> None:
    _assert_apart(vendor_clickhouse)


def test_snowflake_total_apart(vendor_snowflake: VendorTarget) -> None:
    _assert_apart(vendor_snowflake)


def test_bigquery_total_apart(vendor_bigquery: VendorTarget) -> None:
    _assert_apart(vendor_bigquery)


def test_databricks_total_apart(vendor_databricks: VendorTarget) -> None:
    _assert_apart(vendor_databricks)


def test_dremio_total_apart(vendor_dremio: VendorTarget) -> None:
    _assert_apart(vendor_dremio)
