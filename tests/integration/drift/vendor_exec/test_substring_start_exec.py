# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``substring`` with a start computed from data answers alike on every engine.

A negative start counts from the end, -1 being the last character, and
positions before the first character are empty. Measured, a start below 1
answered up to five ways: Postgres did not count from the end at all, BigQuery
started at the first character, MySQL and Dremio gave ``''`` and Oracle NULL.
The engines that differ get a rewrite into a positive start and a length from
0, where they all agree. A start written out is covered by the catalog's
examples (``test_function_exec``); this is the computed path, the rewrite's
CASE, which a written start reaches only in part.

Oracle stores the empty string as NULL, so an empty answer is NULL there.

Gated by the ``docker`` pytest marker::

    uv run pytest -m docker tests/integration/drift/vendor_exec/test_substring_start_exec.py
"""

from __future__ import annotations

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.registry import DialectRegistry

from .conftest import VendorTarget

pytestmark = pytest.mark.docker

#: ``length('ab')`` is 2, so each start below is computed, never written out.
CALLS: list[tuple[str, str | None]] = [
    ("substring('abcdef', length('ab'), 3)", "bcd"),
    ("substring('abcdef', length('ab') + 8, 2)", ""),
    ("substring('abcdef', length('ab') - 4)", "ef"),
    ("substring('abcdef', length('ab') - 5, 2)", "de"),
    ("substring('abcdef', length('ab') - 3, length('ab') + 3)", "f"),
    ("substring('abcdef', length('ab') - 8, 2)", "ab"),
    ("substring('abcdef', length('ab') - 9, 2)", "a"),
    ("substring('abcdef', length('ab') - 12, 2)", ""),
    ("substring('abcdef', length('ab') - 12, 8)", "abcd"),
    ("substring('abcdef', length('ab') - 12)", "abcdef"),
    # A NULL start written out keeps the engine's own call: BigQuery refuses a
    # literal NULL inside the rewrite. (A NULL length written out is refused by
    # Dremio's own SUBSTRING, rewrite or not, so it is not run.)
    ("substring('abcdef', NULL)", None),
    # NULL computed, through the rewrite's CASE.
    ("substring('abcdef', nullif(length('ab'), 2) - 4)", None),
    ("substring('abcdef', length('ab') - 4, nullif(2, 2))", None),
    ("substring('abcdef', length('ab') - 9, nullif(2, 2))", None),
]


def _assert_substring(target: VendorTarget) -> None:
    engine = DialectRegistry.get(target.dialect)
    failures: dict[str, object] = {}
    for call, want in CALLS:
        expected = None if target.dialect == "oracle" and want == "" else want
        sql = engine.compile_expr(parse_expression(tokenize_metric_formula(call)))
        try:
            got = next(iter(target.execute(f"SELECT {sql} AS answer")[0].values()))
        except Exception as exc:  # each call's outcome, not just the first
            got = str(exc).splitlines()[0][:160]
        if got != expected:
            failures[call] = got
    assert not failures, f"{target.name}: {failures}"


@pytest.mark.parametrize(
    "fixture",
    [
        "vendor_duckdb",
        "vendor_postgres",
        "vendor_oracle",
        "vendor_mysql",
        "vendor_clickhouse",
        "vendor_snowflake",
        "vendor_bigquery",
        "vendor_databricks",
        "vendor_dremio",
    ],
)
def test_substring_start(fixture: str, request: pytest.FixtureRequest) -> None:
    _assert_substring(request.getfixturevalue(fixture))
