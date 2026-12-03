# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Business Rules tab's callbacks: listing, testing one rule, the report, and errors."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

pytest.importorskip("gradio", reason="gradio required for the UI handlers")
pytest.importorskip("pandas", reason="pandas required for the results table")

from orionbelt.ui import api_client  # noqa: E402
from orionbelt.ui.handlers import (  # noqa: E402
    evaluate_all_rules_ui,
    evaluate_rule_ui,
    load_rules,
    rule_definition,
    rule_definition_yaml,
    select_rule,
    selected_rule_label,
)

_MODEL = "version: 1.0\ndataObjects: {}\n"


def _visible(update: object) -> bool:
    assert isinstance(update, dict)
    return bool(update.get("visible"))


def _client(status_code: int, body: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = body
    resp.text = str(body)
    client = MagicMock()
    client.request.return_value = resp
    return client


def _with(client: MagicMock):
    return patch.object(
        api_client,
        "_ensure_session_and_model",
        return_value=(client, "s1", "m1", {"session_id": "s1"}, {"model_id": "m1"}),
    )


_LISTING = {
    "dialect": "duckdb",
    "rules": [
        {
            "name": "High Return Rate",
            "type": "classification",
            "level": "aggregate",
            "findings": "matches",
            "severity": None,
            "grain": ["Product Category"],
            "measures": ["Return Rate"],
            "depends_on": [],
            "executable": True,
            "error": None,
        },
        {
            "name": "Broken",
            "type": "validation",
            "level": "aggregate",
            "findings": "violations",
            "severity": "error",
            "grain": ["X"],
            "measures": ["Y"],
            "depends_on": [],
            "executable": False,
            "error": "Unknown dimension X",
        },
    ],
    "statistics": {
        "total": 2,
        "by_type": {"classification": 1, "validation": 1},
        "by_level": {"aggregate": 2},
        "by_severity": {"error": 1},
        "executable": 1,
        "not_executable": 1,
    },
}


class TestLoad:
    def test_lists_rules_with_statistics(self) -> None:
        client = _client(200, _LISTING)
        with _with(client):
            stats, table, picker, session, model = load_rules(
                _MODEL, "http://api", "duckdb", None, None
            )
        client.request.assert_called_once_with(
            "GET", "/v1/sessions/s1/models/m1/rules?dialect=duckdb", json=None, timeout=300
        )
        assert stats.startswith("**2 rules** on `duckdb`")
        assert "executable 1, not executable 1" in stats
        assert _visible(table)
        frame = table["value"]
        assert list(frame["rule"]) == ["High Return Rate", "Broken"]
        assert frame.iloc[1]["executable"] == "no: Unknown dimension X"
        assert picker["value"] == "High Return Rate"
        assert session == {"session_id": "s1"} and model == {"model_id": "m1"}

    def test_no_rules(self) -> None:
        with _with(_client(200, {"dialect": "duckdb", "rules": [], "statistics": {"total": 0}})):
            stats, table, picker, _, _ = load_rules(_MODEL, "http://api", "", None, None)
        assert "declares no rules" in stats
        assert not _visible(table) and picker["value"] == ""

    def test_api_error_is_shown(self) -> None:
        with _with(_client(404, {"detail": "Model 'm1' not found"})):
            stats, table, _, _, _ = load_rules(_MODEL, "http://api", "", None, None)
        assert stats.startswith("**Error:**") and "not found" in stats
        assert not _visible(table)

    def test_placeholder_editor(self) -> None:
        stats, table, _, _, _ = load_rules("# API unreachable\n", "http://api", "", None, None)
        assert stats == "**Error:** No model loaded."


class TestTestRule:
    def test_findings_render(self) -> None:
        body = {
            "name": "High Return Rate",
            "type": "classification",
            "level": "aggregate",
            "findings": "matches",
            "severity": None,
            "columns": [{"name": "Product Category"}, {"name": "Return Rate"}],
            "rows": [["Toys", "12.5%"]],
            "row_count": 1,
            "execution_time_ms": 12.4,
            "cached": False,
        }
        client = _client(200, body)
        with _with(client):
            status, table, _, _ = evaluate_rule_ui(
                _MODEL, "http://api", "duckdb", "High Return Rate", None, None
            )
        client.request.assert_called_once_with(
            "POST",
            "/v1/sessions/s1/models/m1/rules/High Return Rate/evaluate",
            json={"format_values": True, "dialect": "duckdb"},
            timeout=300,
        )
        assert status == "**High Return Rate**: 1 matches (classification, aggregate) in 12 ms"
        assert _visible(table) and list(table["value"].columns) == [
            "Product Category",
            "Return Rate",
        ]

    def test_no_findings_hides_the_table(self) -> None:
        body = {
            "name": "Non-Negative Margin",
            "type": "validation",
            "level": "aggregate",
            "findings": "violations",
            "severity": "error",
            "columns": [{"name": "Product Category"}, {"name": "Gross Margin"}],
            "rows": [],
            "row_count": 0,
            "execution_time_ms": 3.0,
            "cached": True,
        }
        with _with(_client(200, body)):
            status, table, _, _ = evaluate_rule_ui(
                _MODEL, "http://api", "", "Non-Negative Margin", None, None
            )
        assert status.startswith(
            "**Non-Negative Margin**: 0 violations (validation, aggregate, severity error)"
        )
        assert status.endswith("(cached)")
        assert not _visible(table)

    def test_execution_disabled_is_shown(self) -> None:
        with _with(_client(503, {"detail": "Query execution is not available."})):
            status, table, _, _ = evaluate_rule_ui(_MODEL, "http://api", "", "R", None, None)
        assert status.startswith("**Error:**") and "not available" in status

    def test_no_rule_picked(self) -> None:
        status, table, _, _ = evaluate_rule_ui(_MODEL, "http://api", "", None, None, None)
        assert status == "Pick a rule to test." and not _visible(table)


class TestTestAll:
    def test_report_renders(self) -> None:
        body = {
            "dialect": "duckdb",
            "elapsed_ms": 40.0,
            "summary": {"total": 2, "executed": 1, "with_findings": 1, "failed": 1, "skipped": 0},
            "results": [
                {
                    "name": "A",
                    "type": "classification",
                    "findings": "matches",
                    "status": "executed",
                    "finding_count": 3,
                    "severity": None,
                    "cached": True,
                    "elapsed_ms": 10.2,
                    "error": None,
                },
                {
                    "name": "B",
                    "type": "validation",
                    "findings": "violations",
                    "status": "failed",
                    "finding_count": None,
                    "severity": "error",
                    "cached": False,
                    "elapsed_ms": 1.0,
                    "error": "boom",
                },
            ],
        }
        client = _client(200, body)
        with _with(client):
            text, table, _, _ = evaluate_all_rules_ui(_MODEL, "http://api", "duckdb", None, None)
        client.request.assert_called_once_with(
            "POST",
            "/v1/sessions/s1/models/m1/rules/evaluate",
            json={"limit": 20, "include_rows": False, "format_values": True, "dialect": "duckdb"},
            timeout=300,
        )
        assert text.startswith(
            "**Report** (duckdb, 40 ms): 2 rules, 1 executed, 1 with findings, 1 failed"
        )
        frame = table["value"]
        assert list(frame["status"]) == ["executed", "failed"]
        assert list(frame["count"]) == [3, ""]
        assert list(frame["error"]) == ["", "boom"]

    def test_unreachable_api(self) -> None:
        import httpx

        with patch.object(
            api_client, "_ensure_session_and_model", side_effect=httpx.ConnectError("x")
        ):
            text, table, _, _ = evaluate_all_rules_ui(_MODEL, "http://nope:1", "", None, None)
        assert text == "**Error:** API unreachable at http://nope:1."
        assert not _visible(table)


class TestRuleDefinition:
    _DETAIL = {
        "name": "Healthy Category",
        "type": "validation",
        "severity": "warning",
        "grain": ["Product Category"],
        "description": "A category that sells must not be a high-return one",
        "owner": None,
        "synonyms": [],
        "condition": {
            "all": [
                {"field": "Total Sales", "op": ">", "value": 0},
                {"not": {"rule": "High Return Rate"}},
            ]
        },
        "external_concept_mappings": [
            {
                "concept": "corp:HealthyCategory",
                "expanded_iri": "https://corp.example/HealthyCategory",
                "relation": "exact",
                "justification": "curated",
                "source": None,
                "ontology_version": "2026.1",
                "confidence": 0.9,
                "comment": "",
            }
        ],
    }

    def test_yaml_is_the_obml_definition_in_key_order(self) -> None:
        text = rule_definition_yaml(self._DETAIL)
        assert text.startswith("Healthy Category:\n  type: validation\n")
        keys = [
            line[2:].split(":")[0]
            for line in text.splitlines()
            if line.startswith("  ") and line[2] not in " -"
        ]
        assert keys == [
            "type",
            "description",
            "severity",
            "grain",
            "condition",
            "externalConceptMappings",
        ]
        assert "- not:\n        rule: High Return Rate" in text
        mapping = yaml.safe_load(text)["Healthy Category"]["externalConceptMappings"][0]
        assert mapping == {
            "concept": "corp:HealthyCategory",
            "relation": "exact",
            "justification": "curated",
            "ontologyVersion": "2026.1",
            "confidence": 0.9,
        }  # authored fields kept, empty ones and the derived expanded_iri dropped

    def test_default_type_is_omitted(self) -> None:
        text = rule_definition_yaml(
            {
                "name": "R",
                "type": "classification",
                "condition": {"field": "A", "op": "=", "value": 1},
            }
        )
        assert text == "R:\n  condition:\n    field: A\n    op: '='\n    value: 1\n"

    def test_hidden_unless_shown_and_picked(self) -> None:
        update, _, _ = rule_definition(_MODEL, "http://api", "", "R", False, None, None)
        assert not _visible(update)
        update, _, _ = rule_definition(_MODEL, "http://api", "", None, True, None, None)
        assert not _visible(update)

    def test_fetches_and_renders_the_picked_rule(self) -> None:
        client = _client(200, self._DETAIL)
        with _with(client):
            update, session, model = rule_definition(
                _MODEL, "http://api", "duckdb", "Healthy Category", True, None, None
            )
        client.request.assert_called_once_with(
            "GET",
            "/v1/sessions/s1/models/m1/rules/Healthy Category?dialect=duckdb",
            json=None,
            timeout=300,
        )
        assert _visible(update) and update["value"].startswith("Healthy Category:\n")
        assert session == {"session_id": "s1"} and model == {"model_id": "m1"}

    def test_error_is_shown_as_a_comment(self) -> None:
        with _with(_client(404, {"detail": "Rule 'Nope' not found"})):
            update, _, _ = rule_definition(_MODEL, "http://api", "", "Nope", True, None, None)
        assert (
            _visible(update) and update["value"].startswith("# ") and "not found" in update["value"]
        )


class TestSelectRule:
    def _table(self):
        import pandas as pd

        return pd.DataFrame({"rule": ["Electronics Sale", "High Return Rate"], "type": ["c", "c"]})

    def _evt(self, data: dict | None):
        evt = SimpleNamespace()
        evt._data = data
        return evt

    def test_row_click_selects_that_rule_from_any_column(self) -> None:
        update = select_rule(self._table(), self._evt({"index": [1, 1], "value": "c"}))
        assert update["value"] == "High Return Rate"

    def test_events_without_a_row_leave_the_selection(self) -> None:
        for data in (None, {}, {"index": None}, {"index": [5, 0]}, {"index": [[0, 0], [1, 0]]}):
            assert "value" not in select_rule(self._table(), self._evt(data))
        assert "value" not in select_rule(None, self._evt({"index": [0, 0]}))

    def test_label_names_the_selection_or_says_how_to_make_one(self) -> None:
        assert selected_rule_label("High Return Rate") == "Selected rule: **High Return Rate**"
        assert "click a row" in selected_rule_label("")
