# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for SQL dialect system."""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from orionbelt.ast.builder import QueryBuilder, col, eq, lit
from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    From,
    FunctionCall,
    InList,
    IsNull,
    Literal,
    OrderByItem,
    RelativeDateRange,
    Select,
    Star,
    UnaryOp,
    WindowFunction,
)
from orionbelt.dialect import DialectRegistry
from orionbelt.dialect.base import AmbiguousTableReferenceError
from orionbelt.dialect.bigquery import BigQueryDialect
from orionbelt.dialect.clickhouse import ClickHouseDialect
from orionbelt.dialect.databricks import DatabricksDialect
from orionbelt.dialect.dremio import DremioDialect
from orionbelt.dialect.duckdb import DuckDBDialect
from orionbelt.dialect.mysql import MySQLDialect
from orionbelt.dialect.postgres import PostgresDialect
from orionbelt.dialect.registry import UnsupportedDialectError
from orionbelt.dialect.snowflake import SnowflakeDialect
from orionbelt.models.semantic import TimeGrain, WeekStart
from orionbelt.models.types import DecimalType, SimpleType, parse_data_type

ALL_DIALECTS = [
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "postgres",
    "snowflake",
]


class TestDialectRegistry:
    def test_available_dialects(self) -> None:
        available = DialectRegistry.available()
        for name in ALL_DIALECTS:
            assert name in available

    def test_get_postgres(self) -> None:
        dialect = DialectRegistry.get("postgres")
        assert isinstance(dialect, PostgresDialect)

    def test_get_snowflake(self) -> None:
        dialect = DialectRegistry.get("snowflake")
        assert isinstance(dialect, SnowflakeDialect)

    def test_unsupported_dialect_error(self) -> None:
        with pytest.raises(UnsupportedDialectError) as exc_info:
            DialectRegistry.get("teradata")
        assert "teradata" in str(exc_info.value)
        assert "postgres" in str(exc_info.value)


class TestPostgresDialect:
    @pytest.fixture
    def dialect(self) -> PostgresDialect:
        return PostgresDialect()

    def test_name(self, dialect: PostgresDialect) -> None:
        assert dialect.name == "postgres"

    def test_capabilities(self, dialect: PostgresDialect) -> None:
        assert dialect.capabilities.supports_cte is True
        assert dialect.capabilities.supports_qualify is False
        assert dialect.capabilities.supports_ilike is True

    def test_quote_identifier(self, dialect: PostgresDialect) -> None:
        assert dialect.quote_identifier("name") == '"name"'
        assert dialect.quote_identifier('has"quote') == '"has""quote"'

    def test_compile_simple_select(self, dialect: PostgresDialect) -> None:
        ast = QueryBuilder().select(Star()).from_("orders").build()
        sql = dialect.compile(ast)
        assert "SELECT *" in sql
        assert 'FROM "orders"' in sql

    def test_compile_with_alias(self, dialect: PostgresDialect) -> None:
        ast = (
            QueryBuilder()
            .select(AliasedExpr(expr=col("name"), alias="customer_name"))
            .from_("customers", alias="c")
            .build()
        )
        sql = dialect.compile(ast)
        assert '"customer_name"' in sql
        assert '"c"' in sql

    def test_compile_aggregation(self, dialect: PostgresDialect) -> None:
        ast = (
            QueryBuilder()
            .select(
                col("country", "c"),
                AliasedExpr(
                    expr=FunctionCall(name="SUM", args=[col("amount", "o")]),
                    alias="total",
                ),
            )
            .from_("orders", alias="o")
            .join("customers", on=eq(col("customer_id", "o"), col("id", "c")), alias="c")
            .group_by(col("country", "c"))
            .order_by(col("total"), desc=True)
            .limit(100)
            .build()
        )
        sql = dialect.compile(ast)
        assert "SELECT" in sql
        assert "SUM" in sql
        assert "GROUP BY" in sql
        assert "ORDER BY" in sql
        assert "DESC" in sql
        assert "LIMIT 100" in sql
        assert "LEFT JOIN" in sql

    def test_compile_where(self, dialect: PostgresDialect) -> None:
        ast = (
            QueryBuilder()
            .select(Star())
            .from_("t")
            .where(BinaryOp(left=col("status"), op="=", right=lit("active")))
            .build()
        )
        sql = dialect.compile(ast)
        assert "WHERE" in sql
        assert "'active'" in sql

    def test_compile_in_list(self, dialect: PostgresDialect) -> None:
        expr = InList(
            expr=col("status"),
            values=[lit("a"), lit("b")],
        )
        sql = dialect.compile_expr(expr)
        assert "IN" in sql
        assert "'a'" in sql

    def test_compile_is_null(self, dialect: PostgresDialect) -> None:
        expr = IsNull(expr=col("deleted_at"))
        sql = dialect.compile_expr(expr)
        assert "IS NULL" in sql

    def test_compile_is_not_null(self, dialect: PostgresDialect) -> None:
        expr = IsNull(expr=col("email"), negated=True)
        sql = dialect.compile_expr(expr)
        assert "IS NOT NULL" in sql

    def test_compile_case(self, dialect: PostgresDialect) -> None:
        expr = CaseExpr(
            when_clauses=[(eq(col("status"), lit("active")), lit("Yes"))],
            else_clause=lit("No"),
        )
        sql = dialect.compile_expr(expr)
        assert "CASE" in sql
        assert "WHEN" in sql
        assert "THEN" in sql
        assert "ELSE" in sql
        assert "END" in sql

    def test_compile_cast(self, dialect: PostgresDialect) -> None:
        expr = Cast(expr=col("age"), type_name="INTEGER")
        sql = dialect.compile_expr(expr)
        assert "CAST" in sql
        assert "INTEGER" in sql

    def test_time_grain(self, dialect: PostgresDialect) -> None:
        result = dialect.render_time_grain(col("order_date"), TimeGrain.MONTH)
        assert isinstance(result, FunctionCall)
        assert result.name == "date_trunc"

    def test_compile_null_literal(self, dialect: PostgresDialect) -> None:
        assert dialect.compile_expr(Literal.null()) == "NULL"

    def test_compile_boolean_literals(self, dialect: PostgresDialect) -> None:
        assert dialect.compile_expr(Literal.boolean(True)) == "TRUE"
        assert dialect.compile_expr(Literal.boolean(False)) == "FALSE"

    def test_compile_distinct_function(self, dialect: PostgresDialect) -> None:
        f = FunctionCall(name="COUNT", args=[col("id")], distinct=True)
        sql = dialect.compile_expr(f)
        assert "DISTINCT" in sql


class TestSnowflakeDialect:
    @pytest.fixture
    def dialect(self) -> SnowflakeDialect:
        return SnowflakeDialect()

    def test_name(self, dialect: SnowflakeDialect) -> None:
        assert dialect.name == "snowflake"

    def test_capabilities(self, dialect: SnowflakeDialect) -> None:
        assert dialect.capabilities.supports_qualify is True
        assert dialect.capabilities.supports_time_travel is True

    def test_quote_identifier(self, dialect: SnowflakeDialect) -> None:
        assert dialect.quote_identifier("col") == '"col"'

    def test_time_grain(self, dialect: SnowflakeDialect) -> None:
        result = dialect.render_time_grain(col("dt"), TimeGrain.MONTH)
        assert isinstance(result, FunctionCall)
        assert result.name == "DATE_TRUNC"

    def test_string_contains(self, dialect: SnowflakeDialect) -> None:
        result = dialect.render_string_contains(col("name"), lit("foo"))
        assert isinstance(result, FunctionCall)
        assert result.name == "CONTAINS"


