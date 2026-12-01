"""A date spine reaches from the first period to the last, however far apart.

Period-over-period and ``fill: true`` read their periods off a generated spine.
One that stops short loses every row past its end: 1000 periods in on Dremio,
100000 on Snowflake, where a placeholder date was enough to lose the real ones.
The expected values are computed here from the rows, never from generated SQL.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

VENDORS = [
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "bigquery",
    "snowflake",
    "databricks",
    "dremio",
]
GRAINS = ["day", "week", "month", "quarter", "year"]

#: (id, region, date, amount): three centuries of days, with neighbours at each
#: grain at both ends and in the middle. Each amount is a bit of its own, so a
#: sum names the rows it adds up.
ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("r01", "north", "1900-01-01", 1),
    ("r02", "north", "1900-01-02", 2),
    ("r03", "south", "1900-02-15", 4),
    ("r04", None, "1901-04-01", 8),
    ("r05", "north", "2023-11-15", 16),
    ("r06", "north", "2024-01-31", 32),
    ("r07", None, "2024-02-20", 64),
    ("r08", "north", "2024-02-29", 128),
    ("r09", "south", "2024-03-01", 256),
    ("r10", "north", "2198-12-31", 512),
    ("r11", "north", "2199-11-30", 1024),
    ("r12", "north", "2199-12-30", 2048),
    ("r13", "north", "2199-12-31", 4096),
    ("r14", "south", None, 8192),
]

#: A row whose date stands for "none", past what an engine's series may hold.
PLACEHOLDERS = {"late": "9999-12-31", "early": "1000-01-01"}

TABLE = "long_date_range"


@pytest.fixture(params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    return request.getfixturevalue(f"vendor_{request.param}")


def _model(target: VendorTarget, grain: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
name: long_date_range
dataObjects:
  Orders:
    code: {TABLE}
    schema: '{SCHEMAS.get(target.dialect, "")}'
    columns:
      Order ID: {{code: id, abstractType: string, primaryKey: true}}
      Region: {{code: region, abstractType: string}}
      Order Date: {{code: order_date, abstractType: date}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Region: {{dataObject: Orders, column: Region, resultType: string}}
  Period: {{dataObject: Orders, column: Order Date, resultType: date, timeGrain: {grain}}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    resultType: float
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      {{timeDimension: Period, grain: {grain}, offset: -1, offsetGrain: {grain},
        comparison: previousValue}}
  Running: {{type: cumulative, measure: Revenue, timeDimension: Period}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _prepare(target: VendorTarget, rows: list[Any]) -> None:
    # ClickHouse's Date starts in 1970, its Date32 in 1900.
    date_type = "Nullable(Date32)" if target.dialect == "clickhouse" else 3
    columns = [("id", 0), ("region", 0), ("order_date", date_type), ("amount", 1)]
    _create(target, TABLE, columns, rows)


def _run(target: VendorTarget, grain: str, **body: Any) -> list[dict[str, Any]]:
    query = QueryObject.model_validate(body)
    sql = CompilationPipeline().compile(query, _model(target, grain), target.dialect).sql
    return [{str(k).lower(): v for k, v in row.items()} for row in target.execute(sql)]


def _floor(day: date, grain: str) -> date:
    if grain == "week":
        return day - timedelta(days=day.weekday())
    month = {"month": day.month, "quarter": (day.month - 1) // 3 * 3 + 1, "year": 1}
    return day if grain == "day" else day.replace(month=month[grain], day=1)


def _next(period: date, grain: str) -> date:
    if grain in ("day", "week"):
        return period + timedelta(days=7 if grain == "week" else 1)
    month = period.month - 1 + {"month": 1, "quarter": 3, "year": 12}[grain]
    return date(period.year + month // 12, month % 12 + 1, 1)


def _prior(period: date, grain: str) -> date:
    if grain in ("day", "week"):
        return period - timedelta(days=7 if grain == "week" else 1)
    month = period.month - 1 - {"month": 1, "quarter": 3, "year": 12}[grain]
    return date(period.year + month // 12, month % 12 + 1, 1)


def _revenue(
    rows: list[tuple[str, str | None, str | None, int]], grain: str, by_region: bool = False
) -> dict[tuple[date | None, str | None], int]:
    revenue: dict[tuple[date | None, str | None], int] = defaultdict(int)
    for _, region, day, amount in rows:
        period = _floor(date.fromisoformat(day), grain) if day else None
        revenue[period, region if by_region else None] += amount
    return revenue


def _whole(value: Any) -> int | None:
    return None if value is None else int(Decimal(str(value)))


def _day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = re.match(r"\d{4}-\d\d-\d\d", str(value))
    assert match, value
    return date.fromisoformat(match[0])


def _compared(
    rows: list[tuple[str, str | None, str | None, int]], grain: str, by_region: bool = False
) -> list[tuple[date | None, str | None, int, int | None]]:
    """Every period and region with rows, its revenue and its prior period's."""
    revenue = _revenue(rows, grain, by_region)
    return [
        (period, region, value, revenue.get((_prior(period, grain), region)) if period else None)
        for (period, region), value in revenue.items()
    ]


