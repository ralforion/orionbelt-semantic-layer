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
"""Relationship cardinality: Ossie ``cardinality`` <-> OBML ``joinType``.

A relationship declares which of its sides is the one side with ``cardinality``
(apache/ossie#794); without it, ``ManyToOne``. The datasets' primary_key /
unique_keys can only take a declared one side back: join columns that cover
none of the keys a dataset declares can match many of its rows. An OBML join
goes from a many side to a one side, so a ``OneToMany`` relationship becomes a
join from ``to`` back to ``from``.
"""

from __future__ import annotations

from typing import Any

import osi_orionbelt.converter as conv


def _field(name: str) -> dict[str, Any]:
    return {"name": name, "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": name}]}}


def _model(
    *,
    from_columns: list[str],
    to_columns: list[str],
    to_primary_key: list[str] | None = None,
    to_unique_keys: list[list[str]] | None = None,
    from_primary_key: list[str] | None = None,
    cardinality: str | None = None,
) -> dict[str, Any]:
    orders: dict[str, Any] = {
        "name": "Orders",
        "source": "A.P.ORDERS",
        "fields": [_field(c) for c in ("customer_id", "id")],
    }
    customers: dict[str, Any] = {
        "name": "Customers",
        "source": "A.P.CUSTOMERS",
        "fields": [_field(c) for c in ("id", "region_id")],
    }
    if to_primary_key:
        customers["primary_key"] = to_primary_key
    if to_unique_keys:
        customers["unique_keys"] = to_unique_keys
    if from_primary_key:
        orders["primary_key"] = from_primary_key
    relationship: dict[str, Any] = {
        "name": "orders_customers",
        "from": "Orders",
        "to": "Customers",
        "from_columns": from_columns,
        "to_columns": to_columns,
    }
    if cardinality:
        relationship["cardinality"] = cardinality
    return {
        "version": "0.2.0.dev0",
        "name": "sales",
        "datasets": [orders, customers],
        "relationships": [relationship],
    }


def _joins(osi: dict[str, Any]) -> tuple[list[tuple[str, str, str]], list[str]]:
    """``(data object, joinType, joinTo)`` of each OBML join, and the warnings."""
    c = conv.OSItoOBML(osi)
    obml = c.convert()
    joins = [
        (name, join["joinType"], join["joinTo"])
        for name, do in obml["dataObjects"].items()
        for join in do.get("joins", [])
    ]
    return joins, c.warnings


def _join_type(osi: dict[str, Any]) -> tuple[str | None, list[str]]:
    joins, warnings = _joins(osi)
    return (joins[0][1] if joins else None), warnings


class TestCardinalityInference:
    def test_fk_to_primary_key_is_many_to_one(self) -> None:
        jt, warnings = _join_type(
            _model(from_columns=["customer_id"], to_columns=["id"], to_primary_key=["id"])
        )
        assert jt == "many-to-one"
        assert not any("defaulting" in w for w in warnings)

    def test_fk_to_unique_key_is_many_to_one(self) -> None:
        jt, _ = _join_type(
            _model(from_columns=["customer_id"], to_columns=["id"], to_unique_keys=[["id"]])
        )
        assert jt == "many-to-one"

    def test_both_sides_unique_stays_many_to_one_without_a_cardinality(self) -> None:
        # Absent means ManyToOne; keys never make a relationship one-to-one.
        jt, _ = _join_type(
            _model(
                from_columns=["customer_id"],
                to_columns=["id"],
                to_primary_key=["id"],
                from_primary_key=["customer_id"],
            )
        )
        assert jt == "many-to-one"

    def test_target_has_keys_but_fk_is_not_one_is_many_to_many(self) -> None:
        # Customers has a PK on `id`, but the FK points at `region_id` (not a
        # unique key) -> a source row can match many targets -> fan-out.
        jt, warnings = _join_type(
            _model(from_columns=["customer_id"], to_columns=["region_id"], to_primary_key=["id"])
        )
        assert jt == "many-to-many"
        assert any(
            "declares 'Customers' a one side" in w and "imported as many-to-many" in w
            for w in warnings
        )

    def test_keyless_target_is_many_to_one_as_declared(self) -> None:
        # The default declares Customers the one side; nothing says otherwise.
        jt, warnings = _join_type(_model(from_columns=["customer_id"], to_columns=["id"]))
        assert jt == "many-to-one"
        assert not any("Relationship" in w for w in warnings)

    def test_composite_key_superset_is_unique(self) -> None:
        # to_columns is a superset of the composite PK -> still unique.
        jt, _ = _join_type(
            _model(
                from_columns=["customer_id"],
                to_columns=["id", "region_id"],
                to_primary_key=["id", "region_id"],
            )
        )
        assert jt == "many-to-one"

    def test_case_insensitive_key_match(self) -> None:
        jt, _ = _join_type(
            _model(from_columns=["customer_id"], to_columns=["ID"], to_primary_key=["id"])
        )
        assert jt == "many-to-one"


