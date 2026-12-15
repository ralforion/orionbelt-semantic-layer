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
"""Apache Ossie 0.3.0.dev0 documents, read and written.

Ossie's compliance models (``fixtures/ossie_compliance``) are written in the
0.3.0.dev0 shape: ``expression: {sql: ...}``, metrics declared on their dataset,
and ``nonportable_extensions``. The import read none of it, so they converted to
a model with no measures at all.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import yaml
from _ossie_expression import dialect_entries

import osi_orionbelt.converter as conv

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ossie_compliance"


def _field(name: str, sql: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"name": name, "expression": {"sql": sql or name}, **extra}


def _shop(**extra: Any) -> dict[str, Any]:
    """Orders and customers, every expression in the ``sql`` form."""
    doc: dict[str, Any] = {
        "version": "0.3.0.dev0",
        "name": "shop",
        "datasets": [
            {
                "name": "orders",
                "source": "wh.public.orders",
                "primary_key": ["order_id"],
                "fields": [
                    _field("order_id"),
                    _field("customer_id"),
                    _field("amount", "amount_cents / 100.0"),
                ],
                "metrics": [
                    {"name": "total_revenue", "expression": {"sql": "SUM(amount)"}},
                    {"name": "order_count", "expression": {"sql": "COUNT(*)"}},
                ],
            },
            {
                "name": "customers",
                "source": "wh.public.customers",
                "primary_key": ["customer_id"],
                "fields": [_field("customer_id"), _field("region", dimension={})],
            },
        ],
        "relationships": [
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
    }
    doc.update(extra)
    return doc


def _convert(doc: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    converter = conv.OSItoOBML(copy.deepcopy(doc))
    return converter.convert(), converter.warnings


def _load(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((_FIXTURES / name).read_text())
    return loaded


def _stash(obml: dict[str, Any], key: str) -> list[Any]:
    for ext in obml.get("customExtensions", []):
        data = json.loads(ext["data"]) if ext.get("vendor") == "OSI" else {}
        if key in data:
            return list(data[key])
    return []


def _unconverted(obml: dict[str, Any]) -> list[str]:
    return [m["name"] for m in _stash(obml, "obml_unconverted_metrics")]


class TestSqlForm:
    def test_field_sql_is_the_column_code(self) -> None:
        obml, _ = _convert(_shop())
        # Read as the field name before, silently: `amount` for `amount_cents / 100.0`.
        amount = obml["dataObjects"]["orders"]["columns"]["amount"]
        assert amount["expression"] == "{amount_cents} / 100.0"

    def test_metric_sql_becomes_a_measure(self) -> None:
        doc = _shop(metrics=[{"name": "revenue", "expression": {"sql": "SUM(orders.amount)"}}])
        obml, _ = _convert(doc)
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    def test_sql_wins_over_an_ossie_dialect_entry(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"][2]["expression"] = {
            "sql": "amount_cents / 100.0",
            "dialects": [
                {"dialect": "OSSIE_SQL_2026", "expression": "stale"},
                {"dialect": "SNOWFLAKE", "expression": "amount_cents / 100"},
            ],
        }
        obml, _ = _convert(doc)
        amount = obml["dataObjects"]["orders"]["columns"]["amount"]
        assert amount["expression"] == "{amount_cents} / 100.0"


class TestNonportableDialects:
    """``expression.dialects`` is ``nonportable_dialects`` since apache/ossie#817."""

    def _revenue(self, expression: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        return _convert(_shop(metrics=[{"name": "revenue", "expression": expression}]))

    def test_a_metric_in_nonportable_dialects_only_is_a_measure(self) -> None:
        obml, _ = self._revenue(
            {"nonportable_dialects": [{"dialect": "SNOWFLAKE", "expression": "SUM(orders.amount)"}]}
        )
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    def test_the_key_before_the_rename_is_still_read(self) -> None:
        obml, _ = self._revenue(
            {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}
        )
        assert "revenue" in obml["measures"]

    def test_sql_wins_over_an_ossie_entry_in_the_list(self) -> None:
        obml, _ = self._revenue(
            {
                "sql": "SUM(orders.amount)",
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "SUM(orders.order_id)"}
                ],
            }
        )
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    def test_an_ossie_entry_alone_is_read_as_sql(self) -> None:
        # Opaque to Ossie since apache/ossie#868, and read as a SNOWFLAKE entry is.
        obml, _ = self._revenue(
            {
                "nonportable_dialects": [
                    {"dialect": "OSSIE_SQL_2026", "expression": "SUM(orders.amount)"}
                ]
            }
        )
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    def _round_trip(self, expression: dict[str, Any]) -> dict[str, Any]:
        obml, _ = self._revenue(copy.deepcopy(expression))
        assert _unconverted(obml) == ["revenue"]
        back = conv.OBMLtoOSI(obml).convert()
        assert conv.validate_osi(back).valid
        (revenue,) = [m for m in back["metrics"] if m["name"] == "revenue"]
        return dict(revenue["expression"])

    def test_a_kept_metric_keeps_its_ossie_entry_beside_sql(self) -> None:
        # The entry was dropped as superseded by ``sql``; it is opaque, not stale.
        expression = {
            "sql": "SUM(orders.amount) - orders.amount",
            "nonportable_dialects": [
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(orders.amount) - 1"},
                {"dialect": "MDX", "expression": "[Measures].[Odd]"},
            ],
        }
        assert self._round_trip(expression) == expression

    def test_a_kept_ossie_entry_is_not_written_back_as_sql(self) -> None:
        # Written as ``sql`` it would claim a portability its author did not.
        expression = {
            "nonportable_dialects": [
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(orders.amount) - orders.amount"}
            ]
        }
        assert self._round_trip(expression) == expression

    def test_a_kept_metric_is_written_back_in_the_same_shape(self) -> None:
        expression = {
            "sql": "SUM(orders.amount) - orders.amount",
            "nonportable_dialects": [{"dialect": "MDX", "expression": "[Measures].[Odd]"}],
        }
        obml, _ = self._revenue(copy.deepcopy(expression))
        assert _unconverted(obml) == ["revenue"]
        back = conv.OBMLtoOSI(obml).convert()
        (revenue,) = [m for m in back["metrics"] if m["name"] == "revenue"]
        assert revenue["expression"] == expression
        assert conv.validate_osi(back).valid

    def test_no_expression_is_written_with_the_old_key(self) -> None:
        osi = conv.OBMLtoOSI(_convert(_load("retail_model.ossie.yaml"))[0]).convert()
        owners = [f for ds in osi["datasets"] for f in ds["fields"]] + osi["metrics"]
        assert all("dialects" not in owner["expression"] for owner in owners)
        assert all(owner["expression"].get("sql") for owner in owners[:3])


