# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Measures sourced from the *one* side of a forward many-to-one join.

``Sales`` joined to ``Products`` repeats each product row once per sale, so a
``SUM`` over a product column is inflated by that product's sale count.
``compiler/fanout.py`` treats a forward many-to-one as safe (true for measures
on the many side, false for the one side), so these queries used to compile to
silently overcounted SQL. ``compiler/grain_dedup.py`` now aggregates them over
deduplicated rows instead.

The arithmetic is pinned by executing the generated SQL against DuckDB with
data where the two answers differ.
"""

from __future__ import annotations

import re
from decimal import Decimal

import duckdb
import pytest
from ruamel.yaml import YAML

from orionbelt.compiler.cfl import UnsupportedAggregationForCFLError
from orionbelt.compiler.fanout import FanoutError
from orionbelt.compiler.grain_dedup import GrainDedupUnsupportedError
from orionbelt.compiler.pipeline import CompilationPipeline, CompilationResult
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.models.warnings import WarningCode
from orionbelt.parser.resolver import ReferenceResolver

MODEL_YAML = """
version: 1.0
name: dedup_model

dataObjects:
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      List Price: {code: list_price, abstractType: float}
      Stock On Hand: {code: stock_on_hand, abstractType: int}
      Category: {code: category, abstractType: string}
  Customers:
    code: customers
    schema: main
    columns:
      Customer ID: {code: id, abstractType: string, primaryKey: true}
      Age: {code: age, abstractType: int}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Sale Customer ID: {code: customer_id, abstractType: string}
      Region: {code: region, abstractType: string}
      Quantity: {code: quantity, abstractType: int}
      Bumped Qty: {code: "", abstractType: int, expression: "{Quantity} + 1"}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Sale Customer ID]
        columnsTo: [Customer ID]

dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
  Category: {dataObject: Products, column: Category, resultType: string}
  Bumped: {dataObject: Sales, column: Bumped Qty, resultType: int}

measures:
  Sold Quantity:
    resultType: int
    aggregation: sum
    expression: '{[Sales].[Quantity]}'
  Total Stock On Hand:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
  Highest List Price:
    resultType: float
    aggregation: max
    expression: '{[Products].[List Price]}'
  Distinct Prices:
    resultType: int
    aggregation: count_distinct
    expression: '{[Products].[List Price]}'
  Avg Customer Age:
    resultType: float
    aggregation: avg
    expression: '{[Customers].[Age]}'
  Product Count:
    columns:
      - dataObject: Products
        column: Product ID
    resultType: int
    aggregation: count
    distinct: true
  Product List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns:
      - dataObject: Products
        column: Product ID
    withinGroup:
      column: {dataObject: Sales, column: Quantity}
      order: ASC
  Ordered Product List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns:
      - dataObject: Products
        column: Product ID
    withinGroup:
      column: {dataObject: Products, column: Stock On Hand}
      order: ASC
  Big Sale Stock:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    filters:
      - column: {dataObject: Sales, column: Quantity}
        operator: gt
        values: [{dataType: int, valueInt: 1}]
  Tools Stock:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    filters:
      - column: {dataObject: Products, column: Category}
        operator: equals
        values: [{dataType: string, valueString: tools}]
  Sales Value:
    resultType: float
    aggregation: sum
    expression: '{[Sales].[Quantity]} * {[Products].[List Price]}'
  Grand Total Quantity:
    resultType: int
    aggregation: sum
    total: true
    expression: '{[Sales].[Quantity]}'
  Total Stock On Hand Raw:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    allowFanOut: true
  Total List Price:
    resultType: float
    aggregation: sum
    expression: '{[Products].[List Price]}'
  Grand Total Stock:
    resultType: int
    aggregation: sum
    total: true
    expression: '{[Products].[Stock On Hand]}'
  Region Quantity:
    resultType: int
    aggregation: sum
    grain: {mode: FIXED, keepOnly: [Region]}
    expression: '{[Sales].[Quantity]}'
  Doubled Total Quantity:
    resultType: int
    aggregation: sum
    total: true
    expression: '{[Sales].[Quantity]} * 2'

metrics:
  Price per Unit:
    expression: '{[Total Stock On Hand]} / {[Sold Quantity]}'
  Quantity per Product:
    expression: '{[Sold Quantity]} / {[Product Count]}'
  Stock per List Price:
    expression: '{[Total Stock On Hand]} / {[Total List Price]}'
  Stock Share:
    expression: '{[Total Stock On Hand]} / {[Grand Total Stock]}'
  Stock Rank:
    type: window
    windowFunction: dense_rank
    measure: Total Stock On Hand
    orderDirection: desc
  Doubled Stock Rank:
    expression: '{[Stock Rank]} * 2'
  Doubled Price per Unit:
    expression: '{[Price per Unit]} * 2'
  Stock per Grand Total:
    expression: '{[Total Stock On Hand]} / {[Grand Total Quantity]}'
  Stock per Region Quantity:
    expression: '{[Total Stock On Hand]} / {[Region Quantity]}'
  Doubled Grand Quantity:
    expression: '{[Grand Total Quantity]} * 2'
  Grand over Doubled Total:
    expression: '{[Grand Total Quantity]} / {[Doubled Total Quantity]}'
"""


def _model(yaml_text: str = MODEL_YAML) -> SemanticModel:
    raw = YAML(typ="safe").load(yaml_text)
    model, result = ReferenceResolver().resolve(raw)
    assert not result.errors, result.errors
    return model


#: ``main``'s quantity in the outer query: read only where ``main`` has the
#: group, since products without a sale add groups it does not have.
MAIN_SOLD = 'CASE WHEN "__ob_main"."__ob_matched" = 1 THEN "__ob_main"."Sold Quantity" END'


def _compile(
    query: dict, yaml_text: str = MODEL_YAML, dialect: str = "duckdb"
) -> CompilationResult:
    return CompilationPipeline().compile(QueryObject(**query), _model(yaml_text), dialect)


# --- The defect ---------------------------------------------------------


def test_one_side_measure_is_deduplicated_when_a_many_side_measure_rides_along() -> None:
    """The case that used to compile to an inflated SUM."""
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Total Stock On Hand"]}}
    )
    assert "__ob_dedup_0" in result.sql
    assert "SELECT DISTINCT" in result.sql
    # The product key is what makes the DISTINCT collapse replication rather
    # than merging two products that happen to share a price.
    assert '"Products"."id" AS "__ob_k0"' in result.sql


def test_deduplicated_measure_returns_the_uninflated_value() -> None:
    """Execute against DuckDB: the flattened join says 310, the truth is 210."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'),"
        " ('p2', 9.99, 110, 'tools'), ('p3', 5.00, 300, 'parts')"
    )
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # p1 sells twice in north — the naive join counts its stock twice.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',2),"
        " ('s3','p2','c2','north',4), ('s4','p3','c2','south',8)"
    )

    flattened = con.execute(
        "SELECT s.region, SUM(s.quantity), SUM(p.stock_on_hand) FROM sales s"
        " LEFT JOIN products p ON s.product_id = p.id GROUP BY s.region ORDER BY 1"
    ).fetchall()
    assert flattened == [("north", 7, 310), ("south", 8, 300)]

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "orderBy": [{"field": "Region"}],
        }
    )
    rows = [(r[0], int(r[1]), int(r[2])) for r in con.execute(result.sql).fetchall()]

    # Quantity is at sale grain and is untouched; stock now counts each
    # distinct product once per region: north = 100 + 110, south = 300.
    assert rows == [("north", 7, 210), ("south", 8, 300)]


def test_dedup_emits_a_fan_trap_warning_about_overlapping_groups() -> None:
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Total Stock On Hand"]}}
    )
    codes = [w.code for w in result.warnings]
    assert WarningCode.FAN_TRAP_RISK in codes
    message = next(w.message for w in result.warnings if w.code == WarningCode.FAN_TRAP_RISK)
    assert "do not add up" in message


def test_grain_anchored_count_does_not_count_unmatched_rows() -> None:
    """A LEFT JOIN miss is not one of the counted object's rows."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # 's2' points at a product that does not exist, so the join yields a row
    # whose whole product side is NULL.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','ghost','c1','north',5)"
    )

    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Products Count"]}}
    )
    rows = con.execute(result.sql).fetchall()

    # One real product, not two; quantity still spans both sales.
    assert [(r[0], int(r[1]), int(r[2])) for r in rows] == [("north", 6, 1)]


# --- Cases that must NOT be rewritten -----------------------------------


def test_measure_at_base_grain_is_untouched() -> None:
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Sold Quantity"]}})
    assert "__ob_dedup_0" not in result.sql
    assert "DISTINCT" not in result.sql


def test_measure_mixing_both_grains_is_untouched() -> None:
    """``quantity * list_price`` is evaluated per sale, so it is already correct."""
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Sales Value"]}}
    )
    assert "__ob_dedup_0" not in result.sql


@pytest.mark.parametrize("measure", ["Highest List Price", "Distinct Prices", "Product Count"])
def test_multiplicity_safe_aggregations_are_untouched(measure: str) -> None:
    """MAX and DISTINCT aggregates return the same answer over duplicated rows.

    ``Product Count`` is ``count`` + ``distinct: true`` over the joined
    object's key — counting parents from the child fact, the single most
    common one-side measure there is. Keying the safe-list on the
    ``aggregation`` string alone would wrongly rewrite it.
    """
    # ``Region set`` admits no product without a sale (its region is NULL),
    # so none is added, and nothing makes the aggregate read deduplicated rows.
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Sold Quantity", measure]},
            "where": [{"field": "Region", "op": "set"}],
        }
    )
    assert "__ob_dedup_0" not in result.sql


@pytest.mark.parametrize(
    ("measure", "unsold"),
    [("Highest List Price", 30.0), ("Distinct Prices", 1), ("Product Count", 1)],
)
def test_products_without_a_sale_are_their_own_group(measure: str, unsold: float) -> None:
    """Read from the sales, a product never sold is in no row; it is added as
    one of its own, its region NULL, so the product measures add up to what
    they read alone. Even a MAX or a DISTINCT count, which replication does not
    change, is read over the deduplicated rows that leg joins."""
    con = _sales_db()
    con.execute("INSERT INTO products VALUES ('p4', 30.0, 7, 'parts')")
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", measure]}}
    )
    rows = {r[0]: (r[1], float(r[2])) for r in con.execute(result.sql).fetchall()}
    assert rows[None] == (None, float(unsold))
    assert set(rows) == {"north", "south", None}


def test_allow_fan_out_opts_out() -> None:
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand Raw"],
            }
        }
    )
    assert "__ob_dedup_0" not in result.sql
    assert 'SUM("Products"."stock_on_hand")' in result.sql


def test_dimension_only_query_is_untouched() -> None:
    result = _compile({"select": {"dimensions": ["Region", "Category"], "measures": []}})
    assert "__ob_dedup_0" not in result.sql


# --- Grain and projection details ---------------------------------------


def test_dedup_joins_back_on_every_query_dimension() -> None:
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Category"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            }
        }
    )
    # The products' own CTE has every group (see the B25 tests below) and drives.
    assert '"__ob_dedup_0"."Region" = "__ob_main"."Region"' in result.sql
    assert '"__ob_dedup_0"."Category" = "__ob_main"."Category"' in result.sql


def test_dedup_cross_joins_when_the_query_has_no_dimensions() -> None:
    result = _compile(
        {"select": {"dimensions": [], "measures": ["Sold Quantity", "Total Stock On Hand"]}}
    )
    assert "CROSS JOIN" in result.sql


def test_order_by_a_deduplicated_measure_targets_its_cte() -> None:
    """The measure's aggregate does not exist in the outer query's FROM."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "orderBy": [{"field": "Total Stock On Hand", "direction": "desc"}],
        }
    )
    assert 'ORDER BY "__ob_dedup_0"."Total Stock On Hand" DESC' in result.sql
    # The pre-wrap ORDER BY named the raw aggregate over a table the outer
    # query no longer selects from.
    assert "ORDER BY SUM(" not in result.sql
    assert '"Products"."stock_on_hand") DESC' not in result.sql


def test_order_by_a_dimension_targets_main() -> None:
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "orderBy": [{"field": "Region"}],
        }
    )
    # Read from the CTE that drives the query, which has every group.
    assert 'ORDER BY "__ob_dedup_0"."Region" ASC' in result.sql


@pytest.mark.parametrize(
    "query",
    [
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            }
        },
        # A metric rebuilt over its deduplicated component.
        {"select": {"dimensions": ["Region"], "measures": ["Price per Unit"]}},
        # A HAVING predicate moved out to the wrapper's WHERE.
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "having": [{"field": "Total Stock On Hand", "op": "gt", "value": 250}],
        },
    ],
    ids=["measure", "metric", "having"],
)
def test_generated_sql_is_valid_for_every_dialect(query: dict) -> None:
    for dialect in (
        "bigquery",
        "clickhouse",
        "databricks",
        "dremio",
        "duckdb",
        "mysql",
        "postgres",
        "snowflake",
    ):
        result = _compile(query, dialect=dialect)
        assert result.sql_valid, (dialect, result.warnings)


