# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Unit tests for pgwire/router.py — SemanticRouter orchestration."""

from __future__ import annotations

import asyncio
import struct
from typing import Any

import pytest

from orionbelt.compiler.model_table import model_table_columns
from orionbelt.pgwire.router import (
    SemanticRouter,
    _canned_in_requested_formats,
    _encode_result,
    _flatten_federation_subquery,
    _ModelMismatchError,
    _ModelNotFoundError,
    _normalize_for_obsql,
    _rewrite_fetch_to_limit,
    _strip_collate_annotations,
    _unwrap_model_qualifier,
    null_projection_arity,
    project_the_whole_model,
)
from orionbelt.service.db_executor import ColumnMeta, ExecutionResult
from orionbelt.service.session_manager import SessionManager
from tests.conftest import SAMPLE_MODEL_YAML

# ---------------------------------------------------------------------------
# Helpers — parse the wire bytes we get back so assertions can be readable.
# ---------------------------------------------------------------------------


def _parse_frames(blob: bytes) -> list[tuple[bytes, bytes]]:
    """Decompose a router reply into (tag, body) frames."""

    frames: list[tuple[bytes, bytes]] = []
    offset = 0
    while offset < len(blob):
        tag = blob[offset : offset + 1]
        (length,) = struct.unpack("!I", blob[offset + 1 : offset + 5])
        body = blob[offset + 5 : offset + 1 + length]
        frames.append((tag, body))
        offset += 1 + length
    return frames


def _make_manager_with_model() -> tuple[SessionManager, str]:
    """Single-session manager holding the SAMPLE_MODEL_YAML model.

    Returns ``(manager, model_id)``. Caller is responsible for stop().
    """

    mgr = SessionManager()
    store = mgr.get_or_create_named("commerce")
    result = store.load_model(SAMPLE_MODEL_YAML)
    return mgr, result.model_id


# ---------------------------------------------------------------------------
# Canned responses
# ---------------------------------------------------------------------------


def test_select_one_does_not_need_a_model() -> None:
    mgr = SessionManager()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    reply = asyncio.run(router.handle("SELECT 1", database=""))
    frames = _parse_frames(reply)
    tags = [t for t, _ in frames]
    assert tags == [b"T", b"D", b"C"]


def test_blank_query_returns_command_complete_only() -> None:
    mgr = SessionManager()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    reply = asyncio.run(router.handle("   ;  ", database=""))
    frames = _parse_frames(reply)
    assert [t for t, _ in frames] == [b"C"]


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def test_resolve_target_finds_named_session() -> None:
    mgr, _model_id = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    target = router._resolve_target("commerce")  # noqa: SLF001 — unit test reaches into private API
    assert target.model_id


def test_resolve_target_falls_back_to_default_session() -> None:
    mgr = SessionManager()
    default_store = mgr.get_or_create_default()
    result = default_store.load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    target = router._resolve_target("unknown-name")  # noqa: SLF001
    assert target.model_id == result.model_id


def test_resolve_target_raises_when_no_model_loaded() -> None:
    mgr = SessionManager()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    reply = asyncio.run(router.handle('SELECT "Customer Country" FROM m', database=""))
    frames = _parse_frames(reply)
    assert [t for t, _ in frames] == [b"E"]
    # ErrorResponse body carries fields; SQLSTATE = undefined_database.
    assert b"C3D000\x00" in frames[0][1]


def _make_manager_with_two_models() -> SessionManager:
    """Two named sessions, ``commerce`` and ``shop``, as MODEL_FILES loads them."""

    mgr = SessionManager()
    for name in ("commerce", "shop"):
        mgr.get_or_create_named(name).load_model(SAMPLE_MODEL_YAML)
    return mgr


@pytest.mark.parametrize(
    "from_clause",
    ["commerce", 'commerce."model"', '"orionbelt"."commerce"."model"', "model"],
)
def test_resolve_target_reads_the_connected_model(from_clause: str) -> None:
    mgr = _make_manager_with_two_models()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    sql = f'SELECT "Customer Country" FROM {from_clause}'
    target = router._resolve_target("commerce", sql)  # noqa: SLF001
    assert target.store is mgr.get_store("commerce")


@pytest.mark.parametrize("from_clause", ["shop", 'shop."model"', '"orionbelt"."shop"."model"'])
def test_query_naming_another_model_is_refused(from_clause: str) -> None:
    """A ``database=commerce`` connection read commerce for ``FROM shop``."""

    mgr = _make_manager_with_two_models()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    reply = asyncio.run(
        router.handle(f'SELECT "Customer Country" FROM {from_clause}', database="commerce")
    )
    frames = _parse_frames(reply)
    assert [t for t, _ in frames] == [b"E"]
    assert b"C42P01\x00" in frames[0][1]
    assert b"MODEL_MISMATCH" in frames[0][1]
    assert b"database=shop" in frames[0][1]


def test_brand_database_reads_the_model_from_names() -> None:
    """``database=orionbelt`` reads the FROM's model, not the default session's."""

    mgr = _make_manager_with_two_models()
    mgr.get_or_create_default().load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    target = router._resolve_target("orionbelt", 'SELECT "Customer Country" FROM shop')  # noqa: SLF001
    assert target.store is mgr.get_store("shop")


def _text_rows(reply: bytes) -> list[list[str | None]]:
    """The text-format DataRow values of a router reply."""

    rows: list[list[str | None]] = []
    for tag, body in _parse_frames(reply):
        if tag != b"D":
            continue
        (count,) = struct.unpack("!h", body[:2])
        offset, row = 2, []
        for _ in range(count):
            (size,) = struct.unpack("!i", body[offset : offset + 4])
            offset += 4
            row.append(None if size < 0 else body[offset : offset + size].decode())
            offset += max(size, 0)
        rows.append(row)
    return rows


@pytest.mark.parametrize(
    ("database", "schemas"),
    [("commerce", {"commerce"}), ("shop", {"shop"}), ("orionbelt", {"commerce", "shop"})],
)
def test_catalog_lists_the_models_a_connection_reaches(database: str, schemas: set[str]) -> None:
    mgr = _make_manager_with_two_models()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    for sql in (
        "SELECT nspname FROM pg_catalog.pg_namespace",
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'model'",
    ):
        listed = {row[0] for row in _text_rows(asyncio.run(router.handle(sql, database=database)))}
        assert listed & {"commerce", "shop"} == schemas, sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM shop._measures_metadata",
        'SELECT * FROM "shop"."dimensions"',
        # A CTE reads what its body reads.
        "WITH m AS (SELECT * FROM shop._measures_metadata) SELECT * FROM m",
        "SELECT * FROM (WITH m AS (SELECT * FROM shop.measures) SELECT * FROM m) AS t",
    ],
)
def test_catalog_refuses_another_models_objects(sql: str) -> None:
    mgr = _make_manager_with_two_models()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    frames = _parse_frames(asyncio.run(router.handle(sql, database="commerce")))
    assert [t for t, _ in frames] == [b"E"]
    assert b"C42P01\x00" in frames[0][1]
    assert b"MODEL_MISMATCH" in frames[0][1]


