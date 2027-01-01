# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Reaggregate metrics compiled and run on each of the eight engines.

``tests/integration/test_reaggregate_execution.py`` checks the arithmetic on
DuckDB. The two-stage plan leans on things each engine spells its own way: the
NULL-safe join back to the query grain, the CROSS JOIN when there is no
dimension, the cast of the second-stage result, the HAVING wrapper, and the
exact integer AVG, which takes a different route on almost every engine. So
the same answers, worked out by hand, are asserted on all of them. A ``per``
with a time grain adds each engine's truncation, beside the query's own bucket
of the same date. Beside each of the other wrappers - a total, a filterContext,
a cumulative, period-over-period and window metric - the reaggregate pass wraps
what they built, which each engine has to accept as one query. A reaggregate
metric over another one nests the inner metric's stages in its first. A
metric's ``having`` is its first stage's HAVING, and a country it empties
reads 0 for ``count`` through the outer COALESCE. A ``median`` or percentile
second stage is each engine's exact rendering over the first stage's values.
A ``population: dimension`` metric lists its members from their own table and
joins each to its first-stage value, a member without rows at its default.

The rows are built per engine rather than read from the corpus seed: the seed
has no NULL group and no integers past a double's mantissa, and Dremio has no
seed at all.

Per customer:  DE c1 = 10 + 20 = 30, DE c2 = 50, DE c7 = 1,
               FR c3 = 5, FR c6 = 1000,
               NULL c4 = 7 + 3 = 10, NULL c5 = 30.
Per day:       Jan 5 = 30, Jan 20 = 50 + 5 = 55,
               Feb 3 = 1 + 1000 = 1001, Feb 10 = 10, Feb 28 = 30.
"""

from __future__ import annotations

import contextlib
from decimal import Decimal
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.base import UnsupportedAggregationError
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryFilter, QueryObject, QueryOrderBy, QuerySelect
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from ._seed import SCHEMA as SEED_SCHEMA
from .conftest import VendorTarget

pytestmark = pytest.mark.docker

ORDERS = "reagg_orders"
SHIPMENTS = "reagg_shipments"
CUSTOMERS = "reagg_customers"

#: Where each engine keeps the tables. The containers use their connection's
#: default; the cloud engines the seeded schema; Dremio its writable scratch.
SCHEMAS = {
    "bigquery": SEED_SCHEMA,
    "snowflake": SEED_SCHEMA,
    "databricks": SEED_SCHEMA,
    "dremio": "$scratch",
}

#: (string, double, bigint, date) as each engine spells them in a CAST.
TYPES: dict[str, tuple[str, str, str, str]] = {
    "duckdb": ("VARCHAR", "DOUBLE", "BIGINT", "DATE"),
    "mssql": ("NVARCHAR(400)", "FLOAT", "BIGINT", "DATE"),
    "postgres": ("TEXT", "DOUBLE PRECISION", "BIGINT", "DATE"),
    "mysql": ("CHAR(8)", "DOUBLE", "SIGNED", "DATE"),
    "clickhouse": ("Nullable(String)", "Float64", "Int64", "Date"),
    "snowflake": ("VARCHAR", "DOUBLE", "BIGINT", "DATE"),
    "bigquery": ("STRING", "FLOAT64", "INT64", "DATE"),
    "databricks": ("STRING", "DOUBLE", "BIGINT", "DATE"),
    "dremio": ("VARCHAR", "DOUBLE", "BIGINT", "DATE"),
    "oracle": ("VARCHAR2(40)", "BINARY_DOUBLE", "NUMBER(19)", "DATE"),
}

ORDER_ROWS: list[tuple[str, str | None, int, str]] = [
    ("c1", "DE", 10, "2026-01-05"),
    ("c1", "DE", 20, "2026-01-05"),
    ("c2", "DE", 50, "2026-01-20"),
    ("c7", "DE", 1, "2026-02-03"),
    ("c3", "FR", 5, "2026-01-20"),
    ("c6", "FR", 1000, "2026-02-03"),
    ("c4", None, 7, "2026-02-10"),
    ("c4", None, 3, "2026-02-10"),
    ("c5", None, 30, "2026-02-28"),
]

#: One row per customer, so every first-stage aggregate answers that row's
#: value; a floating-point AVG of the two answers 9007199254740989.44.
SHIPMENT_ROWS: list[tuple[str, int]] = [("a", 9007199254740991), ("b", 9007199254740990)]

#: Every customer, with c8 (DE) and c9 (no country) that never ordered.
CUSTOMER_ROWS: list[tuple[str, str | None]] = [
    ("c1", "DE"),
    ("c2", "DE"),
    ("c7", "DE"),
    ("c8", "DE"),
    ("c3", "FR"),
    ("c6", "FR"),
    ("c4", None),
    ("c5", None),
    ("c9", None),
]

MODEL_YAML = """
version: "1.0"
name: reaggregate_vendor
dataObjects:
  Orders:
    code: {orders}
    schema: '{schema}'
    columns:
      Customer: {{code: customer_id, abstractType: string}}
      Country: {{code: country, abstractType: string}}
      Amount: {{code: amount, abstractType: decimal}}
      Order Date: {{code: order_date, abstractType: date}}
    joins:
      - {{joinType: many-to-one, joinTo: Customers, columnsFrom: [Customer], columnsTo: [Customer]}}
  Customers:
    code: {customers}
    schema: '{schema}'
    columns:
      Customer: {{code: customer_id, abstractType: string}}
      Country: {{code: country, abstractType: string}}
  Shipments:
    code: {shipments}
    schema: '{schema}'
    columns:
      Customer: {{code: customer_id, abstractType: string}}
      Units: {{code: units, abstractType: int}}
