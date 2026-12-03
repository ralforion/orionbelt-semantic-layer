# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for dialect-specific render_date_spine_cte_sql implementations."""

from __future__ import annotations

import re

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from tests.integration._pop_sub_day import OFFSETS, load, model_yaml, query

ALL_DIALECTS = [
    "postgres",
    "duckdb",
    "snowflake",
    "bigquery",
    "databricks",
    "mysql",
    "clickhouse",
    "dremio",
]

# Date grains that reach period-over-period and relative-date arithmetic.
DATE_GRAINS = ["year", "quarter", "month", "week", "day"]


@pytest.mark.parametrize(
    "dialect_name,expected_keywords",
    [
        ("postgres", ["generate_series", "spine_date", "spine_date_prev"]),
        ("duckdb", ["generate_series", "spine_date", "spine_date_prev"]),
        ("snowflake", ["GENERATOR", "spine_date", "spine_date_prev", "DATEADD"]),
        ("bigquery", ["GENERATE_ARRAY", "spine_date", "spine_date_prev", "DATE_ADD"]),
        ("databricks", ["EXPLODE", "SEQUENCE", "spine_date", "spine_date_prev"]),
        ("mysql", ["RECURSIVE", "spine_date", "spine_date_prev", "DATE_ADD"]),
        ("clickhouse", ["arrayJoin", "spine_date", "spine_date_prev"]),
        ("dremio", ["TIMESTAMPADD", "spine_date", "spine_date_prev", "CROSS JOIN"]),
    ],
)
def test_date_spine_sql_contains_keywords(dialect_name: str, expected_keywords: list[str]) -> None:
    dialect = DialectRegistry.get(dialect_name)
    sql = dialect.render_date_spine_cte_sql(
        min_date="date_range.min_date",
        max_date="date_range.max_date",
        grain="month",
        offset=-1,
        offset_grain="year",
    )
    for keyword in expected_keywords:
        assert keyword in sql, f"Expected '{keyword}' in {dialect_name} spine SQL:\n{sql}"


@pytest.mark.parametrize(
    "dialect_name",
    ["postgres", "duckdb", "snowflake", "bigquery", "databricks", "mysql", "clickhouse", "dremio"],
)
def test_date_spine_produces_two_columns(dialect_name: str) -> None:
    """All dialects must produce spine_date and spine_date_prev columns."""
    dialect = DialectRegistry.get(dialect_name)
    sql = dialect.render_date_spine_cte_sql(
        min_date="'2023-01-01'",
        max_date="'2024-01-01'",
        grain="month",
        offset=-1,
        offset_grain="year",
    )
    assert "spine_date" in sql.lower()
    assert "spine_date_prev" in sql.lower()


@pytest.mark.parametrize(
    "dialect_name",
    ["postgres", "duckdb", "snowflake", "bigquery", "databricks", "mysql", "clickhouse", "dremio"],
)
def test_date_trunc_sql(dialect_name: str) -> None:
    """All dialects must produce a valid date truncation expression."""
    dialect = DialectRegistry.get(dialect_name)
    result = dialect.render_date_trunc_sql("col", "month")
    assert "col" in result
    assert len(result) > 5  # basic sanity check


@pytest.mark.parametrize(
    "dialect_name",
    ["postgres", "duckdb", "snowflake", "bigquery", "databricks", "mysql", "clickhouse", "dremio"],
)
@pytest.mark.parametrize("grain", ["day", "week", "month", "quarter", "year"])
def test_date_spine_various_grains(dialect_name: str, grain: str) -> None:
    """Date spine generation should work for common grains."""
    dialect = DialectRegistry.get(dialect_name)
    sql = dialect.render_date_spine_cte_sql(
        min_date="'2023-01-01'",
        max_date="'2024-01-01'",
        grain=grain,
        offset=-1,
        offset_grain="year",
    )
    assert "spine_date" in sql.lower()


