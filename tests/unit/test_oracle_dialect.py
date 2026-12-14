# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Oracle dialect (23ai and later): the SQL it writes where Oracle differs.

Each rule here was probed on Oracle AI Database 26ai Free 23.26 with the
ORA- error the other engines' SQL raises; see ``design/PLAN_Oracle_Dialect.md``.
The compiled queries were also run there against the commerce seed and gave
the DuckDB rows.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    Literal,
    OrderByItem,
    RelativeDateRange,
    UnaryOp,
    Unnest,
    UtcMoment,
    WindowFunction,
)
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.time_lookback import null_safe_eq
from orionbelt.compiler.type_resolver import (
    partial_squares,
    partial_sums,
    resolve_measure_cast_type,
)
from orionbelt.dialect.base import UnsupportedNestedAccessError
from orionbelt.dialect.oracle import OracleDialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import AggregationType, SemanticModel, TimeGrain
from orionbelt.models.types import DecimalType, OBMLType, parse_data_type
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

ORACLE = OracleDialect()

#: The Gregorian months from year 0 to a truncated date: a format, a column.
_MONTH_NUMBER = (
    """(EXTRACT(YEAR FROM TRUNC("{1}", '{0}')) * 12 + EXTRACT(MONTH FROM TRUNC("{1}", '{0}')))"""
)
ORDER_DATE = ColumnRef(name="ORDER_DATE", table="Orders", abstract_type="date")
COUNTRY = ColumnRef(name="COUNTRY", table="Customers", abstract_type="string")


def _compile(query: dict, model: SemanticModel) -> str:
    return CompilationPipeline().compile(QueryObject.model_validate(query), model, "oracle").sql


def test_registered() -> None:
    assert "oracle" in DialectRegistry.available()
    assert isinstance(DialectRegistry.get("oracle"), OracleDialect)


class TestAliasesAndLimits:
    def test_a_relation_alias_has_no_as(self) -> None:
        """``FROM t AS a`` and ``FROM (...) AS a`` are ORA-03048."""
        assert ORACLE.alias_relation('"t"', '"a"') == '"t" "a"'

    @pytest.mark.parametrize(
        ("limit", "offset", "clauses"),
        [
            (10, 5, ["OFFSET 5 ROWS", "FETCH NEXT 10 ROWS ONLY"]),
            (10, None, ["FETCH NEXT 10 ROWS ONLY"]),
            (None, 5, ["OFFSET 5 ROWS"]),
            (0, None, ["FETCH NEXT 0 ROWS ONLY"]),
            (None, None, []),
        ],
    )
    def test_rows_are_limited_by_offset_and_fetch(
        self, limit: int | None, offset: int | None, clauses: list[str]
    ) -> None:
        """``LIMIT`` is ORA-03049; ``OFFSET`` comes before ``FETCH``."""
        assert ORACLE.limit_clauses(limit, offset) == clauses

    def test_a_compiled_query(self, sales_model: SemanticModel) -> None:
        sql = _compile(
            {
                "select": {"dimensions": ["Customer Country"], "measures": ["Revenue"]},
                "orderBy": [{"field": "Revenue", "direction": "desc"}],
                "limit": 10,
                "offset": 5,
            },
            sales_model,
        )
        assert '"PUBLIC"."ORDERS" "Orders"' in sql
        assert '"PUBLIC"."CUSTOMERS" "Customers" ON' in sql
        assert "LIMIT" not in sql
        assert sql.endswith("OFFSET 5 ROWS\nFETCH NEXT 10 ROWS ONLY")

    def test_a_table_is_schema_and_name(self) -> None:
        """A schema is a user; a database is not part of a name."""
        assert ORACLE.format_table_ref("WAREHOUSE", "SALES", "ORDERS") == '"SALES"."ORDERS"'
        assert ORACLE.format_table_ref("", "", "ORDERS") == '"ORDERS"'


class TestGroupingByPeriod:
    def test_keys_are_their_sql(self) -> None:
        """A position is a constant unless the session enables it (ORA-03162)."""
        assert ORACLE.group_by_keys([(1, '"a"."x"'), (2, "TRUNC(y)")]) == '"a"."x", TRUNC(y)'

    def test_a_scalar_subquery_beside_aggregates_is_aggregated(self) -> None:
        """Without a ``GROUP BY`` it is ORA-00937."""
        assert ORACLE.ungrouped_value("(SELECT d FROM s)") == "MAX((SELECT d FROM s))"

    def test_period_over_period(self, sales_model: SemanticModel) -> None:
        sql = _compile(
            {"select": {"dimensions": ["Order Date"], "measures": ["Revenue MoM Change"]}},
            sales_model,
        )
        assert not re.search(r"GROUP BY \d", sql), sql
        assert 'MAX((SELECT spine_date FROM "date_spine" WHERE 1 = 0))' in sql
        assert (
            'CAST((SELECT min_date FROM "date_range")'
            " + NUMTOYMINTERVAL((spine_block * 1000 + spine_place), 'MONTH')"
        ) in sql
        assert "CONNECT BY LEVEL <= FLOOR(((EXTRACT(YEAR FROM (SELECT max_date" in sql
        assert '\n  ) "__ob_pop_src"' in sql and "\n) spine" in sql


class TestTypes:
    @pytest.mark.parametrize(
        ("obml", "rendered"),
        [
            ("bigint", "NUMBER(19)"),
            ("integer", "NUMBER(10)"),
            ("double", "BINARY_DOUBLE"),
            ("string", "VARCHAR2(4000)"),
            ("time", "VARCHAR2(4000)"),
            ("date", "DATE"),
            ("timestamp", "TIMESTAMP"),
            ("boolean", "BOOLEAN"),
            ("decimal(18, 2)", "DECIMAL(18, 2)"),
        ],
    )
    def test_an_obml_type(self, obml: str, rendered: str) -> None:
        """``BIGINT``, ``TEXT``, a bare ``VARCHAR`` and ``TIME`` do not exist here."""
        assert ORACLE.render_obml_type(parse_data_type(obml)) == rendered

    @pytest.mark.parametrize(
        ("abstract", "rendered"),
        [("string", "VARCHAR2(4000)"), ("int", "NUMBER(10)"), ("float", "BINARY_DOUBLE")],
    )
    def test_an_abstract_type(self, abstract: str, rendered: str) -> None:
        sql = ORACLE.compile_expr(Cast(expr=Literal.null(), type_name=abstract))
        assert sql == f"CAST(NULL AS {rendered})"

    def test_a_zoned_column_is_stored_with_its_zone(self) -> None:
        assert ORACLE.stored_type("timestamp_tz") == "TIMESTAMP WITH TIME ZONE"


