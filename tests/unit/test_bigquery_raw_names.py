# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""On BigQuery a raw-mode field's column is named without the dot.

BigQuery takes no dot in any column's name, a result's alias included:
``SELECT 1 AS `a.b``` is refused ('Invalid field name'). A field
``Sales.Order Number`` is the column ``Sales__Order Number`` there, in the SQL
and in what OBSL returns; every other engine keeps ``Sales.Order Number``.
Each name is one no other field has, and the types the model declares for the
result are found under it.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service.model_store import ModelStore
from orionbelt.service.result_schema import declared_arrow_types, declared_result_schema
from tests.unit.test_federation_planner import model_yaml

MODEL_YAML = """
version: "1.0"
dataObjects:
  Sales:
    code: sales
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Order Number: {code: order_no, abstractType: int}
      Sold On: {code: sold_on, abstractType: date}
      a__b: {code: a_b, abstractType: string}
  Returns:
    code: returns
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Refund: {code: refund, abstractType: float}
  Sales__a:
    code: sales_a
    columns:
      Line ID: {code: id, abstractType: string, primaryKey: true}
      b: {code: b, abstractType: string}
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
    assert "ORDER BY `Sales__Order Number` DESC" in sql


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


def test_each_name_is_its_own() -> None:
    """``Events.a__b`` and ``Events__a.b`` are one name without the dot, and
    BigQuery tells names apart without their case. A name met again takes the
    first suffix no other field's name is."""
    refs = ["Events.a__b", "Events__a.b", "Events.A", "Events.a", "Events.a__b_2"]
    assert DialectRegistry.get("bigquery").raw_field_names(refs) == [
        "Events__a__b",
        "Events__a__b_3",
        "Events__A",
        "Events__a_2",
        "Events__a__b_2",
    ]
    assert DialectRegistry.get("duckdb").raw_field_names(refs) == refs


def test_two_facts_fields_one_name_apart(model: SemanticModel) -> None:
    """Two facts' fields, one name without the dot: two columns of the union.
    BigQuery refused one name twice ('Column name Sales__a__b is ambiguous')."""
    sql = _sql(model, {"select": {"fields": ["Sales.a__b", "Sales__a.b"]}}, "bigquery")
    assert "CAST(NULL AS STRING) AS `Sales__a__b_2`" in sql
    assert "SELECT `Sales__a__b` AS `Sales__a__b`, `Sales__a__b_2` AS `Sales__a__b_2`" in sql


def test_the_declared_types_name_the_fields_as_the_sql_does(model: SemanticModel) -> None:
    """The result's types are declared under the columns' names: a date field
    is found as one, and a ``timestamp_tz`` returned without its zone is read
    as its moment, where the name is the one the SQL gives it."""
    query = QueryObject.model_validate(
        {"select": {"fields": ["Sales.Sold On", "Sales.a__b", "Sales__a.b"]}}
    )
    names = ["Sales__Sold On", "Sales__a__b", "Sales__a__b_2"]
    dotted = ["Sales.Sold On", "Sales.a__b", "Sales__a.b"]
    declared = declared_arrow_types(model, query, dialect="bigquery")
    assert all(name in declared for name in names)
    assert not any(ref in declared for ref in dotted)
    assert declared.days() == frozenset({"Sales__Sold On"})
    assert declared_result_schema(query, model, dialect="bigquery").names == names
    assert declared_result_schema(query, model, dialect="duckdb").names == dotted
    assert declared_result_schema(query, model).names == dotted


def test_a_federated_sort_reads_the_legs_column() -> None:
    """A string field sorted by its leg's rank is joined to the rank by the
    column the leg returns, ``Customers__Region``."""
    store = ModelStore()
    model_id = store.load_model(model_yaml(federated=True)).model_id
    query = {
        "select": {"fields": ["Orders.Amount", "Customers.Region"]},
        "orderBy": [{"field": "Customers.Region"}],
        "limit": 3,
    }
    plan = store.compile_query(model_id, QueryObject.model_validate(query), "bigquery").federation
    assert plan is not None
    assert '"__sorted"."Customers.Region" = "__ranks0"."Customers__Region"' in plan.combine_sql
