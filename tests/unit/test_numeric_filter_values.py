# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter value written as text, on a field of numbers, is the number it spells.

BigQuery compares no number with text: ``SUM(amount) < '0'`` was refused with
'No matching signature for operator < for argument types: FLOAT64, STRING',
where every other engine read the text as the number. Text that spells no
number is left as it is, and so is a value on a field of text or of times.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from orionbelt.compiler.filters import _number_of
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.models.types import names_a_number, parse_data_type
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

MODEL_YAML = """
version: "1.0"
dataObjects:
  Sales:
    code: sales
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Units: {code: units, abstractType: int}
      Amount: {code: amount, abstractType: float}
      Code: {code: code, abstractType: string}
      Sold: {code: sold, abstractType: date}
dimensions:
  Units: {dataObject: Sales, column: Units}
  Code: {dataObject: Sales, column: Code}
  Month: {dataObject: Sales, column: Sold, resultType: date, timeGrain: month}
measures:
  Revenue: {columns: [{dataObject: Sales, column: Amount}], aggregation: sum, resultType: float}
  Total:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
    resultType: float
    total: true
  Top Code: {columns: [{dataObject: Sales, column: Code}], aggregation: max, resultType: string}
  As Double: {columns: [{dataObject: Sales, column: Amount}], aggregation: sum, dataType: double}
  As Bigint: {columns: [{dataObject: Sales, column: Amount}], aggregation: sum, dataType: bigint}
  As Integer: {columns: [{dataObject: Sales, column: Amount}], aggregation: sum, dataType: integer}
  As Decimal:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
    dataType: decimal(18, 2)
  As Text: {columns: [{dataObject: Sales, column: Amount}], aggregation: max, dataType: string}
metrics:
  Margin: {expression: '{[Revenue]} / 2'}
  Top Again: {expression: '{[Top Code]}'}
  Double Metric: {expression: '{[Revenue]} / 2', dataType: double}
  Bigint Metric: {expression: '{[Revenue]} * 2', dataType: bigint}
"""


@pytest.fixture(scope="module")
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _condition(model: SemanticModel, dialect: str = "bigquery", **body: object) -> str:
    select = {"dimensions": ["Code"], "measures": ["Revenue"]}
    query = QueryObject.model_validate({"select": select, **body})
    sql = CompilationPipeline().compile(query, model, dialect).sql
    return next(line for line in reversed(sql.splitlines()) if line.startswith(("WHERE", "HAVING")))


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("0", 0),
        (" 5 ", 5),
        ("-12", -12),
        ("+3", 3),
        ("-1.50", Decimal("-1.50")),
        (".5", Decimal(".5")),
        ("7.", Decimal("7")),
        ("1e3", None),  # plain notation only
        ("abc", None),
        ("1.2.3", None),
        ("", None),
        ("NaN", None),
        ("Infinity", None),
        ("9" * 600, None),  # past the 1000 digits a dialect writes as a literal
    ],
)
def test_the_number_a_text_spells(text: str, number: int | Decimal | None) -> None:
    got = _number_of(text)
    assert got == number and type(got) is type(number)


@pytest.mark.parametrize(
    ("body", "condition"),
    [
        ({"having": [{"field": "Revenue", "op": "<", "value": "0"}]}, "< 0"),
        ({"having": [{"field": "Revenue", "op": ">", "value": "1.5"}]}, "> 1.5"),
        ({"having": [{"field": "Margin", "op": ">=", "value": "2"}]}, ">= 2"),
        ({"where": [{"field": "Sales.Amount", "op": ">", "value": "5"}]}, "> 5"),
        # A dimension's resultType defaults to string; its column holds numbers.
        ({"where": [{"field": "Units", "op": "in", "value": ["1", "2"]}]}, "IN (1, 2)"),
        (
            {"where": [{"field": "Units", "op": "between", "value": ["1", "2.5"]}]},
            "BETWEEN 1 AND 2.5",
        ),
    ],
)
def test_text_on_a_field_of_numbers_is_the_number(
    model: SemanticModel, body: dict[str, object], condition: str
) -> None:
    assert _condition(model, **body).endswith(condition)


@pytest.mark.parametrize(
    "field",
    ["As Double", "As Bigint", "As Integer", "As Decimal", "Double Metric", "Bigint Metric"],
)
def test_a_declared_data_type_of_numbers_compares_the_number(
    model: SemanticModel, field: str
) -> None:
    """A ``dataType`` names ``double``, ``bigint``, ``integer`` and ``decimal(p,
    s)``, not the ``float`` and ``int`` of a ``resultType``: a measure or metric
    declaring one compared ``> '1.5'``, which BigQuery refused."""
    having = [{"field": field, "op": ">", "value": "1.5"}]
    assert _condition(model, having=having).endswith("> 1.5")


@pytest.mark.parametrize(
    ("data_type", "number"),
    [
        ("double", True),
        ("bigint", True),
        ("integer", True),
        ("decimal(18, 2)", True),
        ("string", False),
        ("date", False),
        ("boolean", False),
    ],
)
def test_the_data_types_of_numbers(data_type: str, number: bool) -> None:
    assert names_a_number(parse_data_type(data_type)) is number


def test_a_total_beside_a_having_compares_the_number(model: SemanticModel) -> None:
    """The filter is moved past the total's window with its value typed."""
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Code"], "measures": ["Revenue", "Total"]},
            "having": [{"field": "Total", "op": "<", "value": "0"}],
        }
    )
    sql = CompilationPipeline().compile(query, model, "bigquery").sql
    assert sql.rstrip().endswith("`Total` < 0")


@pytest.mark.parametrize(
    ("body", "condition"),
    [
        # Text that spells no number is left as it is.
        ({"where": [{"field": "Sales.Amount", "op": "=", "value": "abc"}]}, "= 'abc'"),
        # A field of text compares text.
        ({"where": [{"field": "Code", "op": "=", "value": "5"}]}, "= '5'"),
        ({"having": [{"field": "Top Code", "op": "=", "value": "5"}]}, "= '5'"),
        ({"having": [{"field": "Top Again", "op": "=", "value": "5"}]}, "= '5'"),
        ({"having": [{"field": "As Text", "op": "=", "value": "5"}]}, "= '5'"),
        # A pattern is a pattern.
        ({"where": [{"field": "Sales.Units", "op": "like", "value": "1%"}]}, "LIKE '1%'"),
    ],
)
def test_other_values_are_left_as_they_are(
    model: SemanticModel, body: dict[str, object], condition: str
) -> None:
    assert _condition(model, **body).endswith(condition)


def test_every_engine_writes_the_number(model: SemanticModel) -> None:
    for dialect in ("duckdb", "postgres", "mysql", "clickhouse", "oracle", "databricks"):
        having = [{"field": "Revenue", "op": "<", "value": "0"}]
        assert _condition(model, dialect, having=having).endswith("< 0"), dialect
