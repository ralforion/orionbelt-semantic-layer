# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""BigQuery refuses a literal NULL as an operator's operand.

``1 = NULL`` is an error there ("Operands of = cannot be literal NULL"), where
every other engine answers NULL. A comparison with one is NULL whatever the
other side, so it is written as a typed NULL; arithmetic types its NULL operand
and keeps the other's type. The other dialects keep the literal as it is.
"""

from __future__ import annotations

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.registry import DialectRegistry


def _render(text: str, dialect: str = "bigquery") -> str:
    return DialectRegistry.get(dialect).compile_expr(
        parse_expression(tokenize_metric_formula(text))
    )


@pytest.mark.parametrize(
    ("text", "sql"),
    [
        ("1 = NULL", "CAST(NULL AS BOOL)"),
        ("NULL <> 1", "CAST(NULL AS BOOL)"),
        ("NULL = NULL", "CAST(NULL AS BOOL)"),
        ("1 < NULL", "CAST(NULL AS BOOL)"),
        ("NOT NULL", "CAST(NULL AS BOOL)"),
        ("1 + NULL", "1 + CAST(NULL AS INT64)"),
        ("NULL * 1.5", "CAST(NULL AS INT64) * 1.5"),
        ("2 / NULL", "2 / NULLIF(CAST(NULL AS INT64), 0)"),
        ("-NULL", "CAST(NULL AS INT64)"),
        (
            "NOT (1 = NULL OR (1 IS NULL AND NULL IS NULL))",
            "NOT (CAST(NULL AS BOOL) OR 1 IS NULL AND NULL IS NULL)",
        ),
    ],
)
def test_a_null_operand_is_typed(text: str, sql: str) -> None:
    assert _render(text) == sql


@pytest.mark.parametrize("text", ["1 = 2", "1 + 2", "NOT TRUE", "-1"])
def test_an_operator_without_a_null_is_unchanged(text: str) -> None:
    assert "CAST" not in _render(text)


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake"])
def test_other_engines_keep_the_literal(dialect: str) -> None:
    """They answer NULL for a literal NULL operand, so nothing is rewritten."""
    assert _render("1 = NULL", dialect) == "1 = NULL"
    assert _render("NOT NULL", dialect) == "NOT NULL"