class TestDates:
    def test_a_cast_to_a_date_cuts_the_time(self) -> None:
        """A ``DATE`` carries a time of day, which ``CAST`` keeps."""
        at = ColumnRef(name="AT", table="Events", abstract_type="timestamp")
        sql = ORACLE.compile_expr(Cast(expr=at, type_name="date"))
        assert sql == 'TRUNC(CAST("Events"."AT" AS DATE))'

    def test_a_date_column_is_its_day(self) -> None:
        """Oracle's ``DATE`` keeps a time of day, an OBML date has none: two
        times of one day were two groups, and ``COUNT(DISTINCT)`` counted times."""
        assert ORACLE.compile_expr(ORDER_DATE) == 'TRUNC("Orders"."ORDER_DATE")'
        assert ORACLE.compile_expr(Cast(expr=ORDER_DATE, type_name="date")) == (
            'TRUNC("Orders"."ORDER_DATE")'
        )
        counted = FunctionCall(name="COUNT", args=[ORDER_DATE], distinct=True)
        assert ORACLE.compile_expr(counted) == 'COUNT(DISTINCT TRUNC("Orders"."ORDER_DATE"))'
        untyped = ColumnRef(name="ORDER_DATE", table="Orders")
        assert ORACLE.compile_expr(untyped) == '"Orders"."ORDER_DATE"'

    def test_a_period_of_a_date_column_is_truncated_once(self) -> None:
        month = FunctionCall(name="date_trunc", args=[Literal.string("month"), ORDER_DATE])
        assert ORACLE.compile_expr(month) == """TRUNC("Orders"."ORDER_DATE", 'MM')"""
        hour = FunctionCall(name="date_trunc", args=[Literal.string("hour"), ORDER_DATE])
        assert ORACLE.compile_expr(hour) == """TRUNC(TRUNC("Orders"."ORDER_DATE"), 'HH24')"""

    def test_a_truncation_to_a_day_or_longer_is_a_date_already(self) -> None:
        month = FunctionCall(name="date_trunc", args=[Literal.string("month"), ORDER_DATE])
        sql = ORACLE.compile_expr(Cast(expr=month, type_name="date"))
        assert sql == """CAST(TRUNC("Orders"."ORDER_DATE", 'MM') AS DATE)"""

    @pytest.mark.parametrize(
        ("text", "kind", "rendered"),
        [
            ("2026-08-15", "date", "DATE '2026-08-15'"),
            ("2026-08-15 13:45:00", "date", "DATE '2026-08-15'"),
            ("2026-08-15", "timestamp", "TIMESTAMP '2026-08-15 00:00:00'"),
            ("2026-08-15T13:45", "timestamp", "TIMESTAMP '2026-08-15 13:45:00'"),
            ("2026-08-15 13:45:00.25", "timestamp", "TIMESTAMP '2026-08-15 13:45:00.25'"),
        ],
    )
    def test_a_text_literal_is_a_typed_literal(self, text: str, kind: str, rendered: str) -> None:
        """A cast of text reads it through ``NLS_DATE_FORMAT`` (ORA-01861)."""
        assert ORACLE.compile_expr(Cast(expr=Literal.string(text), type_name=kind)) == rendered

    def test_text_compared_with_a_date_is_typed(self) -> None:
        assert (
            ORACLE.compile_expr(
                BinaryOp(left=ORDER_DATE, op=">=", right=Literal.string("2026-01-01"))
            )
            == """"Orders"."ORDER_DATE" >= DATE '2026-01-01'"""
        )
        at = ColumnRef(name="AT", table="Events", abstract_type="timestamp")
        between = Between(
            expr=at, low=Literal.string("2026-01-01"), high=Literal.string("2026-03-31")
        )
        assert ORACLE.compile_expr(between).endswith(
            "BETWEEN DATE '2026-01-01' AND DATE '2026-03-31'"
        )
        listed = InList(expr=at, values=[Literal.string("2026-01-01")])
        assert ORACLE.compile_expr(listed).endswith("IN (DATE '2026-01-01')")

    def test_text_compared_with_a_time_read_in_a_zone_is_typed(self) -> None:
        at = ColumnRef(name="AT", table="Events", abstract_type="timestamp")
        read = InTimeZone(expr=at, zone="UTC", from_zone="UTC")
        sql = ORACLE.compile_expr(
            BinaryOp(left=read, op="<", right=Literal.string("2026-01-01 10:00:00"))
        )
        assert sql == """"Events"."AT" < TIMESTAMP '2026-01-01 10:00:00'"""

    @pytest.mark.parametrize("aggregate", ["MIN", "MAX", "max"])
    def test_text_compared_with_a_date_aggregate_is_typed(self, aggregate: str) -> None:
        """A filter on a ``min`` or ``max`` measure of a date (``HAVING``)."""
        value = FunctionCall(name=aggregate, args=[ORDER_DATE])
        sql = ORACLE.compile_expr(BinaryOp(left=value, op=">", right=Literal.string("2026-01-01")))
        assert sql.endswith("> DATE '2026-01-01'"), sql
        listed = InList(expr=value, values=[Literal.string("2026-01-01")])
        assert ORACLE.compile_expr(listed).endswith("IN (DATE '2026-01-01')")

    def test_text_compared_with_a_text_aggregate_stays_text(self) -> None:
        value = FunctionCall(name="MAX", args=[COUNTRY])
        sql = ORACLE.compile_expr(BinaryOp(left=value, op="=", right=Literal.string("2026-01-01")))
        assert sql.endswith("= '2026-01-01'"), sql

    def test_text_compared_with_text_stays_text(self) -> None:
        sql = ORACLE.compile_expr(
            BinaryOp(left=COUNTRY, op="=", right=Literal.string("2026-01-01"))
        )
        assert sql == """"Customers"."COUNTRY" = '2026-01-01'"""

    @pytest.mark.parametrize(
        ("grain", "rendered"),
        [
            (TimeGrain.YEAR, "TRUNC(x, 'YYYY')"),
            (TimeGrain.QUARTER, "TRUNC(x, 'Q')"),
            (TimeGrain.MONTH, "TRUNC(x, 'MM')"),
            (TimeGrain.WEEK, "TRUNC(x, 'IW')"),
            (TimeGrain.DAY, "TRUNC(x, 'DD')"),
            (TimeGrain.HOUR, "TRUNC(x, 'HH24')"),
            (TimeGrain.MINUTE, "TRUNC(x, 'MI')"),
            (TimeGrain.SECOND, "CAST(x AS DATE)"),
        ],
    )
    def test_a_grain_is_a_trunc(self, grain: TimeGrain, rendered: str) -> None:
        """No ``DATE_TRUNC`` (ORA-00904); never ``'D'``, which follows ``NLS_TERRITORY``."""
        x = ColumnRef(name="x")
        assert ORACLE.compile_expr(ORACLE.render_time_grain(x, grain)) == rendered.replace(
            "x", '"x"'
        )

    def test_a_sunday_week(self) -> None:
        dialect = OracleDialect()
        dialect.week_start = dialect.week_start.__class__("sunday")
        sql = dialect.compile_expr(dialect.render_time_grain(ColumnRef(name="x"), TimeGrain.WEEK))
        assert sql == """(TRUNC("x" + 1, 'IW') - 1)"""

    @pytest.mark.parametrize("week_start", ["monday", "sunday"])
    @pytest.mark.parametrize(
        "grain", [TimeGrain.WEEK, TimeGrain.FISCAL_QUARTER, TimeGrain.MONTH, TimeGrain.HOUR]
    )
    def test_a_period_cast_to_a_date_is_the_one_a_filter_compares(
        self, grain: TimeGrain, week_start: str
    ) -> None:
        """What the rows are grouped by and what a ``having`` on the period
        compares (``make_period_expr``, a ``date_trunc``) are one expression: a
        ``TRUNC`` around the week or the fiscal quarter grouped by alone was
        ORA-00979."""
        dialect = OracleDialect()
        dialect.week_start = dialect.week_start.__class__(week_start)
        dialect.fiscal_year_start_month = 8
        x = ColumnRef(name="x", abstract_type="timestamp")
        grouped = Cast(expr=dialect.render_time_grain(x, grain), type_name="date")
        trunc = FunctionCall(name="date_trunc", args=[Literal.string(grain.value), x])
        assert dialect.compile_expr(grouped) == dialect.compile_expr(
            Cast(expr=trunc, type_name="date")
        )

    def test_a_month_later_keeps_the_day_of_the_month(self) -> None:
        """``ADD_MONTHS`` takes 2026-02-28 to 2026-03-31; every other engine to
        03-28. The first of the month moves by an interval, and the days into the
        month come back, the target month's last day where they overflow."""
        target = "TRUNC(d, 'MM') + NUMTOYMINTERVAL(1, 'MONTH')"
        days_left = f"(30 - MOD(EXTRACT(DAY FROM {target} + 30), 31))"
        day = "EXTRACT(DAY FROM CAST(d AS TIMESTAMP(9))) - 1"
        assert ORACLE.date_add_sql("d", "month", 1) == (
            f"({target} + LEAST({day}, {days_left}) + (d - TRUNC(d)))"
        )
        assert ORACLE.date_add_sql("d", "day", -3) == "(d + NUMTODSINTERVAL(-3, 'DAY'))"
        assert ORACLE.date_add_sql("d", "week", 2) == "(d + NUMTODSINTERVAL(14, 'DAY'))"

    def test_a_period_start_moves_by_a_month_interval_alone(self) -> None:
        """The first of a month has no day another month lacks: no guard, one copy."""
        assert (
            ORACLE.period_start_add_sql("p", "quarter", -2)
            == "CAST(p + NUMTOYMINTERVAL(-6, 'MONTH') AS DATE)"
        )
        assert ORACLE.period_start_add_sql("p", "week", 1) == ORACLE.date_add_sql("p", "week", 1)

    def test_every_other_dialect_moves_a_period_start_as_any_date(self) -> None:
        for name in DialectRegistry.available():
            dialect = DialectRegistry.get(name)
            if name != "oracle":
                assert dialect.period_start_add_sql("p", "month", 1) == dialect.date_add_sql(
                    "p", "month", 1
                )

    @pytest.mark.parametrize(
        ("grain", "rendered"),
        [
            (TimeGrain.FISCAL_YEAR, ("YYYY", 7)),
            (TimeGrain.FISCAL_QUARTER, ("Q", 1)),
        ],
    )
    def test_a_fiscal_floor_writes_its_value_once(
        self, grain: TimeGrain, rendered: tuple[str, int]
    ) -> None:
        """Two catalog ``date_add`` calls wrote the value 36 times."""
        unit, shift = rendered
        months = f"NUMTOYMINTERVAL({shift}, 'MONTH')"
        dialect = OracleDialect()
        dialect.fiscal_year_start_month = 8
        sql = dialect.compile_expr(dialect.render_time_grain(ColumnRef(name="x"), grain))
        assert sql == (
            f"""CAST(TRUNC(TRUNC("x", 'MM') - {months}, '{unit}') + {months} AS TIMESTAMP(9))"""
        )

    @pytest.mark.parametrize("start", range(2, 13))
    def test_a_fiscal_period_counts_gregorian_months_in_any_session(self, start: int) -> None:
        """``ADD_MONTHS`` and ``LAST_DAY`` count the months of the session's
        ``NLS_CALENDAR``: under ``PERSIAN``, ``ADD_MONTHS`` takes 2026-01-01 three
        months on to 2026-03-31, and a fiscal year from April put 2026-03-31 in
        the next. ``TRUNC`` and interval arithmetic are Gregorian in every
        session; so is a fiscal period's floor, and a range of fiscal periods."""
        dialect = OracleDialect()
        dialect.fiscal_year_start_month = start
        x = ColumnRef(name="x")
        floors = [
            dialect.compile_expr(dialect.render_time_grain(x, grain))
            for grain in (TimeGrain.FISCAL_QUARTER, TimeGrain.FISCAL_YEAR)
        ]
        units = ("fiscal_quarter", "fiscal_year", "month", "quarter", "year")
        ranges = [
            dialect.compile_expr(
                RelativeDateRange(
                    column=x,
                    unit=unit,
                    count=2,
                    direction="past",
                    include_current=False,
                    calendar=True,
                    zone=zone,
                    grain=unit if zone else None,
                )
            )
            for unit in units
            for zone in (None, "Europe/Vienna")
        ]
        for sql in floors + ranges:
            assert "ADD_MONTHS" not in sql
            assert "LAST_DAY" not in sql

    @pytest.mark.parametrize(
        ("unit", "fragment"),
        [
            ("month", f"({_MONTH_NUMBER.format('MM', 'e')} - {_MONTH_NUMBER.format('MM', 's')})"),
            (
                "year",
                f"({_MONTH_NUMBER.format('YYYY', 'e')} - {_MONTH_NUMBER.format('YYYY', 's')}) / 12",
            ),
            ("day", "ROUND((TRUNC(\"e\", 'DD') - TRUNC(\"s\", 'DD')) * 1)"),
            ("hour", "ROUND((TRUNC(\"e\", 'HH24') - TRUNC(\"s\", 'HH24')) * 24)"),
        ],
    )
    def test_a_date_difference_counts_boundaries(self, unit: str, fragment: str) -> None:
        call = FunctionCall(
            name="date_diff",
            args=[Literal.string(unit), ColumnRef(name="s"), ColumnRef(name="e")],
        )
        assert ORACLE.compile_expr(call) == f"CAST({fragment} AS NUMBER(10))"

    def test_the_date_spine_connects_by_level(self) -> None:
        """A recursive ``WITH`` cannot nest in a CTE's body (ORA-32034). The
        periods are blocks of 1000 by the places in one: a single ``CONNECT BY``
        of millions of rows runs out of memory (ORA-30009)."""
        sql = ORACLE.render_date_spine_cte_sql("mn", "mx", "quarter", -1, "year")
        moved = "mn + NUMTOYMINTERVAL((spine_block * 1000 + spine_place) * 3, 'MONTH')"
        assert f"CAST({moved} AS DATE) AS spine_date" in sql
        months = (
            "((EXTRACT(YEAR FROM mx) * 12 + EXTRACT(MONTH FROM mx))"
            " - (EXTRACT(YEAR FROM mn) * 12 + EXTRACT(MONTH FROM mn)))"
        )
        assert f"CONNECT BY LEVEL <= FLOOR({months} / 3 / 1000) + 1" in sql
        assert "CONNECT BY LEVEL <= 1000\n" in sql
        assert f"WHERE (spine_block * 1000 + spine_place) <= {months} / 3\n" in sql
        assert "WITH" not in sql
        assert sql.endswith("\n) spine")
        days = ORACLE.render_date_spine_cte_sql("mn", "mx", "week", -1, "week")
        assert "CONNECT BY LEVEL <= FLOOR((mx - mn) / 7 / 1000) + 1" in days