# --- Combinations the rewrite refuses rather than getting wrong ---------


@pytest.mark.parametrize(
    ("grouping", "subtotals"),
    [
        ("rollup", {}),
        # CUBE adds the categories across regions: tools is p1 and p2 once
        # each (210), where adding the regions' tools counts p1 twice (310).
        ("cube", {(None, "parts"): (1, 300), (None, "tools"): (3, 210)}),
    ],
)
def test_rollup_and_cube_deduplicate_each_grouping_set(
    grouping: str, subtotals: dict[tuple[str | None, str | None], tuple[int, int]]
) -> None:
    """Each subtotal counts a product once at its own grain: the grand total
    is 510 (p1 once), not the regions' 210 + 400. Detail and subtotal rows with
    a NULL dimension are told apart by the GROUPING() flags."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Category"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "grouping": grouping,
        }
    )
    rows = _stock_db().execute(result.sql).fetchall()
    got = {(r[0], r[1]): (int(r[2]), int(r[3])) for r in rows}
    assert got == {
        ("north", "tools"): (2, 210),
        ("south", "parts"): (1, 300),
        ("south", "tools"): (1, 100),
        ("north", None): (2, 210),
        ("south", None): (2, 400),
        (None, None): (4, 510),
        **subtotals,
    }


def test_rollup_with_period_over_period_over_a_deduplicated_measure_is_refused() -> None:
    """PoP deduplicates its own source rows, and rebuilds the query without
    its grouping sets: the subtotals would silently go missing."""
    yaml_text = (
        CUMULATIVE_YAML
        + """  Stock Growth:
    type: period_over_period
    expression: '{[Total Stock On Hand]}'
    periodOverPeriod:
      timeDimension: Sale Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
"""
    )
    with pytest.raises(GrainDedupUnsupportedError, match="period_over_period"):
        _compile(
            {
                "select": {"dimensions": ["Sale Month"], "measures": ["Stock Growth"]},
                "grouping": "rollup",
            },
            yaml_text,
        )


def test_rollup_with_a_total_on_a_deduplicated_measure_is_refused() -> None:
    """A total sets a grain of its own, which a subtotal row would combine."""
    with pytest.raises(GrainDedupUnsupportedError, match="grouping"):
        _compile(
            {
                "select": {
                    "dimensions": ["Region", "Category"],
                    "measures": ["Sold Quantity", "Grand Total Stock"],
                },
                "grouping": "rollup",
            }
        )


def test_refusals_are_catchable_as_fanout_errors() -> None:
    """Existing API handlers catch ``FanoutError``; the subclass keeps them working."""
    assert issubclass(GrainDedupUnsupportedError, FanoutError)


# --- Metrics over deduplicated components --------------------------------


def _sales_db() -> duckdb.DuckDBPyConnection:
    """Three products, four sales — p1 sells twice in the north region.

    The flattened join reads 310 stock in the north; deduplicated it reads 210.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 10.0, 100, 'tools'),"
        " ('p2', 20.0, 110, 'tools'), ('p3', 5.0, 300, 'parts')"
    )
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',2),"
        " ('s3','p2','c2','north',4), ('s4','p3','c2','south',8)"
    )
    return con


def test_metric_component_is_computed_from_the_deduplicated_value() -> None:
    """The component moves into a dedup CTE; the metric is rebuilt over the results."""
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Price per Unit"]},
            "orderBy": [{"field": "Region"}],
        }
    )
    # The component's aggregate is no longer inlined into the metric column.
    assert 'SUM("Products"."stock_on_hand") / SUM' not in result.sql
    assert f'"__ob_dedup_0"."Total Stock On Hand" / NULLIF({MAIN_SOLD}, 0)' in result.sql

    rows = [(r[0], float(r[1])) for r in _sales_db().execute(result.sql).fetchall()]
    # north: 210 / 7, not the flattened 310 / 7. south: 300 / 8.
    assert rows == [("north", 30.0), ("south", 37.5)]


def test_metric_over_a_deduplicated_component_keeps_its_declared_cast() -> None:
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Price per Unit"]}})
    assert 'AS DECIMAL(18, 6)) AS "Price per Unit"' in result.sql


def test_a_component_also_selected_on_its_own_is_computed_once() -> None:
    """The metric reads the column the selected measure already put in the CTE."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand", "Price per Unit"],
            },
            "orderBy": [{"field": "Region"}],
        }
    )
    # One aggregate each, read twice: once for the measure, once by the metric.
    assert result.sql.count('SUM("__ob_dedup_src_0"."__ob_c0")') == 1
    assert result.sql.count('SUM("Sales"."quantity")') == 1

    rows = [
        (r[0], int(r[1]), int(r[2]), float(r[3]))
        for r in _sales_db().execute(result.sql).fetchall()
    ]
    assert rows == [("north", 7, 210, 30.0), ("south", 8, 300, 37.5)]


def test_total_on_another_measure_composes_with_a_split_metric() -> None:
    """The totals wrapper reads the rebuilt metric column by alias, like any other."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Grand Total Quantity", "Price per Unit"],
            },
            "orderBy": [{"field": "Region"}],
        }
    )
    assert 'SUM("base"."Grand Total Quantity") OVER ()' in result.sql

    rows = [(r[0], int(r[1]), float(r[2])) for r in _sales_db().execute(result.sql).fetchall()]
    # The grand total spans both regions; the metric stays per-region.
    assert rows == [("north", 15, 30.0), ("south", 15, 37.5)]


def test_two_deduplicated_components_share_one_dedup_cte() -> None:
    """Both components are sourced from the same replicated object."""
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Stock per List Price"]},
            "orderBy": [{"field": "Region"}],
        }
    )
    assert "__ob_dedup_1" not in result.sql

    rows = [(r[0], float(r[1])) for r in _sales_db().execute(result.sql).fetchall()]
    # north: 210 stock / 30.0 list price (p1 and p2 counted once each), south: 300 / 5.
    assert rows == [("north", 7.0), ("south", 60.0)]


def test_order_by_a_metric_over_a_deduplicated_component() -> None:
    """The metric is computed in the outer projection, so it sorts by its alias."""
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Price per Unit"]},
            "orderBy": [{"field": "Price per Unit", "direction": "desc"}],
        }
    )
    assert 'ORDER BY "Price per Unit" DESC' in result.sql
    rows = [r[0] for r in _sales_db().execute(result.sql).fetchall()]
    assert rows == ["south", "north"]


def test_a_nested_derived_metric_splits_the_same_way() -> None:
    """A derived metric over a derived metric is inlined into one expression.

    So its leaves face the same replicating join, and the split has to follow
    the nesting to reach them.
    """
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Doubled Price per Unit"]},
            "orderBy": [{"field": "Region"}],
        }
    )
    assert f'"__ob_dedup_0"."Total Stock On Hand" / NULLIF({MAIN_SOLD}, 0)' in result.sql

    rows = [(r[0], float(r[1])) for r in _sales_db().execute(result.sql).fetchall()]
    # Twice the per-region price per unit: 30 and 37.5 deduplicated.
    assert rows == [("north", 60.0), ("south", 75.0)]


def _stock_db() -> duckdb.DuckDBPyConnection:
    """Three products sold four times: p1 in both regions, so it replicates."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'),"
        " ('p2', 9.99, 110, 'tools'), ('p3', 5.0, 300, 'parts')"
    )
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 40)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p2','c1','north',1),"
        " ('s3','p1','c1','south',1), ('s4','p3','c1','south',1)"
    )
    return con


def test_total_on_a_deduplicated_metric_component() -> None:
    """A deduplicated component's total is computed by the dedup pass, in a CTE
    at no grain: each product once (510), not a window over the per-region
    values, which count p1 in both regions (610)."""
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Stock Share"]}})
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [(r, round(float(v), 4)) for r, v in rows] == [
        ("north", round(210 / 510, 4)),
        ("south", round(400 / 510, 4)),
    ]


def test_total_on_a_fact_side_component_of_a_split_metric() -> None:
    """A metric split across dedup CTEs is read from them, where the totals
    wrapper cannot reach the fact tables, so this was refused. The dedup pass
    computes the fact-side total itself, over the plan's own rows: 4 units in
    all, beside each region's products once (north 210, south 400). Selected
    on its own too, it reads the same column."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Stock per Grand Total", "Grand Total Quantity"],
            }
        }
    )
    assert "__ob_at_total_" in result.sql
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [(r, float(v), int(q)) for r, v, q in rows] == [
        ("north", 52.5, 4),
        ("south", 100.0, 4),
    ]


def test_another_metric_reading_that_component_reads_the_same_total() -> None:
    """The totals wrapper leaves the component to the dedup pass, so a metric
    that does not need splitting but reads it is rebuilt there too: 8, not the
    per-region units doubled (4). A HAVING on the split metric still holds."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Stock per Grand Total", "Doubled Grand Quantity"],
            },
            "having": [{"field": "Stock per Grand Total", "op": "gt", "value": 60}],
        }
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [(r, float(v), int(d)) for r, v, d in rows] == [("south", 100.0, 8)]


def test_a_metric_split_through_a_shared_total_has_its_own_totals_computed() -> None:
    """A metric split only because it reads a total the pass computes is
    rebuilt from the pass's CTEs, so its other total components are computed
    there too: 4 over 8, where the totals wrapper re-projected
    ``SUM("Sales"."quantity")`` over CTEs that no longer have Sales."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Stock per Grand Total", "Grand over Doubled Total"],
            }
        }
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [(r, float(v), float(g)) for r, v, g in rows] == [
        ("north", 52.5, 0.5),
        ("south", 100.0, 0.5),
    ]


ANCHORED_YAML = """\
version: 1.0
name: anchored_dedup
dataObjects:
  Calendar:
    code: calendar
    columns:
      Date Key: {code: datekey, abstractType: string, primaryKey: true}
      Year: {code: year, abstractType: int}
  Products:
    code: products
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Stock: {code: stock, abstractType: int}
  Sales:
    code: sales
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Date Key: {code: datekey, abstractType: string}
      Product: {code: product_id, abstractType: string}
      Qty: {code: qty, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Sale Date Key]
        columnsTo: [Date Key]
      - {joinType: many-to-one, joinTo: Products, columnsFrom: [Product], columnsTo: [Product ID]}
  Returns:
    code: returns
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Date Key: {code: datekey, abstractType: string}
      Qty: {code: qty, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Return Date Key]
        columnsTo: [Date Key]
dimensions:
  Year: {dataObject: Calendar, column: Year, resultType: int}
measures:
  Total Stock:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock]}'
  Cross Total:
    resultType: float
    aggregation: sum
    total: true
    anchor: Sales
    expression: '{[Sales].[Qty]} * {[Returns].[Qty]}'
metrics:
  Stock per Cross Total:
    expression: '{[Total Stock]} / {[Cross Total]}'
"""


def test_an_anchored_total_component_reads_the_planners_expression() -> None:
    """An anchored measure reads its conformed subquery, which the planner put
    in place of the second fact. Computed at its own grain it has to read the
    same, or ``"Returns"."qty"`` binds to nothing. Stock 100 + 50 over
    2 * 1 + 3 * 1 + 1 * 1."""
    con = duckdb.connect()
    con.execute("CREATE TABLE calendar AS SELECT 'd1' AS datekey, 2026 AS year")
    con.execute("CREATE TABLE products AS FROM (VALUES ('p1', 100), ('p2', 50)) t(id, stock)")
    con.execute(
        "CREATE TABLE sales AS FROM (VALUES ('s1', 'd1', 'p1', 2.0), ('s2', 'd1', 'p1', 3.0),"
        " ('s3', 'd1', 'p2', 1.0)) t(id, datekey, product_id, qty)"
    )
    con.execute("CREATE TABLE returns AS SELECT 'r1' AS id, 'd1' AS datekey, 1.0 AS qty")
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Stock per Cross Total"]}},
        ANCHORED_YAML,
    )
    assert [(y, float(v)) for y, v in con.execute(result.sql).fetchall()] == [(2026, 25.0)]


