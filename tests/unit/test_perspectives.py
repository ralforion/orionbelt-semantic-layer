# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Perspectives: named subsets of a model (``perspectives:``, ``perspective``).

The demo model with two perspectives. A query in one names only its members,
and is refused (``NOT_IN_PERSPECTIVE``) for anything else; the listings, the
session, OBSQL and the BI catalogs see each one as the subset it lists.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from orionbelt.api.app import create_app
from orionbelt.api.deps import init_session_manager, reset_session_manager
from orionbelt.api.services.model_loading import _in_every_perspective
from orionbelt.compiler.model_table import (
    expand_model_star,
    model_table_columns,
    unqualify_perspective,
)
from orionbelt.compiler.perspectives import perspective_view
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.compiler.sql_translator import SQLTranslationError, translate_sql_to_query
from orionbelt.models.query import QueryObject
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.pgwire.catalog import CatalogEmulator
from orionbelt.pgwire.router import SemanticRouter
from orionbelt.service import gap_log
from orionbelt.service.model_store import ModelStore
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings
from tests.conftest import SAMPLE_MODEL_YAML

ROOT = Path(__file__).resolve().parents[2]
COMMERCE = (ROOT / "examples" / "orionbelt_1_commerce.yaml").read_text()

PERSPECTIVES = """
perspectives:
  finance:
    description: Sales here are net of returns.
    dimensions: [Region Name, Country Name, Sales Date]
    measures: [Total Sales, Total Returns, Sales Count]
    metrics: [Gross Margin, Return Rate]
    rules: [High Value Client]
  clients:
    dimensions: [Client Name]
    measures: [Total Sales]
"""
MODEL = COMMERCE + PERSPECTIVES

IN_FINANCE = {
    "select": {"dimensions": ["Country Name"], "measures": ["Total Sales", "Gross Margin"]},
    "where": [{"field": "Region Name", "op": "=", "value": "Europe"}],
    "having": [{"field": "Total Returns", "op": ">", "value": 0}],
    "orderBy": [{"field": "Return Rate", "direction": "desc"}],
}


