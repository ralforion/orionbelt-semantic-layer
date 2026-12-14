# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""An integer that crosses a ``UNION ALL`` arrives as the integer it is.

Three queries put a ``BIGINT`` beside a NULL standing in for it: measures of
two facts by an order number only the sales reach, raw rows of fields of both
facts, and a rollup whose measure of the products is counted once per product
(one branch per grouping set). Oracle keeps a ``NUMBER``'s precision through a
union only where every branch is the same ``NUMBER(p, s)``; otherwise the
driver reads a double, and 9007199254740993 (2**53 + 1) arrived as
9007199254740992.0. OBSL casts both sides to one ``NUMBER(p)`` there.

==========  =======  ================  ========  ======
sale        product  order number      region    units
==========  =======  ================  ========  ======
s1          p1       9007199254740993  north     1
s2          p2       9007199254740995  north     2
==========  =======  ================  ========  ======

Products p1 (batch 9007199254740993, stock 100) and p2 (batch
9007199254740995, stock 300); a return of 5 for p1.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, TYPES, _create, _run

pytestmark = pytest.mark.docker

FIRST, SECOND = 9007199254740993, 9007199254740995  # 2**53 + 1 and + 3

MODEL_YAML = """
version: "1.0"
name: union_integer
dataObjects:
  Products:
    code: union_int_products
    schema: '{schema}'
    columns:
      Product ID: {{code: id, abstractType: string, primaryKey: true}}
      Batch: {{code: batch, abstractType: int}}
      Stock: {{code: stock, abstractType: float}}
  Sales:
    code: union_int_sales
    schema: '{schema}'
    columns:
      Sale ID: {{code: id, abstractType: string, primaryKey: true}}
      Product: {{code: product_id, abstractType: string}}
      Order Number: {{code: order_no, abstractType: int}}
      Region: {{code: region, abstractType: string}}
      Units: {{code: units, abstractType: int}}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Product]
        columnsTo: [Product ID]
  Returns:
    code: union_int_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Returned Product: {{code: product_id, abstractType: string}}
      Refund: {{code: refund, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Returned Product]
        columnsTo: [Product ID]
dimensions:
  Order Number: {{dataObject: Sales, column: Order Number}}
  Region: {{dataObject: Sales, column: Region, resultType: string}}
  Batch: {{dataObject: Products, column: Batch}}
measures:
  Sold Units:
    columns: [{{dataObject: Sales, column: Units}}]
    aggregation: sum
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: float
  Total Stock:
    columns: [{{dataObject: Products, column: Stock}}]
    aggregation: sum
    resultType: float
"""


