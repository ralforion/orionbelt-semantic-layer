# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The NULL a fact's leg pads another fact's dimension with has the type of the
value the dimension projects (:func:`dimension_value_type`), not the
``resultType`` it declares, which defaults to ``string``.

A ``VARCHAR`` NULL beside a date column's ``DATE`` was refused by PostgreSQL,
Oracle and BigQuery and made a ``Variant`` on ClickHouse; the live test is
``tests/integration/drift/vendor_exec/test_multi_fact_dimension_pad_exec.py``.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

MODEL_YAML = """
version: "1.0"
dataObjects:
  Customers:
    code: customers
    columns:
      Customer Id: {code: id, abstractType: string, primaryKey: true}
  Orders:
    code: orders
    columns:
      Order Customer: {code: customer_id, abstractType: string}
      Ship Date: {code: ship_date, abstractType: date}
      Shipped At: {code: shipped_at, abstractType: timestamp}
      Code: {code: code, abstractType: int}
      Next Code: {expression: "{Code} + 1", abstractType: int}
      Day Text: {code: day_text, abstractType: string}
      Exact: {code: exact, abstractType: decimal, sqlPrecision: 38, sqlScale: 18}
      Rough: {code: rough, abstractType: decimal}
      Tiny: {code: tiny, abstractType: decimal, sqlPrecision: 3, sqlScale: 5}
      Thousands: {code: thousands, abstractType: decimal, sqlPrecision: 2, sqlScale: -3}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer]
        columnsTo: [Customer Id]
  Returns:
    code: returns
    columns:
      Return Customer: {code: customer_id, abstractType: string}
      Refund: {code: refund, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Return Customer]
        columnsTo: [Customer Id]
dimensions:
  Customer: {dataObject: Customers, column: Customer Id, resultType: string}
  Ship: {dataObject: Orders, column: Ship Date}
  Ship Month: {dataObject: Orders, column: Ship Date, timeGrain: month}
  Ship Label: {dataObject: Orders, column: Ship Date, resultType: string}
  Ship Month Start: {dataObject: Orders, column: Ship Date, resultType: date, timeGrain: month}
  Shipped: {dataObject: Orders, column: Shipped At}
  Code Label: {dataObject: Orders, column: Code, resultType: string}
  Next Label: {dataObject: Orders, column: Next Code, resultType: string}
  Day Written: {dataObject: Orders, column: Day Text, resultType: date}
  Exact Key: {dataObject: Orders, column: Exact}
  Rough Key: {dataObject: Orders, column: Rough, resultType: decimal}
  Tiny Key: {dataObject: Orders, column: Tiny, resultType: decimal}
  Thousands Key: {dataObject: Orders, column: Thousands}
measures:
  Revenue: {columns: [{dataObject: Orders, column: Amount}], aggregation: sum, resultType: float}
  Refunds: {columns: [{dataObject: Returns, column: Refund}], aggregation: sum, resultType: float}
"""


@pytest.fixture(scope="module")
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.mark.parametrize(
    ("dimension", "pad"),
    [
        # a date column whose dimension declares no date: still a date
        ("Ship", "DATE"),
        ("Ship Month", "DATE"),
        ("Ship Label", "DATE"),
        ("Ship Month Start", "DATE"),
        ("Shipped", "TIMESTAMP"),
        # a number declared as text, a column's or an expression's
        ("Code Label", "INTEGER"),
        ("Next Label", "INTEGER"),
        # dates written as text are text
        ("Day Written", "VARCHAR"),
    ],
)
def test_the_pad_has_the_projected_type(model: SemanticModel, dimension: str, pad: str) -> None:
    assert f'CAST(NULL AS {pad}) AS "{dimension}"' in _sql(model, dimension, "postgres")


@pytest.mark.parametrize(
    ("dialect", "pad"),
    [
        ("postgres", 'CAST(NULL AS DECIMAL(38, 18)) AS "Exact Key"'),
        ("databricks", "CAST(NULL AS DECIMAL(38, 18)) AS `Exact Key`"),
        ("bigquery", "CAST(NULL AS BIGNUMERIC) AS `Exact Key`"),
        ("oracle", 'CAST(NULL AS DECIMAL(38, 18)) AS "Exact Key"'),
    ],
)
def test_a_decimal_pad_has_the_width_its_column_declares(
    model: SemanticModel, dialect: str, pad: str
) -> None:
    """Beside a NULL of another width, Databricks cut a ``DECIMAL(38, 18)``
    key's scale to fit 38 digits, and two keys became one group."""
    assert pad in _sql(model, "Exact Key", dialect)


@pytest.mark.parametrize(
    ("dimension", "pad"),
    [
        # NUMERIC(3, 5) holds up to 0.00999; DECIMAL(3, 5) raised a ValueError
        ("Tiny Key", "DECIMAL(5, 5)"),
        # NUMERIC(2, -3) rounds to thousands and holds up to 99000
        ("Thousands Key", "DECIMAL(5, 0)"),
    ],
)
def test_a_width_postgresql_takes_and_others_do_not_is_rebuilt(
    model: SemanticModel, dimension: str, pad: str
) -> None:
    """A scale beyond the precision, or a negative one, by :func:`decimal_width`."""
    assert f'CAST(NULL AS {pad}) AS "{dimension}"' in _sql(model, dimension, "postgres")


def test_a_decimal_of_no_declared_width_pads_with_the_declared_type(
    model: SemanticModel,
) -> None:
    """Its width is not known, and a NULL of a guessed one changes the values."""
    assert 'CAST(NULL AS DECIMAL(38, 10)) AS "Rough Key"' in _sql(model, "Rough Key", "postgres")


def _sql(model: SemanticModel, dimension: str, dialect: str) -> str:
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Customer", dimension], "measures": ["Revenue", "Refunds"]}}
    )
    return CompilationPipeline().compile(query, model, dialect).sql