def test_grain_override_on_a_fact_side_component_of_a_split_metric() -> None:
    """The same for a ``grain`` override: units per region (2 each), not per
    region and category, beside the products of each pair once."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Category"],
                "measures": ["Stock per Region Quantity"],
            }
        }
    )
    assert "__ob_at_grain_" in result.sql
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [(r, c, float(v)) for r, c, v in rows] == [
        ("north", "tools", 105.0),
        ("south", "parts", 150.0),
        ("south", "tools", 50.0),
    ]


def test_period_over_period_over_a_deduplicated_component() -> None:
    """PoP rebuilds the query from its source rows, so it deduplicates them
    itself: each product once per month. January's p1 sold twice is 100, not
    200, and February's growth is 110 - 100."""
    yaml_text = (
        CUMULATIVE_YAML
        + """  Stock Growth:
    type: period_over_period
    expression: '{[Total Stock On Hand]}'
    periodOverPeriod:
      timeDimension: Sale Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
  Stock per Quantity:
    expression: '{[Total Stock On Hand]} / {[Sold Quantity]}'
"""
    )
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Total Stock On Hand", "Stock Growth", "Stock per Quantity"],
            }
        },
        yaml_text,
    )
    assert "ROW_NUMBER() OVER" in result.sql
    rows = sorted(_cumulative_db().execute(result.sql).fetchall())
    # A derived metric over the deduplicated component too: 100 / 3, 110 / 4.
    assert [
        (str(m)[:7], int(s), g if g is None else int(g), round(float(r), 2)) for m, s, g, r in rows
    ] == [("2024-01", 100, None, 33.33), ("2024-02", 110, 10, 27.5)]

    # The whole aggregate input is read on the first row only, not the
    # object's columns: a count of rows reads none (``COUNT(1)``), and a value
    # computed from them is not NULL where they are. One product a month, so
    # no growth; 101 and 111, so 10.
    extra = yaml_text.replace(
        "  Total Stock On Hand:\n",
        "  Stock Plus One:\n"
        "    resultType: int\n"
        "    aggregation: sum\n"
        "    expression: 'COALESCE({[Products].[Stock On Hand]}, 0) + 1'\n"
        "  Total Stock On Hand:\n",
    ) + "".join(
        f"""  {name} Growth:
    type: period_over_period
    expression: '{{[{measure}]}}'
    periodOverPeriod:
      timeDimension: Sale Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
"""
        for name, measure in (("Count", "Products Count"), ("Plus One", "Stock Plus One"))
    )
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Products Count", "Count Growth", "Stock Plus One", "Plus One Growth"],
            }
        },
        extra,
    )
    con = _cumulative_db()
    # A March sale of a product that does not exist: the join finds no row, so
    # there is no product to count and no stock to add one to.
    con.execute("INSERT INTO sales VALUES ('s4','p9','2024-03-03',1)")
    rows = sorted(con.execute(result.sql).fetchall())
    assert [tuple(None if v is None else int(v) for v in r[1:]) for r in rows] == [
        (1, None, 101, None),
        (1, 0, 111, 10),
        (0, -1, None, None),
    ]

    # A time filter: the prior month comes from the look-back, which
    # deduplicates the same way.
    result = _compile(
        {
            "select": {"dimensions": ["Sale Month"], "measures": ["Stock Growth"]},
            "where": [{"field": "Sale Month", "op": ">=", "value": "2024-02-01"}],
        },
        yaml_text,
    )
    rows = _cumulative_db().execute(result.sql).fetchall()
    assert [(str(m)[:7], int(g)) for m, g in rows] == [("2024-02", 10)]


# --- HAVING on deduplicated measures -------------------------------------


def test_having_on_a_deduplicated_measure_filters_the_outer_query() -> None:
    """The wrapper's own query is one row per query grain, so HAVING moves there."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "having": [{"field": "Total Stock On Hand", "op": "gt", "value": 250}],
        }
    )
    assert 'WHERE "__ob_dedup_0"."Total Stock On Hand" > 250' in result.sql
    assert "HAVING" not in result.sql

    rows = [(r[0], int(r[1]), int(r[2])) for r in _sales_db().execute(result.sql).fetchall()]
    # north's deduplicated stock is 210 — the flattened 310 would have passed.
    assert rows == [("south", 8, 300)]


def test_having_only_deduplicated_measure_stays_out_of_the_projection() -> None:
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Sold Quantity"]},
            "having": [{"field": "Total Stock On Hand", "op": "gt", "value": 250}],
        }
    )
    rows = _sales_db().execute(result.sql).fetchall()
    assert [(r[0], int(r[1])) for r in rows] == [("south", 8)]
    assert all(len(r) == 2 for r in rows)


def test_having_splits_between_the_grouped_query_and_the_wrapper() -> None:
    """Both predicates filter the finished rows: a HAVING inside ``main`` would
    drop a group there only, and the driving CTE would bring it back."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "having": [
                {"field": "Sold Quantity", "op": "gt", "value": 5},
                {"field": "Total Stock On Hand", "op": "gt", "value": 250},
            ],
        }
    )
    assert "HAVING" not in result.sql
    assert f'WHERE {MAIN_SOLD} > 5 AND "__ob_dedup_0"."Total Stock On Hand" > 250' in result.sql

    rows = [(r[0], int(r[1]), int(r[2])) for r in _sales_db().execute(result.sql).fetchall()]
    assert rows == [("south", 8, 300)]


def test_having_on_a_metric_over_a_deduplicated_component() -> None:
    """The metric only exists in the outer projection, so its predicate goes there too."""
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Price per Unit"]},
            "having": [{"field": "Price per Unit", "op": "gt", "value": 31}],
        }
    )
    rows = [(r[0], float(r[1])) for r in _sales_db().execute(result.sql).fetchall()]
    assert rows == [("south", 37.5)]


def test_having_mixing_a_selected_dimension_with_a_deduplicated_measure() -> None:
    """The moved predicate reads the selected dimension's column of ``main``,
    which is out of the grouped query with the measures. It used to keep the
    physical column, with nothing to bind to, and was refused."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "having": [
                {
                    "logic": "or",
                    "filters": [
                        {"field": "Region", "op": "equals", "value": "north"},
                        {"field": "Total Stock On Hand", "op": "gt", "value": 250},
                    ],
                }
            ],
        }
    )
    assert '"__ob_dedup_0"."Region" = \'north\'' in result.sql
    rows = sorted(r[0] for r in _sales_db().execute(result.sql).fetchall())
    assert rows == ["north", "south"]


# --- Detection unit-level ------------------------------------------------


def test_replication_is_inherited_through_a_join_chain() -> None:
    """A measure two hops out on the one side is still replicated."""
    yaml_text = """
version: 1.0
name: chain
dataObjects:
  Suppliers:
    code: suppliers
    schema: main
    columns:
      Supplier ID: {code: id, abstractType: string, primaryKey: true}
      Rating: {code: rating, abstractType: float}
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Product Supplier ID: {code: supplier_id, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Suppliers
        columnsFrom: [Product Supplier ID]
        columnsTo: [Supplier ID]
  Customers:
    code: customers
    schema: main
    columns:
      Customer ID: {code: id, abstractType: string, primaryKey: true}
      Age: {code: age, abstractType: int}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Sale Customer ID: {code: customer_id, abstractType: string}
      Region: {code: region, abstractType: string}
      Quantity: {code: quantity, abstractType: int}
      Bumped Qty: {code: "", abstractType: int, expression: "{Quantity} + 1"}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Sale Customer ID]
        columnsTo: [Customer ID]
dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
measures:
  Sold Quantity:
    resultType: int
    aggregation: sum
    expression: '{[Sales].[Quantity]}'
  Total Rating:
    resultType: float
    aggregation: sum
    expression: '{[Suppliers].[Rating]}'
"""
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Total Rating"]}},
        yaml_text,
    )
    assert "__ob_dedup_0" in result.sql
    assert '"Suppliers"."id" AS "__ob_k0"' in result.sql


def test_distinct_aggregate_over_the_one_side_stays_correct() -> None:
    """Two sales of ``p1`` in one region still count one product.

    Executed rather than asserted on the SQL: the aggregate is read over the
    deduplicated rows the products without a sale are added to (none here).
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute("INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',2)")

    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Product Count"]}}
    )
    assert [(r[0], int(r[1]), int(r[2])) for r in con.execute(result.sql).fetchall()] == [
        ("north", 3, 1)
    ]


def test_having_on_a_distinct_one_side_measure_is_allowed() -> None:
    """The pattern the TPC-H quickstart uses: HAVING on a COUNT DISTINCT of the parent."""
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Product Count"]},
            "having": [{"field": "Product Count", "op": "gt", "value": 1}],
        }
    )
    rows = [(r[0], int(r[1]), int(r[2])) for r in _sales_db().execute(result.sql).fetchall()]
    assert rows == [("north", 7, 2)]


def test_metric_over_a_distinct_one_side_measure_is_allowed() -> None:
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Quantity per Product"]}})
    rows = {r[0]: float(r[1]) for r in _sales_db().execute(result.sql).fetchall()}
    assert rows == {"north": 3.5, "south": 8.0}


def test_average_over_the_one_side_is_unweighted_by_sale_count() -> None:
    """ "Average customer age per category sold" — an AVG over the joined object.

    The flattened join weights each customer by how many times they bought,
    which answers a different (and rarely intended) question. Deduplicating on
    the customer key averages each distinct buyer once.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 110, 'tools')"
    )
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 20), ('c2', 50)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # c1 (20) buys three times, c2 (50) once — all in 'tools'.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',1),"
        " ('s3','p2','c1','north',1), ('s4','p2','c2','north',1)"
    )

    flattened = con.execute(
        "SELECT p.category, AVG(c.age) FROM sales s"
        " LEFT JOIN products p ON s.product_id = p.id"
        " LEFT JOIN customers c ON s.customer_id = c.id"
        " GROUP BY p.category"
    ).fetchone()
    # (20 + 20 + 20 + 50) / 4 — c1 counted once per purchase.
    assert flattened == ("tools", 27.5)

    result = _compile(
        {
            "select": {
                "dimensions": ["Category"],
                "measures": ["Sold Quantity", "Avg Customer Age"],
            }
        }
    )
    rows = con.execute(result.sql).fetchall()

    # (20 + 50) / 2 — each distinct buyer once.
    assert [(r[0], float(r[2])) for r in rows] == [("tools", 35.0)]


def test_a_one_side_measure_alone_reanchors_and_deduplicates() -> None:
    """ "Average customer age per category" asked on its own, with no other measure.

    Anchoring the base on the measure's own source picks 'Customers', which
    reaches nothing — so this used to fail with UNREACHABLE_REQUIRED_OBJECT.
    Resolution now re-anchors on the common root ('Sales'), and the measure is
    deduplicated exactly as it is when a sale-grain measure rides along.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 110, 'tools')"
    )
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 20), ('c2', 50)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',1),"
        " ('s3','p2','c1','north',1), ('s4','p2','c2','north',1)"
    )

    result = _compile({"select": {"dimensions": ["Category"], "measures": ["Avg Customer Age"]}})

    assert "__ob_dedup_0" in result.sql
    assert [(r[0], float(r[1])) for r in con.execute(result.sql).fetchall()] == [("tools", 35.0)]


def test_reanchoring_does_not_fire_for_multi_fact_queries() -> None:
    """CFL detection runs on the base object, so multi-fact keeps its original base."""
    yaml_text = """
version: 1.0
name: twofact
dataObjects:
  Customers:
    code: customers
    schema: main
    columns:
      Customer ID: {code: id, abstractType: string, primaryKey: true}
      Country: {code: country, abstractType: string}
  Orders:
    code: orders
    schema: main
    columns:
      Order ID: {code: id, abstractType: string, primaryKey: true}
      Order Customer ID: {code: customer_id, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer ID]
        columnsTo: [Customer ID]
  Shipments:
    code: shipments
    schema: main
    columns:
      Shipment ID: {code: id, abstractType: string, primaryKey: true}
      Shipment Customer ID: {code: customer_id, abstractType: string}
      Weight: {code: weight, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Shipment Customer ID]
        columnsTo: [Customer ID]
dimensions:
  Country: {dataObject: Customers, column: Country, resultType: string}
measures:
  Order Amount:
    resultType: float
    aggregation: sum
    expression: '{[Orders].[Amount]}'
  Shipment Weight:
    resultType: float
    aggregation: sum
    expression: '{[Shipments].[Weight]}'
"""
    result = _compile(
        {"select": {"dimensions": ["Country"], "measures": ["Order Amount", "Shipment Weight"]}},
        yaml_text,
    )
    assert result.explain is not None
    assert result.explain.planner == "CFL"
    assert "UNION ALL" in result.sql


# --- Review findings on the first cut of this pass -----------------------


