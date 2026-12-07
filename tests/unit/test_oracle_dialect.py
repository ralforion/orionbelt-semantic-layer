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

import pytest

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    Cast,
    ColumnRef,
    FunctionCall,
    InList,
    InTimeZone,
    Literal,
    Unnest,
    UtcMoment,
)
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.base import UnsupportedNestedAccessError
from orionbelt.dialect.oracle import OracleDialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel, TimeGrain
from orionbelt.models.types import parse_data_type

ORACLE = OracleDialect()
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
        assert "CONNECT BY LEVEL" in sql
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
        sql = ORACLE.compile_expr(Cast(expr=ORDER_DATE, type_name="date"))
        assert sql == 'TRUNC(CAST("Orders"."ORDER_DATE" AS DATE))'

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
        between = Between(
            expr=ORDER_DATE, low=Literal.string("2026-01-01"), high=Literal.string("2026-03-31")
        )
        assert ORACLE.compile_expr(between).endswith(
            "BETWEEN DATE '2026-01-01' AND DATE '2026-03-31'"
        )
        listed = InList(expr=ORDER_DATE, values=[Literal.string("2026-01-01")])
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

    def test_a_month_later_keeps_the_day_of_the_month(self) -> None:
        """``ADD_MONTHS`` takes 2026-02-28 to 2026-03-31; every other engine to 03-28."""
        sql = ORACLE.date_add_sql("d", "month", 1)
        assert (
            sql == "LEAST(ADD_MONTHS(d, 1), ADD_MONTHS(TRUNC(d, 'MM'), 1) + (d - TRUNC(d, 'MM')))"
        )
        assert ORACLE.date_add_sql("d", "day", -3) == "(d + NUMTODSINTERVAL(-3, 'DAY'))"
        assert ORACLE.date_add_sql("d", "week", 2) == "(d + NUMTODSINTERVAL(14, 'DAY'))"

    @pytest.mark.parametrize(
        ("unit", "fragment"),
        [
            ("month", "MONTHS_BETWEEN(TRUNC(\"e\", 'MM'), TRUNC(\"s\", 'MM'))"),
            ("year", "MONTHS_BETWEEN(TRUNC(\"e\", 'YYYY'), TRUNC(\"s\", 'YYYY')) / 12"),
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
        """A ``WITH`` cannot nest in a CTE's body (ORA-32034)."""
        sql = ORACLE.render_date_spine_cte_sql("mn", "mx", "quarter", -1, "year")
        assert "ADD_MONTHS(mn, (LEVEL - 1) * 3) AS spine_date" in sql
        assert "CONNECT BY LEVEL <= FLOOR(MONTHS_BETWEEN(mx, mn) / 3) + 1" in sql
        assert "WITH" not in sql
        assert sql.endswith("\n) spine")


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


class TestTimeZones:
    def test_a_naive_time_is_declared_then_read(self) -> None:
        sql = ORACLE.compile_expr(
            InTimeZone(expr=ColumnRef(name="t"), zone="Europe/Berlin", from_zone="UTC")
        )
        read = "(FROM_TZ(CAST(\"t\" AS TIMESTAMP), 'UTC') AT TIME ZONE 'Europe/Berlin')"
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
        assert sql == "FROM_TZ(CAST(\"t\" AS TIMESTAMP), '+00:00')"

    def test_a_dates_first_moment_never_builds_a_skipped_midnight(self) -> None:
        """``FROM_TZ`` of a midnight the clocks skip is ORA-01878: only UTC is built."""
        sql = ORACLE._render_date_moment("d", "America/Santiago")
        assert "FROM_TZ(CAST(d AS TIMESTAMP), 'UTC')" in sql
        assert "'America/Santiago')" not in sql.replace("AT TIME ZONE 'America/Santiago'", "")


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
