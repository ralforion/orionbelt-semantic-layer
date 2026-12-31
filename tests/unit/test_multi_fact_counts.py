# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What the facts of a query project for a counted or listed value (#995)."""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.parser import ReferenceResolver, TrackedLoader

MODEL_YAML = """
version: 1.0
dataObjects:
  F:
    code: f
    columns:
      X: {code: x, abstractType: decimal}
      T: {code: t, abstractType: string}
      P: {code: p, abstractType: float}
      J: {code: j, abstractType: json}
  G: {code: g, columns: {N: {code: n, abstractType: int}}}
  H: {code: h, columns: {M: {code: m, abstractType: int}}}
measures:
  Column: {columns: [{dataObject: F, column: X}], aggregation: count_distinct, resultType: int}
  Value: {expression: "{[F].[X]}", aggregation: count_distinct, resultType: int}
  Text: {expression: "{[F].[T]}", aggregation: count, resultType: int}
  Rounded: {expression: "round({[F].[P]}, 0)", aggregation: listagg, resultType: string}
  Texts: {columns: [{dataObject: F, column: T}], aggregation: listagg, resultType: string}
  Ordered:
    columns: [{dataObject: F, column: X}]
    aggregation: listagg
    resultType: string
    withinGroup: {column: {dataObject: F, column: X}, order: ASC}
  Documents: {columns: [{dataObject: F, column: J}], aggregation: count_distinct, resultType: int}
  Document Rows: {columns: [{dataObject: F, column: J}], aggregation: count, resultType: int}
  Other: {columns: [{dataObject: G, column: N}], aggregation: sum, resultType: int}
  Third: {columns: [{dataObject: H, column: M}], aggregation: sum, resultType: int}
"""


def _sql(dialect: str, *measures: str) -> str:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    query = QueryObject.model_validate({"select": {"measures": list(measures)}})
    return CompilationPipeline().compile(query, model, dialect).sql


@pytest.mark.parametrize("dialect", sorted(DialectRegistry.available()))
@pytest.mark.parametrize(("measure", "column"), [("Column", "x"), ("Value", "x"), ("Text", "t")])
def test_a_counted_value_is_not_cast(dialect: str, measure: str, column: str) -> None:
    """Cast to the type the model declares, or to a whole number for an
    expression, two values were one and a text was refused."""
    name = DialectRegistry.get(dialect).quote_identifier
    legs = _sql(dialect, measure, "Other").partition("\n)")[0]
    assert f"SELECT {name('F')}.{name(column)} AS {name(measure)}" in legs
    # DuckDB and Snowflake match the union's columns by name, and need no NULL.
    assert legs.count(f"NULL AS {name(measure)}") == ("BY NAME" not in legs)


def test_postgres_types_the_first_of_two_nulls_by_the_value() -> None:
    """Two leading bare NULLs are text there, and the model does not know the type."""
    first = _sql("postgres", "Other", "Third", "Value")
    assert first.count('"F"."x"') == 2 and "FALSE" in first.upper()
    for measures in (("Value", "Other", "Third"), ("Other", "Value", "Third")):
        assert "FALSE" not in _sql("postgres", *measures).upper()
    assert "FALSE" not in _sql("mysql", "Other", "Third", "Value").upper()


def test_a_listed_float_expression_keeps_its_digits_on_sql_server() -> None:
    """Outside the union it is a column of no known type, written with 6 digits."""
    legs, _, outer = _sql("mssql", "Rounded", "Other").partition("\n)")
    assert "NVARCHAR(MAX)" in legs and ", 3) AS [Rounded]" in legs
    assert ", 3)" not in outer


def test_postgres_lists_text() -> None:
    """``STRING_AGG`` takes nothing else, and a declared string may be a ``uuid``.
    Numbers a list is ordered by stay numbers: as text, 10 comes before 9."""
    assert 'CAST("F"."t" AS VARCHAR) AS "Texts"' in _sql("postgres", "Texts", "Other")
    assert '"F"."x" AS "Ordered"' in _sql("postgres", "Ordered", "Other")


def test_postgres_counts_distinct_json_as_text() -> None:
    """``json`` has no equality; a plain count needs none."""
    assert 'CAST("F"."j" AS VARCHAR) AS "Documents"' in _sql("postgres", "Documents", "Other")
    assert '"F"."j" AS "Document Rows"' in _sql("postgres", "Document Rows", "Other")