class TestClickHouseDialect:
    @pytest.fixture
    def dialect(self) -> ClickHouseDialect:
        return ClickHouseDialect()

    def test_name(self, dialect: ClickHouseDialect) -> None:
        assert dialect.name == "clickhouse"

    def test_time_grain_month(self, dialect: ClickHouseDialect) -> None:
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.MONTH))
        assert sql == "dateTrunc('month', toDate32(\"dt\"))"

    def test_time_grain_year(self, dialect: ClickHouseDialect) -> None:
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.YEAR))
        assert sql == "dateTrunc('year', toDate32(\"dt\"))"

    def test_date_trunc_day_stays_a_timestamp(self, dialect: ClickHouseDialect) -> None:
        """An expression may treat ``date_trunc('day', x)`` as a timestamp, so it
        is midnight in *x*'s zone rather than the day grain's ``Date32``."""
        sql = dialect._render_date_trunc("day", col("ts"))
        assert sql == (
            'toDateTime64(toDate32("ts"), 0, '
            'timeZoneOf(ifNull(toDateTime64("ts", 0), toDateTime64(0, 0))))'
        )

    def test_cast_to_int(self, dialect: ClickHouseDialect) -> None:
        result = dialect.render_cast(col("val"), "INT")
        assert isinstance(result, FunctionCall)
        assert result.name == "toInt64"

    def test_integer_cast_of_a_numeric_aggregate_uses_accurate_cast(
        self, dialect: ClickHouseDialect
    ) -> None:
        """``CAST`` wraps or saturates an overflowing integer, ``accurateCast`` raises (#356).

        The truncation is what the plain ``CAST`` already did to a fractional
        input, so no non-overflowing answer changes; ``accurateCast`` rejects a
        value carrying a fraction without it.
        """
        agg = FunctionCall(name="SUM", args=[col("qty")])
        expr = dialect.cast_to_obml_type(agg, parse_data_type("integer"))
        assert dialect.compile_expr(expr) == (
            "accurateCast(trunc(SUM(\"qty\")), 'Nullable(Int32)')"
        )

        wide = dialect.cast_to_obml_type(agg, parse_data_type("bigint"))
        assert dialect.compile_expr(wide) == (
            "accurateCast(trunc(SUM(\"qty\")), 'Nullable(Int64)')"
        )

    @pytest.mark.parametrize("name", ["SUM", "COUNT", "AVG", "STDDEV", "CORR", "VAR_POP"])
    def test_numeric_aggregates_are_guarded(self, dialect: ClickHouseDialect, name: str) -> None:
        """The set is named as the *compiler* builds it, not as this dialect renders it.

        ``stddev`` reaches ``_compile_cast`` as ``STDDEV`` and only becomes
        ``stddevSamp`` further down, so a set spelled in ClickHouse's own names
        matches nothing. It did, once.
        """
        expr = FunctionCall(name=name, args=[col("qty")])
        sql = dialect.compile_expr(dialect.cast_to_obml_type(expr, parse_data_type("integer")))
        assert sql.startswith("accurateCast(trunc("), sql

    @pytest.mark.parametrize("name", ["MIN", "MAX", "ANY_VALUE", "MEDIAN", "MODE", "LISTAGG"])
    def test_type_preserving_aggregates_keep_the_plain_cast(
        self, dialect: ClickHouseDialect, name: str
    ) -> None:
        """These carry their argument's type, so a Bool, Date or String can arrive.

        ``trunc`` refuses a String and ``toString`` turns a Bool into ``'true'``
        and a Date into ``'2026-08-15'``, so guarding these reshapes casts this
        dialect answers today: measured, ``MAX(flag)`` reads 1, ``MAX(day)``
        reads 20680 and ``MAX(code)`` reads 42 for ``'42'``. The compiler models
        no types over expression bodies, so the aggregate is the only thing that
        can be read off the AST, and these say nothing.
        """
        expr = FunctionCall(name=name, args=[col("v")])
        sql = dialect.compile_expr(dialect.cast_to_obml_type(expr, parse_data_type("integer")))
        assert sql.startswith("CAST("), sql
        assert "accurateCast" not in sql

    def test_selecting_aggregate_is_guarded_when_its_column_is_numeric(
        self, dialect: ClickHouseDialect
    ) -> None:
        """``MAX`` is numeric exactly when its argument is, and the ref now says so.

        This is the residue #356 left: a MIN or MAX over a column wider than the
        declared target still wrapped, because nothing told the dialect the
        argument was a number. ``ColumnRef.abstract_type`` does.
        """
        for type_name in ("int", "float"):
            agg = FunctionCall(name="MAX", args=[ColumnRef(name="big", abstract_type=type_name)])
            sql = dialect.compile_expr(dialect.cast_to_obml_type(agg, parse_data_type("integer")))
            assert sql == "accurateCast(trunc(MAX(\"big\")), 'Nullable(Int32)')", type_name

    @pytest.mark.parametrize("type_name", ["string", "boolean", "date", "timestamp", "json"])
    def test_selecting_aggregate_is_not_guarded_for_a_non_numeric_column(
        self, dialect: ClickHouseDialect, type_name: str
    ) -> None:
        """Measured: these answer today and must keep answering.

        ``MAX(flag)`` reads 1, ``MAX(day)`` reads 20680, ``MAX(code)`` reads 42
        for ``'42'``. ``trunc`` refuses all three.
        """
        agg = FunctionCall(name="MAX", args=[ColumnRef(name="v", abstract_type=type_name)])
        sql = dialect.compile_expr(dialect.cast_to_obml_type(agg, parse_data_type("integer")))
        assert sql.startswith("CAST("), sql

    def test_selecting_aggregate_over_an_untyped_ref_is_not_guarded(
        self, dialect: ClickHouseDialect
    ) -> None:
        """A ref invented for a CTE alias carries no type, and unknown means leave it.

        Only ``resolution._build_column_expr`` records a type. Wrappers that
        rewrite refs to point at a CTE genuinely do not know one, so those keep
        the behaviour this dialect has always had rather than guessing.
        """
        agg = FunctionCall(name="MAX", args=[ColumnRef(name="alias", table="cte")])
        sql = dialect.compile_expr(dialect.cast_to_obml_type(agg, parse_data_type("integer")))
        assert sql == 'CAST(MAX("cte"."alias") AS Nullable(Int32))'

    def test_integer_cast_of_a_bare_column_keeps_the_plain_cast(
        self, dialect: ClickHouseDialect
    ) -> None:
        """Nothing on a bare column says it is a number, so it is left alone."""
        expr = dialect.cast_to_obml_type(col("qty"), parse_data_type("integer"))
        assert dialect.compile_expr(expr) == 'CAST("qty" AS Nullable(Int32))'

    def test_wrapped_numeric_aggregates_stay_guarded(self, dialect: ClickHouseDialect) -> None:
        """The planner wraps a measure before it is cast, and each wrapper hid the aggregate.

        ``measure.defaultValue`` emits ``COALESCE(SUM(x), 0)``, which is how a
        guarded SUM stopped being guarded once: matching only the outermost node
        saw ``COALESCE`` and fell back to the unguarded cast. Arithmetic from a
        derived metric and a window from ``total: true`` are the same shape.
        """
        agg = FunctionCall(name="SUM", args=[col("qty")])
        target = parse_data_type("integer")
        wrapped: list[Expr] = [
            FunctionCall(name="COALESCE", args=[agg, Literal.number(0)]),
            BinaryOp(left=agg, op="*", right=Literal.number(2)),
            WindowFunction(func_name="SUM", args=[col("qty")]),
            CaseExpr(when_clauses=[(col("f"), agg)], else_clause=Literal.number(0)),
        ]
        for expr in wrapped:
            sql = dialect.compile_expr(dialect.cast_to_obml_type(expr, target))
            assert sql.startswith("accurateCast(trunc("), f"{type(expr).__name__}: {sql}"

    @pytest.mark.parametrize("name", ["RANK", "DENSE_RANK", "ROW_NUMBER", "NTILE"])
    def test_ranking_window_functions_are_guarded(
        self, dialect: ClickHouseDialect, name: str
    ) -> None:
        """A rank counts rows, so it is an integer whatever it is ordered over.

        ClickHouse types all four as ``UInt64``, and a ``UInt64`` past the
        target wraps exactly like a SUM does: measured,
        ``CAST(toUInt64(4000000000) AS Nullable(Int32))`` is **-294967296**
        while ``accurateCast(trunc(...))`` raises code 70. A window metric with
        ``dataType: integer`` reached the unguarded cast until this was added.
        """
        expr = WindowFunction(func_name=name, order_by=[OrderByItem(expr=col("qty"))])
        sql = dialect.compile_expr(dialect.cast_to_obml_type(expr, parse_data_type("integer")))
        assert sql.startswith("accurateCast(trunc("), sql

    def test_offsetting_window_functions_follow_their_first_argument(
        self, dialect: ClickHouseDialect
    ) -> None:
        """``LAG`` carries its argument's value, so it is numeric only when that is.

        Only the first argument is read: ``LAG(x, 1)`` carries an offset after
        it, and an offset says nothing about the type of the result. A reference
        into the window CTE carries no declared type, so that case keeps the
        plain ``CAST`` rather than guessing.
        """
        target = parse_data_type("integer")

        typed = WindowFunction(
            func_name="LAG",
            args=[ColumnRef(name="qty", abstract_type="int"), Literal.number(1)],
            order_by=[OrderByItem(expr=col("day"))],
        )
        assert dialect.compile_expr(dialect.cast_to_obml_type(typed, target)).startswith(
            "accurateCast(trunc("
        )

        for untyped in (
            WindowFunction(func_name="LAG", args=[col("Qty Sum"), Literal.number(1)]),
            WindowFunction(
                func_name="LAG",
                args=[ColumnRef(name="code", abstract_type="string"), Literal.number(1)],
            ),
        ):
            sql = dialect.compile_expr(dialect.cast_to_obml_type(untyped, target))
            assert sql.startswith("CAST("), sql

    def test_non_numeric_wrappers_are_not_guarded(self, dialect: ClickHouseDialect) -> None:
        """Unknown stays unknown: a wrapper over something unprovable is left alone."""
        target = parse_data_type("integer")
        for expr in (
            FunctionCall(name="COALESCE", args=[col("anything"), Literal.number(0)]),
            FunctionCall(name="SOME_VENDOR_FN", args=[col("qty")]),
            BinaryOp(left=col("a"), op="*", right=col("b")),
        ):
            sql = dialect.compile_expr(dialect.cast_to_obml_type(expr, target))
            assert sql.startswith("CAST("), sql

    def test_a_bare_numeric_literal_is_not_guarded(self, dialect: ClickHouseDialect) -> None:
        """It cannot overflow at run time, and every CFL count pad is one.

        It still counts as numeric *inside* the predicate, which is what lets
        ``COALESCE(SUM(x), 0)`` qualify.
        """
        expr = dialect.cast_to_obml_type(Literal.number(1), parse_data_type("integer"))
        assert dialect.compile_expr(expr) == "CAST(1 AS Nullable(Int32))"

    def test_integer_cast_of_null_literal_is_a_plain_cast(self, dialect: ClickHouseDialect) -> None:
        """A NULL pad carries a type and needs no accurate anything."""
        expr = dialect.cast_to_obml_type(Literal.null(), parse_data_type("integer"))
        assert dialect.compile_expr(expr) == "CAST(NULL AS Nullable(Int32))"

    def test_non_integer_casts_are_untouched(self, dialect: ClickHouseDialect) -> None:
        """The rewrite is scoped to integer targets; decimal keeps its pre-round.

        The pre-round runs over the value's own text because ``round`` answers a
        Float64 for a Float64 and ``CAST(Float64 AS Decimal)`` truncates, so
        rounding to the target scale and truncating at that same scale lost the
        place the round had just decided.
        """
        dec = dialect.cast_to_obml_type(col("amt"), parse_data_type("decimal(18, 2)"))
        assert dialect.compile_expr(dec) == (
            'CAST(round(toDecimal256(toString("amt"), 3), 2) AS Nullable(Decimal(18, 2)))'
        )
        text = dialect.cast_to_obml_type(col("amt"), parse_data_type("string"))
        assert dialect.compile_expr(text) == 'CAST("amt" AS Nullable(String))'

    @pytest.mark.parametrize(
        "type_name",
        ["Decimal(18, 2)", "DECIMAL(18, 2)", "decimal(18,2)", "Nullable(DECIMAL(18, 2))"],
    )
    def test_a_concrete_decimal_target_is_read_whatever_its_case(
        self, dialect: ClickHouseDialect, type_name: str
    ) -> None:
        """A ``Cast`` node carries the type as it was written.

        ``cast_to_obml_type`` renders the target itself, so it always spells it
        one way; a hand-built ``Cast`` does not, and the pre-round has to read
        the width off whichever spelling arrives or it rounds nothing.
        """
        sql = dialect.compile_expr(Cast(expr=col("amt"), type_name=type_name))
        assert "round(toDecimal256(toString(" in sql, sql

    def test_a_fixed_width_decimal_alias_names_its_scale(self, dialect: ClickHouseDialect) -> None:
        """``Decimal64(2)`` is scale 2 at precision 18, not precision 2."""
        sql = dialect.compile_expr(Cast(expr=col("amt"), type_name="Decimal64(2)"))
        assert 'round(toDecimal256(toString("amt"), 3), 2)' in sql, sql

    def test_a_decimal_target_this_cannot_measure_is_cast_as_it_stands(
        self, dialect: ClickHouseDialect
    ) -> None:
        """No width, no pre-round - and no crash on the way past it."""
        sql = dialect.compile_expr(Cast(expr=col("amt"), type_name="Decimal(18)"))
        assert sql == 'CAST("amt" AS Nullable(Decimal(18)))', sql

    def test_null_safe_join_keys_use_is_not_distinct_from(self, dialect: ClickHouseDialect) -> None:
        """From the second LEFT JOIN of a chain, the OR spelling has no join key."""

        def null_safe(name: str) -> Expr:
            left, right = col(name, "main"), col(name, "cte")
            return BinaryOp(
                BinaryOp(left, "=", right),
                "OR",
                BinaryOp(IsNull(expr=left), "AND", IsNull(expr=right)),
            )

        on = BinaryOp(BinaryOp(null_safe("a"), "AND", null_safe("b")), "AND", eq(col("c"), lit(1)))
        sql = dialect.compile_expr(dialect.join_condition(on))
        assert sql == (
            'isNotDistinctFrom("main"."a", "cte"."a") AND '
            'isNotDistinctFrom("main"."b", "cte"."b") AND "c" = 1'
        ), sql
        # Every other engine keeps the portable spelling.
        assert PostgresDialect().join_condition(on) is on


