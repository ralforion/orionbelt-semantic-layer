# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Every table alias and row limit a query writes goes through the dialect's hooks.

Oracle refuses ``AS`` before a table or subquery alias (ORA-03048) and has no
``LIMIT`` (ORA-03049), so a dialect must be able to spell both its own way:
:meth:`Dialect.alias_relation` and :meth:`Dialect.limit_clauses`. A dialect
that tags what each hook writes compiles a corpus of query shapes; sqlglot
counts the aliased relations and limits in the SQL, and every one must carry
the tag. An alias or a limit written around the hooks is one an override
cannot change.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import sqlglot
from sqlglot import exp

from orionbelt.ast.nodes import ColumnRef, Unnest
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.base import Dialect
from orionbelt.dialect.postgres import PostgresDialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.service.datasource_probe import _select_star

_ALIAS_TAG = "/*alias*/"
_LIMIT_TAG = "/*limit*/"


class _TaggingDialect(PostgresDialect):
    """PostgreSQL, with what the two hooks write tagged, and cubes past 3 sets chunked."""

    _MAX_GROUPING_SETS = 3

    @property
    def name(self) -> str:
        return "tagging"

    def alias_relation(self, relation: str, alias: str) -> str:
        return super().alias_relation(relation, alias) + _ALIAS_TAG

    def limit_clauses(self, limit: int | None, offset: int | None) -> list[str]:
        return [clause + _LIMIT_TAG for clause in super().limit_clauses(limit, offset)]

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        """A one-row stand-in. The spine is each engine's own SQL: PostgreSQL's
        names its ``generate_series`` with ``AS``, which Oracle's spine would not."""
        return f"SELECT {min_date} AS spine_date, {max_date} AS spine_date_prev"


@pytest.fixture
def tagging() -> Iterator[str]:
    DialectRegistry.register(_TaggingDialect)
    try:
        yield "tagging"
    finally:
        DialectRegistry._dialects.pop("tagging", None)


def _aliased_relations(sql: str) -> int:
    """Tables, subqueries and unnests *sql* names with an alias (not CTEs, not VALUES)."""
    tree = sqlglot.parse_one(sql, read="postgres")
    return sum(
        1
        for alias in tree.find_all(exp.TableAlias)
        if not isinstance(alias.parent, exp.CTE | exp.Values)
    )


def _limits(sql: str) -> int:
    tree = sqlglot.parse_one(sql, read="postgres")
    return sum(1 for _ in tree.find_all(exp.Limit, exp.Offset))


def _assert_all_tagged(sql: str) -> None:
    plain = sql.replace(_ALIAS_TAG, "").replace(_LIMIT_TAG, "")
    assert sql.count(_ALIAS_TAG) == _aliased_relations(plain), sql
    assert sql.count(_LIMIT_TAG) == _limits(plain), sql


_CORPUS: dict[str, dict[str, Any]] = {
    "star, joined, sorted, limited and offset": {
        "select": {
            "dimensions": ["Customer Country", "Product Category"],
            "measures": ["Revenue", "Order Count"],
        },
        "orderBy": [{"field": "Revenue", "direction": "desc"}],
        "limit": 10,
        "offset": 5,
    },
    "period over period": {
        "select": {"dimensions": ["Order Date"], "measures": ["Revenue MoM Change"]},
        "limit": 3,
    },
    "cumulative": {
        "select": {
            "dimensions": ["Order Date"],
            "measures": ["Running Revenue", "Rolling 3m Revenue"],
        },
    },
    "total": {"select": {"dimensions": ["Customer Country"], "measures": ["Revenue Share"]}},
    "rollup": {
        "select": {
            "dimensions": ["Customer Country", "Customer Segment"],
            "measures": ["Revenue"],
        },
        "grouping": "rollup",
        "limit": 4,
        "offset": 1,
    },
    "cube in chunks": {
        "select": {
            "dimensions": ["Customer Country", "Product Category"],
            "measures": ["Revenue"],
        },
        "grouping": "cube",
        "orderBy": [{"field": "Revenue", "direction": "desc"}],
        "limit": 5,
        "offset": 2,
    },
    "fill": {"select": {"dimensions": ["Order Date"], "measures": ["Revenue"]}, "fill": True},
}


@pytest.mark.parametrize("shape", list(_CORPUS))
def test_compiled_query_aliases_and_limits_through_the_hooks(
    shape: str, sales_model: SemanticModel, tagging: str
) -> None:
    query = QueryObject.model_validate(_CORPUS[shape])
    sql = CompilationPipeline().compile(query, sales_model, tagging).sql
    assert _ALIAS_TAG in sql
    _assert_all_tagged(sql)


def test_cube_chunks_limit_through_the_hook(sales_model: SemanticModel, tagging: str) -> None:
    query = QueryObject.model_validate(_CORPUS["cube in chunks"])
    sql = CompilationPipeline().compile(query, sales_model, tagging).sql
    assert "UNION ALL" in sql  # chunked: 4 grouping sets, 3 a query
    assert sql.count(_LIMIT_TAG) == 2


def test_federated_leg_wrap_aliases_through_the_hook() -> None:
    dialect = _TaggingDialect()
    sql = dialect.wrap_leg("SELECT 1 AS x", [("y", ColumnRef(name="x"))], "leg")
    assert sql.endswith(f'"leg"{_ALIAS_TAG}')
    _assert_all_tagged(sql)


@pytest.mark.parametrize("outer", [False, True])
def test_unnest_aliases_through_the_hook(outer: bool) -> None:
    """The base's unnest, which every engine without its own form renders."""
    node = Unnest(parent_alias="c", column="labels", alias="l", outer=outer)
    fragment = Dialect.render_unnest(_TaggingDialect(), node)
    assert f'"l"{_ALIAS_TAG}' in fragment


def test_datasource_probe_limits_through_the_hook(sales_model: SemanticModel) -> None:
    sql = _select_star(_TaggingDialect(), sales_model.data_objects["Orders"])
    assert sql.endswith(f"LIMIT 0{_LIMIT_TAG}")


@pytest.mark.parametrize("name", sorted(set(DialectRegistry.available()) - {"oracle", "mssql"}))
def test_defaults_write_as_and_limit_offset(name: str) -> None:
    """Every engine but Oracle and SQL Server keeps ``AS`` and ``LIMIT``/``OFFSET``."""
    dialect = DialectRegistry.get(name)
    assert dialect.alias_relation('"t"', '"a"') == '"t" AS "a"'
    assert dialect.limit_clauses(10, 5) == ["LIMIT 10", "OFFSET 5"]
    assert dialect.limit_clauses(None, 5) == ["OFFSET 5"]
    assert dialect.limit_clauses(None, None) == []


@pytest.mark.parametrize("name", sorted(set(DialectRegistry.available()) - {"oracle", "mssql"}))
def test_defaults_group_by_position_and_keep_a_scalar_subquery(name: str) -> None:
    """Every engine but Oracle and SQL Server groups by position and takes a
    scalar subquery beside aggregates as it is."""
    dialect = DialectRegistry.get(name)
    assert dialect.group_by_keys([(1, '"a"'), (2, "TRUNC(b)")]) == "1, 2"
    assert dialect.ungrouped_value("(SELECT 1)") == "(SELECT 1)"
