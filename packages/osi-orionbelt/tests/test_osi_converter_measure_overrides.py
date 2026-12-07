"""Tests for OSI ↔ OBML roundtrip of measure grain and filterContext properties.

Validates that grain override and filterContext configurations survive the
OBML → OSI → OBML roundtrip via custom_extensions preservation.
"""

from __future__ import annotations

from typing import Any

import pytest
from _ossie_expression import dialect_entries

import osi_orionbelt.converter as conv

_BASE_OBML: dict[str, Any] = {
    "version": 1.0,
    "dataObjects": {
        "Orders": {
            "code": "ORDERS",
            "database": "WAREHOUSE",
            "schema": "PUBLIC",
            "columns": {
                "Order ID": {"code": "ORDER_ID", "abstractType": "string"},
                "Amount": {"code": "AMOUNT", "abstractType": "float"},
                "Order Date": {"code": "ORDER_DATE", "abstractType": "date"},
                "Region": {"code": "REGION", "abstractType": "string"},
            },
        },
    },
    "dimensions": {
        "Order Date": {
            "dataObject": "Orders",
            "column": "Order Date",
            "resultType": "date",
        },
        "Region": {
            "dataObject": "Orders",
            "column": "Region",
            "resultType": "string",
        },
    },
    "measures": {
        "Revenue": {
            "resultType": "float",
            "aggregation": "sum",
            "expression": "{[Orders].[Amount]}",
        },
    },
}


