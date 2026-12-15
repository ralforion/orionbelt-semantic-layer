# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""Offline guard on the vendored Apache Ossie core-spec schema.

Documents the structural surface the converter depends on and fails loudly if a
schema sync removes it - a conscious-review gate that complements the networked
weekly drift workflow (``.github/workflows/ossie-schema-drift.yml``). Also
exercises the drift-diff logic without touching the network.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

from osi_orionbelt._common import _OSI_PREVIOUS_VERSION, _OSI_VERSION

_PKG_ROOT = Path(__file__).resolve().parent.parent
_SCHEMA = _PKG_ROOT / "src" / "osi_orionbelt" / "schemas" / "osi-schema.json"
_PREVIOUS_SCHEMA = _SCHEMA.with_name(f"osi-schema-{_OSI_PREVIOUS_VERSION}.json")
_DRIFT_SCRIPT = _PKG_ROOT / "scripts" / "check_ossie_schema_drift.py"


def _load_schema() -> dict[str, Any]:
    return json.loads(_SCHEMA.read_text())


def _defs(schema: dict[str, Any]) -> dict[str, Any]:
    return schema.get("$defs") or schema.get("definitions") or {}


def _drift_module() -> Any:
    spec = importlib.util.spec_from_file_location("_ossie_drift", _DRIFT_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestVendoredSchemaContract:
    """The converter relies on these; a sync that drops them must fail here."""

    def test_datatype_enum_present_and_complete(self) -> None:
        dt = _defs(_load_schema()).get("DataType")
        assert dt is not None, "upstream added DataType; vendored copy must carry it"
        assert set(dt["enum"]) == {
            "String",
            "Integer",
            "Decimal",
            "Float",
            "Boolean",
            "Date",
            "Time",
            "DateTime",
            "DateTimeTz",
            "Opaque",
        }

    def test_field_and_metric_carry_datatype(self) -> None:
        defs = _defs(_load_schema())
        assert "datatype" in defs["Field"]["properties"]
        assert "datatype" in defs["Metric"]["properties"]

    def test_dataset_carries_keys_for_cardinality_inference(self) -> None:
        props = _defs(_load_schema())["Dataset"]["properties"]
        assert "primary_key" in props
        assert "unique_keys" in props

    def test_version_const_pinned(self) -> None:
        # The schema hard-pins the document version, and the export writes the
        # converter's. When Ossie moves it, both have to move together.
        version = _load_schema().get("properties", {}).get("version", {}).get("const")
        assert version == "0.3.0.dev0" == _OSI_VERSION

    def test_previous_version_schema_is_kept(self) -> None:
        # A document declaring 0.2.0.dev0 is validated against its own schema.
        previous = json.loads(_PREVIOUS_SCHEMA.read_text())
        assert previous["properties"]["version"]["const"] == _OSI_PREVIOUS_VERSION

    def test_expression_sql_form_and_dataset_metrics(self) -> None:
        # The two 0.3.0.dev0 shapes the import rewrites (``_ossie_v03``).
        defs = _defs(_load_schema())
        assert "sql" in defs["Expression"]["properties"]
        assert "metrics" in defs["Dataset"]["properties"]

    def test_relationship_declares_cardinality(self) -> None:
        # The import maps each value to an OBML join (apache/ossie#794); a new
        # one has to be mapped too.
        defs = _defs(_load_schema())
        assert defs["Relationship"]["properties"]["cardinality"] == {"$ref": "#/$defs/Cardinality"}
        assert set(defs["Cardinality"]["enum"]) == {"ManyToOne", "OneToMany", "OneToOne"}

    def test_expression_names_other_dialects_nonportable(self) -> None:
        # apache/ossie#817 renamed ``dialects``; the export writes the new key.
        props = _defs(_load_schema())["Expression"]["properties"]
        assert "nonportable_dialects" in props
        assert "dialects" not in props

    def test_dataset_source_is_a_string_or_a_table(self) -> None:
        # The import reads a string and kind ``table`` (apache/ossie#704), and
        # refuses any other kind: a new one has to be mapped.
        defs = _defs(_load_schema())
        assert defs["Dataset"]["properties"]["source"] == {"$ref": "#/$defs/Source"}
        assert defs["Source"]["type"] == ["string", "object"]
        assert defs["Source"]["else"]["properties"]["kind"]["enum"] == ["table"]
        table = defs["TableSource"]
        assert set(table["properties"]) == {"kind", "identifier"}
        assert table["properties"]["identifier"]["items"] == {"type": "string", "minLength": 1}

    def test_field_and_metric_carry_presentation_metadata(self) -> None:
        # Kept by the import and written back by the export (apache/ossie#287).
        defs = _defs(_load_schema())
        for owner in ("Field", "Metric"):
            assert {"display_name", "extended_metadata"} <= set(defs[owner]["properties"])


class TestDriftDiff:
    """The drift-diff logic reports nothing for identical schemas, and reports
    exactly the delta for a mutated one."""

    def test_identical_is_in_sync(self) -> None:
        schema = _load_schema()
        assert _drift_module().diff(schema, schema) == []

    def test_added_property_is_reported(self) -> None:
        mod = _drift_module()
        base = _load_schema()
        mutated = json.loads(json.dumps(base))
        _defs(mutated)["Relationship"]["properties"]["join_kind"] = {"type": "string"}
        lines = mod.diff(base, mutated)
        assert any("join_kind" in line and "property added upstream" in line for line in lines)

    def test_version_flip_is_reported(self) -> None:
        # A .dev0 -> released 0.2.0 flip is drift even if $defs are identical.
        mod = _drift_module()
        base = _load_schema()
        mutated = json.loads(json.dumps(base))
        mutated["properties"]["version"]["const"] = "0.2.0"
        lines = mod.diff(base, mutated)
        assert any("version` const changed" in line for line in lines)
        # Reported once, not again as a change of the document root.
        assert len(lines) == 1
        # Sanity: without the version change, identical schemas are in sync.
        assert mod.diff(base, base) == []

    def test_a_changed_property_type_is_reported(self) -> None:
        # Dataset.source became a $ref to Source (apache/ossie#704): same
        # property names, so the surface alone reported nothing for Dataset.
        mod = _drift_module()
        base = _load_schema()
        mutated = json.loads(json.dumps(base))
        _defs(mutated)["Dataset"]["properties"]["source"] = {"type": "string"}
        assert mod.diff(base, mutated) == ["- `Dataset`: **property changed upstream** `source`"]

    def test_a_reworded_definition_is_reported(self) -> None:
        # apache/ossie#868 changed a rule by rewording descriptions alone.
        mod = _drift_module()
        base = _load_schema()
        mutated = json.loads(json.dumps(base))
        _defs(mutated)["Dialect"]["description"] = "Reworded."
        assert mod.diff(base, mutated) == ["- `Dialect`: **changed upstream:** `description`"]

    def test_a_changed_document_root_is_reported(self) -> None:
        mod = _drift_module()
        base = _load_schema()
        mutated = json.loads(json.dumps(base))
        mutated["required"] = [*mutated.get("required", []), "owner"]
        assert mod.diff(base, mutated) == ["- **document root changed upstream:** `required`"]


class _Response:
    """Stands in for the ``urlopen`` context manager; *body* may be an error ``read`` raises."""

    def __init__(self, body: bytes | Exception) -> None:
        self._body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class TestDriftExitCodes:
    """A broken check must fail the run; only a transient fetch failure may skip.

    Upstream renamed ``osi-schema.json`` to ``ossie-schema.json``; the check got a
    404, printed "skipping" and exited 0 for weeks, which read as "in sync".
    """

    def _run(self, monkeypatch: Any, outcome: Any, *, on_read: bool = False) -> int:
        mod = _drift_module()

        def fake_urlopen(url: str, timeout: int) -> _Response:
            if isinstance(outcome, Exception) and not on_read:
                raise outcome
            return _Response(outcome)

        monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(mod.sys, "argv", ["check_ossie_schema_drift.py"])
        return int(mod.main())

    def test_points_at_the_current_upstream_file(self) -> None:
        assert _drift_module().UPSTREAM_URL.endswith("/core-spec/ossie-schema.json")

    def test_in_sync_exits_zero(self, monkeypatch: Any) -> None:
        assert self._run(monkeypatch, _SCHEMA.read_bytes()) == 0

    def test_drift_exits_one(self, monkeypatch: Any) -> None:
        mutated = _load_schema()
        mutated["properties"]["version"]["const"] = "9.9.9"
        assert self._run(monkeypatch, json.dumps(mutated).encode()) == 1

    def test_missing_upstream_file_exits_two(self, monkeypatch: Any) -> None:
        gone = urllib.error.HTTPError("u", 404, "Not Found", Message(), None)
        assert self._run(monkeypatch, gone) == 2

    def test_non_json_answer_exits_two(self, monkeypatch: Any) -> None:
        assert self._run(monkeypatch, b"<html>moved</html>") == 2

    def test_network_failure_skips(self, monkeypatch: Any) -> None:
        assert self._run(monkeypatch, urllib.error.URLError("no route to host")) == 0

    def test_server_error_skips(self, monkeypatch: Any) -> None:
        busy = urllib.error.HTTPError("u", 503, "Unavailable", Message(), None)
        assert self._run(monkeypatch, busy) == 0

    def test_a_response_cut_short_skips(self, monkeypatch: Any) -> None:
        # ``read`` raises IncompleteRead, an HTTPException rather than an
        # OSError; escaping, it exited 1 and filed a drift issue with no report.
        short = http.client.IncompleteRead(b"{", 4096)
        assert self._run(monkeypatch, short, on_read=True) == 0

    def test_json_that_is_not_an_object_exits_two(self, monkeypatch: Any) -> None:
        assert self._run(monkeypatch, b"[]") == 2

    def test_an_unexpected_error_exits_two_not_one(self, monkeypatch: Any) -> None:
        assert self._run(monkeypatch, RuntimeError("boom")) == 2