def _resolve(text: str) -> tuple[Any, list[Any]]:
    raw, source_map = TrackedLoader().load_string(text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    return model, result.errors


def _store(text: str = MODEL) -> tuple[ModelStore, str]:
    store = ModelStore()
    return store, store.load_model(text).model_id


def _refusal(store: ModelStore, model_id: str, query: dict[str, Any]) -> list[Any]:
    with pytest.raises(ResolutionError) as caught:
        store.compile_query(model_id, QueryObject.model_validate(query), "duckdb")
    return caught.value.errors


class TestDeclaring:
    def test_a_perspective_holds_what_it_lists(self) -> None:
        model, errors = _resolve(MODEL)

        assert errors == []
        finance = model.perspectives["finance"]
        assert finance.description == "Sales here are net of returns."
        assert finance.measures == ["Total Sales", "Total Returns", "Sales Count"]
        assert finance.rules == ["High Value Client"]

    @pytest.mark.parametrize("name", ["Finance", "model", "measures", "public", "1st", "a-b"])
    def test_a_name_no_sql_client_reads_unquoted_is_refused(self, name: str) -> None:
        _, errors = _resolve(f"{COMMERCE}\nperspectives:\n  {name}: {{measures: [Total Sales]}}\n")

        assert [e.code for e in errors] == ["INVALID_PERSPECTIVE_NAME"]
        assert errors[0].path == f"perspectives.{name}"

    def test_the_model_own_name_is_refused(self) -> None:
        """The model's own table goes by it."""
        text = f"name: shop\n{COMMERCE}\nperspectives:\n  shop: {{measures: [Total Sales]}}\n"

        _, errors = _resolve(text)

        assert [e.code for e in errors] == ["INVALID_PERSPECTIVE_NAME"]

    def test_an_unknown_member_is_refused_with_suggestions(self) -> None:
        _, errors = _resolve(f"{COMMERCE}\nperspectives:\n  p: {{measures: [Total Sale]}}\n")

        [error] = errors
        assert error.code == "UNKNOWN_PERSPECTIVE_MEMBER"
        assert error.path == "perspectives.p.measures"
        assert error.suggestions[0] == "Total Sales"
        assert error.context == {"perspective": "p", "kind": "measure", "name": "Total Sale"}

    def test_a_member_listed_as_another_kind_is_told_where_it_goes(self) -> None:
        _, errors = _resolve(f"{COMMERCE}\nperspectives:\n  p: {{metrics: [Total Sales]}}\n")

        [error] = errors
        assert error.code == "UNKNOWN_PERSPECTIVE_MEMBER"
        assert "It is a measure: list it under measures." in error.message

    @pytest.mark.parametrize(
        ("entry", "code"),
        [
            ("{}", "EMPTY_PERSPECTIVE"),
            ("{rules: [High Value Client]}", "EMPTY_PERSPECTIVE"),
            ("{measures: Total Sales}", "PERSPECTIVE_PARSE_ERROR"),
            ("[Total Sales]", "PERSPECTIVE_PARSE_ERROR"),
            ("{measures: [Total Sales], fields: [x]}", "UNKNOWN_PROPERTY"),
        ],
    )
    def test_a_malformed_perspective_is_refused(self, entry: str, code: str) -> None:
        _, errors = _resolve(f"{COMMERCE}\nperspectives:\n  p: {entry}\n")

        assert code in [e.code for e in errors]

    def test_perspectives_must_be_a_mapping(self) -> None:
        _, errors = _resolve(f"{COMMERCE}\nperspectives: [finance]\n")

        assert [e.code for e in errors] == ["PERSPECTIVE_PARSE_ERROR"]


class TestQueries:
    def test_a_query_of_members_compiles_to_the_query_without_the_perspective(self) -> None:
        """A perspective changes what a query may name, never its SQL."""
        store, model_id = _store()

        inside = store.compile_query(
            model_id, QueryObject.model_validate({**IN_FINANCE, "perspective": "finance"}), "duckdb"
        )
        whole = store.compile_query(model_id, QueryObject.model_validate(IN_FINANCE), "duckdb")

        assert inside.sql == whole.sql

    def test_a_dimension_at_a_grain_is_the_dimension(self) -> None:
        store, model_id = _store()
        query = {"select": {"dimensions": ["Sales Date:month"], "measures": ["Sales Count"]}}

        store.compile_query(
            model_id, QueryObject.model_validate({**query, "perspective": "finance"}), "duckdb"
        )

    def test_a_metric_reads_what_it_is_built_on(self) -> None:
        """Gross Margin reads measures finance does not list, and compiles in it."""
        store, model_id = _store()
        query = {"select": {"measures": ["Gross Margin"]}, "perspective": "finance"}

        store.compile_query(model_id, QueryObject.model_validate(query), "duckdb")

    @pytest.mark.parametrize(
        ("query", "path", "context"),
        [
            (
                {"select": {"dimensions": ["Client Name"], "measures": ["Total Sales"]}},
                "select.dimensions[0]",
                {"dimension": "Client Name"},
            ),
            (
                {"select": {"measures": ["Total Sales", "Total Purchases"]}},
                "select.measures[1]",
                {"measure": "Total Purchases"},
            ),
            (
                {"select": {"measures": ["Average Sale"]}},
                "select.measures[0]",
                {"metric": "Average Sale"},
            ),
            (
                {
                    "select": {"measures": ["Total Sales"]},
                    "where": [{"field": "Product Category", "op": "=", "value": "x"}],
                },
                "where[0]",
                {"dimension": "Product Category"},
            ),
            (
                {
                    "select": {"measures": ["Total Sales"]},
                    "where": [
                        {
                            "logic": "or",
                            "filters": [
                                {"field": "Country Name", "op": "=", "value": "x"},
                                {"field": "Client Name", "op": "=", "value": "y"},
                            ],
                        }
                    ],
                },
                "where[0].filters[1]",
                {"dimension": "Client Name"},
            ),
            (
                {
                    "select": {"dimensions": ["Country Name"], "measures": ["Total Sales"]},
                    "having": [{"field": "Total Purchases", "op": ">", "value": 0}],
                },
                "having[0]",
                {"measure": "Total Purchases"},
            ),
            (
                {
                    "select": {"dimensions": ["Country Name"], "measures": ["Total Sales"]},
                    "orderBy": [{"field": "Sales YoY Growth"}],
                },
                "orderBy[0]",
                {"metric": "Sales YoY Growth"},
            ),
            (
                {
                    "select": {
                        "dimensions": [
                            {"coalesce": ["Country Name", "Supplier Country"], "as": "Country"}
                        ],
                        "measures": ["Total Sales"],
                    }
                },
                "select.dimensions[0].coalesce[1]",
                {"dimension": "Supplier Country"},
            ),
            (
                {"select": {"dimensions": ["Sales Month:quarter"], "measures": ["Total Sales"]}},
                "select.dimensions[0]",
                {"dimension": "Sales Month"},
            ),
        ],
        ids=[
            "a_dimension",
            "a_measure",
            "a_metric",
            "a_where_field",
            "a_field_in_a_group",
            "a_having_field",
            "an_order_by_field",
            "a_coalesced_dimension",
            "a_dimension_at_a_grain",
        ],
    )
    def test_a_name_outside_it_is_refused(
        self, query: dict[str, Any], path: str, context: dict[str, str]
    ) -> None:
        store, model_id = _store()

        [error] = _refusal(store, model_id, {**query, "perspective": "finance"})

        assert error.code == "NOT_IN_PERSPECTIVE"
        assert error.path == path
        assert error.context == {"perspective": "finance", **context}
        assert "is not in perspective 'finance'" in error.message

    @pytest.mark.parametrize(
        ("query", "path"),
        [
            ({"select": {"fields": ["Sales.Amount"]}}, "select.fields[0]"),
            (
                {
                    "select": {"measures": ["Total Sales"]},
                    "where": [{"field": "Clients.Gender", "op": "=", "value": "F"}],
                },
                "where[0]",
            ),
        ],
        ids=["a_raw_field", "a_column_filter"],
    )
    def test_a_column_is_refused(self, query: dict[str, Any], path: str) -> None:
        """A perspective has only dimensions, measures and metrics."""
        store, model_id = _store()

        [error] = _refusal(store, model_id, {**query, "perspective": "finance"})

        assert error.code == "NOT_IN_PERSPECTIVE"
        assert error.path == path
        assert "has only dimensions, measures and metrics" in error.message

    def test_an_unknown_dimension_suggests_only_members(self) -> None:
        """The model has Sales and Complaint Region Name too."""
        store, model_id = _store()

        [error] = _refusal(
            store,
            model_id,
            {
                "select": {"dimensions": ["Region"], "measures": ["Total Sales"]},
                "perspective": "finance",
            },
        )

        assert error.code == "UNKNOWN_DIMENSION"
        assert error.suggestions == ["Region Name"]

    def test_an_unknown_name_suggests_only_members(self) -> None:
        """'Total Sale' is close to measures clients does not list too."""
        store, model_id = _store()
        query = {"select": {"measures": ["Total Sale"]}}

        [whole] = _refusal(store, model_id, query)
        [inside] = _refusal(store, model_id, {**query, "perspective": "clients"})

        assert len(whole.suggestions) > 1
        assert inside.code == "UNKNOWN_MEASURE"
        assert inside.suggestions == ["Total Sales"]

    def test_an_unknown_perspective_is_refused(self) -> None:
        store, model_id = _store()

        [error] = _refusal(store, model_id, {**IN_FINANCE, "perspective": "financ"})

        assert error.code == "UNKNOWN_PERSPECTIVE"
        assert error.suggestions == ["finance"]
        assert error.context == {"perspective": "financ", "perspectives": ["clients", "finance"]}

    def test_a_federated_query_compiles_its_parts_without_it(self) -> None:
        """The parts are queries of their own, on models without the perspective."""
        from tests.unit.test_federation_planner import model_yaml

        text = model_yaml(federated=True) + (
            "perspectives:\n  shop: {dimensions: [Region], measures: [Revenue]}\n"
        )
        store, model_id = _store(text)
        query = {"select": {"dimensions": ["Region"], "measures": ["Revenue"]}}

        inside = store.compile_query(
            model_id, QueryObject.model_validate({**query, "perspective": "shop"}), "duckdb"
        )
        whole = store.compile_query(model_id, QueryObject.model_validate(query), "duckdb")

        assert inside.federation is not None
        assert inside.sql == whole.sql


class TestSessionPerspective:
    def test_a_query_naming_none_is_in_the_session_perspective(self) -> None:
        store, model_id = _store()
        store.perspective = "clients"

        [error] = _refusal(store, model_id, {"select": {"dimensions": ["Country Name"]}})

        assert error.code == "NOT_IN_PERSPECTIVE"
        assert error.context == {"perspective": "clients", "dimension": "Country Name"}

    def test_a_query_naming_one_is_in_it(self) -> None:
        store, model_id = _store()
        store.perspective = "clients"
        query = {**IN_FINANCE, "perspective": "finance"}

        store.compile_query(model_id, QueryObject.model_validate(query), "duckdb")

    def test_a_model_without_it_is_read_whole(self) -> None:
        store, _ = _store()
        other = store.load_model(SAMPLE_MODEL_YAML).model_id
        store.perspective = "finance"
        query = {"select": {"dimensions": ["Customer Country"], "measures": ["Total Revenue"]}}

        store.compile_query(other, QueryObject.model_validate(query), "duckdb")

    def test_a_query_obsl_writes_itself_reads_what_it_needs(self) -> None:
        store, model_id = _store()
        store.perspective = "clients"
        query = QueryObject.model_validate({"select": {"dimensions": ["Country Name"]}})

        store.compile_query(model_id, query, "duckdb", session_perspective=False)


class TestListingView:
    def test_it_lists_members_in_the_model_order(self) -> None:
        model, _ = _resolve(MODEL)

        view = perspective_view(model, "finance")

        assert list(view.dimensions) == ["Country Name", "Region Name", "Sales Date"]
        assert list(view.measures) == ["Total Sales", "Total Returns", "Sales Count"]
        assert list(view.effective_measures) == list(view.measures)
        assert list(view.metrics) == ["Return Rate", "Gross Margin"]
        assert list(view.rules) == ["High Value Client"]
        assert view.data_objects == {}

    def test_it_lists_the_examples_a_query_in_it_may_run(self) -> None:
        model, _ = _resolve(MODEL)

        assert [e.name for e in perspective_view(model, "finance").examples] == [
            "sales_by_region_with_subtotals",
            "countries_over_one_million",
        ]
        assert [e.name for e in perspective_view(model, "clients").examples] == [
            "top_clients_by_sales"
        ]


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app(settings=Settings(session_ttl_seconds=3600, session_cleanup_interval=9999))
    init_session_manager(SessionManager(ttl_seconds=3600, cleanup_interval=9999))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    reset_session_manager()


async def _session(client: AsyncClient, **body: Any) -> tuple[str, str]:
    resp = await client.post("/v1/sessions", json=body or None)
    assert resp.status_code == 201, resp.text
    sid = resp.json()["session_id"]
    resp = await client.post(f"/v1/sessions/{sid}/models", json={"model_yaml": MODEL})
    assert resp.status_code == 201, resp.text
    return sid, resp.json()["model_id"]


class TestRest:
    async def test_the_listings_show_its_members(self, client: AsyncClient) -> None:
        sid, mid = await _session(client)
        base = f"/v1/sessions/{sid}/models/{mid}"
        scope = {"perspective": "finance"}

        schema = (await client.get(f"{base}/schema", params=scope)).json()
        assert schema["perspective"] == "finance"
        assert [d["name"] for d in schema["dimensions"]] == [
            "Country Name",
            "Region Name",
            "Sales Date",
        ]
        assert schema["data_objects"] == []
        assert [p["name"] for p in schema["perspectives"]] == ["finance", "clients"]
        measures = (await client.get(f"{base}/measures", params=scope)).json()
        assert [m["name"] for m in measures] == ["Total Sales", "Total Returns", "Sales Count"]
        metrics = (await client.get(f"{base}/metrics", params=scope)).json()
        assert [m["name"] for m in metrics] == ["Return Rate", "Gross Margin"]
        assert (await client.get(f"{base}/dimensions/Client Name", params=scope)).status_code == 404
        assert (await client.get(f"{base}/explain/Client Name", params=scope)).status_code == 404
        assert (await client.get(f"{base}/explain/Gross Margin", params=scope)).status_code == 200

    async def test_find_examples_rules_and_composables_too(self, client: AsyncClient) -> None:
        sid, mid = await _session(client)
        base = f"/v1/sessions/{sid}/models/{mid}"
        scope = {"perspective": "finance"}

        found = (await client.post(f"{base}/find", params=scope, json={"query": "Name"})).json()
        assert {r["name"] for r in found["exact_matches"]} == {"Country Name", "Region Name"}
        examples = (await client.get(f"{base}/examples", params=scope)).json()["examples"]
        assert [e["name"] for e in examples] == [
            "sales_by_region_with_subtotals",
            "countries_over_one_million",
        ]
        rules = (await client.get(f"{base}/rules", params=scope)).json()
        assert [r["name"] for r in rules["rules"]] == ["High Value Client"]
        assert rules["statistics"]["total"] == 1
        assert (await client.get(f"{base}/rules/Electronics Sale", params=scope)).status_code == 404
        composables = (
            await client.get(f"{base}/composables", params={**scope, "anchor": "Total Sales"})
        ).json()
        assert set(composables["dimensions"]) <= {"Country Name", "Region Name", "Sales Date"}
        assert "Country Name" in composables["dimensions"]
        listed = (await client.get(f"{base}/perspectives")).json()
        assert listed[1] == {
            "name": "clients",
            "description": None,
            "dimensions": ["Client Name"],
            "measures": ["Total Sales"],
            "metrics": [],
            "rules": [],
        }

    async def test_an_unknown_perspective_is_422(self, client: AsyncClient) -> None:
        sid, mid = await _session(client)

        resp = await client.get(
            f"/v1/sessions/{sid}/models/{mid}/schema", params={"perspective": "sales"}
        )

        assert resp.status_code == 422
        [error] = resp.json()["detail"]["errors"]
        assert error["code"] == "UNKNOWN_PERSPECTIVE"

    async def test_a_query_outside_it_is_422(self, client: AsyncClient) -> None:
        sid, mid = await _session(client)
        query = {"select": {"dimensions": ["Client Name"]}, "perspective": "finance"}

        resp = await client.post(
            f"/v1/sessions/{sid}/query/sql", json={"model_id": mid, "query": query}
        )

        assert resp.status_code == 422
        [error] = resp.json()["detail"]["errors"]
        assert error["code"] == "NOT_IN_PERSPECTIVE"

    async def test_the_session_perspective(self, client: AsyncClient) -> None:
        sid, mid = await _session(client, perspective="finance")
        base = f"/v1/sessions/{sid}/models/{mid}"
        outside = {"model_id": mid, "query": {"select": {"dimensions": ["Client Name"]}}}

        assert (await client.get(f"/v1/sessions/{sid}")).json()["perspective"] == "finance"
        schema = (await client.get(f"{base}/schema")).json()
        assert schema["perspective"] == "finance"
        assert (await client.post(f"/v1/sessions/{sid}/query/sql", json=outside)).status_code == 422

        resp = await client.patch(f"/v1/sessions/{sid}", json={"perspective": None})
        assert resp.status_code == 200
        assert resp.json()["perspective"] is None
        assert (await client.post(f"/v1/sessions/{sid}/query/sql", json=outside)).status_code == 200
        assert (await client.get(f"{base}/schema")).json()["perspective"] is None

    async def test_a_perspective_no_model_of_the_session_declares_is_refused(
        self, client: AsyncClient
    ) -> None:
        sid, _ = await _session(client)

        resp = await client.patch(f"/v1/sessions/{sid}", json={"perspective": "sales"})

        assert resp.status_code == 422
        [error] = resp.json()["detail"]["errors"]
        assert error["code"] == "UNKNOWN_PERSPECTIVE"
        assert (await client.get(f"/v1/sessions/{sid}")).json()["perspective"] is None

    @pytest.mark.parametrize("shared", ["commerce", "__default__"])
    async def test_a_session_every_caller_reads_takes_no_perspective(self, shared: str) -> None:
        """A reader setting it would scope everyone's queries on that model."""
        app = create_app(settings=Settings(session_ttl_seconds=3600, session_cleanup_interval=9999))
        mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999)
        store = (
            mgr.get_or_create_default()
            if shared == "__default__"
            else mgr.get_or_create_named(shared)
        )
        store.load_model(MODEL)
        init_session_manager(mgr)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                resp = await c.patch(f"/v1/sessions/{shared}", json={"perspective": "finance"})
        finally:
            reset_session_manager()

        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "SHARED_SESSION"
        assert store.perspective is None

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM clients",
            'SELECT clients."Client Name", clients."Total Sales" FROM clients',
            'SELECT c."Client Name", c."Total Sales" FROM commerce.clients AS c',
        ],
        ids=["every_column", "qualified_by_its_name", "qualified_by_its_alias"],
    )
    async def test_an_obsql_query_written_as_a_bi_tool_writes_it(
        self, client: AsyncClient, sql: str
    ) -> None:
        """REST reads it as the wire surfaces do: ``clients`` is the table, not
        data object ``Clients``."""
        sid, mid = await _session(client)

        resp = await client.post(
            f"/v1/sessions/{sid}/query/semantic-ql/compile", json={"model_id": mid, "sql": sql}
        )

        assert resp.status_code == 200, resp.text
        assert '"Client Name"' in resp.json()["sql"]

    async def test_an_obsql_query_of_its_table(self, client: AsyncClient) -> None:
        sid, mid = await _session(client)
        url = f"/v1/sessions/{sid}/query/semantic-ql/compile"

        inside = await client.post(
            url,
            json={"model_id": mid, "sql": 'SELECT "Country Name", "Total Sales" FROM finance'},
        )
        outside = await client.post(
            url, json={"model_id": mid, "sql": 'SELECT "Client Name", "Total Sales" FROM finance'}
        )

        assert inside.status_code == 200, inside.text
        assert outside.status_code == 422, outside.text
        assert "NOT_IN_PERSPECTIVE" in outside.text