DATE_MEASURES_YAML = """
version: 1.0
dataObjects:
  Orders:
    code: ORDERS
    schema: SALES
    columns:
      Order ID: {code: ORDER_ID, abstractType: string, primaryKey: true}
      Order Date: {code: ORDER_DATE, abstractType: date}
      Shipped At: {code: SHIPPED_AT, abstractType: timestamp}
      Country: {code: COUNTRY, abstractType: string}
      Amount: {code: AMOUNT, abstractType: decimal}
dimensions:
  Country: {dataObject: Orders, column: Country, resultType: string}
  Order Month: {dataObject: Orders, column: Order Date, resultType: date, timeGrain: month}
measures:
  First Order: {columns: [{dataObject: Orders, column: Order Date}], aggregation: min}
  First German Order:
    columns: [{dataObject: Orders, column: Order Date}]
    aggregation: min
    filters:
      - column: {dataObject: Orders, column: Country}
        operator: equals
        values: [{dataType: string, valueString: DE}]
  Last Order Overall:
    columns: [{dataObject: Orders, column: Order Date}]
    aggregation: max
    total: true
  Last Shipment: {columns: [{dataObject: Orders, column: Shipped At}], aggregation: max}
  Order Count: {columns: [{dataObject: Orders, column: Order ID}], aggregation: count}
  Revenue:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: sum
    dataType: "decimal(18, 2)"
  Opened On:
    columns: [{dataObject: Orders, column: Shipped At}]
    aggregation: min
    dataType: date
  Last Order: {columns: [{dataObject: Orders, column: Order Date}], aggregation: max}
metrics:
  Earliest Country Last Order:
    {type: reaggregate, measure: Last Order, per: [Country], aggregation: min}
  Countries Ordering: {type: reaggregate, measure: Last Order, per: [Country], aggregation: count}
  Running Last Order:
    {type: cumulative, measure: Last Order, timeDimension: Order Month, cumulativeType: max}
  Running Orders: {type: cumulative, measure: Order Count, timeDimension: Order Month}
  Previous Last Order:
    {type: window, windowFunction: lag, measure: Last Order, timeDimension: Order Month, offset: 1}
  Last Order Month Before:
    type: period_over_period
    expression: "{[Last Order]}"
    periodOverPeriod:
      {timeDimension: Order Month, grain: month, offset: -1, offsetGrain: month,
       comparison: previousValue}
  Declared Last Order: {expression: "{[Last Order]}", dataType: date}
"""


