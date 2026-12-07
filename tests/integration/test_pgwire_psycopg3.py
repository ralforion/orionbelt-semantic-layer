# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Live psycopg3 client tests against the pgwire surface (Step 5).

psycopg3 uses the extended-query protocol for any parameterised
``cursor.execute(sql, params)`` call — exactly the path BI tools and
ORMs drive in production. These tests boot a real :class:`PgWireServer`
on an ephemeral port, point a psycopg3 connection at it, and verify
that the round-trip survives prepared statements, parameter binding,
catalog probes, and the autocommit transaction wrappers psycopg3
issues by default.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest

from orionbelt.pgwire.router import SemanticRouter
from orionbelt.pgwire.server import PgWireServer
from orionbelt.service.db_executor import ColumnMeta, ExecutionResult
from orionbelt.service.session_manager import SessionManager
from tests.conftest import SAMPLE_MODEL_YAML


@pytest.fixture
def pgwire_with_router_psycopg(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[PgWireServer, int]]:
    """Spin up a pgwire server in a dedicated background event loop.

    psycopg3's sync API blocks the asyncio loop, so we can't reuse the
    asyncio-fixture pattern from the other integration tests. A
    background thread runs the server's event loop; the test thread
    drives psycopg3 against the bound port.
    """

    def fake_execute(sql: str, **_: Any) -> ExecutionResult:
        return ExecutionResult(
            columns=[
                ColumnMeta(name="Customer Country", type_hint="string"),
                ColumnMeta(name="Total Revenue", type_hint="number"),
            ],
            raw_rows=[["DE", 1234], ["US", 9876]],
            row_count=2,
        )

    yield from serve_pgwire(monkeypatch, SAMPLE_MODEL_YAML, fake_execute)


def serve_pgwire(
    monkeypatch: pytest.MonkeyPatch,
    model_yaml: str,
    execute: Callable[..., ExecutionResult],
) -> Iterator[tuple[PgWireServer, int]]:
    """A pgwire server for *model_yaml* (database ``commerce``), its warehouse
    answered by *execute*, on a background event loop; yields it and its port."""

    mgr = SessionManager()
    store = mgr.get_or_create_named("commerce")
    store.load_model(model_yaml)
    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", execute)

    loop = asyncio.new_event_loop()
    server = PgWireServer(
        host="127.0.0.1",
        port=0,
        max_connections=8,
        query_handler=SemanticRouter(session_manager=mgr, default_dialect="duckdb").handle,
    )
    ready = threading.Event()

    async def _run() -> None:
        await server.start()
        ready.set()
        await server.serve_forever()

    def _loop_target() -> None:
        asyncio.set_event_loop(loop)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            loop.run_until_complete(_run())

    thread = threading.Thread(target=_loop_target, daemon=True)
    thread.start()
    ready.wait(timeout=5)
    port = server.bound_port

    try:
        yield server, port
    finally:
        # Cancel the serve_forever task from inside the loop so
        # ``loop.run_until_complete`` returns cleanly.
        async def _stop() -> None:
            await server.stop()

        future = asyncio.run_coroutine_threadsafe(_stop(), loop)
        with contextlib.suppress(Exception):
            future.result(timeout=5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _dsn(port: int, database: str = "commerce") -> str:
    return f"host=127.0.0.1 port={port} user=obsl dbname={database}"


def test_psycopg3_select_one(pgwire_with_router_psycopg: tuple[PgWireServer, int]) -> None:
    """The canonical psycopg3 smoke: connect + run a literal SELECT."""

    _, port = pgwire_with_router_psycopg
    with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
        rows = cur.fetchall()
    assert rows == [(1,)]


def test_psycopg3_information_schema_columns(
    pgwire_with_router_psycopg: tuple[PgWireServer, int],
) -> None:
    """BI tools probe information_schema; psycopg3 must round-trip it.

    Also exercises psycopg3's automatic extended-query path: ``%s``
    placeholders force Parse / Bind / Describe / Execute / Sync.
    """

    _, port = pgwire_with_router_psycopg
    with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
        # v2.5.0 catalog layout: database=orionbelt, schema=<model>,
        # table='model'. So the columns live under
        # ``<model>.model`` (e.g. ``commerce.model``).
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
            ("commerce", "model"),
        )
        names = [row[0] for row in cur.fetchall()]
    assert "Customer Country" in names
    assert "Total Revenue" in names