class TestOBSQL:
    @pytest.mark.parametrize(
        ("table", "perspective"),
        [
            ("finance", "finance"),
            ("FINANCE", "finance"),
            ("commerce.finance", "finance"),
            ("model", None),
            ("commerce", None),
        ],
    )
    def test_a_query_of_its_table_is_in_it(self, table: str, perspective: str | None) -> None:
        model, _ = _resolve(MODEL)

        query = translate_sql_to_query(f'SELECT "Total Sales" FROM {table}', model)

        assert query.perspective == perspective

    def test_an_unknown_column_suggests_only_members(self) -> None:
        model, _ = _resolve(MODEL)

        with pytest.raises(SQLTranslationError) as caught:
            translate_sql_to_query('SELECT "Total Sale" FROM clients', model)

        [error] = caught.value.errors
        assert error.suggestions == ["Total Sales"]
        assert caught.value.partial_query is not None
        assert caught.value.partial_query.perspective == "clients"

    def test_its_table_has_its_columns(self) -> None:
        model, _ = _resolve(MODEL)

        assert model_table_columns(model, "clients") == ["Client Name", "Total Sales"]
        expanded = expand_model_star("SELECT * FROM commerce.clients LIMIT 0", model)
        assert expanded == 'SELECT "Client Name", "Total Sales" FROM commerce.clients LIMIT 0'

    @pytest.mark.parametrize(
        ("sql", "unqualified"),
        [
            (
                'SELECT "clients"."Client Name", "Total Sales" FROM "commerce"."clients"',
                'SELECT "Client Name", "Total Sales" FROM "commerce"."clients"',
            ),
            (
                'SELECT f."Client Name", f."Total Sales" FROM "commerce"."clients" AS f',
                'SELECT "Client Name", "Total Sales" FROM "commerce"."clients" AS f',
            ),
        ],
        ids=["by_its_name", "by_its_alias"],
    )
    def test_columns_qualified_by_its_table_are_read_as_its_own(
        self, sql: str, unqualified: str
    ) -> None:
        """BI tools qualify every column; the translator would read a data object's."""
        model, _ = _resolve(MODEL)

        assert unqualify_perspective(sql, model) == unqualified
        query = translate_sql_to_query(unqualified, model)
        assert query.select.dimensions == ["Client Name"]
        assert query.perspective == "clients"

    @pytest.mark.parametrize(
        ("sql", "grouping"),
        [
            ("SELECT * FROM clients WITH ROLLUP", "rollup"),
            ('SELECT clients."Client Name", clients."Total Sales" FROM clients WITH CUBE', "cube"),
            (
                'SELECT c."Client Name", c."Total Sales" FROM commerce.clients AS c '
                "WITH ROLLUP ORDER BY 2 DESC",
                "rollup",
            ),
        ],
        ids=["every_column", "qualified_by_its_name", "qualified_by_its_alias"],
    )
    def test_a_trailing_grouping_modifier_is_kept(self, sql: str, grouping: str) -> None:
        """``WITH ROLLUP`` after the FROM: its table is read as without it, and the
        modifier stays."""
        model, _ = _resolve(MODEL)

        query = translate_sql_to_query(sql, model)

        assert query.select.dimensions == ["Client Name"]
        assert query.select.measures == ["Total Sales"]
        assert query.grouping == grouping
        assert query.perspective == "clients"


