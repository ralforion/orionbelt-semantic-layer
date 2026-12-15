"""A dataset's ``source`` as a table named by its parts (apache/ossie#704).

``source`` may be ``{kind: table, identifier: [...]}``: the names of the table
and of what holds it, outermost first, each as stored, so a name may contain a
dot. The import crashed on it (``'dict' object has no attribute 'split'``); the
export wrote ``database.schema.code`` as a string, which splits a name with a
dot in it into two.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

import osi_orionbelt.converter as conv


def _field(name: str) -> dict[str, Any]:
    return {"name": name, "expression": {"sql": name}}


def _doc(*datasets: dict[str, Any], **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {"version": "0.3.0.dev0", "name": "sources", "datasets": list(datasets)}
    doc.update(extra)
    return doc


def _dataset(name: str, source: Any) -> dict[str, Any]:
    return {"name": name, "source": source, "fields": [_field("id"), _field("amount")]}


def _table(*parts: str) -> dict[str, Any]:
    return {"kind": "table", "identifier": list(parts)}


def _objects(doc: dict[str, Any]) -> dict[str, tuple[str, str, str]]:
    obml = conv.OSItoOBML(copy.deepcopy(doc)).convert()
    return {
        name: (obj["database"], obj["schema"], obj["code"])
        for name, obj in obml["dataObjects"].items()
    }


class TestImport:
    def test_upstream_example(self) -> None:
        # apache/ossie examples/dataset_sources.yaml: a string, three parts with
        # a dot in the last, and one part.
        doc = _doc(
            _dataset("customers", "crm.public.customers"),
            _dataset("eu_customers", _table("prod", "sales", "eu.customers")),
            _dataset("refunds", _table("refunds")),
        )
        assert conv.validate_osi(doc).schema_errors == []
        assert _objects(doc) == {
            "customers": ("crm", "public", "customers"),
            "eu_customers": ("prod", "sales", "eu.customers"),
            "refunds": ("ANALYTICS", "PUBLIC", "refunds"),
        }

    def test_two_parts_are_the_schema_and_the_table(self) -> None:
        doc = _doc(_dataset("orders", _table("sales", "orders")))
        assert _objects(doc) == {"orders": ("ANALYTICS", "sales", "orders")}

    def test_a_metric_naming_the_table_resolves_to_its_dataset(self) -> None:
        # References resolve by the dataset name and, failing that, by the table.
        doc = _doc(
            _dataset("orders", _table("wh", "public", "fact_orders")),
            metrics=[{"name": "revenue", "expression": {"sql": "SUM(fact_orders.amount)"}}],
        )
        obml = conv.OSItoOBML(doc).convert()
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    @pytest.mark.parametrize(
        ("source", "message"),
        [
            (_table("a", "b", "c", "d"), "has 4 parts; OBML names a table by at most three"),
            ({"kind": "view", "identifier": ["v"]}, "a source of kind 'view' is not supported"),
            ({"identifier": ["t"]}, "a source of kind None is not supported"),
            (_table(), "a table source needs an 'identifier'"),
            ({"kind": "table"}, "a table source needs an 'identifier'"),
            (_table("wh", ""), "a table source needs an 'identifier'"),
        ],
    )
    def test_a_source_it_cannot_read_is_refused_by_name(self, source: Any, message: str) -> None:
        with pytest.raises(ValueError, match=f"^Dataset 'orders': .*{message}"):
            conv.OSItoOBML(_doc(_dataset("orders", source))).convert()


def _obml(**objects: dict[str, Any]) -> dict[str, Any]:
    data_objects = {
        name: {**obj, "columns": {"Amount": {"code": "amount", "abstractType": "float"}}}
        for name, obj in objects.items()
    }
    return {"version": 1.0, "dataObjects": data_objects}


def _sources(obml: dict[str, Any]) -> dict[str, Any]:
    osi = conv.OBMLtoOSI(obml).convert()
    assert conv.validate_osi(osi).schema_errors == []
    return {d["name"]: d["source"] for d in osi["datasets"]}


class TestExport:
    def test_a_table_is_written_by_its_parts(self) -> None:
        obml = _obml(Orders={"database": "WH", "schema": "PUBLIC", "code": "orders"})
        assert _sources(obml) == {"Orders": _table("WH", "PUBLIC", "orders")}

    def test_a_name_with_a_dot_stays_one_part(self) -> None:
        obml = _obml(EU={"database": "prod", "schema": "sales", "code": "eu.customers"})
        assert _sources(obml) == {"EU": _table("prod", "sales", "eu.customers")}

    def test_empty_leading_parts_are_left_out(self) -> None:
        obml = _obml(
            A={"database": "", "schema": "sales", "code": "a"},
            B={"database": "", "schema": "", "code": "b"},
        )
        assert _sources(obml) == {"A": _table("sales", "a"), "B": _table("b")}

    def test_a_database_without_a_schema_stays_a_string(self) -> None:
        # An identifier part cannot be empty, and two parts read back as the schema.
        obml = _obml(Orders={"database": "WH", "schema": "", "code": "orders"})
        assert _sources(obml) == {"Orders": "WH..orders"}

    @pytest.mark.parametrize(
        "obj",
        [
            {"database": "WH", "schema": "PUBLIC", "code": "orders"},
            {"database": "prod", "schema": "sales", "code": "eu.customers"},
            {"database": "", "schema": "sales", "code": "orders"},
            {"database": "WH", "schema": "", "code": "orders"},
        ],
    )
    def test_round_trip_keeps_the_table(self, obj: dict[str, str]) -> None:
        back = conv.OSItoOBML(conv.OBMLtoOSI(_obml(Orders=obj)).convert()).convert()
        restored = back["dataObjects"]["Orders"]
        expected_database = obj["database"] or "ANALYTICS"
        assert (restored["database"], restored["schema"], restored["code"]) == (
            expected_database,
            obj["schema"],
            obj["code"],
        )
