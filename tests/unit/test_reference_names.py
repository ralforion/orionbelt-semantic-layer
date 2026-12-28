# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A name holding an opening brace is read the same by every reference scanner.

The tokenizer accepts such a name. A scanner that finds dependencies and does
not would leave a measure unresolved, and its aggregation out of the SQL.
"""

from __future__ import annotations

import random
import re

import duckdb
import pytest

from orionbelt.compiler.expr_parser import tokenize_measure_expression
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.expressions import (
    COMPUTED_PLACEHOLDER,
    QUALIFIED_COLUMN_REF,
    ReferencePattern,
    find_measure_refs,
)
from orionbelt.models.query import QueryObject, QuerySelect
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.parser.validator import SemanticValidator

MODEL = """
version: 1.0
dataObjects:
  Sales:
    code: sales
    columns:
      Net: {code: "Net {in USD}", abstractType: int}
      "raw{cost": {code: cost, abstractType: int}
      Doubled: {expression: "{raw{cost} * 2", abstractType: int}
measures:
  "Net {in USD}": {expression: "{[Sales].[Net]}", aggregation: sum, resultType: int}
  Cost: {expression: "{[Sales].[raw{cost]}", aggregation: sum, resultType: int}
  Doubled Cost: {expression: "{[Sales].[Doubled]}", aggregation: sum, resultType: int}
metrics:
  Twice: {expression: "{[Net {in USD}]} * 2"}
"""


@pytest.mark.parametrize(
    ("measure", "expected"), [("Twice", 14), ("Cost", 30), ("Doubled Cost", 60)]
)
def test_a_name_with_an_opening_brace_keeps_its_aggregation(measure: str, expected: int) -> None:
    raw, source_map = TrackedLoader().load_string(MODEL)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    query = QueryObject(select=QuerySelect(measures=[measure]))
    sql = CompilationPipeline().compile(query, model, "duckdb").sql
    with duckdb.connect() as con:
        con.execute(
            'CREATE TABLE sales AS SELECT * FROM (VALUES (3, 10), (4, 20)) t("Net {in USD}", cost)'
        )
        assert con.execute(sql).fetchall() == [(expected,)]


QUALIFIED = re.compile(r"\{\[([^\]]+)\]\.\[([^\]]+)\]\}")


def _random_texts() -> list[str]:
    rng = random.Random(1)
    parts = ["{", "[", "]", "}", ".", "a", " ", "{[", "]}", "].[", "{a", "{[a].[b]}"]
    return ["".join(rng.choices(parts, k=rng.randint(1, 14))) for _ in range(20_000)]


@pytest.mark.parametrize(
    ("pattern", "plain"),
    [
        (COMPUTED_PLACEHOLDER, re.compile(r"\{(\w[^}]*)\}")),
        (QUALIFIED_COLUMN_REF, QUALIFIED),
    ],
)
def test_stepping_over_failed_openings_finds_the_same(
    pattern: ReferencePattern, plain: re.Pattern[str]
) -> None:
    for text in _random_texts():
        found = [m.span() for m in pattern.finditer(text)]
        assert found == [m.span() for m in plain.finditer(text)], text
        assert pattern.sub(lambda m: f"<{m[1]}>", text) == plain.sub(r"<\1>", text), text


def test_measure_references_are_the_plain_patterns() -> None:
    for text in _random_texts():
        assert find_measure_refs(text) == re.findall(r"\{\[([^\]]+)\]\}", text), text


def test_the_tokenizer_reads_every_reference_the_plain_pattern_does() -> None:
    model = SemanticModel()
    for text in _random_texts():
        refs = [t.value for t in tokenize_measure_expression(text, model) if t.kind == "colref"]
        expected = [f"{m[1].strip()}\0{m[2].strip()}\0" for m in QUALIFIED.finditer(text)]
        assert refs == expected, text


def test_a_brace_in_a_string_hides_no_reference() -> None:
    tokens = tokenize_measure_expression("'{[' || {[T].[c]}", SemanticModel())
    assert [t.kind for t in tokens] == ["string", "op", "colref"]