def _manager() -> SessionManager:
    mgr = SessionManager()
    mgr.get_or_create_named("commerce").load_model(MODEL)
    return mgr


def _beside_a_model_named_clients() -> SessionManager:
    """``commerce``, with perspective ``clients``, and a loaded model named ``clients``."""
    mgr = _manager()
    mgr.get_or_create_named("clients").load_model(SAMPLE_MODEL_YAML)
    return mgr


class TestPgwire:
    def test_each_perspective_is_a_table_of_the_model_schema(self) -> None:
        emu = CatalogEmulator()
        emu.refresh(_manager())

        result = emu.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema='commerce' AND table_name IN ('finance', 'clients') "
            "ORDER BY table_name, ordinal_position"
        )

        assert [tuple(r) for r in result.rows] == [
            ("clients", "Client Name"),
            ("clients", "Total Sales"),
            ("finance", "Country Name"),
            ("finance", "Region Name"),
            ("finance", "Sales Date"),
            ("finance", "Total Sales"),
            ("finance", "Total Returns"),
            ("finance", "Sales Count"),
            ("finance", "Return Rate"),
            ("finance", "Gross Margin"),
        ]

    def test_a_dropped_perspective_leaves_the_catalog(self) -> None:
        mgr = _manager()
        emu = CatalogEmulator()
        emu.refresh(mgr)
        store = mgr.get_store("commerce")
        [summary] = store.list_models()
        store.remove_model(summary.model_id)
        store.load_model(COMMERCE)

        emu.refresh(mgr)
        result = emu.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='commerce'"
        )

        assert {r[0] for r in result.rows}.isdisjoint({"finance", "clients"})

    @pytest.mark.parametrize(
        ("sql", "catalog"),
        [
            ('SELECT "Total Sales" FROM commerce.finance', False),
            ('SELECT "Total Sales" FROM "orionbelt"."commerce"."finance"', False),
            ("SELECT * FROM commerce.dimensions", True),
        ],
    )
    def test_its_table_is_read_as_a_query(self, sql: str, catalog: bool) -> None:
        router = SemanticRouter(session_manager=_manager(), default_dialect="duckdb")

        assert router._references_model_schema(sql) is catalog  # noqa: SLF001

    def test_a_query_of_its_table_naming_another_column_is_refused(self) -> None:
        router = SemanticRouter(session_manager=_manager(), default_dialect="duckdb")

        reply = asyncio.run(
            router.handle('SELECT "Client Name" FROM commerce.finance', database="commerce")
        )

        assert b"NOT_IN_PERSPECTIVE" in reply

    def test_a_perspective_named_like_another_model_is_the_connected_models(self) -> None:
        """On ``database=commerce``, bare ``clients`` is commerce's table; ``clients.model``
        still names the other model."""
        router = SemanticRouter(
            session_manager=_beside_a_model_named_clients(), default_dialect="duckdb"
        )

        def reply(sql: str) -> bytes:
            return asyncio.run(router.handle(sql, database="commerce"))

        # Read in commerce's perspective: a name outside it is refused as such.
        assert b"NOT_IN_PERSPECTIVE" in reply('SELECT "Client Name", "Sales Count" FROM clients')
        assert b"MODEL_MISMATCH" in reply('SELECT "Customer Country" FROM clients.model')

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM commerce.clients LIMIT 0",
            'SELECT * FROM "orionbelt"."commerce"."clients" WHERE 1=0',
            "SELECT * FROM clients LIMIT 0",  # in the connection's schema
        ],
    )
    def test_the_zero_row_probe_of_its_table_answers_its_columns(self, sql: str) -> None:
        """A BI tool discovers a table's columns this way; the catalog answers it."""
        router = SemanticRouter(session_manager=_manager(), default_dialect="duckdb")

        reply = asyncio.run(router.handle(sql, database="commerce"))

        assert reply[:1] == b"T", reply  # a RowDescription, no ErrorResponse
        assert b"Client Name" in reply
        assert b"Total Sales" in reply
        assert b"Client Gender" not in reply