def test_psycopg3_pg_class_dt_style(
    pgwire_with_router_psycopg: tuple[PgWireServer, int],
) -> None:
    """psql ``\\dt``-shape query through psycopg3."""

    _, port = pgwire_with_router_psycopg
    with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT n.nspname, c.relname, c.relkind "
            "FROM pg_catalog.pg_class c "
            "LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r','p','') "
            "AND n.nspname NOT IN ('pg_catalog','information_schema') "
            "ORDER BY 1,2"
        )
        rows = [(row[0], row[1]) for row in cur.fetchall()]
    # v2.5.0 catalog layout: database=orionbelt, schema=<model>,
    # table='model'. The model's data table is at
    # ``<model>.model`` (e.g. ``commerce.model``).
    assert ("commerce", "model") in rows


def test_psycopg3_semantic_query_returns_rows(
    pgwire_with_router_psycopg: tuple[PgWireServer, int],
) -> None:
    """End-to-end: psycopg3 + SemanticRouter returns stub rows."""

    _, port = pgwire_with_router_psycopg
    with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute('SELECT "Customer Country", "Total Revenue" FROM commerce')
        rows = cur.fetchall()
        description = cur.description
    assert rows == [("DE", 1234), ("US", 9876)]
    assert description is not None
    assert [d.name for d in description] == ["Customer Country", "Total Revenue"]


class TestLeadingComments:
    """A statement a client tags with a comment, as DBeaver prefixes
    ``/* ApplicationName=... */``. Routing read it from its first word, so the
    tagged ``SELECT 1`` went past the probes the router answers and was refused
    by the semantic translator."""

    @pytest.mark.parametrize(
        "comment", ["/* ApplicationName=DBeaver 24.1.0 - Main */ ", "-- tagged\n"]
    )
    @pytest.mark.parametrize("prepare", [False, True], ids=["simple", "extended"])
    def test_a_tagged_select_one(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int], comment: str, prepare: bool
    ) -> None:
        _, port = pgwire_with_router_psycopg
        with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(comment + "SELECT 1", prepare=prepare)
            assert cur.fetchall() == [(1,)]


class TestMultiStatementSimpleQuery:
    """One ``Query`` message carrying several statements, driven by libpq.

    The protocol allows it and expects one result set per statement, then a
    single ``ReadyForQuery``. psycopg exposes the sequence through
    ``nextset()``, which is the only way to see from a client whether the
    server ran all of them or quietly ran the first.
    """

    def test_every_statement_produces_a_result(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int]
    ) -> None:
        _, port = pgwire_with_router_psycopg
        with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1; SELECT 2; SELECT 3")
            seen = [cur.fetchall()]
            while cur.nextset():
                seen.append(cur.fetchall())
        assert seen == [[(1,)], [(2,)], [(3,)]]

    def test_a_trailing_comment_is_not_a_statement(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int]
    ) -> None:
        """``SELECT 1; -- done`` is one statement with a remark, not two.

        Dispatching the remark made the client read a successful result and
        then an ``ErrorResponse`` for something it never sent. libpq raises on
        that error, so a clean ``fetchall`` here is the assertion.
        """
        _, port = pgwire_with_router_psycopg
        with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1; -- trailing comment")
            rows = cur.fetchall()
            assert cur.nextset() is None, "the comment must not produce a second result"
        assert rows == [(1,)]

    def test_a_trailing_comment_does_not_steer_routing(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int]
    ) -> None:
        """The cleaned statement is what runs, not the text the client sent.

        Routing reads the SQL it is given, and a word inside a discarded
        comment is still in that text. ``-- from client`` contains ``from``,
        which is enough to stop ``SELECT 1`` looking table-less and send it to
        the semantic translator, which has no model for it. The comment is
        removed before the split *and* before the dispatch, or removing it
        achieves nothing.
        """
        _, port = pgwire_with_router_psycopg
        with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1; -- from client")
            assert cur.fetchall() == [(1,)]

    def test_a_message_of_only_comments_is_an_empty_query(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int]
    ) -> None:
        """No statement means no result, not an error about SQL never sent."""
        _, port = pgwire_with_router_psycopg
        with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("-- just a note")
            assert cur.pgresult is not None
            assert cur.rowcount in (-1, 0)

    def test_a_failing_statement_stops_the_batch(
        self, pgwire_with_router_psycopg: tuple[PgWireServer, int]
    ) -> None:
        """Postgres abandons the rest of the batch, and so do we."""
        _, port = pgwire_with_router_psycopg
        with (
            psycopg.connect(_dsn(port), autocommit=True) as conn,
            conn.cursor() as cur,
            pytest.raises(psycopg.Error),
        ):
            cur.execute("SELECT 1; SELECT nonsense FROM nowhere; SELECT 3")


