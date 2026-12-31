# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The fiscal year (``settings.fiscalYearStartMonth``), on every engine.

The fiscal year starts in February, so neither its quarters nor its years are
calendar ones. The sales sit on both sides of each boundary, on a date and on
a timestamp column, and every expected bucket is counted in months in Python,
not truncated and shifted as the SQL is. A second table holds sales around the
engine's own today, for "this fiscal quarter" and "this fiscal year".
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_calendar_date_filters_exec import _today
from .test_fill_exec import TIMESTAMP
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

SALES = "fiscal_sales"
TODAY_SALES = "fiscal_today_sales"
START = 2

MODEL_YAML = """
version: "1.0"
name: fiscal_year_vendor
settings:
  fiscalYearStartMonth: {start}
dataObjects:
  Sales:
    code: {sales}
    schema: '{schema}'
    columns:
      Sale Id: {{code: id, abstractType: string, primaryKey: true}}
      Sale Date: {{code: sale_date, abstractType: date}}
      Sale Time: {{code: sale_time, abstractType: timestamp}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Sale Date: {{dataObject: Sales, column: Sale Date, resultType: date}}
  Sale Time: {{dataObject: Sales, column: Sale Time, resultType: timestamp}}
measures:
  Revenue:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    resultType: float
metrics:
  Revenue FYTD:
    type: cumulative
    measure: Revenue
    timeDimension: Sale Date
    grainToDate: fiscal_year
"""

#: A day on each side of every fiscal boundary of a February start, and one
#: mid-quarter.
DAYS = [
    date(2025, 1, 31),
    date(2025, 2, 1),
    date(2025, 4, 30),
    date(2025, 5, 1),
    date(2025, 8, 15),
    date(2025, 11, 1),
    date(2026, 1, 31),
    date(2026, 2, 1),
]


def _fiscal_start(day: date, grain: str) -> date:
    """The first day of *day*'s fiscal quarter or year, counted in months."""
    length = 3 if grain == "fiscal_quarter" else 12
    month = day.year * 12 + day.month - 1
    first = month - (month - (START - 1)) % length
    return date(first // 12, first % 12 + 1, 1)


def _model(target: VendorTarget, table: str) -> SemanticModel:
    yaml_text = MODEL_YAML.format(start=START, sales=table, schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _load(target: VendorTarget, table: str, days: list[date]) -> SemanticModel:
    _create(
        target,
        table,
        [("id", 0), ("sale_date", 3), ("sale_time", TIMESTAMP[target.dialect]), ("amount", 1)],
        [
            (f"s{i}", day.isoformat(), f"{day.isoformat()} 13:30:00", i + 1)
            for i, day in enumerate(days)
        ],
    )
    return _model(target, table)


def _day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _by(
    target: VendorTarget,
    model: SemanticModel,
    dimension: str,
    measure: str = "Revenue",
    **query: Any,
) -> dict[date, Decimal]:
    name = dimension.split(":")[0].lower()
    rows = _run(
        target,
        model,
        QueryObject.model_validate(
            {"select": {"dimensions": [dimension], "measures": [measure]}, **query}
        ),
    )
    return {_day(row[name]): _money(row[measure.lower()]) for row in rows}


def _total(target: VendorTarget, model: SemanticModel, where: list[dict[str, Any]]) -> Decimal:
    query = QueryObject.model_validate({"select": {"measures": ["Revenue"]}, "where": where})
    [row] = _run(target, model, query)
    return _money(row["revenue"] or 0)


def _expected(grain: str, days: list[date]) -> dict[date, Decimal]:
    totals: dict[date, Decimal] = defaultdict(Decimal)
    for i, day in enumerate(days):
        totals[_fiscal_start(day, grain)] += Decimal(i + 1)
    return {bucket: _money(total) for bucket, total in totals.items()}


def _fytd(days: list[date]) -> dict[date, Decimal]:
    monthly: dict[date, Decimal] = defaultdict(Decimal)
    for i, day in enumerate(days):
        monthly[day.replace(day=1)] += Decimal(i + 1)
    out, running, year = {}, Decimal(0), None
    for month in sorted(monthly):
        if _fiscal_start(month, "fiscal_year") != year:
            running, year = Decimal(0), _fiscal_start(month, "fiscal_year")
        running += monthly[month]
        out[month] = _money(running)
    return out


def _assert_all(target: VendorTarget) -> None:
    model = _load(target, SALES, DAYS)
    for column in ("Sale Date", "Sale Time"):
        for grain in ("fiscal_quarter", "fiscal_year"):
            got = _by(target, model, f"{column}:{grain}")
            assert got == _expected(grain, DAYS), f"{target.name} {column}:{grain}"
    # FY2026 runs from February 2025 to January 2026.
    fy2026 = _total(target, model, [{"field": "Sale Date", "op": "=", "value": "FY2026"}])
    assert fy2026 == _money(
        sum(i + 1 for i, d in enumerate(DAYS) if date(2025, 2, 1) <= d < date(2026, 2, 1))
    )
    q2 = _total(target, model, [{"field": "Sale Date", "op": "=", "value": "FY2026-Q2"}])
    assert q2 == _money(
        sum(i + 1 for i, d in enumerate(DAYS) if date(2025, 5, 1) <= d < date(2025, 8, 1))
    )
    got = _by(target, model, "Sale Date:month", "Revenue FYTD")
    assert got == _fytd(DAYS), f"{target.name} fiscal year to date"

    today = _today(target)
    days = sorted(
        {
            today,
            _fiscal_start(today, "fiscal_quarter"),
            _fiscal_start(today, "fiscal_quarter") - timedelta(days=1),
            _fiscal_start(today, "fiscal_year"),
            _fiscal_start(today, "fiscal_year") - timedelta(days=1),
        }
    )
    model = _load(target, TODAY_SALES, days)
    for unit in ("fiscal_quarter", "fiscal_year"):
        relative = {
            "unit": unit,
            "count": 1,
            "direction": "past",
            "include_current": True,
            "calendar": True,
        }
        got = _total(target, model, [{"field": "Sale Date", "op": "relative", "value": relative}])
        current = _fiscal_start(today, unit)
        expected = sum(i + 1 for i, d in enumerate(days) if current <= d <= today)
        assert got == _money(expected), f"{target.name} this {unit}"


def test_duckdb_fiscal_year(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_fiscal_year(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_fiscal_year(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_fiscal_year(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_fiscal_year(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


def test_clickhouse_fiscal_year(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_fiscal_year(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_fiscal_year(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_fiscal_year(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_fiscal_year(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
