# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The fiscal year: ``settings.fiscalYearStartMonth`` and the fiscal grains.

Every bucket is checked against :func:`_fiscal_start`, which counts months
(no truncation or shifting, the way the compiler builds the SQL), on DuckDB.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

import duckdb
import pytest
import yaml

from orionbelt.api.schemas import ModelSettingsInfo
from orionbelt.compiler.federation import _combine_settings
from orionbelt.compiler.period_literals import period_bounds
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel, TimeGrain, grain_derives
from orionbelt.service.model_store import ModelStore, ModelValidationError

PIPELINE = CompilationPipeline()

MODEL = """\
version: 1.0
settings:
  fiscalYearStartMonth: {start}
dataObjects:
  Sales:
    code: SALES
    database: WH
    schema: PUBLIC
    columns:
      Sale ID: {{code: ID, abstractType: int, primaryKey: true}}
      Sale Date: {{code: SDATE, abstractType: date}}
      Amount: {{code: AMOUNT, abstractType: float, numClass: additive}}
dimensions:
  Sale Date:
    dataObject: Sales
    column: Sale Date
    resultType: date
  Fiscal Quarter:
    dataObject: Sales
    column: Sale Date
    resultType: date
    timeGrain: fiscal_quarter
measures:
  Revenue:
    columns: [{{dataObject: Sales, column: Amount}}]
    resultType: float
    aggregation: sum
metrics:
  Revenue FYTD:
    type: cumulative
    measure: Revenue
    timeDimension: Sale Date
    grainToDate: fiscal_year
  Revenue FQTD:
    type: cumulative
    measure: Revenue
    timeDimension: Sale Date
    grainToDate: fiscal_quarter
  Revenue Year Ago:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod:
      timeDimension: Sale Date
      grain: fiscal_quarter
      offset: -1
      offsetGrain: fiscal_year
      comparison: previousValue
"""

#: One sale on the 1st and one on the 28th of each month of 2025 and 2026, so
#: every fiscal boundary has a sale on each side of it.
DAYS = [
    date(year, month, day) for year in (2025, 2026) for month in range(1, 13) for day in (1, 28)
]