class TestDatabricksDialect:
    @pytest.fixture
    def dialect(self) -> DatabricksDialect:
        return DatabricksDialect()

    def test_name(self, dialect: DatabricksDialect) -> None:
        assert dialect.name == "databricks"

    def test_backtick_quoting(self, dialect: DatabricksDialect) -> None:
        assert dialect.quote_identifier("col") == "`col`"
        assert dialect.quote_identifier("has`tick") == "`has``tick`"

    @pytest.mark.parametrize("grain", [TimeGrain.HOUR, TimeGrain.DAY, TimeGrain.MONTH])
    def test_a_period_is_a_clock_time(self, dialect: DatabricksDialect, grain: TimeGrain) -> None:
        """``DATE_TRUNC`` returns a ``TIMESTAMP``, an instant, even of the clock
        time a zoned column is read as: cast back, it is that clock time."""
        period = dialect.compile_expr(dialect.render_time_grain(col("at"), grain))
        assert period == f"CAST(DATE_TRUNC('{grain.value}', `at`) AS TIMESTAMP_NTZ)"

    def test_a_sunday_week_is_a_clock_time(self, dialect: DatabricksDialect) -> None:
        dialect.week_start = WeekStart.SUNDAY
        period = dialect.compile_expr(dialect.render_time_grain(col("at"), TimeGrain.WEEK))
        assert "CAST(DATE_TRUNC('day', `at`) AS TIMESTAMP_NTZ) - make_interval(" in period