@pytest.mark.parametrize(
    ("other", "sql"),
    [
        (
            "tables",
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'commerce'",
        ),
        ("pg_class", "SELECT relname FROM pg_catalog.pg_class"),
        # Bare: Postgres reads pg_catalog first, and the router sends it to the catalog.
        ("pg_class", "SELECT relname FROM pg_class"),
        ("pg_namespace", "SELECT nspname FROM pg_namespace"),
        ("pg_tables", "SELECT tablename FROM pg_tables"),
        # A CTE sharing a model's name is the CTE.
        ("shop", "WITH shop AS (SELECT relname FROM pg_catalog.pg_class) SELECT * FROM shop"),
        (
            "shop",
            "WITH a AS (SELECT relname FROM pg_class), shop AS (SELECT * FROM a) "
            "SELECT * FROM shop",
        ),
        (
            "columns",
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'commerce'",
        ),
    ],
)
def test_a_system_relation_names_no_model(other: str, sql: str) -> None:
    """A model sharing a system relation's or a CTE's name leaves that relation readable."""

    mgr = _make_manager_with_two_models()
    if other not in mgr.list_protected_session_ids():
        mgr.get_or_create_named(other).load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    reply = asyncio.run(router.handle(sql, database="commerce"))
    assert b"E" not in [t for t, _ in _parse_frames(reply)], reply
    assert _text_rows(reply)


@pytest.mark.parametrize(
    ("sql", "named"),
    [
        ('WITH shop AS (SELECT "Customer Country" FROM shop) SELECT * FROM shop', "shop"),
        ("WITH a AS (SELECT * FROM shop.measures), b AS (SELECT * FROM a) SELECT * FROM b", "shop"),
        ("WITH m AS (SELECT * FROM commerce.measures) SELECT * FROM m", "commerce"),
    ],
)
def test_a_cte_names_what_its_body_reads(sql: str, named: str) -> None:
    """A CTE's body sees the CTEs before it, not itself: the inner ``shop`` is the model."""

    router = SemanticRouter(
        session_manager=_make_manager_with_two_models(), default_dialect="duckdb"
    )
    assert router._extract_model_name_from_sql(sql) == named  # noqa: SLF001


def test_a_model_catalog_goes_with_its_model() -> None:
    mgr = SessionManager()
    session_id = mgr.create_session().session_id
    mgr.get_store(session_id).load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    asyncio.run(router.handle("SELECT nspname FROM pg_catalog.pg_namespace", database=session_id))
    assert session_id in router._model_catalogs  # noqa: SLF001
    mgr.close_session(session_id)
    router._catalog_for(session_id)  # noqa: SLF001
    assert session_id not in router._model_catalogs  # noqa: SLF001


@pytest.mark.parametrize("list_sessions", [True, False])
def test_every_model_catalog_lists_sessions_only_while_listing_is_on(list_sessions: bool) -> None:
    """``DISABLE_SESSION_LIST`` hides REST session ids from ``database=orionbelt`` too (#756)."""

    mgr = SessionManager()
    session_id = mgr.create_session().session_id
    mgr.get_store(session_id).load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(
        session_manager=mgr, default_dialect="duckdb", list_sessions=list_sessions
    )
    sql = "SELECT nspname FROM pg_catalog.pg_namespace"
    every = {row[0] for row in _text_rows(asyncio.run(router.handle(sql, database="orionbelt")))}
    assert (session_id in every) is list_sessions
    own = {row[0] for row in _text_rows(asyncio.run(router.handle(sql, database=session_id)))}
    assert session_id in own


def _router_with_a_rest_session(list_sessions: bool) -> tuple[SemanticRouter, str]:
    """A dynamic-mode router whose one model sits in a REST session."""

    mgr = SessionManager()
    session_id = mgr.create_session().session_id
    mgr.get_store(session_id).load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(
        session_manager=mgr, default_dialect="duckdb", list_sessions=list_sessions
    )
    return router, session_id


@pytest.mark.parametrize("sql", ["SELECT current_schema()", "SHOW search_path"])
@pytest.mark.parametrize("list_sessions", [True, False])
def test_the_brand_schema_names_a_session_only_while_listing_is_on(
    sql: str, list_sessions: bool
) -> None:
    router, session_id = _router_with_a_rest_session(list_sessions)
    reply = asyncio.run(router.handle(sql, database="orionbelt"))
    assert (session_id.encode() in reply) is list_sessions
    # Selected by its id, the session is the connection's schema either way.
    assert session_id.encode() in asyncio.run(router.handle(sql, database=session_id))


@pytest.mark.parametrize("list_sessions", [True, False])
def test_the_model_alias_reads_a_session_only_while_listing_is_on(list_sessions: bool) -> None:
    router, session_id = _router_with_a_rest_session(list_sessions)
    reply = asyncio.run(router.handle("SELECT name FROM model.measures", database="orionbelt"))
    tags = [tag for tag, _ in _parse_frames(reply)]
    if list_sessions:
        assert b"E" not in tags and b"D" in tags
    else:
        assert b"E" in tags and session_id.encode() not in reply
    own = asyncio.run(router.handle("SELECT name FROM model.measures", database=session_id))
    assert b"D" in [tag for tag, _ in _parse_frames(own)]


@pytest.mark.parametrize("database", ["orionbelt", "", "model id"])
@pytest.mark.parametrize("list_sessions", [True, False])
def test_the_fallbacks_read_a_session_only_while_listing_is_on(
    list_sessions: bool, database: str
) -> None:
    """With one model loaded, the brand database, an empty one and the model's id
    read it: a hidden session they do not."""

    router, session_id = _router_with_a_rest_session(list_sessions)
    store = router._sessions.get_store(session_id)  # noqa: SLF001
    if database == "model id":
        database = store.list_models()[0].model_id
    sql = 'SELECT "Customer Country" FROM model'
    if list_sessions:
        assert router._resolve_target(database, sql).store is store  # noqa: SLF001
    else:
        with pytest.raises(_ModelNotFoundError):
            router._resolve_target(database, sql)  # noqa: SLF001
    assert router._resolve_target(session_id, sql).store is store  # noqa: SLF001


def test_startup_passes_the_session_listing_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from orionbelt.pgwire import startup
    from orionbelt.settings import Settings

    seen: dict[str, Any] = {}

    class _RouterBuiltError(Exception):
        pass

    def _record(**kwargs: Any) -> None:
        seen.update(kwargs)
        raise _RouterBuiltError

    monkeypatch.setattr(startup, "SemanticRouter", _record)
    settings = Settings(pgwire_enabled=True, disable_session_list=True)
    with pytest.raises(_RouterBuiltError):
        asyncio.run(startup.start_pgwire(settings, session_manager=SessionManager()))
    assert seen["list_sessions"] is False


# A model may share its name with a data object a predicate subquery reads:
# ``customers`` beside the sample model's ``Customers``.
_SUBQUERY_PREDICATES = [
    'EXISTS (SELECT 1 FROM "Customers")',
    'NOT EXISTS (SELECT 1 FROM "Customers")',
    '"Customer Country" IN (SELECT "Country" FROM "Customers")',
]


