# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Text a client sends is scanned in time proportional to its length.

Each input repeats an opening that never closes. A pattern that reads to the end
once per opening needs minutes for these sizes, a linear one milliseconds, so the
limit is far from both.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from orionbelt.compiler.expr_parser import tokenize_measure_expression
from orionbelt.models.expressions import (
    expression_without_malformed_refs,
    find_malformed_measure_refs,
    find_measure_refs,
    find_placeholders,
    find_qualified_refs,
)
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import _COMMENT_LINE_RE
from orionbelt.pgwire.catalog import _REWRITES
from orionbelt.pgwire.extended import _is_preexec_safe
from orionbelt.pgwire.router import _RE_COLLATE_ANNOTATION

LIMIT_SECONDS = 3.0
SIZE = 200_000


def _tokenize(text: str) -> object:
    return tokenize_measure_expression(text, SemanticModel())


def _rewrite(text: str) -> object:
    for pattern, replacement in _REWRITES:
        text = pattern.sub(replacement, text)
    return text


@pytest.mark.parametrize(
    ("scan", "prefix", "unit"),
    [
        (_tokenize, "", "{["),
        (_tokenize, "", "{[a].["),
        (find_qualified_refs, "", "{["),
        (find_qualified_refs, "", "{[a].["),
        (find_placeholders, "", "{a"),
        (find_measure_refs, "", "{["),
        (find_malformed_measure_refs, "{[", "a."),
        (find_malformed_measure_refs, "{", "a."),
        (expression_without_malformed_refs, "{[", "a."),
        (lambda text: _COMMENT_LINE_RE.sub("", text), "", "\n"),
        (_is_preexec_safe, "", " "),
        (_is_preexec_safe, "", "\n"),
        (_is_preexec_safe, "", "/* "),
        (_is_preexec_safe, "", "/* a */ "),
        (_is_preexec_safe, "", "-- a\n"),
        (lambda text: _RE_COLLATE_ANNOTATION.sub("", text), "", " "),
        (_rewrite, "", "a"),
        (_rewrite, "", "select "),
    ],
)
@pytest.mark.parametrize("end", ["!", "]!", "}!"])
def test_scan_is_linear(scan: Callable[[str], object], prefix: str, unit: str, end: str) -> None:
    text = prefix + unit * (SIZE // len(unit)) + end
    started = time.perf_counter()
    scan(text)
    assert time.perf_counter() - started < LIMIT_SECONDS


def test_leading_comments_do_not_double_the_time() -> None:
    # Few, because the time used to double with each one.
    started = time.perf_counter()
    assert not _is_preexec_safe("/**/" * 27 + "!")
    assert time.perf_counter() - started < LIMIT_SECONDS


@pytest.mark.parametrize(
    ("sql", "safe"),
    [
        ("/* a */ -- b\n  /**/ SELECT 1", True),
        ("/**/ /* x */ DROP TABLE t", False),
        ("/* a */ EXPLAIN ANALYZE SELECT 1", False),
        ("/* a */ EXPLAIN (VERBOSE, ANALYZE) SELECT 1", False),
        ("/* sales /* filters */ report */ SELECT 1", True),
        ("/* a /* b */ c */ EXPLAIN ANALYZE SELECT 1", False),
        ("/* a /* b */ SELECT 1", False),
        # The comment ends at its own ``*/``, so DROP is the verb.
        ("/* a */ DROP TABLE t /* b */ SELECT 1", False),
    ],
)
def test_verb_after_leading_comments(sql: str, safe: bool) -> None:
    assert _is_preexec_safe(sql) is safe


def test_select_into_keeps_what_precedes_it() -> None:
    rewritten = _rewrite('/* c */ SELECT 1 AS x INTO TEMP TABLE "t" FROM (SELECT 1) s')
    assert rewritten == ('/* c */ CREATE TEMPORARY TABLE "t" AS SELECT  1 AS x  FROM  (SELECT 1) s')