class TestDremioDialect:
    @pytest.fixture
    def dialect(self) -> DremioDialect:
        return DremioDialect()

    def test_name(self, dialect: DremioDialect) -> None:
        assert dialect.name == "dremio"

    def test_capabilities(self, dialect: DremioDialect) -> None:
        assert dialect.capabilities.supports_arrays is False
        assert dialect.capabilities.supports_ilike is False

    def test_not_in_of_a_computed_value_leaves_null_null(self, dialect: DremioDialect) -> None:
        """Dremio's planner takes a period for never NULL, and made ``NOT IN`` of
        dates no period starts at true for a row without a time."""
        period = FunctionCall(name="DATE_TRUNC", args=[Literal.string("quarter"), col("at")])
        values: list[Expr] = [Literal.string("2024-03-01"), Literal.string("2023-12-01")]
        assert dialect.compile_expr(InList(expr=period, values=values, negated=True)) == (
            """CASE WHEN DATE_TRUNC('quarter', "at") IS NULL THEN NULL """
            """ELSE DATE_TRUNC('quarter', "at") NOT IN ('2024-03-01', '2023-12-01') END"""
        )
        assert dialect.compile_expr(InList(expr=period, values=values)) == (
            """DATE_TRUNC('quarter', "at") IN ('2024-03-01', '2023-12-01')"""
        )
        assert dialect.compile_expr(InList(expr=col("at"), values=values, negated=True)) == (
            """"at" NOT IN ('2024-03-01', '2023-12-01')"""
        )

    @pytest.mark.parametrize(
        ("value", "sql"),
        [
            (UnaryOp(op="NOT", operand=col("a")), '(NOT "a")'),
            (BinaryOp(left=col("a"), op="OR", right=col("b")), '("a" OR "b")'),
        ],
        ids=["not", "or"],
    )
    def test_not_in_tests_the_whole_value_for_null(
        self, dialect: DremioDialect, value: Expr, sql: str
    ) -> None:
        """``NOT a IS NULL`` would be ``NOT (a IS NULL)``."""
        values: list[Expr] = [Literal(value=False)]
        assert dialect.compile_expr(InList(expr=value, values=values, negated=True)) == (
            f"CASE WHEN {sql} IS NULL THEN NULL ELSE {sql} NOT IN (FALSE) END"
        )

    def test_a_decimal_cast_fails_past_its_type(self, dialect: DremioDialect) -> None:
        """Dremio casts a value past a decimal's width to 0: a cast that comes
        back 0 of a value of at least one unit of the last place, compared as
        a double, which no value overflows, fails the query, and so does a
        value past the bound at 38 digits, which Dremio's planner folds for a
        constant, a string of the row's own cast to an integer; the type is
        kept (``test_decimal_overflow_exec`` runs it)."""
        expr = dialect.cast_to_obml_type(ColumnRef(name="x", table="t"), DecimalType(18, 2))

        assert dialect.compile_expr(expr) == (
            'CASE WHEN CAST(CASE WHEN CAST("t"."x" AS DECIMAL(18, 2)) = 0 '
            'AND ABS(CAST("t"."x" AS DOUBLE)) >= CAST(\'1E-2\' AS DOUBLE) '
            'OR ABS(CAST("t"."x" AS DECIMAL(38, 2))) >= 10000000000000000 '
            "THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 "
            'THEN CAST("t"."x" AS DECIMAL(18, 2)) END'
        )

    def test_a_type_of_38_digits_is_tested_by_its_own_cast(self, dialect: DremioDialect) -> None:
        """``decimal(38, 38)`` holds no 1; its own cast says so, and holds its
        largest value, which a test rounding a place fewer took past it."""
        sql = dialect.compile_expr(
            dialect.cast_to_obml_type(ColumnRef(name="x"), DecimalType(38, 38))
        )

        assert sql.startswith(
            'CASE WHEN CAST(CASE WHEN CAST("x" AS DECIMAL(38, 38)) = 0 '
            "AND ABS(CAST(\"x\" AS DOUBLE)) >= CAST('1E-38' AS DOUBLE) "
            'OR ABS(CAST("x" AS DECIMAL(38, 38))) >= 1 THEN'
        ), sql

    def test_a_bound_past_a_64_bit_integer_is_a_cast_string(self, dialect: DremioDialect) -> None:
        """Dremio refuses a numeric literal past a 64-bit integer; a type of 38
        integer digits has no bound a decimal can write, and needs none."""
        wide = dialect.compile_expr(
            dialect.cast_to_obml_type(ColumnRef(name="x"), DecimalType(30, 2))
        )
        whole = dialect.compile_expr(
            dialect.cast_to_obml_type(ColumnRef(name="x"), DecimalType(38, 0))
        )

        assert ">= CAST('10000000000000000000000000000' AS DECIMAL(38, 0)) THEN" in wide
        assert "DECIMAL(38, 0))) >=" not in whole

    def test_a_planner_taking_the_cast_off_puts_the_test_back(self, dialect: DremioDialect) -> None:
        """A total takes a measure's cast off and puts it back after the window."""
        expr = dialect.cast_to_obml_type(ColumnRef(name="x"), DecimalType(18, 2))
        assert isinstance(expr, Cast)

        recast = dataclasses.replace(expr, expr=ColumnRef(name="y"))

        assert "OBSL: a value past DECIMAL(18, 2)" in dialect.compile_expr(recast)

    def test_a_tested_cast_is_not_tested_again(self, dialect: DremioDialect) -> None:
        tested = dialect.cast_to_obml_type(ColumnRef(name="x"), DecimalType(18, 2))

        assert dialect.cast_to_obml_type(tested, DecimalType(18, 2)) is tested

    def test_a_literal_past_its_type_once_rounded_is_tested(self, dialect: DremioDialect) -> None:
        """99.995 is short of 100 but rounds to 100.00, past ``decimal(4, 2)``:
        compared with the bound at 38 digits, as Dremio's planner folds it."""
        expr = dialect.cast_to_obml_type(Literal(value=Decimal("99.995")), DecimalType(4, 2))

        assert "OR ABS(CAST(99.995 AS DECIMAL(38, 2))) >= 100 THEN" in (dialect.compile_expr(expr))

    @pytest.mark.parametrize(
        ("value", "declared", "source_exact"),
        [
            (ColumnRef(name="x"), DecimalType(40, 2), True),
            (Literal.string("1000000000"), DecimalType(40, 30), False),
        ],
        ids=["an_exact_value_past_36_integer_digits", "a_literal_past_8"],
    )
    def test_a_type_past_38_digits_is_tested_as_dremio_casts_it(
        self, dialect: DremioDialect, value: Expr, declared: DecimalType, source_exact: bool
    ) -> None:
        """Dremio casts ``decimal(40, 2)`` as ``DECIMAL(38, 2)``, 36 integer
        digits rather than 38, and ``decimal(40, 30)`` as ``DECIMAL(38, 30)``,
        which holds no 10^9."""
        expr = dialect.cast_to_obml_type(value, declared, source_exact=source_exact)

        assert "OBSL: a value past DECIMAL(38, " in dialect.compile_expr(expr)

    def test_a_literal_of_38_places_fits(self, dialect: DremioDialect) -> None:
        """Python's default context of 28 digits cannot round 0.5 to 38 places."""
        expr = dialect.cast_to_obml_type(Literal(value=Decimal("0.5")), DecimalType(38, 38))

        assert dialect.compile_expr(expr) == "CAST(0.5 AS DECIMAL(38, 38))"

    @pytest.mark.parametrize(
        ("value", "declared", "source_exact", "cast"),
        [
            (Literal.number(0), DecimalType(18, 2), False, "CAST(0 AS DECIMAL(18, 2))"),
            (
                Literal(value=Decimal("99.994")),
                DecimalType(4, 2),
                False,
                "CAST(99.994 AS DECIMAL(4, 2))",
            ),
            (
                Literal.string("12.34"),
                DecimalType(18, 2),
                False,
                "CAST('12.34' AS DECIMAL(18, 2))",
            ),
            (Literal(value=None), DecimalType(18, 2), False, "CAST(NULL AS DECIMAL(18, 2))"),
            (ColumnRef(name="x"), DecimalType(38, 0), True, 'CAST("x" AS DECIMAL(38, 0))'),
            (ColumnRef(name="x"), SimpleType(name="double"), False, 'CAST("x" AS DOUBLE)'),
        ],
        ids=[
            "a_literal_that_fits",
            "one_that_fits_once_rounded",
            "text_of_a_number_that_fits",
            "a_null",
            "no_float_past_38",
            "a_double",
        ],
    )
    def test_a_cast_no_value_can_pass_is_left_plain(
        self,
        dialect: DremioDialect,
        value: Expr,
        declared: DecimalType | SimpleType,
        source_exact: bool,
        cast: str,
    ) -> None:
        expr = dialect.cast_to_obml_type(value, declared, source_exact=source_exact)

        assert dialect.compile_expr(expr) == cast

    @staticmethod
    def _floor(unit: str, value: str = '"dt"') -> str:
        return (
            f"TIMESTAMPADD(DAY, -719162, DATE_TRUNC('{unit}', TIMESTAMPADD(DAY, 719162, {value})))"
        )

    @pytest.mark.parametrize(
        ("grain", "floored"),
        [
            (TimeGrain.SECOND, True),
            (TimeGrain.MINUTE, True),
            (TimeGrain.HOUR, True),
            (TimeGrain.DAY, True),
            (TimeGrain.MONTH, False),
            (TimeGrain.QUARTER, False),
            (TimeGrain.YEAR, False),
        ],
    )
    def test_a_time_before_1970_floors_to_its_own_period(
        self, dialect: DremioDialect, grain: TimeGrain, floored: bool
    ) -> None:
        """Dremio's ``DATE_TRUNC`` of a day, an hour, a minute or a second of a
        column rounds a time before 1970 up: New York's 1969-12-31 20:00 fell
        on 1970-01-01 (``test_the_first_hours_of_1970_west_of_utc`` runs it).
        Moved past 1970 by whole days it floors; the grain, the catalog's
        ``date_trunc`` and the spine's truncation all do. A month, a quarter
        and a year were right."""
        floor = self._floor(grain.value) if floored else f"DATE_TRUNC('{grain.value}', \"dt\")"
        grained = dialect.compile_expr(dialect.render_time_grain(col("dt"), grain))
        call = FunctionCall(name="date_trunc", args=[Literal.string(grain.value), col("dt")])

        assert grained == floor
        assert dialect.compile_expr(call) == floor
        assert dialect.render_date_trunc_sql('"dt"', grain.value) == floor

    def test_the_floor_is_a_range_of_the_column_dremio_can_prune(
        self, dialect: DremioDialect
    ) -> None:
        """Dremio reads ``DATE_TRUNC`` and ``TIMESTAMPADD`` of a column as a
        range of it and skips the files and partitions outside a filter: over
        36 daily files, a filter on two days read 60 of 1080 rows. A cast of a
        date to a timestamp it does not see through, and read all 1080."""
        for unit in ("second", "minute", "hour", "day"):
            sql = dialect.render_date_trunc_sql('"dt"', unit)
            assert "AS TIMESTAMP)" not in sql
            assert "CASE" not in sql

    def test_a_week_starts_on_the_day_of_its_date(self, dialect: DremioDialect) -> None:
        """A Monday week is ``DATE_TRUNC('week', ...)``, which was right before
        1970; a Sunday week steps back from the day's floor, where the day's
        ``DATE_TRUNC`` had put a time before 1970 in the week after."""
        monday = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))
        dialect.week_start = WeekStart.SUNDAY
        sunday = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))

        assert monday == "DATE_TRUNC('week', \"dt\")"
        assert sunday == f'TIMESTAMPADD(DAY, -(DAYOFWEEK("dt") - 1), {self._floor("day")})'

    @pytest.mark.parametrize("week_start", [WeekStart.MONDAY, WeekStart.SUNDAY])
    def test_a_relative_day_or_week_compares_a_date_with_a_date(
        self, dialect: DremioDialect, week_start: WeekStart
    ) -> None:
        """Today is a date, and so is its floor: a ``DATE`` column is compared
        with it as it is, so Dremio skips the files outside the range. Cast to
        a timestamp, the column was cast for the comparison and every file was
        read ("today" read 930 rows of 1080 where it had read 30)."""
        dialect.week_start = week_start
        for unit in ("day", "week"):
            sql = dialect.compile_relative_date_range(
                column=col("d"),
                unit=unit,
                count=1,
                direction="past",
                include_current=True,
                calendar=True,
            )
            assert "AS TIMESTAMP)" not in sql, sql


class TestBigQueryDialect:
    @pytest.fixture
    def dialect(self) -> BigQueryDialect:
        return BigQueryDialect()

    def test_name(self, dialect: BigQueryDialect) -> None:
        assert dialect.name == "bigquery"

    def test_capabilities(self, dialect: BigQueryDialect) -> None:
        assert dialect.capabilities.supports_cte is True
        assert dialect.capabilities.supports_qualify is True
        assert dialect.capabilities.supports_arrays is True
        assert dialect.capabilities.supports_semi_structured is True
        assert dialect.capabilities.supports_ilike is False

    def test_backtick_quoting(self, dialect: BigQueryDialect) -> None:
        assert dialect.quote_identifier("col") == "`col`"

    def test_time_grain(self, dialect: BigQueryDialect) -> None:
        result = dialect.render_time_grain(col("dt"), TimeGrain.MONTH)
        assert isinstance(result, FunctionCall)
        assert result.name == "DATE_TRUNC"

    def test_time_grain_week(self, dialect: BigQueryDialect) -> None:
        """A week follows the model's calendar rather than the dialect, so the
        assertion is on the SQL rather than the node: ISO by default, and
        BigQuery's plain WEEK once the model says Sunday.
        """
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))
        assert "ISOWEEK" in sql

        dialect.week_start = WeekStart.SUNDAY
        sunday = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))
        assert "ISOWEEK" not in sunday
        assert "WEEK" in sunday

    def test_type_map(self, dialect: BigQueryDialect) -> None:
        assert dialect._resolve_type_name("string") == "STRING"
        assert dialect._resolve_type_name("int") == "INT64"
        assert dialect._resolve_type_name("float") == "FLOAT64"
        assert dialect._resolve_type_name("boolean") == "BOOL"
        assert dialect._resolve_type_name("json") == "JSON"

    def test_median(self, dialect: BigQueryDialect) -> None:
        expr = FunctionCall(name="MEDIAN", args=[ColumnRef(name="price")])
        sql = dialect.compile_expr(expr)
        assert "ARRAY_AGG(`price` IGNORE NULLS ORDER BY `price`)" in sql
        assert "APPROX_QUANTILES" not in sql
        # One midpoint for every type: sign-aware, divided by a NUMERIC so an
        # INT64 stays exact, and a whole operand of a surrounding formula.
        assert sql.startswith("CASE WHEN") and sql.endswith(" END")
        assert sql.count("/ NUMERIC '2'") == 3
        assert "/ 2" not in sql

    def test_mode(self, dialect: BigQueryDialect) -> None:
        expr = FunctionCall(name="MODE", args=[ColumnRef(name="status")])
        sql = dialect.compile_expr(expr)
        assert "APPROX_TOP_COUNT" in sql


