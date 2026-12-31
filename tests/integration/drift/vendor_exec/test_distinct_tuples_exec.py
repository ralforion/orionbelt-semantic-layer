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

import re
from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, TYPES, _create, _run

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


#: Values some engine compares by no equality, or as text by another one: JSON,
#: declared as such and as a string, 1.0 and 1.00, 0 and -0. Behind a filter,
#: which keeps every row, the column is an expression.
VALUES_MODEL_YAML = """
version: "1.0"
name: distinct_value_tuples
dataObjects:
  Events:
    code: tuple_events
    schema: '{schema}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Info: {{code: info, abstractType: {kind}}}
      Amount: {{code: amount, abstractType: decimal}}
      Rate: {{code: rate, abstractType: float}}
      Known: {{expression: "coalesce({{Info}}, {{Info}})", abstractType: {kind}}}
      Double: {{expression: "{{Amount}} * 2", abstractType: decimal}}
      Constant: {{expression: "'stable'", abstractType: string}}
      Nothing: {{expression: "NULL", abstractType: string}}
  Returns:
    code: tuple_json_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Refund: {{code: refund, abstractType: int}}
measures:
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: int
"""

FILTERED = """
    filters:
      - column: {dataObject: Events, column: Event ID}
        operator: notequals
        values: [{dataType: string, valueString: zz}]
"""


#: (rows, distinct tuples) of each column with the event's ID.
VALUE_COUNTS = {
    "Info": (3, 2),
    "Known": (3, 2),
    "Amount": (4, 2),
    "Double": (4, 2),
    "Rate": (4, 2),
    "Constant": (4, 2),
    "Nothing": (0, 0),
}


def _value_measures() -> str:
    """A count of each kind over the ID and each column, and the same filtered."""
    measures = ""
    for column in VALUE_COUNTS:
        for aggregation in ("count", "count_distinct"):
            for filters in ("", FILTERED):
                measures += (
                    f"  {column} {aggregation}{' filtered' * bool(filters)}:\n"
                    f"    columns: [{{dataObject: Events, column: Event ID}}, "
                    f"{{dataObject: Events, column: {column}}}]\n"
                    f"    aggregation: {aggregation}\n    resultType: int{filters or chr(10)}"
                )
    return measures


#: A document only Postgres's ``json`` holds: ``jsonb`` refuses the character and the number.
OTHER_JSON = {("postgres", "JSON"): r'{"a": "\u0000", "b": 1e999999}'}

DECIMALS = {"mssql": "DECIMAL", "postgres": "NUMERIC", "bigquery": "NUMERIC"}


def _assert_counts_values(target: VendorTarget, column_type: str, kind: str) -> None:
    decimal = DECIMALS.get(target.dialect, "DECIMAL(10, 2)")
    rows = [
        ("e", '{"a": 1}', "1.0", "0"),
        ("e", '{"a": 1}', "1.00", "-0"),
        ("e", OTHER_JSON.get((target.dialect, column_type), '{"a": 2}'), "1.0", "0"),
        ("f", None, "2", "0"),
    ]
    _create(
        target,
        "tuple_events",
        [("id", 0), ("info", column_type), ("amount", decimal), ("rate", 1)],
        rows,
    )
    if target.dialect == "bigquery":  # it casts no text to JSON
        target.execute(
            f"CREATE OR REPLACE TABLE `{SCHEMAS['bigquery']}`.`tuple_events` AS SELECT * REPLACE"
            f" (PARSE_JSON(info) AS info) FROM `{SCHEMAS['bigquery']}`.`tuple_events`"
        )
    _create(target, "tuple_json_returns", [("id", 0), ("refund", 2)], [("r1", 5)])
    schema = SCHEMAS.get(target.dialect, "")
    yaml = VALUES_MODEL_YAML.format(kind=kind, schema=schema) + _value_measures()
    raw, source_map = TrackedLoader().load_string(yaml)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    names = [name for name in model.measures if name != "Refunds"]
    if target.dialect == "bigquery":  # a CASE of only NULLs is an INT64, which joins no text
        names = [name for name in names if not re.match("Nothing .* filtered", name)]
    expected = {name.lower(): VALUE_COUNTS[name.split()[0]]["distinct" in name] for name in names}
    if target.dialect == "clickhouse":  # 0 and -0 are two values to its DISTINCT
        expected |= {"rate count_distinct": 3, "rate count_distinct filtered": 3}
    for beside in ([], ["Refunds"]):
        query = QueryObject.model_validate({"select": {"measures": [*names, *beside]}})
        (row,) = _run(target, model, query)
        assert {name: int(row[name]) for name in expected} == expected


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
    "mssql",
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
def test_postgres_counts_values(vendor_postgres: VendorTarget, column_type: str, kind: str) -> None:
    _assert_counts_values(vendor_postgres, column_type, kind)


@pytest.mark.parametrize("kind", ["json", "string"])
def test_mysql_counts_values(vendor_mysql: VendorTarget, kind: str) -> None:
    _assert_counts_values(vendor_mysql, "JSON", kind)


@pytest.mark.parametrize("kind", ["json", "string"])
def test_duckdb_counts_values(vendor_duckdb: VendorTarget, kind: str) -> None:
    _assert_counts_values(vendor_duckdb, "JSON", kind)


def test_bigquery_counts_values(vendor_bigquery: VendorTarget) -> None:
    _assert_counts_values(vendor_bigquery, "STRING", "json")


@pytest.mark.parametrize(
    "vendor", ["clickhouse", "mssql", "oracle", "snowflake", "databricks", "dremio"]
)
def test_the_others_count_values(vendor: str, request: pytest.FixtureRequest) -> None:
    """A JSON is a text to these."""
    target: VendorTarget = request.getfixturevalue(f"vendor_{vendor}")
    _assert_counts_values(target, TYPES[target.dialect][0], "string")