def _make_manager_with_a_model_named_like_a_data_object() -> SessionManager:
    mgr = _make_manager_with_two_models()
    mgr.get_or_create_named("customers").load_model(SAMPLE_MODEL_YAML)
    return mgr


@pytest.mark.parametrize("predicate", _SUBQUERY_PREDICATES)
@pytest.mark.parametrize("from_clause", ["model", "commerce"])
def test_a_subquery_data_object_does_not_pick_the_model(from_clause: str, predicate: str) -> None:
    mgr = _make_manager_with_a_model_named_like_a_data_object()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    sql = f'SELECT "Customer Country" FROM {from_clause} WHERE {predicate}'
    target = router._resolve_target("commerce", sql)  # noqa: SLF001
    assert target.store is mgr.get_store("commerce")


@pytest.mark.parametrize("predicate", _SUBQUERY_PREDICATES)
def test_brand_database_ignores_a_subquery_data_object(predicate: str) -> None:
    mgr = _make_manager_with_a_model_named_like_a_data_object()
    default_store = mgr.get_or_create_default()
    default_store.load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    by_default = router._resolve_target(  # noqa: SLF001
        "orionbelt", f'SELECT "Customer Country" FROM model WHERE {predicate}'
    )
    assert by_default.store is default_store
    by_from = router._resolve_target(  # noqa: SLF001
        "orionbelt", f'SELECT "Customer Country" FROM commerce WHERE {predicate}'
    )
    assert by_from.store is mgr.get_store("commerce")


_SHOP_PUSHDOWN = (
    'SELECT "Customer Country" FROM (SELECT "model"."Customer Country" '
    'FROM "shop"."model") AS "model"'
)


def test_a_derived_table_names_its_model() -> None:
    """Dremio wraps the model table in derived tables; the innermost FROM names it."""

    mgr = _make_manager_with_two_models()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    target = router._resolve_target("orionbelt", _SHOP_PUSHDOWN)  # noqa: SLF001
    assert target.store is mgr.get_store("shop")
    with pytest.raises(_ModelMismatchError, match="names model 'shop'"):
        router._resolve_target("commerce", _SHOP_PUSHDOWN)  # noqa: SLF001


def test_default_session_refuses_a_query_naming_another_model() -> None:
    mgr = _make_manager_with_two_models()
    mgr.get_or_create_default().load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    with pytest.raises(_ModelMismatchError, match="names model 'shop'"):
        router._resolve_target("unknown-name", 'SELECT "Customer Country" FROM shop')  # noqa: SLF001


# ---------------------------------------------------------------------------
# Translate → compile → execute pipeline (execute_sql mocked)
# ---------------------------------------------------------------------------


def _stub_execute_two_rows() -> ExecutionResult:
    """Mimic what execute_sql would return for a 'country, revenue' query."""

    return ExecutionResult(
        columns=[
            ColumnMeta(name="Customer Country", type_hint="string"),
            ColumnMeta(name="Total Revenue", type_hint="number"),
        ],
        raw_rows=[["DE", 1234.5], ["US", 9876]],
        row_count=2,
    )


def test_execution_result_from_cache_data() -> None:
    """A cached data table rebuilds into an ExecutionResult for wire encoding.

    The blob holds only row data; column hints + formats are recovered fresh
    from the Arrow schema (mirroring the executor's own column build), so a hit
    yields the same coarse pgwire hints as a live execution.
    """
    pa = pytest.importorskip("pyarrow", reason="pyarrow required for the data codec")

    from orionbelt.api.query_cache import execution_result_from_data
    from orionbelt.cache import result_codec

    payload = result_codec.encode_data(["Country", "Total Sales"], [["DE", 1234.5], ["US", 9876.0]])
    table = pa.ipc.open_stream(pa.BufferReader(__import__("gzip").decompress(payload))).read_all()

    result = execution_result_from_data(table, execution_time_ms=0.7)
    assert [c.name for c in result.columns] == ["Country", "Total Sales"]
    # string -> "string", float64 -> "number" (derived from the Arrow types).
    assert [c.type_hint for c in result.columns] == ["string", "number"]
    assert result.columns[1].default_format == "#,##0.00"
    assert result.rows == [["DE", 1234.5], ["US", 9876.0]]
    assert result.row_count == 2
    assert result.execution_time_ms == 0.7


def test_loaded_model_names_excludes_transient_sessions_in_single_model_mode() -> None:
    """In admin-curated mode the router must not treat scratch sessions as
    catalog schemas — the catalog (CatalogEmulator) hides them, so routing a
    `FROM <scratch>.measures` reference to the catalog would 'table not found'.
    """
    from orionbelt.pgwire.catalog import CatalogEmulator

    # Curated mode: a protected model + a transient scratch session.
    mgr = SessionManager(is_single_model_mode=True)
    mgr.get_or_create_named("commerce").load_model(SAMPLE_MODEL_YAML)
    scratch = mgr.create_session()
    mgr.get_store(scratch.session_id).load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(
        session_manager=mgr, default_dialect="duckdb", catalog=CatalogEmulator()
    )
    names = router._loaded_model_names()
    assert "commerce" in names
    assert scratch.session_id.lower() not in names
    # The router agrees with the catalog: a scratch-session schema ref is NOT
    # routed to the catalog in curated mode.
    assert router._references_model_schema(f"SELECT * FROM {scratch.session_id}.measures") is False

    # Dynamic mode still surfaces user sessions as catalog schemas.
    dyn = SessionManager(is_single_model_mode=False)
    s = dyn.create_session()
    dyn.get_store(s.session_id).load_model(SAMPLE_MODEL_YAML)
    dyn_router = SemanticRouter(
        session_manager=dyn, default_dialect="duckdb", catalog=CatalogEmulator()
    )
    assert s.session_id.lower() in dyn_router._loaded_model_names()


# A client may tag a statement with a comment (DBeaver prefixes
# ``/* ApplicationName=... */``): the router answered the probes it handles
# itself by their first word, and sent the tagged ones to the semantic path,
# which refused them.
_LEADING_COMMENTS = ["/* ApplicationName=DBeaver 24.1.0 - Main */ ", "-- c\n", "/*c*/"]


@pytest.mark.parametrize("comment", _LEADING_COMMENTS, ids=["block", "line", "unspaced"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT 'a'",
        "SELECT version()",
        "SELECT current_schema()",
        "SHOW search_path",
        "SELECT nspname FROM pg_namespace ORDER BY 1 LIMIT 2",
    ],
)
def test_a_leading_comment_changes_no_reply(comment: str, sql: str) -> None:
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    tagged = asyncio.run(router.handle(comment + sql, database="commerce"))

    assert tagged == asyncio.run(router.handle(sql, database="commerce"))
    assert b"E" not in [tag for tag, _ in _parse_frames(tagged)]


