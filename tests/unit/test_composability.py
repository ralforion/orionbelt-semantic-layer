# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for Artefacts Composability Resolution (ACR)."""

from __future__ import annotations

import pytest

from orionbelt.compiler.composability import (
    ComposabilityResolver,
    MetricLeg,
    metric_legs,
    resolve_composables_for_anchors,
    resolve_composables_for_query,
)
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

# Two independent facts (Sales, Returns) sharing two dimension tables
# (Customers, Calendar). Combining a Sales measure with a Returns measure
# requires CFL; combining either with the shared dims is a plain star.
MULTI_FACT_YAML = """\
version: 1.0

dataObjects:
  Customers:
    code: CUSTOMERS
    columns:
      Customer ID: {code: CUSTOMER_ID, abstractType: string}
      Country: {code: COUNTRY, abstractType: string}
  Calendar:
    code: CALENDAR
    columns:
      Date Key: {code: DATE_KEY, abstractType: string}
      Month: {code: MONTH, abstractType: string}
  Sales:
    code: SALES
    columns:
      Sale ID: {code: SALE_ID, abstractType: string}
      Sale Customer ID: {code: CUSTOMER_ID, abstractType: string}
      Sale Date Key: {code: DATE_KEY, abstractType: string}
      Amount: {code: AMOUNT, abstractType: float, numClass: additive}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Sale Customer ID]
        columnsTo: [Customer ID]
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Sale Date Key]
        columnsTo: [Date Key]
  Returns:
    code: RETURNS
    columns:
      Return ID: {code: RETURN_ID, abstractType: string}
      Return Customer ID: {code: CUSTOMER_ID, abstractType: string}
      Return Date Key: {code: DATE_KEY, abstractType: string}
      Refund: {code: REFUND, abstractType: float, numClass: additive}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Return Customer ID]
        columnsTo: [Customer ID]
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Return Date Key]
        columnsTo: [Date Key]

dimensions:
  Customer Country: {dataObject: Customers, column: Country, resultType: string}
  Sale Month: {dataObject: Calendar, column: Month, resultType: string}

measures:
  Sales Amount:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
  Return Amount:
    columns: [{dataObject: Returns, column: Refund}]
    resultType: float
    aggregation: sum
"""


def _load(yaml_content: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml_content)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, f"model invalid: {result.errors}"
    return model


@pytest.fixture
def multi_fact_model() -> SemanticModel:
    return _load(MULTI_FACT_YAML)


# -- empty anchor ------------------------------------------------------------


def test_empty_query_offers_everything(sales_model: SemanticModel) -> None:
    result = resolve_composables_for_query(sales_model, QueryObject(select={"dimensions": []}))
    assert result.anchor_objects == []
    assert set(result.dimensions) == set(sales_model.dimensions)
    assert set(result.measures) == set(sales_model.effective_measures)
    assert set(result.metrics) == set(sales_model.metrics)
    assert result.cfl_measures == []


# -- single-fact star --------------------------------------------------------


def test_dimension_anchor_offers_fact_measures(sales_model: SemanticModel) -> None:
    # Anchor on a dimension table (Customers); measures live on Orders, which
    # reaches Customers via many-to-one -> all measures composable, no CFL.
    result = resolve_composables_for_anchors(sales_model, ["Customer Country"])
    assert result.anchor_objects == ["Customers"]
    assert "Revenue" in result.measures
    assert "Order Count" in result.measures
    assert result.cfl_measures == []
    # Every dimension is reachable from the Orders root.
    assert set(result.dimensions) == set(sales_model.dimensions)


def test_measure_anchor_offers_dimensions(sales_model: SemanticModel) -> None:
    result = resolve_composables_for_anchors(sales_model, ["Revenue"])
    assert result.anchor_objects == ["Orders"]
    # Orders reaches Customers + Products, so all dims are groupable.
    assert "Customer Country" in result.dimensions
    assert "Product Category" in result.dimensions
    assert "Order Date" in result.dimensions
    assert "Order Count" in result.measures


def test_synthesized_count_is_composable_and_anchor(sales_model: SemanticModel) -> None:
    """Synthesized <object> Count measures take part in ACR like declared ones:
    offered as composable measures, and usable as an anchor that resolves to
    its source object."""
    # Offered as a composable measure when anchoring on a reachable object.
    offered = resolve_composables_for_anchors(sales_model, ["Revenue"])
    assert "Orders Count" in offered.measures
    assert "Customers Count" in offered.measures

    # Usable as the anchor itself: resolves to the Orders fact.
    anchored = resolve_composables_for_anchors(sales_model, ["Orders Count"])
    assert anchored.anchor_objects == ["Orders"]
    assert "Revenue" in anchored.measures


def test_query_as_anchor_star(sales_model: SemanticModel) -> None:
    query = QueryObject(select={"dimensions": ["Customer Country"], "measures": ["Revenue"]})
    result = resolve_composables_for_query(sales_model, query)
    assert set(result.anchor_objects) == {"Customers", "Orders"}
    assert "Order Count" in result.measures
    assert "Product Category" in result.dimensions
    assert result.cfl_measures == []


# -- multi-fact / CFL --------------------------------------------------------