def test_filter_reaching_outside_the_dedup_grain_is_applied_before_deduplicating() -> None:
    """A measure filter on another object gates the rows, not the aggregate.

    As ``CASE WHEN`` inside the aggregate, its predicate columns had to be
    projected for the CASE to evaluate, which put them in the DISTINCT: the
    rows collapsed to one per (grain, product, predicate value), and a product
    with two qualifying sales at different quantities counted twice. So it was
    refused. Applied to the rows before deduplicating, the DISTINCT stays one
    row per (grain, product) and the answer is exact.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 7, 'parts')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # North: p1 sells twice above 1 (counted once), p2 only at 1 (not at all).
    # South: p2 sells 5.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',2), ('s2','p1','c1','north',3),"
        " ('s3','p2','c1','north',1), ('s4','p2','c1','south',5)"
    )
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Big Sale Stock"]}}
    )
    rows = sorted((r[0], int(r[1]), int(r[2])) for r in con.execute(result.sql).fetchall())
    assert rows == [("north", 6, 100), ("south", 5, 7)]


def test_filter_on_the_dedup_object_itself_still_deduplicates() -> None:
    """Predicate columns on the dedup object are fixed by its key, so DISTINCT is safe."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 7, 'parts')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # p1 sells twice at different quantities — the case that breaks a filter
    # whose predicate reaches Sales.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',2), ('s2','p1','c1','north',3),"
        " ('s3','p2','c1','north',1)"
    )

    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Tools Stock"]}}
    )
    assert "__ob_dedup_0" in result.sql
    # Only p1 is 'tools', counted once despite two sales.
    assert [(r[0], int(r[2])) for r in con.execute(result.sql).fetchall()] == [("north", 100)]


def test_count_reads_zero_when_no_rows_match() -> None:
    """A group whose rows all miss the joined object has no product in it.

    COUNT over no rows is 0, not unknown. ``p1`` is never sold (both sales
    point at products that do not exist), so it is the NULL region's product.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # Every north sale points at a product that does not exist.
    con.execute(
        "INSERT INTO sales VALUES ('s1','ghost','c1','north',1), ('s2','ghost2','c1','north',1)"
    )

    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Products Count"]}}
    )
    assert sorted(((r[0], int(r[2])) for r in con.execute(result.sql).fetchall()), key=str) == [
        ("north", 0),
        (None, 1),
    ]


def test_sum_stays_null_when_no_rows_match() -> None:
    """Only counts read zero — SUM over an empty input is NULL in SQL."""
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Total Stock On Hand"]}}
    )
    assert 'COALESCE("__ob_dedup_0"."Total Stock On Hand"' not in result.sql


def test_order_by_a_computed_dimension_targets_main() -> None:
    """A computed column's ORDER BY is a whole expression tree, not a ColumnRef.

    Left unmapped it would reference ``Sales`` in an outer query whose FROM is
    only the CTEs, and the database would fail to bind it.
    """
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Bumped"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            },
            "orderBy": [{"field": "Bumped"}],
        }
    )
    assert 'ORDER BY "__ob_dedup_0"."Bumped" ASC' in result.sql
    assert '"Sales"."quantity" + 1 ASC' not in result.sql


def test_within_group_reaching_outside_the_dedup_grain_is_refused() -> None:
    """``withinGroup`` becomes the aggregate's ORDER BY, so its column is projected too.

    Same mechanism as an out-of-grain ``filters:`` predicate: the projected
    column joins the DISTINCT, so rows collapse to one per (grain, product,
    ordering value). A product with two sales at different quantities would be
    listed twice.
    """
    with pytest.raises(GrainDedupUnsupportedError, match="withinGroup clause references 'Sales'"):
        _compile(
            {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity", "Product List"]}}
        )


def test_within_group_on_the_dedup_object_itself_still_deduplicates() -> None:
    """Ordering by a column of the deduplicated object is fixed by its key, so it is safe."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 7, 'parts')")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # p1 sells twice at different quantities — what breaks an out-of-grain order.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',2), ('s2','p1','c1','north',3),"
        " ('s3','p2','c1','north',1)"
    )

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Ordered Product List"],
            }
        }
    )
    # Each product once, ordered by stock (p2=7 then p1=100) — not 'p2,p1,p1'.
    assert [r[2] for r in con.execute(result.sql).fetchall()] == ["p2,p1"]


def test_where_on_an_unreachable_object_re_anchors_instead_of_being_dropped() -> None:
    """A WHERE filter must not be silently discarded.

    WHERE filters resolve long after the base object is chosen, so the objects
    they name have to be collected up front — otherwise the base stays on the
    measure's own source, the filter's object is unreachable from it, and the
    filter is dropped downstream as "irrelevant to this query". The query then
    answers a different question than the one asked, with no error.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'), ('p2', 9.99, 7, 'parts')")
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 20), ('c2', 50), ('c3', 90)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # c1 and c2 buy tools; c3 buys parts only.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',1),"
        " ('s3','p1','c2','north',1), ('s4','p2','c3','north',1)"
    )

    result = _compile(
        {
            "select": {"dimensions": [], "measures": ["Avg Customer Age"]},
            "where": [{"field": "Category", "op": "=", "value": "tools"}],
        }
    )
    assert "category" in result.sql  # the filter survived into the SQL
    # Tools buyers are c1 (20) and c2 (50) — not the unfiltered (20+50+90)/3.
    assert [float(r[0]) for r in con.execute(result.sql).fetchall()] == [35.0]


def test_scalar_query_with_only_deduplicated_measures_returns_one_row() -> None:
    """With no dimensions and every measure deduplicated, ``main`` projects nothing.

    Left in place it degenerates to ``SELECT *`` over the base rows and
    multiplies the single scalar result, so it is dropped and the dedup CTE
    stands alone. The WHERE is what forces the join here — without it the
    measure is queried at its own grain and no dedup is needed.
    """
    result = _compile(
        {
            "select": {"dimensions": [], "measures": ["Avg Customer Age"]},
            "where": [{"field": "Category", "op": "=", "value": "tools"}],
        }
    )
    assert "__ob_dedup_0" in result.sql
    assert 'FROM "__ob_main" AS "__ob_main"' not in result.sql
    assert "SELECT\n  *" not in result.sql

    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools')")
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 20), ('c2', 60)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # c1 buys three times, c2 once — four base rows, one scalar answer.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',1),"
        " ('s3','p1','c1','north',1), ('s4','p1','c2','north',1)"
    )
    assert [float(r[0]) for r in con.execute(result.sql).fetchall()] == [40.0]


def test_static_model_filters_do_not_drive_re_anchoring() -> None:
    """Static filters are declared "apply where relevant", unlike a query WHERE.

    They must not pull the base towards a table the query never mentioned.
    """
    yaml_text = (
        MODEL_YAML
        + """
filters:
  - dataObject: Products
    column: Category
    operator: equals
    value: tools
"""
    )
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sold Quantity"]}}, yaml_text
    )
    assert result.resolved.fact_tables == ["Sales"]


def test_where_on_a_disconnected_object_is_refused_not_crashed() -> None:
    """Re-anchoring must not fire when nothing can reach the filter's object.

    ``find_common_root`` falls back to an undirected Steiner centre, which is a
    best effort rather than a guarantee — and used to raise ``NetworkXNoPath``
    outright when the required objects spanned disconnected components. The base
    stays put, and the filter it cannot honour is refused with a typed error
    rather than dropped: the unfiltered total is not the answer asked for.
    """
    yaml_text = """
version: 1.0
name: disconnected
dataObjects:
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Category: {code: category, abstractType: string}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Quantity: {code: quantity, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]
  Suppliers:
    code: suppliers
    schema: main
    columns:
      Supplier ID: {code: id, abstractType: string, primaryKey: true}
      Supplier Name: {code: name, abstractType: string}
dimensions:
  Category: {dataObject: Products, column: Category, resultType: string}
  Supplier Name: {dataObject: Suppliers, column: Supplier Name, resultType: string}
measures:
  Sold Quantity:
    resultType: int
    aggregation: sum
    expression: '{[Sales].[Quantity]}'
"""
    with pytest.raises(ResolutionError) as excinfo:
        _compile(
            {
                "select": {"dimensions": ["Category"], "measures": ["Sold Quantity"]},
                "where": [{"field": "Supplier Name", "op": "=", "value": "Acme"}],
            },
            yaml_text,
        )
    assert [e.code for e in excinfo.value.errors] == ["UNREACHABLE_FILTER_OBJECT"]


def test_total_on_a_base_grain_measure_composes_with_dedup() -> None:
    """``total`` only conflicts when it sits on a deduplicated measure.

    The totals pass runs after dedup and wraps its output in a ``base`` CTE, so
    a total on a base-grain measure never reaches into the dedup CTE. Refusing
    the whole query because some *other* measure carries ``total`` rejected work
    that composes correctly.
    """
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'),"
        " ('p2', 9.99, 110, 'tools'), ('p3', 5.0, 300, 'parts')"
    )
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',2),"
        " ('s3','p2','c2','north',4), ('s4','p3','c2','south',8)"
    )

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Grand Total Quantity", "Total Stock On Hand"],
            }
        }
    )
    assert "__ob_dedup_0" in result.sql
    assert "OVER ()" in result.sql

    rows = sorted((r[0], int(r[1]), int(r[2])) for r in con.execute(result.sql).fetchall())
    # The total is the window over every row (1+2+4+8); the stock is still
    # deduplicated per region, p1 counted once despite two sales.
    assert rows == [("north", 15, 210), ("south", 15, 300)]


def test_total_on_the_deduplicated_measure_uses_a_scalar_grain_dedup_cte() -> None:
    """``total: true`` on a deduplicated measure means "each source row once, overall".

    It cannot be a window over this pass's output: those per-group values belong
    to overlapping groups — a product sold in two regions is legitimately in
    both — so ``SUM(...) OVER ()`` would double count. The measure is instead
    aggregated in its own CTE deduplicated at *no* grain.
    """
    yaml_text = MODEL_YAML.replace(
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n",
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n    total: true\n",
    )
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'),"
        " ('p2', 9.99, 110, 'tools'), ('p3', 5.0, 300, 'parts')"
    )
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # p1 sells in BOTH regions, so it belongs to two groups.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p2','c1','north',1),"
        " ('s3','p1','c1','south',1), ('s4','p3','c1','south',1)"
    )

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            }
        },
        yaml_text,
    )
    assert "__ob_dedup_total_0" in result.sql
    assert "OVER ()" not in result.sql

    rows = sorted((r[0], int(r[2])) for r in con.execute(result.sql).fetchall())
    # 100 + 110 + 300, each product once. Summing the per-group values
    # (north 210 + south 400) would give 610.
    assert rows == [("north", 510), ("south", 510)]


@pytest.mark.parametrize(
    "grain",
    ["mode: FIXED\n      keepOnly: [Region]", "mode: RELATIVE\n      exclude: [Category]"],
    ids=["keepOnly", "exclude"],
)
def test_grain_override_on_a_deduplicated_measure(grain: str) -> None:
    """A grain override is deduplicated at its own grain: by region and
    category, the stock at the region's grain counts each product once per
    region (north 210, south 400), on every category row of it."""
    yaml_text = MODEL_YAML.replace(
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n",
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n"
        f"    grain:\n      {grain}\n",
    )
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Category"],
                "measures": ["Sold Quantity", "Total Stock On Hand"],
            }
        },
        yaml_text,
    )
    rows = sorted(
        (r[0], r[1], int(r[2]), int(r[3])) for r in _stock_db().execute(result.sql).fetchall()
    )
    assert rows == [
        ("north", "tools", 2, 210),
        ("south", "parts", 1, 400),
        ("south", "tools", 1, 400),
    ]


def test_grain_override_on_a_deduplicated_metric_component() -> None:
    """A metric over the stock and the stock at the region's grain: each
    category's share of its region, each product counted once per region."""
    yaml_text = MODEL_YAML.replace(
        "metrics:\n",
        "  Region Stock:\n    resultType: int\n    aggregation: sum\n"
        "    expression: '{[Products].[Stock On Hand]}'\n"
        "    grain:\n      mode: FIXED\n      keepOnly: [Region]\n"
        "metrics:\n  Share of Region Stock:\n"
        "    expression: '{[Total Stock On Hand]} / {[Region Stock]}'\n",
    )
    result = _compile(
        {"select": {"dimensions": ["Region", "Category"], "measures": ["Share of Region Stock"]}},
        yaml_text,
    )
    rows = sorted(
        (r[0], r[1], round(float(r[2]), 4)) for r in _stock_db().execute(result.sql).fetchall()
    )
    assert rows == [
        ("north", "tools", 1.0),
        ("south", "parts", round(300 / 400, 4)),
        ("south", "tools", round(100 / 400, 4)),
    ]


_FILTER_CONTEXT_METRICS = """  Region Stock:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    grain: {mode: FIXED, keepOnly: [Region]}
  Stock Total:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
    total: true
  Filtered Quantity:
    resultType: int
    aggregation: sum
    expression: '{[Sales].[Quantity]}'
    filterContext: {mode: FIXED}
metrics:
  Region Stock per Quantity:
    expression: '{[Region Stock]} / {[Filtered Quantity]}'
  Stock Total per Quantity:
    expression: '{[Stock Total]} / {[Filtered Quantity]}'
  Stock per Filtered Quantity:
    expression: '{[Total Stock On Hand]} / {[Filtered Quantity]}'
"""