def _key(row: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(str(value) for value in row)


@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("by_region", [False, True], ids=["total", "by_region"])
def test_period_over_period(target: VendorTarget, grain: str, by_region: bool) -> None:
    _prepare(target, ROWS)
    dimensions = ["Period", *(["Region"] if by_region else [])]
    rows = _run(target, grain, select={"dimensions": dimensions, "measures": ["Revenue", "Prior"]})
    got = [
        (_day(r["period"]), r.get("region"), _whole(r["revenue"]), _whole(r["prior"])) for r in rows
    ]
    assert sorted(got, key=_key) == sorted(_compared(ROWS, grain, by_region), key=_key)


@pytest.mark.parametrize("grain", GRAINS)
def test_fill(target: VendorTarget, grain: str) -> None:
    _prepare(target, ROWS)
    rows = _run(
        target, grain, select={"dimensions": ["Period"], "measures": ["Revenue"]}, fill=True
    )
    got = {_day(row["period"]): _whole(row["revenue"]) for row in rows}
    assert len(got) == len(rows), "a period appears twice"
    revenue = _revenue(ROWS, grain)
    periods = sorted(period for period, _ in revenue if period is not None)
    want: dict[date | None, int | None] = {None: revenue[None, None]}
    period = periods[0]
    while period <= periods[-1]:
        want[period] = revenue.get((period, None))
        period = _next(period, grain)
    assert got == want


@pytest.mark.parametrize("grain", ["week", "month", "quarter", "year"])
def test_fill_with_a_running_total(target: VendorTarget, grain: str) -> None:
    _prepare(target, ROWS)
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Running"]}
    rows = _run(target, grain, select=select, fill=True)
    got = {_day(row["period"]): _whole(row["running"]) for row in rows if row["period"]}
    revenue = _revenue(ROWS, grain)
    periods = sorted(period for period, _ in revenue if period is not None)
    want: dict[date | None, int | None] = {}
    total, period = 0, periods[0]
    while period <= periods[-1]:
        total += revenue.get((period, None), 0)
        want[period] = total
        period = _next(period, grain)
    assert got == want


@pytest.mark.parametrize("placeholder", PLACEHOLDERS.values(), ids=PLACEHOLDERS)
def test_a_placeholder_date_costs_no_row(
    target: VendorTarget, placeholder: str, request: pytest.FixtureRequest
) -> None:
    if target.dialect == "clickhouse":
        pytest.skip("ClickHouse has no such date")
    rows = [row for row in ROWS if (row[2] or "9")[:2] == "20"] + [("p", None, placeholder, 1)]
    if target.dialect == "bigquery" and placeholder.startswith("9"):
        reason = "GENERATE_DATE_ARRAY holds 1048575 dates: an error, not a lost row"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    _prepare(target, rows)
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Prior"]}
    got = [
        (_day(r["period"]), None, _whole(r["revenue"]), _whole(r["prior"]))
        for r in _run(target, "day", select=select)
    ]
    assert sorted(got, key=_key) == sorted(_compared(rows, "day"), key=_key)


#: Filters no row passes: the range has no end, or ends before it starts.
NO_ROWS: dict[str, list[dict[str, Any]]] = {
    "unknown": [{"field": "Region", "op": "=", "value": "nowhere"}],
    "backwards": [
        {"field": "Period", "op": ">=", "value": "2025-01-01"},
        {"field": "Period", "op": "<", "value": "2024-01-01"},
    ],
    "backwards_dates": [
        {"field": "Orders.Order Date", "op": ">=", "value": "2025-06-01"},
        {"field": "Orders.Order Date", "op": "<", "value": "2024-01-01"},
    ],
}


@pytest.mark.parametrize("grain", ["day", "week", "month"])
@pytest.mark.parametrize("where", NO_ROWS.values(), ids=NO_ROWS)
def test_fill_over_no_rows(target: VendorTarget, where: list[dict[str, Any]], grain: str) -> None:
    _prepare(target, ROWS)
    select = {"dimensions": ["Period"], "measures": ["Revenue"]}
    assert _run(target, grain, select=select, where=where, fill=True) == []


@pytest.mark.parametrize("grain", ["day", "week", "month"])
@pytest.mark.parametrize("where", NO_ROWS.values(), ids=NO_ROWS)
def test_period_over_period_over_no_rows(
    target: VendorTarget,
    where: list[dict[str, Any]],
    grain: str,
    request: pytest.FixtureRequest,
) -> None:
    if target.dialect == "dremio" and where is NO_ROWS["unknown"]:
        # Not the spine, which answers no rows: the join to it. Not strict, as
        # it is a race between Dremio's own threads.
        reason = "Dremio fails an inner join of no rows: 'setup aborted due to cancellation'"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=False))
    _prepare(target, ROWS)
    select = {"dimensions": ["Period"], "measures": ["Revenue", "Prior"]}
    assert _run(target, grain, select=select, where=where) == []