dimensions:
  Customer: {{dataObject: Orders, column: Customer, resultType: string}}
  Country: {{dataObject: Orders, column: Country, resultType: string}}
  Order Date: {{dataObject: Orders, column: Order Date, resultType: date}}
  Order Month: {{dataObject: Orders, column: Order Date, resultType: date, timeGrain: month}}
  Shipment Customer: {{dataObject: Shipments, column: Customer, resultType: string}}
  Member: {{dataObject: Customers, column: Customer, resultType: string}}
  Member Country: {{dataObject: Customers, column: Country, resultType: string}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
  Revenue or Zero:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    defaultValue: 0
  Last Customer:
    columns: [{{dataObject: Orders, column: Customer}}]
    aggregation: max
  Largest Order:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: max
  Largest Order or 99:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: max
    defaultValue: 99
  Revenue Total:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    total: true
  Revenue All Countries:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    filterContext: {{mode: RELATIVE, exclude: [Country]}}
  Revenue All Dates:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    grain: {{mode: RELATIVE, exclude: [Order Date]}}
  Country Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    grain: {{mode: FIXED, include: [Country]}}
  Units Sum:
    columns: [{{dataObject: Shipments, column: Units}}]
    resultType: int
    aggregation: sum
  Units Min:
    columns: [{{dataObject: Shipments, column: Units}}]
    resultType: int
    aggregation: min
metrics:
  Avg Revenue per Customer:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
  Best Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: max
  Customers:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: count
  Median Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: median
  Median Month Avg Customer:
    type: reaggregate
    measure: Avg Revenue per Customer
    per: [Order Month]
    aggregation: median
  Lower Quartile Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: percentile_cont
    percentile: 0.25
  Lower Quartile Customer Observed:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: percentile_disc
    percentile: 0.25
  Prior Month Avg Customer:
    type: window
    measure: Avg Revenue per Customer
    windowFunction: lag
    timeDimension: Order Month
    offset: 1
  Running Avg Customer:
    type: cumulative
    measure: Avg Revenue per Customer
    timeDimension: Order Month
    cumulativeType: sum
  Avg Customer Rank:
    type: window
    measure: Avg Revenue per Customer
    windowFunction: rank
  Avg Customer Change:
    expression: '{{[Avg Revenue per Customer]}} - {{[Prior Month Avg Customer]}}'
  First Month Revenue:
    type: reaggregate
    measure: Revenue
    per: [Order Month]
    aggregation: first
  Last Month Revenue:
    type: reaggregate
    measure: Revenue
    per: [Order Month]
    aggregation: last
  Median Orders per Customer:
    type: reaggregate
    measure: Orders Count
    per: [Customer]
    aggregation: median
  Avg Country Median Orders:
    type: reaggregate
    measure: Median Orders per Customer
    per: [Country]
    aggregation: avg
  Avg Orders per Customer:
    type: reaggregate
    measure: Orders Count
    per: [Customer]
    aggregation: avg
  Avg Revenue Share:
    expression: '{{[Avg Revenue per Customer]}} / {{[Revenue]}}'
  Avg Daily Revenue:
    type: reaggregate
    measure: Revenue
    per: ['Order Date:day']
    aggregation: avg
  Avg Monthly Revenue:
    type: reaggregate
    measure: Revenue
    per: ['Order Date:month']
    aggregation: avg
  Avg Revenue per Month and Day:
    type: reaggregate
    measure: Revenue
    per: ['Order Date:month', 'Order Date:day']
    aggregation: avg
  Named Customers:
    type: reaggregate
    measure: Last Customer
    per: [Customer]
    aggregation: count
  Named Customers Doubled:
    expression: '{{[Named Customers]}} * 2'
  Smallest Customer Peak:
    type: reaggregate
    measure: Largest Order
    per: [Customer]
    aggregation: min
  Smallest Customer Peak Doubled:
    expression: '{{[Smallest Customer Peak]}} * 2'
  Avg Customer Grand Total:
    type: reaggregate
    measure: Revenue Total
    per: [Customer]
    aggregation: avg
  Customers Country Revenue:
    type: reaggregate
    measure: Country Revenue
    per: [Customer]
    aggregation: sum
  Revenue Total Doubled:
    expression: '{{[Revenue Total]}} * 2'
  Peak Day All Countries:
    type: reaggregate
    measure: Revenue All Countries
    per: ['Order Date:day']
    aggregation: max
  Avg Daily Best Customer:
    type: reaggregate
    measure: Best Customer Revenue
    per: ['Order Date:day']
    aggregation: avg
  Avg Daily Best Customer Doubled:
    expression: '{{[Avg Daily Best Customer]}} * 2'
  Peak Country Daily Best Customer:
    type: reaggregate
    measure: Avg Daily Best Customer
    per: [Country]
    aggregation: max
  Best Customer Revenue 2:
    type: reaggregate
    measure: Best Customer Revenue
    per: [Customer]
    aggregation: max
  Best Customer Revenue 3:
    type: reaggregate
    measure: Best Customer Revenue 2
    per: [Customer]
    aggregation: max
  Best Customer Revenue 4:
    type: reaggregate
    measure: Best Customer Revenue 3
    per: [Customer]
    aggregation: max
  Best Customer Revenue 5:
    type: reaggregate
    measure: Best Customer Revenue 4
    per: [Customer]
    aggregation: max
  Repeat Customers:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: count
    having: [{{field: Orders Count, op: '>=', value: 2}}]
  Repeat Customers Text:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: count
    dataType: string
    having: [{{field: Orders Count, op: '>=', value: 2}}]
  Avg Repeat Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
    having: [{{field: Orders Count, op: '>=', value: 2}}]
  Avg Mid Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
    having: [{{field: Revenue, op: between, value: [5, 50]}}]
  Peak Repeat Day:
    type: reaggregate
    measure: Avg Repeat Customer Revenue
    per: ['Order Date:day']
    aggregation: max
  Avg Revenue per Member:
    type: reaggregate
    measure: Revenue or Zero
    per: [Member]
    aggregation: avg
    population: dimension
  Peak Month Revenue per Member:
    type: reaggregate
    measure: Avg Revenue per Member
    per: ['Order Date:month']
    aggregation: max
  Avg Revenue per Member Seen:
    type: reaggregate
    measure: Revenue
    per: [Member]
    aggregation: avg
    population: dimension
  Peak Customer Order:
    type: reaggregate
    measure: Largest Order
    per: [Customer]
    aggregation: max
  Closing Amount:
    type: reaggregate
    measure: Largest Order
    per: [Member]
    aggregation: sum
    population: dimension
    carryForward: true
  Members:
    type: reaggregate
    measure: Orders Count
    per: [Member]
    aggregation: count
    population: dimension
  Min Orders per Member:
    type: reaggregate
    measure: Orders Count
    per: [Member]
    aggregation: min
    population: dimension
  Running Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Month
  Avg Monthly Running Revenue:
    type: reaggregate
    measure: Running Revenue
    per: [Order Month]
    aggregation: avg
  Avg Daily Running Revenue:
    type: reaggregate
    measure: Running Revenue
    per: ['Order Month:day', Order Month]
    aggregation: avg
  Months Running Revenue:
    type: reaggregate
    measure: Running Revenue
    per: ['Order Month:year', Order Month]
    aggregation: count
  Revenue MoM:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      timeDimension: Order Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
  Revenue Rank:
    type: window
    measure: Revenue
    windowFunction: rank
    orderDirection: desc
  Avg Units Sum:
    type: reaggregate
    measure: Units Sum
    per: [Shipment Customer]
    aggregation: avg
  Avg Units Min:
    type: reaggregate
    measure: Units Min
    per: [Shipment Customer]
    aggregation: avg
"""


def _model(target: VendorTarget) -> SemanticModel:
    yaml_text = MODEL_YAML.format(
        orders=ORDERS,
        shipments=SHIPMENTS,
        customers=CUSTOMERS,
        schema=SCHEMAS.get(target.dialect, ""),
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _literal(value: str | int | None, type_name: str) -> str:
    text = "NULL" if value is None else f"'{value}'" if isinstance(value, str) else str(value)
    return f"CAST({text} AS {type_name})"


def _create(
    target: VendorTarget,
    table: str,
    columns: list[tuple[str, int | str]],
    rows: list[tuple[Any, ...]],
) -> None:
    """``CREATE TABLE ... AS`` over literal rows, every cell cast.

    Casting every cell, not just the first leg's, keeps each engine from
    picking its own supertype for a column whose first value is NULL. A
    column's type is an index into ``TYPES``, or the engine's own type name.
    """
    dialect = DialectRegistry.get(target.dialect)
    types = TYPES[target.dialect]
    schema = SCHEMAS.get(target.dialect)
    ref = dialect.quote_identifier(table)
    if schema:
        ref = f"{dialect.quote_identifier(schema)}.{ref}"
    legs = " UNION ALL ".join(
        "SELECT "
        + ", ".join(
            f"{_literal(value, types[kind] if isinstance(kind, int) else kind)}"
            f" AS {dialect.quote_identifier(name)}"
            for value, (name, kind) in zip(row, columns, strict=True)
        )
        for row in rows
    )
    engine = " ENGINE = Memory" if target.dialect == "clickhouse" else ""
    for statement in (f"DROP TABLE IF EXISTS {ref}", target.create_as(ref, legs, engine)):
        # DDL returns no cursor description for the fixture to read.
        with contextlib.suppress(TypeError):
            target.execute(statement)


def _prepare(target: VendorTarget) -> SemanticModel:
    _create(
        target,
        ORDERS,
        [("customer_id", 0), ("country", 0), ("amount", 1), ("order_date", 3)],
        ORDER_ROWS,
    )
    _create(target, SHIPMENTS, [("customer_id", 0), ("units", 2)], SHIPMENT_ROWS)
    _create(target, CUSTOMERS, [("customer_id", 0), ("country", 0)], CUSTOMER_ROWS)
    return _model(target)


def _run(target: VendorTarget, model: SemanticModel, query: QueryObject) -> list[dict[str, Any]]:
    rows = target.execute(CompilationPipeline().compile(query, model, target.dialect).sql)
    # Result keys are the aliases the model declares, but engines differ on
    # case, so they are matched insensitively.
    return [{str(k).lower(): v for k, v in row.items()} for row in rows]


def _number(value: Any) -> Decimal | None:
    """A cell as a Decimal, from whatever numeric type the driver hands back."""
    return None if value is None else Decimal(str(value))


def _by_country(
    target: VendorTarget, model: SemanticModel, measures: list[str]
) -> dict[str | None, tuple[Decimal | None, ...]]:
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Country"], measures=measures)),
    )
    return {row["country"]: tuple(_number(row[m.lower()]) for m in measures) for row in rows}


def _assert_grouped(target: VendorTarget, model: SemanticModel) -> None:
    """Every aggregation, including the NULL country, which is a group of its own."""
    measures = [
        "Revenue",
        "Avg Revenue per Customer",
        "Best Customer Revenue",
        "Customers",
        "Avg Orders per Customer",
        "Median Customer Revenue",
        "Median Month Avg Customer",
        "Lower Quartile Customer Revenue",
        "Lower Quartile Customer Observed",
    ]
    compared = 5 if target.dialect == "mssql" else len(measures)  # it has no median
    got = _by_country(target, model, measures[:compared])
    # Decimal equality ignores trailing zeros, so 27 and 27.00 agree; 1.33 is
    # only reached if the second stage is cast to the model's decimal type.
    # The medians: of the customers (DE 1, 30, 50; FR 5, 1000; NULL 10, 30),
    # and of the months' average customer (DE Jan 40, Feb 1; FR Jan 5, Feb
    # 1000; NULL Feb 20 alone). The lower quartile of the customers: at
    # position 0.25 * (n - 1) (DE 15.5, FR 253.75, NULL 15), and the first
    # customer whose cumulative share reaches 0.25 (DE 1, FR 5, NULL 10).
    want = {
        "DE": (81, 27, 50, 3, Decimal("1.33"), 30, Decimal("20.5"), Decimal("15.5"), 1),
        "FR": (
            1005,
            Decimal("502.5"),
            1000,
            2,
            1,
            Decimal("502.5"),
            Decimal("502.5"),
            Decimal("253.75"),
            5,
        ),
        None: (40, 20, 30, 2, Decimal("1.5"), 20, 20, 15, 10),
    }
    want = {country: values[:compared] for country, values in want.items()}
    assert got == {k: tuple(Decimal(v) for v in vs) for k, vs in want.items()}, (
        f"{target.name}: {got}"
    )


def _assert_ungrouped(target: VendorTarget, model: SemanticModel) -> None:
    measures = ["Avg Revenue per Customer", "Customers", "Median Customer Revenue"]
    if target.dialect == "mssql":  # it has no median
        measures.pop()
    rows = _run(target, model, QueryObject(select=QuerySelect(measures=measures)))
    # (30 + 50 + 1 + 5 + 1000 + 10 + 30) / 7 customers = 160.857..., and the
    # middle of 1, 5, 10, 30, 30, 50, 1000 is 30.
    got = [tuple(_number(r[m.lower()]) for m in measures) for r in rows]
    want = (Decimal("160.86"), Decimal(7), Decimal(30))[: len(measures)]
    assert got == [want], f"{target.name}: {got}"
    if target.dialect == "mssql":
        return

    # A median of integers is not one: the NULL country's customers have 2 and
    # 1 orders, a median of 1.5, beside DE's 1 and FR's 1. Averaged as if the
    # medians were integers, that was 1.33 (DuckDB) or 1 (ClickHouse).
    rows = _run(
        target, model, QueryObject(select=QuerySelect(measures=["Avg Country Median Orders"]))
    )
    got_median = [_number(r["avg country median orders"]) for r in rows]
    assert got_median == [Decimal("1.17")], f"{target.name}: {got_median}"


def _assert_having_order_limit(target: VendorTarget, model: SemanticModel) -> None:
    """HAVING runs over the final rows, and ORDER BY still binds out there."""
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Country"], measures=["Avg Revenue per Customer", "Customers"]
            ),
            having=[QueryFilter(field="Customers", op=">=", value=3)],
            order_by=[QueryOrderBy(field="Avg Revenue per Customer", direction="desc")],
            limit=1,
        ),
    )
    # Only DE has three customers; without the HAVING, FR would lead.
    got = [(r["country"], _number(r["avg revenue per customer"])) for r in rows]
    assert got == [("DE", Decimal(27))], f"{target.name}: {got}"


def _assert_derived(target: VendorTarget, model: SemanticModel) -> None:
    got = _by_country(target, model, ["Avg Revenue Share"])
    rounded = {k: (round(v[0], 6) if v[0] is not None else None) for k, v in got.items()}
    want = {"DE": Decimal("0.333333"), "FR": Decimal("0.5"), None: Decimal("0.5")}
    assert rounded == want, f"{target.name}: {got}"


def _assert_time_grained_per(target: VendorTarget, model: SemanticModel) -> None:
    """A ``per`` bucket finer than the query's bucket of the same date.

    Stage 1 groups by both truncations of one column, which the engine has to
    keep apart; only days with an order count, so January averages two.
    """
    by_month = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Order Date:month"], measures=["Avg Daily Revenue"])
        ),
    )
    # Engines hand a month back as a date, a datetime or a string.
    got = {str(r["order date"])[:7]: _number(r["avg daily revenue"]) for r in by_month}
    want = {"2026-01": Decimal("42.5"), "2026-02": Decimal(347)}
    assert got == want, f"{target.name}: {got}"

    by_year = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Order Date:year"], measures=["Avg Monthly Revenue"])
        ),
    )
    # (85 + 1041) / 2 months.
    got = {str(r["order date"])[:4]: _number(r["avg monthly revenue"]) for r in by_year}
    assert got == {"2026": Decimal(563)}, f"{target.name}: {got}"

    total = _run(target, model, QueryObject(select=QuerySelect(measures=["Avg Daily Revenue"])))
    # 1126 over five days.
    got_total = [_number(r["avg daily revenue"]) for r in total]
    assert got_total == [Decimal("225.2")], f"{target.name}: {got_total}"


def _assert_two_per_buckets_of_one_date(target: VendorTarget, model: SemanticModel) -> None:
    """Two buckets of one date, neither in the query, each a column of its own.

    Days nest in months, so the groups are the days: per country DE has three
    (30, 50, 1), FR two (5, 1000), NULL two (10, 30).
    """
    got = _by_country(target, model, ["Avg Revenue per Month and Day"])
    want = {"DE": (Decimal(27),), "FR": (Decimal("502.5"),), None: (Decimal(20),)}
    assert got == want, f"{target.name}: {got}"
    rows = _run(
        target, model, QueryObject(select=QuerySelect(measures=["Avg Revenue per Month and Day"]))
    )
    got_total = [_number(r["avg revenue per month and day"]) for r in rows]
    assert got_total == [Decimal("225.2")], f"{target.name}: {got_total}"


def _assert_beside_other_wrappers(target: VendorTarget, model: SemanticModel) -> None:
    """Each wrapper's own answer, unchanged by the reaggregate pass after it.

    Revenue by month: Jan 85, Feb 1041. Per customer by month: Jan c1 30, c2 50,
    c3 5; Feb c7 1, c6 1000, c4 10, c5 30.
    """
    measures = ["Avg Daily Revenue", "Running Revenue", "Revenue MoM", "Revenue Rank"]
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Order Month"], measures=measures)),
    )
    got = {str(r["order month"])[:7]: tuple(_number(r[m.lower()]) for m in measures) for r in rows}
    want = {
        "2026-01": (Decimal("42.5"), Decimal(85), None, Decimal(2)),
        "2026-02": (Decimal(347), Decimal(1126), Decimal(956), Decimal(1)),
    }
    assert got == want, f"{target.name}: {got}"

    total = _by_country(target, model, ["Avg Revenue per Customer", "Revenue Total"])
    want_total = {
        "DE": (Decimal(27), Decimal(1126)),
        "FR": (Decimal("502.5"), Decimal(1126)),
        None: (Decimal(20), Decimal(1126)),
    }
    assert total == want_total, f"{target.name}: {total}"

    # The WHERE reaches the reaggregate metric and not the filterContext one.
    measures = ["Avg Revenue per Customer", "Revenue All Countries"]
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Order Month"], measures=measures),
            where=[QueryFilter(field="Country", op="=", value="DE")],
        ),
    )
    got = {str(r["order month"])[:7]: tuple(_number(r[m.lower()]) for m in measures) for r in rows}
    want = {"2026-01": (Decimal(40), Decimal(85)), "2026-02": (Decimal(1), Decimal(1041))}
    assert got == want, f"{target.name}: {got}"

    # Without dimensions: one row, also when no row passes the WHERE. The
    # filterContext takes its measure out of the base query, which then has
    # only the placeholder left to aggregate.
    measures = ["Avg Revenue per Customer", "Revenue All Countries"]
    for country, want_row in (("DE", (Decimal(27), Decimal(1126))), ("XX", (None, Decimal(1126)))):
        rows = _run(
            target,
            model,
            QueryObject(
                select=QuerySelect(measures=measures),
                where=[QueryFilter(field="Country", op="=", value=country)],
            ),
        )
        got_rows = [tuple(_number(r[m.lower()]) for m in measures) for r in rows]
        assert got_rows == [want_row], f"{target.name} {country}: {got_rows}"

    # A formula over the reaggregate metric, beside a cumulative one. January's
    # average is 85 / 3, read at the model's decimal(18, 2): 28.33 / 85.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Order Month"], measures=["Avg Revenue Share", "Running Revenue"]
            )
        ),
    )
    got_share = {
        str(r["order month"])[:7]: (
            round(_number(r["avg revenue share"]) or Decimal(0), 6),
            _number(r["running revenue"]),
        )
        for r in rows
    }
    want_share = {
        "2026-01": (Decimal("0.333294"), Decimal(85)),
        "2026-02": (Decimal("0.25"), Decimal(1126)),
    }
    assert got_share == want_share, f"{target.name}: {got_share}"

    # The same formula selected before a period-over-period metric, which
    # rebuilds its projection in the order the measures were asked for.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Order Month"], measures=["Avg Revenue Share", "Revenue MoM"]
            )
        ),
    )
    got_pop = {
        str(r["order month"])[:7]: (
            round(_number(r["avg revenue share"]) or Decimal(0), 6),
            _number(r["revenue mom"]),
        )
        for r in rows
    }
    want_pop = {
        "2026-01": (Decimal("0.333294"), None),
        "2026-02": (Decimal("0.25"), Decimal(956)),
    }
    assert got_pop == want_pop, f"{target.name}: {got_pop}"

    # A count over a string measure, inside a formula, beside a total: the
    # placeholder the wrappers carry has the count's type, not the string's.
    named = _by_country(target, model, ["Named Customers Doubled", "Revenue Total"])
    want_named = {
        "DE": (Decimal(6), Decimal(1126)),
        "FR": (Decimal(4), Decimal(1126)),
        None: (Decimal(4), Decimal(1126)),
    }
    assert named == want_named, f"{target.name}: {named}"

    # A minimum over a ``max`` measure declares no type anywhere: the
    # placeholder takes the source column's, not an untyped NULL that
    # Postgres resolves as text. Peaks per customer: DE 20, 50, 1; FR 5,
    # 1000; NULL 7, 30.
    peak = _by_country(target, model, ["Smallest Customer Peak Doubled", "Revenue Total"])
    want_peak = {
        "DE": (Decimal(2), Decimal(1126)),
        "FR": (Decimal(10), Decimal(1126)),
        None: (Decimal(14), Decimal(1126)),
    }
    assert peak == want_peak, f"{target.name}: {peak}"


def _assert_over_wrapped_measures(target: VendorTarget, model: SemanticModel) -> None:
    """The inner measure's own wrapper, in the first stage's nested query.

    The total is over every first-stage row (1126); each customer's country
    revenue is its country's (DE 81, FR 1005, NULL 40), summed per customer;
    the filterContext daily revenue ignores the country filter on the days
    German rows fall on (Jan 5: 30, Jan 20: 50 + 5, Feb 3: 1 + 1000).
    """
    measures = ["Avg Customer Grand Total", "Customers Country Revenue"]
    got = _by_country(target, model, measures)
    want = {
        "DE": (Decimal(1126), Decimal(243)),
        "FR": (Decimal(1126), Decimal(2010)),
        None: (Decimal(1126), Decimal(80)),
    }
    assert got == want, f"{target.name}: {got}"

    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Order Month"], measures=["Peak Day All Countries"]),
            where=[QueryFilter(field="Country", op="=", value="DE")],
        ),
    )
    peaks = {str(r["order month"])[:7]: _number(r["peak day all countries"]) for r in rows}
    assert peaks == {"2026-01": Decimal(55), "2026-02": Decimal(1001)}, f"{target.name}: {peaks}"

    # Beside a formula over the same total measure, and a window metric: the
    # formula's total is not the reaggregate metric's. Revenue: DE 81, FR 1005,
    # NULL 40, so ranks 2, 1, 3.
    measures = ["Avg Customer Grand Total", "Revenue Total Doubled", "Revenue Rank"]
    shared = _by_country(target, model, measures)
    want_shared = {
        "DE": (Decimal(1126), Decimal(2252), Decimal(2)),
        "FR": (Decimal(1126), Decimal(2252), Decimal(1)),
        None: (Decimal(1126), Decimal(2252), Decimal(3)),
    }
    assert shared == want_shared, f"{target.name}: {shared}"


def _assert_nested(target: VendorTarget, model: SemanticModel) -> None:
    """A reaggregate metric over another one: three stages, each nested in the
    next one's first.

    Best customer per country and day: DE Jan 5 = 30, Jan 20 = 50, Feb 3 = 1;
    FR Jan 20 = 5, Feb 3 = 1000; NULL Feb 10 = 10, Feb 28 = 30.
    """
    measures = ["Avg Daily Best Customer", "Avg Daily Best Customer Doubled", "Revenue"]
    got = _by_country(target, model, measures)
    want = {
        "DE": (Decimal(27), Decimal(54), Decimal(81)),
        "FR": (Decimal("502.5"), Decimal(1005), Decimal(1005)),
        None: (Decimal(20), Decimal(40), Decimal(40)),
    }
    assert got == want, f"{target.name}: {got}"

    # Per month, each country's average best customer, then the largest:
    # Jan DE 40, FR 5; Feb DE 1, FR 1000, NULL 20.
    name = "Peak Country Daily Best Customer"
    rows = _run(
        target, model, QueryObject(select=QuerySelect(dimensions=["Order Month"], measures=[name]))
    )
    peaks = {str(r["order month"])[:7]: _number(r[name.lower()]) for r in rows}
    assert peaks == {"2026-01": Decimal(40), "2026-02": Decimal(1000)}, f"{target.name}: {peaks}"

    rows = _run(target, model, QueryObject(select=QuerySelect(measures=[name])))
    assert [_number(r[name.lower()]) for r in rows] == [Decimal("502.5")], f"{target.name}: {rows}"

    # Five stages, each nesting the next one's CTEs: their names stay within
    # PostgreSQL's 63 bytes and unique. Each level's best customer is the one
    # below's, so every level answers the best customer per country.
    deep = _by_country(target, model, ["Best Customer Revenue 5"])
    want_deep = {"DE": (Decimal(50),), "FR": (Decimal(1000),), None: (Decimal(30),)}
    assert deep == want_deep, f"{target.name}: {deep}"


def _assert_having(target: VendorTarget, model: SemanticModel) -> None:
    """A metric's ``having`` keeps the first-stage groups meeting it.

    Orders per customer: c1 and c4 have two, the others one. FR keeps no
    customer, so its count is 0 and its average NULL. Revenue between 5 and 50:
    DE c1 30, c2 50; FR c3 5; NULL c4 10, c5 30. Per country and day, the only
    customers with two orders that day are c1 (DE, Jan 5) and c4 (NULL, Feb 10).
    """
    measures = [
        "Repeat Customers",
        "Avg Repeat Customer Revenue",
        "Avg Mid Customer Revenue",
        "Peak Repeat Day",
    ]
    got = _by_country(target, model, measures)
    want = {
        "DE": (Decimal(1), Decimal(30), Decimal(40), Decimal(30)),
        "FR": (Decimal(0), None, Decimal(5), None),
        None: (Decimal(1), Decimal(10), Decimal(20), Decimal(10)),
    }
    assert got == want, f"{target.name}: {got}"

    # Declared a string, the 0 for FR is one too.
    name = "Repeat Customers Text"
    texts = {
        r["country"]: r[name.lower()]
        for r in _run(
            target, model, QueryObject(select=QuerySelect(dimensions=["Country"], measures=[name]))
        )
    }
    assert texts == {"DE": "1", "FR": "0", None: "1"}, f"{target.name}: {texts}"

    measures = ["Repeat Customers", "Avg Repeat Customer Revenue"]
    rows = _run(target, model, QueryObject(select=QuerySelect(measures=measures)))
    got_all = [tuple(_number(r[m.lower()]) for m in measures) for r in rows]
    assert got_all == [(Decimal(2), Decimal(20))], f"{target.name}: {got_all}"


def _assert_exact_integer_average(target: VendorTarget, model: SemanticModel) -> None:
    measures = ["Avg Units Sum", "Avg Units Min"]
    rows = _run(target, model, QueryObject(select=QuerySelect(measures=measures)))
    got = [tuple(_number(r[m.lower()]) for m in measures) for r in rows]
    want = Decimal("9007199254740990.5")
    assert got == [(want, want)], f"{target.name}: {got}"


def _assert_first_last_month(target: VendorTarget, model: SemanticModel) -> None:
    """The earliest / latest month's revenue, ordered by the time ``per`` entry.

    By month: DE Jan 80, Feb 1; FR Jan 5, Feb 1000; NULL Feb 40 alone. In all,
    Jan 85 and Feb 1041. MySQL and SQL Server have no ordered aggregate to take
    them with, and Dremio's answers an empty array for the NULL country.
    """
    measures = ["First Month Revenue", "Last Month Revenue"]
    if target.dialect in ("mysql", "dremio", "mssql"):
        with pytest.raises(UnsupportedAggregationError):
            _by_country(target, model, measures)
        return
    got = _by_country(target, model, measures)
    want = {"DE": (80, 1), "FR": (5, 1000), None: (40, 40)}
    assert got == {k: tuple(Decimal(v) for v in vs) for k, vs in want.items()}, (
        f"{target.name}: {got}"
    )
    rows = _run(target, model, QueryObject(select=QuerySelect(measures=measures)))
    got_all = [tuple(_number(r[m.lower()]) for m in measures) for r in rows]
    assert got_all == [(Decimal(85), Decimal(1041))], f"{target.name}: {got_all}"


def _assert_windows_over_reaggregate(target: VendorTarget, model: SemanticModel) -> None:
    """Window metrics over a reaggregate metric, over its finished values.

    The average customer's revenue is 85 / 3 = 28.33 in January and
    1041 / 4 = 260.25 in February; by country FR 502.5, DE 27, NULL 20.
    """
    measures = ["Prior Month Avg Customer", "Avg Customer Change"]
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Order Month"], measures=measures)),
    )
    got = {str(r["order month"])[:7]: tuple(_number(r[m.lower()]) for m in measures) for r in rows}
    want = {"2026-01": (None, None), "2026-02": (Decimal("28.33"), Decimal("231.92"))}
    assert got == want, f"{target.name}: {got}"
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Country"], measures=["Avg Customer Rank"])),
    )
    ranks = {r["country"]: _number(r["avg customer rank"]) for r in rows}
    assert ranks == {"FR": 1, "DE": 2, None: 3}, f"{target.name}: {ranks}"

    # A cumulative over it reads past a filter on its time dimension: February
    # alone still adds January's 28.33.
    for where, want in (
        ([], {"2026-01": Decimal("28.33"), "2026-02": Decimal("288.58")}),
        (
            [QueryFilter(field="Order Month", op=">=", value="2026-02-01")],
            {"2026-02": Decimal("288.58")},
        ),
    ):
        query = QueryObject(
            select=QuerySelect(dimensions=["Order Month"], measures=["Running Avg Customer"]),
            where=where,
        )
        rows = _run(target, model, query)
        running = {str(r["order month"])[:7]: _number(r["running avg customer"]) for r in rows}
        assert running == want, f"{target.name} {bool(where)}: {running}"


def _assert_reaggregate_over_cumulative(target: VendorTarget, model: SemanticModel) -> None:
    """Stage 1 is the running revenue per month; stage 2 averages it.

    By month and country the running revenue is DE 80, 81; FR 5, 1005; the
    NULL country 40 in February alone; in all 85 and 1126.
    """
    got = _by_country(target, model, ["Avg Monthly Running Revenue"])
    want = {"DE": (Decimal("80.5"),), "FR": (Decimal(505),), None: (Decimal(40),)}
    assert got == want, f"{target.name}: {got}"
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(measures=["Avg Monthly Running Revenue"])),
    )
    got_all = [_number(r["avg monthly running revenue"]) for r in rows]
    assert got_all == [Decimal("605.5")], f"{target.name}: {got_all}"

    # By the same dimension at a coarser grain: the two columns of Order Month
    # in stage 1 are kept apart, so February alone is one month, 1126.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Order Month:year"], measures=["Avg Monthly Running Revenue"]
            ),
            where=[QueryFilter(field="Order Month", op=">=", value="2026-02-01")],
        ),
    )
    got_year = [_number(r["avg monthly running revenue"]) for r in rows]
    assert got_year == [Decimal(1126)], f"{target.name}: {got_year}"

    # Two grains of it in per: one stage-1 group per month shown.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(measures=["Months Running Revenue"]),
            where=[QueryFilter(field="Order Month", op=">=", value="2026-02-01")],
        ),
    )
    months = [_number(r["months running revenue"]) for r in rows]
    assert months == [1], f"{target.name}: {months}"

    # A finer grain of it in per: the running window orders by day, the rows
    # stage 1 has. By day the running revenue is DE 30, 80, 81; FR 5, 1005;
    # the NULL country 10, 40.
    got_daily = _by_country(target, model, ["Avg Daily Running Revenue"])
    want_daily = {"DE": (Decimal("63.67"),), "FR": (Decimal(505),), None: (Decimal(25),)}
    assert got_daily == want_daily, f"{target.name}: {got_daily}"


def _assert_population(target: VendorTarget, model: SemanticModel) -> None:
    """``population: dimension``: every customer of the customer table, c8 and
    c9 without orders included, the revenue of one without orders 0 (its
    measure's defaultValue) and its order count 0."""
    measures = ["Avg Revenue per Member", "Members", "Min Orders per Member"]
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Member Country"], measures=measures)),
    )
    got = {r["member country"]: tuple(_number(r[m.lower()]) for m in measures) for r in rows}
    # DE: (30 + 50 + 1 + 0) / 4; FR: (5 + 1000) / 2; none: (10 + 30 + 0) / 3.
    want = {
        "DE": (Decimal("20.25"), Decimal(4), Decimal(0)),
        "FR": (Decimal("502.5"), Decimal(2), Decimal(1)),
        None: (Decimal("13.33"), Decimal(3), Decimal(0)),
    }
    assert got == want, f"{target.name}: {got}"

    # A filter on the orders limits the revenue, not the customers: from
    # February DE has c7 1 and three customers at 0.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Member Country"], measures=measures[:2]),
            where=[QueryFilter(field="Order Date", op=">=", value="2026-02-01")],
        ),
    )
    got_feb = {r["member country"]: _number(r["avg revenue per member"]) for r in rows}
    # By customer, c8 and c9 without orders are rows of the population; a
    # plain measure beside it reports over no rows there: a max NULL, or its
    # defaultValue - not the 0 ClickHouse reads an unmatched column as.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Member"],
                measures=[
                    "Members",
                    "Largest Order",
                    "Largest Order or 99",
                    "Peak Customer Order",
                ],
            )
        ),
    )
    # So does a reaggregate metric over the facts beside it: no group, NULL.
    idle = {
        r["member"]: (
            _number(r["largest order"]),
            _number(r["largest order or 99"]),
            _number(r["peak customer order"]),
        )
        for r in rows
        if r["member"] in ("c8", "c9")
    }
    assert len(rows) == 9, f"{target.name}: {rows}"
    assert idle == {"c8": (None, Decimal(99), None), "c9": (None, Decimal(99), None)}, (
        f"{target.name}: {idle}"
    )
    # Without a defaultValue a customer without orders is NULL, which the
    # average skips: DE (30 + 50 + 1) / 3, not / 4.
    seen = _by_country_rows(target, model, ["Avg Revenue per Member Seen"])
    assert seen == {"DE": Decimal(27), "FR": Decimal("502.5"), None: Decimal(20)}, (
        f"{target.name}: {seen}"
    )
    assert got_feb == {"DE": Decimal("0.25"), "FR": Decimal(500), None: Decimal("13.33")}, (
        f"{target.name}: {got_feb}"
    )

    # An order month reads no customer: every customer counts in each month
    # with orders, and each group of them is a row - the customers without a
    # country in January too, at 0 for each.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Member Country", "Order Month"], measures=measures[:2])
        ),
    )
    got_month = {
        (r["member country"], str(r["order month"])[:7]): (
            _number(r["avg revenue per member"]),
            _number(r["members"]),
        )
        for r in rows
    }
    assert got_month == {
        ("DE", "2026-01"): (Decimal(20), Decimal(4)),
        ("FR", "2026-01"): (Decimal("2.5"), Decimal(2)),
        (None, "2026-01"): (Decimal(0), Decimal(3)),
        ("DE", "2026-02"): (Decimal("0.25"), Decimal(4)),
        ("FR", "2026-02"): (Decimal(500), Decimal(2)),
        (None, "2026-02"): (Decimal("13.33"), Decimal(3)),
    }, f"{target.name}: {got_month}"

    # By year, the peak month of the average over all nine customers: the
    # month passed down beside the year stays a column of its own. January
    # 85 / 9, February 1041 / 9.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Order Date:year"], measures=["Peak Month Revenue per Member"]
            )
        ),
    )
    got_peak = [_number(r["peak month revenue per member"]) for r in rows]
    assert got_peak == [Decimal("115.67")], f"{target.name}: {got_peak}"


