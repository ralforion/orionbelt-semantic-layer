# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Adding measures and metrics on top of a curated model (CURATED_EXTENSIONS_ENABLED)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from orionbelt.api.app import create_app
from orionbelt.api.deps import init_session_manager, reset_session_manager
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings
from tests.conftest import SAMPLE_MODEL_YAML

FRAGMENT = """\
measures:
  Average Order Amount:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: avg
metrics:
  Revenue per Customer:
    expression: '{[Total Revenue]} / {[Customers Count]}'
"""
QUERY = {
    "select": {
        "dimensions": ["Customer Country"],
        "measures": ["Average Order Amount", "Revenue per Customer", "Total Revenue"],
    }
}


def _named(name: str) -> str:
    return SAMPLE_MODEL_YAML.replace("version: 1.0", f"version: 1.0\nname: {name}", 1)


async def _client(names: list[str], *, extensions: bool) -> AsyncIterator[AsyncClient]:
    """An app serving ``names`` as curated models, as MODEL_FILES would."""
    app = create_app(settings=Settings(session_ttl_seconds=3600, session_cleanup_interval=9999))
    mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999, is_single_model_mode=True)
    yamls = {}
    for name in names:
        store = mgr.get_or_create_named(name)
        store.mark_curated(store.load_model(_named(name)).model_id)
        yamls[name] = _named(name)
    init_session_manager(
        mgr, admin_curated=True, curated_model_yamls=yamls, curated_extensions=extensions
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    reset_session_manager()


@pytest.fixture
async def off() -> AsyncIterator[AsyncClient]:
    async for c in _client(["sales"], extensions=False):
        yield c


@pytest.fixture
async def on() -> AsyncIterator[AsyncClient]:
    async for c in _client(["sales"], extensions=True):
        yield c


@pytest.fixture
async def two_models() -> AsyncIterator[AsyncClient]:
    async for c in _client(["sales", "returns"], extensions=True):
        yield c


async def _session(client: AsyncClient) -> tuple[str, str | None]:
    """A new session, and the curated copy it starts with (one curated model only)."""
    sid = (await client.post("/v1/sessions")).json()["session_id"]
    models = (await client.get(f"/v1/sessions/{sid}/models")).json()
    return sid, models[0]["model_id"] if models else None


async def _load(client: AsyncClient, sid: str, **body: Any) -> tuple[int, Any]:
    resp = await client.post(f"/v1/sessions/{sid}/models", json={"model_yaml": FRAGMENT, **body})
    return resp.status_code, resp.json()


def _refusal(status: int, body: Any) -> str:
    assert status == 403, body
    code: str = body["detail"]["code"]
    return code


class TestTurnedOff:
    async def test_a_fragment_is_refused(self, off: AsyncClient) -> None:
        sid, copy_id = await _session(off)
        status, body = await _load(off, sid, inherits=copy_id)
        assert _refusal(status, body) == "CURATED_EXTENSIONS_DISABLED"
        assert "model upload is disabled" in body["detail"]["message"]

    async def test_one_shot_is_refused(self, off: AsyncClient) -> None:
        resp = await off.post(
            "/v1/oneshot/batch",
            json={
                "model_yaml": FRAGMENT,
                "inherits_curated": "sales",
                "queries": [{"query": QUERY}],
            },
        )
        assert _refusal(resp.status_code, resp.json()) == "CURATED_EXTENSIONS_DISABLED"

    async def test_settings_say_none(self, off: AsyncClient) -> None:
        assert (await off.get("/v1/settings")).json()["model_extensions"] == "none"


class TestTurnedOn:
    async def test_settings_say_measures_and_metrics(self, on: AsyncClient) -> None:
        assert (await on.get("/v1/settings")).json()["model_extensions"] == "measures_metrics"

    @pytest.mark.parametrize("base", ["inherits", "inherits_curated"])
    async def test_a_fragment_adds_measures_and_metrics(self, on: AsyncClient, base: str) -> None:
        sid, copy_id = await _session(on)
        status, body = await _load(on, sid, **{base: copy_id if base == "inherits" else "sales"})
        assert status == 201, body
        resp = await on.post(
            f"/v1/sessions/{sid}/query/sql", json={"model_id": body["model_id"], "query": QUERY}
        )
        assert resp.status_code == 200, resp.text

    async def test_the_curated_model_is_unchanged(self, on: AsyncClient) -> None:
        sid, copy_id = await _session(on)
        _, extended = await _load(on, sid, inherits=copy_id)
        listed = [
            m
            for session in (sid, "sales")
            for m in (await on.get(f"/v1/sessions/{session}/models")).json()
            if m["model_id"] != extended["model_id"]
        ]
        # The session's copy and the curated model itself: one measure fewer.
        assert [m["measures"] for m in listed] == [extended["measures"] - 1] * 2

    @pytest.mark.parametrize(
        ("fragment", "code"),
        [
            (FRAGMENT + "dimensions: {}\n", "CURATED_FRAGMENT_KEYS"),
            (FRAGMENT.replace("Average Order Amount", "Total Revenue"), "CURATED_NAME_TAKEN"),
            (FRAGMENT.replace("Average Order Amount", "Orders Count"), "CURATED_NAME_TAKEN"),
            (FRAGMENT.replace("Average Order Amount", "total revenue"), "CURATED_NAME_TAKEN"),
            ("measures: []\n", "CURATED_FRAGMENT_SHAPE"),
        ],
    )
    async def test_a_fragment_that_does_more_is_refused(
        self, on: AsyncClient, fragment: str, code: str
    ) -> None:
        sid, copy_id = await _session(on)
        status, body = await _load(on, sid, model_yaml=fragment, inherits=copy_id)
        assert _refusal(status, body) == code

    @pytest.mark.parametrize(
        ("extra", "code"),
        [
            ({"datasource": "warehouse"}, "CURATED_DATASOURCE"),
            ({"extends": ["metrics: {}"]}, "CURATED_FRAGMENT_KEYS"),
        ],
    )
    async def test_a_load_that_changes_more_is_refused(
        self, on: AsyncClient, extra: dict[str, Any], code: str
    ) -> None:
        sid, copy_id = await _session(on)
        status, body = await _load(on, sid, inherits=copy_id, **extra)
        assert _refusal(status, body) == code

    @pytest.mark.parametrize(
        ("fragment", "kind"), [("hello\n", "a str"), ("- measures\n", "a list")]
    )
    async def test_a_root_that_is_no_mapping_is_named(
        self, on: AsyncClient, fragment: str, kind: str
    ) -> None:
        sid, copy_id = await _session(on)
        status, body = await _load(on, sid, model_yaml=fragment, inherits=copy_id)
        assert _refusal(status, body) == "CURATED_FRAGMENT_SHAPE"
        assert f"this one is {kind}" in body["detail"]["message"]

    async def test_model_json_of_the_wrong_shape_is_refused(self, on: AsyncClient) -> None:
        sid, copy_id = await _session(on)
        resp = await on.post(
            f"/v1/sessions/{sid}/models", json={"model_json": "[1, 2]", "inherits": copy_id}
        )
        assert _refusal(resp.status_code, resp.json()) == "CURATED_FRAGMENT_SHAPE"

    async def test_a_model_without_a_curated_base_is_refused(self, on: AsyncClient) -> None:
        sid, _ = await _session(on)
        status, body = await _load(on, sid, model_yaml=SAMPLE_MODEL_YAML)
        assert _refusal(status, body) == "CURATED_FRAGMENT_REQUIRED"

    async def test_a_model_extended_from_a_curated_one_is_no_base(self, on: AsyncClient) -> None:
        sid, copy_id = await _session(on)
        _, extended = await _load(on, sid, inherits=copy_id)
        fragment = FRAGMENT.replace("Average Order Amount", "Smallest Order").replace(
            "aggregation: avg", "aggregation: min"
        )
        status, body = await _load(on, sid, model_yaml=fragment, inherits=extended["model_id"])
        assert _refusal(status, body) == "CURATED_BASE_REQUIRED"

    async def test_the_curated_session_takes_no_loads(self, on: AsyncClient) -> None:
        status, body = await _load(on, "sales", inherits_curated="sales")
        assert _refusal(status, body) == "CURATED_SESSION"

    async def test_an_unknown_curated_model_is_a_404(self, on: AsyncClient) -> None:
        sid, _ = await _session(on)
        status, _body = await _load(on, sid, inherits_curated="nope")
        assert status == 404

    async def test_inherits_and_inherits_curated_together_are_a_422(self, on: AsyncClient) -> None:
        sid, copy_id = await _session(on)
        status, _body = await _load(on, sid, inherits=copy_id, inherits_curated="sales")
        assert status == 422

    async def test_a_fragment_that_does_not_validate_is_a_422(self, on: AsyncClient) -> None:
        sid, copy_id = await _session(on)
        fragment = "metrics:\n  Broken:\n    expression: '{[No Such Measure]}'\n"
        status, _body = await _load(on, sid, model_yaml=fragment, inherits=copy_id)
        assert status == 422

    async def test_an_extended_model_can_be_removed_and_the_curated_copy_not(
        self, on: AsyncClient
    ) -> None:
        sid, copy_id = await _session(on)
        _, extended = await _load(on, sid, inherits=copy_id)
        assert (
            await on.delete(f"/v1/sessions/{sid}/models/{extended['model_id']}")
        ).status_code == 204
        resp = await on.delete(f"/v1/sessions/{sid}/models/{copy_id}")
        assert _refusal(resp.status_code, resp.json()) == "CURATED_MODEL"

    async def test_one_shot_runs_on_the_extended_model(self, on: AsyncClient) -> None:
        resp = await on.post(
            "/v1/oneshot/batch",
            json={
                "model_yaml": FRAGMENT,
                "inherits_curated": "sales",
                "queries": [{"query": QUERY}],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["results"][0]["status"] == "ok", body
        assert body["model_persisted"] is False


class TestSeveralCuratedModels:
    async def test_a_fragment_names_its_curated_model(self, two_models: AsyncClient) -> None:
        sid, copy_id = await _session(two_models)
        assert copy_id is None  # with several curated models, a session starts empty
        status, body = await _load(two_models, sid, inherits_curated="returns")
        assert status == 201, body
        status, body = await _load(two_models, sid)
        assert _refusal(status, body) == "CURATED_FRAGMENT_REQUIRED"


class TestWithoutCuratedModels:
    @pytest.fixture
    async def client(self) -> AsyncIterator[AsyncClient]:
        app = create_app(settings=Settings(session_ttl_seconds=3600, session_cleanup_interval=9999))
        init_session_manager(SessionManager(ttl_seconds=3600, cleanup_interval=9999))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
        reset_session_manager()

    async def test_settings_say_full(self, client: AsyncClient) -> None:
        assert (await client.get("/v1/settings")).json()["model_extensions"] == "full"

    async def test_inherits_curated_is_a_422(self, client: AsyncClient) -> None:
        sid, _ = await _session(client)
        status, _body = await _load(client, sid, inherits_curated="sales")
        assert status == 422

    async def test_one_shot_inherits_a_model_of_the_session(self, client: AsyncClient) -> None:
        sid, _ = await _session(client)
        status, base = await _load(client, sid, model_yaml=SAMPLE_MODEL_YAML)
        assert status == 201, base
        resp = await client.post(
            "/v1/oneshot/batch",
            json={
                "session_id": sid,
                "model_yaml": FRAGMENT,
                "inherits": base["model_id"],
                "queries": [{"query": QUERY}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["results"][0]["status"] == "ok", resp.json()

    async def test_one_shot_inherits_needs_model_yaml(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/v1/oneshot/batch",
            json={"model_id": "m", "inherits": "p", "queries": [{"query": QUERY}]},
        )
        assert resp.status_code == 422


class TestStartup:
    def test_model_files_with_extensions_on(self, tmp_path: Path) -> None:
        path = tmp_path / "sales.yaml"
        path.write_text(_named("sales"))
        settings = Settings(
            model_files=str(path), curated_extensions_enabled=True, session_cleanup_interval=9999
        )
        with TestClient(create_app(settings=settings)) as client:
            assert client.get("/v1/settings").json()["model_extensions"] == "measures_metrics"
            sid = client.post("/v1/sessions").json()["session_id"]
            [copy] = client.get(f"/v1/sessions/{sid}/models").json()
            resp = client.post(
                f"/v1/sessions/{sid}/models",
                json={"model_yaml": FRAGMENT, "inherits": copy["model_id"]},
            )
            assert resp.status_code == 201, resp.text
            [curated] = client.get("/v1/sessions/sales/models").json()
            resp = client.delete(f"/v1/sessions/sales/models/{curated['model_id']}")
            assert resp.status_code == 403

    def test_extensions_without_model_files_have_no_effect(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        settings = Settings(curated_extensions_enabled=True, session_cleanup_interval=9999)
        with (
            caplog.at_level(logging.WARNING, logger="orionbelt.api"),
            TestClient(create_app(settings=settings)) as client,
        ):
            assert client.get("/v1/settings").json()["model_extensions"] == "full"
        assert "CURATED_EXTENSIONS_ENABLED is set without MODEL_FILES" in caplog.text