def _with_measure(overrides: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of _BASE_OBML with Revenue measure overrides applied."""
    obml: dict[str, Any] = {
        "version": _BASE_OBML["version"],
        "dataObjects": _BASE_OBML["dataObjects"],
        "dimensions": _BASE_OBML["dimensions"],
        "measures": {
            "Revenue": {**_BASE_OBML["measures"]["Revenue"], **overrides},
        },
    }
    return obml


def _roundtrip(obml: dict[str, Any]) -> dict[str, Any]:
    """OBML → OSI → OBML roundtrip."""
    fwd = conv.OBMLtoOSI(obml)
    osi = fwd.convert()
    back = conv.OSItoOBML(osi)
    return back.convert()


class TestGrainOverrideRoundtrip:
    def test_grain_fixed_empty(self):
        obml = _with_measure({"grain": {"mode": "FIXED"}})
        result = _roundtrip(obml)
        grain = result["measures"]["Revenue"]["grain"]
        assert grain["mode"] == "FIXED"

    def test_grain_fixed_with_include(self):
        obml = _with_measure({"grain": {"mode": "FIXED", "include": ["Region"]}})
        result = _roundtrip(obml)
        grain = result["measures"]["Revenue"]["grain"]
        assert grain["mode"] == "FIXED"
        assert grain["include"] == ["Region"]

    def test_grain_relative_exclude(self):
        obml = _with_measure({"grain": {"mode": "RELATIVE", "exclude": ["Region"]}})
        result = _roundtrip(obml)
        grain = result["measures"]["Revenue"]["grain"]
        assert grain["mode"] == "RELATIVE"
        assert grain["exclude"] == ["Region"]

    def test_grain_relative_keep_only(self):
        obml = _with_measure({"grain": {"mode": "RELATIVE", "keepOnly": ["Order Date"]}})
        result = _roundtrip(obml)
        grain = result["measures"]["Revenue"]["grain"]
        assert grain["mode"] == "RELATIVE"
        assert grain["keepOnly"] == ["Order Date"]

    def test_no_grain_no_key(self):
        obml = _with_measure({})
        result = _roundtrip(obml)
        assert "grain" not in result["measures"]["Revenue"]


class TestFilterContextRoundtrip:
    def test_filter_context_fixed(self):
        obml = _with_measure({"filterContext": {"mode": "FIXED"}})
        result = _roundtrip(obml)
        fc = result["measures"]["Revenue"]["filterContext"]
        assert fc["mode"] == "FIXED"

    def test_filter_context_relative_exclude(self):
        obml = _with_measure(
            {
                "filterContext": {"mode": "RELATIVE", "exclude": ["Region"]},
            }
        )
        result = _roundtrip(obml)
        fc = result["measures"]["Revenue"]["filterContext"]
        assert fc["mode"] == "RELATIVE"
        assert fc["exclude"] == ["Region"]

    def test_filter_context_relative_keep_only(self):
        obml = _with_measure(
            {
                "filterContext": {"mode": "RELATIVE", "keepOnly": ["Order Date"]},
            }
        )
        result = _roundtrip(obml)
        fc = result["measures"]["Revenue"]["filterContext"]
        assert fc["mode"] == "RELATIVE"
        assert fc["keepOnly"] == ["Order Date"]

    def test_filter_context_with_include(self):
        obml = _with_measure(
            {
                "filterContext": {
                    "mode": "FIXED",
                    "include": [
                        {"field": "Region", "op": "=", "value": "EMEA"},
                        {"field": "Order Date", "op": ">=", "value": "2024-01-01"},
                    ],
                },
            }
        )
        result = _roundtrip(obml)
        fc = result["measures"]["Revenue"]["filterContext"]
        assert fc["mode"] == "FIXED"
        assert len(fc["include"]) == 2
        assert fc["include"][0]["field"] == "Region"
        assert fc["include"][0]["op"] == "="
        assert fc["include"][0]["value"] == "EMEA"
        assert fc["include"][1]["field"] == "Order Date"

    def test_no_filter_context_no_key(self):
        obml = _with_measure({})
        result = _roundtrip(obml)
        assert "filterContext" not in result["measures"]["Revenue"]


class TestCombinedOverridesRoundtrip:
    def test_grain_and_filter_context_together(self):
        obml = _with_measure(
            {
                "grain": {"mode": "FIXED", "include": ["Order Date"]},
                "filterContext": {
                    "mode": "FIXED",
                    "include": [
                        {"field": "Region", "op": "=", "value": "APAC"},
                    ],
                },
            }
        )
        result = _roundtrip(obml)
        grain = result["measures"]["Revenue"]["grain"]
        fc = result["measures"]["Revenue"]["filterContext"]
        assert grain["mode"] == "FIXED"
        assert grain["include"] == ["Order Date"]
        assert fc["mode"] == "FIXED"
        assert fc["include"][0]["value"] == "APAC"

    def test_grain_and_filter_context_with_total(self):
        obml = _with_measure(
            {
                "total": True,
                "grain": {"mode": "FIXED", "include": ["Region"]},
                "filterContext": {"mode": "RELATIVE", "exclude": ["Order Date"]},
            }
        )
        result = _roundtrip(obml)
        assert result["measures"]["Revenue"]["total"] is True
        assert result["measures"]["Revenue"]["grain"]["mode"] == "FIXED"
        assert result["measures"]["Revenue"]["filterContext"]["exclude"] == ["Order Date"]

    def test_all_extras_preserved(self):
        obml = _with_measure(
            {
                "total": True,
                "allowFanOut": True,
                "dataType": "NUMERIC(18,2)",
                "owner": "finance",
                "grain": {"mode": "RELATIVE", "keepOnly": ["Order Date"]},
                "filterContext": {"mode": "FIXED"},
            }
        )
        result = _roundtrip(obml)
        m = result["measures"]["Revenue"]
        assert m["total"] is True
        assert m["allowFanOut"] is True
        assert m["dataType"] == "NUMERIC(18,2)"
        assert m["owner"] == "finance"
        assert m["grain"]["keepOnly"] == ["Order Date"]
        assert m["filterContext"]["mode"] == "FIXED"


class TestMeasureAggregationRoundtrip:
    """``aggregation: measure`` delegates resolution to the engine
    (Databricks Metric View). OSI has no first-class concept for
    engine-delegated aggregation, so the OBML → OSI direction emits a
    ``MEASURE("<label>")`` placeholder expression and stashes
    ``obml_aggregation: measure`` under custom_extensions for the
    reverse direction. See issue #92.
    """

    def _delegated_obml(self) -> dict[str, Any]:
        """Minimal OBML model with a single MEASURE-aggregation measure.
        Cannot share the _BASE_OBML Revenue (which has an expression);
        MEASURE forbids columns / expression / filters / total.
        """
        return {
            "version": 1.0,
            "dataObjects": {
                "MetricView": {
                    "code": "sales_metric_view",
                    "database": "warehouse",
                    "schema": "silver",
                    "columns": {
                        "Region": {"code": "region", "abstractType": "string"},
                    },
                },
            },
            "dimensions": {
                "Region": {
                    "dataObject": "MetricView",
                    "column": "Region",
                    "resultType": "string",
                },
            },
            "measures": {
                "Total Revenue": {
                    "aggregation": "measure",
                    "resultType": "float",
                    "dataType": "decimal(18, 2)",
                },
            },
        }

    @staticmethod
    def _osi_metrics(osi: dict[str, Any]) -> list[dict[str, Any]]:
        return osi.get("metrics", [])

    def test_obml_to_osi_emits_measure_placeholder(self):
        obml = self._delegated_obml()
        osi = conv.OBMLtoOSI(obml).convert()
        metrics = {m["name"]: m for m in self._osi_metrics(osi)}
        assert "Total Revenue" in metrics
        expr = dialect_entries(metrics["Total Revenue"]["expression"])[0]["expression"]
        assert expr == 'MEASURE("Total Revenue")'

    def test_obml_to_osi_stashes_aggregation_marker(self):
        obml = self._delegated_obml()
        osi = conv.OBMLtoOSI(obml).convert()
        metric = next(m for m in self._osi_metrics(osi) if m["name"] == "Total Revenue")
        exts = metric.get("nonportable_extensions", [])
        assert exts, "expected nonportable_extensions to carry the obml_aggregation marker"

        common = [e["data"] for e in exts if e.get("vendor_name") == "ORIONBELT"]
        assert any(e.get("obml_aggregation") == "measure" for e in common), (
            "obml_aggregation marker missing from COMMON extras"
        )

    def test_roundtrip_preserves_measure_aggregation(self):
        obml = self._delegated_obml()
        result = _roundtrip(obml)
        m = result["measures"]["Total Revenue"]
        assert m["aggregation"] == "measure"
        # Round-tripping must not invent a source column, expression,
        # or filter — those would all break re-validation of the OBML.
        assert "columns" not in m or m["columns"] == []
        assert "expression" not in m
        assert "filters" not in m

    def test_roundtrip_preserves_data_type(self):
        obml = self._delegated_obml()
        result = _roundtrip(obml)
        assert result["measures"]["Total Revenue"]["dataType"] == "decimal(18, 2)"

    def _column_obml(self) -> dict[str, Any]:
        """The measure names the metric view's measure column."""
        obml = self._delegated_obml()
        obml["dataObjects"]["MetricView"]["columns"]["Revenue"] = {
            "code": "total_revenue",
            "abstractType": "decimal",
            "description": "The view's revenue measure",
        }
        obml["measures"]["Total Revenue"]["columns"] = [
            {"dataObject": "MetricView", "column": "Revenue"}
        ]
        return obml

    def test_a_measure_column_is_written_as_agg_of_the_source(self):
        osi = conv.OBMLtoOSI(self._column_obml()).convert()
        assert conv.validate_osi(osi).valid
        assert not any(m["name"] == "Total Revenue" for m in self._osi_metrics(osi))
        (dataset,) = osi["datasets"]
        (metric,) = dataset["metrics"]
        assert metric["name"] == "Total Revenue"
        assert metric["expression"]["sql"] == "AGG(source.total_revenue)"
        # A field must not read a measure column.
        assert [f["name"] for f in dataset["fields"]] == ["Region"]

    def test_a_measure_column_round_trips(self):
        obml = self._column_obml()
        result = _roundtrip(obml)
        assert result["measures"]["Total Revenue"] == obml["measures"]["Total Revenue"]
        assert (
            result["dataObjects"]["MetricView"]["columns"]["Revenue"]
            == (obml["dataObjects"]["MetricView"]["columns"]["Revenue"])
        )
        assert set(result["dimensions"]) == {"Region"}

    @pytest.mark.parametrize(
        "option",
        [{"grain": {"mode": "FIXED"}}, {"filterContext": {"mode": "FIXED"}}],
        ids=["grain", "filterContext"],
    )
    def test_a_query_dependent_measure_column_is_left_out(self, option: dict[str, Any]):
        # AGG(source.<column>) is evaluated in the consuming query's context:
        # a grand total or a fixed filter context would silently become a
        # per-group value.
        obml = self._column_obml()
        obml["measures"]["Total Revenue"].update(option)
        exporter = conv.OBMLtoOSI(obml)
        osi = exporter.convert()
        (dataset,) = osi["datasets"]
        assert "metrics" not in dataset
        assert any(
            "'Total Revenue' is not exported" in w and next(iter(option)) in w
            for w in exporter.warnings
        )
        result = conv.OSItoOBML(osi).convert()
        assert result["measures"]["Total Revenue"] == obml["measures"]["Total Revenue"]


class TestAnchorRoundtrip:
    """``anchor`` names the grain a cross-fact expression is evaluated at.

    OSI has no equivalent concept, and the same expression evaluated at a
    different grain returns a different number, so an anchored measure has no
    faithful Ossie expression. It is left out of the metrics and rides whole in
    the model-level extension instead.
    """

    def test_anchor_survives_the_roundtrip(self):
        obml = _with_measure({"anchor": "Orders"})
        result = _roundtrip(obml)
        assert result["measures"]["Revenue"]["anchor"] == "Orders"

    def test_anchored_measure_is_left_out_of_the_metrics(self):
        converter = conv.OBMLtoOSI(_with_measure({"anchor": "Orders"}))
        osi = converter.convert()
        model = osi
        assert all(m["name"] != "Revenue" for m in model.get("metrics", []))
        assert any("Revenue" in w and "anchor" in w for w in converter.warnings)

    def test_a_measure_without_an_anchor_gains_none(self):
        """Absent stays absent, rather than roundtripping into an explicit null."""
        result = _roundtrip(_with_measure({}))
        assert "anchor" not in result["measures"]["Revenue"]
