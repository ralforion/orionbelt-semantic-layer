# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A date spine has every period from the first to the last, and no other.

Every engine's spine runs here on DuckDB, as sqlglot reads it or with a macro per
function. Each engine's own arithmetic is the live test's
(``vendor_exec/test_long_date_range_exec.py``).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta

import pytest
import sqlglot

from orionbelt.dialect.number_rows import (
    digits_below,
    numbers_by_recursion,
    numbers_by_thousands,
)
from orionbelt.dialect.registry import DialectRegistry

duckdb = pytest.importorskip("duckdb")

MACROS = [
    "CREATE MACRO timestampadd(unit, n, d) AS CASE unit WHEN 'DAY' THEN d + to_days(n)"
    " WHEN 'WEEK' THEN d + to_weeks(n) WHEN 'MONTH' THEN d + to_months(n)"
    " WHEN 'QUARTER' THEN d + to_months(3 * n) WHEN 'YEAR' THEN d + to_years(n) END",
    "CREATE MACRO timestampdiff(unit, a, b) AS date_diff(unit, a, b)",
    "CREATE MACRO addDays(d, n) AS d + to_days(n::INTEGER)",
    "CREATE MACRO addWeeks(d, n) AS d + to_weeks(n::INTEGER)",
    "CREATE MACRO addMonths(d, n) AS d + to_months(n::INTEGER)",
    "CREATE MACRO addYears(d, n) AS d + to_years(n::INTEGER)",
    "CREATE MACRO intDiv(a, b) AS a // b",
    # As ClickHouse has them: a negative count wraps around, and a NULL or a huge
    # one is an error.
    "CREATE MACRO toUInt32(n) AS CASE WHEN n < 0 THEN n + 4294967296 ELSE n END",
    "CREATE MACRO clickhouse_range(a, b) AS CASE WHEN b IS NULL OR b > 500000000"
    " THEN error('range of ' || coalesce(b::VARCHAR, 'NULL')) ELSE range(a, b) END",
    # As Databricks has it: a series that ends before it starts is an error.
    "CREATE MACRO databricks_sequence(a, b, step) AS CASE WHEN a > b"
    " THEN error('ILLEGAL_SEQUENCE_BOUNDARIES') ELSE generate_series(a, b, step) END",
]


def _through_sqlglot(dialect: str) -> Callable[[str], str]:
    return lambda sql: sqlglot.transpile(sql, read=dialect, write="duckdb")[0]


def _databricks(sql: str) -> str:
    return re.sub(r"GENERATE_SERIES\(", "databricks_sequence(", _through_sqlglot("databricks")(sql))


#: How each engine's spine is made to run on DuckDB.
ON_DUCKDB: dict[str, Callable[[str], str]] = {
    "duckdb": lambda sql: sql,
    "postgres": _through_sqlglot("postgres"),
    "mysql": _through_sqlglot("mysql"),
    "bigquery": _through_sqlglot("bigquery"),
    "snowflake": _through_sqlglot("snowflake"),
    "databricks": _databricks,
    "dremio": lambda sql: re.sub(r"(TIMESTAMP(?:ADD|DIFF))\((\w+),", r"\1('\2',", sql),
    "clickhouse": lambda sql: sql.replace("arrayJoin(range(", "unnest(clickhouse_range("),
}

#: A grain's first and last period, and how many lie between.
RANGES = [
    ("day", "2024-03-01", "2024-03-01"),
    ("day", "2024-02-28", "2024-03-01"),
    ("day", "2022-01-01", "2024-09-26"),
    ("day", "2022-01-01", "2024-09-27"),
    ("day", "2022-01-01", "2024-09-28"),
    ("day", "1900-01-01", "2199-12-31"),
    ("day", "1000-01-01", "9999-12-31"),
    ("week", "1900-01-01", "2199-12-30"),
    ("month", "1900-01-01", "2199-12-01"),
    ("quarter", "1900-01-01", "2199-10-01"),
    ("year", "1000-01-01", "9999-01-01"),
]


def _count(grain: str, first: date, last: date) -> int:
    if grain in ("day", "week"):
        return (last - first).days // (7 if grain == "week" else 1) + 1
    months = (last.year - first.year) * 12 + last.month - first.month
    return months // {"month": 1, "quarter": 3, "year": 12}[grain] + 1


def _spine(dialect: str, grain: str, first: str, last: str) -> tuple[int, int, object, object]:
    """The spine's rows, distinct dates, first and last date, between two dates."""
    spine = DialectRegistry.get(dialect).render_date_spine_cte_sql(
        "(SELECT min_date FROM r)", "(SELECT max_date FROM r)", grain, -1, grain
    )
    connection = duckdb.connect()
    for macro in MACROS:
        connection.execute(macro)
    sql = ON_DUCKDB[dialect](
        f"WITH r AS (SELECT CAST({first} AS DATE) AS min_date, CAST({last} AS DATE) AS max_date),"
        f" s AS ({spine}) SELECT COUNT(*), COUNT(DISTINCT spine_date), MIN(spine_date),"
        " MAX(spine_date) FROM s"
    )
    row = connection.execute(sql).fetchone()
    assert row is not None
    return row