@pytest.mark.parametrize(
    ("metric", "values"),
    [
        ("Stock per Filtered Quantity", (105, 300, 100)),
        ("Region Stock per Quantity", (105, 400, 400)),
        ("Stock Total per Quantity", (255, 510, 510)),
    ],
    ids=["query grain", "grain override", "total"],
)
def test_deduplicated_component_beside_a_filter_context_component(
    metric: str, values: tuple[int, int, int]
) -> None:
    """The filterContext pass splits the metric again and reads its other
    components from the query beneath, where a deduplicated one is a column of
    a dedup CTE: re-projecting its aggregate read ``Products``, out of scope.
    Quantity by region and category is 2, 1, 1."""
    yaml_text = MODEL_YAML.replace("metrics:\n", _FILTER_CONTEXT_METRICS, 1)
    result = _compile(
        {"select": {"dimensions": ["Region", "Category"], "measures": [metric]}}, yaml_text
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [r[:2] for r in rows] == [("north", "tools"), ("south", "parts"), ("south", "tools")]
    assert tuple(float(r[2]) for r in rows) == values


@pytest.mark.parametrize(
    "metric", ["Stock Share", "Stock per Grand Total", "Stock per Region Quantity"]
)
def test_a_deduplicated_metric_beside_a_filter_context_measure(metric: str) -> None:
    """Its total or grain override is this pass's, which the totals pass
    leaves alone: beside a filterContext measure it keeps its values, rather
    than having its components computed again from ``Products``."""
    yaml_text = MODEL_YAML.replace("metrics:\n", _FILTER_CONTEXT_METRICS, 1)

    def rows(measures: list[str]) -> list[tuple[object, ...]]:
        query = {"select": {"dimensions": ["Region", "Category"], "measures": measures}}
        return sorted(_stock_db().execute(_compile(query, yaml_text).sql).fetchall())

    assert [r[:3] for r in rows([metric, "Filtered Quantity"])] == rows([metric])


@pytest.mark.parametrize(
    "measures",
    [
        ["Average Quantity Total", "Total Stock On Hand"],
        ["Average Quantity Total", "Total Stock On Hand", "Filtered Quantity"],
    ],
    ids=["alone", "beside_a_filter_context"],
)
def test_an_averaged_total_beside_a_deduplicated_measure_is_refused(measures: list[str]) -> None:
    """The total of an average is divided from the sums and counts of its
    argument, which the deduplicated rows, finished values, no longer hold:
    built from them, the helpers were ``SUM(1)`` and ``COUNT(1)`` over
    ungrouped rows, and the database refused the query."""
    averaged = _FILTER_CONTEXT_METRICS.replace(
        "  Filtered Quantity:\n",
        "  Average Quantity Total:\n"
        "    resultType: float\n"
        "    aggregation: avg\n"
        "    expression: '{[Sales].[Quantity]}'\n"
        "    total: true\n"
        "  Filtered Quantity:\n",
        1,
    )
    yaml_text = MODEL_YAML.replace("metrics:\n", averaged, 1)

    with pytest.raises(
        GrainDedupUnsupportedError, match="an averaged total \\('Average Quantity Total'\\)"
    ):
        _compile(
            {"select": {"dimensions": ["Region", "Category"], "measures": measures}}, yaml_text
        )


@pytest.mark.parametrize(
    ("measures", "having", "kept"),
    [
        (["Region Stock per Quantity"], ("Region Stock per Quantity", "<", 60), ["south"]),
        (["Stock per Filtered Quantity"], ("Stock per Filtered Quantity", "<", 60), ["south"]),
        (["Stock Total per Quantity"], ("Stock Total per Quantity", "<", 115), ["north", "south"]),
        (
            ["Total Stock On Hand", "Filtered Quantity"],
            ("Filtered Quantity", ">=", 2),
            ["north", "south"],
        ),
    ],
    ids=["grain override", "query grain", "total", "filterContext measure"],
)
def test_having_on_a_filter_context_value_reads_the_final_value(
    measures: list[str], having: tuple[str, str, int], kept: list[str]
) -> None:
    """Filtered to tools, the south's query-filtered quantity is 1 but its
    filterContext quantity 2: a HAVING on the filterContext value, or on a
    metric over it, is applied by that pass to the final value, not by dedup
    beforehand to one over the query-filtered quantity (south 100, not 50)."""
    yaml_text = MODEL_YAML.replace("metrics:\n", _FILTER_CONTEXT_METRICS, 1)
    field, op, value = having
    result = _compile(
        {
            "select": {"dimensions": ["Region"], "measures": measures},
            "where": [{"field": "Category", "op": "=", "value": "tools"}],
            "having": [{"field": field, "op": op, "value": value}],
        },
        yaml_text,
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [r[0] for r in rows] == kept


@pytest.mark.parametrize(
    ("other", "kept"),
    [
        (("Region Stock", ">", 300), [("south", "parts"), ("south", "tools")]),
        (("Sold Quantity", ">=", 2), [("north", "tools")]),
    ],
    ids=["deduplicated measure", "base measure"],
)
def test_separate_having_predicates_beside_a_filter_context_metric(
    other: tuple[str, str, int], kept: list[tuple[str, str]]
) -> None:
    """A predicate on the filterContext metric and a separate one on another
    measure: dedup applies the second, the filterContext pass only the first,
    and neither is rebuilt as a HAVING over dedup's ungrouped output."""
    yaml_text = MODEL_YAML.replace("metrics:\n", _FILTER_CONTEXT_METRICS, 1)
    field, op, value = other
    result = _compile(
        {
            "select": {
                "dimensions": ["Region", "Category"],
                "measures": ["Region Stock per Quantity", "Region Stock", "Sold Quantity"],
            },
            "having": [
                {"field": "Region Stock per Quantity", "op": ">", "value": 0},
                {"field": field, "op": op, "value": value},
            ],
        },
        yaml_text,
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [r[:2] for r in rows] == kept


@pytest.mark.parametrize(
    ("dims", "measure", "rank", "kept"),
    [
        (["Region"], "Total Stock On Hand", "Stock Rank", [("south",)]),
        (
            ["Region", "Category"],
            "Region Stock",
            "Region Stock Rank",
            [("south", "parts"), ("south", "tools")],
        ),
    ],
    ids=["query grain", "grain override"],
)
def test_having_on_a_rank_over_a_deduplicated_measure(
    dims: list[str], measure: str, rank: str, kept: list[tuple[str, ...]]
) -> None:
    """``rank <= 1`` filters the ranked rows: applied by dedup beforehand it
    compared the stock itself with 1 and kept nothing."""
    yaml_text = MODEL_YAML.replace(
        "metrics:\n",
        _FILTER_CONTEXT_METRICS
        + "  Region Stock Rank:\n    type: window\n    windowFunction: dense_rank\n"
        "    measure: Region Stock\n    orderDirection: desc\n",
        1,
    )
    result = _compile(
        {
            "select": {"dimensions": dims, "measures": [measure, rank]},
            "having": [{"field": rank, "op": "<=", "value": 1}],
        },
        yaml_text,
    )
    rows = sorted(_stock_db().execute(result.sql).fetchall())
    assert [r[: len(dims)] for r in rows] == kept


def test_deduplicated_total_is_not_rewrapped_when_another_total_is_present() -> None:
    """The totals pass must treat dedup-handled measures as pass-through throughout.

    Excluding them only while collecting names is not enough: the outer
    projection re-tests each measure, so as soon as *another* measure pulls the
    totals pass in, the deduplicated scalar gets a second
    ``SUM(...) OVER ()`` wrapped around it — once per group row.
    """
    yaml_text = MODEL_YAML.replace(
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n",
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n    total: true\n",
    )
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute(
        "INSERT INTO products VALUES ('p1', 9.99, 100, 'tools'),"
        " ('p2', 9.99, 110, 'tools'), ('p3', 5.0, 300, 'parts')"
    )
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p2','c1','north',1),"
        " ('s3','p1','c1','south',1), ('s4','p3','c1','south',1)"
    )

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Grand Total Quantity", "Total Stock On Hand"],
            }
        },
        yaml_text,
    )
    # The base-grain total is a window; the deduplicated one is projected as-is.
    assert 'SUM("base"."Grand Total Quantity") OVER ()' in result.sql
    assert 'SUM("Total Stock On Hand") OVER ()' not in result.sql

    rows = sorted((r[0], int(r[1]), int(r[2])) for r in con.execute(result.sql).fetchall())
    # Stock is 510 (each product once), not 1020 (510 doubled by the second wrap).
    assert rows == [("north", 4, 510), ("south", 4, 510)]


def test_deduplicated_avg_total_alongside_another_total() -> None:
    """AVG totals take a separate path with sum/count helper columns.

    A deduplicated one must skip that path too, or the helpers are emitted for a
    measure whose value never passes through the base CTE.
    """
    yaml_text = MODEL_YAML.replace(
        "  Avg Customer Age:\n    resultType: float\n    aggregation: avg\n",
        "  Avg Customer Age:\n    resultType: float\n    aggregation: avg\n    total: true\n",
    )
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE products (id VARCHAR, list_price DOUBLE,"
        " stock_on_hand INTEGER, category VARCHAR)"
    )
    con.execute("INSERT INTO products VALUES ('p1', 9.99, 100, 'tools')")
    con.execute("CREATE TABLE customers (id VARCHAR, age INTEGER)")
    con.execute("INSERT INTO customers VALUES ('c1', 20), ('c2', 60)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, customer_id VARCHAR,"
        " region VARCHAR, quantity INTEGER)"
    )
    # c1 buys three times, c2 once — weighting by purchase would give 30, not 40.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','c1','north',1), ('s2','p1','c1','north',1),"
        " ('s3','p1','c1','north',1), ('s4','p1','c2','south',1)"
    )

    result = _compile(
        {
            "select": {
                "dimensions": ["Region"],
                "measures": ["Grand Total Quantity", "Avg Customer Age"],
            }
        },
        yaml_text,
    )
    assert "__sum" not in result.sql and "__count" not in result.sql
    rows = sorted((r[0], float(r[2])) for r in con.execute(result.sql).fetchall())
    assert rows == [("north", 40.0), ("south", 40.0)]


# --- composing with the aggregate-mode wrappers ---------------------------

CUMULATIVE_YAML = """\
version: 1.0
name: cw
dataObjects:
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Stock On Hand: {code: stock_on_hand, abstractType: int}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Sale Date: {code: sale_date, abstractType: date}
      Quantity: {code: quantity, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]
dimensions:
  Sale Month: {dataObject: Sales, column: Sale Date, resultType: date, timeGrain: month}
measures:
  Sold Quantity:
    resultType: int
    aggregation: sum
    dataType: "decimal(18, 2)"
    expression: '{[Sales].[Quantity]}'
  Total Stock On Hand:
    resultType: int
    aggregation: sum
    expression: '{[Products].[Stock On Hand]}'
metrics:
  Running Quantity:
    type: cumulative
    measure: Sold Quantity
    timeDimension: Sale Month
  Quantity Rank:
    type: window
    windowFunction: dense_rank
    measure: Sold Quantity
    orderDirection: desc
"""


def _cumulative_db() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("CREATE TABLE products (id VARCHAR, stock_on_hand INTEGER)")
    con.execute("INSERT INTO products VALUES ('p1', 100), ('p2', 110)")
    con.execute(
        "CREATE TABLE sales (id VARCHAR, product_id VARCHAR, sale_date DATE, quantity INTEGER)"
    )
    # p1 sells twice in January — the replication the dedup pass removes.
    con.execute(
        "INSERT INTO sales VALUES ('s1','p1','2024-01-05',1), ('s2','p1','2024-01-20',2),"
        " ('s3','p2','2024-02-10',4)"
    )
    return con


def test_cumulative_metric_composes_with_a_deduplicated_measure() -> None:
    """The wrapper must take the base measure by alias, not rebuild its aggregate.

    Re-deriving ``SUM("Sales"."quantity")`` into a CTE whose FROM is the dedup
    output fails to bind: the fact tables are no longer in scope there.
    """
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Running Quantity", "Total Stock On Hand"],
            }
        },
        CUMULATIVE_YAML,
    )
    # Taken by alias from the dedup output, wrapped in the measure's declared cast.
    assert '"__ob_main"."Running Quantity"' in result.sql
    assert 'AS "Sold Quantity"' in result.sql
    assert 'SUM("Sales"."quantity")' not in result.sql.split("cumulative_base")[-1]

    rows = _cumulative_db().execute(result.sql).fetchall()
    # Cumulative 1+2=3 then +4=7; stock counts p1 once in January despite two sales.
    assert [(int(r[1]), int(r[2])) for r in rows] == [(3, 100), (7, 110)]


def test_window_metric_composes_with_a_deduplicated_measure() -> None:
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Quantity Rank", "Total Stock On Hand"],
            }
        },
        CUMULATIVE_YAML,
    )
    assert "dense_rank" in result.sql.lower()

    rows = _cumulative_db().execute(result.sql).fetchall()
    # February (qty 4) outranks January (qty 3); stock stays deduplicated.
    assert sorted((int(r[1]), int(r[2])) for r in rows) == [(1, 110), (2, 100)]