class TestDatasetScopedMetrics:
    def test_a_dataset_metric_reads_its_own_fields(self) -> None:
        obml, _ = _convert(_shop())
        assert obml["measures"]["total_revenue"] == {
            "columns": [{"dataObject": "orders", "column": "amount"}],
            "aggregation": "sum",
        }

    def test_count_star_counts_the_primary_key(self) -> None:
        obml, _ = _convert(_shop())
        assert obml["measures"]["order_count"]["columns"] == [
            {"dataObject": "orders", "column": "order_id"}
        ]
        assert obml["measures"]["order_count"]["aggregation"] == "count"

    def test_count_star_without_a_primary_key_is_kept_out_with_a_warning(self) -> None:
        doc = _shop()
        del doc["datasets"][0]["primary_key"]
        obml, warnings = _convert(doc)
        assert "order_count" not in obml.get("measures", {})
        kept = _stash(obml, "obml_unconverted_dataset_metrics")
        assert [(k["dataset"], k["metric"]["name"]) for k in kept] == [("orders", "order_count")]
        assert any("'orders Count'" in w for w in warnings)

    def test_a_kept_back_dataset_metric_is_written_back_on_its_dataset(self) -> None:
        doc = _shop()
        del doc["datasets"][0]["primary_key"]
        back = conv.OBMLtoOSI(_convert(doc)[0]).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        written = {m["name"]: m["expression"] for m in orders.get("metrics", [])}
        assert written["order_count"] == {"sql": "COUNT(*)"}
        assert "order_count" not in {m["name"] for m in back.get("metrics", [])}
        assert conv.validate_osi(back).valid

    def test_a_source_column_is_the_physical_column_not_the_field_of_that_name(self) -> None:
        # Field ``amount`` computes discounted_amount; source.amount is the column.
        doc = _shop()
        doc["datasets"][0]["fields"][2] = _field("amount", "discounted_amount")
        doc["datasets"][0]["metrics"] = [
            {"name": "gross", "expression": {"sql": "SUM(source.amount)"}}
        ]
        obml, warnings = _convert(doc)
        column = obml["measures"]["gross"]["columns"][0]["column"]
        assert column != "amount"
        assert obml["dataObjects"]["orders"]["columns"][column]["code"] == "amount"
        assert any("source column 'amount'" in w for w in warnings)

    def test_a_quoted_source_column_is_stored_without_its_quotes(self) -> None:
        doc = _shop()
        doc["datasets"][0]["metrics"] = [
            {"name": "gross", "expression": {"sql": 'SUM(source."Order Total")'}}
        ]
        obml, _ = _convert(doc)
        column = obml["measures"]["gross"]["columns"][0]["column"]
        # OBML quotes the code itself: '"Order Total"' compiled to """Order Total""".
        assert obml["dataObjects"]["orders"]["columns"][column]["code"] == "Order Total"
        back = conv.OBMLtoOSI(obml).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        field = next(f for f in orders["fields"] if f["name"] == column)
        assert dialect_entries(field["expression"])[0]["expression"] == '"Order Total"'

    def test_a_synthesized_name_does_not_collide_by_case(self) -> None:
        # SOURCE_AMOUNT and source_amount are one bare identifier.
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("SOURCE_AMOUNT", "something_else"))
        doc["datasets"][0]["metrics"] = [
            {"name": "gross", "expression": {"sql": "SUM(source.amount)"}}
        ]
        obml, _ = _convert(doc)
        column = obml["measures"]["gross"]["columns"][0]["column"]
        assert column.upper() != "SOURCE_AMOUNT"
        assert obml["dataObjects"]["orders"]["columns"][column]["code"] == "amount"

    def test_a_generated_name_does_not_take_an_existing_one(self) -> None:
        doc = _shop(
            metrics=[
                {"name": "total_revenue", "expression": {"sql": "MAX(orders.amount)"}},
                {"name": "orders total_revenue", "expression": {"sql": "MIN(orders.amount)"}},
            ]
        )
        obml, _ = _convert(doc)
        aggregations = {n: m["aggregation"] for n, m in obml["measures"].items()}
        assert aggregations["total_revenue"] == "max"
        assert aggregations["orders total_revenue"] == "min"
        assert aggregations["orders total_revenue 2"] == "sum"

    def test_a_source_column_resolves_to_the_field_computing_it(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("cents", "amount_cents"))
        doc["datasets"][0]["metrics"] = [
            {"name": "cents_total", "expression": {"sql": "SUM(source.amount_cents)"}}
        ]
        obml, _ = _convert(doc)
        assert obml["measures"]["cents_total"]["columns"] == [
            {"dataObject": "orders", "column": "cents"}
        ]

    def test_a_name_taken_by_a_model_metric_is_prefixed(self) -> None:
        doc = _shop(
            metrics=[{"name": "total_revenue", "expression": {"sql": "MAX(orders.amount)"}}]
        )
        obml, warnings = _convert(doc)
        assert obml["measures"]["total_revenue"]["aggregation"] == "max"
        assert obml["measures"]["orders total_revenue"]["aggregation"] == "sum"
        assert any("'orders total_revenue'" in w for w in warnings)

    def test_agg_of_a_dataset_metric_reads_its_measure(self) -> None:
        doc = _shop(
            metrics=[
                {
                    "name": "revenue_per_customer",
                    "expression": {
                        "sql": "AGG(orders.total_revenue) / COUNT(DISTINCT customers.customer_id)"
                    },
                }
            ]
        )
        obml, _ = _convert(doc)
        formula = obml["metrics"]["revenue_per_customer"]["expression"]
        assert formula.startswith("{[total_revenue]} /")

    def test_agg_of_a_dataset_metric_reads_its_sql_not_an_ossie_entry(self) -> None:
        doc = _shop(
            metrics=[
                {
                    "name": "revenue_per_customer",
                    "expression": {
                        "sql": "AGG(orders.total_revenue) / COUNT(DISTINCT customers.customer_id)"
                    },
                }
            ]
        )
        doc["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"] = [
            {"dialect": "OSSIE_SQL_2026", "expression": "MAX(amount)"}
        ]
        obml, _ = _convert(doc)
        formula = obml["metrics"]["revenue_per_customer"]["expression"]
        assert formula.startswith("{[total_revenue]} /")

    def test_agg_in_a_dialect_the_dataset_metric_lacks_reads_its_first_form(self) -> None:
        # The referencing metric is ANSI_SQL only and the dataset metric has no
        # ANSI_SQL form: the inlining falls back to its first form, `sql`, the
        # one its measure was read from, not to a later SNOWFLAKE entry.
        doc = _shop(
            metrics=[
                {
                    "name": "revenue_per_customer",
                    "expression": {
                        "nonportable_dialects": [
                            {
                                "dialect": "ANSI_SQL",
                                "expression": "AGG(orders.total_revenue) "
                                "/ COUNT(DISTINCT customers.customer_id)",
                            }
                        ]
                    },
                }
            ]
        )
        doc["datasets"][0]["metrics"][0]["expression"]["nonportable_dialects"] = [
            {"dialect": "SNOWFLAKE", "expression": "MAX(amount)"}
        ]
        obml, _ = _convert(doc)
        assert obml["measures"]["total_revenue"]["aggregation"] == "sum"
        formula = obml["metrics"]["revenue_per_customer"]["expression"]
        assert formula.startswith("{[total_revenue]} /")

    def test_agg_of_a_source_measure_is_kept_not_read_as_a_column(self) -> None:
        # apache/ossie#726: a source that is a measure relation lends its
        # measures through AGG(source.<measure>). OBML reads a source as a table.
        doc = _shop()
        metric = {
            "name": "revenue_per_order",
            "expression": {"sql": "AGG(source.total_revenue) / COUNT(DISTINCT order_id)"},
        }
        doc["datasets"][0]["metrics"].append(metric)
        obml, warnings = _convert(doc)
        assert "revenue_per_order" not in obml.get("measures", {})
        assert "revenue_per_order" not in obml.get("metrics", {})
        # No field is made up for the measure, as if it were a column.
        without = _convert(_shop())[0]
        assert (
            obml["dataObjects"]["orders"]["columns"] == without["dataObjects"]["orders"]["columns"]
        )
        assert any(
            w.startswith("LOSSY:")
            and "evaluates measure 'total_revenue' of its dataset's source" in w
            for w in warnings
        )
        back = conv.OBMLtoOSI(obml).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        assert metric in orders["metrics"]
        assert conv.validate_osi(back).valid

    def test_a_source_measure_alone_is_an_engine_evaluated_measure(self) -> None:
        # The whole expression is AGG(source.<measure>): the measure the metric
        # view defines, which Databricks evaluates as MEASURE(<column>).
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {
                "name": "view_revenue",
                "expression": {"sql": "AGG(source.total_revenue)"},
                "description": "Revenue as the view defines it",
            }
        )
        obml, warnings = _convert(doc)
        assert obml["measures"]["view_revenue"] == {
            "columns": [{"dataObject": "orders", "column": "total_revenue"}],
            "aggregation": "measure",
            "description": "Revenue as the view defines it",
        }
        column = obml["dataObjects"]["orders"]["columns"]["total_revenue"]
        assert column["code"] == "total_revenue"
        # A measure column is no field, so no dimension reads it.
        assert all(d["column"] != "total_revenue" for d in obml["dimensions"].values())
        assert any("only Databricks evaluates" in w for w in warnings)
        assert not any(w.startswith("LOSSY:") and "view_revenue" in w for w in warnings)

    def test_a_quoted_source_measure_keeps_its_name(self) -> None:
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {"name": "view_revenue", "expression": {"sql": 'AGG(source."Total Revenue")'}}
        )
        obml, _ = _convert(doc)
        ref = obml["measures"]["view_revenue"]["columns"][0]
        assert obml["dataObjects"]["orders"]["columns"][ref["column"]]["code"] == "Total Revenue"

    def test_a_column_already_read_as_is_is_reused(self) -> None:
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {"name": "view_revenue", "expression": {"sql": "AGG(source.CUSTOMER_ID)"}}
        )
        obml, _ = _convert(doc)
        assert obml["measures"]["view_revenue"]["columns"] == [
            {"dataObject": "orders", "column": "customer_id"}
        ]
        assert set(obml["dataObjects"]["orders"]["columns"]) == set(
            _convert(_shop())[0]["dataObjects"]["orders"]["columns"]
        )

    def test_a_source_measure_round_trips_on_its_dataset(self) -> None:
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {"name": "view_revenue", "expression": {"sql": "AGG(source.total_revenue)"}}
        )
        obml, _ = _convert(doc)
        back = conv.OBMLtoOSI(obml).convert()
        assert conv.validate_osi(back).valid
        assert not any(m["name"] == "view_revenue" for m in back.get("metrics", []))
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        metric = next(m for m in orders["metrics"] if m["name"] == "view_revenue")
        assert metric["expression"]["sql"] == "AGG(source.total_revenue)"
        # A field must not read a measure column (core spec, Fields).
        assert all(f["name"] != "total_revenue" for f in orders["fields"])
        again, _ = _convert(back)
        assert again["measures"]["view_revenue"] == obml["measures"]["view_revenue"]
        assert (
            again["dataObjects"]["orders"]["columns"]["total_revenue"]
            == obml["dataObjects"]["orders"]["columns"]["total_revenue"]
        )

    def test_a_renamed_source_measure_goes_back_under_its_own_name(self) -> None:
        # Both datasets name a metric `revenue`; OBML's one namespace makes the
        # second "customers revenue". A model metric kept as written still
        # names it AGG(customers.revenue), so the export has to write it back
        # as `revenue` on its dataset, round trip after round trip.
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {"name": "revenue", "expression": {"sql": "AGG(source.total_revenue)"}}
        )
        doc["datasets"][1]["metrics"] = [
            {"name": "revenue", "expression": {"sql": "AGG(source.lifetime_revenue)"}}
        ]
        model_metric = {
            "name": "revenue_share",
            "expression": {"sql": "AGG(orders.revenue) / AGG(customers.revenue)"},
        }
        doc["metrics"] = [model_metric]
        obml, _ = _convert(doc)
        assert obml["measures"]["customers revenue"]["columns"] == [
            {"dataObject": "customers", "column": "lifetime_revenue"}
        ]
        assert "revenue_share" in _unconverted(obml)
        for _ in range(2):
            back = conv.OBMLtoOSI(obml).convert()
            assert conv.validate_osi(back).valid
            for ds_name, column in (("orders", "total_revenue"), ("customers", "lifetime_revenue")):
                dataset = next(ds for ds in back["datasets"] if ds["name"] == ds_name)
                (metric,) = [m for m in dataset["metrics"] if m["name"] == "revenue"]
                assert metric["expression"]["sql"] == f"AGG(source.{column})"
            assert any(m["name"] == "revenue_share" for m in back["metrics"])
            obml, _ = _convert(back)
            assert set(obml["measures"]) >= {"revenue", "customers revenue"}

    def test_agg_as_the_whole_expression(self) -> None:
        doc = _shop(
            metrics=[{"name": "revenue_again", "expression": {"sql": "AGG(orders.total_revenue)"}}]
        )
        obml, _ = _convert(doc)
        assert obml["measures"]["revenue_again"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]


