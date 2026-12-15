# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``contains``, ``starts_with``, ``ends_with`` and ``like`` match case on every
engine; ``ilike`` ignores it on every engine.

Each is a ``LIKE``, which matches case on every engine but MySQL: MySQL compares
text by the column's collation, whose default ignores case, so ``contains
'smith'`` found ``Smith`` there alone. The pattern takes ``utf8mb4_bin`` there.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

MODEL_YAML = """
version: "1.0"
dataObjects:
  People:
    code: people
    columns:
      Person ID: {code: id, abstractType: string, primaryKey: true}
      Name: {code: name, abstractType: string}
dimensions:
  Name: {dataObject: People, column: Name}
"""

DIALECTS = (
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "oracle",
    "postgres",
    "snowflake",
)


@pytest.fixture(scope="module")
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _where(model: SemanticModel, dialect: str, op: str, value: str) -> str:
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Name"]}, "where": [{"field": "Name", "op": op, "value": value}]}
    )
    sql = CompilationPipeline().compile(query, model, dialect).sql
    return next(line for line in sql.splitlines() if line.startswith("WHERE"))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("op", "pattern"),
    [
        ("contains", "'%Smith%'"),
        ("notcontains", "'%Smith%'"),
        ("starts_with", "'Smith%'"),
        ("ends_with", "'%Smith'"),
        ("like", "'Smith'"),
    ],
)
def test_a_pattern_matches_case(model: SemanticModel, dialect: str, op: str, pattern: str) -> None:
    """A plain ``LIKE``: no ``ILIKE`` and no ``LOWER``, and on MySQL a pattern
    in a collation that tells case apart."""
    where = _where(model, dialect, op, "Smith")
    assert f"LIKE {pattern}" in where or f"LIKE CONVERT({pattern} USING utf8mb4)" in where, where
    assert "ILIKE" not in where.upper() and "LOWER" not in where.upper(), where
    assert ("COLLATE utf8mb4_bin" in where) is (dialect == "mysql"), where


def test_mysql_negates_the_match(model: SemanticModel) -> None:
    """The pattern is converted to utf8mb4 first: a literal is in the connection's
    character set, and a latin1 or utf8mb3 one takes no utf8mb4 collation."""
    assert _where(model, "mysql", "notcontains", "Smith").endswith(
        "NOT LIKE CONVERT('%Smith%' USING utf8mb4) COLLATE utf8mb4_bin"
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_ilike_ignores_case(model: SemanticModel, dialect: str) -> None:
    """Accents stay apart, as in every other engine's ILIKE: on MySQL the
    lowered pattern takes ``utf8mb4_bin``, whose column's default ignores them."""
    where = _where(model, dialect, "ilike", "%smith%")
    assert "ILIKE" in where.upper() or "LOWER" in where.upper(), where
    assert ("COLLATE utf8mb4_bin" in where) is (dialect == "mysql"), where


def test_an_obsql_like_on_mysql_matches_case(model: SemanticModel) -> None:
    """OBSQL's ``LIKE`` is the same match."""
    from orionbelt.compiler.sql_translator import translate_sql_to_query

    query = translate_sql_to_query('SELECT "Name" FROM model WHERE "Name" LIKE \'Sm%\'', model)
    sql = CompilationPipeline().compile(query, model, "mysql").sql
    assert "LIKE CONVERT('Sm%' USING utf8mb4) COLLATE utf8mb4_bin" in sql


def test_a_regex_on_mysql_matches_case(model: SemanticModel) -> None:
    """MySQL's REGEXP takes the collation's case rule; the 'c' match type
    matches case, as every other engine's regex does."""
    assert _where(model, "mysql", "regex", "^Sm").endswith(
        "(REGEXP_LIKE(`People`.`name`, '^Sm', 'c'))"
    )
    assert _where(model, "mysql", "notregex", "^Sm").endswith(
        "(NOT REGEXP_LIKE(`People`.`name`, '^Sm', 'c'))"
    )


def test_a_regex_on_snowflake_matches_anywhere(model: SemanticModel) -> None:
    """Snowflake's REGEXP_LIKE anchors the pattern at both ends; REGEXP_INSTR
    finds it anywhere in the value, as every other engine's regex does."""
    assert _where(model, "snowflake", "regex", "mith").endswith(
        """(REGEXP_INSTR("People"."name", 'mith') > 0)"""
    )
    assert _where(model, "snowflake", "notregex", "mith").endswith(
        """(REGEXP_INSTR("People"."name", 'mith') = 0)"""
    )