# ---------------------------------------------------------------------------
# Regression: quarter/week as the *offset* grain (the QoQ path).
#
# The bug: a period-over-period query at quarter grain (e.g. "Sales QoQ Ratio"
# with the "Sales Quarter" dimension) crashed or produced invalid SQL on four
# dialects, because the prior-period date is computed via ``date_add_sql`` with
# ``offset_grain="quarter"`` -- a code path no earlier test exercised (they all
# pinned ``offset_grain`` to year/month):
#   - Dremio    emitted ``DATE_ADD(d, INTERVAL '-1' QUARTER)`` (QUARTER/WEEK are
#               not valid Calcite interval qualifiers).
#   - Postgres  emitted ``d + INTERVAL '-1 quarter'`` ("invalid input syntax for
#               type interval").
#   - Databricks / ClickHouse raised ``ValueError`` (no quarter branch).
# sqlglot parses the invalid forms without complaint, so string/parse checks
# miss this -- these tests assert no exception, guard the specific bad output,
# and execute the generated spine on a live DuckDB engine.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
@pytest.mark.parametrize("grain", DATE_GRAINS)
def test_date_add_sql_all_grains_no_raise(dialect_name: str, grain: str) -> None:
    """``date_add_sql`` must render every date grain without raising."""
    dialect = DialectRegistry.get(dialect_name)
    sql = dialect.date_add_sql("d", grain, -1)
    assert sql
    # Dremio interval qualifiers are YEAR/MONTH/DAY/HOUR/MINUTE/SECOND only --
    # QUARTER/WEEK must go through TIMESTAMPADD, never an INTERVAL literal.
    if dialect_name == "dremio":
        assert not re.search(r"INTERVAL\s+'-?\d+'\s+(QUARTER|WEEK)", sql, re.I), sql
    # Postgres interval input has no 'quarter' unit; it must be expressed as months.
    if dialect_name == "postgres" and grain == "quarter":
        assert "quarter" not in sql.lower(), sql


@pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
@pytest.mark.parametrize("offset_grain", DATE_GRAINS)
def test_date_spine_offset_grain_no_raise(dialect_name: str, offset_grain: str) -> None:
    """The spine must handle every grain as the *offset* grain, not just base."""
    dialect = DialectRegistry.get(dialect_name)
    sql = dialect.render_date_spine_cte_sql(
        min_date="'2023-01-01'",
        max_date="'2024-01-01'",
        grain=offset_grain,
        offset=-1,
        offset_grain=offset_grain,
    )
    assert "spine_date_prev" in sql.lower()


def test_dremio_previous_value_references_base_measure() -> None:
    """Dremio ``previousValue`` must reference ``pop_base`` to dodge a Dremio bug.

    Dremio miscompiles a self-joined CTE column projected on its own (reads the
    joined decimal's bytes as the output date, raising a monthOfYear range
    error). The fix adds a value-preserving reference to the base measure. Only
    Dremio needs it; every other dialect returns the prior value verbatim.
    """
    prev, current = 'pop_prev."m"', 'pop_base."m"'
    dremio_sql = DialectRegistry.get("dremio").render_pop_previous_value_sql(prev, current)
    assert current in dremio_sql and prev in dremio_sql
    for other in [d for d in ALL_DIALECTS if d != "dremio"]:
        assert DialectRegistry.get(other).render_pop_previous_value_sql(prev, current) == prev


@pytest.mark.parametrize("grain", ["quarter", "week", "month", "year"])
def test_quarter_week_spine_executes_on_duckdb(grain: str) -> None:
    """The generated DuckDB spine must be valid SQL a real engine accepts."""
    duckdb = pytest.importorskip("duckdb")
    dialect = DialectRegistry.get("duckdb")
    body = dialect.render_date_spine_cte_sql(
        min_date="DATE '2020-01-01'",
        max_date="DATE '2021-12-31'",
        grain=grain,
        offset=-1,
        offset_grain=grain,
    )
    rows = duckdb.sql(f"WITH date_spine AS ({body}) SELECT * FROM date_spine").fetchall()
    assert rows, f"empty {grain} spine"


@pytest.mark.parametrize("grain", [*DATE_GRAINS, "fiscal_quarter", "fiscal_year"])
@pytest.mark.parametrize("dialect_name", ["bigquery", "snowflake"])
def test_a_spine_period_is_of_a_date(dialect_name: str, grain: str) -> None:
    """BigQuery compares no ``TIMESTAMP`` with a date, and Snowflake compares a
    ``TIMESTAMP_TZ`` as an instant, so a period before a clock change was not the
    spine's date: both truncate the column's date, whatever its type."""
    sql = DialectRegistry.get(dialect_name).render_spine_period_sql("t.c", grain)
    assert "CAST(t.c AS DATE)" in sql
    assert "t.c" not in sql.replace("CAST(t.c AS DATE)", "")


