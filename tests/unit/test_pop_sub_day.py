# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Period-over-period by the hour, the minute and the second.

The answers come from ``tests/integration/_pop_sub_day.py``, computed in
Python. The same cases run on all eight engines in
``tests/integration/drift/vendor_exec/test_pop_sub_day_exec.py``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import TimeGrain
from tests.integration._pop_sub_day import (
    DAY_OFFSETS,
    OFFSETS,
    ROWS,
    SUB_DAY,
    ZONED_ROWS,
    Offset,
    answered,
    expected,
    floor,
    load,
    model_yaml,
    query,
)

duckdb = pytest.importorskip("duckdb")

DIALECTS = sorted(DialectRegistry.available())
UNITS = ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]


@pytest.fixture(scope="module")
def con() -> Iterator[Any]:
    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE events (id VARCHAR, region VARCHAR, event_time TIMESTAMP, amount DOUBLE)"
    )
    connection.executemany("INSERT INTO events VALUES (?, ?, ?, ?)", ROWS)
    yield connection
    connection.close()


def _sql(grain: str, dialect: str = "duckdb", **asked: Any) -> str:
    model = load(model_yaml("events", "main", grain))
    return CompilationPipeline().compile(query(**asked), model, dialect).sql


def _rows(con: Any, sql: str) -> list[dict[str, Any]]:
    cursor = con.execute(sql)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


class TestAnswers:
    @pytest.mark.parametrize("grain", [*SUB_DAY, "day"])
    @pytest.mark.parametrize("by_region", [False, True])
    @pytest.mark.parametrize("step", [1, -1], ids=["first_from_spine", "last_from_spine"])
    def test_every_offset(self, con: Any, grain: str, by_region: bool, step: int) -> None:
        offsets = OFFSETS[grain][::step]
        rows = _rows(con, _sql(grain, offsets=offsets, by_region=by_region))
        assert answered(rows, offsets) == expected(grain, offsets, by_region=by_region)

    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_the_prior_period_past_a_time_filter(self, con: Any, grain: str) -> None:
        asked = {"offsets": OFFSETS[grain], "by_region": True, "since": "2025-03-31 10:00:00"}
        rows = _rows(con, _sql(grain, **asked))
        assert answered(rows, OFFSETS[grain]) == expected(grain, **asked)

    @pytest.mark.parametrize(
        ("unit", "calendar"), [("fiscal_quarter", "quarter"), ("fiscal_year", "year")]
    )
    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_a_fiscal_offset_is_as_long_as_the_calendar_one(
        self, con: Any, grain: str, unit: str, calendar: str
    ) -> None:
        yaml = model_yaml("events", "main", grain).replace(
            f"offsetGrain: {calendar}", f"offsetGrain: {unit}"
        )
        assert unit in yaml
        offsets = [Offset(-1, calendar)]
        asked = query(offsets, by_region=False)
        sql = CompilationPipeline().compile(asked, load(yaml), "duckdb").sql
        assert answered(_rows(con, sql), offsets) == expected(grain, offsets, by_region=False)

    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_the_period_shown_keeps_its_time(self, con: Any, grain: str) -> None:
        rows = _rows(con, _sql(grain, offsets=OFFSETS[grain][:1], by_region=False))
        shown = {row["Event Time"] for row in rows}
        assert {value for value in shown if value is not None} == {
            floor(datetime.fromisoformat(time), grain) for _, _, time, _ in ROWS if time
        }

    def test_the_expected_values_are_not_all_empty(self) -> None:
        # The answers above would agree on nothing but NULLs otherwise.
        for rows, grains in ((ROWS, [*SUB_DAY, "day"]), (ZONED_ROWS, SUB_DAY)):
            for grain in grains:
                answer = expected(grain, OFFSETS[grain], by_region=False, rows=rows)
                for position, offset in enumerate(OFFSETS[grain]):
                    priors = [row[position][0] for row in answer.values()]
                    assert any(prior is not None for prior in priors), (grain, offset)