class TestFlight:
    def _model(self) -> Any:
        model, _ = _resolve(MODEL)
        model.__dict__["_ob_model_id"] = "commerce"
        return model

    def test_each_perspective_is_a_table(self) -> None:
        from ob_flight.flight_sql import build_columns_table, build_tables_table

        model = self._model()

        tables = build_tables_table(model).to_pydict()
        columns = build_columns_table(model, table_filter="clients").to_pydict()

        assert ("clients", "TABLE") in zip(tables["table_name"], tables["table_type"], strict=True)
        assert columns["column_name"] == ["Client Name", "Total Sales"]

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "Total Sales" FROM clients',
            'SELECT "Total Sales" FROM commerce.clients',
            "SELECT * FROM clients LIMIT 0",
        ],
    )
    def test_its_table_is_read_as_a_query(self, sql: str) -> None:
        from ob_flight.server_execution import _MODE_SEMANTIC, classify_sql

        assert classify_sql(None, sql, self._model()) == _MODE_SEMANTIC  # type: ignore[arg-type]

    def test_a_perspective_named_like_another_model_is_the_connected_models(self) -> None:
        """Bare ``clients`` is the connection's table; ``clients.model`` names the model."""
        from unittest.mock import MagicMock

        from ob_flight.server_execution import other_model_named

        server = MagicMock()
        server._list_available_model_names.return_value = ["commerce", "clients"]
        own = self._model()

        assert other_model_named(server, 'SELECT "Total Sales" FROM clients', own) is None
        assert other_model_named(server, "SELECT * FROM clients WITH ROLLUP", own) is None
        assert other_model_named(server, 'SELECT "Total Sales" FROM clients.model', own) == (
            "clients"
        )