@pytest.mark.parametrize("dialect_name", ["bigquery", "snowflake"])
@pytest.mark.parametrize("grain", ["day", "hour"])
def test_every_bucket_of_a_comparison_is_its_spine_s(dialect_name: str, grain: str) -> None:
    """By the day both buckets, the range's and the rows', are of a date; by the
    hour a date would lose the hour."""
    model = load(model_yaml("events", "s", grain))
    asked = query(OFFSETS[grain][:1], by_region=False)
    sql = CompilationPipeline().compile(asked, model, dialect_name).sql
    quote = DialectRegistry.get(dialect_name).quote_identifier
    column = f"{quote('Events')}.{quote('event_time')}"
    of_a_date = sql.count(f"CAST({column} AS DATE)")
    assert of_a_date == (sql.count(column) if grain == "day" else 0)
    assert sql.count(column) >= 2


@pytest.mark.parametrize("grain", ["fiscal_quarter", "fiscal_year"])
def test_a_fiscal_spine_period_is_a_date_on_bigquery(grain: str) -> None:
    """Adding the fiscal year's months to a ``DATE`` makes a ``DATETIME`` there."""
    dialect = DialectRegistry.get("bigquery")
    dialect.fiscal_year_start_month = 2
    sql = dialect.render_spine_period_sql("t.c", grain)
    assert "INTERVAL" in sql
    assert sql.startswith("CAST((DATE_TRUNC(") and sql.endswith(" AS DATE)")


@pytest.mark.parametrize("grain", DATE_GRAINS)
def test_a_spine_period_is_a_date_on_dremio(grain: str) -> None:
    """As the spine's dates are: joined as a timestamp, a year compared twice
    with one offset failed with "Not a valid date value"."""
    dialect = DialectRegistry.get("dremio")
    truncated = dialect.render_date_trunc_sql("t.c", grain)
    assert dialect.render_spine_period_sql("t.c", grain) == f"CAST({truncated} AS DATE)"


@pytest.mark.parametrize(
    "dialect_name", sorted({*ALL_DIALECTS} - {"bigquery", "snowflake", "dremio"})
)
@pytest.mark.parametrize("grain", DATE_GRAINS)
def test_the_other_spine_periods_are_the_truncation(dialect_name: str, grain: str) -> None:
    dialect = DialectRegistry.get(dialect_name)
    expected = dialect.render_date_trunc_sql("t.c", grain)
    assert dialect.render_spine_period_sql("t.c", grain) == expected


#: Every grain a ``periodOverPeriod`` may name: ``PeriodOverPeriod.grain`` is the
#: whole ``TimeGrain`` enum, so the spine's bucket has to render all eight.
ALL_GRAINS = [*DATE_GRAINS, "hour", "minute", "second"]


@pytest.mark.parametrize("grain", ALL_GRAINS)
def test_the_spine_bucket_is_never_text_on_mysql(grain: str) -> None:
    """The bucket the spine is built from is a date, not a formatted string.

    MySQL's ``DATE_FORMAT`` answers text, and ``spine_date`` is added to the MIN
    of these buckets, which ``DATE_ADD`` answers in the type it is given. Text
    there made the PoP time dimension come back as a ``VARCHAR`` while the same
    dimension, in the same model, came back as a ``DATE`` when no PoP metric was
    in the query. Measured on MySQL 8 over the emitted spine: ``varchar(10)``
    before the cast, ``date`` after, same values.
    """
    sql = DialectRegistry.get("mysql").render_date_trunc_sql("`Sales`.`salesdate`", grain)
    assert "DATE_FORMAT" not in sql or sql.startswith("CAST(DATE_FORMAT"), sql


@pytest.mark.parametrize("grain", ["hour", "minute", "second"])
def test_a_sub_day_spine_bucket_keeps_its_time_on_mysql(grain: str) -> None:
    """A grain finer than a day is a DATETIME, not the midnight a DATE rounds to.

    These grains were not in the helper's table at all and fell through to
    ``DATE(...)``, so an hourly PoP bucketed a whole day into one row while the
    spine stepped by the hour. Executed on MySQL 8 over four rows across three
    hours: one row of 42.00 under a date before, three hourly rows with the
    hour-over-hour differences after.
    """
    sql = DialectRegistry.get("mysql").render_date_trunc_sql("`Events`.`occurred_at`", grain)
    assert sql.endswith(" AS DATETIME)"), sql
    assert "%H" in sql, sql