def test_a_leading_comment_before_a_semantic_query(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    sent: list[str] = []

    def fake_execute(sql: str, **_: Any) -> ExecutionResult:
        sent.append(sql)
        return _stub_execute_two_rows()

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)
    query = 'SELECT "Customer Country", "Total Revenue" FROM commerce'

    tagged = asyncio.run(router.handle(_LEADING_COMMENTS[0] + query, database="commerce"))

    assert tagged == asyncio.run(router.handle(query, database="commerce"))
    assert len(sent) == 2 and sent[0] == sent[1]


def test_semantic_query_round_trips_to_data_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def fake_execute(sql: str, **_: Any) -> ExecutionResult:
        assert "SELECT" in sql.upper()
        return _stub_execute_two_rows()

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    reply = asyncio.run(
        router.handle(
            'SELECT "Customer Country", "Total Revenue" FROM commerce',
            database="commerce",
        )
    )
    frames = _parse_frames(reply)
    tags = [t for t, _ in frames]
    assert tags == [b"T", b"D", b"D", b"C"]

    # RowDescription — two columns with the expected names.
    _, desc = frames[0]
    (n_cols,) = struct.unpack("!H", desc[:2])
    assert n_cols == 2

    # DataRow values — two columns each.
    for tag, body in frames[1:3]:
        assert tag == b"D"
        (n_vals,) = struct.unpack("!H", body[:2])
        assert n_vals == 2

    # CommandComplete carries the row count.
    _, cmd = frames[3]
    assert cmd.startswith(b"SELECT 2")


def test_handle_honours_bind_result_formats_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind.result_formats=[0, 1] → col 1 sent as 8-byte binary FLOAT8.

    pgjdbc uses Bind.result_formats to decode each column. If we send
    text when binary was requested, pgjdbc throws
    ``ArrayIndexOutOfBoundsException`` — see ``_encode_result``.
    """
    import struct as _struct

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    monkeypatch.setattr(
        "orionbelt.pgwire.router.execute_sql",
        lambda sql, **_: _stub_execute_two_rows(),
    )

    reply = asyncio.run(
        router.handle(
            'SELECT "Customer Country", "Total Revenue" FROM commerce',
            database="commerce",
            result_formats=(0, 1),
        )
    )
    frames = _parse_frames(reply)
    _, desc = frames[0]
    offset = 2
    formats: list[int] = []
    for _ in range(2):
        end = desc.index(b"\x00", offset)
        name_len = end - offset + 1
        fmt_offset = offset + name_len + 16
        (fmt_code,) = _struct.unpack("!h", desc[fmt_offset : fmt_offset + 2])
        formats.append(fmt_code)
        offset = fmt_offset + 2
    assert formats == [0, 1]
    # First DataRow: col 1 must be exactly 8 bytes (binary FLOAT8).
    _, body = frames[1]
    n_offset = 2  # past n_vals
    (val0_len,) = _struct.unpack("!i", body[n_offset : n_offset + 4])
    val0_end = n_offset + 4 + val0_len
    (val1_len,) = _struct.unpack("!i", body[val0_end : val0_end + 4])
    assert val1_len == 8


def test_handle_preserves_tableau_user_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tableau wraps measures as ``SUM(... ) AS "sum:Total Revenue:ok"``.

    The semantic translator strips the wrap (correctly — the measure
    is already aggregated) but loses the user alias. The compiler then
    emits ``AS "Total Revenue"`` and Tableau, looking up its alias by
    name in the ResultSet, sees no matching column and renders NULL.
    The router re-parses the user SQL and rewrites the result column
    names back to the user's aliases.
    """
    import struct as _struct

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    monkeypatch.setattr(
        "orionbelt.pgwire.router.execute_sql",
        lambda sql, **_: _stub_execute_two_rows(),
    )

    user_sql = (
        'SELECT CAST("Customer Country" AS TEXT) AS "Customer Country", '
        'SUM("Total Revenue") AS "sum:Total Revenue:ok" '
        "FROM commerce GROUP BY 1"
    )
    reply = asyncio.run(router.handle(user_sql, database="commerce"))
    frames = _parse_frames(reply)
    _, desc = frames[0]
    # Pull out the two column names from the RowDescription body.
    names: list[str] = []
    offset = 2  # past n_cols
    for _ in range(2):
        end = desc.index(b"\x00", offset)
        names.append(desc[offset:end].decode("utf-8"))
        offset = end + 1 + 18  # name + NUL + 18-byte per-col header
    assert names == ["Customer Country", "sum:Total Revenue:ok"]
    # Sanity-check there's a DataRow with two values.
    assert frames[1][0] == b"D"
    (n_vals,) = _struct.unpack("!H", frames[1][1][:2])
    assert n_vals == 2


