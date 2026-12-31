# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A count over several columns is each dialect's own, in every plan.

The multi-fact plan joined the columns with ``||`` and ``|`` itself, whatever the
dialect did in a single-fact one. MySQL reads ``||`` as OR; BigQuery and
Databricks refuse ``CAST(x AS VARCHAR)``; and ``('a|b', 'c')`` was ``('a', 'b|c')``.
"""

from __future__ import annotations

import re

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

DIALECTS = sorted(DialectRegistry.available())

MODEL_YAML = """
version: "1.0"
dataObjects:
  Orders:
    code: orders
    columns:
      Code: {code: code, abstractType: string}
      Part: {code: part, abstractType: string}
      Placed: {code: placed, abstractType: timestamp}
      Info: {code: info, abstractType: json}
      Day: {expression: "date_trunc('day', {[Placed]})", abstractType: timestamp}
  Returns:
    code: returns
    columns:
      Refund: {code: refund, abstractType: int}
measures:
  Pairs:
    columns: [{dataObject: Orders, column: Code}, {dataObject: Orders, column: Part}]
    aggregation: count_distinct
    resultType: int
  Paired Rows:
    columns: [{dataObject: Orders, column: Code}, {dataObject: Orders, column: Part}]
    aggregation: count
    resultType: int
  Dated:
    columns: [{dataObject: Orders, column: Code}, {dataObject: Orders, column: Day}]
    aggregation: count_distinct
    resultType: int
  Kinds:
    columns: [{dataObject: Orders, column: Placed}, {dataObject: Orders, column: Info}]
    aggregation: count_distinct
    resultType: int
  Some Kinds:
    columns: [{dataObject: Orders, column: Placed}, {dataObject: Orders, column: Info}]
    aggregation: count_distinct
    resultType: int
    filters:
      - column: {dataObject: Orders, column: Code}
        operator: equals
        values: [{dataType: string, valueString: a}]
  Refunds:
    columns: [{dataObject: Returns, column: Refund}]
    aggregation: sum
    resultType: int
"""


@pytest.fixture(scope="module")
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _sql(model: SemanticModel, dialect: str, *measures: str) -> str:
    query = QueryObject.model_validate({"select": {"measures": list(measures)}})
    return CompilationPipeline().compile(query, model, dialect).sql


def _count(sql: str, name: str) -> str:
    """The rendering of the measure *name* in the outer ``SELECT``."""
    line = next(line for line in reversed(sql.splitlines()) if "COUNT" in line and name in line)
    return line[line.index("COUNT") :]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("name", ["Pairs", "Paired Rows"])
def test_both_plans_count_alike(model: SemanticModel, dialect: str, name: str) -> None:
    quoted = DialectRegistry.get(dialect).quote_identifier
    alone = _count(_sql(model, dialect, name), name)
    beside = _count(_sql(model, dialect, name, "Refunds"), name)
    for i, code in enumerate(("code", "part")):
        leg = f"{quoted('composite_01')}.{quoted(f'{name}__f{i}')}"
        beside = beside.replace(leg, f"{quoted('Orders')}.{quoted(code)}")
    assert beside.startswith(alone.split(" AS ")[0])
    end = alone.index(f"AS {quoted(name)}")
    assert beside[:end] == alone[:end]


@pytest.mark.parametrize("dialect", ["bigquery", "dremio"])
def test_a_text_key_tells_the_fields_apart(model: SemanticModel, dialect: str) -> None:
    sql = _sql(model, dialect, "Pairs")
    assert sql.count("'|', '|1')") == 2 and "|| '|0' ||" in sql
    assert ("AS STRING" in sql) == (dialect == "bigquery")


@pytest.mark.parametrize("dialect", ["clickhouse", "databricks", "mysql", "snowflake"])
def test_a_native_count_of_tuples(model: SemanticModel, dialect: str) -> None:
    quoted = DialectRegistry.get(dialect).quote_identifier
    code, part = (f"{quoted('Orders')}.{quoted(c)}" for c in ("code", "part"))
    assert f"COUNT(DISTINCT {code}, {part})" in _sql(model, dialect, "Pairs")


def test_a_row_value(model: SemanticModel) -> None:
    assert 'THEN ROW("Orders"."code", "Orders"."part") END' in _sql(model, "duckdb", "Pairs")


def test_postgres_compares_json_as_jsonb(model: SemanticModel) -> None:
    """``json`` has no equality, and joins no text in a union. A model may call
    such a column a string."""
    info = 'to_jsonb("Orders"."info")'
    assert f'ROW("Orders"."placed", {info})' in _sql(model, "postgres", "Kinds").replace(
        "TO_", "to_"
    ).replace("JSONB(", "jsonb(")
    legs = _sql(model, "postgres", "Kinds", "Refunds").replace("TO_JSONB(", "to_jsonb(")
    assert f'{info} AS "Kinds__f1"' in legs and 'CAST(NULL AS JSONB) AS "Kinds__f1"' in legs


@pytest.mark.parametrize("name", ["Kinds", "Some Kinds"])
def test_bigquery_writes_json_as_text(model: SemanticModel, name: str) -> None:
    """Behind a filter too. A NULL stays one: ``TO_JSON_STRING`` makes it a text,
    and a row of the other fact would count."""
    alone = _sql(model, "bigquery", name)
    assert "TO_JSON_STRING(" in alone
    legs = _sql(model, "bigquery", name, "Refunds")
    assert re.search(
        rf"CASE WHEN .* IS NOT NULL THEN TO_JSON_STRING\(.*\) END AS `{name}__f1`", legs
    )
    assert f"CAST(NULL AS STRING) AS `{name}__f1`" in legs


def test_a_time_keeps_its_clock_behind_the_union(model: SemanticModel) -> None:
    """Oracle writes a time as text by its type, which the union hides: the
    column's declared type goes with it, a computed column's too."""
    assert "YYYY" in _count(_sql(model, "oracle", "Dated", "Refunds"), "Dated")
