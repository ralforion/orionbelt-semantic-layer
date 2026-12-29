# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A model whose computed columns expand past what can be built is refused at load.

A computed column is inlined wherever it is named, so a chain in which each
names the one before twice doubles with every column.
"""

from __future__ import annotations

import json
import time

import pytest

from orionbelt.compiler import expr_parser
from orionbelt.compiler.expr_parser import tokenize_measure_expression
from orionbelt.models.errors import SemanticError
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser import validator
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.parser.validator import SemanticValidator


def _model(
    columns: dict[str, str], measures: dict[str, str] | None = None, abstract_type: str = "int"
) -> SemanticModel:
    lines = [
        "version: 1.0",
        "dataObjects:",
        "  T:",
        "    code: T",
        "    columns:",
        "      base: {code: BASE, abstractType: int}",
    ]
    for name, body in columns.items():
        lines.append(
            f"      {json.dumps(name)}: "
            f"{{expression: {json.dumps(body)}, abstractType: {abstract_type}}}"
        )
    if measures:
        lines.append("measures:")
    for name, body in (measures or {}).items():
        lines.append(
            f"  {name}: {{expression: {json.dumps(body)}, aggregation: sum, resultType: int}}"
        )
    raw, source_map = TrackedLoader().load_string("\n".join(lines))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _too_large(model: SemanticModel) -> list[SemanticError]:
    return [e for e in SemanticValidator().validate(model) if e.code == "EXPRESSION_TOO_LARGE"]


def _doubling(count: int, name: str = "c{}", ref: str = "{{{}}}") -> dict[str, str]:
    names = ["base", *(name.format(i) for i in range(count))]
    return {names[i + 1]: f"{ref.format(names[i])} + {ref.format(names[i])}" for i in range(count)}


@pytest.mark.parametrize(
    ("name", "ref"),
    [
        ("c{}", "{{{}}}"),
        ("c{}", "{{[T].[{}]}}"),
        # A bare number reads as a regex quantifier to the reference scanner,
        # and a quote as the start of a literal; the tokenizer inlines both.
        ("{}", "{{{}}}"),
        ("c'{}", "{{[T].[{}]}}"),
    ],
)
def test_a_doubling_chain_is_refused_quickly(name: str, ref: str) -> None:
    model = _model(_doubling(40, name, ref))
    started = time.perf_counter()
    errors = _too_large(model)
    assert time.perf_counter() - started < 3.0
    # The first column past the limit, not each one that reads it.
    assert len(errors) == 1
    assert errors[0].path == f"dataObjects.T.columns.{name.format(14)}.expression"


def test_a_measure_past_the_limit_is_named() -> None:
    model = _model(_doubling(14), {"M": "{[T].[c13]} * {[T].[c13]}"})
    assert [e.path for e in _too_large(model)] == ["measures.M.expression"]


def test_the_compiler_refuses_what_was_never_validated() -> None:
    model = _model(_doubling(40))
    started = time.perf_counter()
    with pytest.raises(ValueError, match="comes to more than"):
        tokenize_measure_expression("{[T].[c39]}", model)
    assert time.perf_counter() - started < 3.0


@pytest.mark.parametrize("body", ["{[T].[c]} + 1", "1 + {[T].[c]}", "1 + 2 + 3 + 4"])
def test_the_compiler_limit_holds_wherever_the_tokens_are(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    model = _model({"c": "{base} + 1"})
    monkeypatch.setattr(expr_parser, "MAX_EXPANDED_TOKENS", 7)
    assert len(tokenize_measure_expression(body, model)) == 7
    monkeypatch.setattr(expr_parser, "MAX_EXPANDED_TOKENS", 6)
    with pytest.raises(ValueError, match="more than 6 tokens"):
        tokenize_measure_expression(body, model)


@pytest.mark.parametrize("abstract_type", ["int", "date"])
def test_the_size_is_the_compilers_own(monkeypatch: pytest.MonkeyPatch, abstract_type: str) -> None:
    columns = {"a": "{base} + 1", "b": "coalesce({a}, {a}, {base})", "c": "{b} - {a}"}
    model = _model(columns, {"M": "{[T].[c]} * {[T].[b]}"}, abstract_type)
    size = len(tokenize_measure_expression("{[T].[c]} * {[T].[b]}", model))
    monkeypatch.setattr(expr_parser, "MAX_EXPANDED_TOKENS", size)
    assert not _too_large(model)
    monkeypatch.setattr(expr_parser, "MAX_EXPANDED_TOKENS", size - 1)
    assert [e.path for e in _too_large(model)] == ["measures.M.expression"]


def test_many_columns_under_the_limit_are_refused_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = _model({f"c{i}": "{base} + 1" for i in range(10)})
    monkeypatch.setattr(validator, "_MAX_MODEL_TOKENS", 30)
    assert not _too_large(model)
    monkeypatch.setattr(validator, "_MAX_MODEL_TOKENS", 29)
    assert [e.path for e in _too_large(model)] == ["dataObjects"]


def test_a_cycle_is_reported_as_a_cycle() -> None:
    model = _model({"a": "{b} + {b}", "b": "{a} + {a}", "c": "{a} + 1"}, {"M": "{[T].[c]}"})
    codes = {e.code for e in SemanticValidator().validate(model)}
    assert "CYCLIC_COMPUTED_COLUMN" in codes
    assert "EXPRESSION_TOO_LARGE" not in codes