class TestDeclaredCardinality:
    def test_one_to_one(self) -> None:
        joins, _ = _joins(
            _model(from_columns=["customer_id"], to_columns=["id"], cardinality="OneToOne")
        )
        assert joins == [("Orders", "one-to-one", "Customers")]

    def test_many_to_one(self) -> None:
        joins, _ = _joins(
            _model(from_columns=["customer_id"], to_columns=["id"], cardinality="ManyToOne")
        )
        assert joins == [("Orders", "many-to-one", "Customers")]

    def test_one_to_many_joins_from_to_back_to_from(self) -> None:
        # Each Customers row matches at most one Orders row: Orders is the one
        # side, and the OBML join goes from Customers to it.
        osi = _model(from_columns=["customer_id"], to_columns=["id"], cardinality="OneToMany")
        c = conv.OSItoOBML(osi)
        obml = c.convert()
        assert "joins" not in obml["dataObjects"]["Orders"]
        assert obml["dataObjects"]["Customers"]["joins"] == [
            {
                "joinType": "many-to-one",
                "joinTo": "Orders",
                "columnsFrom": ["id"],
                "columnsTo": ["customer_id"],
            }
        ]

    def test_a_one_side_the_keys_disprove_is_taken_back(self) -> None:
        # OneToOne, but `region_id` is no key of Customers: each Orders row may
        # match many Customers rows, and only Orders stays a one side.
        joins, warnings = _joins(
            _model(
                from_columns=["customer_id"],
                to_columns=["region_id"],
                to_primary_key=["id"],
                cardinality="OneToOne",
            )
        )
        assert joins == [("Customers", "many-to-one", "Orders")]
        assert any("imported as many-to-one from 'Customers' to 'Orders'" in w for w in warnings)

    def test_one_to_many_the_keys_disprove_is_many_to_many(self) -> None:
        joins, warnings = _joins(
            _model(
                from_columns=["customer_id"],
                to_columns=["id"],
                from_primary_key=["id"],
                cardinality="OneToMany",
            )
        )
        assert joins == [("Orders", "many-to-many", "Customers")]
        assert any("declares 'Orders' a one side" in w for w in warnings)

    def test_a_pre_cardinality_type_is_still_read(self) -> None:
        osi = _model(from_columns=["customer_id"], to_columns=["id"])
        osi["relationships"][0]["type"] = "one_to_one"
        assert _join_type(osi)[0] == "one-to-one"


def _obml(join_type: str) -> dict[str, Any]:
    return {
        "version": 1.0,
        "dataObjects": {
            "Orders": {
                "code": "ORDERS",
                "database": "A",
                "schema": "P",
                "columns": {
                    "id": {"code": "id", "abstractType": "string"},
                    "customer_id": {"code": "customer_id", "abstractType": "string"},
                },
                "joins": [
                    {
                        "joinType": join_type,
                        "joinTo": "Customers",
                        "columnsFrom": ["customer_id"],
                        "columnsTo": ["id"],
                    }
                ],
            },
            "Customers": {
                "code": "CUSTOMERS",
                "database": "A",
                "schema": "P",
                "columns": {"id": {"code": "id", "abstractType": "string"}},
            },
        },
    }


class TestExportedCardinality:
    def test_many_to_one_and_one_to_one_are_written(self) -> None:
        for join_type, cardinality in (("many-to-one", "ManyToOne"), ("one-to-one", "OneToOne")):
            osi = conv.OBMLtoOSI(_obml(join_type)).convert()
            (rel,) = osi["relationships"]
            assert rel["cardinality"] == cardinality
            assert conv.validate_osi(osi).valid

    def test_many_to_many_has_no_ossie_value_and_is_kept(self) -> None:
        exporter = conv.OBMLtoOSI(_obml("many-to-many"))
        osi = exporter.convert()
        (rel,) = osi["relationships"]
        # Absent reads as ManyToOne to other tools, which the warning says.
        assert "cardinality" not in rel
        assert rel["nonportable_extensions"] == [
            {"vendor_name": "ORIONBELT", "data": {"obml_join_type": "many-to-many"}}
        ]
        assert any("Ossie has no cardinality for" in w for w in exporter.warnings)
        assert conv.validate_osi(osi).valid
        joins, _ = _joins(osi)
        assert joins == [("Orders", "many-to-many", "Customers")]

    def test_one_to_one_round_trips(self) -> None:
        osi = conv.OBMLtoOSI(_obml("one-to-one")).convert()
        assert _joins(osi)[0] == [("Orders", "one-to-one", "Customers")]