def test_alias_rewrite_matches_by_inner_column_name_not_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alias rewrite must match by inner column name, not SELECT position.

    The CFL planner groups measures by their source fact object so the
    compiled column order can differ from the user's SELECT order.
    Renaming by position would put Tableau's alias for ``Total Sales``
    onto the column that actually contains ``Total Returns`` data —
    surfacing as the swapped-column bug Tableau showed in v2.5.0
    pre-release testing. Match by name so the rename is
    order-independent.
    """

    # User SELECT order: Dim, Revenue, Order Count.
    # Compiler returns: Dim, Order Count, Revenue (simulates CFL re-ordering).
    def fake_execute(_sql: str, **_: Any) -> ExecutionResult:
        return ExecutionResult(
            columns=[
                ColumnMeta(name="Customer Country", type_hint="string"),
                ColumnMeta(name="Order Count", type_hint="number"),
                ColumnMeta(name="Total Revenue", type_hint="number"),
            ],
            raw_rows=[["DE", 10, 100], ["US", 20, 200]],
            row_count=2,
        )

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    user_sql = (
        'SELECT CAST("Customer Country" AS TEXT) AS "Customer Country", '
        'SUM("Total Revenue") AS "sum:Total Revenue:ok", '
        'COUNT("Order Count") AS "cnt:Order Count:ok" '
        "FROM commerce GROUP BY 1"
    )
    reply = asyncio.run(router.handle(user_sql, database="commerce"))
    frames = _parse_frames(reply)
    _, desc = frames[0]
    names: list[str] = []
    offset = 2
    for _ in range(3):
        end = desc.index(b"\x00", offset)
        names.append(desc[offset:end].decode("utf-8"))
        offset = end + 1 + 18
    # Column order matches the executor's output. Names match by inner
    # column name — the Order Count column gets the Order Count alias
    # even though it came before Revenue in the executor's output,
    # opposite to the user's SELECT order.
    assert names == [
        "Customer Country",
        "cnt:Order Count:ok",
        "sum:Total Revenue:ok",
    ]


def test_translator_error_surfaces_as_error_response(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    # Reference a column the model doesn't expose — the translator will
    # reject it before we ever call execute_sql.
    def fake_execute(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        raise AssertionError("execute_sql must not be called on translation failure")

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    reply = asyncio.run(
        router.handle('SELECT "Nonexistent Column" FROM commerce', database="commerce")
    )
    frames = _parse_frames(reply)
    assert [t for t, _ in frames] == [b"E"]


def test_execution_unavailable_surfaces_as_57p03(monkeypatch: pytest.MonkeyPatch) -> None:
    from orionbelt.service.db_executor import ExecutionUnavailableError

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def fake_execute(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        raise ExecutionUnavailableError("driver missing")

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    reply = asyncio.run(
        router.handle('SELECT "Customer Country" FROM commerce', database="commerce")
    )
    frames = _parse_frames(reply)
    assert frames[0][0] == b"E"
    assert b"C57P03\x00" in frames[0][1]


@pytest.mark.parametrize(
    ("error", "sqlstate"),
    [
        ("SignInRequiredError", b"28000"),
        ("SignInRefusedError", b"28000"),
        ("SignInUnavailableError", b"57P03"),
    ],
)
def test_a_data_source_sign_in_failure_is_an_authorization_error(
    monkeypatch: pytest.MonkeyPatch, error: str, sqlstate: bytes
) -> None:
    # A source that logs in as the user and could not: a sign-in problem
    # (28000), or its sign-in service unreachable (57P03), not a query failure.
    from orionbelt.service import user_login

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def fake_execute(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        raise getattr(user_login, error)("needs the signed-in user")

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    reply = asyncio.run(
        router.handle('SELECT "Customer Country" FROM commerce', database="commerce")
    )
    frames = _parse_frames(reply)
    assert frames[0][0] == b"E"
    assert b"C" + sqlstate + b"\x00" in frames[0][1]
    assert b"needs the signed-in user" in frames[0][1]


def test_execution_error_surfaces_as_22000(monkeypatch: pytest.MonkeyPatch) -> None:
    from orionbelt.service.db_executor import ExecutionError

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def fake_execute(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        raise ExecutionError("syntax error at the end of input")

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    reply = asyncio.run(
        router.handle('SELECT "Customer Country" FROM commerce', database="commerce")
    )
    frames = _parse_frames(reply)
    assert frames[0][0] == b"E"
    assert b"C22000\x00" in frames[0][1]


def test_uses_default_dialect_when_compiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default_dialect set at router construction is passed through."""

    mgr, _ = _make_manager_with_model()
    router = SemanticRouter(session_manager=mgr, default_dialect="postgres")
    seen: dict[str, Any] = {}

    def fake_execute(sql: str, *, dialect: str, **_: Any) -> ExecutionResult:
        seen["dialect"] = dialect
        return _stub_execute_two_rows()

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)
    asyncio.run(router.handle('SELECT "Customer Country" FROM commerce', database="commerce"))
    assert seen["dialect"] == "postgres"


# ---------------------------------------------------------------------------
# COLLATE-annotation stripping — Dremio's pgjdbc adds ``COLLATE "C"`` to
# every text column in pushdown SQL. The OBSQL translator only accepts
# bare identifiers, so the router strips it before delegating.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_sql", "expected"),
    [
        # Dremio's exact pushdown shape — quoted "C" collation on a column ref.
        (
            'SELECT "t"."col" COLLATE "C" FROM t',
            'SELECT "t"."col" FROM t',
        ),
        # Bare identifier collation (Postgres default style).
        (
            "SELECT name COLLATE default FROM t",
            "SELECT name FROM t",
        ),
        # Schema-qualified collation (psql's pg_catalog.default form).
        (
            "SELECT name COLLATE pg_catalog.default FROM t",
            "SELECT name FROM t",
        ),
        # Multiple annotations in one statement.
        (
            'SELECT a COLLATE "C", b COLLATE "C" FROM t WHERE c COLLATE "C" = \'x\'',
            "SELECT a, b FROM t WHERE c = 'x'",
        ),
        # Lower-case keyword.
        (
            'SELECT a collate "C" FROM t',
            "SELECT a FROM t",
        ),
        # No-op when there is no COLLATE.
        (
            "SELECT a FROM t",
            "SELECT a FROM t",
        ),
    ],
)
def test_strip_collate_annotations(input_sql: str, expected: str) -> None:
    assert _strip_collate_annotations(input_sql) == expected


# ---------------------------------------------------------------------------
# FETCH/OFFSET → LIMIT/OFFSET rewrite — Dremio emits the SQL-standard
# pagination shape; the OBSQL translator only accepts ``LIMIT n``.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_sql", "expected"),
    [
        # Dremio's exact pushdown shape — bare FETCH NEXT.
        (
            "SELECT a FROM t FETCH NEXT 5 ROWS ONLY",
            "SELECT a FROM t LIMIT 5",
        ),
        # FETCH FIRST is the other SQL-standard alias.
        (
            "SELECT a FROM t FETCH FIRST 10 ROWS ONLY",
            "SELECT a FROM t LIMIT 10",
        ),
        # OFFSET m ROWS FETCH NEXT n ROWS ONLY → LIMIT n OFFSET m.
        (
            "SELECT a FROM t OFFSET 20 ROWS FETCH NEXT 5 ROWS ONLY",
            "SELECT a FROM t LIMIT 5 OFFSET 20",
        ),
        # Standalone OFFSET m ROWS → OFFSET m (no LIMIT).
        (
            "SELECT a FROM t OFFSET 20 ROWS",
            "SELECT a FROM t OFFSET 20",
        ),
        # Lower-case keywords.
        (
            "select a from t fetch next 3 rows only",
            "select a from t LIMIT 3",
        ),
        # No-op when there's no FETCH/OFFSET ROWS.
        (
            "SELECT a FROM t LIMIT 5",
            "SELECT a FROM t LIMIT 5",
        ),
    ],
)
def test_rewrite_fetch_to_limit(input_sql: str, expected: str) -> None:
    assert _rewrite_fetch_to_limit(input_sql) == expected


@pytest.mark.parametrize(
    "input_sql,expected",
    [
        # Bare OBSQL — pass through unchanged.
        (
            'SELECT "Region" FROM "commerce" LIMIT 5',
            'SELECT "Region" FROM "commerce" LIMIT 5',
        ),
        # 2-part: pgjdbc / DBeaver pushdown shape.
        (
            'SELECT "Region", "Sales" FROM "commerce"."model" LIMIT 5',
            'SELECT "Region", "Sales" FROM "commerce" LIMIT 5',
        ),
        # 3-part: Tableau / Dremio Postgres-source pushdown shape.
        (
            'SELECT "Region", "Sales" FROM "orionbelt"."commerce"."model" LIMIT 5',
            'SELECT "Region", "Sales" FROM "commerce" LIMIT 5',
        ),
        # 3-part with table-alias-qualified column refs (Tableau).
        (
            'SELECT "model"."Region" FROM "orionbelt"."commerce"."model" LIMIT 5',
            'SELECT "Region" FROM "commerce" LIMIT 5',
        ),
        # JOIN form, both legs 3-part.
        (
            'SELECT * FROM "orionbelt"."a"."model" x JOIN "orionbelt"."b"."model" y ON x.k = y.k',
            'SELECT * FROM "a" x JOIN "b" y ON x.k = y.k',
        ),
    ],
)
def test_unwrap_model_qualifier(input_sql: str, expected: str) -> None:
    assert _unwrap_model_qualifier(input_sql) == expected


