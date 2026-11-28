"""Every example's query compiles when a model loads or is validated."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from orionbelt.api.app import create_app
from orionbelt.api.deps import init_session_manager, reset_session_manager
from orionbelt.cli.main import app as cli_app
from orionbelt.service import gap_log
from orionbelt.service.model_store import ErrorInfo, ModelStore, ModelValidationError
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings
from tests.conftest import SAMPLE_MODEL_YAML

GOOD = {
    "name": "revenue_by_country",
    "description": "Revenue by customer country.",
    "query": {"select": {"dimensions": ["Customer Country"], "measures": ["Total Revenue"]}},
}


def _with_examples(*examples: dict[str, Any], **top: Any) -> str:
    raw = yaml.safe_load(SAMPLE_MODEL_YAML)
    raw.update(top)
    raw["examples"] = list(examples)
    return yaml.safe_dump(raw, sort_keys=False)


def _example(name: str, query: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": "An example.", "query": query}


def _errors(model_yaml: str) -> list[ErrorInfo]:
    with pytest.raises(ModelValidationError) as refused:
        ModelStore().load_model(model_yaml)
    return refused.value.errors


TYPO = _example("typo", {"select": {"measures": ["Total Revnue"]}})


class TestLoad:
    def test_examples_that_compile_load(self) -> None:
        ModelStore().load_model(_with_examples(GOOD))

    def test_an_example_that_does_not_compile_refuses_the_load(self) -> None:
        [error] = _errors(_with_examples(GOOD, TYPO))
        assert (error.code, error.path) == ("EXAMPLE_QUERY_INVALID", "examples[1].query")
        assert error.context == {"example": "typo", "codes": ["UNKNOWN_MEASURE"]}
        assert "Total Revenue" in error.suggestions
        assert error.message.startswith("Example 'typo' does not compile: [UNKNOWN_MEASURE]")

    def test_each_broken_example_is_one_error(self) -> None:
        shapeless = _example("shapeless", {"select": {"measures": "Total Revenue"}})  # no list
        errors = _errors(_with_examples(TYPO, GOOD, shapeless))
        assert [(e.path, e.context["codes"]) for e in errors if e.context] == [
            ("examples[0].query", ["UNKNOWN_MEASURE"]),
            ("examples[2].query", ["QUERY_VALIDATION"]),
        ]

    def test_examples_compile_in_the_models_default_dialect(self) -> None:
        raw = yaml.safe_load(
            _with_examples(_example("typical", {"select": {"measures": ["Mode"]}}))
        )
        raw["measures"]["Mode"] = {
            "columns": [{"dataObject": "Orders", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "mode",
        }
        ModelStore().load_model(yaml.safe_dump(raw))  # postgres has MODE
        raw["settings"] = {"defaultDialect": "mysql"}
        [error] = _errors(yaml.safe_dump(raw))
        assert error.context == {"example": "typical", "codes": ["UNSUPPORTED_AGGREGATION"]}

    def test_a_model_that_is_invalid_otherwise_reports_only_that(self) -> None:
        broken = _with_examples(TYPO).replace("column: Country", "column: Nope", 1)
        assert "EXAMPLE_QUERY_INVALID" not in {e.code for e in _errors(broken)}

    def test_validate_reports_it(self) -> None:
        summary = ModelStore().validate(_with_examples(TYPO))
        assert not summary.valid
        assert [e.code for e in summary.errors] == ["EXAMPLE_QUERY_INVALID"]

    def test_the_check_writes_no_gap(self) -> None:
        # A broken example is the author's to fix, not a question the model could not answer.
        gap_log.configure(gap_log.GAP_NAMES, 10)
        try:
            with pytest.raises(ModelValidationError):
                ModelStore().load_model(_with_examples(TYPO))
            assert gap_log._log is not None
            assert not gap_log._log._records
        finally:
            gap_log.configure(gap_log.GAP_OFF, 1)


class TestSurfaces:
    @pytest.fixture
    async def client(self) -> AsyncIterator[AsyncClient]:
        app = create_app(settings=Settings(session_ttl_seconds=3600, session_cleanup_interval=9999))
        init_session_manager(SessionManager(ttl_seconds=3600, cleanup_interval=9999))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
        reset_session_manager()

    async def test_rest_load_is_a_422(self, client: AsyncClient) -> None:
        sid = (await client.post("/v1/sessions")).json()["session_id"]
        resp = await client.post(
            f"/v1/sessions/{sid}/models", json={"model_yaml": _with_examples(TYPO)}
        )
        assert resp.status_code == 422, resp.text
        [error] = resp.json()["detail"]["errors"]
        assert (error["code"], error["path"]) == ("EXAMPLE_QUERY_INVALID", "examples[0].query")

    def test_obsl_validate_fails(self, tmp_path: Path) -> None:
        path = tmp_path / "model.yaml"
        path.write_text(_with_examples(TYPO), encoding="utf-8")
        result = CliRunner().invoke(cli_app, ["validate", str(path), "-f", "json"])
        assert result.exit_code == 1
        [error] = json.loads(result.stdout)["errors"]
        assert error["code"] == "EXAMPLE_QUERY_INVALID"