def _by_country_rows(
    target: VendorTarget, model: SemanticModel, measures: list[str]
) -> dict[str | None, Decimal | None]:
    """The first of *measures* by member country."""
    rows = _run(
        target,
        model,
        QueryObject(select=QuerySelect(dimensions=["Member Country"], measures=measures)),
    )
    return {r["member country"]: _number(r[measures[0].lower()]) for r in rows}


def _assert_carry_forward(target: VendorTarget, model: SemanticModel) -> None:
    """``carryForward``: each customer's largest order in its latest month
    with orders up to then, summed. A max rather than a ``last`` measure,
    which MySQL and Dremio refuse; the carrying is the same window SQL on every
    engine. January DE: c1 20, c2 50; February DE carries both beside c7's 1.
    From February on, January is still read."""
    want = {
        ("DE", "2026-01"): Decimal(70),
        ("FR", "2026-01"): Decimal(5),
        (None, "2026-01"): None,
        ("DE", "2026-02"): Decimal(71),
        ("FR", "2026-02"): Decimal(1005),
        (None, "2026-02"): Decimal(37),
    }
    for where, expected in (
        ([], want),
        (
            [QueryFilter(field="Order Date", op=">=", value="2026-02-01")],
            {k: v for k, v in want.items() if k[1] == "2026-02"},
        ),
    ):
        rows = _run(
            target,
            model,
            QueryObject(
                select=QuerySelect(
                    dimensions=["Member Country", "Order Month"], measures=["Closing Amount"]
                ),
                where=where,
            ),
        )
        got = {
            (r["member country"], str(r["order month"])[:7]): _number(r["closing amount"])
            for r in rows
        }
        assert got == expected, f"{target.name}: {got}"

    # By the member itself, ``per`` adds no column and the members still
    # carry, every one a row in each month: NULL before its first order.
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(dimensions=["Member", "Order Month"], measures=["Closing Amount"])
        ),
    )
    got_members = {
        (r["member"], str(r["order month"])[:7]): _number(r["closing amount"]) for r in rows
    }
    january = {"c1": Decimal(20), "c2": Decimal(50), "c3": Decimal(5)}
    february = {**january, "c7": Decimal(1), "c6": Decimal(1000), "c4": Decimal(7)}
    february["c5"] = Decimal(30)
    customers = [f"c{i}" for i in range(1, 10)]
    assert got_members == {
        **{(c, "2026-01"): january.get(c) for c in customers},
        **{(c, "2026-02"): february.get(c) for c in customers},
    }, f"{target.name}: {got_members}"


