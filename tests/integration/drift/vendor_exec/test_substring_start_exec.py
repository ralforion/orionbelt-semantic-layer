# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``substring`` with a negative start written out answers alike on every engine.

``substring(x, -k)`` is the last *k* characters, all of them when *k* is longer
than the text, and ``substring(x, -k, n)`` the first *n* of those: ``RIGHT``
and ``LEFT``, which every engine reads the same way (Oracle by
``REGEXP_SUBSTR``). A negative start passed to ``SUBSTRING`` answered up to
five ways: Postgres did not count from the end at all, and past the beginning
the engines gave ``'a'``, ``'ab'``, ``''`` or NULL.

A start computed from data is passed to the engine's own ``SUBSTRING`` as it
is, so each engine answers as its own call does; that is checked here too.
And the text functions count characters: ClickHouse's plain ``substring``,
``lpad`` and ``rpad`` counted bytes, so ``substring('café', -1)`` was half of
the ``é``.

Oracle stores the empty string as NULL, so an empty answer is NULL there.

Gated by the ``docker`` pytest marker::

    uv run pytest -m docker tests/integration/drift/vendor_exec/test_substring_start_exec.py
"""

from __future__ import annotations

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.dialect.base import Dialect
from orionbelt.dialect.registry import DialectRegistry

from .conftest import VendorTarget

pytestmark = pytest.mark.docker

#: Each call and its answer on every engine.
CALLS: list[tuple[str, str | None]] = [
    ("substring('abcdef', -2)", "ef"),
    ("substring('abcdef', -3, 2)", "de"),
    ("substring('abcdef', -4, 5)", "cdef"),
    ("substring('abcdef', -6, 2)", "ab"),
    ("substring('abcdef', -7, 2)", "ab"),
    ("substring('abcdef', -10)", "abcdef"),
    ("substring('abcdef', -10, 8)", "abcdef"),
    ("substring('abcdef', -2, 0)", ""),
    ("substring('', -2)", ""),
    ("substring('abcdef', -4, length('ab'))", "cd"),
    ("substring('abcdef', -4, nullif(2, 2))", None),
    # A line break at the end is a character like any other: Oracle's ``$``
    # matched before it, and ``substring`` dropped it.
    ("substring('abcd\n', -2)", "d\n"),
    ("substring('abcd\n', -2, 1)", "d"),
    ("substring('ab\r\n', -2)", "\r\n"),
    # Characters, not bytes.
    ("substring('café', -1)", "é"),
    ("substring('äbcdé', -2, 1)", "d"),
    ("substring('äbcdé', 1, 1)", "ä"),
    ("substring('äbcdé', 2, 3)", "bcd"),
    ("lpad('é', 3, '*')", "**é"),
    ("rpad('é', 3, '*')", "é**"),
    ("lpad('abcdé', 4, '*')", "abcd"),
]

#: A start computed from data, and the same value written into the engine's
#: own call: the two must agree, whatever the engine answers.
COMPUTED: list[tuple[str, str]] = [
    ("substring('abcdef', length('ab'), 3)", "'abcdef', 2, 3"),
    ("substring('abcdef', length('ab') - 5, 2)", "'abcdef', -3, 2"),
    ("substring('abcdef', length('ab') - 9, 2)", "'abcdef', -7, 2"),
    ("substring('abcdef', position('@', 'abcdef'))", "'abcdef', 0"),
    ("substring('abcdef', position('@', 'abcdef'), 2)", "'abcdef', 0, 2"),
]


#: Calls over a batch of rows, one of them not ASCII: on ClickHouse a string
#: function can take another path when a batch holds more than ASCII, and
#: ``substringUTF8(s, -7, 2)`` gave ``'ab'`` there and ``'a'`` alone.
MIXED: list[tuple[str, dict[str, str]]] = [
    ("substring('MARK', -7, 2)", {"abcdef": "ab", "é": "é"}),
    ("substring('MARK', -3, 2)", {"abcdef": "de", "é": "é"}),
    ("substring('MARK', -1)", {"abcdef": "f", "é": "é"}),
    ("substring('MARK', 2, 3)", {"abcdef": "bcd", "é": ""}),
]


def _mixed_failures(target: VendorTarget, engine: Dialect) -> dict[str, object]:
    dual = " FROM DUAL" if target.dialect == "oracle" else ""
    rows = f"SELECT 'abcdef' AS s{dual} UNION ALL SELECT 'é' AS s{dual}"
    failures: dict[str, object] = {}
    for call, want in MIXED:
        sql = engine.compile_expr(parse_expression(tokenize_metric_formula(call)))
        sql = sql.replace("'MARK'", "t.s")
        got = {
            row[0]: row[1]
            for row in (
                tuple(r.values()) for r in target.execute(f"SELECT t.s, {sql} FROM ({rows}) t")
            )
        }
        expected = {
            k: (None if target.dialect == "oracle" and v == "" else v) for k, v in want.items()
        }
        if got != expected:
            failures[f"{call} over a mixed batch"] = got
    return failures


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
    own = engine._SCALAR_FUNCTION_NAMES.get("substring", "SUBSTRING")
    for call, native in COMPUTED:
        sql = engine.compile_expr(parse_expression(tokenize_metric_formula(call)))
        if target.dialect == "mssql" and native.count(",") == 1:
            native += ", 8000"  # its own call takes a length
        # By position: Oracle hands back the names in upper case.
        ours, theirs = target.execute(f"SELECT {sql} AS ours, {own}({native}) AS own")[0].values()
        if ours != theirs:
            failures[call] = (ours, theirs)
    failures |= _mixed_failures(target, engine)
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
def test_substring_start(fixture: str, request: pytest.FixtureRequest) -> None:
    _assert_substring(request.getfixturevalue(fixture))
