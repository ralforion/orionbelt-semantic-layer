# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``icontains``, ``istarts_with`` and ``iends_with``: ``contains``,
``starts_with`` and ``ends_with`` ignoring case.

Each takes a plain value, as its case-sensitive twin does, whose ``%`` and ``_``
match themselves, and is written as ``ilike`` is on each engine.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import FilterOperator, QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from tests.conftest import SAMPLE_MODEL_YAML

DIALECTS = (
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "oracle",
    "postgres",
    "snowflake",
)
CASELESS = ("icontains", "istarts_with", "iends_with")


def _model(yaml: str = SAMPLE_MODEL_YAML) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, [e.message for e in result.errors]
    return model


def _where(op: str, value: str, dialect: str, model: SemanticModel | None = None) -> str:
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Customer Country"]},
            "where": [{"field": "Customer Country", "op": op, "value": value}],
        }
    )
    sql = CompilationPipeline().compile(query, model or _model(), dialect).sql
    return next(line for line in sql.splitlines() if line.startswith("WHERE"))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("op", "pattern"),
    [("icontains", "%u\\_s%"), ("istarts_with", "u\\_s%"), ("iends_with", "%u\\_s")],
)
def test_written_as_ilike_with_the_value_escaped(dialect: str, op: str, pattern: str) -> None:
    """The value ``u_s``'s ``_`` matches itself, as in ``contains``."""
    assert _where(op, "u_s", dialect) == _where("ilike", pattern, dialect)


@pytest.mark.parametrize("op", CASELESS)
def test_each_is_an_operator_of_both_schemas(op: str) -> None:
    assert FilterOperator(op).value == op
    root = Path(__file__).resolve().parents[2] / "schema"
    query = json.loads((root / "query-schema.json").read_text())["definitions"]
    obml = json.loads((root / "obml-schema.json").read_text())["definitions"]
    assert op in query["filterOperator"]["enum"]
    assert op in obml["operator"]["enum"]
    assert op in obml["staticFilterOperator"]["enum"]
    assert op in obml["ruleCondition"]["properties"]["op"]["enum"]


def test_a_measure_filter() -> None:
    model = _model(
        SAMPLE_MODEL_YAML.replace(
            "metrics:\n",
            """  US Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: sum
    filters:
      - column: {dataObject: Customers, column: Country}
        operator: icontains
        values: [{dataType: string, valueString: "U_S"}]

metrics:
""",
            1,
        )
    )
    query = QueryObject.model_validate({"select": {"measures": ["US Revenue"]}})
    sql = CompilationPipeline().compile(query, model, "bigquery").sql
    assert "CASE WHEN LOWER(`Customers`.`COUNTRY`) LIKE LOWER('%U\\\\_S%')" in sql


def test_a_static_model_filter() -> None:
    model = _model(
        SAMPLE_MODEL_YAML.replace(
            "metrics:\n",
            """filters:
  - dataObject: Customers
    column: Country
    operator: istarts_with
    value: US

metrics:
""",
            1,
        )
    )
    assert '"Customers"."COUNTRY" ILIKE \'US%\'' in _where("set", "", "postgres", model)


def test_a_filter_context_include() -> None:
    model = _model(
        SAMPLE_MODEL_YAML.replace(
            "metrics:\n",
            """  EU Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: sum
    filterContext: {include: [{field: Customer Country, op: iends_with, value: LAND}]}

metrics:
""",
            1,
        )
    )
    query = QueryObject.model_validate({"select": {"measures": ["EU Revenue"]}})
    sql = CompilationPipeline().compile(query, model, "postgres").sql
    assert '"Customers"."COUNTRY" ILIKE \'%LAND\'' in sql


def test_a_rule_condition() -> None:
    from orionbelt.compiler.rules import RuleCompiler

    model = _model(
        SAMPLE_MODEL_YAML.replace(
            "metrics:\n",
            """rules:
  US Customer:
    type: classification
    condition: {field: Customer Country, op: icontains, value: "us"}

metrics:
""",
            1,
        )
    )
    condition = model.rules["US Customer"].condition
    assert RuleCompiler(model).to_filter(condition).op is FilterOperator.ICONTAINS
