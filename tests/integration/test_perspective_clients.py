# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A perspective as a SQL client sees it: a table of the model's schema.

Real clients against real servers over a real DuckDB file: psycopg over
pgwire, the ADBC driver over Flight SQL. Each lists the perspective's table
with its columns, reads it like the model's own table, and is refused a
column the perspective does not list.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from orionbelt.service.session_manager import SessionManager
from tests.conftest import SAMPLE_MODEL_YAML

MODEL = SAMPLE_MODEL_YAML + (
    "perspectives:\n  revenue: {dimensions: [Customer Country], measures: [Total Revenue]}\n"
)

_SETUP_SQL = """
CREATE SCHEMA IF NOT EXISTS PUBLIC;
CREATE OR REPLACE TABLE PUBLIC.CUSTOMERS (CUSTOMER_ID VARCHAR, COUNTRY VARCHAR);
INSERT INTO PUBLIC.CUSTOMERS VALUES ('C1', 'US'), ('C2', 'UK');
CREATE OR REPLACE TABLE PUBLIC.ORDERS (ORDER_ID VARCHAR, CUSTOMER_ID VARCHAR, AMOUNT DOUBLE);
INSERT INTO PUBLIC.ORDERS VALUES ('O1', 'C1', 100.0), ('O2', 'C1', 50.0), ('O3', 'C2', 75.0);
"""
REVENUE = [("UK", 75.0), ("US", 150.0)]


@pytest.fixture(scope="module")
def duckdb_file(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path_factory.mktemp("perspective") / "sales.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute(_SETUP_SQL)
    conn.close()
    previous = os.environ.get("DUCKDB_DATABASE")
    os.environ["DUCKDB_DATABASE"] = str(path)
    try:
        yield path
    finally:
        if previous is None:
            os.environ.pop("DUCKDB_DATABASE", None)
        else:
            os.environ["DUCKDB_DATABASE"] = previous


def _manager() -> SessionManager:
    mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999)
    mgr.get_or_create_named("sales").load_model(MODEL, dedup=False)
    return mgr


#: A session of a caller's own, in perspective ``revenue`` (``PATCH /v1/sessions``).
_SCOPED: dict[str, str] = {}


@pytest.fixture(scope="module")
def pgwire_port(duckdb_file: Path) -> Iterator[int]:
    from orionbelt.pgwire.router import SemanticRouter
    from orionbelt.pgwire.server import PgWireServer

    server = PgWireServer(
        host="127.0.0.1",
        port=0,
        max_connections=4,
        query_handler=SemanticRouter(session_manager=_manager(), default_dialect="duckdb").handle,
    )
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    async def _run() -> None:
        await server.start()
        ready.set()
        await server.serve_forever()

    def _target() -> None:
        asyncio.set_event_loop(loop)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            loop.run_until_complete(_run())

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    assert ready.wait(timeout=10)
    try:
        yield server.bound_port
    finally:
        future = asyncio.run_coroutine_threadsafe(server.stop(), loop)
        with contextlib.suppress(Exception):
            future.result(timeout=5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _rows(rows: list[Any]) -> list[tuple[Any, ...]]:
    return sorted((country, float(revenue)) for country, revenue in rows)


class TestPgwire:
    def _connect(self, port: int) -> Any:
        psycopg = pytest.importorskip("psycopg")
        return psycopg.connect(
            f"host=127.0.0.1 port={port} user=obsl dbname=sales", autocommit=True
        )

    def test_its_table_is_listed_with_its_columns(self, pgwire_port: int) -> None:
        with self._connect(pgwire_port) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                ("sales", "revenue"),
            )
            assert [r[0] for r in cur.fetchall()] == ["Customer Country", "Total Revenue"]

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "Customer Country", "Total Revenue" FROM revenue',
            'SELECT "Customer Country", "Total Revenue" FROM sales.revenue',
            'SELECT "revenue"."Customer Country", "revenue"."Total Revenue" '
            'FROM "orionbelt"."sales"."revenue" "revenue"',
            "SELECT * FROM sales.revenue",
        ],
        ids=["bare", "in_its_schema", "as_a_bi_tool_writes_it", "every_column"],
    )
    def test_it_reads_as_the_model_does(self, pgwire_port: int, sql: str) -> None:
        with self._connect(pgwire_port) as conn, conn.cursor() as cur:
            cur.execute(sql)
            assert [d.name for d in cur.description] == ["Customer Country", "Total Revenue"]
            assert _rows(cur.fetchall()) == REVENUE

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM sales.revenue LIMIT 0",
            'SELECT * FROM "orionbelt"."sales"."revenue" WHERE 1=0',
            "SELECT * FROM revenue LIMIT 0",  # in the connection's schema
        ],
    )
    def test_its_zero_row_probe_answers_its_columns(self, pgwire_port: int, sql: str) -> None:
        """How a BI tool discovers a table's columns."""
        with self._connect(pgwire_port) as conn, conn.cursor() as cur:
            cur.execute(sql)
            assert [d.name for d in cur.description] == ["Customer Country", "Total Revenue"]
            assert cur.fetchall() == []

    def test_a_column_it_does_not_list_is_refused(self, pgwire_port: int) -> None:
        psycopg = pytest.importorskip("psycopg")
        with (
            self._connect(pgwire_port) as conn,
            conn.cursor() as cur,
            pytest.raises(psycopg.Error, match="NOT_IN_PERSPECTIVE"),
        ):
            cur.execute('SELECT "Customer Country", "Order Count" FROM sales.revenue')