class TestDuckDBDialect:
    @pytest.fixture
    def dialect(self) -> DuckDBDialect:
        return DuckDBDialect()

    def test_name(self, dialect: DuckDBDialect) -> None:
        assert dialect.name == "duckdb"

    def test_capabilities(self, dialect: DuckDBDialect) -> None:
        assert dialect.capabilities.supports_cte is True
        assert dialect.capabilities.supports_qualify is True
        assert dialect.capabilities.supports_arrays is True
        assert dialect.capabilities.supports_ilike is True

    def test_quote_identifier(self, dialect: DuckDBDialect) -> None:
        assert dialect.quote_identifier("col") == '"col"'
        assert dialect.quote_identifier('has"quote') == '"has""quote"'

    def test_time_grain(self, dialect: DuckDBDialect) -> None:
        result = dialect.render_time_grain(col("dt"), TimeGrain.MONTH)
        assert isinstance(result, FunctionCall)
        assert result.name == "date_trunc"

    def test_two_part_table_ref(self, dialect: DuckDBDialect) -> None:
        ref = dialect.format_table_ref("db", "main", "orders")
        assert ref == '"main"."orders"'

    def test_string_contains_ilike(self, dialect: DuckDBDialect) -> None:
        result = dialect.render_string_contains(col("name"), lit("foo"))
        sql = dialect.compile_expr(result)
        assert "ILIKE" in sql


class TestMySQLDialect:
    @pytest.fixture
    def dialect(self) -> MySQLDialect:
        return MySQLDialect()

    def test_name(self, dialect: MySQLDialect) -> None:
        assert dialect.name == "mysql"

    def test_capabilities(self, dialect: MySQLDialect) -> None:
        assert dialect.capabilities.supports_cte is True
        assert dialect.capabilities.supports_qualify is False
        assert dialect.capabilities.supports_ilike is False
        assert dialect.capabilities.supports_arrays is False
        assert dialect.capabilities.supports_union_all_by_name is False
        assert dialect.capabilities.unsupported_aggregations == [
            "mode",
            "first",
            "last",
            "corr",
            "covar_pop",
            "covar_samp",
            "regr_slope",
            "regr_intercept",
            "measure",
        ]

    def test_quote_identifier(self, dialect: MySQLDialect) -> None:
        assert dialect.quote_identifier("col") == "`col`"
        assert dialect.quote_identifier("has`tick") == "`has``tick`"

    def test_group_by_cube_raises_domain_error(self, dialect: MySQLDialect) -> None:
        """Regression: MySQL CUBE used to surface as bare NotImplementedError
        and become a 500 through the API. Must raise the structured
        ``UnsupportedGroupingError`` so routers map it to a 422 with
        dialect + grouping fields.
        """
        from orionbelt.dialect.base import UnsupportedGroupingError

        with pytest.raises(UnsupportedGroupingError) as exc:
            dialect.compile_group_by([ColumnRef(name="x")], "cube")
        assert exc.value.dialect == "mysql"
        assert exc.value.grouping == "cube"

    def test_group_by_rollup_unchanged(self, dialect: MySQLDialect) -> None:
        """ROLLUP path is unaffected by the CUBE error refactor."""
        sql = dialect.compile_group_by([ColumnRef(name="x")], "rollup")
        assert sql == "GROUP BY `x` WITH ROLLUP"

    def test_format_table_ref(self, dialect: MySQLDialect) -> None:
        ref = dialect.format_table_ref("ignored_db", "myschema", "orders")
        assert ref == "`myschema`.`orders`"

    def test_format_table_ref_escapes(self, dialect: MySQLDialect) -> None:
        ref = dialect.format_table_ref("db", "my`schema", "my`table")
        assert ref == "`my``schema`.`my``table`"

    def test_order_by_asc_no_nulls_position(self, dialect: MySQLDialect) -> None:
        """Plain ASC — MySQL default applies, no workaround."""
        item = OrderByItem(expr=ColumnRef(name="x"))
        assert dialect.compile_order_by(item) == "`x` ASC"

    def test_order_by_asc_nulls_first_matches_mysql_default(self, dialect: MySQLDialect) -> None:
        """ASC NULLS FIRST = MySQL default → emit plain ASC, no IS NULL hack."""
        item = OrderByItem(expr=ColumnRef(name="x"), nulls_last=False)
        assert dialect.compile_order_by(item) == "`x` ASC"

    def test_order_by_desc_nulls_last_matches_mysql_default(self, dialect: MySQLDialect) -> None:
        """DESC NULLS LAST = MySQL default → emit plain DESC, no workaround."""
        item = OrderByItem(expr=ColumnRef(name="x"), desc=True, nulls_last=True)
        assert dialect.compile_order_by(item) == "`x` DESC"

    def test_order_by_asc_nulls_last_uses_workaround(self, dialect: MySQLDialect) -> None:
        """ASC NULLS LAST conflicts with MySQL default → IS NULL workaround."""
        item = OrderByItem(expr=ColumnRef(name="x"), nulls_last=True)
        assert dialect.compile_order_by(item) == "`x` IS NULL ASC, `x` ASC"

    def test_order_by_desc_nulls_first_uses_workaround(self, dialect: MySQLDialect) -> None:
        """DESC NULLS FIRST conflicts with MySQL default → IS NULL workaround."""
        item = OrderByItem(expr=ColumnRef(name="x"), desc=True, nulls_last=False)
        assert dialect.compile_order_by(item) == "`x` IS NULL DESC, `x` DESC"

    def test_compile_simple_select(self, dialect: MySQLDialect) -> None:
        ast = QueryBuilder().select(Star()).from_("orders").build()
        sql = dialect.compile(ast)
        assert "SELECT *" in sql
        assert "FROM `orders`" in sql

    def test_compile_aggregation(self, dialect: MySQLDialect) -> None:
        ast = (
            QueryBuilder()
            .select(
                col("country", "c"),
                AliasedExpr(
                    expr=FunctionCall(name="SUM", args=[col("amount", "o")]),
                    alias="total",
                ),
            )
            .from_("orders", alias="o")
            .join("customers", on=eq(col("customer_id", "o"), col("id", "c")), alias="c")
            .group_by(col("country", "c"))
            .order_by(col("total"), desc=True)
            .limit(100)
            .build()
        )
        sql = dialect.compile(ast)
        assert "SELECT" in sql
        assert "SUM" in sql
        assert "GROUP BY" in sql
        assert "ORDER BY" in sql
        assert "DESC" in sql
        assert "LIMIT 100" in sql
        # MySQL uses backtick quoting
        assert "`total`" in sql
        assert "`c`" in sql

    def test_time_grain_day(self, dialect: MySQLDialect) -> None:
        """DATE_FORMAT answers a string, so the grain casts it back to a DATE.

        Every other dialect's grain returns a date or a timestamp; without the
        cast this one returned text, which is the same dimension arriving as a
        different type depending on the engine underneath it.
        """
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.DAY))
        assert sql == "CAST(DATE_FORMAT(`dt`, '%Y-%m-%d') AS DATE)"

    def test_time_grain_month(self, dialect: MySQLDialect) -> None:
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.MONTH))
        assert sql == "CAST(DATE_FORMAT(`dt`, '%Y-%m-01') AS DATE)"

    def test_a_sub_day_grain_keeps_its_time(self, dialect: MySQLDialect) -> None:
        """An hour grain casts to DATETIME, not DATE, or the hour is lost."""
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.HOUR))
        assert sql == "CAST(DATE_FORMAT(`dt`, '%Y-%m-%d %H:00:00') AS DATETIME)"

    def test_time_grain_quarter(self, dialect: MySQLDialect) -> None:
        from orionbelt.ast.nodes import RawSQL

        result = dialect.render_time_grain(col("dt"), TimeGrain.QUARTER)
        assert isinstance(result, RawSQL)
        assert "MAKEDATE" in result.sql
        assert "QUARTER" in result.sql

    def test_time_grain_year(self, dialect: MySQLDialect) -> None:
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.YEAR))
        assert sql == "CAST(DATE_FORMAT(`dt`, '%Y-01-01') AS DATE)"

    def test_time_grain_week(self, dialect: MySQLDialect) -> None:
        """Breaking: a weekly bucket is the week's start date, not a ``%Y-%u``
        year-week label.

        MySQL was the only dialect labelling the bucket instead of dating it,
        which made a weekly dimension incomparable with the same model's
        ``date_trunc('week', ...)`` and with every other engine.
        """
        sql = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))
        assert "%Y-%u" not in sql
        assert "WEEKDAY(" in sql

        dialect.week_start = WeekStart.SUNDAY
        sunday = dialect.compile_expr(dialect.render_time_grain(col("dt"), TimeGrain.WEEK))
        assert "DAYOFWEEK(" in sunday

    def test_compile_listagg(self, dialect: MySQLDialect) -> None:
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="val")],
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert "GROUP_CONCAT(" in sql
        assert "SEPARATOR ','" in sql

    def test_compile_listagg_with_order_by(self, dialect: MySQLDialect) -> None:
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="val")],
            order_by=[OrderByItem(expr=ColumnRef(name="val"))],
            separator="; ",
        )
        sql = dialect.compile_expr(expr)
        assert "GROUP_CONCAT(" in sql
        assert "ORDER BY" in sql
        assert "SEPARATOR '; '" in sql

    def test_compile_median(self, dialect: MySQLDialect) -> None:
        expr = FunctionCall(name="MEDIAN", args=[ColumnRef(name="price")])
        sql = dialect.compile_expr(expr)
        assert "GROUP_CONCAT(`price` ORDER BY `price` SEPARATOR ',')" in sql
        assert "FLOOR((COUNT(`price`) + 1) / 2)" in sql
        assert "CEIL((COUNT(`price`) + 1) / 2)" in sql

    def test_compile_mode_raises(self, dialect: MySQLDialect) -> None:
        from orionbelt.dialect.base import UnsupportedAggregationError

        expr = FunctionCall(name="MODE", args=[ColumnRef(name="status")])
        with pytest.raises(UnsupportedAggregationError, match="mysql.*MODE"):
            dialect.compile_expr(expr)

    def test_current_date_sql(self, dialect: MySQLDialect) -> None:
        assert dialect.current_date_sql() == "CURDATE()"

    def test_date_add_positive(self, dialect: MySQLDialect) -> None:
        sql = dialect.date_add_sql("CURDATE()", "day", 7)
        assert sql == "DATE_ADD(CURDATE(), INTERVAL 7 DAY)"

    def test_date_add_negative(self, dialect: MySQLDialect) -> None:
        sql = dialect.date_add_sql("CURDATE()", "day", -7)
        assert sql == "DATE_SUB(CURDATE(), INTERVAL 7 DAY)"

    def test_type_map(self, dialect: MySQLDialect) -> None:
        assert dialect._resolve_type_name("string") == "VARCHAR(255)"
        assert dialect._resolve_type_name("boolean") == "TINYINT(1)"
        assert dialect._resolve_type_name("timestamp_tz") == "DATETIME"
        assert dialect._resolve_type_name("int") == "INT"
        assert dialect._resolve_type_name("float") == "DOUBLE"

    def test_string_contains_uses_concat(self, dialect: MySQLDialect) -> None:
        result = dialect.render_string_contains(col("name"), lit("foo"))
        sql = dialect.compile_expr(result)
        assert "LIKE" in sql
        assert "CONCAT(" in sql
        # Must NOT use || (logical OR in MySQL)
        assert "||" not in sql

    def test_multi_field_count_uses_concat(self, dialect: MySQLDialect) -> None:
        sql = dialect._compile_multi_field_count(
            [ColumnRef(name="a"), ColumnRef(name="b")], distinct=True
        )
        assert "CONCAT(" in sql
        assert "COUNT(DISTINCT" in sql
        assert "CHAR" in sql

    def test_registry_includes_mysql(self) -> None:
        assert "mysql" in DialectRegistry.available()

    def test_cast_boolean_uses_signed_not_tinyint(self, dialect: MySQLDialect) -> None:
        """``TINYINT(1)`` is a legal column type and an illegal cast target (#357).

        This asserted ``TINYINT(1)`` before, which MySQL rejects with error 1064,
        so a measure declaring ``dataType: boolean`` validated clean and compiled
        to invalid SQL. ``SIGNED`` is MySQL's own reading of a boolean.
        """
        expr = Cast(expr=col("age"), type_name="boolean")
        assert dialect.compile_expr(expr) == "CAST(`age` AS SIGNED)"

    def test_cast_int_uses_signed(self, dialect: MySQLDialect) -> None:
        """``INT`` is this dialect's column type for ``int`` and no cast target:
        a multi-fact union pads an integer column it does not carry with
        ``CAST(NULL AS int)``, which was error 1064."""
        assert dialect.compile_expr(Cast(expr=Literal.null(), type_name="int")) == (
            "CAST(NULL AS SIGNED)"
        )

    def test_cast_timestamp_uses_datetime(self, dialect: MySQLDialect) -> None:
        """``TIMESTAMP`` is not in MySQL's cast vocabulary either (#357).

        ``DATETIME`` is what this dialect's own ``_ABSTRACT_TYPE_MAP`` already
        uses; the typed-literal path was fixed for this and the measure
        ``dataType`` path was not.
        """
        expr = Cast(expr=col("seen"), type_name="timestamp")
        assert dialect.compile_expr(expr) == "CAST(`seen` AS DATETIME)"

    def test_cast_string_abstract_uses_safe_char_length(self, dialect: MySQLDialect) -> None:
        """Abstract ``string`` (VARCHAR(255)) maps to CHAR(255) — inside CHAR's limit."""
        expr = Cast(expr=col("name"), type_name="string")
        sql = dialect.compile_expr(expr)
        assert sql == "CAST(`name` AS CHAR(255))"

    def test_cast_obml_string_drops_oversized_length(self, dialect: MySQLDialect) -> None:
        """OBML ``string`` resolves to VARCHAR(65535) for DDL; in CAST that
        exceeds CHAR's 255-char column limit, so the dialect must drop the
        length and emit plain ``CHAR`` rather than the invalid ``CHAR(65535)``.
        """
        from orionbelt.models.types import SimpleType

        rendered = dialect.render_obml_type(SimpleType(name="string"))
        assert rendered == "VARCHAR(65535)"
        expr = Cast(expr=col("name"), type_name=rendered)
        sql = dialect.compile_expr(expr)
        assert sql == "CAST(`name` AS CHAR)"

    def test_cast_varchar_no_length(self, dialect: MySQLDialect) -> None:
        expr = Cast(expr=col("name"), type_name="VARCHAR")
        sql = dialect.compile_expr(expr)
        assert sql == "CAST(`name` AS CHAR)"

    def test_cast_varchar_small_length_preserved(self, dialect: MySQLDialect) -> None:
        expr = Cast(expr=col("name"), type_name="VARCHAR(64)")
        sql = dialect.compile_expr(expr)
        assert sql == "CAST(`name` AS CHAR(64))"