_DEDUPLICATED_BASE_YAML = (
    CUMULATIVE_YAML
    + """  Running Stock:
    type: cumulative
    measure: Total Stock On Hand
    timeDimension: Sale Month
  Stock Rank:
    type: window
    windowFunction: dense_rank
    measure: Total Stock On Hand
    orderDirection: desc
"""
)


_DERIVED_OVER_WINDOW_YAML = (
    _DEDUPLICATED_BASE_YAML
    + """  Doubled Quantity Rank:
    expression: '{[Quantity Rank]} * 2'
  Doubled Stock Rank:
    expression: '{[Stock Rank]} * 2'
  Rank times Stock:
    expression: '{[Quantity Rank]} * {[Total Stock On Hand]}'
"""
)


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        # A derived metric over a window metric beside a deduplicated measure:
        # February sold more (4 to 3), so it ranks first.
        (["Doubled Quantity Rank", "Total Stock On Hand"], [(4, 100), (2, 110)]),
        # Over a window metric whose base measure is the deduplicated one:
        # January's stock is p1 once (100), so it ranks below February's 110.
        # Inflated to 200 it ranked first.
        (["Doubled Stock Rank"], [(4,), (2,)]),
        # And a formula reading a window and a deduplicated measure at once.
        (["Rank times Stock"], [(200,), (110,)]),
    ],
)
def test_a_derived_metric_over_a_window_metric_with_dedup(
    measures: list[str], expected: list[tuple[int, ...]]
) -> None:
    """The window pass computes such a metric over the dedup pass's output,
    where the fact tables are gone, so the dedup pass projects every input it
    reads by name: each window's base measure (deduplicated if it is) and the
    formula's other components."""
    result = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": measures}},
        _DERIVED_OVER_WINDOW_YAML,
    )
    rows = sorted(_cumulative_db().execute(result.sql).fetchall())
    assert [tuple(int(v) for v in row[1:]) for row in rows] == expected


def test_a_window_and_a_metric_over_it_share_one_base_column() -> None:
    """The window metric selected beside the metric over it: one base measure
    column, which PostgreSQL otherwise called ambiguous."""
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Stock Rank", "Doubled Stock Rank"],
            }
        },
        _DERIVED_OVER_WINDOW_YAML,
    )
    window_base = result.sql.split('"window_base" AS (')[1].split("FROM")[0]
    assert window_base.count('AS "Total Stock On Hand"') == 1
    rows = sorted(_cumulative_db().execute(result.sql).fetchall())
    assert [(int(r), int(d)) for _, r, d in rows] == [(2, 4), (1, 2)]


def test_a_carried_window_input_keeps_its_declared_cast() -> None:
    """Stock of 100.2 and 100.4 declared ``decimal(18, 0)`` ranks as two
    100s, tied: the metric over the rank reads the same (2 and 2), not a rank
    of the unrounded values."""
    yaml_text = _DERIVED_OVER_WINDOW_YAML.replace(
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n",
        "  Total Stock On Hand:\n    resultType: int\n    aggregation: sum\n"
        '    dataType: "decimal(18, 0)"\n',
    )
    assert yaml_text != _DERIVED_OVER_WINDOW_YAML
    con = _cumulative_db()
    con.execute("ALTER TABLE products ALTER stock_on_hand TYPE DOUBLE")
    con.execute("UPDATE products SET stock_on_hand = CASE id WHEN 'p1' THEN 100.2 ELSE 100.4 END")
    result = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": ["Doubled Stock Rank"]}},
        yaml_text,
    )
    assert [int(v) for _, v in sorted(con.execute(result.sql).fetchall())] == [2, 2]


def test_cumulative_over_a_deduplicated_base_measure() -> None:
    """The base measure is the deduplicated one, so it is split into its own CTE.

    The wrapper then windows over that column by alias, exactly as it does for a
    base measure the planner left in place.
    """
    result = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": ["Running Stock"]}},
        _DEDUPLICATED_BASE_YAML,
    )
    assert '"__ob_dedup_0"."Total Stock On Hand"' in result.sql

    rows = [(int(r[1])) for r in _cumulative_db().execute(result.sql).fetchall()]
    # January counts p1's stock once despite two sales: 100, then +110.
    assert rows == [100, 210]


def test_window_over_a_deduplicated_base_measure() -> None:
    result = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": ["Stock Rank"]}},
        _DEDUPLICATED_BASE_YAML,
    )
    rows = sorted(int(r[1]) for r in _cumulative_db().execute(result.sql).fetchall())
    # February's 110 outranks January's deduplicated 100.
    assert rows == [1, 2]


def test_filter_context_composes_with_a_deduplicated_measure() -> None:
    """It re-queries the fact under a *different* WHERE, which the dedup output
    cannot serve - that output has already applied the query's filters and
    aggregated, so there is no column to take by alias. It does not have to:
    the filterContext measure is planned as a scan of its own, which runs the
    dedup phase for itself, and this plan no longer counts it among what it has
    to deduplicate. The two rewrites end up in different CTEs.
    """
    yaml_text = CUMULATIVE_YAML.replace(
        "  Total Stock On Hand:\n",
        "  Unfiltered Quantity:\n"
        "    resultType: int\n"
        "    aggregation: sum\n"
        "    expression: '{[Sales].[Quantity]}'\n"
        "    filterContext:\n"
        "      mode: FIXED\n"
        "  Total Stock On Hand:\n",
        1,
    )
    result = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Unfiltered Quantity", "Total Stock On Hand"],
            }
        },
        yaml_text,
    )
    rows = sorted(
        (str(r[0])[:7], int(r[1]), int(r[2]))
        for r in _cumulative_db().execute(result.sql).fetchall()
    )
    # January counts p1's stock once despite two sales, and the quantities are
    # the same either way here - what matters is that both are computed at all.
    # In the select's order: the isolated measure, then the inline one.
    assert [(month, stock) for month, _, stock in rows] == [("2024-01", 100), ("2024-02", 110)]


def test_a_deduplicated_filter_context_measure_deduplicates_in_its_own_scan() -> None:
    """The scan is a query, so it goes through the phase that detects a measure
    on the *one* side of a replicating join - the one place in the compiler
    that used to plan a query without it."""
    yaml_text = CUMULATIVE_YAML.replace(
        "  Total Stock On Hand:\n",
        "  Unfiltered Stock:\n"
        "    resultType: int\n"
        "    aggregation: sum\n"
        "    expression: '{[Products].[Stock On Hand]}'\n"
        "    filterContext:\n"
        "      mode: FIXED\n"
        "  Total Stock On Hand:\n",
        1,
    )
    result = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": ["Unfiltered Stock"]}},
        yaml_text,
    )
    rows = sorted(
        (str(r[0])[:7], int(r[1])) for r in _cumulative_db().execute(result.sql).fetchall()
    )
    # 100, not 200: p1 is sold twice in January and its stock counts once.
    assert rows == [("2024-01", 100), ("2024-02", 110)]


def test_dedup_path_keeps_the_base_measure_data_type_cast() -> None:
    """Taking the column by alias must not drop its declared cast.

    The non-dedup path wraps the component in the measure's ``dataType`` cast.
    Re-aliasing without it silently widened the result: a measure declared
    ``decimal(18, 2)`` came back as a plain integer type once a deduplicated
    measure pulled the query onto the other branch. Asserted on the returned
    column type, because the values compare equal either way.
    """
    con = _cumulative_db()

    reference = _compile(
        {"select": {"dimensions": ["Sale Month"], "measures": ["Running Quantity"]}},
        CUMULATIVE_YAML,
    )
    with_dedup = _compile(
        {
            "select": {
                "dimensions": ["Sale Month"],
                "measures": ["Running Quantity", "Total Stock On Hand"],
            }
        },
        CUMULATIVE_YAML,
    )

    def column_type(sql: str) -> str:
        rel = con.sql(sql)
        return str(dict(zip(rel.columns, rel.types, strict=True))["Running Quantity"])

    assert "DECIMAL" in column_type(reference.sql)
    assert column_type(with_dedup.sql) == column_type(reference.sql)


# --- CFL cannot carry a withinGroup ordering ------------------------------

CFL_WITHIN_GROUP_YAML = """\
version: 1.0
name: cflwg
dataObjects:
  Calendar:
    code: calendar
    schema: main
    columns:
      Date Key: {code: datekey, abstractType: string, primaryKey: true}
      Month: {code: month, abstractType: int}
      Year: {code: year, abstractType: int}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Date Key: {code: datekey, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Sale Date Key]
        columnsTo: [Date Key]
  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Date Key: {code: datekey, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Return Date Key]
        columnsTo: [Date Key]
dimensions:
  Year: {dataObject: Calendar, column: Year, resultType: int}
measures:
  Sales Amount:
    resultType: float
    aggregation: sum
    expression: '{[Sales].[Amount]}'
  Return List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns: [{dataObject: Returns, column: Return ID}]
    withinGroup:
      column: {dataObject: Calendar, column: Month}
      order: ASC
"""


CFL_WRAPPED_YAML = (
    CFL_WITHIN_GROUP_YAML
    + """
metrics:
  Wrapped Return List: {dataType: string, expression: '{[Return List]}'}
  Return List Rank:
    type: window
    windowFunction: dense_rank
    measure: Return List
  Wrapped Rank: {dataType: string, expression: '{[Return List Rank]}'}
"""
)


# A sort key that is a *computed* column on an object nothing else in the query
# requires: the leg has to join it purely to project the ordering.
CFL_COMPUTED_ORDER_YAML = CFL_WITHIN_GROUP_YAML.replace(
    """  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Date Key: {code: datekey, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Return Date Key]
        columnsTo: [Date Key]
""",
    """  Reason:
    code: reason
    schema: main
    columns:
      Reason ID: {code: id, abstractType: string, primaryKey: true}
      Severity: {code: severity, abstractType: int}
      Sort Case:
        abstractType: int
        expression: 'CASE WHEN {[Reason].[Severity]} > 2 THEN 1 ELSE 0 END'
  Returns:
    code: returns
    schema: main
    columns:
      Return ID: {code: id, abstractType: string, primaryKey: true}
      Return Date Key: {code: datekey, abstractType: string}
      Reason Key: {code: reason_id, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Calendar
        columnsFrom: [Return Date Key]
        columnsTo: [Date Key]
      - joinType: many-to-one
        joinTo: Reason
        columnsFrom: [Reason Key]
        columnsTo: [Reason ID]
""",
).replace(
    """      column: {dataObject: Calendar, column: Month}""",
    """      column: {dataObject: Reason, column: Sort Case}""",
)


# LISTAGG ordered by the very column it aggregates.
CFL_SELF_ORDER_YAML = CFL_WITHIN_GROUP_YAML.replace(
    """      column: {dataObject: Calendar, column: Month}""",
    """      column: {dataObject: Returns, column: Return ID}""",
)


# Same shape, but the LISTAGG declares a non-default delimiter.
CFL_DELIMITER_YAML = CFL_WITHIN_GROUP_YAML.replace(
    """  Return List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns: [{dataObject: Returns, column: Return ID}]
    withinGroup:
      column: {dataObject: Calendar, column: Month}
      order: ASC
""",
    """  Piped Returns:
    resultType: string
    aggregation: listagg
    delimiter: " | "
    columns: [{dataObject: Returns, column: Return ID}]
""",
)


# The sort column sits on Sales, which is not reachable from Returns: both are
# facts hanging off Calendar, so the leg owning the measure cannot project it.
CFL_UNREACHABLE_ORDER_YAML = CFL_WITHIN_GROUP_YAML.replace(
    """    withinGroup:
      column: {dataObject: Calendar, column: Month}
      order: ASC
""",
    """    withinGroup:
      column: {dataObject: Sales, column: Amount}
      order: ASC
""",
).replace("  Return List:", "  Cross Ordered:")


# A model that declares the very name the sort-key column would like to use.
CFL_ALIAS_CLASH_YAML = (
    CFL_WITHIN_GROUP_YAML
    + """  Return List__wg:
    resultType: float
    aggregation: sum
    expression: '{[Sales].[Amount]}'
"""
)


# The same clash for the *other* internal alias: a multi-field measure's
# per-argument columns, whose first slot a declared measure has claimed.
CFL_FIELD_CLASH_YAML = CFL_WITHIN_GROUP_YAML.replace(
    """  Return List:
    resultType: string
    aggregation: listagg
    delimiter: ","
    columns: [{dataObject: Returns, column: Return ID}]
    withinGroup:
      column: {dataObject: Calendar, column: Month}
      order: ASC
""",
    """  Return Pairs:
    resultType: int
    aggregation: count_distinct
    columns:
      - {dataObject: Returns, column: Return ID}
      - {dataObject: Returns, column: Return Date Key}
  Return Pairs__f0:
    resultType: float
    aggregation: sum
    expression: '{[Sales].[Amount]}'
""",
)