@pytest.fixture(scope="module")
def date_measures() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(DATE_MEASURES_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


class TestFilteredDateMeasures:
    """A filter on a date or time measure compares typed literals, however the
    query wraps it: the text is marked where the filter is built."""

    @pytest.mark.parametrize(
        ("measure", "op", "value", "typed"),
        [
            ("First Order", ">", "2026-01-01", "DATE '2026-01-01'"),
            ("First German Order", ">", "2026-01-01", "DATE '2026-01-01'"),
            ("First German Order", "between", ["2026-01-01", "2026-06-30"], "DATE '2026-06-30'"),
            ("Last Order Overall", ">=", "2026-01-01", "DATE '2026-01-01'"),
            ("Last Order Overall", "in", ["2026-12-31"], "IN (DATE '2026-12-31')"),
            ("Last Shipment", ">", "2026-01-01 10:00:00", "TIMESTAMP '2026-01-01 10:00:00'"),
        ],
    )
    def test_the_value_is_typed(
        self, date_measures: SemanticModel, measure: str, op: str, value: object, typed: str
    ) -> None:
        sql = _compile(
            {
                "select": {"dimensions": ["Country"], "measures": [measure]},
                "having": [{"field": measure, "op": op, "value": value}],
            },
            date_measures,
        )
        assert typed in sql, sql

    @pytest.mark.parametrize(("measure", "value"), [("Order Count", 3), ("Revenue", "100")])
    def test_a_number_compares_a_number(
        self, date_measures: SemanticModel, measure: str, value: object
    ) -> None:
        """A ``dataType`` that is a decimal, as well as a count."""
        sql = _compile(
            {
                "select": {"dimensions": ["Country"], "measures": [measure]},
                "having": [{"field": measure, "op": ">", "value": value}],
            },
            date_measures,
        )
        assert "DATE '" not in sql and "TIMESTAMP '" not in sql, sql

    def test_a_time_cast_to_a_date_compares_a_date(self, date_measures: SemanticModel) -> None:
        sql = _compile(
            {
                "select": {"dimensions": ["Country"], "measures": ["Opened On"]},
                "having": [{"field": "Opened On", "op": "<", "value": "2026-01-01"}],
            },
            date_measures,
        )
        assert sql.endswith("< DATE '2026-01-01'"), sql

    @pytest.mark.parametrize(
        ("metric", "dimension"),
        [
            ("Earliest Country Last Order", "Country"),
            ("Running Last Order", "Order Month"),
            ("Previous Last Order", "Order Month"),
            ("Last Order Month Before", "Order Month"),
            ("Declared Last Order", "Country"),
        ],
    )
    def test_a_metric_of_dates_compares_a_date(
        self, date_measures: SemanticModel, metric: str, dimension: str
    ) -> None:
        """A metric returning its base measure's dates, or declaring ``date``,
        however its wrapper moves the filter."""
        for op, value in ((">", "2026-01-01"), ("in", ["2026-01-01"])):
            sql = _compile(
                {
                    "select": {"dimensions": [dimension], "measures": [metric]},
                    "having": [{"field": metric, "op": op, "value": value}],
                },
                date_measures,
            )
            assert "DATE '2026-01-01'" in sql, sql

    @pytest.mark.parametrize(
        ("metric", "dimension"),
        [("Countries Ordering", "Country"), ("Running Orders", "Order Month")],
    )
    def test_a_metric_of_numbers_compares_a_number(
        self, date_measures: SemanticModel, metric: str, dimension: str
    ) -> None:
        """A count of a date measure's groups, and a running count, are numbers."""
        sql = _compile(
            {
                "select": {"dimensions": [dimension], "measures": [metric]},
                "having": [{"field": metric, "op": ">", "value": "3"}],
            },
            date_measures,
        )
        assert "DATE '" not in sql and "TIMESTAMP '" not in sql, sql

    def test_a_marked_value_is_typed_against_an_untyped_column(self) -> None:
        """A wrapper compares the filter with a CTE's column, which says no type."""
        alias = ColumnRef(name="Last Order Overall", table="having_window")
        marked = Literal(value="2026-01-01", temporal=True)
        sql = ORACLE.compile_expr(BinaryOp(left=alias, op=">=", right=marked))
        assert sql.endswith(">= DATE '2026-01-01'"), sql
        plain = ORACLE.compile_expr(BinaryOp(left=alias, op=">=", right=Literal.string("x")))
        assert plain.endswith(">= 'x'"), plain

    def test_a_case_of_dates_is_a_date(self) -> None:
        """What a filtered measure aggregates: the dates its filter keeps."""
        case = CaseExpr(
            when_clauses=[(BinaryOp(left=COUNTRY, op="=", right=Literal.string("DE")), ORDER_DATE)]
        )
        value = FunctionCall(name="MIN", args=[case])
        sql = ORACLE.compile_expr(BinaryOp(left=value, op=">", right=Literal.string("2026-01-01")))
        assert sql.endswith("> DATE '2026-01-01'"), sql

    def test_the_mark_is_not_part_of_a_literal(self) -> None:
        """Equal, hashed and shown alike: only Oracle reads it."""
        marked = Literal(value="2026-01-01", temporal=True)
        assert marked == Literal.string("2026-01-01")
        assert hash(marked) == hash(Literal.string("2026-01-01"))
        assert repr(marked) == repr(Literal.string("2026-01-01"))


class TestNow:
    def test_today_is_the_servers_without_a_zone(self) -> None:
        """The session's zone is the client machine's; ``SYSDATE`` is the server's."""
        assert ORACLE.current_date_sql() == "TRUNC(SYSDATE)"
        assert ORACLE._render_current_timestamp() == "CAST(SYSTIMESTAMP AS TIMESTAMP)"

    def test_today_in_a_zone(self) -> None:
        dialect = OracleDialect()
        dialect.today_zone = "Europe/Berlin"
        assert (
            dialect._render_today(dialect.current_date_sql())
            == "TRUNC(SYSTIMESTAMP AT TIME ZONE 'Europe/Berlin')"
        )

    def test_nothing_reads_the_session_zone(self, sales_model: SemanticModel) -> None:
        sql = _compile(
            {
                "select": {"dimensions": ["Customer Country"], "measures": ["Revenue"]},
                "where": [
                    {
                        "field": "Order Date",
                        "op": "relative",
                        "value": {"unit": "month", "count": 3, "direction": "past"},
                    }
                ],
            },
            sales_model,
        )
        assert "SYSTIMESTAMP AT TIME ZONE" in sql
        for session in ("CURRENT_DATE", "CURRENT_TIMESTAMP", "LOCALTIMESTAMP", "SESSIONTIMEZONE"):
            assert session not in sql


FISCAL_EVENTS_YAML = """
version: 1.0
settings: {queryTimezone: America/Santiago, fiscalYearStartMonth: 2}
dataObjects:
  Events:
    code: EVENTS
    columns:
      Event: {code: ID, abstractType: int, primaryKey: true}
      At: {code: STAMP, abstractType: timestamp_tz}
dimensions:
  Period: {dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: fiscal_year}
"""


def test_a_relative_range_on_a_fiscal_period_stays_small() -> None:
    """A month moved inside a fiscal floor, inside a range's bounds, each writing
    its operand several times over: this query was 56 MB on Oracle, 3.6 KB on
    DuckDB, and took sqlglot's check some 20 seconds."""
    raw, source_map = TrackedLoader().load_string(FISCAL_EVENTS_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    query = QueryObject.model_validate(
        {
            "select": {"fields": ["Events.Event"]},
            "where": [
                {
                    "field": "Period",
                    "op": "relative",
                    "value": {
                        "unit": "fiscal_quarter",
                        "count": 1,
                        "calendar": True,
                        "direction": "future",
                    },
                }
            ],
        }
    )
    oracle = CompilationPipeline().compile(query, model, "oracle").sql
    duckdb = CompilationPipeline().compile(query, model, "duckdb").sql
    assert len(oracle) < 10 * len(duckdb)


class TestTimeZones:
    def test_a_naive_time_is_declared_then_read(self) -> None:
        sql = ORACLE.compile_expr(
            InTimeZone(expr=ColumnRef(name="t"), zone="Europe/Berlin", from_zone="UTC")
        )
        read = "(FROM_TZ(CAST(\"t\" AS TIMESTAMP(9)), 'UTC') AT TIME ZONE 'Europe/Berlin')"
        assert sql.startswith(f"(SYS_EXTRACT_UTC({read}) + NUMTODSINTERVAL(")

    def test_an_aware_times_clock_is_its_utc_time_and_offset(self) -> None:
        """Not ``CAST(v AT TIME ZONE z AS TIMESTAMP)``, which groups the two 02:30
        of a night the clocks go back apart, while they compare equal."""
        sql = ORACLE.compile_expr(InTimeZone(expr=ColumnRef(name="t"), zone="Asia/Tokyo"))
        read = "(\"t\" AT TIME ZONE 'Asia/Tokyo')"
        assert sql == (
            f"(SYS_EXTRACT_UTC({read}) + NUMTODSINTERVAL(EXTRACT(TIMEZONE_HOUR FROM {read}) * 60"
            f" + EXTRACT(TIMEZONE_MINUTE FROM {read}), 'MINUTE'))"
        )
        assert "AS TIMESTAMP)" not in sql.replace('CAST("t" AS TIMESTAMP)', "")

    def test_a_clock_in_utc_is_the_utc_time(self) -> None:
        sql = ORACLE.compile_expr(InTimeZone(expr=ColumnRef(name="t"), zone="UTC"))
        assert sql == 'SYS_EXTRACT_UTC("t")'

    def test_a_utc_time_is_an_instant_at_an_offset(self) -> None:
        """The region ``'UTC'`` is the same instant, which thin mode cannot fetch
        (DPY-3022)."""
        sql = ORACLE.render_utc_moment(UtcMoment(expr=ColumnRef(name="t"), zone="Europe/Berlin"))
        assert sql == "FROM_TZ(CAST(\"t\" AS TIMESTAMP(9)), '+00:00')"

    def test_a_dates_first_moment_never_builds_a_skipped_midnight(self) -> None:
        """``FROM_TZ`` of a midnight the clocks skip is ORA-01878: the midnight is
        built at a numeric offset only, which ``TO_CHAR`` reads, never in the zone."""
        sql = ORACLE._render_date_moment("d", "America/Santiago")
        assert "FROM_TZ(CAST(d AS TIMESTAMP), TO_CHAR(" in sql
        assert "'America/Santiago')" not in sql.replace("AT TIME ZONE 'America/Santiago'", "")

    def test_a_dates_first_moment_writes_the_date_14_times(self) -> None:
        """It was 24, applied to each bound of a relative range."""
        assert ORACLE._render_date_moment("d", "America/Santiago").count("CAST(d AS") == 14


class TestDivision:
    def test_a_zero_divisor_is_a_case(self) -> None:
        """``NULLIF`` of a NULL the optimizer folded in is ORA-00932."""
        sql = ORACLE.compile_expr(
            BinaryOp(left=ColumnRef(name="a"), op="/", right=ColumnRef(name="b"))
        )
        assert sql == '"a" / CASE WHEN "b" = 0 THEN NULL ELSE "b" END'

    def test_nullif_is_a_case(self) -> None:
        call = FunctionCall(name="nullif", args=[ColumnRef(name="a"), Literal.number(0)])
        assert ORACLE.compile_expr(call) == 'CASE WHEN "a" = 0 THEN NULL ELSE "a" END'

    def test_integer_division_truncates(self) -> None:
        call = FunctionCall(name="div", args=[ColumnRef(name="a"), Literal.number(7)])
        assert ORACLE.compile_expr(call).startswith('TRUNC("a" / ')


def test_an_unnest_is_refused() -> None:
    """No ``UNNEST``: a nested object is read through its ``code``."""
    assert not ORACLE.capabilities.supports_from_unnest
    with pytest.raises(UnsupportedNestedAccessError):
        ORACLE.render_unnest(Unnest(parent_alias="c", column="labels", alias="l"))


def _call(text: str) -> str:
    """A catalog call written as a model formula, rendered for Oracle."""
    return ORACLE.compile_expr(parse_expression(tokenize_metric_formula(text)))


class TestCatalog:
    """The portable functions, where Oracle's names or answers differ. Each was
    run against Oracle 26ai: the catalog's examples give its documented values,
    but for ``split_part`` past the last field, NULL where it documents ``''``."""

    def test_substring_is_substr(self) -> None:
        assert _call("substring('abcdef', 2, 3)") == "SUBSTR('abcdef', 2, 3)"

    def test_concat_propagates_null(self) -> None:
        """``||`` reads NULL as the empty string."""
        sql = _call("concat('a', NULL, 'c')")
        assert sql.startswith("CASE WHEN 'a' IS NULL OR NULL IS NULL OR 'c' IS NULL THEN NULL")
        assert sql.endswith("ELSE ('a' || NULL || 'c') END")

    def test_position_is_instr_haystack_first(self) -> None:
        assert _call("position('cd', 'abcd')") == "INSTR('abcd', 'cd')"

    def test_split_part_matches_a_field_and_its_delimiter_or_the_end(self) -> None:
        """``INSTR`` counts ``'::'`` twice in ``'::::'``, and a delimiter added to
        the text pairs with its last ``':'``: ``'a::b:'``'s second field was ``'b'``."""
        sql = _call("split_part('a::b:', '::', 2)")
        assert sql.startswith("REGEXP_SUBSTR('a::b:', '(.*?)(' || REGEXP_REPLACE('::', ")
        assert sql.endswith(" || '|$)', 1, 2, 'n', 1)")

    def test_starts_and_ends_with_compare_the_affix(self) -> None:
        assert _call("starts_with('abcd', 'ab')") == "(SUBSTR('abcd', 1, LENGTH('ab')) = 'ab')"
        assert _call("ends_with('abcd', 'cd')") == (
            "(SUBSTR('abcd', GREATEST(LENGTH('abcd') - LENGTH('cd') + 1, 1)) = 'cd')"
        )

    def test_to_number_casts_with_a_default(self) -> None:
        sql = _call("to_number('4.6')")
        assert "AS BINARY_DOUBLE DEFAULT NULL ON CONVERSION ERROR)" in sql
        assert "REGEXP_LIKE(" in sql and "TRY_CAST" not in sql

    def test_a_number_to_number_is_text_with_a_point(self) -> None:
        """Cast to text, 4.6 was ``'4,6'`` under ``',.'``, which no numeral matches."""
        sql = ORACLE.compile_expr(
            FunctionCall(name="to_number", args=[Literal.number(Decimal("4.6"))])
        )
        assert "TO_CHAR(4.6, 'TM9', 'NLS_NUMERIC_CHARACTERS = ''.,''')" in sql
        assert "VARCHAR2" not in sql

    @pytest.mark.parametrize(
        "argument",
        [
            BinaryOp(left=ColumnRef(name="v"), op="+", right=Literal.number(0)),
            FunctionCall(name="abs", args=[ColumnRef(name="v")]),
            UnaryOp(op="-", operand=ColumnRef(name="v", abstract_type="decimal")),
            FunctionCall(name="SUM", args=[ColumnRef(name="v")]),
            CaseExpr(
                when_clauses=[
                    (Literal.boolean(True), FunctionCall(name="abs", args=[ColumnRef(name="v")]))
                ]
            ),
        ],
    )
    def test_a_numeric_expression_to_number_is_text_with_a_point(self, argument: Expr) -> None:
        """Arithmetic, a function or an aggregate of a number, a ``CASE`` of one:
        not only a literal, a column or a cast."""
        sql = ORACLE.compile_expr(FunctionCall(name="to_number", args=[argument]))
        assert "'TM9', 'NLS_NUMERIC_CHARACTERS = ''.,''')" in sql, sql

    def test_a_window_of_a_number_to_number_is_text_with_a_point(self) -> None:
        """``LAG`` returns its argument's type."""
        lagged = WindowFunction(
            func_name="LAG", args=[ColumnRef(name="v", abstract_type="decimal")]
        )
        sql = ORACLE.compile_expr(FunctionCall(name="to_number", args=[lagged]))
        assert "'TM9'" in sql, sql

    @pytest.mark.parametrize("function", ["LAG", "LEAD"])
    @pytest.mark.parametrize("kind", ["string", "date"])
    def test_a_window_of_text_or_dates_is_not_a_number(self, function: str, kind: str) -> None:
        """Its offset is a number, not its value: ``LAG(text, 1)`` as a number
        raised ORA-01722, of dates ORA-01821, where the answer is NULL."""
        value = ColumnRef(name="v", abstract_type=kind)
        window = WindowFunction(func_name=function, args=[value, Literal.number(1)])
        sql = ORACLE.compile_expr(FunctionCall(name="to_number", args=[window]))
        assert "'TM9'" not in sql, sql

    def test_a_coalesce_of_a_number_is_a_number(self) -> None:
        value = FunctionCall(name="coalesce", args=[ColumnRef(name="v"), Literal.number(0)])
        sql = ORACLE.compile_expr(FunctionCall(name="to_number", args=[value]))
        assert "'TM9'" in sql, sql

    @pytest.mark.parametrize("aggregate", ["MEDIAN", "PERCENTILE_CONT"])
    def test_a_median_of_dates_is_not_a_number(self, aggregate: str) -> None:
        """A median of dates is a date: as a number, ``TO_CHAR(.., 'TM9')`` raised
        ORA-01821, where its text is no numeral and the answer NULL."""
        day = ColumnRef(name="d", abstract_type="date")
        median = FunctionCall(name=aggregate, args=[day], fraction=Decimal("0.5"))
        sql = ORACLE.compile_expr(FunctionCall(name="to_number", args=[median]))
        assert "'TM9'" not in sql, sql

    def test_a_date_plus_days_is_not_a_number(self) -> None:
        day = ColumnRef(name="d", abstract_type="date")
        sql = ORACLE.compile_expr(
            FunctionCall(
                name="to_number", args=[BinaryOp(left=day, op="+", right=Literal.number(1))]
            )
        )
        assert "'TM9'" not in sql

    def test_to_number_reads_the_point_whatever_the_sessions_decimal_character(self) -> None:
        """Under ``NLS_NUMERIC_CHARACTERS = ',.'`` the cast read ``'4.6'`` as no number."""
        assert "REPLACE(TRIM(" in _call("to_number('4.6')")
        assert ", '.', SUBSTR(TO_CHAR(0.5, 'FMD9'), 1, 1)) AS BINARY_DOUBLE" in _call(
            "to_number('4.6')"
        )

    @pytest.mark.parametrize(
        ("unit", "number"),
        [
            ("year", "EXTRACT(YEAR FROM CAST(DATE '2026-08-15' AS TIMESTAMP(9)))"),
            ("quarter", "CEIL(EXTRACT(MONTH FROM CAST(DATE '2026-08-15' AS TIMESTAMP(9))) / 3)"),
            ("week", "TO_NUMBER(TO_CHAR(DATE '2026-08-15', 'IW'))"),
            ("day_of_week", "(TRUNC(DATE '2026-08-15') - TRUNC(DATE '2026-08-15', 'IW') + 1)"),
            ("hour", "EXTRACT(HOUR FROM CAST(DATE '2026-08-15' AS TIMESTAMP(9)))"),
            ("second", "TRUNC(EXTRACT(SECOND FROM CAST(DATE '2026-08-15' AS TIMESTAMP(9))))"),
        ],
    )
    def test_extract_reads_the_values_own_fields(self, unit: str, number: str) -> None:
        """Through a ``TIMESTAMP(9)``: a zoned value's ``EXTRACT`` is UTC's, and a
        ``DATE`` has no hour field (ORA-30076); never the territory's ``'D'``."""
        assert _call(f"extract('{unit}', DATE '2026-08-15')") == f"CAST({number} AS NUMBER(10))"

    def test_last_day_is_a_date(self) -> None:
        start = "TRUNC(DATE '2026-08-15', 'MM')"
        assert _call("last_day(DATE '2026-08-15')") == (
            f"({start} + (30 - MOD(EXTRACT(DAY FROM {start} + 30), 31)))"
        )

    def test_current_time_is_text(self) -> None:
        assert _call("current_time()") == "TO_CHAR(CAST(SYSTIMESTAMP AS TIMESTAMP), 'HH24:MI:SS')"

    @pytest.mark.parametrize(
        ("args", "places"),
        [
            ([Literal.number(2)], "2"),
            ([], "0"),
            ([Literal.number(-38)], "-38"),
        ],
    )
    def test_round_writes_its_places(self, args: list[Expr], places: str) -> None:
        """With its places ``ROUND`` takes a ``BINARY_DOUBLE``'s ties away from zero
        (2.5 is 3); without them, to even (2.5 is 2). It converts a double to
        ``NUMBER``, which ends at 1e126: a double past it is returned as it is."""
        call = FunctionCall(name="round", args=[ColumnRef(name="x"), *args])
        assert ORACLE.compile_expr(call) == (
            f'CASE WHEN ABS("x") >= 1E126D THEN "x" ELSE ROUND("x", {places}) END'
        )

    def test_round_to_a_computed_place_answers_null_for_null(self) -> None:
        """A double past 1e126 was returned as it is even where the place is NULL."""
        call = FunctionCall(name="round", args=[ColumnRef(name="x"), ColumnRef(name="n")])
        assert ORACLE.compile_expr(call) == (
            'CASE WHEN "n" IS NULL THEN NULL WHEN ABS("x") >= 1E126D THEN "x" '
            'ELSE ROUND("x", "n") END'
        )

    def test_round_to_a_place_past_any_number_is_in_doubles(self) -> None:
        """More than 125 places left of the point a ``NUMBER`` is 0 anyway, and a
        double rounds there: 5e200 to 1e201 is 1e201."""
        call = FunctionCall(name="round", args=[ColumnRef(name="x"), Literal.number(-201)])
        assert ORACLE.compile_expr(call) == (
            'CASE WHEN ABS("x") / 1E201D >= 1E38D THEN "x" '
            'ELSE SIGN("x") * FLOOR(ABS("x") / 1E201D + 0.5) * 1E201D END'
        )
        past = FunctionCall(name="round", args=[ColumnRef(name="x"), Literal.number(-400)])
        assert ORACLE.compile_expr(past) == '(SIGN("x") * 0)'

    def test_a_like_pattern_names_its_escape(self) -> None:
        """No default escape character: ``a\\_b`` matched ``axb`` without it."""
        sql = ORACLE.compile_like_match(ColumnRef(name="x"), "50\\%%", negated=False)
        assert sql == """"x" LIKE '50\\%%' ESCAPE '\\'"""


class TestDistinctFrom:
    """Oracle has no ``IS [NOT] DISTINCT FROM`` (ORA-00908). A ``CASE`` over
    ``=`` holds two NULLs equal, and is never NULL; ``DECODE`` would convert the
    second value to the type of the first, unlike ``=``."""

    A, B = ColumnRef(name="a"), ColumnRef(name="b")
    SAME = 'CASE WHEN "a" = "b" OR "a" IS NULL AND "b" IS NULL THEN 0 ELSE 1 END'

    @pytest.mark.parametrize(
        ("op", "answer"), [("IS DISTINCT FROM", 1), ("IS NOT DISTINCT FROM", 0)]
    )
    def test_equality_or_both_null(self, op: str, answer: int) -> None:
        assert ORACLE.compile_expr(BinaryOp(self.A, op, self.B)) == f"{self.SAME} = {answer}"

    def test_a_day_is_compared_as_a_date(self) -> None:
        """A text day against a date column is compared as ``=`` compares it:
        through bounds on the column as stored."""
        compared = BinaryOp(ORDER_DATE, "IS DISTINCT FROM", Literal.string("2024-01-01"))
        assert ORACLE.compile_expr(compared).startswith(
            """CASE WHEN ("Orders"."ORDER_DATE" >= DATE '2024-01-01'"""
            """ AND "Orders"."ORDER_DATE" < DATE '2024-01-02') OR """
        )

    def test_the_compilers_null_safe_join_of_no_known_type_is_the_case_too(self) -> None:
        """What the planners join CTEs on (``null_safe_eq``): as a left join's
        condition, with a ``WHERE`` on the right side's value, the spelled-out
        ``OR`` returned only the NULL key's row."""
        assert ORACLE.compile_expr(null_safe_eq(self.A, self.B, ORACLE)) == f"{self.SAME} = 0"
        assert ORACLE.compile_expr(null_safe_eq(self.A, self.B, ORACLE, "json")) == (
            f"{self.SAME} = 0"
        )
        postgres = DialectRegistry.get("postgres")
        assert postgres.compile_expr(null_safe_eq(self.A, self.B, postgres)) == (
            '"a" = "b" OR "a" IS NULL AND "b" IS NULL'
        )

    @pytest.mark.parametrize(
        ("value_type", "stand_in"),
        [
            ("string", "'0'"),
            ("int", "'0'"),
            ("decimal", "'0'"),
            ("float", "'0'"),
            ("date", "DATE '0001-01-01'"),
            ("timestamp", "TIMESTAMP '0001-01-01 00:00:00'"),
            ("timestamp_tz", "TIMESTAMP '0001-01-01 00:00:00'"),
            ("time", "TIMESTAMP '0001-01-01 00:00:00'"),
            ("time_tz", "TIMESTAMP '0001-01-01 00:00:00'"),
            ("boolean", "'0'"),
        ],
    )
    def test_a_join_on_values_of_a_known_type_is_a_pair_of_equalities(
        self, value_type: str, stand_in: str
    ) -> None:
        """Equalities, which Oracle joins by hash: the ``OR`` and the ``CASE``
        compared every row with every row, 86 s and 51 s for 20,000 groups,
        these 0.01 s. The flag tells a NULL from a value equal to the stand-in."""
        assert ORACLE.compile_expr(null_safe_eq(self.A, self.B, ORACLE, value_type)) == (
            f'NVL("a", {stand_in}) = NVL("b", {stand_in}) AND NVL2("a", 1, 0) = NVL2("b", 1, 0)'
        )
        assert ORACLE.null_safe_equal_sql("x", "y", value_type) == (
            f"(NVL(x, {stand_in}) = NVL(y, {stand_in}) AND NVL2(x, 1, 0) = NVL2(y, 1, 0))"
        )

    def test_the_join_written_as_text_has_the_same_forms(self) -> None:
        """Period-over-period writes its join to the prior period as text; every
        other engine keeps the spelled-out ``OR`` it wrote."""
        assert ORACLE.null_safe_equal_sql("x", "y") == (
            "(CASE WHEN x = y OR x IS NULL AND y IS NULL THEN 0 ELSE 1 END = 0)"
        )
        postgres = DialectRegistry.get("postgres")
        assert postgres.null_safe_equal_sql("x", "y", "string") == (
            "(x = y OR (x IS NULL AND y IS NULL))"
        )

    def test_a_models_own_null_safe_comparison_is_compiled_as_written(self) -> None:
        """Unlike the ``CASE``, it is NULL where one side alone is, so ``NOT``
        of it is NULL too, and a filter or a conditional measure leaves that
        row out."""
        spelled = BinaryOp(
            BinaryOp(self.A, "=", self.B),
            "OR",
            BinaryOp(IsNull(expr=self.A), "AND", IsNull(expr=self.B)),
        )
        negated = UnaryOp(op="NOT", operand=spelled)
        assert ORACLE.compile_expr(negated) == 'NOT ("a" = "b" OR "a" IS NULL AND "b" IS NULL)'

    def test_it_binds_as_a_comparison(self) -> None:
        """``NOT`` reads the whole comparison, as Oracle evaluates comparisons
        before ``NOT``."""
        negated = UnaryOp(op="NOT", operand=BinaryOp(self.A, "IS DISTINCT FROM", self.B))
        assert ORACLE.compile_expr(negated) == f"NOT {self.SAME} = 1"


JOIN_KEYS_YAML = """
version: 1.0
dataObjects:
  F:
    code: F
    columns:
      D: {code: D, abstractType: date}
      S: {code: S, abstractType: date}
      T: {code: T, abstractType: timestamp}
      N: {code: N, abstractType: int}
      V: {code: V, abstractType: string}
      Next Day: {expression: "{D} + 1", abstractType: date}
      Next: {expression: "{N} + 1", abstractType: int}
      A: {code: A, abstractType: decimal, sqlPrecision: 18, sqlScale: 2}
dimensions:
  Day: {dataObject: F, column: D, resultType: date, timeGrain: day}
  Ship: {dataObject: F, column: S}
  Ship Month: {dataObject: F, column: S, timeGrain: month}
  Ship Label: {dataObject: F, column: S, resultType: string}
  Ship Month Start: {dataObject: F, column: S, resultType: date, timeGrain: month}
  Stamp: {dataObject: F, column: T}
  Number: {dataObject: F, column: N, resultType: string}
  Text: {dataObject: F, column: V}
  Following Day: {dataObject: F, column: Next Day}
  Following: {dataObject: F, column: Next}
measures:
  Revenue: {columns: [{dataObject: F, column: A}], aggregation: sum, resultType: decimal}
metrics:
  Running: {type: cumulative, measure: Revenue, timeDimension: Day}
"""


@pytest.fixture(scope="module")
def join_keys_model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(JOIN_KEYS_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


class TestJoinKeyTypes:
    """The stand-in for NULL in a join on a dimension's values is chosen by the
    type of the value projected (:func:`join_key_type`), not the type the
    dimension declares: ``'0'`` next to a ``DATE`` raised ORA-01840."""

    @pytest.mark.parametrize(
        ("dimension", "stand_in"),
        [
            # resultType defaults to string; the column is a date
            ("Ship", "DATE '0001-01-01'"),
            ("Ship Month", "DATE '0001-01-01'"),
            ("Ship Label", "DATE '0001-01-01'"),
            ("Ship Month Start", "DATE '0001-01-01'"),
            ("Stamp", "TIMESTAMP '0001-01-01 00:00:00'"),
            # a number declared as text is still a number, which '0' suits
            ("Number", "'0'"),
            ("Text", "'0'"),
            # a computed date column is cast to its date
            ("Following Day", "DATE '0001-01-01'"),
        ],
    )
    def test_the_stand_in_is_of_the_projected_type(
        self, join_keys_model: SemanticModel, dimension: str, stand_in: str
    ) -> None:
        on = self._join(join_keys_model, dimension)
        assert on.startswith(f'NVL("cumulative_base"."{dimension}", {stand_in}) = '), on

    def test_a_key_whose_form_tells_no_type_keeps_the_case(
        self, join_keys_model: SemanticModel
    ) -> None:
        """A computed column's expression: its result is not known by its form."""
        assert self._join(join_keys_model, "Following").startswith("CASE WHEN ")

    @staticmethod
    def _join(model: SemanticModel, dimension: str) -> str:
        sql = _compile(
            {
                "select": {"dimensions": [dimension], "measures": ["Revenue", "Running"]},
                "asOf": "2020-01-02",
            },
            model,
        )
        join = next(line for line in sql.splitlines() if line.startswith("LEFT JOIN"))
        return join.split(" ON ", 1)[1]


UNION_INTEGER_YAML = """
version: "1.0"
dataObjects:
  Products:
    code: PRODUCTS
    columns:
      Product ID: {code: ID, abstractType: string, primaryKey: true}
      Batch: {code: BATCH, abstractType: int, sqlPrecision: 12}
      Stock: {code: STOCK, abstractType: float}
  Sales:
    code: SALES
    columns:
      Sale ID: {code: ID, abstractType: string, primaryKey: true}
      Product: {code: PRODUCT_ID, abstractType: string}
      Order Number: {code: ORDER_NO, abstractType: int}
      Region: {code: REGION, abstractType: string}
      Units: {code: UNITS, abstractType: int}
    joins:
      - {joinType: many-to-one, joinTo: Products, columnsFrom: [Product], columnsTo: [Product ID]}
  Returns:
    code: RETURNS
    columns:
      Return ID: {code: ID, abstractType: string, primaryKey: true}
      Returned Product: {code: PRODUCT_ID, abstractType: string}
      Refund: {code: REFUND, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Returned Product]
        columnsTo: [Product ID]
dimensions:
  Order Number: {dataObject: Sales, column: Order Number}
  Region: {dataObject: Sales, column: Region, resultType: string}
  Batch: {dataObject: Products, column: Batch}
measures:
  Sold Units: {columns: [{dataObject: Sales, column: Units}], aggregation: sum}
  Refunds: {columns: [{dataObject: Returns, column: Refund}], aggregation: sum, resultType: float}
  Total Stock:
    columns: [{dataObject: Products, column: Stock}]
    aggregation: sum
    resultType: float
"""


@pytest.fixture(scope="module")
def union_integer_model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(UNION_INTEGER_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


class TestUnionInteger:
    """Oracle keeps a ``NUMBER``'s precision through a ``UNION ALL`` only where
    both sides are the same ``NUMBER(p)``: beside another NULL the driver read
    9007199254740993 as the double 9007199254740992.0. Both sides are cast to
    ``NUMBER(p)``, *p* the column's ``sqlPrecision`` or 19."""

    def test_two_facts(self, union_integer_model: SemanticModel) -> None:
        sql = _compile(
            {"select": {"dimensions": ["Order Number"], "measures": ["Sold Units", "Refunds"]}},
            union_integer_model,
        )
        assert 'CAST("Sales"."ORDER_NO" AS NUMBER(19)) AS "Order Number"' in sql
        assert 'CAST(NULL AS NUMBER(19)) AS "Order Number"' in sql

    def test_raw_rows(self, union_integer_model: SemanticModel) -> None:
        sql = _compile(
            {"select": {"fields": ["Sales.Order Number", "Returns.Refund"]}}, union_integer_model
        )
        assert 'CAST("Sales"."ORDER_NO" AS NUMBER(19))' in sql
        assert "CAST(NULL AS NUMBER(19))" in sql

    def test_a_rollups_branches_at_the_declared_precision(
        self, union_integer_model: SemanticModel
    ) -> None:
        """Each subtotal's branch pads the rolled-up batch, so every branch casts
        it, at the column's ``sqlPrecision``."""
        sql = _compile(
            {
                "select": {
                    "dimensions": ["Region", "Batch"],
                    "measures": ["Sold Units", "Total Stock"],
                },
                "grouping": "rollup",
            },
            union_integer_model,
        )
        assert 'CAST("__ob_dedup_src_0_0"."Batch" AS NUMBER(12)) AS "Batch"' in sql
        assert 'CAST(NULL AS NUMBER(12)) AS "Batch"' in sql

    @pytest.mark.parametrize(
        "measures",
        [
            # each product's stock once: the rows of products without sales
            # are unioned, and project the batch too
            ["Sold Units", "Total Stock"],
            # two facts: the sales and the returns both reach the products
            ["Sold Units", "Refunds"],
        ],
    )
    def test_a_column_no_branch_pads_is_not_cast(
        self, union_integer_model: SemanticModel, measures: list[str]
    ) -> None:
        """The union keeps its type, and a cast to a guessed width would only cut
        a wider column: a NUMBER(30) of 21 digits raised ORA-01438."""
        sql = _compile(
            {"select": {"dimensions": ["Batch"], "measures": measures}}, union_integer_model
        )
        assert "NUMBER(12)" not in sql

    def test_other_engines_keep_their_sql(self, union_integer_model: SemanticModel) -> None:
        query = QueryObject.model_validate(
            {"select": {"dimensions": ["Order Number"], "measures": ["Sold Units", "Refunds"]}}
        )
        sql = CompilationPipeline().compile(query, union_integer_model, "postgres").sql
        assert 'CAST(NULL AS INTEGER) AS "Order Number"' in sql
        assert "AS NUMERIC(19" not in sql and "NUMBER(" not in sql


class TestAggregates:
    def test_mode_is_stats_mode(self) -> None:
        """Whose tie was the smallest value in 200 of 200 groups; ``MODE()`` is
        ORA-00936."""
        assert ORACLE.compile_expr(FunctionCall(name="MODE", args=[COUNTRY])) == (
            'STATS_MODE("Customers"."COUNTRY")'
        )

    @pytest.mark.parametrize(
        ("name", "rendered"),
        [
            ("FIRST", "MIN({v}) KEEP (DENSE_RANK FIRST ORDER BY {k} NULLS LAST)"),
            ("LAST", "MAX({v}) KEEP (DENSE_RANK LAST ORDER BY {k} NULLS FIRST)"),
        ],
    )
    def test_first_and_last_keep_the_ranked_row(self, name: str, rendered: str) -> None:
        """A row whose value or key is NULL is out of both: its key sorts to the
        far end, and its value is NULL, so a group of none answers NULL."""
        value, key = ColumnRef(name="v"), ColumnRef(name="k")
        call = FunctionCall(name=name, args=[value], order_by=[OrderByItem(expr=key)])
        kept = 'CASE WHEN "k" IS NOT NULL THEN "v" END'
        ranked = 'CASE WHEN "v" IS NOT NULL THEN "k" END'
        assert ORACLE.compile_expr(call) == rendered.format(v=kept, k=ranked)

    def test_a_spread_is_a_sample_statistic_over_number(self) -> None:
        """``STDDEV`` of one value is 0 here, and over ``BINARY_DOUBLE`` the sums
        of squares cancel far from zero."""
        sql = ORACLE.compile_expr(FunctionCall(name="STDDEV", args=[ColumnRef(name="f")]))
        assert sql == 'STDDEV_SAMP(CAST("f" AS NUMBER))'
        pair = FunctionCall(name="CORR", args=[ColumnRef(name="x"), ColumnRef(name="y")])
        assert ORACLE.compile_expr(pair) == 'CORR("x", "y")'

    def test_a_count_of_fields_skips_a_row_with_a_null(self) -> None:
        """``||`` skips a NULL; each field's length goes before it, so ('a|b', 'c')
        and ('a', 'b|c') are two keys."""
        call = FunctionCall(name="COUNT", args=[COUNTRY, ColumnRef(name="n")], distinct=True)
        assert ORACLE.compile_expr(call) == (
            'COUNT(DISTINCT CASE WHEN "Customers"."COUNTRY" IS NOT NULL AND "n" IS NOT NULL '
            """THEN LENGTH(TO_CHAR("Customers"."COUNTRY")) || ':' """
            """|| TO_CHAR("Customers"."COUNTRY")"""
            """ || LENGTH(TO_CHAR("n")) || ':' || TO_CHAR("n") END)"""
        )

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            (
                ColumnRef(name="d", abstract_type="date"),
                'TO_CHAR(CAST(TRUNC("d") AS TIMESTAMP(9)), ',
            ),
            (
                FunctionCall(
                    name="date_trunc",
                    args=[Literal.string("month"), ColumnRef(name="d", abstract_type="date")],
                ),
                """TO_CHAR(CAST(TRUNC("d", 'MM') AS TIMESTAMP(9)), """,
            ),
            (
                InTimeZone(expr=ColumnRef(name="z", abstract_type="timestamp_tz"), zone="UTC"),
                'TO_CHAR(CAST(SYS_EXTRACT_UTC("z") AS TIMESTAMP(9)), ',
            ),
            (ColumnRef(name="z", abstract_type="timestamp_tz"), 'TO_CHAR(SYS_EXTRACT_UTC("z"), '),
        ],
    )
    def test_a_time_in_a_count_key_keeps_all_of_it(self, value: Expr, text: str) -> None:
        """A computed date or a time read in a zone too, not only a column: in the
        session's ``DD-MON-RR`` 1926 and 2026 are one key. Gregorian fields: a
        Japanese Imperial session writes 1989-05-01 and 2019-05-01 alike, each
        the first year of an era."""
        sql = ORACLE.compile_expr(FunctionCall(name="COUNT", args=[COUNTRY, value], distinct=True))
        fields = "'SYYYY-MM-DD HH24:MI:SS.FF9', 'NLS_CALENDAR = GREGORIAN')"
        assert f"{text}{fields}" in sql, sql


PASSTHROUGH_YAML = """
version: 1.0
dataObjects:
  V:
    code: v
    columns:
      G: {code: g, abstractType: string}
      Seq: {code: seq, abstractType: int}
      Val: {code: val, abstractType: int}
      Amt: {code: amt, abstractType: decimal, sqlPrecision: 30, sqlScale: 2}
      Loose: {code: loose, abstractType: decimal}
      Tiny: {code: tiny, abstractType: decimal, sqlPrecision: 4, sqlScale: 40}
      Th: {code: th, abstractType: decimal, sqlPrecision: 10, sqlScale: -3}
      F: {code: f, abstractType: float}
      S: {code: s, abstractType: string}
      D: {code: d, abstractType: date}
dimensions:
  G: {dataObject: V, column: G, resultType: string}
measures:
  Max Val: {columns: [{dataObject: V, column: Val}], aggregation: max}
  Max Tiny: {columns: [{dataObject: V, column: Tiny}], aggregation: max}
  Max Th: {columns: [{dataObject: V, column: Th}], aggregation: max}
  Last Val:
    columns: [{dataObject: V, column: Val}]
    aggregation: last
    withinGroup: {column: {dataObject: V, column: Seq}}
  Max Expr: {expression: "{[V].[Val]}", aggregation: max, resultType: int}
  Max Amt: {columns: [{dataObject: V, column: Amt}], aggregation: max}
  Mode Amt: {columns: [{dataObject: V, column: Amt}], aggregation: mode}
  Max Loose: {columns: [{dataObject: V, column: Loose}], aggregation: max}
  Max F: {columns: [{dataObject: V, column: F}], aggregation: max}
  Max S: {columns: [{dataObject: V, column: S}], aggregation: max}
  Max D: {columns: [{dataObject: V, column: D}], aggregation: max}
"""


class TestPassThroughNumbers:
    """``MAX`` of a ``NUMBER(19)`` is a ``NUMBER`` without a precision here, which
    python-oracledb reads as a double: 2^53 + 1 came back as 2^53. A measure
    that returns its column's numbers as they are is cast back to its type."""

    @pytest.fixture(scope="class")
    def model(self) -> SemanticModel:
        raw, source_map = TrackedLoader().load_string(PASSTHROUGH_YAML)
        model, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        return model

    @staticmethod
    def _column(model: SemanticModel, measure: str, dialect: str = "oracle") -> str:
        query = QueryObject.model_validate({"select": {"dimensions": ["G"], "measures": [measure]}})
        sql = CompilationPipeline().compile(query, model, dialect).sql
        return next(line for line in sql.splitlines() if f'AS "{measure}"' in line)

    @pytest.mark.parametrize(
        ("measure", "cast"),
        [
            ("Max Val", "AS NUMBER(19)) AS"),
            ("Last Val", "AS NUMBER(19)) AS"),
            ("Max Expr", "AS NUMBER(19)) AS"),
            ("Max Amt", "AS DECIMAL(30, 2)) AS"),
            ("Mode Amt", "AS DECIMAL(30, 2)) AS"),
            ("Max Th", "AS DECIMAL(13, 0)) AS"),
        ],
    )
    def test_an_integer_or_a_declared_decimal_is_cast(
        self, model: SemanticModel, measure: str, cast: str
    ) -> None:
        line = self._column(model, measure)
        assert line.count("CAST(") == 1 and cast in line, line

    @pytest.mark.parametrize("measure", ["Max Loose", "Max Tiny", "Max F", "Max S", "Max D"])
    def test_anything_else_is_not(self, model: SemanticModel, measure: str) -> None:
        """A decimal without a width has no type the model knows, and one wider
        than 38 digits none a cast could keep: ``NUMBER(4, 40)`` holds 1E-40,
        which 38 places made 0. A double, text and a date keep theirs."""
        assert "CAST(" not in self._column(model, measure)

    def test_another_engine_keeps_the_columns_type(self, model: SemanticModel) -> None:
        assert "CAST(" not in self._column(model, "Max Val", "postgres")


class TestPartialSums:
    """A federated fact leg's partial ``SUM`` stays in the engine's own type
    (``partial_sums``): on Oracle a ``NUMBER`` of no width, which python-oracledb
    reads as a double, so 2^53 + 1 and 2 summed to 2^53 + 4. It is the widest
    decimal at its values' places instead, twice those for a sum of squares.
    A column of a negative scale (``NUMBER(10, -3)``) holds whole values: 0
    places, as the driver reads no decimal of a negative scale (DPY-4042)."""

    @pytest.fixture(scope="class")
    def model(self) -> SemanticModel:
        raw, source_map = TrackedLoader().load_string(PASSTHROUGH_YAML)
        model, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        return model

    @staticmethod
    def _cast(
        model: SemanticModel, of: str, *, squares: int | None = None, dialect: str = "oracle"
    ) -> OBMLType | None:
        engine = DialectRegistry.get(dialect)
        part = model.measures[of].model_copy(
            update={"name": "Part", "aggregation": AggregationType.SUM}
        )
        squared = {} if squares is None else {"Part": squares}
        with partial_sums(), partial_squares(engine, squared):
            return resolve_measure_cast_type(part, model.settings, engine, model)

    @pytest.mark.parametrize(
        ("of", "squares", "cast"),
        [
            ("Max Val", None, DecimalType(precision=38, scale=0)),
            ("Max Amt", None, DecimalType(precision=38, scale=2)),
            ("Max Amt", 2, DecimalType(precision=38, scale=4)),
            ("Max Th", None, DecimalType(precision=38, scale=0)),
            ("Max Th", 0, DecimalType(precision=38, scale=0)),
        ],
    )
    def test_an_integer_or_a_declared_decimal_is_cast(
        self, model: SemanticModel, of: str, squares: int | None, cast: DecimalType
    ) -> None:
        assert self._cast(model, of, squares=squares) == cast

    @pytest.mark.parametrize("of", ["Max Loose", "Max Tiny", "Max F"])
    def test_one_of_unknown_places_is_not(self, model: SemanticModel, of: str) -> None:
        """A decimal without a width, one of more places than 38 digits keep,
        and a double stay as they are."""
        assert self._cast(model, of) is None

    def test_another_engine_keeps_its_own_sum(self, model: SemanticModel) -> None:
        assert self._cast(model, "Max Val", dialect="postgres") is None


INHERITED_YAML = """
version: 1.0
dataObjects:
  V:
    code: v
    columns:
      C: {code: c, abstractType: string}
      D: {code: d, abstractType: date}
      A: {code: a, abstractType: int}
      M: {code: m, abstractType: decimal, sqlPrecision: 12, sqlScale: 2}
dimensions:
  C: {dataObject: V, column: C, resultType: string}
  D: {dataObject: V, column: D, resultType: date}
measures:
  Sum A: {columns: [{dataObject: V, column: A}], aggregation: sum, resultType: int}
  Max M: {columns: [{dataObject: V, column: M}], aggregation: max}
metrics:
  M Change:
    type: period_over_period
    expression: '{[Max M]}'
    periodOverPeriod: {timeDimension: D, grain: day, offset: -1, offsetGrain: day,
                       comparison: difference}
  Daily Avg: {type: reaggregate, measure: Sum A, per: [D], aggregation: avg}
  Best Daily Avg: {type: reaggregate, measure: Daily Avg, per: [C], aggregation: max}
  Running A: {type: cumulative, measure: Sum A, timeDimension: D, cumulativeType: sum}
  Running Max M: {type: cumulative, measure: Max M, timeDimension: D, cumulativeType: max}
  Running Avg A: {type: cumulative, measure: Sum A, timeDimension: D, cumulativeType: avg}
  Lag A: {type: window, windowFunction: lag, measure: Sum A, timeDimension: D, offset: 1}
  Moving M:
    {type: window, windowFunction: sum, measure: Max M, timeDimension: D, frame: {preceding: 1}}
  Per C Sum: {type: reaggregate, measure: Sum A, per: [C], aggregation: sum}
  Per C Median: {type: reaggregate, measure: Sum A, per: [C], aggregation: median}
  A Change:
    type: period_over_period
    expression: '{[Sum A]}'
    periodOverPeriod: {timeDimension: D, grain: day, offset: -1, offsetGrain: day,
                       comparison: difference}
"""


class TestInheritedMetricTypes:
    """A metric that returns its measure's values declares no type of its own,
    and Oracle's window or second aggregate over the measure is a ``NUMBER``
    without a precision, read as a double: a running sum of 9007199254740993
    and 2 came back 9007199254740996. It is cast to the measure's type, and a
    sum of the values to 38 digits at its scale."""

    @pytest.fixture(scope="class")
    def model(self) -> SemanticModel:
        raw, source_map = TrackedLoader().load_string(INHERITED_YAML)
        model, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        return model

    @staticmethod
    def _sql(model: SemanticModel, metric: str, dialect: str = "oracle") -> str:
        dimension = {
            "Per C Sum": [],
            "Per C Median": [],
            "Best Daily Avg": [],
            "A Change": ["D:day"],
            "M Change": ["D:day"],
        }.get(metric, ["D"])
        query = QueryObject.model_validate(
            {"select": {"dimensions": dimension, "measures": [metric]}}
        )
        return CompilationPipeline().compile(query, model, dialect).sql

    @pytest.mark.parametrize(
        ("metric", "cast"),
        [
            ("Running A", "AS DECIMAL(38, 0)) AS"),
            ("Running Max M", "AS DECIMAL(12, 2)) AS"),
            ("Lag A", "AS NUMBER(19)) AS"),
            ("Moving M", "AS DECIMAL(38, 2)) AS"),
            ("Per C Sum", "AS DECIMAL(38, 0)) AS"),
            ("A Change", "AS NUMBER(19)) AS"),
            # A difference has room for one more integer digit: -90 to 90 is 180.
            ("M Change", "AS DECIMAL(13, 2)) AS"),
            # The average of integers is written wider than the default decimal.
            ("Best Daily Avg", "AS DECIMAL(21, 2)) AS"),
        ],
    )
    def test_its_measures_type(self, model: SemanticModel, metric: str, cast: str) -> None:
        sql = self._sql(model, metric)
        assert f'{cast} "{metric}"' in sql, sql

    @pytest.mark.parametrize("metric", ["Running Avg A", "Per C Median"])
    def test_a_new_value_is_not_its_measures(self, model: SemanticModel, metric: str) -> None:
        """An average and a median interpolate: the measure's integer type would
        round them."""
        sql = self._sql(model, metric)
        for cast in ("AS NUMBER(19))", "AS DECIMAL(38, 0))"):
            assert f'{cast} AS "{metric}"' not in sql, sql

    def test_another_engine_keeps_the_windows_type(self, model: SemanticModel) -> None:
        sql = self._sql(model, "Running A", "postgres")
        assert 'CURRENT ROW) AS "Running A"' in sql, sql


#: The functions that count the session's ``NLS_CALENDAR``: a quarter by
#: ``TO_CHAR``'s ``'Q'``, as ``TRUNC``'s is Gregorian.
_CALENDAR_BOUND = re.compile(
    r"ADD_MONTHS|LAST_DAY|MONTHS_BETWEEN|TO_CHAR\((?:[^()]|\([^()]*\))*, 'Q'\)"
)


class TestSessionCalendar:
    """``ADD_MONTHS``, ``LAST_DAY``, ``MONTHS_BETWEEN`` and ``TO_CHAR``'s year,
    month and quarter count the months of the session's ``NLS_CALENDAR``: under
    ``PERSIAN``, ``ADD_MONTHS`` takes 2026-03-01 a month on to 2026-03-30, and
    under Arabic Hijrah 2026-03-31 is in the fourth quarter. ``TRUNC``,
    ``EXTRACT`` and interval arithmetic are Gregorian in every session, so the
    SQL counts months with them alone."""

    @pytest.mark.parametrize(
        "sql",
        [
            *(
                pytest.param(ORACLE.date_add_sql("d", unit, -2), id=f"date_add_sql {unit}")
                for unit in ("month", "quarter", "year")
            ),
            *(
                pytest.param(ORACLE.timestamp_add_sql("t", unit, 5), id=f"timestamp_add_sql {unit}")
                for unit in ("month", "quarter", "year")
            ),
            *(
                pytest.param(
                    ORACLE.render_date_spine_cte_sql("mn", "mx", unit, -1, unit), id=f"spine {unit}"
                )
                for unit in ("month", "quarter", "year")
            ),
            pytest.param(_call("date_add('month', 1, DATE '2026-01-31')"), id="date_add"),
            *(
                pytest.param(
                    _call(f"date_diff('{unit}', DATE '2026-01-31', DATE '2026-08-15')"),
                    id=f"date_diff {unit}",
                )
                for unit in ("month", "quarter", "year")
            ),
            pytest.param(_call("last_day(DATE '2026-08-15')"), id="last_day"),
            pytest.param(_call("extract('quarter', DATE '2026-08-15')"), id="extract quarter"),
        ],
    )
    def test_no_month_is_the_sessions(self, sql: str) -> None:
        assert not _CALENDAR_BOUND.search(sql), sql

    @pytest.mark.parametrize("calendar", [False, True])
    @pytest.mark.parametrize("unit", ["month", "quarter", "year", "fiscal_quarter", "fiscal_year"])
    def test_a_relative_range_counts_gregorian_months(self, unit: str, calendar: bool) -> None:
        """Rolling (the last three months to today) and whole periods."""
        sql = ORACLE.compile_expr(
            RelativeDateRange(
                column=ColumnRef(name="x"),
                unit=unit,
                count=3,
                direction="past",
                calendar=calendar,
                zone="Europe/Vienna",
                grain=unit,
            )
        )
        assert not _CALENDAR_BOUND.search(sql), sql


class TestDecember9999:
    """9999-12-31 is the last date Oracle has: SQL that makes a later one fails
    (ORA-01841), though the value it gives is earlier. A month's last day is
    counted from its first, and a spine counts its periods, so neither makes
    the month after December 9999."""

    @pytest.mark.parametrize(
        ("sql", "months"),
        [
            *(
                pytest.param(ORACLE.date_add_sql("d", unit, 5), str(5 * per), id=f"date {unit}")
                for unit, per in (("month", 1), ("quarter", 3), ("year", 12))
            ),
            pytest.param(ORACLE.timestamp_add_sql("t", "month", 5), "5", id="timestamp"),
            pytest.param(_call("date_add('month', 5, DATE '9999-07-15')"), "5", id="date_add"),
        ],
    )
    def test_a_month_move_makes_its_target_month_alone(self, sql: str, months: str) -> None:
        moves = re.findall(r"NUMTOYMINTERVAL\(([^,]+), 'MONTH'\)", sql)
        assert moves and set(moves) == {months}, sql

    def test_last_day_makes_no_other_month(self) -> None:
        assert "INTERVAL" not in _call("last_day(DATE '9999-12-15')")

    @pytest.mark.parametrize("unit", ["month", "quarter", "year"])
    def test_a_spine_counts_its_periods(self, unit: str) -> None:
        """A condition on the period after the last would make it."""
        sql = ORACLE.render_date_spine_cte_sql("mn", "mx", unit, -1, unit)
        condition = sql.split("CONNECT BY ", 1)[1].split("\n", 1)[0]
        assert condition.startswith("LEVEL <= FLOOR(") and "INTERVAL" not in condition, condition


_T = ColumnRef(name="t")


class TestNanoseconds:
    """A ``TIMESTAMP(9)`` keeps nine digits of a second, and a cast to a plain
    ``TIMESTAMP`` rounds them to six: 2026-01-31 23:59:59.999999999 became
    February 1, so a month later was March 1, its day February. Every cast of
    a value keeps all nine."""

    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param(ORACLE.timestamp_add_sql('"t"', "month", 1), id="timestamp_add"),
            pytest.param(ORACLE.date_add_sql('"t"', "quarter", 1), id="date_add"),
            *(
                pytest.param(ORACLE._render_extract(unit, _T), id=f"extract {unit}")
                for unit in ("year", "quarter", "month", "day", "hour", "minute", "second")
            ),
            pytest.param(
                ORACLE.compile_expr(InTimeZone(expr=_T, zone="Europe/Berlin", from_zone="UTC")),
                id="in a zone",
            ),
            pytest.param(
                ORACLE.render_utc_moment(UtcMoment(expr=_T, zone="Europe/Berlin")), id="utc"
            ),
        ],
    )
    def test_a_value_is_cast_with_every_digit(self, sql: str) -> None:
        casts = re.findall(r'CAST\("t" AS ([A-Z]+(?:\(\d\))?)\)', sql)
        assert casts and set(casts) == {"TIMESTAMP(9)"}, sql


