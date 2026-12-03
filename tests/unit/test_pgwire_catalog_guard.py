# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The pgwire catalog connection runs the catalog and OBSL objects, nothing else."""

from __future__ import annotations

import asyncio
import struct

import pytest

from orionbelt.pgwire.catalog_guard import catalog_rejection, qualify_bare_names
from orionbelt.pgwire.router import SemanticRouter
from tests.unit.test_pgwire_router import (
    _make_manager_with_model,
    _make_manager_with_two_models,
    _parse_frames,
)

MODELS = {"commerce"}

#: Probes BI clients send (recorded from the pgwire suites) and OBSL browsing.
ACCEPTED = [
    "SELECT oid, nspname\nFROM pg_namespace\n\nORDER BY oid",
    "SELECT n.nspname, c.relname, c.relkind FROM pg_catalog.pg_class c "
    "LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p')",
    "SELECT pg_namespace.oid, tablename, indexname\nFROM pg_indexes\n"
    "JOIN pg_namespace ON (schemaname=nspname)\n\nORDER BY pg_namespace.oid",
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_schema = 'commerce' AND table_name = 'model' ORDER BY ordinal_position",
    "SELECT version(), (SELECT COUNT(*) FROM pg_settings WHERE name LIKE 'rds%')",
    "SELECT to_regclass('duckdb_secrets')",
    "SELECT 'hello'::text AS value",
    "SELECT * FROM pg_get_keywords()",
    "WITH s AS (SELECT nspname FROM pg_namespace) SELECT * FROM s",
    "SELECT * FROM commerce.model WHERE 1=0",
    'SELECT * FROM "orionbelt"."commerce"."dimensions"',
    "SELECT * FROM commerce._measures_metadata",
    "SELECT name FROM metrics",
    "WITH c AS (SELECT nspname FROM pg_namespace) SELECT x.nspname FROM c AS x",
    "WITH a AS (SELECT nspname FROM pg_namespace), b AS (SELECT * FROM a) SELECT * FROM b",
    "SELECT nspname FROM pg_namespace "
    "UNION ALL SELECT schema_name FROM information_schema.schemata",
    'CREATE TEMP TABLE "#probe" (a INTEGER)',
    'INSERT INTO "#probe" VALUES (1)',
    'SELECT a FROM "#probe"',
    'DROP TABLE "#probe"',
]

REJECTED = [
    # Review findings (allowlist bypasses): a LATERAL table function is a
    # source of its own node type, and CTE names must be resolved by scope.
    "SELECT * FROM pg_namespace, LATERAL duckdb_settings()",
    "SELECT * FROM pg_namespace CROSS JOIN LATERAL query_table('secret')",
    "SELECT * FROM query('SELECT * FROM secret')",
    "SELECT * FROM read_csv('/etc/passwd')",
    "WITH unused AS (WITH sqlite_master AS (SELECT 1) SELECT 1) SELECT * FROM sqlite_master",
    'INSERT INTO "#probe" SELECT * FROM sqlite_master',
    "WITH sqlite_master AS (SELECT 1) "
    "SELECT s.type FROM main.sqlite_master AS s CROSS JOIN pg_namespace LIMIT 1",
    "WITH sqlite_master AS (SELECT 1) SELECT * FROM sqlite_master AS s, main.sqlite_master",
    "SELECT * FROM commerce.not_an_obsl_object",
    "SELECT * FROM warehouse.sales",
    "SELECT * FROM sales",
    "SELECT * FROM other_db.pg_catalog.pg_class",
    "SELECT 1; SELECT 2",
    'SELECT 1; DROP TABLE "#probe"',
    "DELETE FROM pg_namespace",
    "UPDATE pg_settings SET setting = 'x'",
    "CREATE TABLE kept (a INTEGER)",
    "CREATE VIEW v AS SELECT 1",
    "DROP TABLE commerce.model",
    'DROP TABLE "#probe", commerce.model',
    'INSERT INTO commerce.model SELECT * FROM "#probe"',
    "SELECT * FROM some_table_function()",
    "SET search_path = x; SELECT 1",
    "this is not sql",
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_catalog_and_obsl_queries_are_accepted(sql: str) -> None:
    assert catalog_rejection(sql, MODELS) is None


@pytest.mark.parametrize("sql", REJECTED)
def test_everything_else_is_rejected(sql: str) -> None:
    assert catalog_rejection(sql, MODELS) is not None


def test_obsl_objects_of_an_unloaded_model_are_rejected() -> None:
    assert catalog_rejection("SELECT * FROM retired.model", MODELS) is not None


def test_a_perspective_table_of_a_model_schema_is_accepted() -> None:
    perspectives = {"commerce": {"finance"}}

    assert (
        catalog_rejection("SELECT * FROM commerce.finance WHERE 1=0", MODELS, perspectives) is None
    )
    assert catalog_rejection("SELECT * FROM commerce.finance WHERE 1=0", MODELS) is not None
    assert catalog_rejection("SELECT * FROM commerce.clients", MODELS, perspectives) is not None


@pytest.mark.parametrize(
    ("sql", "qualified"),
    [
        ("SELECT * FROM model LIMIT 0", 'SELECT * FROM "commerce".model LIMIT 0'),
        (
            "SELECT * FROM finance AS f WHERE 1 = 0",
            'SELECT * FROM "commerce".finance AS f WHERE 1 = 0',
        ),
        (
            "SELECT name FROM (SELECT * FROM measures) AS m",
            'SELECT name FROM (SELECT * FROM "commerce".measures) AS m',
        ),
    ],
)
def test_a_bare_obsl_object_is_read_in_the_connections_schema(sql: str, qualified: str) -> None:
    assert qualify_bare_names(sql, "commerce", {"finance"}) == qualified


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM commerce.model LIMIT 0",
        "SELECT * FROM clients LIMIT 0",  # no perspective of this schema
        "SELECT relname FROM pg_class",
        "WITH model AS (SELECT 1 AS x) SELECT * FROM model",
        "SELECT * FROM model; SELECT * FROM model",  # the guard refuses two statements
    ],
)
def test_any_other_name_is_left_as_written(sql: str) -> None:
    assert qualify_bare_names(sql, "commerce", {"finance"}) == sql