# Dremio's Postgres-source connector wraps the virtual ``model`` table in a
# trivial derived table and lifts WHERE / ORDER BY / FETCH to the outer query.
# _flatten_federation_subquery must collapse that wrapper so the OBSQL
# translator (which rejects subqueries) accepts the flattened result.
_DREMIO_PUSHDOWN = (
    'SELECT "Country Name", "Total Sales" '
    'FROM (SELECT "model"."Country Name" COLLATE "C", "model"."Total Sales" '
    'FROM "commerce"."model") AS "model" '
    'WHERE ("Total Sales" > 1000000) '
    'ORDER BY "Total Sales" DESC FETCH NEXT 5 ROWS ONLY'
)


def test_flatten_federation_subquery_collapses_dremio_wrapper() -> None:
    flat = _flatten_federation_subquery(_DREMIO_PUSHDOWN)
    # No derived table survives; the model table is the direct FROM target.
    assert "FROM (" not in flat.upper()
    assert '"commerce"."model"' in flat
    # The outer WHERE / ORDER BY survive the collapse.
    assert "WHERE" in flat.upper() and "ORDER BY" in flat.upper()
    # Re-rendering must NOT inject an explicit null ordering the client never
    # sent (the postgres generator adds ``NULLS LAST`` to a plain DESC, which
    # the translator would capture and change top-N for nullable measures).
    assert "NULLS" not in flat.upper()


def test_flatten_then_normalize_is_translatable() -> None:
    """The fully normalized Dremio pushdown is plain OBSQL the translator takes."""

    norm = _normalize_for_obsql(_DREMIO_PUSHDOWN)
    assert "FROM (" not in norm.upper()
    assert "COLLATE" not in norm.upper()
    assert "FETCH" not in norm.upper()
    assert "LIMIT 5" in norm.upper()


@pytest.mark.parametrize(
    "sql",
    [
        # Plain semantic query — no wrapper, must pass through untouched.
        'SELECT "Region", "Sales" FROM "commerce" LIMIT 10',
        # Genuinely nested subquery that is NOT our pushdown shape — must be
        # left alone so the translator still rejects it.
        "SELECT x FROM (SELECT y FROM (SELECT 1)) t",
        # Derived table whose base is not the ``model`` table — not ours.
        'SELECT a FROM (SELECT a FROM "other"."table") t',
    ],
)
def test_flatten_federation_subquery_leaves_non_matching_sql_unchanged(sql: str) -> None:
    assert _flatten_federation_subquery(sql) == sql


# When the saved Dremio view (a VDS over the source) itself carries
# ``ORDER BY ... LIMIT``, Dremio keeps those clauses INSIDE the derived table
# rather than on the outer query. The flattener must hoist them out so the
# OBSQL translator (no subqueries) still accepts the result.
_DREMIO_VIEW_PUSHDOWN = (
    'SELECT "Country Name", "Total Sales" '
    'FROM (SELECT "model"."Country Name" COLLATE "C", "model"."Total Sales" '
    'FROM "commerce"."model" '
    'ORDER BY "model"."Total Sales" DESC FETCH NEXT 5 ROWS ONLY) AS "model"'
)


def test_flatten_hoists_inner_order_and_limit() -> None:
    flat = _flatten_federation_subquery(_DREMIO_VIEW_PUSHDOWN)
    assert "FROM (" not in flat.upper()
    assert '"commerce"."model"' in flat
    # The inner ORDER BY / FETCH must survive, hoisted to the outer query.
    assert "ORDER BY" in flat.upper()
    assert "FETCH" in flat.upper() or "LIMIT" in flat.upper()
    assert "NULLS" not in flat.upper()
    # Fully normalized, it is plain OBSQL the translator accepts.
    norm = _normalize_for_obsql(_DREMIO_VIEW_PUSHDOWN)
    assert "FROM (" not in norm.upper()
    assert "LIMIT 5" in norm.upper()


# Filtering a saved view from outside nests deeper: Dremio wraps the view body
# in an inner derived table, puts the filter in a middle one, and (for an
# equality on a dimension) constant-folds the projected dimension into a literal.
_DREMIO_VIEW_MEASURE_FILTER = (
    'SELECT "Channel Name", "Total Sales", "Average Sale" '
    'FROM (SELECT "Channel Name" AS "Channel Name", "Total Sales" AS "Total Sales", '
    '"Average Sale" AS "Average Sale" '
    'FROM (SELECT "model"."Channel Name" COLLATE "C", "model"."Total Sales", '
    '"model"."Average Sale" FROM "commerce"."model") AS "model" '
    'WHERE ("Total Sales" > 1000000)) AS "model" '
    'ORDER BY "model"."Total Sales"'
)
_DREMIO_VIEW_DIM_EQUALITY = (
    'SELECT CAST(\'B2B\' COLLATE "C" AS VARCHAR(65536)) AS "Channel Name", '
    '"Total Sales", "Average Sale" '
    'FROM (SELECT "Channel Name" AS "Channel Name", "Total Sales" AS "Total Sales", '
    '"Average Sale" AS "Average Sale" '
    'FROM (SELECT "model"."Channel Name" COLLATE "C", "model"."Total Sales", '
    '"model"."Average Sale" FROM "commerce"."model") AS "model" '
    'WHERE ("Channel Name" = \'B2B\' COLLATE "C")) AS "model" '
    'ORDER BY "model"."Total Sales"'
)


def test_flatten_double_nested_measure_filter() -> None:
    """A measure/metric filter on a view nests twice with bare projections."""

    norm = _normalize_for_obsql(_DREMIO_VIEW_MEASURE_FILTER)
    assert "FROM (" not in norm.upper()
    assert "TOTAL SALES" in norm.upper() and "> 1000000" in norm
    assert "ORDER BY" in norm.upper()


def test_flatten_constant_folded_dimension_equality() -> None:
    """A ``WHERE dim = value`` on a view is constant-folded by Dremio; the
    literal projection must map back to the bare dimension + the equality."""

    norm = _normalize_for_obsql(_DREMIO_VIEW_DIM_EQUALITY)
    assert "FROM (" not in norm.upper()
    assert "CAST(" not in norm.upper()  # the literal projection is gone
    assert '"Channel Name"' in norm
    assert "= 'B2B'" in norm  # the folded equality is recovered as a filter


def test_flatten_collapses_cast_projections() -> None:
    """When the source columns are DECIMAL, Dremio wraps pushed-down columns in
    ``CAST(... AS DECIMAL(p,s))``. The flattener must look through the casts to
    the bare columns (the semantic layer re-derives the type)."""

    sql = (
        'SELECT "Product Category", "Total Sales" '
        'FROM (SELECT CAST("model"."Product Category" AS VARCHAR) AS "Product Category", '
        'CAST("model"."Total Sales" AS DECIMAL(38,6)) AS "Total Sales" '
        'FROM "commerce"."model" ORDER BY "model"."Total Sales" DESC FETCH NEXT 5 ROWS ONLY) '
        'AS "model"'
    )
    norm = _normalize_for_obsql(sql)
    assert "FROM (" not in norm.upper()
    assert "CAST(" not in norm.upper()
    assert '"Total Sales"' in norm
    assert "LIMIT 5" in norm.upper()