def _assert_two_grains(target: VendorTarget, model: SemanticModel) -> None:
    """One date at two grains: the month is a column of its own,
    ``Order Date:month``, and the average customer's revenue is each month's.
    January (30 + 50 + 5) / 3, February (1 + 1000 + 10 + 30) / 4. A
    filterContext measure dropping no filter is the revenue; one excluding
    the date from its grain is the total, 1126, at both grains."""
    rows = _run(
        target,
        model,
        QueryObject(
            select=QuerySelect(
                dimensions=["Order Date:year", "Order Date:month"],
                measures=[
                    "Revenue",
                    "Avg Revenue per Customer",
                    "Revenue All Countries",
                    "Revenue All Dates",
                ],
            )
        ),
    )
    got = {
        (str(r["order date"])[:7], str(r["order date:month"])[:7]): (
            _number(r["revenue"]),
            _number(r["avg revenue per customer"]),
            _number(r["revenue all countries"]),
            _number(r["revenue all dates"]),
        )
        for r in rows
    }
    assert got == {
        ("2026-01", "2026-01"): (Decimal(85), Decimal("28.33"), Decimal(85), Decimal(1126)),
        ("2026-01", "2026-02"): (Decimal(1041), Decimal("260.25"), Decimal(1041), Decimal(1126)),
    }, f"{target.name}: {got}"


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    _assert_grouped(target, model)
    _assert_ungrouped(target, model)
    _assert_having_order_limit(target, model)
    _assert_derived(target, model)
    _assert_time_grained_per(target, model)
    _assert_two_per_buckets_of_one_date(target, model)
    _assert_beside_other_wrappers(target, model)
    _assert_over_wrapped_measures(target, model)
    _assert_nested(target, model)
    _assert_having(target, model)
    _assert_exact_integer_average(target, model)
    _assert_first_last_month(target, model)
    _assert_windows_over_reaggregate(target, model)
    _assert_reaggregate_over_cumulative(target, model)
    _assert_population(target, model)
    _assert_two_grains(target, model)
    _assert_carry_forward(target, model)


def test_duckdb_reaggregate(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_reaggregate(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_reaggregate(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_reaggregate(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_reaggregate(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_reaggregate(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_snowflake_reaggregate(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_bigquery_reaggregate(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_databricks_reaggregate(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_reaggregate(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