class TestSql:
    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_the_periods_are_the_rows_own(self, dialect: str, grain: str) -> None:
        sql = _sql(grain, dialect, offsets=OFFSETS[grain], by_region=False)
        assert "SELECT DISTINCT" in sql
        # A NULL period is no row of the spine: Dremio returns garbage dates
        # for a NULL key in its join.
        assert re.search(r"__ob_pop_src.{1,3}__ob_bucket.? IS NOT NULL", sql)
        assert "date_range" not in sql
        for series in ("generate_series", "GENERATOR(", "DATE_ARRAY", "SEQUENCE(", "RECURSIVE"):
            assert series not in sql

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_a_day_keeps_its_generated_spine(self, dialect: str) -> None:
        sql = _sql("day", dialect, offsets=DAY_OFFSETS, by_region=False)
        assert "date_range" in sql
        assert "SELECT DISTINCT" not in sql

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("unit", UNITS)
    def test_a_timestamp_takes_every_unit(self, dialect: str, unit: str) -> None:
        sql = DialectRegistry.get(dialect).timestamp_add_sql("t.ts", unit, -1)
        assert "t.ts" in sql
        assert "AS DATE)" not in sql
        # ``date_add`` and ``add_months`` answer a DATE on Databricks.
        if dialect == "databricks":
            assert sql == f"dateadd({unit.upper()}, -1, t.ts)"
        # A TIMESTAMP takes no interval of a month or longer on BigQuery.
        if dialect == "bigquery":
            assert ("MAKE_INTERVAL(day =>" in sql) == (unit in ("month", "quarter", "year"))


SALES = """\
version: 1.0
settings: {{fiscalYearStartMonth: 2}}
dataObjects:
  Sales:
    code: sales
    schema: main
    columns:
      Amount: {{code: amount, abstractType: float}}
      Sold At: {{code: sold_at, abstractType: timestamp}}
      Sold On: {{code: sold_on, abstractType: date}}
dimensions:
  Sold At: {{dataObject: Sales, column: Sold At, resultType: {result_type}}}
  Sold On: {{dataObject: Sales, column: Sold On, resultType: date}}
measures:
  Revenue: {{columns: [{{dataObject: Sales, column: Amount}}], resultType: float, aggregation: sum}}
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      timeDimension: {dimension}
      grain: {grain}
      offset: {offset}
      offsetGrain: {unit}
      comparison: previousValue
"""


def _compile_prior(
    grain: str,
    offset: int,
    unit: str,
    dimension: str = "Sold At",
    result_type: str = "timestamp",
) -> str:
    model = load(
        SALES.format(
            grain=grain, offset=offset, unit=unit, dimension=dimension, result_type=result_type
        )
    )
    asked = QueryObject.model_validate(
        {"select": {"dimensions": [dimension], "measures": ["Revenue", "Prior"]}}
    )
    return CompilationPipeline().compile(asked, model, "duckdb").sql


class TestRefused:
    @pytest.mark.parametrize(
        ("grain", "offset", "unit"),
        [
            ("day", -1, "hour"),
            ("day", -36, "hour"),
            ("week", -24, "hour"),
            ("month", -720, "hour"),
            ("year", -31536000, "second"),
            ("fiscal_quarter", -24, "hour"),
            ("hour", -90, "minute"),
            ("hour", 1, "second"),
            ("minute", -30, "second"),
        ],
    )
    def test_an_offset_that_is_not_whole_periods(self, grain: str, offset: int, unit: str) -> None:
        with pytest.raises(ResolutionError) as caught:
            _compile_prior(grain, offset, unit)

        [error] = caught.value.errors
        assert error.code == "INVALID_METRIC"
        assert f"{abs(offset)} {unit}(s) away" in error.message
        # The hint names the whole offsets, per grain: test_pop_whole_periods.py.
        assert error.hint.startswith("Use any offset in ")
        assert error.context == {
            "metric": "Prior",
            "grain": grain,
            "offset": offset,
            "offsetGrain": unit,
        }

    @pytest.mark.parametrize(
        ("grain", "offset", "unit"),
        [
            ("day", -24, "hour"),
            ("week", -168, "hour"),
            ("day", 2880, "minute"),
            ("hour", -120, "minute"),
            ("minute", -60, "second"),
            ("hour", -1, "day"),
            ("hour", -1, "month"),
            ("second", -1, "fiscal_year"),
        ],
    )
    def test_an_offset_that_is(self, grain: str, offset: int, unit: str) -> None:
        assert _compile_prior(grain, offset, unit)

    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_a_date_column_has_no_time_of_day(self, grain: str) -> None:
        with pytest.raises(ResolutionError) as caught:
            _compile_prior(grain, -1, "hour", dimension="Sold On")

        [error] = caught.value.errors
        assert error.code == "INVALID_METRIC"
        assert "column 'Sales.Sold On' is a date" in error.message
        assert error.hint == "Compare over a timestamp column, or by the day."

    @pytest.mark.parametrize("grain", SUB_DAY)
    def test_a_result_type_that_cannot_hold_it(self, grain: str) -> None:
        with pytest.raises(ResolutionError) as caught:
            _compile_prior(grain, -1, "hour", result_type="date")

        [error] = caught.value.errors
        assert error.code == "RESULT_TYPE_LOSES_GRAIN"
        assert "declares resultType 'date'" in error.message

    def test_a_day_of_a_date_is_not_refused(self) -> None:
        assert _compile_prior("day", -1, "day", dimension="Sold On")
        assert _compile_prior("day", -1, "day", result_type="date")