def _prepare(target: VendorTarget) -> SemanticModel:
    bigint = "Nullable(Int64)" if target.dialect == "clickhouse" else TYPES[target.dialect][2]
    _create(
        target,
        "union_int_products",
        [("id", 0), ("batch", bigint), ("stock", 1)],
        [("p1", FIRST, 100), ("p2", SECOND, 300)],
    )
    _create(
        target,
        "union_int_sales",
        [("id", 0), ("product_id", 0), ("order_no", bigint), ("region", 0), ("units", 2)],
        [("s1", "p1", FIRST, "north", 1), ("s2", "p2", SECOND, "north", 2)],
    )
    _create(
        target,
        "union_int_returns",
        [("id", 0), ("product_id", 0), ("refund", 1)],
        [("r1", "p1", 5)],
    )
    raw, source_map = TrackedLoader().load_string(
        MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _integer(value: Any) -> Any:
    """The value as the driver delivers it, a float kept as a float: a double
    cannot hold 2**53 + 1, which is what these queries check."""
    return value if value is None or isinstance(value, float) else int(value)


def _number(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(Decimal("0.01"))


def _rows(target: VendorTarget, model: SemanticModel, query: dict[str, Any]) -> list[dict]:
    return _run(target, model, QueryObject.model_validate(query))


def _by_order(target: VendorTarget, model: SemanticModel) -> list[tuple[Any, ...]]:
    """Measures of the two facts by the order number only the sales reach."""
    query = {"select": {"dimensions": ["Order Number"], "measures": ["Sold Units", "Refunds"]}}
    rows = [
        (_integer(row["order number"]), _number(row["sold units"]), _number(row["refunds"]))
        for row in _rows(target, model, query)
    ]
    return sorted(rows, key=lambda r: (r[0] is None, r[0] or 0))


def _fields(target: VendorTarget, model: SemanticModel) -> list[tuple[Any, ...]]:
    """Raw rows of a field of each fact."""
    query = {"select": {"fields": ["Sales.Order Number", "Returns.Refund"]}}
    rows = [
        (_integer(order), _number(refund))
        for order, refund in (tuple(row.values()) for row in _rows(target, model, query))
    ]
    return sorted(rows, key=lambda r: (r[0] is None, r[0] or 0))


def _rollup_batches(target: VendorTarget, model: SemanticModel) -> list[Any]:
    """The batches of a rollup whose stock is counted once per product, one
    branch per grouping set. ClickHouse may show a rolled-up integer as 0."""
    query = {
        "select": {"dimensions": ["Region", "Batch"], "measures": ["Sold Units", "Total Stock"]},
        "grouping": "rollup",
    }
    rows = _rows(target, model, query)
    stocks = {_number(r["total stock"]) for r in rows}
    assert stocks == {_number(100), _number(300), _number(400)}, f"{target.name}: {rows}"
    return sorted(_integer(r["batch"]) for r in rows if r["batch"] not in (None, 0))


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    five = _number(5)
    expected = {
        "two facts": (
            _by_order,
            [(FIRST, _number(1), None), (SECOND, _number(2), None), (None, None, five)],
        ),
        "raw rows": (_fields, [(FIRST, None), (SECOND, None), (None, five)]),
        "rollup": (_rollup_batches, [FIRST, SECOND]),
    }
    if target.dialect == "bigquery":
        # BigQuery refuses raw rows of fields of two facts on its own: the
        # union names its column after the field, and a name with a dot is no
        # column name there ('Invalid field name "Sales.Order Number"').
        del expected["raw rows"]
    failures = {
        case: got for case, (run, want) in expected.items() if (got := run(target, model)) != want
    }
    assert not failures, f"{target.name}: {failures}"


WIDTHS_YAML = """
version: "1.0"
name: union_integer_widths
dataObjects:
  Products:
    code: union_wide_products
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Batch: {code: batch, abstractType: int}
      Stock: {code: stock, abstractType: float}
  Sales:
    code: union_wide_sales
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Product: {code: product_id, abstractType: string}
      Thousands: {code: thousands, abstractType: int, sqlPrecision: 2, sqlScale: -3}
      Units: {code: units, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Product]
        columnsTo: [Product ID]
  Returns:
    code: union_wide_returns
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Returned Product: {code: product_id, abstractType: string}
      Refund: {code: refund, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Returned Product]
        columnsTo: [Product ID]
dimensions:
  Thousands: {dataObject: Sales, column: Thousands}
  Batch: {dataObject: Products, column: Batch}
measures:
  Sold Units: {columns: [{dataObject: Sales, column: Units}], aggregation: sum}
  Refunds:
    columns: [{dataObject: Returns, column: Refund}]
    aggregation: sum
    resultType: float
  Total Stock:
    columns: [{dataObject: Products, column: Stock}]
    aggregation: sum
    resultType: float
"""

WIDE = 100000000000000000001  # 21 digits: more than NUMBER(19) holds


def test_oracle_union_integer_widths(vendor_oracle: VendorTarget) -> None:
    """A width the cast must take from the column as stored, and a query with
    no union, which needs no cast at all.

    ``NUMBER(2, -3)`` holds 12000: five integer digits, which ``NUMBER(2)``
    refused (ORA-01438). A ``NUMBER(30)`` that declares no ``sqlPrecision``,
    grouped where each product's stock counts once but nothing is unioned,
    keeps its 21 digits: a cast to ``NUMBER(19)`` there refused them.
    """
    target = vendor_oracle
    _create(
        target,
        "union_wide_products",
        [("id", 0), ("batch", "NUMBER(30)"), ("stock", 1)],
        [("p1", WIDE, 100)],
    )
    _create(
        target,
        "union_wide_sales",
        [("id", 0), ("product_id", 0), ("thousands", "NUMBER(2, -3)"), ("units", 2)],
        [("s1", "p1", 12000, 1), ("s2", "p1", 13000, 2)],
    )
    _create(
        target,
        "union_wide_returns",
        [("id", 0), ("product_id", 0), ("refund", 1)],
        [("r1", "p1", 5)],
    )
    raw, source_map = TrackedLoader().load_string(WIDTHS_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    failures = {}
    try:
        rows = _rows(
            target,
            model,
            {"select": {"dimensions": ["Thousands"], "measures": ["Sold Units", "Refunds"]}},
        )
        got = sorted((_integer(r["thousands"]) for r in rows), key=lambda v: (v is None, v or 0))
        if got != [12000, 13000, None]:
            failures["negative scale"] = got
    except Exception as exc:  # each case's outcome, not just the first
        failures["negative scale"] = str(exc).splitlines()[0][:120]
    try:
        rows = _rows(
            target,
            model,
            {"select": {"dimensions": ["Batch"], "measures": ["Sold Units", "Total Stock"]}},
        )
        got = [(_integer(r["batch"]), _number(r["total stock"])) for r in rows]
        if got != [(WIDE, _number(100))]:
            failures["no union"] = got
    except Exception as exc:
        failures["no union"] = str(exc).splitlines()[0][:120]
    assert not failures, failures


def test_duckdb_union_integer(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_union_integer(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_union_integer(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mysql_union_integer(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_union_integer(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_union_integer(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_union_integer(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_union_integer(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_union_integer(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