class TestCrossDialectConsistency:
    """Ensure the same query produces valid SQL across all dialects."""

    def _build_test_query(self) -> Select:
        return (
            QueryBuilder()
            .select(
                col("country"),
                AliasedExpr(
                    expr=FunctionCall(name="SUM", args=[col("amount")]),
                    alias="total",
                ),
            )
            .from_("orders")
            .where(BinaryOp(left=col("status"), op="=", right=lit("active")))
            .group_by(col("country"))
            .order_by(col("total"), desc=True)
            .limit(10)
            .build()
        )

    @pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
    def test_all_dialects_produce_valid_sql(self, dialect_name: str) -> None:
        ast = self._build_test_query()
        dialect = DialectRegistry.get(dialect_name)
        sql = dialect.compile(ast)
        # All dialects should produce SELECT, FROM, WHERE, GROUP BY, ORDER BY, LIMIT
        assert "SELECT" in sql
        assert "FROM" in sql
        assert "WHERE" in sql
        assert "GROUP BY" in sql
        assert "ORDER BY" in sql
        assert "LIMIT" in sql
        assert "SUM" in sql


class TestWindowFunctionRendering:
    """Test window function rendering across all dialects."""

    @pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
    def test_sum_over_empty(self, dialect_name: str) -> None:
        """SUM(x) OVER () — grand total."""
        dialect = DialectRegistry.get(dialect_name)
        wf = WindowFunction(func_name="SUM", args=[ColumnRef(name="amount")])
        sql = dialect.compile_expr(wf)
        assert "SUM(" in sql
        assert "OVER ()" in sql

    @pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
    def test_count_distinct_over_empty(self, dialect_name: str) -> None:
        """COUNT(DISTINCT x) OVER ()."""
        dialect = DialectRegistry.get(dialect_name)
        wf = WindowFunction(
            func_name="COUNT",
            args=[ColumnRef(name="id")],
            distinct=True,
        )
        sql = dialect.compile_expr(wf)
        assert "COUNT(DISTINCT" in sql
        assert "OVER ()" in sql

    @pytest.mark.parametrize("dialect_name", ALL_DIALECTS)
    def test_with_partition_by(self, dialect_name: str) -> None:
        """SUM(x) OVER (PARTITION BY dept)."""
        dialect = DialectRegistry.get(dialect_name)
        wf = WindowFunction(
            func_name="SUM",
            args=[ColumnRef(name="amount")],
            partition_by=[ColumnRef(name="dept")],
        )
        sql = dialect.compile_expr(wf)
        assert "SUM(" in sql
        assert "PARTITION BY" in sql
        assert "OVER (" in sql

    def test_with_order_by(self) -> None:
        """ROW_NUMBER() OVER (ORDER BY salary DESC)."""
        dialect = DialectRegistry.get("postgres")
        wf = WindowFunction(
            func_name="ROW_NUMBER",
            args=[],
            order_by=[OrderByItem(expr=ColumnRef(name="salary"), desc=True)],
        )
        sql = dialect.compile_expr(wf)
        assert "ROW_NUMBER()" in sql
        assert "ORDER BY" in sql
        assert "DESC" in sql

    def test_with_partition_and_order(self) -> None:
        """SUM(x) OVER (PARTITION BY dept ORDER BY hire_date ASC)."""
        dialect = DialectRegistry.get("postgres")
        wf = WindowFunction(
            func_name="SUM",
            args=[ColumnRef(name="salary")],
            partition_by=[ColumnRef(name="dept")],
            order_by=[OrderByItem(expr=ColumnRef(name="hire_date"))],
        )
        sql = dialect.compile_expr(wf)
        assert "PARTITION BY" in sql
        assert "ORDER BY" in sql