def test_flatten_bails_outer_filter_over_inner_limit() -> None:
    """An outer WHERE/ORDER over an inner LIMIT (e.g. filtering a top-N view's
    output) must NOT be hoisted below the limit — that would change results.
    The flattener bails so the translator rejects the genuine subquery."""

    # Outer WHERE over a top-5 view body.
    where_over_limit = (
        'SELECT "Country Name", "Total Sales" '
        'FROM (SELECT "model"."Country Name", "model"."Total Sales" '
        'FROM "commerce"."model" ORDER BY "model"."Total Sales" DESC FETCH NEXT 5 ROWS ONLY) '
        'AS "model" WHERE ("Country Name" = \'Singapore\')'
    )
    assert _flatten_federation_subquery(where_over_limit) == where_over_limit

    # Outer ORDER over a top-5 view body.
    order_over_limit = (
        'SELECT "Country Name", "Total Sales" '
        'FROM (SELECT "model"."Country Name", "model"."Total Sales" '
        'FROM "commerce"."model" FETCH NEXT 5 ROWS ONLY) AS "model" '
        'ORDER BY "Country Name"'
    )
    assert _flatten_federation_subquery(order_over_limit) == order_over_limit


def test_flatten_bails_when_inner_and_outer_both_order() -> None:
    """If the outer ALSO orders/limits, merging would change results — bail."""

    sql = (
        'SELECT "Country Name", "Total Sales" '
        'FROM (SELECT "model"."Country Name", "model"."Total Sales" '
        'FROM "commerce"."model" ORDER BY "model"."Total Sales" DESC LIMIT 5) AS "model" '
        'ORDER BY "Country Name" LIMIT 3'
    )
    assert _flatten_federation_subquery(sql) == sql


class TestPgwireReconcilesWithoutACache:
    """Reconciliation is a property of the surface, not of whether a cache is
    attached. ``start_pgwire(cache=None)`` is allowed and the tests use it, and
    that path executed straight through - so a declared boolean came back as
    OID 701 with values 1/0 on exactly the configuration with no cache.
    """

    def test_the_no_cache_branch_reconciles(self) -> None:
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[2] / "src" / "orionbelt"
        source = (root / "pgwire" / "router.py").read_text()
        after_else = source.split("result = execute_sql(")[1]
        assert "reconcile_to_declared" in after_else[:500], "the no-cache path must reconcile too"

    def test_both_branches_use_the_same_declared_types(self) -> None:
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[2] / "src" / "orionbelt"
        source = (root / "pgwire" / "router.py").read_text()
        assert source.count("declared_arrow_types(target.model, query)") >= 3


class TestCountingRowsThroughAnEmptyProjection:
    """``SELECT count(*) FROM <model>`` from DuckDB's ``postgres`` extension.

    It never sends the ``count``. It asks for a projection of nothing -
    ``SELECT NULL FROM t`` - and counts the rows that come back. Read as
    ordinary OBSQL that is a literal projection, which the translator rejects,
    so every count over a model failed with a message about bare column
    references.
    """

    def test_a_null_projection_is_recognised(self) -> None:
        assert null_projection_arity('SELECT NULL FROM "commerce"."model"') == 1
        assert null_projection_arity("SELECT NULL, NULL FROM t") == 2

    def test_a_real_projection_is_not(self) -> None:
        assert null_projection_arity('SELECT "Total Revenue" FROM t') is None
        assert null_projection_arity("SELECT NULL, x FROM t") is None

    def test_a_table_less_select_null_is_not(self) -> None:
        """It has no model to count, and the catalog gate already answers it.

        Worth pinning: the ``from`` arg was renamed to ``from_`` in sqlglot 30,
        and reading the old key makes *every* SELECT look table-less - which
        would answer a count with no rows instead of declining to answer.
        """
        assert null_projection_arity("SELECT NULL") is None

    def test_unparseable_sql_is_not(self) -> None:
        assert null_projection_arity("SELECT NULL FROM (((") is None

    def test_the_rewrite_selects_the_whole_model_and_keeps_the_filter(self) -> None:
        """Every column, because the count has to agree with ``SELECT *``."""
        mgr, model_id = _make_manager_with_model()
        try:
            model = mgr.get_or_create_named("commerce").get_model(model_id)
            rewritten = project_the_whole_model(
                'SELECT NULL FROM "commerce"."model" WHERE "Customer Country" = \'US\'',
                model,
            )
            assert rewritten is not None
            for name in (*model.dimensions, *model.effective_measures, *model.metrics):
                assert f'"{name}"' in rewritten
            assert "NULL" not in rewritten
            assert "'US'" in rewritten
        finally:
            mgr.stop()

    def test_the_rewrite_keeps_the_measures_that_anchor_the_grain(self) -> None:
        """The measures are not decoration; they decide what is counted.

        A dimension-only query needs no fact table, so the compiler picks a
        different base object and a narrower join scope, and a dimension value
        with no facts behind it becomes a row that ``SELECT *`` would never
        return. Pinned as a column-set identity here; the row-count difference
        it causes needs a warehouse holding such a value, and is covered in the
        DuckDB client suite.
        """
        mgr, model_id = _make_manager_with_model()
        try:
            model = mgr.get_or_create_named("commerce").get_model(model_id)
            assert model.effective_measures, "fixture must expose measures"
            rewritten = project_the_whole_model("SELECT NULL FROM t", model)
            assert rewritten is not None
            for name in model.effective_measures:
                assert f'"{name}"' in rewritten
        finally:
            mgr.stop()

    def test_a_model_with_no_columns_is_left_to_the_translator(self) -> None:
        """Better a clear rejection than a count of a grain we invented."""
        mgr, model_id = _make_manager_with_model()
        try:
            model = mgr.get_or_create_named("commerce").get_model(model_id).model_copy(deep=True)
            model.dimensions = {}
            model.measures = {}
            model.metrics = {}
            # ``effective_measures`` synthesizes a row count per countable data
            # object, so clearing ``measures`` is not enough to empty it.
            model.data_objects = {}
            assert not model.effective_measures
            assert project_the_whole_model("SELECT NULL FROM t", model) is None
        finally:
            mgr.stop()


def test_a_column_with_a_value_without_binary_form_goes_out_as_text() -> None:
    """Announced binary, sent text: the review of #513 found it for intervals."""
    from datetime import date, timedelta

    result = ExecutionResult(
        columns=[
            ColumnMeta(name="d", type_hint="datetime"),
            ColumnMeta(name="span", type_hint="datetime"),
        ],
        raw_rows=[[date(2024, 1, 1), timedelta(days=2)]],
        row_count=1,
    )
    frames = _parse_frames(_encode_result(result, (1,)))
    row_description = frames[0][1]
    formats = []
    pos = 2
    for _ in range(2):
        pos = row_description.index(b"\x00", pos) + 1
        formats.append(struct.unpack("!h", row_description[pos + 16 : pos + 18])[0])
        pos += 18
    assert formats == [1, 0]


