# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A period-over-period offset is a whole number of periods, at every grain.

The offset moves the start of each period to the start of the one it is
compared with. Ten days before a month, three days before a week or a month
before a quarter is no period's start, so the prior value read empty for every
period, without an error. A month before a week lands on one only when the
weekday happens to repeat. Such an offset is refused, as one in hours, minutes
or seconds already was (``test_pop_sub_day.py``).

The accepted offsets are run on DuckDB: each period's prior value is the
revenue of the period its start moves to, computed in Python.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import calendar_unit
from tests.integration._pop_sub_day import Offset, load, shift

duckdb = pytest.importorskip("duckdb")

MODEL = """\
version: 1.0
settings: {{fiscalYearStartMonth: 2}}
dataObjects:
  Sales:
    code: sales
    schema: main
    columns:
      Amount: {{code: amount, abstractType: float}}
      Sold On: {{code: sold_on, abstractType: date}}
dimensions:
  Sold On: {{dataObject: Sales, column: Sold On, resultType: date}}
measures:
  Revenue: {{columns: [{{dataObject: Sales, column: Amount}}], resultType: float, aggregation: sum}}
metrics:
  Prior:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      timeDimension: Sold On
      grain: {grain}
      offset: {offset}
      offsetGrain: {unit}
      comparison: previousValue
"""

#: One sale a day for 800 days from a leap year's first day, each amount its own.
FIRST_DAY = date(2024, 1, 1)
DAYS = 800

HINTS = {
    "minute": (
        "Use any offset in minutes, hours, days, weeks, months, quarters or years, "
        "or a multiple of 60 seconds."
    ),
    "hour": (
        "Use any offset in hours, days, weeks, months, quarters or years, "
        "or a multiple of 60 minutes or of 3600 seconds."
    ),
    "day": "Use any offset in days, weeks, months, quarters or years.",
    "week": "Use any offset in weeks, or a multiple of 7 days.",
    "month": "Use any offset in months, quarters or years.",
    "quarter": "Use any offset in quarters or years, or a multiple of 3 months.",
    "fiscal_quarter": "Use any offset in quarters or years, or a multiple of 3 months.",
    "year": "Use any offset in years, or a multiple of 4 quarters or of 12 months.",
    "fiscal_year": "Use any offset in years, or a multiple of 4 quarters or of 12 months.",
}


@pytest.fixture(scope="module")
def con() -> Iterator[Any]:
    connection = duckdb.connect()
    connection.execute("CREATE TABLE sales (amount DOUBLE, sold_on DATE)")
    connection.executemany(
        "INSERT INTO sales VALUES (?, ?)",
        [(day + 1, FIRST_DAY + timedelta(days=day)) for day in range(DAYS)],
    )
    yield connection
    connection.close()


def _sql(grain: str, offset: int, unit: str) -> str:
    model = load(MODEL.format(grain=grain, offset=offset, unit=unit))
    asked = QueryObject.model_validate(
        {"select": {"dimensions": ["Sold On"], "measures": ["Revenue", "Prior"]}}
    )
    return CompilationPipeline().compile(asked, model, "duckdb").sql


class TestRefused:
    @pytest.mark.parametrize(
        ("grain", "offset", "unit"),
        [
            ("month", -10, "day"),
            ("month", -30, "day"),
            # Lands on a month start after a month of 31 days only.
            ("month", -31, "day"),
            ("month", -4, "week"),
            ("week", -3, "day"),
            ("week", 3, "day"),
            # A week start a month or a year on is one only by chance.
            ("week", -1, "month"),
            ("week", -1, "quarter"),
            ("week", -1, "year"),
            ("week", -1, "fiscal_year"),
            ("quarter", -1, "month"),
            ("quarter", -2, "month"),
            ("quarter", -91, "day"),
            ("quarter", -13, "week"),
            ("year", -6, "month"),
            ("year", -2, "quarter"),
            ("year", -365, "day"),
            ("year", -52, "week"),
            ("fiscal_quarter", -1, "month"),
            ("fiscal_quarter", -1, "day"),
            ("fiscal_year", -1, "quarter"),
            ("fiscal_year", -1, "fiscal_quarter"),
            # The sub-day refusal, unchanged but for its hint.
            ("day", -36, "hour"),
            ("hour", -90, "minute"),
            ("minute", -30, "second"),
        ],
    )
    def test_an_offset_that_is_not_whole_periods(self, grain: str, offset: int, unit: str) -> None:
        with pytest.raises(ResolutionError) as caught:
            _sql(grain, offset, unit)

        [error] = caught.value.errors
        assert error.code == "INVALID_METRIC"
        assert error.path == "metrics"
        assert f"compares each {grain} with the one {abs(offset)} {unit}(s) away" in (error.message)
        assert f"not a whole number of {grain}s" in error.message
        assert error.hint == HINTS[grain]
        assert error.context == {
            "metric": "Prior",
            "grain": grain,
            "offset": offset,
            "offsetGrain": unit,
        }


class TestAccepted:
    @pytest.mark.parametrize(
        ("grain", "offset", "unit"),
        [
            ("day", -1, "day"),
            ("day", -1, "week"),
            ("day", -1, "month"),
            ("day", -1, "quarter"),
            ("day", -1, "year"),
            ("day", -1, "fiscal_year"),
            ("week", -1, "week"),
            ("week", -52, "week"),
            ("week", -7, "day"),
            ("week", 14, "day"),
            ("month", -1, "month"),
            ("month", -1, "quarter"),
            ("month", -1, "year"),
            ("quarter", -1, "quarter"),
            ("quarter", -1, "year"),
            ("quarter", -3, "month"),
            ("quarter", -6, "month"),
            ("year", -1, "year"),
            ("year", -4, "quarter"),
            ("year", -12, "month"),
            ("fiscal_quarter", -1, "fiscal_quarter"),
            ("fiscal_quarter", -1, "quarter"),
            ("fiscal_quarter", -3, "month"),
            ("fiscal_quarter", -1, "fiscal_year"),
            ("fiscal_year", -1, "fiscal_year"),
            ("fiscal_year", -4, "quarter"),
            ("fiscal_year", -12, "month"),
        ],
    )
    def test_the_prior_value_is_the_period_the_offset_reaches(
        self, con: Any, grain: str, offset: int, unit: str
    ) -> None:
        rows = con.execute(_sql(grain, offset, unit)).fetchall()
        revenue = {period: value for period, value, _ in rows}
        step = Offset(offset, calendar_unit(unit))

        assert [prior for _, _, prior in rows] == [
            revenue.get(shift(period, step)) for period, _, _ in rows
        ]
        assert any(prior is not None for _, _, prior in rows)
