# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The zone a request names is written into its SQL, on REST and the Postgres wire.

The CLI's ``--timezone`` is in ``test_cli.py`` and Flight SQL's
``x-obsl-timezone`` header in the Flight extension's tests. Without one, the
query is in the model's ``queryTimezone``, else its ``defaultTimezone``, else
UTC (``test_zoned_period.py``).
"""

from __future__ import annotations

import asyncio
import contextvars
import struct
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from orionbelt.api.app import create_app
from orionbelt.api.deps import init_session_manager, reset_session_manager
from orionbelt.models.semantic import requested_zone
from orionbelt.pgwire.canned import match_canned
from orionbelt.pgwire.router import SemanticRouter
from orionbelt.pgwire.session import begin_connection, connection_settings
from orionbelt.service.db_executor import ColumnMeta, ExecutionResult
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings

MODEL = """\
version: 1.0
name: zoned
settings: {queryTimezone: Asia/Tokyo}
dataObjects:
  Events:
    code: events
    columns:
      Event: {code: id, abstractType: string, primaryKey: true}
      At: {code: at, abstractType: timestamp_tz}
dimensions:
  Day: {dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: day}
measures:
  Events: {columns: [{dataObject: Events, column: Event}], aggregation: count}
"""
QUERY = {"select": {"dimensions": ["Day"], "measures": ["Events"]}}


def _read_in(zone: str) -> str:
    return f"""("Events"."at" AT TIME ZONE '{zone}')"""


@pytest.mark.parametrize(
    ("asked", "zone"),
    [("Europe/Berlin", "Europe/Berlin"), ("europe/berlin", "Europe/Berlin"), (" UTC ", "UTC")],
)
def test_a_zone_is_read_as_iana_spells_it(asked: str, zone: str) -> None:
    assert requested_zone(asked) == zone


@pytest.mark.parametrize("asked", ["Mars/Base", "+02:00", "-7", "CEST", "UTC'; DROP TABLE x"])
def test_anything_else_is_refused(asked: str) -> None:
    """It is written into the SQL, so only a zone's name gets there."""
    with pytest.raises(ValueError, match="IANA time zone"):
        requested_zone(asked)


# -- REST ---------------------------------------------------------------------


@pytest.fixture
async def session() -> Any:
    settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
    app = create_app(settings=settings)
    init_session_manager(SessionManager(cleanup_interval=9999))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            sid = (await c.post("/v1/sessions")).json()["session_id"]
            loaded = await c.post(f"/v1/sessions/{sid}/models", json={"model_yaml": MODEL})
            assert loaded.status_code == 201, loaded.text
            yield c, sid, loaded.json()["model_id"]
    finally:
        reset_session_manager()


@pytest.mark.parametrize(
    ("asked", "zone"), [(None, "Asia/Tokyo"), ("europe/berlin", "Europe/Berlin")]
)
async def test_rest_compiles_in_the_requested_zone(
    session: Any, asked: str | None, zone: str
) -> None:
    """Over the model's queryTimezone, in the query and the OBSQL forms."""
    client, sid, model_id = session
    params = {"timezone": asked} if asked else {}
    body = {"model_id": model_id, "query": QUERY, "dialect": "duckdb"}
    compiled = await client.post(f"/v1/sessions/{sid}/query/sql", json=body, params=params)
    assert compiled.status_code == 200, compiled.text
    assert f"AT TIME ZONE '{zone}'" in compiled.json()["sql"]
    obsql = {"model_id": model_id, "sql": 'SELECT "Day", "Events" FROM zoned', "dialect": "duckdb"}
    translated = await client.post(
        f"/v1/sessions/{sid}/query/semantic-ql/compile", json=obsql, params=params
    )
    assert translated.status_code == 200, translated.text
    assert f"AT TIME ZONE '{zone}'" in translated.json()["sql"]


async def test_rest_refuses_a_zone_it_does_not_know(session: Any) -> None:
    client, sid, model_id = session
    body = {"model_id": model_id, "query": QUERY, "dialect": "duckdb"}
    for path in ("query/sql", "query/plan"):
        response = await client.post(
            f"/v1/sessions/{sid}/{path}", json=body, params={"timezone": "Mars/Base"}
        )
        assert response.status_code == 400, path
        assert "IANA time zone" in response.text


async def test_rest_shortcut_compiles_in_the_requested_zone(session: Any) -> None:
    client, _, _ = session
    compiled = await client.post(
        "/v1/query/sql", json=QUERY, params={"dialect": "duckdb", "timezone": "America/Chicago"}
    )
    assert compiled.status_code == 200, compiled.text
    assert "AT TIME ZONE 'America/Chicago'" in compiled.json()["sql"]


# -- Postgres wire ------------------------------------------------------------


def _in_a_connection(run: Callable[[], Any]) -> Any:
    """*run* as one connection's task runs: with its own settings bound."""

    def connected() -> Any:
        begin_connection()
        return run()

    return contextvars.copy_context().run(connected)


def _frames(reply: bytes) -> list[tuple[bytes, bytes]]:
    frames, offset = [], 0
    while offset < len(reply):
        (length,) = struct.unpack("!I", reply[offset + 1 : offset + 5])
        frames.append((reply[offset : offset + 1], reply[offset + 5 : offset + 1 + length]))
        offset += 1 + length
    return frames


def _shown(reply: bytes) -> str:
    (_, row) = next(frame for frame in _frames(reply) if frame[0] == b"D")
    (length,) = struct.unpack("!I", row[2:6])
    return row[6 : 6 + length].decode()