# Two-column measures under CFL: a tuple count, a statistical aggregate whose
# arguments share one fact (plannable), and one whose arguments straddle two
# facts (not plannable) - each also wrapped in a metric.
CFL_WRAPPED_MULTI_FIELD_YAML = (
    CFL_FIELD_CLASH_YAML.replace(
        "      Return Date Key: {code: datekey, abstractType: string}",
        "      Return Date Key: {code: datekey, abstractType: string}\n"
        "      Qty: {code: qty, abstractType: float}\n"
        "      Cost: {code: cost, abstractType: float}\n"
        "      Double Qty:\n"
        "        abstractType: float\n"
        "        expression: '{[Returns].[Qty]} * 2'\n"
        "      One:\n"
        "        abstractType: int\n"
        "        expression: '1'",
    ).replace(
        """  Return Pairs__f0:
    resultType: float
    aggregation: sum
    expression: '{[Sales].[Amount]}'
""",
        """  Return Corr:
    resultType: float
    aggregation: corr
    columns:
      - {dataObject: Returns, column: Qty}
      - {dataObject: Returns, column: Cost}
  Cross Corr:
    resultType: float
    aggregation: corr
    columns:
      - {dataObject: Returns, column: Qty}
      - {dataObject: Sales, column: Amount}
  Cross Pairs:
    resultType: int
    aggregation: count_distinct
    columns:
      - {dataObject: Returns, column: Return ID}
      - {dataObject: Sales, column: Sale ID}
""",
    )
    + """metrics:
  Wrapped Pairs: {dataType: integer, expression: '{[Return Pairs]}'}
  Wrapped Corr: {dataType: double, expression: '{[Return Corr]}'}
  Wrapped Cross Corr: {dataType: double, expression: '{[Cross Corr]}'}
  Wrapped Cross Pairs: {dataType: integer, expression: '{[Cross Pairs]}'}
  Count Product: {dataType: integer, expression: '{[Sales Count]} * {[Returns Count]}'}
"""
)


def _corr_db() -> duckdb.DuckDBPyConnection:
    """Sales and Returns hanging off a shared calendar, with correlated columns."""
    con = duckdb.connect()
    con.execute("CREATE TABLE main.calendar(datekey VARCHAR, month INT, year INT)")
    con.execute("INSERT INTO main.calendar VALUES ('d1',3,2024),('d2',1,2024),('d3',5,2024)")
    con.execute("CREATE TABLE main.sales(id VARCHAR, datekey VARCHAR, amount DOUBLE)")
    con.execute("INSERT INTO main.sales VALUES ('s1','d1',10),('s2','d2',6),('s3','d3',4)")
    con.execute("CREATE TABLE main.returns(id VARCHAR, datekey VARCHAR, qty DOUBLE, cost DOUBLE)")
    con.execute(
        "INSERT INTO main.returns VALUES "
        "('rB','d1',1,2),('rA','d2',3,7),('rC','d1',5,9),('rD','d3',2,3),('rE','d3',8,11)"
    )
    return con


def test_a_metric_wrapping_an_ordered_measure_keeps_the_ordering_under_cfl() -> None:
    """A derived metric over an ordered measure is planned like the measure.

    The component is projected into the leg that owns it, sort key included, so
    the wrapper reads an ordered value rather than a rebuilt-unordered one.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Wrapped Return List"]}},
        CFL_WRAPPED_YAML,
    )
    assert '"Return List__wg"' in result.sql
    assert "ORDER BY" in result.sql


def test_a_derived_metric_over_a_window_metric_is_still_refused_under_cfl() -> None:
    """Unrelated to ordering: that combination has its own guard.

    Kept here because this shape used to be caught by the withinGroup refusal;
    it must keep failing now that the ordering itself is supported.
    """
    with pytest.raises(ResolutionError, match="window metric"):
        _compile(
            {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Wrapped Rank"]}},
            CFL_WRAPPED_YAML,
        )


def test_cfl_carries_an_ordered_aggregates_sort_key_through_the_union() -> None:
    """The leg owning the measure projects the sort key as a column of its own.

    The outer re-aggregation then orders by that column, so the multi-fact plan
    returns the same sequence as the single-fact one instead of an arbitrary
    order (which is what it did before, and why it used to refuse).
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
        CFL_WITHIN_GROUP_YAML,
    )
    # The sort key rides through the union under its own alias...
    assert '"Calendar"."month" AS "Return List__wg"' in result.sql
    # ...and the outer aggregate orders by it, not by the value column.
    assert '"composite_01"."Return List__wg"' in result.sql


def test_cfl_keeps_the_declared_listagg_delimiter() -> None:
    """The outer rebuild dropped ``separator``, silently falling back to ",".

    A measure declaring ``delimiter: " | "`` came back comma-separated as soon
    as another fact's measure joined the query.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Piped Returns"]}},
        CFL_DELIMITER_YAML,
    )
    assert "' | '" in result.sql


def test_cfl_projects_a_listagg_source_column_with_its_own_type() -> None:
    """LISTAGG's declared result type resolved to the numeric default.

    Treating it as a numeric aggregate cast the *source* column to that type,
    emitting ``CAST("Returns"."id" AS FLOAT)`` over a text column - SQL every
    engine rejects at execution. Any LISTAGG in a multi-fact query was broken.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
        CFL_WITHIN_GROUP_YAML,
    )
    assert "AS FLOAT" not in result.sql.upper()
    assert 'CAST("Returns"."id" AS VARCHAR) AS "Return List"' in result.sql


def test_cfl_refuses_an_ordering_its_own_leg_cannot_reach() -> None:
    """The residual case: the sort column sits on an unreachable object.

    The leg owning the measure has nothing to project, so the aggregate would
    come back arbitrarily ordered. That still refuses rather than reorders.
    """
    from orionbelt.compiler.cfl import WithinGroupNotSupportedInCFLError

    with pytest.raises(WithinGroupNotSupportedInCFLError, match="withinGroup"):
        _compile(
            {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Cross Ordered"]}},
            CFL_UNREACHABLE_ORDER_YAML,
        )


def test_cfl_joins_the_object_behind_a_computed_sort_key() -> None:
    """The sort key can be a computed column, whose object still needs joining.

    ``collect_table_refs`` walked only a handful of node types, so an expression
    expanding to ``CASE`` contributed no tables: the leg projected
    ``CASE WHEN "Reason"."severity" > 2 ...`` over a FROM that never joined
    ``Reason``, and the query failed at execution with
    ``Referenced table "Reason" not found``.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
        CFL_COMPUTED_ORDER_YAML,
    )
    assert '"Reason"."severity"' in result.sql
    assert '"main"."reason" AS "Reason"' in result.sql


@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse", "databricks"])
def test_cfl_self_ordering_listagg_compiles_on_array_sorting_dialects(dialect: str) -> None:
    """A self-ordering LISTAGG orders by the measure's own column, not a sort key.

    ClickHouse (``arraySort``) and Databricks (``sort_array``) can only order by
    the aggregated column and compare the two renderings textually, so pointing
    the outer ORDER BY at a separate ``__wg`` alias made them reject an aggregate
    their single-fact path supports.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
        CFL_SELF_ORDER_YAML,
        dialect,
    )
    # No redundant sort-key column: the value column is the sort key.
    assert "__wg" not in result.sql


def test_cfl_sort_key_alias_steps_aside_for_a_measure_that_owns_the_name() -> None:
    """``<measure>__wg`` is a legal measure name, so the sort key cannot assume it.

    Declaring ``Return List__wg`` alongside the ordered ``Return List`` used to
    put both in the same composite column - the user's ``SUM`` input in one leg,
    the sort key in the other - so the outer aggregate summed the sort key too
    and the ordering read whatever the sales leg happened to contribute.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return List__wg", "Return List"]}},
        CFL_ALIAS_CLASH_YAML,
    )
    # The declared measure keeps the name it asked for. The cast width is
    # deliberately not pinned here: a CFL leg aligns on a type that preserves
    # the input rather than the declared result type, and that is the subject
    # of test_cfl_union_alignment, not of this test.
    assert re.search(
        r'"Sales"\."amount"(?: AS [A-Z0-9_(), ]+\))? AS "Return List__wg"', result.sql
    ), result.sql
    # ...and the sort key moves out of its way, in the leg and in the outer ORDER BY.
    assert '"Calendar"."month" AS "Return List__wg_"' in result.sql
    assert 'ORDER BY "composite_01"."Return List__wg_"' in result.sql


def test_a_metric_wrapping_a_multi_field_measure_reads_the_columns_its_legs_projected() -> None:
    """The metric path must rebuild a multi-field aggregate the way the legs wrote it.

    A metric is planned by inlining its components' aggregates, and that inlining
    always took the single-column route: ``COUNT(DISTINCT "composite_01"."Return
    Pairs")``, over a column no leg projects, since a two-column measure is
    spread across one column per argument. DuckDB rejected it outright.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Wrapped Pairs"]}},
        CFL_WRAPPED_MULTI_FIELD_YAML,
    )
    assert '"composite_01"."Return Pairs__f0"' in result.sql
    assert '"composite_01"."Return Pairs__f1"' in result.sql
    # The column that never existed must not be referenced at all.
    assert '"composite_01"."Return Pairs"' not in result.sql


@pytest.mark.parametrize("measure", ["Return Corr", "Wrapped Corr"])
def test_a_two_column_statistic_matches_its_single_fact_value_under_cfl(measure: str) -> None:
    """CORR rides the union as a *pair* of columns, not a concatenated string.

    The legs already project one column per argument, so the outer query
    re-applies the aggregate over the pair. Rows the sibling leg contributes are
    NULL in both columns and these aggregates skip any row with a NULL argument,
    leaving exactly the row set the single-fact plan aggregates.

    Compared with a tolerance rather than bit-for-bit: the row *set* is identical
    but the union interleaves the padded rows, and floating-point summation is
    order-dependent, so the last couple of bits legitimately differ. A plan that
    read the wrong rows would be off by far more than this.
    """
    con = _corr_db()
    multi = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", measure]}},
        CFL_WRAPPED_MULTI_FIELD_YAML,
    )
    assert '"composite_01"."Return Corr__f0", "composite_01"."Return Corr__f1"' in multi.sql
    single = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return Corr"]}},
        CFL_WRAPPED_MULTI_FIELD_YAML,
    )
    # Year, Sales Amount, <statistic> vs Year, <statistic>
    assert con.execute(multi.sql).fetchall()[0][2] == pytest.approx(
        con.execute(single.sql).fetchall()[0][1], rel=1e-9
    )


@pytest.mark.parametrize(
    ("aggregation", "expected"),
    [
        ("corr", 0.9461176698163105),
        ("covar_pop", 8.08),
        ("covar_samp", 10.1),
        ("regr_slope", 0.6824324324324325),
        ("regr_intercept", -0.5675675675675681),
    ],
)
def test_every_two_column_statistic_survives_the_multi_fact_union(
    aggregation: str, expected: float
) -> None:
    """Not just CORR: the whole ``TWO_COLUMN_AGGREGATIONS`` family shares the path.

    The statistic is compared with a tolerance - see the sibling test for why the
    last bits are not reproducible - while the row shape and the plain ``SUM``
    riding alongside it are exact.
    """
    yaml_text = CFL_WRAPPED_MULTI_FIELD_YAML.replace(
        """  Return Corr:
    resultType: float
    aggregation: corr""",
        f"""  Return Corr:
    resultType: float
    aggregation: {aggregation}""",
    )
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return Corr"]}},
        yaml_text,
    )
    rows = _corr_db().execute(result.sql).fetchall()
    assert len(rows) == 1
    year, sales_amount, statistic = rows[0]
    assert (year, sales_amount) == (2024, Decimal("20.00"))
    assert statistic == pytest.approx(expected, rel=1e-9)


@pytest.mark.parametrize("dialect", ["duckdb", "postgres"])
@pytest.mark.parametrize(
    "second_argument",
    [
        pytest.param("{dataObject: Calendar, column: Month}", id="joined-column"),
        pytest.param("{dataObject: Returns, column: Double Qty}", id="computed-column"),
    ],
)
def test_a_leg_projects_every_argument_of_the_measure_it_owns(
    second_argument: str, dialect: str
) -> None:
    """Owning the measure means supplying all its arguments, not just own-table ones.

    The leg used to project an argument only when it was a bare column of the
    leg's own object, so ``corr(Returns.Qty, Calendar.Month)`` had its second
    argument NULL-padded *by the very leg that owns the measure*. A two-column
    statistic is NULL unless both arguments are present, so dialects that pad
    explicitly returned NULL silently and ``UNION ALL BY NAME`` ones failed to
    bind. The computed-column form is what ``Measure`` documents for
    per-argument transformations, so it has to work too.

    Both dialects run: they differ in exactly the mechanism at fault (explicit
    NULL padding vs ``UNION ALL BY NAME``).
    """
    yaml_text = CFL_WRAPPED_MULTI_FIELD_YAML.replace(
        "      - {dataObject: Returns, column: Cost}", f"      - {second_argument}"
    )
    con = _corr_db()
    multi = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return Corr"]}},
        yaml_text,
        dialect,
    )
    # The owning leg supplies the argument rather than padding it away.
    assert '"Return Corr__f1"' in multi.sql
    assert 'NULL AS "Return Corr__f1"' not in multi.sql.replace("CAST(", "")
    single = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return Corr"]}}, yaml_text, dialect
    )
    statistic = con.execute(multi.sql).fetchall()[0][2]
    assert statistic is not None
    assert statistic == pytest.approx(con.execute(single.sql).fetchall()[0][1], rel=1e-9)


