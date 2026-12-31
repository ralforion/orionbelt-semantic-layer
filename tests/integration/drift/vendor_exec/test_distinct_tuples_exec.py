# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A count over several columns counts tuples, alone and beside another fact.

======  =====  =====  =====================  ==============
order   code   part   placed                 why
======  =====  =====  =====================  ==============
o1      a|b    c      2026-01-05
o2      a      b|c    2026-01-05             joined by ``|`` it is o1
o3      x      yz     2026-01-05
o4      xy     z      2026-01-05             joined by nothing it is o3
o5      a      b      2026-01-05
o6      a      b      2026-01-06             o5 again
o7      a      NULL   2026-01-06             no pair
o8      NULL   NULL   2026-01-06             no pair
======  =====  =====  =====================  ==============

Five distinct pairs, six rows with one. A return beside them, a fact of its own:
its rows stand in the union with NULL in both columns, and count as none.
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
name: distinct_tuples
dataObjects:
  Orders:
    code: tuple_orders
    schema: '{schema}'
    columns:
      Order ID: {{code: id, abstractType: string, primaryKey: true}}
      Code: {{code: code, abstractType: string}}
      Part: {{code: part, abstractType: string}}
      Placed: {{code: placed, abstractType: date}}
      Units: {{code: units, abstractType: int}}
  Returns:
    code: tuple_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Refund: {{code: refund, abstractType: int}}
measures:
  Pairs:
    columns: [{{dataObject: Orders, column: Code}}, {{dataObject: Orders, column: Part}}]
    aggregation: count_distinct
    resultType: int
  Paired Rows:
    columns: [{{dataObject: Orders, column: Code}}, {{dataObject: Orders, column: Part}}]
    aggregation: count
    resultType: int
  Dated Units:
    columns: [{{dataObject: Orders, column: Placed}}, {{dataObject: Orders, column: Units}}]
    aggregation: count_distinct
    resultType: int
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: int
metrics:
  Twice Pairs: {{expression: "{{[Pairs]}} * 2"}}
"""

ORDERS: list[tuple[Any, ...]] = [
    ("o1", "a|b", "c", "2026-01-05", 1),
    ("o2", "a", "b|c", "2026-01-05", 1),
    ("o3", "x", "yz", "2026-01-05", 2),
    ("o4", "xy", "z", "2026-01-05", 2),
    ("o5", "a", "b", "2026-01-05", 2),
    ("o6", "a", "b", "2026-01-06", 2),
    ("o7", "a", None, "2026-01-06", 2),
    ("o8", None, None, "2026-01-06", 1),
]

EXPECTED = {"pairs": 5, "paired rows": 6, "dated units": 4, "twice pairs": 10}


def _prepare(target: VendorTarget) -> SemanticModel:
    _create(
        target,
        "tuple_orders",
        [("id", 0), ("code", 0), ("part", 0), ("placed", 3), ("units", 2)],
        ORDERS,
    )
    _create(target, "tuple_returns", [("id", 0), ("refund", 2)], [("r1", 5), ("r2", 7)])
    raw, source_map = TrackedLoader().load_string(
        MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


#: A column of JSON, declared as such and as a string: Postgres compares no two
#: values of ``json``, and unites none with a text.
JSON_MODEL_YAML = """
version: "1.0"
name: distinct_json_tuples
dataObjects:
  Events:
    code: tuple_events
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Info: {{code: info, abstractType: {kind}}}
  Returns:
    code: tuple_json_returns
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Refund: {{code: refund, abstractType: int}}
measures:
  Kinds:
    columns: [{{dataObject: Events, column: Event ID}}, {{dataObject: Events, column: Info}}]
    aggregation: count_distinct
    resultType: int
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: int
"""


def _assert_counts_json(target: VendorTarget, column_type: str, kind: str) -> None:
    _create(
        target,
        "tuple_events",
        [("id", 0), ("info", column_type)],
        [("e", '{"a": 1}'), ("e", '{"a": 1}'), ("e", '{"a": 2}'), ("f", None)],
    )
    _create(target, "tuple_json_returns", [("id", 0), ("refund", 2)], [("r1", 5)])
    raw, source_map = TrackedLoader().load_string(JSON_MODEL_YAML.format(kind=kind))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    for measures in (["Kinds"], ["Kinds", "Refunds"]):
        query = QueryObject.model_validate({"select": {"measures": measures}})
        (row,) = _run(target, model, query)
        assert int(row["kinds"]) == 2


def _assert_counts_tuples(target: VendorTarget) -> None:
    model = _prepare(target)
    names = ["Pairs", "Paired Rows", "Dated Units", "Twice Pairs"]
    for beside, expected in (([], EXPECTED), (["Refunds"], {**EXPECTED, "refunds": 12})):
        query = QueryObject.model_validate({"select": {"measures": [*names, *beside]}})
        (row,) = _run(target, model, query)
        assert {name: int(value) for name, value in row.items()} == expected


VENDORS = [
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "oracle",
    "snowflake",
    "bigquery",
    "databricks",
    "dremio",
]


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_count_of_several_columns_counts_tuples(
    vendor: str, request: pytest.FixtureRequest
) -> None:
    _assert_counts_tuples(request.getfixturevalue(f"vendor_{vendor}"))


@pytest.mark.parametrize("kind", ["json", "string"])
@pytest.mark.parametrize("column_type", ["JSON", "JSONB"])
def test_postgres_counts_json(vendor_postgres: VendorTarget, column_type: str, kind: str) -> None:
    _assert_counts_json(vendor_postgres, column_type, kind)


@pytest.mark.parametrize("kind", ["json", "string"])
def test_mysql_counts_json(vendor_mysql: VendorTarget, kind: str) -> None:
    _assert_counts_json(vendor_mysql, "JSON", kind)


@pytest.mark.parametrize("kind", ["json", "string"])
def test_duckdb_counts_json(vendor_duckdb: VendorTarget, kind: str) -> None:
    _assert_counts_json(vendor_duckdb, "JSON", kind)