def test_independent_fact_measure_is_cfl(multi_fact_model: SemanticModel) -> None:
    # Anchor: a shared dimension + a Sales measure. Return Amount lives on the
    # independent Returns fact -> combinable only via CFL.
    query = QueryObject(select={"dimensions": ["Customer Country"], "measures": ["Sales Amount"]})
    result = resolve_composables_for_query(multi_fact_model, query)
    assert "Sales Amount" in result.measures
    assert "Return Amount" not in result.measures
    assert "Return Amount" in result.cfl_measures


def test_synthesized_count_cfl_classification(multi_fact_model: SemanticModel) -> None:
    """A count anchored on the query's fact is direct; a count on an independent
    fact is offered via CFL, matching declared-measure classification."""
    query = QueryObject(select={"dimensions": ["Customer Country"], "measures": ["Sales Amount"]})
    result = resolve_composables_for_query(multi_fact_model, query)
    assert "Sales Count" in result.measures
    assert "Returns Count" not in result.measures
    assert "Returns Count" in result.cfl_measures


def test_shared_dimension_anchor_offers_both_facts_directly(
    multi_fact_model: SemanticModel,
) -> None:
    # Anchor on the shared dimension only (no measure yet): each fact can still
    # serve as the base, so both measures are directly composable.
    result = resolve_composables_for_anchors(multi_fact_model, ["Customer Country"])
    assert "Sales Amount" in result.measures
    assert "Return Amount" in result.measures
    assert result.cfl_measures == []


def test_shared_dimension_stays_composable_with_sales_anchor(
    multi_fact_model: SemanticModel,
) -> None:
    query = QueryObject(select={"dimensions": [], "measures": ["Sales Amount"]})
    result = resolve_composables_for_query(multi_fact_model, query)
    # Both shared dimensions are reachable from the Sales fact.
    assert "Customer Country" in result.dimensions
    assert "Sale Month" in result.dimensions


# -- anchor resolution edge cases --------------------------------------------


def test_unknown_anchor_resolves_to_empty(sales_model: SemanticModel) -> None:
    result = resolve_composables_for_anchors(sales_model, ["No Such Thing"])
    # Unknown name contributes no anchor objects -> treated as empty anchor.
    assert result.anchor_objects == []
    assert set(result.measures) == set(sales_model.effective_measures)


def test_metric_anchor_resolves_to_underlying_fact(sales_model: SemanticModel) -> None:
    # "Revenue per Order" derives from Revenue + Order Count (both on Orders).
    result = resolve_composables_for_anchors(sales_model, ["Revenue per Order"])
    assert result.anchor_objects == ["Orders"]
    assert "Customer Country" in result.dimensions


def test_measure_anchor_does_not_tie_another_facts_requirements(
    multi_fact_model: SemanticModel,
) -> None:
    """A selected measure's fact is a leg of its own.

    ``Refund List`` needs ``Customers`` joined for its sort key, reachable from
    ``Returns``. With ``Sales Amount`` selected, asking one root to cover
    Sales, Returns and Customers hid it, though it plans as a second leg.
    """
    from orionbelt.compiler.pipeline import CompilationPipeline

    yaml_text = (
        MULTI_FACT_YAML
        + """\
  Refund List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns: [{dataObject: Returns, column: Return ID}]
    withinGroup:
      column: {dataObject: Customers, column: Country}
      order: ASC
"""
    )
    model = _load(yaml_text)
    resolver = ComposabilityResolver(model)
    for anchors, dims in ((["Sales Amount"], []), (["Sales Amount", "Sale Month"], ["Sale Month"])):
        dim_objects: set[str] = set()
        measure_objects: set[str] = set()
        for anchor in anchors:
            found_dims, found_measures = resolver.objects_from_anchor_name(anchor)
            dim_objects |= found_dims
            measure_objects |= found_measures
        result = resolver.resolve(dim_objects, measure_objects)
        assert "Refund List" in set(result.measures) | set(result.cfl_measures)
        query = QueryObject(
            **{"select": {"dimensions": dims, "measures": ["Sales Amount", "Refund List"]}}
        )
        CompilationPipeline().compile(query, model, "duckdb")


def test_metric_legs_visit_a_shared_dependency_once(multi_fact_model: SemanticModel) -> None:
    """Each metric reads the previous two, so paths to the measure double per
    level; the walk stays linear and the measure is one leg."""
    lines = ["metrics:", "  M0: {expression: '{[Sales Amount]}'}"]
    lines.append("  M1: {expression: '{[M0]} + {[Sales Amount]}'}")
    lines += [f"  M{i}: {{expression: '{{[M{i - 1}]}} + {{[M{i - 2}]}}'}}" for i in range(2, 30)]
    model = _load(MULTI_FACT_YAML + "\n".join(lines) + "\n")
    assert metric_legs(model, "M29") == [MetricLeg(frozenset({"Sales"}), frozenset())]


def test_resolver_reuse_across_anchors(multi_fact_model: SemanticModel) -> None:
    resolver = ComposabilityResolver(multi_fact_model)
    dims, measures = resolver.objects_from_anchor_name("Return Amount")
    assert dims == set()
    assert measures == {"Returns"}


# --- join-only requirements (withinGroup) ---------------------------------

DISCONNECTED_WITHIN_GROUP_YAML = """\
version: 1.0

dataObjects:
  Products:
    code: PRODUCTS
    columns:
      Product ID: {code: ID, abstractType: string, primaryKey: true}
      Stock On Hand: {code: STOCK, abstractType: int}
  Sales:
    code: SALES
    columns:
      Sale ID: {code: ID, abstractType: string, primaryKey: true}
      Region: {code: REGION, abstractType: string}

dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}

measures:
  Sale List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns: [{dataObject: Sales, column: Sale ID}]
    withinGroup:
      column: {dataObject: Products, column: Stock On Hand}
      order: ASC
"""


