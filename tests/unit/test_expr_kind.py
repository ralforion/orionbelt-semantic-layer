# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The abstract type an expression shows, and what a union does with it."""

from __future__ import annotations

from collections.abc import Iterable

import pytest

from orionbelt.ast.nodes import ColumnRef, Expr
from orionbelt.compiler.expr_kind import expression_kind
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.parser import ReferenceResolver, TrackedLoader

KINDS = {"N": "int", "X": "decimal", "T": "string", "D": "date", "U": None}


def _parse(formula: str) -> Expr:
    """*formula* over columns ``{[N]}`` and so on, each of its type above."""

    def typed(node: Expr) -> Expr | None:
        if not isinstance(node, ColumnRef):
            return None
        return ColumnRef(name=node.name, abstract_type=KINDS[node.name.strip("[]")[-1]])

    return map_nodes(parse_expression(tokenize_metric_formula(formula)), typed)


@pytest.mark.parametrize(
    ("formula", "kind"),
    [
        ("{[X]}", "decimal"),
        ("{[N]} * 2", "decimal"),
        ("{[U]} + 1", "decimal"),
        ("{[D]} - {[D]}", None),
        ("{[D]} - 1", None),
        ("{[T]} || 'x'", "string"),
        ("upper({[T]})", "string"),
        ("length({[T]})", "int"),
        ("round({[X]}, 1)", "float"),
        ("coalesce(NULL, {[D]})", "date"),
        ("nullif({[U]}, 1)", None),
        ("cast({[T]}, 'bigint')", "int"),
        ("cast({[T]}, 'decimal(18, 2)')", "decimal"),
        ("CASE WHEN {[N]} > 1 THEN NULL ELSE {[T]} END", "string"),
        ("{[N]} > 1", "boolean"),
        ("{[T]} IS NULL", "boolean"),
        ("own({[T]})", None),
    ],
)
def test_the_type_an_expression_shows(formula: str, kind: str | None) -> None:
    assert expression_kind(_parse(formula)) == kind


MODEL_YAML = """
version: 1.0
dataObjects:
  F:
    code: f
    columns:
      X: {code: x, abstractType: decimal}
      T: {code: t, abstractType: string}
  G: {code: g, columns: {N: {code: n, abstractType: int}}}
measures:
  Column: {columns: [{dataObject: F, column: X}], aggregation: count_distinct, resultType: int}
  Value: {expression: "{[F].[X]}", aggregation: count_distinct, resultType: int}
  Text: {expression: "{[F].[T]}", aggregation: count, resultType: int}
  Other: {columns: [{dataObject: G, column: N}], aggregation: sum, resultType: int}
"""


def _legs(measure: str, dialect: str) -> Iterable[str]:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    query = QueryObject.model_validate({"select": {"measures": [measure, "Other"]}})
    sql = CompilationPipeline().compile(query, model, dialect).sql
    alias = DialectRegistry.get(dialect).quote_identifier(measure)
    for line in sql.partition("\n)")[0].splitlines():
        if f" AS {alias}" in line:
            yield line.partition(f" AS {alias}")[0].removeprefix("SELECT ").split(", ")[-1]


@pytest.mark.parametrize("dialect", sorted(DialectRegistry.available()))
@pytest.mark.parametrize(("measure", "column"), [("Column", "x"), ("Value", "x"), ("Text", "t")])
def test_a_counted_value_is_not_cast(dialect: str, measure: str, column: str) -> None:
    """Cast to the type the model declares, or to a whole number for an
    expression, two values were one and a text was refused (#995)."""
    name = DialectRegistry.get(dialect).quote_identifier
    own, *pads = _legs(measure, dialect)
    assert own == f"{name('F')}.{name(column)}"
    if dialect == "postgres":  # two leading bare NULLs are text there
        assert pads and all(" AS " in pad or pad.endswith(")") for pad in pads)
    else:
        assert pads in ([], ["NULL"])
