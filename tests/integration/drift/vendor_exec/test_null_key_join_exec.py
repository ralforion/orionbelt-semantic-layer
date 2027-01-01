# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A cumulative metric as of a date joins its parts on keys that can be NULL.

==========  ==========  ========  ======
order date  ship date   code      amount
==========  ==========  ========  ======
2026-01-05  2026-01-07  7         1
2026-01-06  *(none)*    *(none)*  2
2026-01-20  2026-01-07  7         4
2026-02-03  2026-02-04  8         8
==========  ==========  ========  ======

As of a date, the query's rows are joined to the metric's value on each key,
and the NULL key finds its own row. Oracle writes that join as equalities with
a stand-in for NULL, chosen by the key's type: the type of the value projected,
not the one the dimension declares. A date dimension that declares no
``resultType`` (it defaults to ``string``) is still a date, with a grain or
without one, and a number declared ``string`` is still a number; the stand-in
for text, ``'0'``, raised ORA-01840 next to the date.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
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
name: null_key_join
dataObjects:
  Orders:
    code: null_key_orders
    schema: '{schema}'
    columns:
      Order Date: {{code: order_date, abstractType: date}}
      Ship Date: {{code: ship_date, abstractType: date}}
      Code: {{code: code, abstractType: int}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Order Day: {{dataObject: Orders, column: Order Date, resultType: date, timeGrain: day}}
  Ship Date: {{dataObject: Orders, column: Ship Date}}
  Ship Month: {{dataObject: Orders, column: Ship Date, timeGrain: month}}
  Code: {{dataObject: Orders, column: Code, resultType: string}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    resultType: float
metrics:
  Running Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Day
"""


def _prepare(target: VendorTarget) -> SemanticModel:
    clickhouse = target.dialect == "clickhouse"
    _create(
        target,
        "null_key_orders",
        [
            ("order_date", 3),
            ("ship_date", "Nullable(Date)" if clickhouse else 3),
            ("code", "Nullable(Int64)" if clickhouse else 2),
            ("amount", 1),
        ],
        [
            ("2026-01-05", "2026-01-07", 7, 1),
            ("2026-01-06", None, None, 2),
            ("2026-01-20", "2026-01-07", 7, 4),
            ("2026-02-03", "2026-02-04", 8, 8),
        ],
    )
    yaml_text = MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _key(value: Any) -> str | None:
    """A key as text: a date as its day, whatever type carries it (a string
    dimension's month is a label on MySQL), a number as its digits."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _by(target: VendorTarget, model: SemanticModel, key: str) -> list[tuple[Any, ...]]:
    """Each value of *key* with its revenue and its running revenue as of the
    end of February, NULL last."""
    query = QueryObject(
        select={"dimensions": [key], "measures": ["Revenue", "Running Revenue"]},
        asOf="2026-02-28",
    )
    rows = [
        (
            _key(row[key.lower()]),
            *(
                None if row[m] is None else Decimal(str(row[m])).quantize(Decimal("0.01"))
                for m in ("revenue", "running revenue")
            ),
        )
        for row in _run(target, model, query)
    ]
    return sorted(rows, key=lambda r: (r[0] is None, r[0]))


def _n(key: str | None, value: int) -> tuple[Any, ...]:
    amount = Decimal(value).quantize(Decimal("0.01"))
    return (key, amount, amount)


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    assert _by(target, model, "Ship Date") == [
        _n("2026-01-07", 5),
        _n("2026-02-04", 8),
        _n(None, 2),
    ], target.name
    assert _by(target, model, "Ship Month") == [
        _n("2026-01-01", 5),
        _n("2026-02-01", 8),
        _n(None, 2),
    ], target.name
    assert _by(target, model, "Code") == [_n("7", 5), _n("8", 8), _n(None, 2)], target.name


def test_duckdb_null_key_join(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_null_key_join(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_null_key_join(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_null_key_join(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_null_key_join(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_null_key_join(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_null_key_join(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_null_key_join(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_null_key_join(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_null_key_join(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