class TestNonportableExtensions:
    def test_an_orionbelt_stash_is_restored(self) -> None:
        doc = _shop()
        doc["datasets"][0]["nonportable_extensions"] = [
            {"vendor_name": "ORIONBELT", "data": {"obml_owner": "sales-team"}}
        ]
        obml, _ = _convert(doc)
        assert obml["dataObjects"]["orders"]["owner"] == "sales-team"

    def test_a_foreign_extension_survives_the_round_trip_as_an_object(self) -> None:
        doc = _shop()
        payload = {"model": "mart_orders", "tags": ["finance"]}
        doc["datasets"][0]["nonportable_extensions"] = [{"vendor_name": "DBT", "data": payload}]
        back = conv.OBMLtoOSI(_convert(doc)[0]).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        assert {"vendor_name": "DBT", "data": payload} in orders["nonportable_extensions"]

    def test_text_that_is_not_an_object_is_wrapped_with_a_warning(self) -> None:
        obml, _ = _convert(_shop())
        obml["customExtensions"] = [{"vendor": "LEGACY", "data": "plain text"}]
        converter = conv.OBMLtoOSI(obml)
        osi = converter.convert()
        assert {"vendor_name": "LEGACY", "data": {"value": "plain text"}} in osi[
            "nonportable_extensions"
        ]
        assert any("LEGACY" in w for w in converter.warnings)


