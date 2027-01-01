# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Two raw fields whose references differ only in where the dot is are two
columns on every engine.

BigQuery takes no dot in a column's name, so a raw field's column is named
``Events__a__b`` there for ``Events.a__b``. ``Events__a.b`` would be the same
name, and BigQuery refused the query: two facts' fields in one union
("Column name Events__a__b is ambiguous"), and two objects' fields in one
result. The second field is ``Events__a__b_2`` there.

Two facts, ``Events`` and ``Events__a``, both of a product; a visit of a kind,
``Visits`` and ``Visits__a``:

==========  =====  ==========  =====
object      id     reference   value
==========  =====  ==========  =====
Events      e1     a__b        e-one
Events      e2     a__b        e-two
Events__a   r1     b           r-one
Visits      v1     a__b        v-one
Visits__a   k1     b           k-one
==========  =====  ==========  =====
"""

from __future__ import annotations

from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

MODEL_YAML = """
version: "1.0"
name: raw_field_names
dataObjects:
  Products:
    code: raw_names_products
    schema: '{schema}'
    columns:
      Product ID: {{code: id, abstractType: string, primaryKey: true}}
  Events:
    code: raw_names_events
    schema: '{schema}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Product: {{code: product_id, abstractType: string}}
      a__b: {{code: a_b, abstractType: string}}
    joins:
      - {{joinType: many-to-one, joinTo: Products, columnsFrom: [Product], columnsTo: [Product ID]}}
  Events__a:
    code: raw_names_events_a
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Product: {{code: product_id, abstractType: string}}
      b: {{code: b, abstractType: string}}
    joins:
      - {{joinType: many-to-one, joinTo: Products, columnsFrom: [Product], columnsTo: [Product ID]}}
  Visits:
    code: raw_names_visits
    schema: '{schema}'
    columns:
      Visit ID: {{code: id, abstractType: string, primaryKey: true}}
      Kind: {{code: kind_id, abstractType: string}}
      a__b: {{code: a_b, abstractType: string}}
    joins:
      - {{joinType: many-to-one, joinTo: Visits__a, columnsFrom: [Kind], columnsTo: [Kind ID]}}
  Visits__a:
    code: raw_names_kinds
    schema: '{schema}'
    columns:
      Kind ID: {{code: id, abstractType: string, primaryKey: true}}
      b: {{code: b, abstractType: string}}
"""


def _prepare(target: VendorTarget) -> SemanticModel:
    _create(target, "raw_names_products", [("id", 0)], [("p1",)])
    _create(
        target,
        "raw_names_events",
        [("id", 0), ("product_id", 0), ("a_b", 0)],
        [("e1", "p1", "e-one"), ("e2", "p1", "e-two")],
    )
    _create(
        target,
        "raw_names_events_a",
        [("id", 0), ("product_id", 0), ("b", 0)],
        [("r1", "p1", "r-one")],
    )
    _create(
        target, "raw_names_visits", [("id", 0), ("kind_id", 0), ("a_b", 0)], [("v1", "k1", "v-one")]
    )
    _create(target, "raw_names_kinds", [("id", 0), ("b", 0)], [("k1", "k-one")])
    raw, source_map = TrackedLoader().load_string(
        MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _rows(target: VendorTarget, model: SemanticModel, fields: list[str]) -> list[tuple[Any, ...]]:
    """The rows of *fields*, sorted; each row's column names distinct."""
    rows = _run(target, model, QueryObject.model_validate({"select": {"fields": fields}}))
    assert all(len(row) == len(fields) for row in rows), rows
    return sorted((tuple(row.values()) for row in rows), key=lambda r: tuple(v or "" for v in r))


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    cases: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {
        "two facts": (
            ["Events.a__b", "Events__a.b"],
            [(None, "r-one"), ("e-one", None), ("e-two", None)],
        ),
        "one fact": (["Visits.a__b", "Visits__a.b"], [("v-one", "k-one")]),
    }
    failures: dict[str, Any] = {}
    for case, (fields, want) in cases.items():
        try:
            got = _rows(target, model, fields)
        except Exception as exc:  # each case's outcome, not just the first
            failures[case] = str(exc).splitlines()[0][:160]
            continue
        if got != want:
            failures[case] = got
    assert not failures, f"{target.name}: {failures}"


def test_duckdb_raw_field_names(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_raw_field_names(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_raw_field_names(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_raw_field_names(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_raw_field_names(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_raw_field_names(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_raw_field_names(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_raw_field_names(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_raw_field_names(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_raw_field_names(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
