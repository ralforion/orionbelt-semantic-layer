# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter value written as text, on a field of numbers, filters as the number.

BigQuery compares no number with text, and refused ``SUM(amount) < '0'``
('No matching signature for operator < for argument types: FLOAT64, STRING');
every other engine read the text as the number. Each filter below is run
with its values as text and as numbers, and both keep the same rows.

====  ====  =====  ======
sale  code  units  amount
====  ====  =====  ======
s1    a     1      10.5
s2    a     2      -3
s3    b     3      4
s4    c     4      -8
====  ====  =====  ======
"""

from __future__ import annotations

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
name: numeric_text_values
dataObjects:
  Sales:
    code: numeric_text_sales
    schema: '{schema}'
    columns:
      Sale ID: {{code: id, abstractType: string, primaryKey: true}}
      Code: {{code: code, abstractType: string}}
      Units: {{code: units, abstractType: int}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Code: {{dataObject: Sales, column: Code}}
  Units: {{dataObject: Sales, column: Units}}
measures:
  Revenue:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    resultType: float
  All Sales:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    resultType: float
    total: true
  Declared Double:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    dataType: double
metrics:
  Declared Bigint: {{expression: '{{[Revenue]}} * 2', dataType: bigint}}
"""

#: (filters, with each value as text, as a number, and the codes kept).
CASES: dict[str, tuple[dict[str, Any], dict[str, Any], set[str]]] = {
    "where on a column": (
        {"where": [{"field": "Sales.Amount", "op": ">", "value": "5"}]},
        {"where": [{"field": "Sales.Amount", "op": ">", "value": 5}]},
        {"a"},
    ),
    "where on a dimension, in": (
        {"where": [{"field": "Units", "op": "in", "value": ["1", "3"]}]},
        {"where": [{"field": "Units", "op": "in", "value": [1, 3]}]},
        {"a", "b"},
    ),
    "having on a measure": (
        {"having": [{"field": "Revenue", "op": "<", "value": "0"}]},
        {"having": [{"field": "Revenue", "op": "<", "value": 0}]},
        {"c"},
    ),
    "having between decimals": (
        {"having": [{"field": "Revenue", "op": "between", "value": ["3.5", "7.5"]}]},
        {"having": [{"field": "Revenue", "op": "between", "value": [3.5, 7.5]}]},
        {"a", "b"},
    ),
    "having on a measure declaring dataType: double": (
        {"having": [{"field": "Declared Double", "op": ">", "value": "5"}]},
        {"having": [{"field": "Declared Double", "op": ">", "value": 5}]},
        {"a"},
    ),
    "having on a metric declaring dataType: bigint": (
        {"having": [{"field": "Declared Bigint", "op": "<", "value": "0"}]},
        {"having": [{"field": "Declared Bigint", "op": "<", "value": 0}]},
        {"c"},
    ),
    "having beside a total": (
        {
            "having": [
                {
                    "logic": "or",
                    "filters": [
                        {"field": "Revenue", "op": ">", "value": "5"},
                        {"field": "All Sales", "op": "<", "value": "0"},
                    ],
                }
            ]
        },
        {
            "having": [
                {
                    "logic": "or",
                    "filters": [
                        {"field": "Revenue", "op": ">", "value": 5},
                        {"field": "All Sales", "op": "<", "value": 0},
                    ],
                }
            ]
        },
        {"a"},
    ),
}


def _prepare(target: VendorTarget) -> SemanticModel:
    _create(
        target,
        "numeric_text_sales",
        [("id", 0), ("code", 0), ("units", 2), ("amount", 1)],
        [("s1", "a", 1, 10.5), ("s2", "a", 2, -3), ("s3", "b", 3, 4), ("s4", "c", 4, -8)],
    )
    raw, source_map = TrackedLoader().load_string(
        MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _codes(target: VendorTarget, model: SemanticModel, filters: dict[str, Any]) -> set[str]:
    measures = ["Revenue", "All Sales", "Declared Double", "Declared Bigint"]
    select = {"dimensions": ["Code"], "measures": measures}
    rows = _run(target, model, QueryObject.model_validate({"select": select, **filters}))
    return {row["code"] for row in rows}


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    failures: dict[str, Any] = {}
    for case, (as_text, as_number, kept) in CASES.items():
        got: dict[str, Any] = {}
        for spelled, filters in (("text", as_text), ("number", as_number)):
            try:
                got[spelled] = _codes(target, model, filters)
            except Exception as exc:  # each case's outcome, not just the first
                got[spelled] = str(exc).splitlines()[0][:160]
        if got != {"text": kept, "number": kept}:
            failures[case] = got
    assert not failures, f"{target.name}: {failures}"


def test_duckdb_numeric_text_values(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_numeric_text_values(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_numeric_text_values(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_numeric_text_values(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_numeric_text_values(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_numeric_text_values(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_numeric_text_values(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_numeric_text_values(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_numeric_text_values(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_numeric_text_values(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