@pytest.mark.parametrize("dialect", ["duckdb", "postgres"])
@pytest.mark.parametrize(
    "second_argument",
    [
        pytest.param("{dataObject: Calendar, column: Month}", id="joined-column"),
        # A computed column that reads no column at all: its resolved expression
        # is a literal, so it has no table references to test reachability with.
        # Requiring at least one reference dropped it from the owning leg just as
        # surely as the own-object rule dropped a joined one.
        pytest.param("{dataObject: Returns, column: One}", id="constant-column"),
    ],
)
def test_a_tuple_count_also_reads_an_argument_its_leg_owns(
    second_argument: str, dialect: str
) -> None:
    """The same defect, on the path that predates two-column statistics.

    ``count_distinct(Returns.[Return ID], Calendar.Month)`` had its second
    argument padded away by its own leg, so the outer concat counted tuples with
    a NULL half and the count came back 0.
    """
    yaml_text = CFL_WRAPPED_MULTI_FIELD_YAML.replace(
        "      - {dataObject: Returns, column: Return Date Key}",
        f"      - {second_argument}",
    )
    con = _corr_db()
    # PostgreSQL's, which its SQL reads a tuple's text with.
    con.execute("CREATE TYPE JSONB AS JSON; CREATE MACRO to_jsonb(x) AS to_json(x)")
    multi = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return Pairs"]}},
        yaml_text,
        dialect,
    )
    single = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return Pairs"]}}, yaml_text, dialect
    )
    assert con.execute(multi.sql).fetchall()[0][2] == con.execute(single.sql).fetchall()[0][1]


@pytest.mark.parametrize(
    ("measure", "carrier", "aggregation"),
    [
        ("Cross Corr", "Cross Corr", "corr"),
        ("Wrapped Cross Corr", "Cross Corr", "corr"),
        ("Cross Pairs", "Cross Pairs", "count_distinct"),
        ("Wrapped Cross Pairs", "Cross Pairs", "count_distinct"),
    ],
)
def test_a_multi_column_aggregate_straddling_two_facts_is_refused(
    measure: str, carrier: str, aggregation: str
) -> None:
    """The one case no outer expression can rescue, reachable directly or via a metric.

    UNION ALL stacks the facts, so a leg supplies one column and NULL-pads the
    rest: no row ever carries a complete set. A statistic then returns NULL
    having seen no pairs, and a tuple count concatenates a NULL into every row
    and returns 0 - a confidently wrong answer, which is worse than an error and
    is why the count is refused rather than left to compile.

    The metric form used to walk straight past this guard, which only looked at
    directly selected measures.
    """
    with pytest.raises(UnsupportedAggregationForCFLError) as excinfo:
        _compile(
            {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", measure]}},
            CFL_WRAPPED_MULTI_FIELD_YAML,
        )
    # Names the measure that actually carries the aggregate, not the wrapper.
    assert excinfo.value.measure_name == carrier
    assert excinfo.value.aggregation == aggregation


def test_a_metric_over_per_fact_measures_is_the_cross_fact_route_that_works() -> None:
    """What the refusal points users at, and why it is not the same question.

    A metric never needs the two facts in one row: each component aggregates
    inside its own leg and only the scalars meet, in the outer query. So
    combining facts at the *aggregate* level works where pairing their rows
    cannot. (This is the Cartesian count, not a count of observed pairs - a
    different question, which is the honest answer to that one.)
    """
    con = _corr_db()  # 3 sales rows, 5 returns rows
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Count Product"]}},
        CFL_WRAPPED_MULTI_FIELD_YAML,
    )
    assert con.execute(result.sql).fetchall() == [(2024, 15)]


def test_cfl_multi_field_alias_steps_aside_for_a_measure_that_owns_the_name() -> None:
    """Same clash, other internal alias: a multi-field measure's ``__f`` columns.

    ``Return Pairs__f0`` declared next to the two-column ``Return Pairs`` used to
    land in the same composite column as the count's first argument, so DuckDB
    rejected the query outright (``SUM(VARCHAR)``) - the sales leg contributed a
    decimal and the returns leg a text ID.
    """
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return Pairs__f0", "Return Pairs"]}},
        CFL_FIELD_CLASH_YAML,
    )
    assert re.search(
        r'"Sales"\."amount"(?: AS [A-Z0-9_(), ]+\))? AS "Return Pairs__f0"', result.sql
    ), result.sql
    assert '"Returns"."id" AS "Return Pairs__f0_"' in result.sql
    assert '"composite_01"."Return Pairs__f0_"' in result.sql


def test_cross_column_listagg_order_raises_a_domain_error_not_a_value_error() -> None:
    """Dialects that cannot express it must surface a 422-shaped domain error.

    A bare ``ValueError`` out of codegen would surface as a 500.
    """
    from orionbelt.dialect.base import CrossColumnOrderNotSupportedError

    with pytest.raises(CrossColumnOrderNotSupportedError) as excinfo:
        _compile(
            {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
            CFL_WITHIN_GROUP_YAML,
            "clickhouse",
        )
    assert excinfo.value.dialect == "clickhouse"
    assert excinfo.value.aggregation == "listagg"


def test_cfl_ordered_aggregate_matches_the_single_fact_result() -> None:
    """Execute both plans: the sequence must be identical.

    This is the assertion the refusal existed to avoid getting wrong - right
    values, wrong sequence - so it is checked against a real engine.
    """
    con = duckdb.connect()
    con.execute("CREATE TABLE calendar (datekey VARCHAR, month INTEGER, year INTEGER)")
    con.execute("INSERT INTO calendar VALUES ('d1', 3, 2024), ('d2', 1, 2024), ('d3', 2, 2024)")
    con.execute("CREATE TABLE sales (id VARCHAR, datekey VARCHAR, amount DOUBLE)")
    con.execute("INSERT INTO sales VALUES ('s1','d1',10.0)")
    con.execute("CREATE TABLE returns (id VARCHAR, datekey VARCHAR)")
    # Insertion order deliberately disagrees with month order, so an unordered
    # rebuild returns r1,r2,r3 while the declared ASC ordering is r2,r3,r1.
    con.execute("INSERT INTO returns VALUES ('r1','d1'), ('r2','d2'), ('r3','d3')")

    star = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return List"]}},
        CFL_WITHIN_GROUP_YAML,
    )
    cfl = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Sales Amount", "Return List"]}},
        CFL_WITHIN_GROUP_YAML,
    )
    star_rows = con.execute(star.sql).fetchall()
    cfl_rows = con.execute(cfl.sql).fetchall()

    assert star_rows == [(2024, "r2,r3,r1")]
    # Same sequence out of the multi-fact plan, alongside the other fact's measure.
    assert [(row[0], row[2]) for row in cfl_rows] == star_rows


def test_the_same_measure_keeps_its_ordering_on_the_single_fact_path() -> None:
    """Only the multi-fact plan is affected; the star path orders correctly."""
    result = _compile(
        {"select": {"dimensions": ["Year"], "measures": ["Return List"]}},
        CFL_WITHIN_GROUP_YAML,
    )
    assert "ORDER BY" in result.sql
    assert '"Calendar"."month"' in result.sql


# --- withinGroup objects must be joined -----------------------------------

WITHIN_GROUP_YAML = """\
version: 1.0
name: wg
dataObjects:
  Products:
    code: products
    schema: main
    columns:
      Product ID: {code: id, abstractType: string, primaryKey: true}
      Stock On Hand: {code: stock_on_hand, abstractType: int}
  Sales:
    code: sales
    schema: main
    columns:
      Sale ID: {code: id, abstractType: string, primaryKey: true}
      Sale Product ID: {code: product_id, abstractType: string}
      Region: {code: region, abstractType: string}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Sale Product ID]
        columnsTo: [Product ID]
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


def test_within_group_object_is_joined() -> None:
    """``withinGroup`` becomes the aggregate's ORDER BY, so its object must resolve.

    It was never added to the query's required objects, so the compiler emitted
    ``ORDER BY "Products"."stock_on_hand"`` over a FROM containing only
    ``sales`` - valid-looking SQL that every engine rejects at execution with
    ``Referenced table "Products" not found``.
    """
    con = duckdb.connect()
    con.execute("CREATE TABLE products (id VARCHAR, stock_on_hand INTEGER)")
    con.execute("INSERT INTO products VALUES ('p1', 100), ('p2', 7)")
    con.execute("CREATE TABLE sales (id VARCHAR, product_id VARCHAR, region VARCHAR)")
    con.execute("INSERT INTO sales VALUES ('s1','p1','north'), ('s2','p2','north')")

    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sale List"]}}, WITHIN_GROUP_YAML
    )
    assert '"main"."products" AS "Products"' in result.sql

    # p2 (stock 7) sorts before p1 (stock 100).
    assert con.execute(result.sql).fetchall() == [("north", "s2,s1")]


def test_within_group_object_does_not_become_a_fact_table() -> None:
    """It is a join requirement, not a source: it must not enter CFL detection."""
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sale List"]}}, WITHIN_GROUP_YAML
    )
    assert result.resolved.fact_tables == ["Sales"]
    assert result.explain is not None
    assert result.explain.planner == "Star Schema"


# --- Mixed-grain fan-out warning ---------------------------------------


def _warning_codes(result: CompilationResult) -> list[str]:
    return [w.code for w in result.warnings]


def test_a_measure_mixing_base_grain_and_replicated_columns_warns() -> None:
    """The extended-price shape is legal and stays legal, but it is flagged.

    ``{[Sales].[Quantity]} * {[Products].[List Price]}`` reads a base-grain
    column and one from an object the join replicates. Evaluated per base row
    that is exactly right for a per-unit rate, and exactly wrong for a column
    carrying the replicated row's own magnitude. The declarations do not say
    which, so this warns instead of refusing - refusing would forbid extended
    price, which is the pattern the shape exists for.
    """
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Sales Value"]}})
    assert "FAN_TRAP_RISK" in _warning_codes(result)


def test_the_query_can_declare_the_duplication_intended() -> None:
    """``allowFanOut`` on the query silences it, and changes nothing else.

    There is no rewrite to opt out of here - unlike the dedup pass, where the
    same flag skips a real transformation - so the SQL has to be identical.
    """
    query = {"select": {"dimensions": ["Region"], "measures": ["Sales Value"]}}
    warned = _compile(query)
    silenced = _compile({**query, "allowFanOut": True})
    assert "FAN_TRAP_RISK" in _warning_codes(warned)
    assert "FAN_TRAP_RISK" not in _warning_codes(silenced)
    assert warned.sql == silenced.sql


def test_a_multiplicity_safe_aggregation_is_not_flagged() -> None:
    """``MIN`` / ``MAX`` read the same answer off duplicated rows, so they are silent.

    ``AVG`` is deliberately not in that set: an average over replicated rows is
    weighted by the replication, so it is as exposed as ``SUM``.
    """
    safe = MODEL_YAML.replace(
        """  Sales Value:
    resultType: float
    aggregation: sum""",
        """  Sales Value:
    resultType: float
    aggregation: max""",
    )
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Sales Value"]}}, safe)
    assert "FAN_TRAP_RISK" not in _warning_codes(result)


def test_a_wholly_replicated_measure_is_left_to_the_dedup_pass() -> None:
    """One warning per problem: a fully replicated measure is dedup's to report.

    It gets the rewrite and its own message about overlapping groups; adding
    this one on top would describe the same rows twice.
    """
    result = _compile({"select": {"dimensions": ["Region"], "measures": ["Total Stock On Hand"]}})
    messages = [w.message for w in result.warnings if w.code == "FAN_TRAP_RISK"]
    assert messages, result.warnings
    assert all("read both a base-grain column" not in m for m in messages)


def test_the_mixed_grain_warning_covers_metric_components() -> None:
    """A metric inlines its components, so it compiles the same duplicated rows.

    Selecting the measure warned; selecting a metric over it did not, while
    emitting the identical expression.
    """
    yaml_text = (
        MODEL_YAML.rstrip()
        + "\n  Sales Value Plus One: {dataType: double, expression: '{[Sales Value]} + 1'}\n"
    )
    result = _compile(
        {"select": {"dimensions": ["Region"], "measures": ["Sales Value Plus One"]}}, yaml_text
    )
    assert "FAN_TRAP_RISK" in _warning_codes(result)