class TestExport:
    def test_the_export_is_a_valid_current_document(self) -> None:
        osi = conv.OBMLtoOSI(_convert(_load("retail_model.ossie.yaml"))[0]).convert()
        assert osi["version"] == "0.3.0.dev0"
        result = conv.validate_osi(osi)
        assert result.schema_validation_performed
        assert result.valid, result.schema_errors + result.semantic_errors

    def test_no_custom_extensions_remain(self) -> None:
        osi = conv.OBMLtoOSI(_convert(_shop())[0]).convert()
        assert "custom_extensions" not in json.dumps(osi)
        assert all(isinstance(e["data"], dict) for e in osi["nonportable_extensions"])

    def test_a_field_keeps_its_ossie_tag(self) -> None:
        osi = conv.OBMLtoOSI(_convert(_shop())[0]).convert()
        orders = next(ds for ds in osi["datasets"] if ds["name"] == "orders")
        amount = next(f for f in orders["fields"] if f["name"] == "amount")
        assert amount["expression"] == {
            "sql": "amount_cents / 100.0",
            "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "amount_cents / 100.0"}],
        }


class TestPresentationMetadata:
    """``display_name`` and ``extended_metadata`` (apache/ossie#287) round-trip.

    OBML has no slot for either, so the import keeps them and the export writes
    them back.
    """

    _FIELD = {
        "display_name": "Amount (EUR)",
        "extended_metadata": {
            "default_aggregation": "sum",
            "group_labels": ["Money"],
            "hidden": False,
        },
    }
    _METRIC = {
        "display_name": "Revenue",
        "extended_metadata": {"desired_direction": "higher_is_better", "hidden": True},
    }

    def _round_trip(self) -> dict[str, Any]:
        doc = _shop(
            metrics=[
                {"name": "revenue", "expression": {"sql": "SUM(orders.amount)"}, **self._METRIC}
            ]
        )
        doc["datasets"][0]["fields"][2].update(self._FIELD)
        assert conv.validate_osi(doc).valid
        return conv.OBMLtoOSI(_convert(doc)[0]).convert()

    def test_a_field_keeps_them(self) -> None:
        back = self._round_trip()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        amount = next(f for f in orders["fields"] if f["name"] == "amount")
        assert {key: amount[key] for key in self._FIELD} == self._FIELD
        assert "ai_context" not in amount
        assert conv.validate_osi(back).valid

    def test_a_metric_keeps_them(self) -> None:
        back = self._round_trip()
        revenue = next(m for m in back["metrics"] if m["name"] == "revenue")
        assert {key: revenue[key] for key in self._METRIC} == self._METRIC

    def test_a_model_without_them_is_written_without_them(self) -> None:
        osi = conv.OBMLtoOSI(_convert(_shop())[0]).convert()
        text = json.dumps(osi)
        assert "display_name" not in text
        assert "extended_metadata" not in text


