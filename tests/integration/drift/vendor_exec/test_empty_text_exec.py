# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A catalog text function given the empty string answers alike on every engine.

Oracle is the one exception, and a documented one: it stores the empty string
as NULL, so there a function given ``''`` answers as for NULL.

``position('', x)`` was 0 on Dremio and 1 elsewhere. ``split_part`` with an
empty delimiter and ``lpad``/``rpad`` with an empty fill answered four or five
ways, some with an error, so a literal one is refused when the model is
validated (``test_function_catalog.TestLiteralArguments``) and is not run here.

Gated by the ``docker`` pytest marker::

    uv run pytest -m docker tests/integration/drift/vendor_exec/test_empty_text_exec.py
"""

from __future__ import annotations

from typing import Any

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.registry import DialectRegistry

from .conftest import VendorTarget

pytestmark = pytest.mark.docker

#: Each call, its answer, and Oracle's where it differs: there ``''`` is NULL.
CALLS: list[tuple[str, Any, Any]] = [
    ("position('', 'abc')", 1, None),
    ("position('', '')", 1, None),
    ("position('', NULL)", None, None),
    ("starts_with('abc', '')", True, None),
    ("ends_with('abc', '')", True, None),
    ("replace('abc', '', 'x')", "abc", "abc"),
    ("replace('abc', 'b', '')", "ac", "ac"),
    ("split_part('', ',', 1)", "", None),
    ("length('')", 0, None),
    ("concat('a', '')", "a", None),
    ("trim('')", "", None),
    ("upper('')", "", None),
    ("substring('', 1, 2)", "", None),
    ("lpad('', 3, '*')", "***", None),
    ("lpad('abcdef', 4, '*')", "abcd", "abcd"),
    ("coalesce('', 'x')", "", "x"),
    ("nullif('', '')", None, None),
]


def _answer(value: Any) -> Any:
    """A boolean, a number or text as the test compares it, whether the engine
    returns a boolean or 0 and 1, an integer or a decimal."""
    if value is None or isinstance(value, bool | str):
        return value
    return int(value)


def _assert_empty_text(target: VendorTarget) -> None:
    engine = DialectRegistry.get(target.dialect)
    failures: dict[str, Any] = {}
    for call, want, on_oracle in CALLS:
        expected = on_oracle if target.dialect == "oracle" else want
        sql = engine.compile_expr(parse_expression(tokenize_metric_formula(call)))
        try:
            got = _answer(next(iter(target.execute(f"SELECT {sql} AS answer")[0].values())))
        except Exception as exc:  # each call's outcome, not just the first
            got = str(exc).splitlines()[0][:160]
        if got != _answer(expected):
            failures[call] = got
    assert not failures, f"{target.name}: {failures}"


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
def test_empty_text(fixture: str, request: pytest.FixtureRequest) -> None:
    _assert_empty_text(request.getfixturevalue(fixture))