@pytest.mark.parametrize(
    "sql",
    [
        "SET TIME ZONE 'Europe/Berlin'",
        "set time zone 'europe/berlin';",
        "SET SESSION TIME ZONE 'Europe/Berlin'",
        "SET timezone = 'Europe/Berlin'",
        "SET timezone TO 'Europe/Berlin'",
        "SET \"TimeZone\" TO 'Europe/Berlin'",
    ],
)
def test_set_time_zone_is_the_connection_s(sql: str) -> None:
    def run() -> tuple[str | None, str]:
        reply = match_canned(sql)
        assert reply is not None and _frames(reply)[-1][0] == b"C"
        return connection_settings().timezone, _shown(match_canned("SHOW timezone") or b"")

    assert _in_a_connection(run) == ("Europe/Berlin", "Europe/Berlin")


@pytest.mark.parametrize(
    "back",
    [
        "SET TIME ZONE DEFAULT",
        "SET TIME ZONE LOCAL",
        "SET timezone TO DEFAULT",
        "RESET timezone",
        "RESET TIME ZONE",
        "RESET ALL",
        "DISCARD ALL",
    ],
)
def test_the_model_s_zone_again(back: str) -> None:
    def run() -> tuple[str | None, str]:
        match_canned("SET TIME ZONE 'Asia/Tokyo'")
        assert match_canned(back) is not None
        return connection_settings().timezone, _shown(match_canned("SHOW TIME ZONE") or b"")

    assert _in_a_connection(run) == (None, "UTC")


def test_set_local_lasts_for_no_transaction() -> None:
    """OBSL keeps none, as Postgres outside a transaction block."""

    def run() -> str | None:
        match_canned("SET LOCAL TIME ZONE 'Asia/Tokyo'")
        return connection_settings().timezone

    assert _in_a_connection(run) is None


@pytest.mark.parametrize("value", ["'Mars/Base'", "-7", "INTERVAL '+02:00' HOUR TO MINUTE"])
def test_a_zone_pgwire_does_not_know_is_refused(value: str) -> None:
    def run() -> tuple[bytes, str | None]:
        match_canned("SET TIME ZONE 'Asia/Tokyo'")
        reply = match_canned(f"SET TIME ZONE {value}") or b""
        return reply, connection_settings().timezone

    reply, kept = _in_a_connection(run)
    (tag, body) = _frames(reply)[0]
    assert tag == b"E" and b"C22023\x00" in body
    assert kept == "Asia/Tokyo"


def test_each_connection_has_its_own_zone() -> None:
    assert _in_a_connection(lambda: match_canned("SET TIME ZONE 'Asia/Tokyo'")) is not None
    assert _in_a_connection(lambda: connection_settings().timezone) is None
    assert connection_settings().timezone is None


@pytest.mark.parametrize(
    ("asked", "zone"), [(None, "Asia/Tokyo"), ("'America/Chicago'", "America/Chicago")]
)
def test_pgwire_compiles_in_the_connection_s_zone(
    monkeypatch: pytest.MonkeyPatch, asked: str | None, zone: str
) -> None:
    mgr = SessionManager()
    mgr.get_or_create_named("zoned").load_model(MODEL)
    router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")
    sent: list[str] = []
    labeled: list[dict[str, Any]] = []

    def fake_execute(sql: str, **asked: Any) -> ExecutionResult:
        sent.append(sql)
        labeled.append(asked)
        return ExecutionResult(
            columns=[ColumnMeta(name="Day", type_hint="string"), ColumnMeta("Events", "number")],
            raw_rows=[],
            row_count=0,
        )

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", fake_execute)

    def run() -> None:
        if asked:
            asyncio.run(router.handle(f"SET TIME ZONE {asked}", database="zoned"))
        asyncio.run(router.handle('SELECT "Day", "Events" FROM zoned', database="zoned"))

    _in_a_connection(run)
    mgr.stop()
    assert len(sent) == 1 and _read_in(zone) in sent[0]
    # Labeled with that zone, as REST labels it, not the database session's.
    assert labeled[0]["tz"] == ZoneInfo(zone)
    assert labeled[0]["override_db_tz"] is True


def test_a_pgwire_cache_hit_keeps_the_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hit is labeled as the run that stored it, in the zone its SQL is in."""
    import pyarrow as pa

    from orionbelt.api.query_cache import CachedExecution

    mgr = SessionManager()
    mgr.get_or_create_named("zoned").load_model(MODEL)
    router = SemanticRouter(
        session_manager=mgr, default_dialect="duckdb", cache=object(), cache_config=object()
    )
    hit = CachedExecution(
        cached=True,
        cache_key="k",
        ttl_outcome=None,
        exec_result=None,
        columns=None,
        fetch_elapsed_ms=1.0,
        data_table=pa.table({"Day": [None], "Events": [1]}),
        timezone=ZoneInfo("America/Chicago"),
    )
    rebuilt: list[Any] = []

    async def fake_cached(**_: Any) -> CachedExecution:
        return hit

    def fake_rebuild(table: Any, **asked: Any) -> ExecutionResult:
        rebuilt.append(asked.get("tz"))
        return ExecutionResult(columns=[ColumnMeta("Events", "number")], raw_rows=[], row_count=0)

    monkeypatch.setattr("orionbelt.pgwire.router.execute_query_with_cache", fake_cached)
    monkeypatch.setattr("orionbelt.pgwire.router.execution_result_from_data", fake_rebuild)

    def run() -> None:
        asyncio.run(router.handle("SET TIME ZONE 'America/Chicago'", database="zoned"))
        asyncio.run(router.handle('SELECT "Day", "Events" FROM zoned', database="zoned"))

    _in_a_connection(run)
    mgr.stop()
    assert rebuilt == [ZoneInfo("America/Chicago")]