def test_canned_select_1_honours_a_binary_request() -> None:
    """pgjdbc server-prepares ``SELECT 1`` and reads binary int4 (review of #513)."""
    from orionbelt.pgwire.canned import match_canned

    canned = match_canned("SELECT 1")
    assert canned is not None
    assert _canned_in_requested_formats(canned, ()) == canned
    frames = _parse_frames(_canned_in_requested_formats(canned, (1,)))
    assert [t for t, _ in frames] == [b"T", b"D", b"C"]
    row_description, data_row = frames[0][1], frames[1][1]
    name_end = row_description.index(b"\x00", 2)
    assert struct.unpack("!h", row_description[name_end + 17 : name_end + 19])[0] == 1
    assert data_row[2:] == struct.pack("!i", 4) + struct.pack("!i", 1)


@pytest.mark.parametrize(
    ("order", "nulls"),
    [
        ("ASC NULLS FIRST", "first"),  # the generic default: was dropped (review of #514)
        ("DESC NULLS LAST", "last"),  # likewise
        ("ASC", "last"),  # Postgres defaults
        ("DESC", "first"),
    ],
)
def test_federation_flatten_keeps_the_null_placement(order: str, nulls: str) -> None:
    """Dremio's pushed-down wrapper must keep an explicit placement through flattening."""
    from orionbelt.compiler.sql_translator import translate_sql_to_query
    from orionbelt.parser.loader import TrackedLoader
    from orionbelt.parser.resolver import ReferenceResolver

    raw, source = TrackedLoader().load_string(SAMPLE_MODEL_YAML)
    model, _ = ReferenceResolver().resolve(raw, source)
    wrapped = (
        'SELECT "Customer Country", "Total Revenue" FROM '
        '(SELECT "model"."Customer Country", "model"."Total Revenue" '
        'FROM "commerce"."model") AS "model" '
        f'ORDER BY "Total Revenue" {order} FETCH NEXT 1 ROWS ONLY'
    )
    normalized = _normalize_for_obsql(wrapped)
    assert "FROM (" not in normalized
    q = translate_sql_to_query(normalized, model)
    assert q.order_by[0].nulls is not None
    assert q.order_by[0].nulls.value == nulls


def test_temp_table_writes_answer_with_postgres_command_tags() -> None:
    """No rows for writes: a client that described them (NoData) rejects rows.

    pgjdbc's ``SELECT ... INTO "#temp"`` with ``prepareThreshold=-1`` failed
    with "Received resultset tuples, but no field structure for them".
    """
    mgr = SessionManager()
    mgr.get_or_create_named("commerce").load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def run(sql: str) -> list[tuple[bytes, bytes]]:
        return _parse_frames(asyncio.run(router.handle(sql, database="commerce")))

    steps = [
        ('CREATE TEMPORARY TABLE "#Tableau_tag" ("a" INTEGER)', b"CREATE TABLE"),
        ('INSERT INTO "#Tableau_tag" VALUES (1), (2)', b"INSERT 0 2"),
        (
            'SELECT a INTO TEMP TABLE "#Tableau_tag_copy" FROM "#Tableau_tag" WHERE a > 0',
            b"SELECT 2",
        ),
        ('CREATE TEMPORARY TABLE "#Tableau_tag_as" AS SELECT 1 AS a', b"SELECT 1"),
        ('DROP TABLE "#Tableau_tag"', b"DROP TABLE"),
    ]
    for sql, tag in steps:
        frames = run(sql)
        assert frames == [(b"C", tag + b"\x00")], (sql, frames)
    # A read still returns its rows.
    assert [t for t, _ in run('SELECT a FROM "#Tableau_tag_copy"')] == [b"T", b"D", b"D", b"C"]


def test_reads_and_returning_keep_their_rows() -> None:
    """Only a plain write turns into a tag (review of #516)."""
    mgr = SessionManager()
    mgr.get_or_create_named("commerce").load_model(SAMPLE_MODEL_YAML)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

    def run(sql: str) -> list[tuple[bytes, bytes]]:
        return _parse_frames(asyncio.run(router.handle(sql, database="commerce")))

    # A read whose column happens to be called "Count" (crashed the router).
    frames = run("SELECT 'abc' AS \"Count\"")
    assert [t for t, _ in frames] == [b"T", b"D", b"C"]
    assert b"abc" in frames[1][1]
    run('CREATE TEMPORARY TABLE "#Tableau_ret" ("id" INTEGER)')
    frames = run('INSERT INTO "#Tableau_ret" VALUES (7) RETURNING id')
    assert [t for t, _ in frames] == [b"T", b"D", b"C"]
    assert b"7" in frames[1][1]


class TestTheModelTable:
    """``"<model>"."model"`` is the table the catalog announced; reading it
    with ``SELECT *`` returns its columns, and a row count is refused."""

    def test_select_star_reads_every_announced_column(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr, model_id = _make_manager_with_model()
        compiled: list[str] = []

        def fake_execute(sql: str, **_kwargs: Any) -> ExecutionResult:
            compiled.append(sql)
            return ExecutionResult(columns=[], raw_rows=[], row_count=0)

        monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)
        router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
        try:
            model = mgr.get_or_create_named("commerce").get_model(model_id)
            reply = asyncio.run(
                router.handle('SELECT * FROM "commerce"."model"', database="commerce")
            )
            assert b"E" not in [t for t, _ in _parse_frames(reply)]
            assert len(compiled) == 1
            for name in model_table_columns(model):
                assert f'AS "{name}"' in compiled[0]
        finally:
            mgr.stop()

    def test_fetch_first_reads_the_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``FETCH FIRST n ROWS ONLY`` is a ``Fetch`` node, not a ``Limit``;
        the probe check read it as one, raised, and the client's connection
        was closed."""
        mgr, _ = _make_manager_with_model()
        compiled: list[str] = []

        def fake_execute(sql: str, **_kwargs: Any) -> ExecutionResult:
            compiled.append(sql)
            return ExecutionResult(columns=[], raw_rows=[], row_count=0)

        monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)
        router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
        try:
            reply = asyncio.run(
                router.handle(
                    'SELECT * FROM "commerce"."model" FETCH FIRST 1 ROW ONLY',
                    database="commerce",
                )
            )
            assert b"E" not in [t for t, _ in _parse_frames(reply)]
            assert len(compiled) == 1
            assert "LIMIT 1" in compiled[0]
        finally:
            mgr.stop()

    def test_a_row_count_is_refused_with_the_count_measures(self) -> None:
        mgr, _ = _make_manager_with_model()
        router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
        try:
            reply = asyncio.run(
                router.handle('SELECT count(*) FROM "commerce"."model"', database="commerce")
            )
            frames = _parse_frames(reply)
            assert [t for t, _ in frames] == [b"E"]
            assert b'"Order Count"' in frames[0][1]
        finally:
            mgr.stop()
