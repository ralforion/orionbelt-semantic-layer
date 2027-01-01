# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Execution matrix for the expression grammar's ``%``, ``||``, ``ILIKE`` and
``IS [NOT] DISTINCT FROM``.

Each is parsed by OBML's own expression parser, rendered for the vendor's
dialect and executed there: ``%`` as the catalog's ``mod`` (BigQuery has no
``%``), ``||`` as its ``concat`` (MySQL reads ``||`` as OR), ``ILIKE`` as the
case-insensitive match query filters use, and ``IS [NOT] DISTINCT FROM``
natively (MySQL as ``<=>``, Oracle as a ``CASE`` over ``=``). A wrong rendering
returns a wrong value here, not an error; the cases wrapped in ``IS NULL`` check
that a rendering binding looser than a comparison (Dremio's ``NOT ILIKE()``,
MySQL's ``NOT (a <=> b)``) keeps its parentheses.

Gated by the ``docker`` pytest marker::

    uv run pytest -m docker tests/integration/drift/vendor_exec/test_expression_operators_exec.py
"""

from __future__ import annotations

from typing import Any

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.ast.nodes import BinaryOp, CaseExpr, ColumnRef, FunctionCall, Literal, RawSQL
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.registry import DialectRegistry

from ._catalog_values import matches as _matches
from .conftest import VendorTarget

pytestmark = pytest.mark.docker

CASES: list[tuple[str, Any]] = [
    ("7 % 3", 1),
    ("-7 % 3", -1),
    ("1 + 7 % 3 * 2", 3),
    ("'a' || 'b' || 'c'", "abc"),
    ("'a' || NULL || 'c'", None),
    ("CASE WHEN 'Done' ILIKE 'do%' THEN 1 ELSE 0 END", 1),
    ("CASE WHEN 'Done' NOT ILIKE 'DO%' THEN 1 ELSE 0 END", 0),
    ("CASE WHEN 'done' ILIKE 'DONE' THEN 1 ELSE 0 END", 1),
    ("CASE WHEN 1 IS DISTINCT FROM 2 THEN 1 ELSE 0 END", 1),
    ("CASE WHEN 1 IS DISTINCT FROM 1 THEN 1 ELSE 0 END", 0),
    ("CASE WHEN 1 IS DISTINCT FROM NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN NULL IS DISTINCT FROM NULL THEN 1 ELSE 0 END", 0),
    ("CASE WHEN 1 IS NOT DISTINCT FROM NULL THEN 1 ELSE 0 END", 0),
    ("CASE WHEN NULL IS NOT DISTINCT FROM NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN (1 > 0) IS DISTINCT FROM (2 > 3) THEN 1 ELSE 0 END", 1),
    ("CASE WHEN ('foo' NOT ILIKE 'FOO') IS NULL THEN 1 ELSE 0 END", 0),
    ("CASE WHEN (1 IS DISTINCT FROM 2) IS NULL THEN 1 ELSE 0 END", 0),
    # Spelled out, the comparison is NULL where one side alone is, and so is NOT of it.
    ("CASE WHEN NOT (1 = NULL OR (1 IS NULL AND NULL IS NULL)) THEN 1 ELSE 0 END", 0),
    ("CASE WHEN (1 = NULL OR (1 IS NULL AND NULL IS NULL)) IS NULL THEN 1 ELSE 0 END", 1),
    # A literal NULL operand: BigQuery refuses one outright, so it is typed there.
    ("CASE WHEN (1 + NULL) IS NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN (NULL < 1) IS NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN (2 / NULL) IS NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN ('abc' LIKE NULL) IS NULL THEN 1 ELSE 0 END", 1),
    ("CASE WHEN (NULL NOT LIKE 'a%') IS NULL THEN 1 ELSE 0 END", 1),
]


def _assert_operators(vendor: VendorTarget) -> None:
    """Execute every case on *vendor* in one round trip."""
    engine = DialectRegistry.get(vendor.dialect)
    projections = [
        f"{engine.compile_expr(parse_expression(tokenize_metric_formula(text)))} AS c{index}"
        for index, (text, _) in enumerate(CASES)
    ]
    sql = "SELECT " + ", ".join(projections)
    values = list(vendor.execute(sql)[0].values())
    mismatches = [
        f"{text} -> {values[index]!r}, expected {expected!r}"
        for index, (text, expected) in enumerate(CASES)
        if not _matches(expected, values[index])
    ]
    assert not mismatches, f"{vendor.name}:\n  " + "\n  ".join(mismatches) + f"\nSQL: {sql}"


def _assert_null_comparison_keeps_the_aggregate(vendor: VendorTarget) -> None:
    """``CASE WHEN SUM(v) = NULL THEN 1 ELSE 0 END`` is one row, 0, over
    three rows and over none: the comparison is NULL, but the aggregate stays.
    BigQuery types the NULL operand, and folding the comparison whole had
    dropped the query's only aggregate (three rows, and none for no rows)."""
    engine = DialectRegistry.get(vendor.dialect)
    q = engine.quote_identifier
    total = FunctionCall(name="SUM", args=[ColumnRef(name="v", table="t")])
    metric = CaseExpr(
        when_clauses=[(BinaryOp(left=total, op="=", right=Literal(value=None)), Literal.number(1))],
        else_clause=Literal.number(0),
    )
    dual = " FROM DUAL" if vendor.dialect == "oracle" else ""
    rows = " UNION ALL ".join(f"SELECT {n} AS {q('v')}{dual}" for n in (1, 2, 3))
    for where in ("", f" WHERE {q('t')}.{q('v')} > 9"):
        sql = f"SELECT {engine.compile_expr(metric)} AS r FROM ({rows}) {q('t')}{where}"
        answers = [list(row.values())[0] for row in vendor.execute(sql)]
        assert [int(a) for a in answers] == [0], f"{vendor.name}: {answers}\nSQL: {sql}"


@pytest.mark.parametrize(
    "fixture",
    [
        "vendor_duckdb",
        "vendor_postgres",
        "vendor_mssql",
        "vendor_oracle",
        "vendor_mysql",
        "vendor_clickhouse",
        "vendor_snowflake",
        "vendor_bigquery",
        "vendor_databricks",
        "vendor_dremio",
    ],
)
def test_a_null_comparison_keeps_the_aggregate(
    fixture: str, request: pytest.FixtureRequest
) -> None:
    _assert_null_comparison_keeps_the_aggregate(request.getfixturevalue(fixture))


def test_duckdb_operators(vendor_duckdb: VendorTarget) -> None:
    _assert_operators(vendor_duckdb)


def test_postgres_operators(vendor_postgres: VendorTarget) -> None:
    _assert_operators(vendor_postgres)


def test_oracle_operators(vendor_oracle: VendorTarget) -> None:
    _assert_operators(vendor_oracle)


def test_mssql_operators(vendor_mssql: VendorTarget) -> None:
    _assert_operators(vendor_mssql)


# Pairs where Oracle's ``DECODE`` converts the second value to the type of the
# first and so disagrees with ``=``, in one order or the other.
ORACLE_MIXED_TYPES = [
    ("TIMESTAMP '2024-01-01 00:00:00.123456'", "DATE '2024-01-01'"),
    ("1", "'01'"),
    ("CAST('a' AS CHAR(3))", "'a'"),
    ("CAST('a' AS CHAR(3))", "CAST('a' AS VARCHAR2(3))"),
]


#: The same for SQL Server, whose ``=`` pads a text with spaces, too.
MSSQL_MIXED_TYPES = [
    ("CAST('2024-01-01 00:00:00.123456' AS DATETIME2)", "CAST('2024-01-01' AS DATE)"),
    ("1", "'01'"),
    ("CAST('a' AS CHAR(3))", "'a'"),
    ("'a '", "'A'"),
]


def _assert_distinct_from_agrees_with_equality(
    vendor: VendorTarget, pairs: list[tuple[str, str]]
) -> None:
    """Two values that are not NULL are distinct exactly where ``=`` says they
    differ, whichever is written first."""
    engine = DialectRegistry.get(vendor.dialect)

    def flag(a: str, op: str, b: str) -> str:
        test = BinaryOp(RawSQL(a), op, RawSQL(b))
        return engine.compile_expr(
            CaseExpr(when_clauses=[(test, Literal.number(1))], else_clause=Literal.number(0))
        )

    orders = [(a, b) for pair in pairs for a, b in (pair, pair[::-1])]
    projections = [
        f"{flag(a, op, b)} AS c{index}_{column}"
        for index, (a, b) in enumerate(orders)
        for column, op in enumerate(("=", "IS NOT DISTINCT FROM", "IS DISTINCT FROM"))
    ]
    row = list(vendor.execute("SELECT " + ", ".join(projections))[0].values())
    mismatches = [
        f"{a} vs {b}: = {equal}, not distinct {same}, distinct {distinct}"
        for (a, b), (equal, same, distinct) in zip(
            orders, zip(row[0::3], row[1::3], row[2::3], strict=True), strict=True
        )
        if not (int(same) == int(equal) and int(distinct) == 1 - int(equal))
    ]
    assert not mismatches, "\n".join(mismatches)


def test_oracle_distinct_from_agrees_with_equality(vendor_oracle: VendorTarget) -> None:
    _assert_distinct_from_agrees_with_equality(vendor_oracle, ORACLE_MIXED_TYPES)


def test_mssql_distinct_from_agrees_with_equality(vendor_mssql: VendorTarget) -> None:
    _assert_distinct_from_agrees_with_equality(vendor_mssql, MSSQL_MIXED_TYPES)


def test_mysql_operators(vendor_mysql: VendorTarget) -> None:
    _assert_operators(vendor_mysql)


def test_clickhouse_operators(vendor_clickhouse: VendorTarget) -> None:
    _assert_operators(vendor_clickhouse)


def test_snowflake_operators(vendor_snowflake: VendorTarget) -> None:
    _assert_operators(vendor_snowflake)


def test_bigquery_operators(vendor_bigquery: VendorTarget) -> None:
    _assert_operators(vendor_bigquery)


def test_databricks_operators(vendor_databricks: VendorTarget) -> None:
    _assert_operators(vendor_databricks)


def test_dremio_operators(vendor_dremio: VendorTarget) -> None:
    _assert_operators(vendor_dremio)