@pytest.mark.parametrize(
    ("dialect_name", "expected_date_fn", "expected_add_fn"),
    [
        ("bigquery", "CURRENT_DATE()", "DATE_ADD"),
        ("clickhouse", "today()", "addDays"),
        ("databricks", "current_date()", "date_add("),
        ("dremio", "CURRENT_DATE", "TIMESTAMPADD"),
        ("duckdb", "CURRENT_DATE", "INTERVAL"),
        ("mysql", "CURDATE()", "DATE_SUB"),
        ("postgres", "CURRENT_DATE", "INTERVAL"),
        ("snowflake", "CURRENT_DATE()", "DATEADD('day'"),
    ],
)
def test_relative_date_range_compiles(
    dialect_name: str, expected_date_fn: str, expected_add_fn: str
) -> None:
    dialect = DialectRegistry.get(dialect_name)
    expr = RelativeDateRange(
        column=ColumnRef(name="order_date"),
        unit="day",
        count=7,
        direction="past",
        include_current=True,
    )
    sql = dialect.compile_expr(expr)
    assert "order_date" in sql
    assert expected_date_fn in sql
    assert expected_add_fn in sql


class TestListaggRendering:
    """Test LISTAGG rendering across all dialects."""

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "STRING_AGG"),
            ("clickhouse", "arrayStringConcat(groupArray("),
            ("databricks", "ARRAY_JOIN(COLLECT_LIST("),
            ("dremio", "LISTAGG"),
            ("duckdb", "STRING_AGG"),
            ("mysql", "GROUP_CONCAT"),
            ("postgres", "STRING_AGG"),
            ("snowflake", "LISTAGG"),
        ],
    )
    def test_basic_listagg(self, dialect_name: str, expected: str) -> None:
        """LISTAGG without DISTINCT or ORDER BY."""
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="product_name")],
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert expected in sql
        assert "','" in sql

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "STRING_AGG(DISTINCT"),
            ("clickhouse", "groupUniqArray("),
            ("databricks", "ARRAY_JOIN(COLLECT_SET("),
            ("dremio", "LISTAGG(DISTINCT"),
            ("duckdb", "STRING_AGG(DISTINCT"),
            ("mysql", "GROUP_CONCAT(DISTINCT"),
            ("postgres", "STRING_AGG(DISTINCT"),
            ("snowflake", "LISTAGG(DISTINCT"),
        ],
    )
    def test_listagg_distinct(self, dialect_name: str, expected: str) -> None:
        """LISTAGG with DISTINCT."""
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="product_name")],
            distinct=True,
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert expected in sql

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "ORDER BY"),
            ("clickhouse", "arraySort(groupArray("),
            ("databricks", "SORT_ARRAY(COLLECT_LIST("),
            ("dremio", "WITHIN GROUP (ORDER BY"),
            ("duckdb", "ORDER BY"),
            ("mysql", "ORDER BY"),
            ("postgres", "ORDER BY"),
            ("snowflake", "WITHIN GROUP (ORDER BY"),
        ],
    )
    def test_listagg_order_by(self, dialect_name: str, expected: str) -> None:
        """LISTAGG with ORDER BY."""
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="product_name")],
            order_by=[OrderByItem(expr=ColumnRef(name="product_name"))],
            separator="; ",
        )
        sql = dialect.compile_expr(expr)
        assert expected in sql
        assert "'; '" in sql

    @pytest.mark.parametrize(
        ("dialect_name", "expected_distinct", "expected_order"),
        [
            ("bigquery", "STRING_AGG(DISTINCT", "ORDER BY"),
            ("clickhouse", "arrayReverseSort(groupUniqArray(", ""),
            ("databricks", "SORT_ARRAY(COLLECT_SET(", ""),
            ("dremio", "LISTAGG(DISTINCT", "WITHIN GROUP (ORDER BY"),
            ("duckdb", "STRING_AGG(DISTINCT", "ORDER BY"),
            ("mysql", "GROUP_CONCAT(DISTINCT", "ORDER BY"),
            ("postgres", "STRING_AGG(DISTINCT", "ORDER BY"),
            ("snowflake", "LISTAGG(DISTINCT", "WITHIN GROUP (ORDER BY"),
        ],
    )
    def test_listagg_distinct_order_by(
        self, dialect_name: str, expected_distinct: str, expected_order: str
    ) -> None:
        """LISTAGG with DISTINCT + ORDER BY."""
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="product_name")],
            distinct=True,
            order_by=[OrderByItem(expr=ColumnRef(name="product_name"), desc=True)],
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert expected_distinct in sql
        if expected_order:
            assert expected_order in sql

    def test_default_separator(self) -> None:
        """When separator is None, default comma is used."""
        dialect = DialectRegistry.get("postgres")
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="val")],
        )
        sql = dialect.compile_expr(expr)
        assert "STRING_AGG" in sql
        assert "','" in sql

    @pytest.mark.parametrize("dialect_name", ["clickhouse", "databricks"])
    def test_cross_column_order_by_raises(self, dialect_name: str) -> None:
        """ORDER BY on different column than aggregated raises in ClickHouse/Databricks.

        A domain ``UnsupportedAggregationError`` subclass, not a bare
        ``ValueError``: routers translate the former to a 422 and would surface
        the latter as a 500.
        """
        from orionbelt.dialect.base import CrossColumnOrderNotSupportedError

        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="product_name")],
            order_by=[OrderByItem(expr=ColumnRef(name="created_at"))],
            separator=",",
        )
        with pytest.raises(CrossColumnOrderNotSupportedError) as excinfo:
            dialect.compile_expr(expr)
        assert excinfo.value.dialect == dialect_name
        assert excinfo.value.aggregation == "listagg"

    def test_clickhouse_desc_uses_reverse_sort(self) -> None:
        """ClickHouse uses arrayReverseSort for DESC ordering."""
        dialect = DialectRegistry.get("clickhouse")
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="val")],
            order_by=[OrderByItem(expr=ColumnRef(name="val"), desc=True)],
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert "arrayReverseSort(" in sql

    def test_databricks_desc_uses_sort_array_false(self) -> None:
        """Databricks uses SORT_ARRAY(arr, false) for DESC ordering."""
        dialect = DialectRegistry.get("databricks")
        expr = FunctionCall(
            name="LISTAGG",
            args=[ColumnRef(name="val")],
            order_by=[OrderByItem(expr=ColumnRef(name="val"), desc=True)],
            separator=",",
        )
        sql = dialect.compile_expr(expr)
        assert "SORT_ARRAY(" in sql
        assert "false)" in sql


class TestAnyValueRendering:
    """Test ANY_VALUE rendering across all dialects."""

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "ANY_VALUE("),
            ("clickhouse", "any("),
            ("databricks", "ANY_VALUE("),
            ("dremio", "ANY_VALUE("),
            ("duckdb", "ANY_VALUE("),
            ("mysql", "ANY_VALUE("),
            ("postgres", "ANY_VALUE("),
            ("snowflake", "ANY_VALUE("),
        ],
    )
    def test_any_value(self, dialect_name: str, expected: str) -> None:
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(name="ANY_VALUE", args=[ColumnRef(name="status")])
        sql = dialect.compile_expr(expr)
        assert expected in sql


class TestModeRendering:
    """Test MODE rendering across dialects."""

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "APPROX_TOP_COUNT("),
            ("clickhouse", 'sumMapIf(["status"], [toUInt64(1)], "status" IS NOT NULL)'),
            ("databricks", "MODE(`status`, true)"),
            ("duckdb", 'MODE("status" ORDER BY "status")'),
            ("postgres", "MODE() WITHIN GROUP (ORDER BY"),
            ("snowflake", "MODE("),
        ],
    )
    def test_mode(self, dialect_name: str, expected: str) -> None:
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(name="MODE", args=[ColumnRef(name="status")])
        sql = dialect.compile_expr(expr)
        assert expected in sql

    def test_dremio_mode_raises(self) -> None:
        """Dremio does not support MODE."""
        from orionbelt.dialect.base import UnsupportedAggregationError

        dialect = DialectRegistry.get("dremio")
        expr = FunctionCall(name="MODE", args=[ColumnRef(name="status")])
        with pytest.raises(UnsupportedAggregationError, match="dremio.*MODE"):
            dialect.compile_expr(expr)

    def test_mysql_mode_raises(self) -> None:
        """MySQL does not support MODE."""
        from orionbelt.dialect.base import UnsupportedAggregationError

        dialect = DialectRegistry.get("mysql")
        expr = FunctionCall(name="MODE", args=[ColumnRef(name="status")])
        with pytest.raises(UnsupportedAggregationError, match="mysql.*MODE"):
            dialect.compile_expr(expr)