class TestExtending:
    def test_an_inheriting_model_replaces_a_perspective_of_the_same_name(self) -> None:
        store, parent = _store()
        child = "perspectives:\n  clients: {dimensions: [Client Gender], measures: [Sales Count]}\n"

        loaded = store.load_model(child, inherits_model_id=parent)

        model = store.get_model(loaded.model_id)
        assert model.perspectives["clients"].dimensions == ["Client Gender"]
        assert model.perspectives["finance"].measures[0] == "Total Sales"

    def test_a_curated_fragment_is_in_every_perspective(self) -> None:
        """What a session adds on top of a curated model is its own."""
        store, parent = _store()
        fragment = yaml.safe_load(
            'metrics:\n  Sales per Client: {expression: "{[Total Sales]} / {[Clients Count]}"}\n'
        )

        raw = _in_every_perspective(store.get_raw(parent), fragment)
        loaded = store.load_model(raw_dict=fragment, inherits_raw=raw)

        model = store.get_model(loaded.model_id)
        assert model.perspectives["clients"].metrics == ["Sales per Client"]
        assert model.perspectives["finance"].metrics == [
            "Gross Margin",
            "Return Rate",
            "Sales per Client",
        ]
        query = {"select": {"measures": ["Sales per Client"]}, "perspective": "clients"}
        store.compile_query(loaded.model_id, QueryObject.model_validate(query), "duckdb")


