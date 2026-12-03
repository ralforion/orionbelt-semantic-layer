# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A fragment over a curated model: what it may hold, and how the store loads it."""

from __future__ import annotations

import pytest

from orionbelt.models.semantic import SemanticModel
from orionbelt.service.curated_extensions import CuratedExtensionError, check_fragment
from orionbelt.service.model_store import ModelStore, ModelValidationError
from tests.conftest import SAMPLE_MODEL_YAML

NEW_MEASURE = {
    "Average Order Amount": {
        "columns": [{"dataObject": "Orders", "column": "Amount"}],
        "resultType": "float",
        "aggregation": "avg",
    }
}
NEW_METRIC = {"Revenue per Customer": {"expression": "{[Total Revenue]} / {[Customers Count]}"}}


@pytest.fixture
def base() -> SemanticModel:
    store = ModelStore()
    return store.get_model(store.load_model(SAMPLE_MODEL_YAML).model_id)


def _code(fragment: object, base: SemanticModel) -> str:
    with pytest.raises(CuratedExtensionError) as refused:
        check_fragment(fragment, base)
    return refused.value.code


class TestCheckFragment:
    def test_new_measures_and_metrics_pass(self, base: SemanticModel) -> None:
        fragment = {"version": 1.0, "measures": NEW_MEASURE, "metrics": NEW_METRIC}
        assert check_fragment(fragment, base) == fragment

    @pytest.mark.parametrize("key", ["dimensions", "dataObjects", "filters", "settings", "name"])
    def test_anything_but_measures_and_metrics_is_refused(
        self, base: SemanticModel, key: str
    ) -> None:
        assert _code({"measures": NEW_MEASURE, key: {}}, base) == "CURATED_FRAGMENT_KEYS"

    @pytest.mark.parametrize(
        ("section", "name"),
        [
            ("measures", "Total Revenue"),  # a declared measure
            ("measures", "Orders Count"),  # a synthesized count
            ("measures", "Customer Country"),  # a dimension
            ("metrics", "Revenue per Order"),  # a metric
            ("metrics", "Order Count"),  # a measure, as a metric
            ("measures", "total revenue"),  # OBSQL compares names without case
            ("measures", "ORDERS COUNT"),
            ("metrics", "customer country"),
            ("metrics", "Revenue Per Order"),
        ],
    )
    def test_a_name_the_model_has_is_refused(
        self, base: SemanticModel, section: str, name: str
    ) -> None:
        assert _code({section: {name: {}}}, base) == "CURATED_NAME_TAKEN"

    def test_a_case_only_clash_names_the_curated_spelling(self, base: SemanticModel) -> None:
        with pytest.raises(CuratedExtensionError, match=r"'Total Revenue' \(as 'total revenue'\)"):
            check_fragment({"measures": {"total revenue": {}}}, base)

    @pytest.mark.parametrize(
        "fragment",
        [
            "hello",  # a scalar root
            ["measures"],  # a list root
            None,  # an empty document
            {"measures": []},  # a section that is no mapping
            {"measures": "Average Order Amount"},
            {"measures": None, "metrics": NEW_METRIC},
            {},  # nothing added
            {"version": 1.0, "measures": {}},
        ],
    )
    def test_a_fragment_of_the_wrong_shape_is_refused(
        self, base: SemanticModel, fragment: object
    ) -> None:
        assert _code(fragment, base) == "CURATED_FRAGMENT_SHAPE"


class TestModelStore:
    def test_a_parent_from_another_store_is_inherited(self) -> None:
        curated = ModelStore()
        parent_id = curated.load_model(SAMPLE_MODEL_YAML).model_id
        session = ModelStore()
        result = session.load_model(
            raw_dict={"measures": NEW_MEASURE}, inherits_raw=curated.get_raw(parent_id)
        )
        model = session.get_model(result.model_id)
        assert {"Average Order Amount", "Total Revenue"} <= set(model.measures)
        assert "Average Order Amount" not in curated.get_model(parent_id).measures

    def test_a_model_that_inherits_is_held_to_the_schema_after_the_merge(self) -> None:
        store = ModelStore()
        parent_id = store.load_model(SAMPLE_MODEL_YAML).model_id
        # The resolver would read "AVG"; the schema asks for "avg".
        measure = {**NEW_MEASURE["Average Order Amount"], "aggregation": "AVG"}
        with pytest.raises(ModelValidationError) as refused:
            store.load_model(
                raw_dict={"measures": {"Average Order Amount": measure}},
                inherits_model_id=parent_id,
            )
        assert {e.code for e in refused.value.errors} == {"SCHEMA_VALIDATION"}

    def test_the_curated_mark_is_kept_until_the_model_is_removed(self) -> None:
        store = ModelStore()
        model_id = store.load_model(SAMPLE_MODEL_YAML).model_id
        assert not store.is_curated(model_id)
        store.mark_curated(model_id)
        assert store.is_curated(model_id)
        store.remove_model(model_id)
        assert not store.is_curated(model_id)

    def test_an_unknown_model_cannot_be_marked(self) -> None:
        with pytest.raises(KeyError):
            ModelStore().mark_curated("nope")