class TestStatisticRendering:
    """The statistical aggregates, each the SQL standard's statistic on every dialect.

    Executed against each engine in ``vendor_exec/test_statistics_exec.py``;
    these pin the rendering that run measured.
    """

    X = ColumnRef(name="x")
    Y = ColumnRef(name="y")

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("STDDEV", "STDDEV_SAMP(`x`)"),
            ("VARIANCE", "VAR_SAMP(`x`)"),
            ("STDDEV_POP", "STDDEV_POP(`x`)"),
            ("VAR_POP", "VAR_POP(`x`)"),
        ],
    )
    def test_mysql_renders_the_sample_statistics(self, name: str, expected: str) -> None:
        """MySQL's ``STDDEV`` and ``VARIANCE`` are its population statistics."""
        sql = DialectRegistry.get("mysql").compile_expr(FunctionCall(name=name, args=[self.X]))
        assert sql == expected

    @pytest.mark.parametrize(
        ("name", "args", "expected"),
        [
            ("STDDEV", ["x"], 'if(count("x") < 2, NULL, stddevSampStable("x"))'),
            ("VARIANCE", ["x"], 'if(count("x") < 2, NULL, varSampStable("x"))'),
            ("STDDEV_POP", ["x"], 'if(count("x") < 1, NULL, stddevPopStable("x"))'),
            ("VAR_POP", ["x"], 'if(count("x") < 1, NULL, varPopStable("x"))'),
            (
                "COVAR_SAMP",
                ["x", "y"],
                'if(countIf(isNotNull("x") AND isNotNull("y")) < 2, NULL, '
                'covarSampStable("x", "y"))',
            ),
            (
                "COVAR_POP",
                ["x", "y"],
                'if(countIf(isNotNull("x") AND isNotNull("y")) < 1, NULL, '
                'covarPopStable("x", "y"))',
            ),
            (
                "CORR",
                ["x", "y"],
                'if(isFinite(corrStable("x", "y")), corrStable("x", "y"), NULL)',
            ),
        ],
    )
    def test_clickhouse_renders_the_stable_functions(
        self, name: str, args: list[str], expected: str
    ) -> None:
        """The plain ``varSamp`` family cancels far from zero, and answers ``nan`` or
        ``inf`` where the statistic is undefined."""
        expr = FunctionCall(name=name, args=[ColumnRef(name=a) for a in args])
        assert DialectRegistry.get("clickhouse").compile_expr(expr) == expected

    def test_clickhouse_counts_distinct_values(self) -> None:
        expr = FunctionCall(name="STDDEV", args=[self.X], distinct=True)
        assert DialectRegistry.get("clickhouse").compile_expr(expr) == (
            'if(count(DISTINCT "x") < 2, NULL, stddevSampStable(DISTINCT "x"))'
        )

    @pytest.mark.parametrize(
        ("dialect_name", "name", "expected"),
        [
            (
                "duckdb",
                "CORR",
                'CASE WHEN isfinite(CORR("x", "y")) THEN CORR("x", "y") END',
            ),
            (
                "duckdb",
                "REGR_SLOPE",
                'CASE WHEN isfinite(REGR_SLOPE("x", "y")) THEN REGR_SLOPE("x", "y") END',
            ),
            ("duckdb", "REGR_INTERCEPT", 'REGR_INTERCEPT("x", "y")'),
            ("bigquery", "CORR", "IF(IS_NAN(CORR(`x`, `y`)), NULL, CORR(`x`, `y`))"),
            (
                "dremio",
                "COVAR_SAMP",
                'CASE WHEN COUNT(CASE WHEN "x" IS NOT NULL AND "y" IS NOT NULL THEN 1 END) >= 2 '
                'THEN COVAR_SAMP("x", "y") END',
            ),
            # Over no pair Dremio answered 0.
            (
                "dremio",
                "COVAR_POP",
                'CASE WHEN COUNT(CASE WHEN "x" IS NOT NULL AND "y" IS NOT NULL THEN 1 END) >= 1 '
                'THEN COVAR_POP("x", "y") END',
            ),
            (
                "databricks",
                "CORR",
                "try_divide(COVAR_POP(`x`, `y`), "
                "STDDEV_POP(CASE WHEN `y` IS NOT NULL THEN `x` END) * "
                "STDDEV_POP(CASE WHEN `x` IS NOT NULL THEN `y` END))",
            ),
            ("postgres", "CORR", 'CORR("x", "y")'),
            ("snowflake", "CORR", 'CORR("x", "y")'),
        ],
    )
    def test_an_undefined_statistic_is_null(
        self, dialect_name: str, name: str, expected: str
    ) -> None:
        """Where the engine answers NaN, or raises, over one pair or a constant column."""
        expr = FunctionCall(name=name, args=[self.X, self.Y])
        assert DialectRegistry.get(dialect_name).compile_expr(expr) == expected

    @pytest.mark.parametrize("dialect_name", ["postgres", "snowflake", "duckdb", "dremio"])
    def test_other_dialects_keep_the_standard_names(self, dialect_name: str) -> None:
        sql = DialectRegistry.get(dialect_name).compile_expr(
            FunctionCall(name="STDDEV", args=[self.X])
        )
        assert sql == 'STDDEV("x")'

    @pytest.mark.parametrize("name", ["corr", "regr_slope", "regr_intercept"])
    def test_dremio_refuses_what_it_cannot_parse(self, name: str) -> None:
        from orionbelt.dialect.base import UnsupportedAggregationError

        expr = FunctionCall(name=name.upper(), args=[self.X, self.Y])
        with pytest.raises(UnsupportedAggregationError):
            DialectRegistry.get("dremio").compile_expr(expr)


class TestMedianRendering:
    """Test MEDIAN rendering across all dialects."""

    @pytest.mark.parametrize(
        ("dialect_name", "expected"),
        [
            ("bigquery", "IGNORE NULLS ORDER BY"),
            ("clickhouse", "quantileExactInclusive(0.5)(toFloat64("),
            ("databricks", "MEDIAN("),
            ("dremio", "MEDIAN(CAST("),
            ("duckdb", "MEDIAN(CAST("),
            ("mysql", "GROUP_CONCAT("),
            ("postgres", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY"),
            ("snowflake", "MEDIAN("),
        ],
    )
    def test_median(self, dialect_name: str, expected: str) -> None:
        dialect = DialectRegistry.get(dialect_name)
        expr = FunctionCall(name="MEDIAN", args=[ColumnRef(name="price")])
        sql = dialect.compile_expr(expr)
        assert expected in sql

    @staticmethod
    def _mysql_statement(*, cte: bool, column: Expr) -> str:
        inner = Select(
            columns=[AliasedExpr(expr=column, alias="m")], from_=From(source="t", alias="t")
        )
        if not cte:
            return DialectRegistry.get("mysql").compile_select(inner)
        outer = Select(
            columns=[AliasedExpr(expr=ColumnRef(name="m", table="c"), alias="m")],
            from_=From(source="c", alias="c"),
            ctes=[CTE(name="c", query=inner)],
        )
        return DialectRegistry.get("mysql").compile_select(outer)

    @pytest.mark.parametrize("cte", [False, True], ids=["flat", "in a CTE"])
    @pytest.mark.parametrize("name", ["MEDIAN", "LISTAGG"])
    def test_mysql_lifts_the_group_concat_limit_on_the_statement(
        self, cte: bool, name: str
    ) -> None:
        """GROUP_CONCAT cuts at 1024 bytes; SET_VAR lifts it, but only from the
        statement's own SELECT (probed: a hint in another CTE is ignored)."""
        sql = self._mysql_statement(
            cte=cte, column=FunctionCall(name=name, args=[ColumnRef(name="price")])
        )
        assert sql.count("SET_VAR(group_concat_max_len = 4294967295)") == 1
        main = sql.split("\n)\n", 1)[1] if cte else sql
        assert main.startswith("SELECT /*+ SET_VAR(group_concat_max_len = 4294967295) */ ")

    def test_mysql_statement_without_group_concat_has_no_hint(self) -> None:
        sql = self._mysql_statement(
            cte=True, column=FunctionCall(name="SUM", args=[ColumnRef(name="price")])
        )
        assert "SET_VAR" not in sql


class TestTableRefWithoutDatabase:
    """``database`` is optional in OBML, and an omitted one must be dropped.

    Quoting it anyway produced ``""."schema"."table"``, which Snowflake
    rejects with ``Database '""' does not exist`` and BigQuery/Databricks
    with the backquoted equivalent. Dropping it lets the reference resolve
    against the connection's current database, which is what lets one model
    serve several deployments of the same schema.
    """

    @pytest.mark.parametrize(
        "name",
        [
            "bigquery",
            "clickhouse",
            "databricks",
            "dremio",
            "duckdb",
            "mysql",
            "postgres",
            "snowflake",
        ],
    )
    def test_empty_database_is_omitted(self, name: str) -> None:
        ref = DialectRegistry.get(name).format_table_ref("", "orionbelt_1", "sales")
        assert "orionbelt_1" in ref and "sales" in ref
        # No empty quoted component of any quoting style.
        for empty in ('""', "``", "[]"):
            assert empty not in ref, f"{name}: {ref}"

    @pytest.mark.parametrize("name", ["bigquery", "databricks", "snowflake"])
    def test_three_part_ref_is_unchanged_when_database_is_set(self, name: str) -> None:
        dialect = DialectRegistry.get(name)
        ref = dialect.format_table_ref("proj", "ds", "tbl")
        assert ref.count(".") == 2
        for part in ("proj", "ds", "tbl"):
            assert part in ref

    @pytest.mark.parametrize("name", ["bigquery", "databricks", "snowflake"])
    def test_database_without_schema_is_refused(self, name: str) -> None:
        """``proj.tbl`` would be read as ``schema.table``, not ``database.table``.

        The resolver defaults both fields to ``""``, so a model declaring
        ``database: PROD`` and no ``schema`` is legal OBML. Dropping the empty
        middle would silently point the query at a different namespace, and
        there is no portable three-part form with an empty middle, so this is
        refused rather than guessed.
        """
        with pytest.raises(AmbiguousTableReferenceError) as excinfo:
            DialectRegistry.get(name).format_table_ref("proj", "", "tbl")
        assert "proj" in str(excinfo.value)
        assert "schema" in str(excinfo.value)

    @pytest.mark.parametrize("name", ["clickhouse", "duckdb", "mysql", "postgres"])
    def test_two_part_dialects_collapse_an_empty_schema(self, name: str) -> None:
        """``database`` is not part of the name here, so this is not ambiguous."""
        ref = DialectRegistry.get(name).format_table_ref("proj", "", "tbl")
        assert "tbl" in ref
        assert "proj" not in ref
        for empty in ('""', "``"):
            assert empty not in ref

    def test_dremio_treats_it_as_a_two_level_path(self) -> None:
        """Dremio paths have no fixed arity, so the pair names what it says."""
        ref = DialectRegistry.get("dremio").format_table_ref("space", "", "tbl")
        assert ref == '"space"."tbl"'