@pytest.mark.parametrize("unit", [unit.value for unit in TimeGrain if "fiscal" not in unit.value])
def test_a_federated_query_compares_hours(tmp_path: Path, unit: str) -> None:
    """Events on one source, their regions on another: the combine step compares."""
    from tests.unit.test_federation_planner import legs_registered

    def yaml(federated: bool) -> str:
        shop, crm = ("\n    dataSource: shop", "\n    dataSource: crm") if federated else ("", "")
        return f"""\
version: 1.0
settings: {{defaultDialect: duckdb}}
dataObjects:
  Events:
    code: events{shop}
    columns:
      Region ID: {{code: region, abstractType: string}}
      Event Time: {{code: event_time, abstractType: timestamp}}
      Amount: {{code: amount, abstractType: decimal, numClass: additive}}
    joins:
      - {{joinType: many-to-one, joinTo: Regions, columnsFrom: [Region ID], columnsTo: [Code]}}
  Regions:
    code: regions{crm}
    columns:
      Code: {{code: code, abstractType: string}}
      Name: {{code: name, abstractType: string}}
dimensions:
  Region: {{dataObject: Regions, column: Name, resultType: string}}
  Event Time: {{dataObject: Events, column: Event Time, resultType: timestamp, timeGrain: hour}}
measures:
  Revenue:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: decimal
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      timeDimension: Event Time
      grain: hour
      offset: {"-3600" if unit == "second" else "-60" if unit == "minute" else "-1"}
      offsetGrain: {unit}
      comparison: previousValue
"""

    tables = {
        "events": "CREATE TABLE events AS SELECT * FROM (VALUES "
        + ", ".join(
            f"({repr(r) if r else 'NULL'}, TIMESTAMP {t!r}, CAST({a} AS DECIMAL(18, 2)))"
            for _, r, t, a in ROWS
            if t
        )
        + ") v(region, event_time, amount)",
        "regions": "CREATE TABLE regions AS SELECT * FROM "
        "(VALUES ('north', 'North'), ('south', 'South')) v(code, name)",
    }
    paths = {name: str(tmp_path / f"{name}.duckdb") for name in ("shop", "crm", "all")}
    for name, held in (("shop", ["events"]), ("crm", ["regions"]), ("all", [*tables])):
        connection = duckdb.connect(paths[name])
        for table in held:
            connection.execute(tables[table])
        connection.close()
    asked = QueryObject.model_validate(
        {"select": {"dimensions": ["Event Time", "Region"], "measures": ["Revenue", "Prior"]}}
    )

    single = CompilationPipeline().compile(asked, load(yaml(False)), "duckdb")
    plan = CompilationPipeline().compile(asked, load(yaml(True)), "duckdb").federation
    assert plan is not None
    everything = duckdb.connect(paths["all"], read_only=True)
    want = sorted((tuple(r) for r in everything.execute(single.sql).fetchall()), key=repr)
    everything.close()
    combined = legs_registered(paths, plan)
    got = sorted((tuple(r) for r in combined.execute(plan.combine_sql).fetchall()), key=repr)

    assert got == want
    assert len(want) == len(
        {(floor(datetime.fromisoformat(t), "hour"), r) for _, r, t, _ in ROWS if t}
    )
    assert any(row[3] is not None for row in want)
