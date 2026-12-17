# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""BigQuery refuses a literal NULL as an operator's operand.

``1 = NULL`` is an error there ("Operands of = cannot be literal NULL"), where
every other engine answers NULL. A comparison with one is NULL whatever the
other side, so it is written as a typed NULL that still reads the other side
(it may hold the query's only aggregate); arithmetic types its NULL operand and
keeps the other's type. The other dialects keep the literal as it is.
"""

from __future__ import annotations

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.ast.nodes import BinaryOp, ColumnRef, FunctionCall, Literal
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.registry import DialectRegistry


def _render(text: str, dialect: str = "bigquery") -> str:
    return DialectRegistry.get(dialect).compile_expr(
        parse_expression(tokenize_metric_formula(text))
    )


@pytest.mark.parametrize(
    ("text", "sql"),
    [
        ("1 = NULL", "CASE WHEN 1 IS NULL THEN CAST(NULL AS BOOL) END"),
        ("NULL <> 1", "CASE WHEN 1 IS NULL THEN CAST(NULL AS BOOL) END"),
        ("NULL = NULL", "CAST(NULL AS BOOL)"),
        ("1 < NULL", "CASE WHEN 1 IS NULL THEN CAST(NULL AS BOOL) END"),
        ("'abc' LIKE NULL", "CASE WHEN 'abc' IS NULL THEN CAST(NULL AS BOOL) END"),
        ("NULL NOT LIKE 'a%'", "CASE WHEN 'a%' IS NULL THEN CAST(NULL AS BOOL) END"),
        ("NOT NULL", "CAST(NULL AS BOOL)"),
        ("1 + NULL", "1 + CAST(NULL AS INT64)"),
        ("NULL * 1.5", "CAST(NULL AS INT64) * 1.5"),
        ("2 / NULL", "2 / NULLIF(CAST(NULL AS INT64), 0)"),
        ("-NULL", "CAST(NULL AS INT64)"),
        (
            "NOT (1 = NULL OR (1 IS NULL AND NULL IS NULL))",
            "NOT (CASE WHEN 1 IS NULL THEN CAST(NULL AS BOOL) END OR 1 IS NULL AND NULL IS NULL)",
        ),
    ],
)
def test_a_null_operand_is_typed(text: str, sql: str) -> None:
    assert _render(text) == sql


def test_a_compared_aggregate_is_kept() -> None:
    """Folding ``SUM(v) = NULL`` whole dropped a metric's only aggregate, and
    the query returned a row per input row."""
    total = FunctionCall(name="SUM", args=[ColumnRef(name="v", table="t")])
    sql = DialectRegistry.get("bigquery").compile_expr(
        BinaryOp(left=total, op="=", right=Literal(value=None))
    )
    assert sql == "CASE WHEN SUM(`t`.`v`) IS NULL THEN CAST(NULL AS BOOL) END"


@pytest.mark.parametrize("text", ["1 = 2", "1 + 2", "NOT TRUE", "-1"])
def test_an_operator_without_a_null_is_unchanged(text: str) -> None:
    assert "CAST" not in _render(text)


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake"])
def test_other_engines_keep_the_literal(dialect: str) -> None:
    """They answer NULL for a literal NULL operand, so nothing is rewritten."""
    assert _render("1 = NULL", dialect) == "1 = NULL"
    assert _render("NOT NULL", dialect) == "NOT NULL"