@pytest.fixture(scope="module")
def flight_uri(duckdb_file: Path) -> Iterator[str]:
    pytest.importorskip("adbc_driver_flightsql", reason="ADBC Flight SQL driver not installed")
    pytest.importorskip("ob_flight", reason="ob-flight-extension not installed")
    from ob_flight.server import OBFlightServer

    mgr = _manager()
    scoped = mgr.create_session().session_id
    mgr.get_store(scoped).load_model(MODEL, dedup=False)
    mgr.get_store(scoped).perspective = "revenue"
    _SCOPED["flight"] = scoped
    server = OBFlightServer("grpc://127.0.0.1:0", session_manager=mgr, default_dialect="duckdb")
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    try:
        yield f"grpc://127.0.0.1:{server.port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.adbc_flight
class TestFlight:
    def _connect(self, uri: str, session: str | None = None) -> Any:
        from adbc_driver_flightsql import dbapi

        header = {"adbc.flight.sql.rpc.call_header.x-obsl-model": session} if session else {}
        return dbapi.connect(uri, db_kwargs=header)

    def test_a_session_perspective_scopes_a_query_naming_none(self, flight_uri: str) -> None:
        """As over REST and pgwire: the model's table, read in the session's perspective."""
        session = _SCOPED["flight"]
        conn = self._connect(flight_uri, session)
        try:
            cur = conn.cursor()
            cur.execute(f'SELECT "Customer Country", "Total Revenue" FROM "{session}".model')
            assert _rows(list(zip(*cur.fetch_arrow_table().to_pydict().values(), strict=True))) == (
                REVENUE
            )
            with pytest.raises(Exception, match="NOT_IN_PERSPECTIVE"):
                cur.execute(f'SELECT "Customer Country", "Order Count" FROM "{session}".model')
            # An OBML query too.
            with pytest.raises(Exception, match="NOT_IN_PERSPECTIVE"):
                cur.execute("select:\n  measures: [Order Count]\n")
        finally:
            conn.close()

    def test_its_table_is_listed_with_its_columns(self, flight_uri: str) -> None:
        conn = self._connect(flight_uri)
        try:
            schema = conn.adbc_get_table_schema("revenue", db_schema_filter="sales")
        finally:
            conn.close()
        assert schema.names == ["Customer Country", "Total Revenue"]

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "Customer Country", "Total Revenue" FROM revenue',
            'SELECT "Customer Country", "Total Revenue" FROM sales.revenue',
            "SELECT * FROM sales.revenue",
        ],
        ids=["bare", "in_its_schema", "every_column"],
    )
    def test_it_reads_as_the_model_does(self, flight_uri: str, sql: str) -> None:
        conn = self._connect(flight_uri)
        try:
            cur = conn.cursor()
            cur.execute(sql)
            table = cur.fetch_arrow_table()
        finally:
            conn.close()
        assert table.column_names == ["Customer Country", "Total Revenue"]
        assert _rows(list(zip(*table.to_pydict().values(), strict=True))) == REVENUE

    def test_a_column_it_does_not_list_is_refused(self, flight_uri: str) -> None:
        conn = self._connect(flight_uri)
        try:
            cur = conn.cursor()
            with pytest.raises(Exception, match="NOT_IN_PERSPECTIVE"):
                cur.execute('SELECT "Customer Country", "Order Count" FROM revenue')
        finally:
            conn.close()