@pytest.mark.parametrize("database", ["commerce", "orionbelt"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM model LIMIT 0",
        'SELECT * FROM "model" WHERE 1=0',
        "SELECT * FROM dimensions LIMIT 0",
    ],
)
def test_router_answers_a_probe_of_a_bare_obsl_object(database: str, sql: str) -> None:
    """``current_schema()`` is the model's, so a bare name reads its tables, as in Postgres."""
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    frames = _parse_frames(asyncio.run(router.handle(sql, database=database)))
    assert [tag for tag, _ in frames] == [b"T", b"C"]


def test_router_leaves_a_bare_name_bare_among_several_models() -> None:
    """On the brand database a query refuses bare ``model`` as ambiguous; so does its probe."""
    router = SemanticRouter(
        session_manager=_make_manager_with_two_models(), default_dialect="duckdb"
    )
    frames = _parse_frames(
        asyncio.run(router.handle("SELECT * FROM model LIMIT 0", database="orionbelt"))
    )
    assert [tag for tag, _ in frames] == [b"E"]


def test_router_refuses_a_non_catalog_relation_in_a_model_schema() -> None:
    """Routed to the catalog by its model-schema qualifier, then refused there."""
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    frames = _parse_frames(
        asyncio.run(router.handle("SELECT * FROM commerce.not_an_obsl_object", database="commerce"))
    )
    errors = [body for tag, body in frames if tag == b"E"]
    assert errors and b"CATALOG_QUERY_REJECTED" in errors[0] and b"42501" in errors[0]


def test_router_still_answers_obsl_metadata() -> None:
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    frames = _parse_frames(
        asyncio.run(router.handle("SELECT name FROM commerce.dimensions", database="commerce"))
    )
    tags = [tag for tag, _ in frames]
    assert b"E" not in tags and b"D" in tags


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT nspname FROM "pg_catalog"."pg_namespace"',
        'SELECT relname FROM "orionbelt"."pg_catalog"."pg_class"',
        'SELECT schema_name FROM "information_schema"."schemata"',
        "SELECT table_name FROM orionbelt.information_schema.tables",
    ],
)
def test_router_answers_quoted_and_qualified_system_relations(sql: str) -> None:
    """Admitted by the guard and spelled for the rewrites before DuckDB runs them (#759)."""
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    tags = [tag for tag, _ in _parse_frames(asyncio.run(router.handle(sql, database="commerce")))]
    assert b"E" not in tags and b"D" in tags


@pytest.mark.parametrize(
    ("sql", "value"),
    [
        ("SELECT $$orionbelt.information_schema.tables$$", "orionbelt.information_schema.tables"),
        ("SELECT $é$orionbelt.information_schema.tables$é$", "orionbelt.information_schema.tables"),
        ("SELECT E'it\\'s orionbelt.pg_catalog.x'", "it's orionbelt.pg_catalog.x"),
        (
            "-- don't\nSELECT 'orionbelt.information_schema.tables' FROM pg_namespace LIMIT 1",
            "orionbelt.information_schema.tables",
        ),
    ],
)
def test_router_returns_a_literal_as_written(sql: str, value: str) -> None:
    """Names are spelled for the rewrites in code only, never in a value (#759)."""
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    frames = _parse_frames(asyncio.run(router.handle(sql, database="commerce")))
    (row,) = [body for tag, body in frames if tag == b"D"]
    (length,) = struct.unpack("!i", row[2:6])
    assert row[6 : 6 + length].decode() == value