#: ``DatabaseMetaData.getColumns(null, "commerce", "model", null)`` as pgjdbc
#: 42.7.5 sends it, byte for byte: ``current_database()`` without an alias,
#: read back as ``current_database``.
PGJDBC_42_7_5_GET_COLUMNS = (
    "SELECT * FROM (SELECT current_database(), n.nspname,c.relname,a.attname,a.atttypid,"
    "a.attnotnull  OR (t.typtype = 'd' AND t.typnotnull) AS attnotnull,a.atttypmod,a.attlen,"
    "t.typtypmod,row_number() OVER (PARTITION BY a.attrelid ORDER BY a.attnum) AS attnum, "
    "nullif(a.attidentity, '') as attidentity,nullif(a.attgenerated, '') as attgenerated,"
    "pg_catalog.pg_get_expr(def.adbin, def.adrelid) AS adsrc,dsc.description,t.typbasetype,"
    "t.typtype  FROM pg_catalog.pg_namespace n  JOIN pg_catalog.pg_class c ON "
    "(c.relnamespace = n.oid)  JOIN pg_catalog.pg_attribute a ON (a.attrelid=c.oid)  JOIN "
    "pg_catalog.pg_type t ON (a.atttypid = t.oid)  LEFT JOIN pg_catalog.pg_attrdef def ON "
    "(a.attrelid=def.adrelid AND a.attnum = def.adnum)  LEFT JOIN pg_catalog.pg_description "
    "dsc ON (c.oid=dsc.objoid AND a.attnum = dsc.objsubid)  LEFT JOIN pg_catalog.pg_class dc "
    "ON (dc.oid=dsc.classoid AND dc.relname='pg_class')  LEFT JOIN pg_catalog.pg_namespace dn "
    "ON (dc.relnamespace=dn.oid AND dn.nspname='pg_catalog')  WHERE c.relkind in "
    "('r','p','v','f','m') and a.attnum > 0 AND NOT a.attisdropped  AND n.nspname LIKE "
    "'commerce' AND c.relname LIKE 'model') c WHERE true  ORDER BY nspname,c.relname,attnum "
)


def test_pgjdbc_get_columns_finds_current_database(
    pgwire_with_router_psycopg: tuple[PgWireServer, int],
) -> None:
    """pgjdbc 42.7.5's getColumns() failed on every call: "column
    current_database not found", as the catalog named it ``current_database()``."""

    _, port = pgwire_with_router_psycopg
    with psycopg.connect(_dsn(port), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(PGJDBC_42_7_5_GET_COLUMNS)
        names = [d.name for d in cur.description or []]
        rows = cur.fetchall()
    assert names[:4] == ["current_database", "nspname", "relname", "attname"]
    assert {row[0] for row in rows} == {"orionbelt"}
    assert [row[3] for row in rows][:2] == ["Customer Country", "Total Revenue"]