def _fiscal_start(day: date, grain: str, start: int) -> date:
    """The first day of *day*'s fiscal quarter or year, counted in months."""
    length = 3 if grain == "fiscal_quarter" else 12
    month = day.year * 12 + day.month - 1
    first = month - (month - (start - 1)) % length
    return date(first // 12, first % 12 + 1, 1)


def _model(start: int) -> SemanticModel:
    store = ModelStore()
    return store.get_model(store.load_model(MODEL.format(start=start)).model_id)


def _connect(days: list[date] = DAYS) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute('CREATE SCHEMA "PUBLIC"')
    con.execute('CREATE TABLE "PUBLIC"."SALES" (ID INT, SDATE DATE, AMOUNT DOUBLE)')
    con.executemany(
        'INSERT INTO "PUBLIC"."SALES" VALUES (?, ?, ?)',
        [(i, day, float(i + 1)) for i, day in enumerate(days)],
    )
    return con


def _amount(day: date, days: list[date] = DAYS) -> float:
    return float(days.index(day) + 1)


def _rows(
    model: SemanticModel, query: dict[str, Any], con: duckdb.DuckDBPyConnection | None = None
):
    sql = PIPELINE.compile(QueryObject.model_validate(query), model, "duckdb").sql
    return (con or _connect()).execute(sql).fetchall()


def _expected(grain: str, start: int, days: list[date] = DAYS) -> dict[date, float]:
    totals: dict[date, float] = defaultdict(float)
    for day in days:
        totals[_fiscal_start(day, grain, start)] += _amount(day, days)
    return dict(totals)


STARTS = [1, 2, 4, 7, 10, 12]


class TestGrainRules:
    @pytest.mark.parametrize(
        ("requested", "held", "start", "derives"),
        [
            (TimeGrain.FISCAL_QUARTER, TimeGrain.MONTH, 2, True),  # months always
            (TimeGrain.FISCAL_QUARTER, TimeGrain.QUARTER, 7, True),  # July starts a quarter
            (TimeGrain.FISCAL_QUARTER, TimeGrain.QUARTER, 2, False),  # February does not
            (TimeGrain.FISCAL_YEAR, TimeGrain.QUARTER, 10, True),
            (TimeGrain.FISCAL_YEAR, TimeGrain.QUARTER, 11, False),
            (TimeGrain.FISCAL_YEAR, TimeGrain.YEAR, 1, True),  # the calendar year
            (TimeGrain.FISCAL_YEAR, TimeGrain.YEAR, 7, False),
            (TimeGrain.FISCAL_YEAR, TimeGrain.FISCAL_QUARTER, 2, True),
            (TimeGrain.YEAR, TimeGrain.FISCAL_YEAR, 7, False),
            (TimeGrain.MONTH, TimeGrain.FISCAL_QUARTER, 7, False),
            (TimeGrain.FISCAL_QUARTER, TimeGrain.DAY, 2, True),
            (TimeGrain.FISCAL_QUARTER, TimeGrain.WEEK, 7, False),
            (TimeGrain.WEEK, TimeGrain.FISCAL_QUARTER, 7, False),
        ],
    )
    def test_what_derives_what(
        self, requested: TimeGrain, held: TimeGrain, start: int, derives: bool
    ) -> None:
        assert grain_derives(requested, held, start) is derives

    def test_a_column_of_quarters_answers_a_fiscal_quarter_only_on_a_quarter_start(self) -> None:
        raw = yaml.safe_load(MODEL.format(start=2))
        raw["dataObjects"]["Sales"]["columns"]["Sale Date"]["grain"] = "quarter"
        with pytest.raises(ModelValidationError) as refused:
            ModelStore().load_model(yaml.safe_dump(raw))
        [error] = [e for e in refused.value.errors if e.path == "dimensions.Fiscal Quarter"]
        assert error.code == "GRAIN_FINER_THAN_DECLARED"
        assert "a fiscal quarter is no set of whole quarters" in error.message
        raw["settings"]["fiscalYearStartMonth"] = 7
        raw["metrics"] = {}  # grain-to-date over quarters is held to the rule too
        ModelStore().load_model(yaml.safe_dump(raw))


class TestSetting:
    def test_january_by_default(self) -> None:
        raw = yaml.safe_load(MODEL.format(start=1))
        del raw["settings"]
        assert ModelStore().load_model(yaml.safe_dump(raw))

    @pytest.mark.parametrize("value", [0, 13, "7", True, None])
    def test_a_month_outside_1_to_12_is_refused(self, value: object) -> None:
        raw = yaml.safe_load(MODEL.format(start=1))
        raw["settings"]["fiscalYearStartMonth"] = value
        with pytest.raises(ModelValidationError) as refused:
            ModelStore().load_model(yaml.safe_dump(raw))
        assert {e.code for e in refused.value.errors} == {"INVALID_SETTING"}
        assert refused.value.errors[0].path == "settings.fiscalYearStartMonth"

    def test_the_federated_combine_step_keeps_it(self) -> None:
        assert _combine_settings(_model(7)).fiscal_year_start_month == 7

    def test_settings_report_it(self) -> None:
        settings = _model(7).settings
        assert settings is not None
        info = ModelSettingsInfo(**settings.model_dump(by_alias=False))
        assert info.model_dump(by_alias=True)["fiscalYearStartMonth"] == 7


class TestBuckets:
    @pytest.mark.parametrize("start", STARTS)
    @pytest.mark.parametrize("grain", ["fiscal_quarter", "fiscal_year"])
    def test_each_sale_lands_in_its_fiscal_period(self, grain: str, start: int) -> None:
        rows = _rows(
            _model(start),
            {"select": {"dimensions": [f"Sale Date:{grain}"], "measures": ["Revenue"]}},
        )
        assert dict(rows) == _expected(grain, start)

    def test_a_dimension_declaring_the_grain(self) -> None:
        rows = _rows(
            _model(2), {"select": {"dimensions": ["Fiscal Quarter"], "measures": ["Revenue"]}}
        )
        assert dict(rows) == _expected("fiscal_quarter", 2)

    @pytest.mark.parametrize("dialect", sorted(DialectRegistry.available()))
    def test_every_dialect_compiles_it(self, dialect: str) -> None:
        query = {"select": {"dimensions": ["Sale Date:fiscal_year"], "measures": ["Revenue"]}}
        sql = PIPELINE.compile(QueryObject.model_validate(query), _model(7), dialect).sql
        assert "fiscal" not in sql.lower()  # rendered, not passed through


class TestFilters:
    @pytest.mark.parametrize(
        ("literal", "start", "bounds"),
        [
            ("FY2027", 7, (date(2026, 7, 1), date(2027, 7, 1))),
            ("fy2027-q2", 7, (date(2026, 10, 1), date(2027, 1, 1))),
            ("FY2027-Q4", 2, (date(2026, 11, 1), date(2027, 2, 1))),
            ("FY2027", 1, (date(2027, 1, 1), date(2028, 1, 1))),
            ("FY2027", 12, (date(2026, 12, 1), date(2027, 12, 1))),
        ],
    )
    def test_an_fy_literal_is_named_after_the_year_it_ends_in(
        self, literal: str, start: int, bounds: tuple[date, date]
    ) -> None:
        assert period_bounds(literal, start) == bounds

    def test_an_fy_literal_a_date_cannot_bound_is_refused(self) -> None:
        with pytest.raises(ValueError):
            period_bounds("FY9999", 1)

    @pytest.mark.parametrize("literal", ["FY2026", "FY2026-Q3"])
    def test_an_fy_literal_filters_its_fiscal_period(self, literal: str) -> None:
        first, end = period_bounds(literal, 7)
        rows = _rows(
            _model(7),
            {
                "select": {"measures": ["Revenue"]},
                "where": [{"field": "Sale Date", "op": "=", "value": literal}],
            },
        )
        assert rows == [(sum(_amount(d) for d in DAYS if first <= d < end),)]

    def test_a_fiscal_grained_dimension_filters_by_its_period(self) -> None:
        rows = _rows(
            _model(2),
            {
                "select": {"measures": ["Revenue"]},
                "where": [{"field": "Fiscal Quarter", "op": "=", "value": "2025-05-01"}],
            },
        )
        # February 2025 starts a fiscal quarter with a February start; May the next.
        assert rows == [(_expected("fiscal_quarter", 2)[date(2025, 5, 1)],)]

    @pytest.mark.parametrize("start", [2, 7])
    @pytest.mark.parametrize("unit", ["fiscal_quarter", "fiscal_year"])
    def test_this_fiscal_period(self, unit: str, start: int) -> None:
        today = date.today()
        current = _fiscal_start(today, unit, start)
        # Today once, also where it starts the period.
        days = sorted({current - timedelta(days=1), current, today})
        rows = _rows(
            _model(start),
            {
                "select": {"measures": ["Revenue"]},
                "where": [
                    {
                        "field": "Sale Date",
                        "op": "relative",
                        "value": {
                            "unit": unit,
                            "count": 1,
                            "direction": "past",
                            "include_current": True,
                            "calendar": True,
                        },
                    }
                ],
            },
            _connect(days),
        )
        assert rows == [(sum(_amount(d, days) for d in days if d >= current),)]


class TestMetrics:
    @pytest.mark.parametrize(
        ("metric", "grain"), [("Revenue FYTD", "fiscal_year"), ("Revenue FQTD", "fiscal_quarter")]
    )
    def test_grain_to_date_restarts_at_the_fiscal_period(self, metric: str, grain: str) -> None:
        rows = _rows(
            _model(7),
            {"select": {"dimensions": ["Sale Date:month"], "measures": [metric]}},
        )
        monthly: dict[date, float] = defaultdict(float)
        for day in DAYS:
            monthly[day.replace(day=1)] += _amount(day)
        expected, running, period = {}, 0.0, None
        for month in sorted(monthly):
            if _fiscal_start(month, grain, 7) != period:
                running, period = 0.0, _fiscal_start(month, grain, 7)
            running += monthly[month]
            expected[month] = running
        assert dict(rows) == expected

    def test_grain_to_date_as_of_a_day(self) -> None:
        rows = _rows(
            _model(7),
            {"select": {"measures": ["Revenue FYTD"]}, "asOf": "2026-08-15"},
        )
        # FY2027 started on 2026-07-01: July and August 2026 so far.
        assert rows == [
            (sum(_amount(d) for d in DAYS if date(2026, 7, 1) <= d <= date(2026, 8, 15)),)
        ]

    def test_the_same_fiscal_quarter_a_year_ago(self) -> None:
        rows = _rows(
            _model(2),
            {
                "select": {
                    "dimensions": ["Sale Date:fiscal_quarter"],
                    "measures": ["Revenue", "Revenue Year Ago"],
                }
            },
        )
        totals = _expected("fiscal_quarter", 2)
        for bucket, _revenue, year_ago in rows:
            prior = date(bucket.year - 1, bucket.month, 1)
            assert year_ago == totals.get(prior)

    def test_a_span_of_fiscal_quarters_is_a_span_of_quarters(self) -> None:
        def span(unit: str) -> list[tuple[Any, ...]]:
            raw = yaml.safe_load(MODEL.format(start=2))
            raw["metrics"] = {
                "Trailing": {
                    "type": "cumulative",
                    "measure": "Revenue",
                    "timeDimension": "Sale Date",
                    "windowSpan": {"count": 2, "unit": unit},
                }
            }
            store = ModelStore()  # loading exports the model's graph, spans included
            model = store.get_model(store.load_model(yaml.safe_dump(raw)).model_id)
            query = {"select": {"dimensions": ["Sale Date:month"], "measures": ["Trailing"]}}
            return sorted(_rows(model, query))

        assert span("fiscal_quarter") == span("quarter")

    def test_fill_steps_by_fiscal_quarters(self) -> None:
        days = [date(2025, 2, 10), date(2025, 11, 10)]  # a February start: FQ1 and FQ4
        rows = _rows(
            _model(2),
            {
                "select": {"dimensions": ["Sale Date:fiscal_quarter"], "measures": ["Revenue"]},
                "fill": True,
            },
            _connect(days),
        )
        assert sorted(bucket for bucket, _ in rows) == [
            date(2025, 2, 1),
            date(2025, 5, 1),
            date(2025, 8, 1),
            date(2025, 11, 1),
        ]


class TestOssie:
    def _obml(self) -> dict[str, Any]:
        return yaml.safe_load(MODEL.format(start=2))

    def test_fiscal_grain_to_date_is_written_in_ossie_sql(self) -> None:
        from osi_orionbelt._ossie_sql import subset_violations
        from osi_orionbelt._portable import PortableRenderer

        sql = PortableRenderer(self._obml(), ossie=True).metric("Revenue FYTD")
        assert "DATEADD(month, 1, DATE_TRUNC('year', DATEADD(month, -1, " in sql
        assert subset_violations(sql) == []

    def test_the_setting_and_the_grain_survive_a_round_trip(self) -> None:
        import osi_orionbelt.converter as conv

        obml = conv.OSItoOBML(conv.OBMLtoOSI(self._obml()).convert()).convert()
        assert obml["settings"]["fiscalYearStartMonth"] == 2
        assert obml["dimensions"]["Fiscal Quarter"]["timeGrain"] == "fiscal_quarter"
