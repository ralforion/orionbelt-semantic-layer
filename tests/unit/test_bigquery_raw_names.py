# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""On BigQuery a raw-mode field's column is named without the dot.

BigQuery takes no dot in any column's name, a result's alias included:
``SELECT 1 AS `a.b``` is refused ('Invalid field name'). A field
``Sales.Order Number`` is the column ``Sales__Order Number`` there, in the SQL
and in what OBSL returns; every other engine keeps ``Sales.Order Number``.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service.model_store import ModelStore
from tests.unit.test_federation_planner import model_yaml

MODEL_YAML = """
version: "1.0"
dataObjects:
  Sales:
    code: sales
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Order Number: {code: order_no, abstractType: int}
  Returns:
    code: returns
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Refund: {code: refund, abstractType: float}
"""


@pytest.fixture(scope="module")
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _sql(model: SemanticModel, query: dict, dialect: str) -> str:
    return CompilationPipeline().compile(QueryObject.model_validate(query), model, dialect).sql


def test_one_object(model: SemanticModel) -> None:
    """The default order a limit takes is by the column, under its name."""
    sql = _sql(model, {"select": {"fields": ["Sales.Order Number"]}, "limit": 5}, "bigquery")
    assert "AS `Sales__Order Number`" in sql
    assert "ORDER BY `Sales__Order Number`" in sql
    assert "Sales.Order Number" not in sql


def test_an_order_names_the_field_as_the_query_does(model: SemanticModel) -> None:
    """An ``orderBy`` names the field ``Sales.Order Number`` on every engine."""
    sql = _sql(
        model,
        {
            "select": {"fields": ["Sales.Order Number"]},
            "orderBy": [{"field": "Sales.Order Number", "direction": "desc"}],
        },
        "bigquery",
    )
    assert "ORDER BY `Sales`.`order_no` DESC" in sql


def test_two_facts(model: SemanticModel) -> None:
    """Each fact's part of the union, and the query over it."""
    sql = _sql(model, {"select": {"fields": ["Sales.Order Number", "Returns.Refund"]}}, "bigquery")
    assert "CAST(NULL AS INT64) AS `Sales__Order Number`" in sql
    assert "SELECT `Sales__Order Number` AS `Sales__Order Number`" in sql
    assert "Sales.Order Number" not in sql and "Returns.Refund" not in sql


def test_other_engines_keep_the_reference(model: SemanticModel) -> None:
    sql = _sql(model, {"select": {"fields": ["Sales.Order Number"]}}, "duckdb")
    assert 'AS "Sales.Order Number"' in sql


def test_a_federated_querys_bigquery_legs() -> None:
    """Each leg is BigQuery SQL and names its columns so, its join keys too.
    The combine step reads them by those names, and runs in DuckDB, whose
    columns keep the query's names."""
    store = ModelStore()
    model_id = store.load_model(model_yaml(federated=True)).model_id
    plan = store.compile_query(
        model_id,
        QueryObject.model_validate({"select": {"fields": ["Orders.Amount", "Customers.Region"]}}),
        "bigquery",
    ).federation
    assert plan is not None
    assert [(leg.dialect, [name for name, _ in leg.columns]) for leg in plan.legs] == [
        ("bigquery", ["Orders__Amount", "Orders____fk0"]),
        ("bigquery", ["Customers__Region", "Customers____fk1"]),
    ]
    assert all("Orders.Amount" not in leg.sql for leg in plan.legs)
    assert '"leg_0"."Orders__Amount" AS "Orders.Amount"' in plan.combine_sql
    assert '"leg_1"."Customers__Region" AS "Customers.Region"' in plan.combine_sql