#: Ranges that end before they start, by whole periods and by less than one,
#: which a difference in whole units or in boundaries reads as 0.
BACKWARDS = [
    ("day", "2024-01-01", "2023-12-31"),
    ("week", "2024-01-08", "2024-01-01"),
    ("week", "2024-01-08", "2024-01-05"),
    ("month", "2024-01-01", "2023-12-01"),
    ("month", "2024-01-20", "2024-01-05"),
    ("quarter", "2024-03-01", "2024-02-01"),
    ("quarter", "2024-01-01", "2023-12-02"),
    ("year", "2024-06-01", "2024-01-01"),
    ("year", "2024-01-01", "2023-01-02"),
]


@pytest.mark.parametrize("grain", GRAINS)
def test_the_spine_of_a_range_of_nothing_is_empty(target: VendorTarget, grain: str) -> None:
    dialect = DialectRegistry.get(target.dialect)
    date_type = "Nullable(Date32)" if target.dialect == "clickhouse" else "DATE"
    range_ref = dialect.quote_identifier("date_range")
    spine = dialect.render_date_spine_cte_sql(
        f"(SELECT min_date FROM {range_ref})",
        f"(SELECT max_date FROM {range_ref})",
        grain,
        -1,
        grain,
    )

    def periods(first: str, last: str) -> int:
        sql = (
            f"WITH {range_ref} AS (SELECT CAST({first} AS {date_type}) AS min_date,"
            f" CAST({last} AS {date_type}) AS max_date),"
            f" {dialect.quote_identifier('date_spine')} AS ({spine})"
            f" SELECT COUNT(*) AS n FROM {dialect.quote_identifier('date_spine')}"
        )
        return int(next(iter(target.execute(sql)[0].values())))

    assert periods("'2024-01-01'", "'2024-01-01'") == 1
    assert periods("NULL", "NULL") == 0
    got = {(a, b): periods(f"'{a}'", f"'{b}'") for unit, a, b in BACKWARDS if unit == grain}
    assert got == dict.fromkeys(got, 0)