@pytest.mark.parametrize("dialect", ON_DUCKDB)
@pytest.mark.parametrize(("grain", "first", "last"), RANGES)
def test_every_period_is_on_the_spine_once(dialect: str, grain: str, first: str, last: str) -> None:
    rows, distinct, low, high = _spine(dialect, grain, f"'{first}'", f"'{last}'")
    count = _count(grain, date.fromisoformat(first), date.fromisoformat(last))
    assert (rows, distinct) == (count, count)
    assert (str(low)[:10], str(high)[:10]) == (first, last)


#: A grain, and a range that ends before it starts: by whole periods, and by
#: less than one, which a difference in whole units or in boundaries reads as 0.
BACKWARDS = [
    ("day", "2024-01-01", "2023-12-31"),
    ("day", "2024-01-01", "2023-01-02"),
    ("week", "2024-01-08", "2024-01-01"),
    ("week", "2024-01-08", "2024-01-05"),
    ("week", "2024-01-01", "2023-01-02"),
    ("month", "2024-01-01", "2023-12-01"),
    ("month", "2024-01-20", "2024-01-05"),
    ("month", "2024-01-01", "2023-01-02"),
    ("quarter", "2024-01-01", "2023-10-01"),
    ("quarter", "2024-03-01", "2024-02-01"),
    ("quarter", "2024-01-01", "2023-12-02"),
    ("year", "2024-01-01", "2023-01-01"),
    ("year", "2024-06-01", "2024-01-01"),
    ("year", "2024-01-01", "2023-01-02"),
]


@pytest.mark.parametrize("dialect", ON_DUCKDB)
@pytest.mark.parametrize(("grain", "first", "last"), BACKWARDS)
def test_a_range_that_ends_before_it_starts_has_no_period(
    dialect: str, grain: str, first: str, last: str
) -> None:
    assert _spine(dialect, grain, f"'{first}'", f"'{last}'")[0] == 0


@pytest.mark.parametrize("dialect", ON_DUCKDB)
@pytest.mark.parametrize("grain", ["day", "week", "month", "quarter", "year"])
def test_a_range_of_no_rows_has_no_period(dialect: str, grain: str) -> None:
    assert _spine(dialect, grain, "NULL", "NULL")[0] == 0


NUMBERS = pytest.mark.parametrize(
    "numbers",
    [numbers_by_recursion, lambda last: numbers_by_thousands(last, digits_below)],
    ids=["recursion", "thousands"],
)


@NUMBERS
@pytest.mark.parametrize("last", ["NULL::INTEGER", "-1", "-1000"])
def test_there_are_no_numbers_to_null_or_below_0(numbers: Callable[[str], str], last: str) -> None:
    assert duckdb.sql(numbers(last)).fetchall() == []


@NUMBERS
@pytest.mark.parametrize("last", [0, 1, 2, 3, 999, 1000, 1001, 1999, 109572, 3652058])
def test_the_numbers_are_each_one_once(numbers: Callable[[str], str], last: int) -> None:
    rows = duckdb.sql(
        f"SELECT COUNT(*), COUNT(DISTINCT n), MIN(n), MAX(n) FROM ({numbers(str(last))}) t"
    ).fetchall()
    assert rows == [(last + 1, last + 1, 0, last)]


@pytest.mark.parametrize("power", [3, 4])
def test_the_digits_make_every_number_below_a_power_of_ten(power: int) -> None:
    rows = duckdb.sql(digits_below(power)).fetchall()
    assert sorted(n for (n,) in rows) == list(range(10**power))


def test_a_short_series_makes_only_the_thousands_it_reaches() -> None:
    """Cut before the cross join, or every spine makes ten million numbers."""
    thousands = numbers_by_thousands("2999", digits_below).split(") AS high")[0]
    rows = duckdb.sql(thousands.split("FROM (", 1)[1]).fetchall()
    assert sorted(n for (n,) in rows) == [0, 1, 2]


def test_the_numbers_reach_every_day_of_the_calendar() -> None:
    last = (date.max - date.min) // timedelta(days=1)
    for numbers in (numbers_by_recursion, lambda n: numbers_by_thousands(n, digits_below)):
        sql = f"SELECT COUNT(*), MAX(n) FROM ({numbers(str(last))}) t"
        assert duckdb.sql(sql).fetchall() == [(last + 1, last)]


def test_clickhouse_counts_weeks_in_days() -> None:
    """``dateDiff('week')`` from before 1970 is one week short, so the spine was:
    ``dateDiff('week', '1960-01-04', '2024-03-11')`` is 3348 of 3349, measured."""
    spine = DialectRegistry.get("clickhouse").render_date_spine_cte_sql("a", "b", "week", -1, "day")
    assert "dateDiff('week'" not in spine
    assert "intDiv(dateDiff('day', a, b), 7)" in spine