def test_acr_excludes_a_measure_whose_within_group_object_is_unreachable() -> None:
    """``withinGroup`` is a join requirement, so an unreachable one is fatal.

    The measure reads no value from ``Products``, but the compiler still has to
    join it for the aggregate's ORDER BY. With no join path the query fails
    with ``UNREACHABLE_REQUIRED_OBJECT``, so ACR must not advertise it - at any
    anchor, including none.
    """
    raw, source_map = TrackedLoader().load_string(DISCONNECTED_WITHIN_GROUP_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    resolver = ComposabilityResolver(model)

    for anchor in (None, "Region"):
        if anchor is None:
            composables = resolver.resolve(set(), set())
        else:
            composables = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        assert "Sale List" not in set(composables.measures) | set(composables.cfl_measures)


def test_acr_keeps_a_measure_whose_within_group_object_is_reachable() -> None:
    """The same measure stays composable once a join path exists."""
    yaml_text = DISCONNECTED_WITHIN_GROUP_YAML.replace(
        "      Region: {code: REGION, abstractType: string}\n",
        "      Region: {code: REGION, abstractType: string}\n"
        "      Sale Product ID: {code: PRODUCT_ID, abstractType: string}\n"
        "    joins:\n"
        "      - joinType: many-to-one\n"
        "        joinTo: Products\n"
        "        columnsFrom: [Sale Product ID]\n"
        "        columnsTo: [Product ID]\n",
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors

    resolver = ComposabilityResolver(model)
    composables = resolver.resolve(*resolver.objects_from_anchor_name("Region"))
    assert "Sale List" in set(composables.measures) | set(composables.cfl_measures)


def test_acr_follows_join_requirements_through_nested_metrics() -> None:
    """A metric wrapping a metric must inherit its components' requirements.

    ``metric_measure_names`` returns whatever the expression references, which
    may itself be a metric - a derived metric over a window metric, the one
    nesting OBML allows. Resolving one level only made the wrapper look like it
    had no sources and no join requirements at all, so it was advertised while
    compiling raised ``UNREACHABLE_REQUIRED_OBJECT``.
    """
    yaml_text = (
        DISCONNECTED_WITHIN_GROUP_YAML
        + """
metrics:
  Ranked: {type: window, windowFunction: dense_rank, measure: Sale List}
  Wrapped: {expression: "{[Ranked]}"}
"""
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    resolver = ComposabilityResolver(model)

    for anchor in (None, "Region"):
        if anchor is None:
            composables = resolver.resolve(set(), set())
        else:
            composables = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        advertised = set(composables.metrics) | set(composables.cfl_metrics)
        # Both levels, not just the one directly over the measure.
        assert not advertised & {"Ranked", "Wrapped"}


def test_acr_follows_join_requirements_of_a_period_over_period_metric() -> None:
    """A period-over-period metric names its measure in its expression, as a
    derived one does. Read for derived metrics only, it looked like a metric
    with no sources and no join requirements, and was advertised where its
    measure's ``withinGroup`` object cannot be joined."""
    yaml_text = DISCONNECTED_WITHIN_GROUP_YAML.replace(
        "      Region: {code: REGION, abstractType: string}\n",
        "      Region: {code: REGION, abstractType: string}\n"
        "      Sale Date: {code: SALE_DATE, abstractType: date}\n",
    ).replace(
        "  Region: {dataObject: Sales, column: Region, resultType: string}\n",
        "  Region: {dataObject: Sales, column: Region, resultType: string}\n"
        "  Sale Date: {dataObject: Sales, column: Sale Date, resultType: date}\n",
    ) + (
        "metrics:\n"
        "  Sale List Before:\n"
        "    type: period_over_period\n"
        "    expression: '{[Sale List]}'\n"
        "    periodOverPeriod:\n"
        "      timeDimension: Sale Date\n"
        "      grain: month\n"
        "      offsetGrain: month\n"
        "      comparison: previousValue\n"
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    resolver = ComposabilityResolver(model)

    for anchor in (None, "Region"):
        if anchor is None:
            composables = resolver.resolve(set(), set())
        else:
            composables = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        assert "Sale List Before" not in set(composables.metrics) | set(composables.cfl_metrics)


# --- ACR must not advertise what the grain-dedup pass would refuse ----------

DEDUP_GUARD_YAML = """\
version: 1.0

dataObjects:
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Stock On Hand: {code: stock_on_hand, abstractType: int}
      Category: {code: category, abstractType: string}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Region: {code: region, abstractType: string}
      Quantity: {code: quantity, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]

dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
  Category: {dataObject: Products, column: Category, resultType: string}

measures:
  Sold Quantity:
    resultType: int
    aggregation: sum
    expression: '{[Sales].[Quantity]}'
  Total Stock On Hand:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
  Stock Filtered Off Grain:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    filters:
      - column: {dataObject: Sales, column: Quantity}
        operator: gt
        values: [{dataType: int, valueInt: 1}]
  Stock Filtered In Grain:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    filters:
      - column: {dataObject: Products, column: Category}
        operator: equals
        values: [{dataType: string, valueString: tools}]

metrics:
  Stock per Sale:
    expression: '{[Total Stock On Hand]} / {[Sold Quantity]}'
  Avg Region Sales, Stock Filtered Off Grain:
    type: reaggregate
    measure: Sold Quantity
    per: [Region]
    aggregation: avg
    having: [{field: Stock Filtered Off Grain, op: '>', value: 0}]
  Avg Region Sales, Stock Filtered In Grain:
    type: reaggregate
    measure: Sold Quantity
    per: [Region]
    aggregation: avg
    having: [{field: Stock Filtered In Grain, op: '>', value: 0}]
  Category Stock:
    type: reaggregate
    measure: Total Stock On Hand
    per: [Category]
    aggregation: sum
  Peak Category Stock:
    type: reaggregate
    measure: Category Stock
    per: [Category]
    aggregation: max
"""


def _dedup_guard_model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(DEDUP_GUARD_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def test_acr_advertises_a_measure_filtered_outside_the_dedup_grain() -> None:
    """ACR promises that whatever it lists compiles, and lists what does.

    A measure sourced from a replicated object whose ``filters:`` reach outside
    that object is deduplicated with the filter applied to its rows first, so
    the pass no longer refuses it and ACR must not hide it.
    """
    result = ComposabilityResolver(_dedup_guard_model()).resolve({"Sales"}, set())
    composable = set(result.measures) | set(result.cfl_measures)

    assert "Stock Filtered Off Grain" in composable
    # A predicate on the deduplicated object itself is fine - its columns are
    # fixed by the key being deduplicated on.
    assert "Stock Filtered In Grain" in composable
    assert "Total Stock On Hand" in composable
    assert "Sold Quantity" in composable


def test_acr_follows_a_reaggregate_metrics_having() -> None:
    """A ``having`` measure is computed in the metric's first stage, so the
    metric is offered wherever that measure compiles."""
    model = _dedup_guard_model()
    resolver = ComposabilityResolver(model)
    for anchor in ("Category", None):
        if anchor is None:
            result = resolver.resolve(set(), set())
        else:
            result = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        advertised = set(result.metrics) | set(result.cfl_metrics)
        assert "Avg Region Sales, Stock Filtered Off Grain" in advertised
        assert "Avg Region Sales, Stock Filtered In Grain" in advertised


def test_acr_offers_a_reaggregate_over_a_reaggregate_of_a_deduplicated_measure() -> None:
    """The inner metric's measure is deduplicated in its own first stage, as a
    query of its own, so no wrapper of the outer query reads a deduplicated
    value. Treated as one, the nested metric was hidden though it compiles."""
    from orionbelt.compiler.pipeline import CompilationPipeline

    model = _dedup_guard_model()
    resolver = ComposabilityResolver(model)
    result = resolver.resolve(*resolver.objects_from_anchor_name("Region"))
    assert "Peak Category Stock" in set(result.metrics) | set(result.cfl_metrics)
    query = QueryObject(
        **{"select": {"dimensions": ["Region"], "measures": ["Peak Category Stock"]}}
    )
    CompilationPipeline().compile(query, model, "duckdb")


def test_everything_acr_lists_actually_compiles() -> None:
    """The contract itself, across every anchor rather than one.

    Only the forward direction is asserted - everything ACR lists must compile.
    The converse does not hold today for an unrelated reason: a ``withinGroup``
    naming an object the query never joins compiles to SQL that fails at
    execution (``Referenced table ... not found``), so "did not raise" is not a
    sound oracle for the other direction.
    """
    from orionbelt.compiler.pipeline import CompilationPipeline

    model = _dedup_guard_model()
    resolver = ComposabilityResolver(model)

    anchors: list[tuple[list[str], set[str], set[str]]] = [([], set(), set())]
    for dim in model.dimensions:
        dim_objects, measure_objects = resolver.objects_from_anchor_name(dim)
        anchors.append(([dim], dim_objects, measure_objects))

    for dims, dim_objects, measure_objects in anchors:
        result = resolver.resolve(dim_objects, measure_objects)
        # Metrics too: checking only measures is how a metric over a
        # deduplicated component slipped through this test once already.
        advertised = (
            set(result.measures)
            | set(result.cfl_measures)
            | set(result.metrics)
            | set(result.cfl_metrics)
        )
        for name in advertised:
            query = QueryObject(**{"select": {"dimensions": dims, "measures": [name]}})
            CompilationPipeline().compile(query, model, "duckdb")


def test_guard_holds_for_anchors_that_do_not_reach_the_measure() -> None:
    """Replication is forced by the measure's own clauses, not just the anchor.

    Anchored on ``Category`` - a dimension on the deduplicated object itself -
    nothing in the anchor reaches ``Sales``. The compiler still joins it, to
    evaluate the measure's filter, which replicates ``Products``, and
    deduplicates with the filter applied first: offered, and compiled, at every
    anchor, the empty one included.
    """
    from orionbelt.compiler.pipeline import CompilationPipeline

    model = _dedup_guard_model()
    resolver = ComposabilityResolver(model)

    for anchor in ("Category", None):
        if anchor is None:
            result = resolver.resolve(set(), set())
        else:
            result = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        composable = set(result.measures) | set(result.cfl_measures)
        assert "Stock Filtered Off Grain" in composable
        assert "Stock Filtered In Grain" in composable
        dimensions = [anchor] if anchor else []
        query = QueryObject(
            **{"select": {"dimensions": dimensions, "measures": ["Stock Filtered Off Grain"]}}
        )
        CompilationPipeline().compile(query, model, "duckdb")


def test_acr_advertises_a_metric_over_a_deduplicated_component() -> None:
    """A deduplicated component is rewritten, not refused - so is its metric.

    The rewrite computes each component separately and rebuilds the metric over
    the results, so a metric is excluded on the same terms as a measure: only
    when the rewrite refuses it outright.
    """
    model = _dedup_guard_model()
    resolver = ComposabilityResolver(model)

    for anchor in (None, "Region", "Category"):
        if anchor is None:
            result = resolver.resolve(set(), set())
        else:
            result = resolver.resolve(*resolver.objects_from_anchor_name(anchor))
        assert "Stock per Sale" in set(result.metrics) | set(result.cfl_metrics)
        assert "Total Stock On Hand" in set(result.measures) | set(result.cfl_measures)


def test_acr_excludes_a_metric_whose_deduplicated_component_is_nested() -> None:
    """A deduplicated measure two metrics away cannot be split out.

    The window wrapper rebuilds its base measure from the fact tables, which a
    dedup CTE cannot serve, so the compiler refuses - and ACR must not
    advertise what it refuses.
    """
    yaml_text = (
        DEDUP_GUARD_YAML
        + """  Stock Rank:
    type: window
    windowFunction: dense_rank
    measure: Total Stock On Hand
  Doubled Stock Rank:
    expression: '{[Stock Rank]} * 2'
"""
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors

    composables = ComposabilityResolver(model).resolve({"Sales"}, set())
    assert "Stock per Sale" in composables.metrics
    assert "Doubled Stock Rank" not in composables.metrics


# ---------------------------------------------------------------------------
# Cross-object computed columns
# ---------------------------------------------------------------------------


def _cross_object_models() -> tuple[SemanticModel, SemanticModel]:
    """(reachable, unreachable) — the same model with one expression changed.

    In the second, ``Store.Zip Matches`` reads ``Warehouse``, which no fact
    joins, so anything reading that column is unplannable.
    """
    import tests.unit.test_cross_object_columns as fixtures

    reachable = fixtures.MODEL_YAML
    unreachable = reachable.replace(
        'expression: "SUBSTRING({Store Zip}, 1, 5) = {[Address].[Zip 5]}"',
        'expression: "{Store Zip} = {[Warehouse].[Warehouse Zip]}"',
    )
    return _load(reachable), _load(unreachable)


def _compiles(model: SemanticModel, dimensions: list[str], measures: list[str]) -> bool:
    from orionbelt.compiler.pipeline import CompilationPipeline
    from orionbelt.models.query import QuerySelect

    try:
        CompilationPipeline().compile(
            QueryObject(select=QuerySelect(dimensions=dimensions, measures=measures)),
            model,
            "postgres",
        )
    except Exception:  # noqa: BLE001 — any refusal counts
        return False
    return True


def test_unreachable_cross_object_reference_is_not_advertised() -> None:
    """ACR weighs what a computed column reads, as the planner does.

    Advertising an artefact the compiler then refuses is worse than not
    advertising it: the whole point of composables is to tell an agent what it
    can ask for.
    """
    _, unreachable = _cross_object_models()
    result = ComposabilityResolver(unreachable).resolve(set(), set())
    assert "Zip Matches" not in result.dimensions
    assert "Zip Differs" not in result.dimensions  # reaches it through a sibling
    assert "Local Sales Amount" not in result.measures
    assert "Store Zip" in result.dimensions  # a plain column is unaffected


def test_reachable_cross_object_reference_is_still_advertised() -> None:
    reachable, _ = _cross_object_models()
    result = ComposabilityResolver(reachable).resolve(set(), set())
    assert "Zip Matches" in result.dimensions
    assert "Local Sales Amount" in result.measures


@pytest.mark.parametrize("reachable_model", [True, False])
def test_what_an_anchor_offers_actually_compiles(reachable_model: bool) -> None:
    """The property that matters, and the guard against this drifting again.

    An empty anchor lists what is available *independently*, so not every pair
    of its dimensions and measures combines — that is what anchoring answers.
    Anchor on each dimension in turn and the measures offered alongside it must
    survive the planner.
    """
    from orionbelt.models.query import QuerySelect

    reachable, unreachable = _cross_object_models()
    model = reachable if reachable_model else unreachable
    resolver = ComposabilityResolver(model)

    checked = 0
    for dimension in resolver.resolve(set(), set()).dimensions:
        anchor = QueryObject(select=QuerySelect(dimensions=[dimension]))
        offered = resolver.resolve(*resolver.objects_from_query(anchor))
        for measure in offered.measures:
            assert _compiles(model, [dimension], [measure]), f"{dimension} + {measure}"
            checked += 1
    assert checked, "nothing offered — the test would prove nothing"


@pytest.mark.parametrize("reachable_model", [True, False])
def test_named_anchor_agrees_with_the_same_anchor_as_a_query(reachable_model: bool) -> None:
    """``GET /composables?anchor=X`` and ``POST`` with a query selecting X are
    two ways to ask the same question, so they have to resolve the same
    objects. They drifted once: the named path returned a dimension's own data
    object and forgot what its expression reads."""
    from orionbelt.models.query import QuerySelect

    reachable, unreachable = _cross_object_models()
    model = reachable if reachable_model else unreachable
    resolver = ComposabilityResolver(model)

    for name in model.dimensions:
        as_query = resolver.objects_from_query(QueryObject(select=QuerySelect(dimensions=[name])))
        assert resolver.objects_from_anchor_name(name) == as_query, name
    for name in model.measures:
        as_query = resolver.objects_from_query(QueryObject(select=QuerySelect(measures=[name])))
        assert resolver.objects_from_anchor_name(name) == as_query, name


@pytest.mark.parametrize("reachable_model", [True, False])
def test_what_a_named_anchor_offers_actually_compiles(reachable_model: bool) -> None:
    """The same property the query anchor is held to, through the GET path."""
    reachable, unreachable = _cross_object_models()
    model = reachable if reachable_model else unreachable
    resolver = ComposabilityResolver(model)

    checked = 0
    for dimension in resolver.resolve(set(), set()).dimensions:
        offered = resolver.resolve(*resolver.objects_from_anchor_name(dimension))
        for measure in offered.measures:
            assert _compiles(model, [dimension], [measure]), f"{dimension} + {measure}"
            checked += 1
    assert checked, "nothing offered — the test would prove nothing"


# --- role-playing dimensions read through ``via`` ---------------------------

VIA_YAML = """\
version: 1.0

dataObjects:
  Channels:
    code: channels
    schema: main
    columns:
      Channel ID: {code: id, abstractType: string, primaryKey: true}
      Channel Name: {code: name, abstractType: string}
  Customers:
    code: customers
    schema: main
    columns:
      Customer ID: {code: id, abstractType: string, primaryKey: true}
      Customer Name: {code: name, abstractType: string}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Channel ID: {code: channel_id, abstractType: string}
      Sale Customer ID: {code: customer_id, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Sale Channel ID]
        columnsTo: [Channel ID]
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Sale Customer ID]
        columnsTo: [Customer ID]
  Purchases:
    code: purchases
    schema: main
    columns:
      Purchase ID: {code: id, abstractType: string, primaryKey: true}
      Purchase Channel ID: {code: channel_id, abstractType: string}
      Cost: {code: cost, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Purchase Channel ID]
        columnsTo: [Channel ID]
  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Channel ID: {code: channel_id, abstractType: string}
      Refund: {code: refund, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Return Channel ID]
        columnsTo: [Channel ID]

dimensions:
  Sales Channel: {dataObject: Channels, column: Channel Name, resultType: string, via: Sales}
  Purchase Channel: {dataObject: Channels, column: Channel Name, resultType: string, via: Purchases}
  Customer: {dataObject: Customers, column: Customer Name, resultType: string}

measures:
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
  Spend:
    columns: [{dataObject: Purchases, column: Cost}]
    aggregation: sum
  Refunds:
    columns: [{dataObject: Returns, column: Refund}]
    aggregation: sum

metrics:
  Margin:
    expression: '{[Revenue]} - {[Spend]}'
  Avg Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
  Avg Customer Revenue, Big Spend:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
    having: [{field: Spend, op: '>', value: 0}]
  Avg Purchase Channel Revenue:
    type: reaggregate
    measure: Revenue
    per: [Purchase Channel]
    aggregation: avg
  Avg Purchase Channel Revenue, No Spend:
    type: reaggregate
    measure: Revenue
    per: [Purchase Channel]
    aggregation: avg
    having: [{field: Spend, op: is_null}]
  Sales Channel Revenue, No Spend:
    type: reaggregate
    measure: Revenue
    per: [Sales Channel]
    aggregation: sum
    having: [{field: Spend, op: is_null}]
  Peak Purchase Channel Revenue, No Spend:
    type: reaggregate
    measure: Sales Channel Revenue, No Spend
    per: [Purchase Channel]
    aggregation: max
  Revenue Rank:
    type: window
    windowFunction: rank
    measure: Revenue
    orderDirection: desc
"""


def _offered(model: SemanticModel, anchors: list[str]) -> set[str]:
    result = resolve_composables_for_anchors(model, anchors)
    return (
        set(result.measures)
        | set(result.cfl_measures)
        | set(result.metrics)
        | set(result.cfl_metrics)
    )


def test_a_via_dimension_is_offered_with_its_own_facts_only() -> None:
    """``Purchase Channel`` is read through Purchases: a query of Sales alone
    cannot join it, though Sales reaches Channels directly."""
    model = _load(VIA_YAML)
    offered = _offered(model, ["Purchase Channel"])
    assert "Spend" in offered
    assert "Revenue" not in offered
    assert not _compiles(model, ["Purchase Channel"], ["Revenue"])
    assert "Purchase Channel" not in resolve_composables_for_anchors(model, ["Revenue"]).dimensions


def test_a_via_dimension_beside_another_fact_plans_as_cfl() -> None:
    """Across independent facts the leg that cannot reach the ``via`` object
    projects NULL for the dimension, so it is offered there."""
    model = _load(VIA_YAML)
    result = resolve_composables_for_anchors(model, ["Spend", "Purchase Channel"])
    assert "Revenue" in result.cfl_measures
    assert _compiles(model, ["Purchase Channel"], ["Spend", "Revenue"])
    assert "Margin" in _offered(model, ["Purchase Channel"])
    assert (
        "Purchase Channel"
        in resolve_composables_for_anchors(model, ["Revenue", "Spend"]).dimensions
    )


def test_a_via_dimension_needs_one_fact_that_reaches_its_via_object() -> None:
    """Sales and Returns both reach Channels, but neither reaches Purchases:
    every leg would pad ``Purchase Channel``, so none would project it."""
    model = _load(VIA_YAML)
    dims = resolve_composables_for_anchors(model, ["Revenue", "Refunds"]).dimensions
    assert "Purchase Channel" not in dims
    assert "Sales Channel" in dims
    assert not _compiles(model, ["Purchase Channel"], ["Revenue", "Refunds"])
    assert (
        "Purchase Channel"
        in resolve_composables_for_anchors(model, ["Spend", "Refunds"]).dimensions
    )


def test_a_measure_is_not_offered_where_no_fact_reaches_the_via_object() -> None:
    """Beside ``Purchase Channel`` and Revenue, Spend brings a leg that reaches
    Purchases, and Refunds does not."""
    model = _load(VIA_YAML)
    offered = _offered(model, ["Revenue", "Purchase Channel"])
    assert "Spend" in offered
    assert _compiles(model, ["Purchase Channel"], ["Revenue", "Spend"])
    assert "Refunds" not in offered
    assert not _compiles(model, ["Purchase Channel"], ["Revenue", "Refunds"])


# Purchases joins its channel, the sale and the return it belongs to (one each),
# so it is a common root of Sales, Returns and Channels: a measure reading Sales
# and Returns is planned as a star from Purchases, which joins the ``via``
# object, not as legs of Sales and Returns.
COMMON_ROOT_VIA_YAML = """\
version: 1.0

dataObjects:
  Channels:
    code: channels
    schema: main
    columns:
      Channel ID: {code: id, abstractType: string, primaryKey: true}
      Channel Name: {code: name, abstractType: string}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Channel ID: {code: channel_id, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Sale Channel ID]
        columnsTo: [Channel ID]
  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Channel ID: {code: channel_id, abstractType: string}
      Refund: {code: refund, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Return Channel ID]
        columnsTo: [Channel ID]
  Purchases:
    code: purchases
    schema: main
    columns:
      Purchase ID: {code: id, abstractType: string, primaryKey: true}
      Purchase Channel ID: {code: channel_id, abstractType: string}
      Purchase Sale ID: {code: sale_id, abstractType: string}
      Purchase Return ID: {code: return_id, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Purchase Channel ID]
        columnsTo: [Channel ID]
      - joinType: one-to-one
        joinTo: Sales
        columnsFrom: [Purchase Sale ID]
        columnsTo: [Sale ID]
      - joinType: one-to-one
        joinTo: Returns
        columnsFrom: [Purchase Return ID]
        columnsTo: [Return ID]

dimensions:
  Purchase Channel: {dataObject: Channels, column: Channel Name, resultType: string, via: Purchases}

measures:
  Net:
    expression: "{[Sales].[Amount]} - {[Returns].[Refund]}"
    aggregation: sum
    resultType: float
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
  Refunds:
    columns: [{dataObject: Returns, column: Refund}]
    aggregation: sum
"""


def test_a_via_dimension_beside_a_measure_over_two_objects_of_one_star() -> None:
    """Neither Sales nor Returns reaches Purchases, but the star from
    Purchases joins it, in either order of picking."""
    model = _load(COMMON_ROOT_VIA_YAML)
    assert "Purchase Channel" in resolve_composables_for_anchors(model, ["Net"]).dimensions
    assert "Net" in resolve_composables_for_anchors(model, ["Purchase Channel"]).measures
    assert _compiles(model, ["Purchase Channel"], ["Net"])


def test_separate_measures_under_a_common_root_reach_it_one_to_one() -> None:
    """Revenue and Refunds are measures of their own, planned as legs of
    Sales and Returns. Each reaches Purchases through the one-to-one join
    from its fact, walked backwards, at its fact's grain, as a plan on one
    fact does: the purchase channel is offered, and compiles."""
    model = _load(COMMON_ROOT_VIA_YAML)
    assert _compiles(model, ["Purchase Channel"], ["Revenue", "Refunds"])
    dims = resolve_composables_for_anchors(model, ["Revenue", "Refunds"]).dimensions
    assert "Purchase Channel" in dims


# A leg may start from an object that reaches its fact: grouped by Supplier,
# which Sales cannot reach, the Sales leg starts from Purchases (which reaches
# Sales, Channels and Suppliers), and that start reaches the ``via`` object.
ANCESTOR_LEG_VIA_YAML = """\
version: 1.0

dataObjects:
  Channels:
    code: channels
    schema: main
    columns:
      Channel ID: {code: id, abstractType: string, primaryKey: true}
      Channel Name: {code: name, abstractType: string}
  Suppliers:
    code: suppliers
    schema: main
    columns:
      Supplier ID: {code: id, abstractType: string, primaryKey: true}
      Supplier Name: {code: name, abstractType: string}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Channel ID: {code: channel_id, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Sale Channel ID]
        columnsTo: [Channel ID]
  Purchases:
    code: purchases
    schema: main
    columns:
      Purchase ID: {code: id, abstractType: string, primaryKey: true}
      Purchase Channel ID: {code: channel_id, abstractType: string}
      Purchase Sale ID: {code: sale_id, abstractType: string}
      Purchase Supplier ID: {code: supplier_id, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Purchase Channel ID]
        columnsTo: [Channel ID]
      - joinType: many-to-one
        joinTo: Sales
        columnsFrom: [Purchase Sale ID]
        columnsTo: [Sale ID]
      - joinType: many-to-one
        joinTo: Suppliers
        columnsFrom: [Purchase Supplier ID]
        columnsTo: [Supplier ID]
  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Channel ID: {code: channel_id, abstractType: string}
      Return Supplier ID: {code: supplier_id, abstractType: string}
      Refund: {code: refund, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Channels
        columnsFrom: [Return Channel ID]
        columnsTo: [Channel ID]
      - joinType: many-to-one
        joinTo: Suppliers
        columnsFrom: [Return Supplier ID]
        columnsTo: [Supplier ID]

dimensions:
  Purchase Channel: {dataObject: Channels, column: Channel Name, resultType: string, via: Purchases}
  Supplier: {dataObject: Suppliers, column: Supplier Name, resultType: string}

measures:
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
  Refunds:
    columns: [{dataObject: Returns, column: Refund}]
    aggregation: sum
"""


def test_a_via_dimension_a_leg_reaches_from_an_ancestor_of_its_fact() -> None:
    """Offered in either order of picking, as the compiler plans it."""
    model = _load(ANCESTOR_LEG_VIA_YAML)
    assert _compiles(model, ["Purchase Channel", "Supplier"], ["Revenue", "Refunds"])
    dims = resolve_composables_for_anchors(model, ["Revenue", "Refunds", "Supplier"]).dimensions
    assert "Purchase Channel" in dims
    assert "Refunds" in _offered(model, ["Revenue", "Purchase Channel", "Supplier"])


def test_a_reaggregate_first_stage_over_one_fact_needs_the_via_object() -> None:
    """Its first stage is a query of its own over Sales alone, whatever else
    the outer query reads."""
    model = _load(VIA_YAML)
    assert "Avg Customer Revenue" not in _offered(model, ["Spend", "Purchase Channel"])
    assert not _compiles(model, ["Purchase Channel"], ["Spend", "Avg Customer Revenue"])


def test_a_per_dimension_through_via_follows_its_stage() -> None:
    """A ``per`` dimension's ``via`` object is a waypoint of the first stage:
    required when the stage reads Sales alone, padded when a ``having`` on
    Purchases makes it span both facts."""
    model = _load(VIA_YAML)
    offered = _offered(model, [])
    assert "Avg Purchase Channel Revenue" not in offered
    assert not _compiles(model, [], ["Avg Purchase Channel Revenue"])
    assert "Avg Purchase Channel Revenue, No Spend" in offered
    assert _compiles(model, [], ["Avg Purchase Channel Revenue, No Spend"])


def test_each_nested_stage_keeps_its_own_facts() -> None:
    """The inner stage reads Sales and Purchases and pads its waypoints; the
    outer stage reads the inner metric, planned over Sales alone, so its
    ``Purchase Channel`` needs Purchases joined, which Sales cannot reach."""
    model = _load(VIA_YAML)
    assert "Sales Channel Revenue, No Spend" in _offered(model, [])
    assert _compiles(model, [], ["Sales Channel Revenue, No Spend"])
    assert "Peak Purchase Channel Revenue, No Spend" not in _offered(model, [])
    assert not _compiles(model, [], ["Peak Purchase Channel Revenue, No Spend"])


def test_a_window_metric_wraps_the_cfl_result() -> None:
    """The rank is taken over the query's own result, so beside another fact
    its measure is a CFL leg like any other, not a query of its own."""
    model = _load(VIA_YAML)
    assert "Revenue Rank" in _offered(model, ["Spend", "Purchase Channel"])
    assert _compiles(model, ["Purchase Channel"], ["Spend", "Revenue Rank"])


@pytest.mark.parametrize(
    "anchors",
    [
        [],
        ["Sales Channel"],
        ["Purchase Channel"],
        ["Customer"],
        ["Revenue"],
        ["Spend"],
        ["Spend", "Purchase Channel"],
        ["Revenue", "Sales Channel"],
        ["Revenue", "Spend"],
        ["Revenue", "Spend", "Purchase Channel"],
        ["Refunds"],
        ["Revenue", "Refunds"],
        ["Spend", "Refunds", "Purchase Channel"],
    ],
    ids=" + ".join,
)
def test_everything_offered_beside_a_via_dimension_compiles(anchors: list[str]) -> None:
    """Every measure, metric and dimension offered beside each anchor compiles."""
    model = _load(VIA_YAML)
    dims = [a for a in anchors if a in model.dimensions]
    measures = [a for a in anchors if a not in model.dimensions]
    assert _compiles(model, dims, measures)
    result = resolve_composables_for_anchors(model, anchors)
    for name in _offered(model, anchors) - set(measures):
        assert _compiles(model, dims, [*measures, name]), name
    for name in set(result.dimensions) - set(dims):
        assert _compiles(model, [*dims, name], measures), name


def test_query_anchor_agrees_with_named_anchors_on_via() -> None:
    from orionbelt.models.query import QuerySelect

    model = _load(VIA_YAML)
    query = QueryObject(select=QuerySelect(dimensions=["Purchase Channel"], measures=["Spend"]))
    assert resolve_composables_for_query(model, query) == resolve_composables_for_anchors(
        model, ["Purchase Channel", "Spend"]
    )