_D = ColumnRef(name="d", table="T", abstract_type="date")


class TestDayBounds:
    """A date column compared with a day is bounded as stored: what its day
    would give, where an index on the column still serves the filter. Run on
    Oracle 23.26 against the answers an OBML date gives, 135 filters over
    days with and without a time of day, 0001-01-01 to 9999-12-31: all right,
    and each plan used the column's index where the SQL before did."""

    @pytest.mark.parametrize(
        ("op", "sql"),
        [
            ("=", """("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-03-02')"""),
            ("!=", """(NOT ("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-03-02'))"""),
            ("<", """"T"."d" < DATE '2024-03-01'"""),
            ("<=", """"T"."d" < DATE '2024-03-02'"""),
            (">", """"T"."d" >= DATE '2024-03-02'"""),
            (">=", """"T"."d" >= DATE '2024-03-01'"""),
        ],
    )
    def test_a_comparison_with_a_day(self, op: str, sql: str) -> None:
        compared = BinaryOp(left=_D, op=op, right=Literal.string("2024-03-01"))
        assert ORACLE.compile_expr(compared) == sql

    @pytest.mark.parametrize("op", ["=", "!=", "<=", ">"])
    def test_no_day_after_9999_12_31_is_written(self, op: str) -> None:
        """Oracle refuses to build one (ORA-01841): the column is read as its day."""
        compared = BinaryOp(left=_D, op=op, right=Literal.string("9999-12-31"))
        assert ORACLE.compile_expr(compared) == f"""TRUNC("T"."d") {op} DATE '9999-12-31'"""

    @pytest.mark.parametrize(
        ("negated", "sql"),
        [
            (False, """("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-04-01')"""),
            (True, """(NOT ("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-04-01'))"""),
        ],
    )
    def test_between_two_days(self, negated: bool, sql: str) -> None:
        low, high = Literal.string("2024-03-01"), Literal.string("2024-03-31")
        assert ORACLE.compile_expr(Between(expr=_D, low=low, high=high, negated=negated)) == sql

    def test_between_up_to_9999_12_31_reads_the_day(self) -> None:
        low, high = Literal.string("2024-03-01"), Literal.string("9999-12-31")
        sql = ORACLE.compile_expr(Between(expr=_D, low=low, high=high))
        assert sql == """TRUNC("T"."d") BETWEEN DATE '2024-03-01' AND DATE '9999-12-31'"""

    @pytest.mark.parametrize(
        ("negated", "sql"),
        [
            (
                False,
                """(("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-03-02')"""
                """ OR ("T"."d" >= DATE '2024-05-01' AND "T"."d" < DATE '2024-05-02'))""",
            ),
            (
                True,
                """(NOT (("T"."d" >= DATE '2024-03-01' AND "T"."d" < DATE '2024-03-02')"""
                """ OR ("T"."d" >= DATE '2024-05-01' AND "T"."d" < DATE '2024-05-02')))""",
            ),
        ],
    )
    def test_in_a_list_of_days(self, negated: bool, sql: str) -> None:
        days = [Literal.string("2024-03-01"), Literal.string("2024-05-01")]
        assert ORACLE.compile_expr(InList(expr=_D, values=days, negated=negated)) == sql

    def test_a_list_with_another_value_reads_the_day(self) -> None:
        values = [Literal.string("2024-03-01"), Literal.string("2024-03-01 10:00:00")]
        sql = ORACLE.compile_expr(InList(expr=_D, values=values))
        assert sql.startswith('TRUNC("T"."d") IN (')

    def test_a_relative_range_bounds_the_column_as_stored(self) -> None:
        """Its days start at midnight."""
        sql = ORACLE.compile_expr(
            RelativeDateRange(column=_D, unit="day", count=7, direction="past")
        )
        assert sql.startswith('("T"."d" >= ') and ' AND "T"."d" < ' in sql
        assert 'TRUNC("T"."d")' not in sql

    def test_two_date_columns_compare_their_days(self) -> None:
        other = ColumnRef(name="e", table="U", abstract_type="date")
        sql = ORACLE.compile_expr(BinaryOp(left=_D, op="=", right=other))
        assert sql == 'TRUNC("T"."d") = TRUNC("U"."e")'
