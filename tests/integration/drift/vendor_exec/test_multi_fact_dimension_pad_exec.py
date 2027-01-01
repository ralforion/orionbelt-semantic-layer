# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A dimension one fact cannot reach is NULL in that fact's part of the query.

=========  ==========  ===================  ========  ==========  ======
customer   ship date   shipped at           code      day text    amount
=========  ==========  ===================  ========  ==========  ======
c1         2020-01-15  2020-01-15 10:00:00  7         2020-01-15  1
c2         *(none)*    *(none)*             *(none)*  *(none)*    2
=========  ==========  ===================  ========  ==========  ======

A return of 5 for c1 has no ship date: the returns cannot reach the orders.

Revenue and refunds by customer and a date of the orders are two parts in one
``UNION ALL``, the returns' part with a NULL for the date. That NULL has to
have a type the engine unites with the date the orders' part projects: the
type of what is projected, not the ``resultType`` the dimension declares,
which defaults to ``string``. A ``VARCHAR`` NULL beside a ``DATE`` was an
error on PostgreSQL, Oracle (ORA-01790) and BigQuery, and ClickHouse made a
``Variant`` of the two, which it does not group by. A number declared
``string`` and text declared ``date`` are the same mismatch the other way.
"""

from __future__ import annotations

import contextlib
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

MODEL_YAML = """
version: "1.0"
name: multi_fact_pad
dataObjects:
  Customers:
    code: pad_customers
    schema: '{schema}'
    columns:
      Customer Id: {{code: id, abstractType: string, primaryKey: true}}
  Orders:
    code: pad_orders
    schema: '{schema}'
    columns:
      Order Customer: {{code: customer_id, abstractType: string}}
      Ship Date: {{code: ship_date, abstractType: date}}
      Shipped At: {{code: shipped_at, abstractType: timestamp}}
      Code: {{code: code, abstractType: int}}
      Next Code: {{expression: "{{Code}} + 1", abstractType: int}}
      Day Text: {{code: day_text, abstractType: string}}
      Exact: {{code: exact, abstractType: decimal, sqlPrecision: 38, sqlScale: 18}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer]
        columnsTo: [Customer Id]
  Returns:
    code: pad_returns
    schema: '{schema}'
    columns:
      Return Customer: {{code: customer_id, abstractType: string}}
      Refund: {{code: refund, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Return Customer]
        columnsTo: [Customer Id]
dimensions:
  Customer: {{dataObject: Customers, column: Customer Id, resultType: string}}
  Ship: {{dataObject: Orders, column: Ship Date}}
  Ship Month: {{dataObject: Orders, column: Ship Date, timeGrain: month}}
  Ship Label: {{dataObject: Orders, column: Ship Date, resultType: string}}
  Ship Month Start: {{dataObject: Orders, column: Ship Date, resultType: date, timeGrain: month}}
  Shipped: {{dataObject: Orders, column: Shipped At}}
  Shipped Month: {{dataObject: Orders, column: Shipped At, timeGrain: month}}
  Code Label: {{dataObject: Orders, column: Code, resultType: string}}
  Next Label: {{dataObject: Orders, column: Next Code, resultType: string}}
  Day Written: {{dataObject: Orders, column: Day Text, resultType: date}}
  Exact Key: {{dataObject: Orders, column: Exact}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    resultType: float
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: float
"""

#: Each dimension, with the day or time it shows for c1's order.
DIMENSIONS = {
    "Ship": "2020-01-15",
    "Ship Month": "2020-01-01",
    "Ship Label": "2020-01-15",
    "Ship Month Start": "2020-01-01",
    "Shipped": "2020-01-15 10:00:00",
    "Shipped Month": "2020-01-01",
    "Code Label": "7",
    "Next Label": "8",
    "Day Written": "2020-01-15",
}


#: A ``DECIMAL(38, 18)`` as each engine spells it.
EXACT = {
    "duckdb": "DECIMAL(38, 18)",
    "mssql": "DECIMAL(38, 18)",
    "postgres": "NUMERIC(38, 18)",
    "mysql": "DECIMAL(38, 18)",
    "clickhouse": "Nullable(Decimal(38, 18))",
    "snowflake": "NUMBER(38, 18)",
    "bigquery": "BIGNUMERIC",
    "databricks": "DECIMAL(38, 18)",
    "dremio": "DECIMAL(38, 18)",
    "oracle": "NUMBER(38, 18)",
}


def _prepare(target: VendorTarget) -> SemanticModel:
    clickhouse = target.dialect == "clickhouse"
    timestamp = {
        "duckdb": "TIMESTAMP",
        "mssql": "DATETIME2",
        "postgres": "TIMESTAMP",
        "mysql": "DATETIME",
        "clickhouse": "Nullable(DateTime)",
        "snowflake": "TIMESTAMP_NTZ",
        "bigquery": "DATETIME",
        "databricks": "TIMESTAMP_NTZ",
        "dremio": "TIMESTAMP",
        "oracle": "TIMESTAMP",
    }[target.dialect]
    _create(target, "pad_customers", [("id", 0)], [("c1",), ("c2",)])
    _create(
        target,
        "pad_orders",
        [
            ("customer_id", 0),
            ("ship_date", "Nullable(Date)" if clickhouse else 3),
            ("shipped_at", timestamp),
            ("code", "Nullable(Int64)" if clickhouse else 2),
            ("day_text", "CHAR(10)" if target.dialect == "mysql" else 0),
            ("exact", EXACT[target.dialect]),
            ("amount", 1),
        ],
        [
            ("c1", "2020-01-15", "2020-01-15 10:00:00", 7, "2020-01-15", "1.00000000001", 1),
            ("c2", None, None, None, None, "1.00000000002", 2),
        ],
    )
    _create(target, "pad_returns", [("customer_id", 0), ("refund", 1)], [("c1", 5)])
    yaml_text = MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _key(value: Any) -> str | None:
    """A day or a time as text, whatever type carries it; midnight as its day.

    A whole number as its digits: Oracle carries a ``NUMBER(19)`` beside a NULL
    of another precision as an unconstrained ``NUMBER``, which its driver
    delivers as a float.
    """
    if value is None:
        return None
    if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        return format(Decimal(str(value)).normalize(), "f")
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else str(value)
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    with contextlib.suppress(InvalidOperation):  # a number carried as text
        return format(Decimal(text).normalize(), "f")
    return text[:10] if text.endswith("00:00:00") else text


def _amount(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(Decimal("0.01"))


def _by(target: VendorTarget, model: SemanticModel, dimension: str) -> list[tuple[Any, ...]]:
    query = QueryObject(
        select={"dimensions": ["Customer", dimension], "measures": ["Revenue", "Refunds"]}
    )
    rows = [
        (
            row["customer"],
            _key(row[dimension.lower()]),
            _amount(row["revenue"]),
            _amount(row["refunds"]),
        )
        for row in _run(target, model, query)
    ]
    return sorted(rows, key=lambda r: (r[0], r[1] is None, r[1] or ""))


def _by_exact_key(target: VendorTarget, model: SemanticModel) -> list[tuple[Any, ...]]:
    """By a ``DECIMAL(38, 18)`` alone: two values one part in 10**11 apart."""
    query = QueryObject(select={"dimensions": ["Exact Key"], "measures": ["Revenue", "Refunds"]})
    rows = [
        (_key(row["exact key"]), _amount(row["revenue"]), _amount(row["refunds"]))
        for row in _run(target, model, query)
    ]
    return sorted(rows, key=lambda r: (r[0] is None, r[0] or ""))


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    one, two, five = (Decimal(v).quantize(Decimal("0.01")) for v in (1, 2, 5))
    failures = {}
    for dimension, shown in DIMENSIONS.items():
        try:
            rows = _by(target, model, dimension)
        except Exception as exc:  # every dimension's outcome, not just the first
            failures[dimension] = str(exc).splitlines()[0][:160]
            continue
        expected = [("c1", shown, one, None), ("c1", None, None, five), ("c2", None, two, None)]
        if rows != expected:
            failures[dimension] = f"{rows} != {expected}"
    # Padded with a NULL of another width, Databricks cut the union's scale
    # to fit 38 digits, and the two keys became one group of 3.
    try:
        rows = _by_exact_key(target, model)
    except Exception as exc:
        failures["Exact Key"] = str(exc).splitlines()[0][:160]
    else:
        expected_exact = [
            ("1.00000000001", one, None),
            ("1.00000000002", two, None),
            (None, None, five),
        ]
        if rows != expected_exact:
            failures["Exact Key"] = f"{rows} != {expected_exact}"
    assert not failures, f"{target.name}: {failures}"


WIDTHS_YAML = """
version: "1.0"
name: multi_fact_pad_widths
dataObjects:
  Customers:
    code: pad_customers
    schema: '{schema}'
    columns:
      Customer Id: {{code: id, abstractType: string, primaryKey: true}}
  Orders:
    code: pad_widths
    schema: '{schema}'
    columns:
      Order Customer: {{code: customer_id, abstractType: string}}
      Tiny: {{code: tiny, abstractType: decimal, sqlPrecision: 3, sqlScale: 5}}
      Thousands: {{code: thousands, abstractType: decimal, sqlPrecision: 2, sqlScale: -3}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer]
        columnsTo: [Customer Id]
  Returns:
    code: pad_returns
    schema: '{schema}'
    columns:
      Return Customer: {{code: customer_id, abstractType: string}}
      Refund: {{code: refund, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Return Customer]
        columnsTo: [Customer Id]
dimensions:
  Tiny Key: {{dataObject: Orders, column: Tiny, resultType: decimal}}
  Thousands Key: {{dataObject: Orders, column: Thousands}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    resultType: float
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: float
"""


def _assert_widths(target: VendorTarget, number: str) -> None:
    """A scale beyond the precision, ``NUMERIC(3, 5)``, and a negative one,
    ``NUMERIC(2, -3)``: PostgreSQL and Oracle take both. The pad of the width
    rebuilt from them (``decimal_width``) is ``DECIMAL(5, 5)`` and
    ``DECIMAL(5, 0)``; ``DECIMAL(3, 5)`` did not compile."""
    _prepare(target)  # the customers and the returns
    _create(
        target,
        "pad_widths",
        [("customer_id", 0), ("tiny", f"{number}(3, 5)"), ("thousands", f"{number}(2, -3)")]
        + [("amount", 1)],
        [("c1", "0.00123", "12000", 1), ("c2", "0.00124", "13000", 2)],
    )
    raw, source_map = TrackedLoader().load_string(
        WIDTHS_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    one, two, five = (Decimal(v).quantize(Decimal("0.01")) for v in (1, 2, 5))
    for key, first, second in (
        ("Tiny Key", "0.00123", "0.00124"),
        ("Thousands Key", "12000", "13000"),
    ):
        query = QueryObject(select={"dimensions": [key], "measures": ["Revenue", "Refunds"]})
        rows = sorted(
            (
                (_key(row[key.lower()]), _amount(row["revenue"]), _amount(row["refunds"]))
                for row in _run(target, model, query)
            ),
            key=lambda r: (r[0] is None, r[0] or ""),
        )
        assert rows == [(first, one, None), (second, two, None), (None, None, five)], key


def test_postgres_multi_fact_dimension_pad_widths(vendor_postgres: VendorTarget) -> None:
    _assert_widths(vendor_postgres, "NUMERIC")


def test_oracle_multi_fact_dimension_pad_widths(vendor_oracle: VendorTarget) -> None:
    _assert_widths(vendor_oracle, "NUMBER")


def test_duckdb_multi_fact_dimension_pad(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_multi_fact_dimension_pad(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_multi_fact_dimension_pad(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_multi_fact_dimension_pad(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_multi_fact_dimension_pad(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_multi_fact_dimension_pad(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_multi_fact_dimension_pad(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_multi_fact_dimension_pad(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_multi_fact_dimension_pad(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_multi_fact_dimension_pad(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