class TestExports:
    def test_perspectives_survive_an_ossie_round_trip(self) -> None:
        import osi_orionbelt.converter as conv

        obml = yaml.safe_load(MODEL)

        back = conv.OSItoOBML(conv.OBMLtoOSI(obml).convert()).convert()

        assert back["perspectives"] == obml["perspectives"]

    def test_the_graph_holds_each_perspective(self) -> None:
        from rdflib import RDFS, Literal, URIRef

        from orionbelt.obsl.exporter import OBSL, export_obsl

        model, _ = _resolve(MODEL)
        graph = export_obsl(model, "m")

        [perspective] = graph.subjects(RDFS.label, Literal("clients"))
        assert isinstance(perspective, URIRef)
        dims = list(graph.objects(perspective, OBSL.perspectiveDimension))
        assert [str(d).rsplit("/", 1)[1] for d in dims] == ["client-name"]


class TestGapLog:
    def test_a_name_outside_it_is_a_gap_and_an_unknown_perspective_is_not(self) -> None:
        gap_log.configure(gap_log.GAP_NAMES, 100)
        try:
            store, model_id = _store()
            _refusal(
                store,
                model_id,
                {"select": {"dimensions": ["Client Name"]}, "perspective": "finance"},
            )
            _refusal(
                store, model_id, {"select": {"dimensions": ["Client Name"]}, "perspective": "nope"}
            )

            [record] = gap_log.read(model_id, caller=None, see_all=True)
        finally:
            gap_log.configure(gap_log.GAP_OFF, 1)

        assert record.code == "NOT_IN_PERSPECTIVE"
        assert record.subject == "Client Name"