class TestQuotedFieldIdentifiers:
    def test_the_code_is_the_name_and_the_export_writes_the_sql_back(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("total", '"Order Total"'))
        obml, _ = _convert(doc)
        assert obml["dataObjects"]["orders"]["columns"]["total"]["code"] == "Order Total"
        back = conv.OBMLtoOSI(obml).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        total = next(f for f in orders["fields"] if f["name"] == "total")
        assert dialect_entries(total["expression"])[0]["expression"] == '"Order Total"'

    def test_an_edited_code_wins_over_the_saved_sql(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("total", '"Order Total"'))
        obml, _ = _convert(doc)
        obml["dataObjects"]["orders"]["columns"]["total"]["code"] = "new_total"
        back = conv.OBMLtoOSI(obml).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        total = next(f for f in orders["fields"] if f["name"] == "total")
        assert dialect_entries(total["expression"])[0]["expression"] == '"new_total"'
        again, _ = _convert(back)
        assert again["dataObjects"]["orders"]["columns"]["total"]["code"] == "new_total"

    def test_an_edited_name_stays_a_quoted_identifier(self) -> None:
        # Imported as quoted, the column is an exact-case name: bare, NetTotal
        # folds to nettotal on PostgreSQL and NETTOTAL on Snowflake.
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("total", '"Order Total"'))
        for edited, written in (
            ("New Total", '"New Total"'),
            ('My "x"', '"My ""x"""'),
            ("NetTotal", '"NetTotal"'),
        ):
            obml, _ = _convert(doc)
            obml["dataObjects"]["orders"]["columns"]["total"]["code"] = edited
            back = conv.OBMLtoOSI(obml).convert()
            orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
            total = next(f for f in orders["fields"] if f["name"] == "total")
            assert dialect_entries(total["expression"])[0]["expression"] == written
            again, _ = _convert(back)
            assert again["dataObjects"]["orders"]["columns"]["total"]["code"] == edited

    def test_import_stashes_stay_out_of_ai_context(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"].append(_field("total", '"Order Total"', label="Total"))
        back = conv.OBMLtoOSI(_convert(doc)[0]).convert()
        orders = next(ds for ds in back["datasets"] if ds["name"] == "orders")
        total = next(f for f in orders["fields"] if f["name"] == "total")
        assert total["label"] == "Total"
        assert not any(key.startswith("obml_") for key in total.get("ai_context", {}))


class TestValidationByVersion:
    def test_a_previous_version_document_is_checked_against_its_schema(self) -> None:
        doc = {
            "version": "0.2.0.dev0",
            "name": "m",
            "datasets": [
                {
                    "name": "t",
                    "source": "a.b.c",
                    "fields": [
                        {
                            "name": "x",
                            "expression": {
                                "dialects": [{"dialect": "ANSI_SQL", "expression": "x"}]
                            },
                        }
                    ],
                }
            ],
        }
        assert conv.validate_osi(doc).valid

    def test_both_compliance_models_are_valid(self) -> None:
        for name in ("retail_model.ossie.yaml", "scott_model.ossie.yaml"):
            result = conv.validate_osi(_load(name))
            assert result.valid, (name, result.schema_errors, result.semantic_errors)

    def test_duplicate_dataset_metric_names_are_reported(self) -> None:
        doc = _shop()
        doc["datasets"][0]["metrics"].append(
            {"name": "total_revenue", "expression": {"sql": "SUM(amount)"}}
        )
        assert any("DUPLICATE_METRIC" in e for e in conv.validate_osi(doc).semantic_errors)


class TestConstructsOBMLCannotTake:
    """Kept out with a warning, never written as OBML that stops the model loading."""

    def test_model_scoped_count_star_is_kept_out(self) -> None:
        doc = _shop(metrics=[{"name": "row_count", "expression": {"sql": "COUNT(*)"}}])
        obml, _ = _convert(doc)
        assert "row_count" not in obml.get("measures", {})
        assert "row_count" in _unconverted(obml)
        assert all(m.get("expression") != "*" for m in obml["measures"].values())

    def test_a_double_cast_is_written_as_obml_cast(self) -> None:
        doc = _shop(
            metrics=[
                {
                    "name": "per_customer",
                    "expression": {
                        "sql": "CAST(SUM(orders.amount) AS DOUBLE)"
                        " / COUNT(DISTINCT customers.customer_id)"
                    },
                },
                {"name": "avg_amount", "expression": {"sql": "AVG(CAST(orders.amount AS DOUBLE))"}},
                {
                    "name": "rounded",
                    "expression": {"sql": "SUM(CAST(orders.amount AS DECIMAL(18, 2)))"},
                },
            ]
        )
        obml, _ = _convert(doc)
        assert obml["metrics"]["per_customer"]["expression"].startswith("CAST({[")
        assert "'double')" in obml["metrics"]["per_customer"]["expression"]
        assert obml["measures"]["avg_amount"]["expression"] == "CAST({[orders].[amount]}, 'double')"
        assert (
            obml["measures"]["rounded"]["expression"]
            == "CAST({[orders].[amount]}, 'decimal(18, 2)')"
        )

    def test_a_cast_obml_has_no_type_for_is_kept_out(self) -> None:
        doc = _shop(
            metrics=[{"name": "n", "expression": {"sql": "COUNT(CAST(orders.amount AS VARCHAR))"}}]
        )
        obml, warnings = _convert(doc)
        assert "n" not in obml.get("measures", {})
        assert any("Metric 'n'" in w and "cast takes" in w for w in warnings)

    def test_a_field_outside_every_aggregate_is_kept_out(self) -> None:
        doc = _shop(
            metrics=[{"name": "odd", "expression": {"sql": "SUM(orders.amount) - orders.amount"}}]
        )
        obml, warnings = _convert(doc)
        assert "odd" not in obml.get("metrics", {})
        assert "odd" in _unconverted(obml)
        assert any("outside every aggregate" in w for w in warnings)

    def test_a_self_relationship_is_kept_out_and_exported_again(self) -> None:
        doc = _load("scott_model.ossie.yaml")
        obml, warnings = _convert(doc)
        assert all(j["joinTo"] != "emp" for j in obml["dataObjects"]["emp"].get("joins", []))
        assert any("emp_to_manager" in w and "LOSSY" in w for w in warnings)
        back = conv.OBMLtoOSI(obml).convert()
        assert "emp_to_manager" in {r["name"] for r in back["relationships"]}

    def test_a_join_key_marked_as_a_dimension_is_one(self) -> None:
        doc = _shop()
        doc["datasets"][0]["fields"][1]["dimension"] = {}
        obml, _ = _convert(doc)
        assert {"dataObject": "orders", "column": "customer_id"} in [
            {k: d[k] for k in ("dataObject", "column")} for d in obml["dimensions"].values()
        ]


class TestComplianceModels:
    def test_retail_measures(self) -> None:
        obml, _ = _convert(_load("retail_model.ossie.yaml"))
        measures = obml["measures"]
        for name, column in {
            "total_revenue": ("orders", "amount"),
            "total_returns": ("returns", "amount"),
            "customer_count": ("customers", "customer_id"),
            "return_count": ("returns", "return_id"),
            "visit_count": ("visits", "visit_id"),
            "ticket_count": ("tickets", "ticket_id"),
        }.items():
            assert measures[name]["columns"] == [{"dataObject": column[0], "column": column[1]}]
        assert "CAST(" in obml["metrics"]["revenue_per_customer"]["expression"]
        # Rejected by the spec when a query names them, so not loaded as queryable.
        assert {"amount_less_order", "running_revenue", "row_count"} <= set(_unconverted(obml))

    def test_retail_one_to_many_joins_visits_to_customers(self) -> None:
        # customers_to_visits is declared from customers, as OneToMany.
        obml, _ = _convert(_load("retail_model.ossie.yaml"))
        objects = obml["dataObjects"]
        assert "joins" not in objects["customers"]
        assert objects["visits"]["joins"] == [
            {
                "joinType": "many-to-one",
                "joinTo": "customers",
                "columnsFrom": ["customer_id"],
                "columnsTo": ["customer_id"],
            }
        ]

    def test_scott_measures(self) -> None:
        obml, _ = _convert(_load("scott_model.ossie.yaml"))
        assert obml["measures"]["sum_sal"]["columns"] == [{"dataObject": "emp", "column": "sal"}]
        assert obml["measures"]["emp_count"]["columns"] == [
            {"dataObject": "emp", "column": "empno"}
        ]
        assert obml["measures"]["avg_sal"]["expression"] == "CAST({[emp].[sal]}, 'double')"
        assert obml["measures"]["dept_count"]["columns"] == [
            {"dataObject": "dept", "column": "deptno"}
        ]
