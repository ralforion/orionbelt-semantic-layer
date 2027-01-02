# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The SQL Server dialect: the SQL it writes where SQL Server differs.

Each rule here was measured on SQL Server 2022, with the error or the wrong
value the other engines' SQL gives there.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from orionbelt.ast.nodes import (
    AliasedExpr,
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    From,
    FunctionCall,
    InTimeZone,
    Literal,
    OrderByItem,
    Select,
    Unnest,
)
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.base import (
    IncompatibleListaggOrdersError,
    UnsupportedAggregationError,
    UnsupportedArgumentError,
    UnsupportedFunctionError,
    UnsupportedGroupingError,
    UnsupportedTimeZoneError,
)
from orionbelt.dialect.mssql import MSSQLDialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser import ReferenceResolver, TrackedLoader

MSSQL = MSSQLDialect()
A = ColumnRef(name="a")
B = ColumnRef(name="b")
BIN = "COLLATE Latin1_General_100_BIN2"


def _compile(query: dict[str, Any], model: SemanticModel) -> str:
    return CompilationPipeline().compile(QueryObject.model_validate(query), model, "mssql").sql


def _function(formula: str) -> str:
    """*formula* rendered, over columns written ``{[S].[X]}``."""
    sql = MSSQL.compile_expr(parse_expression(tokenize_metric_formula(formula)))
    return sql.replace("[S]].[", "[S].[")


def _select(*columns: Expr, **parts: Any) -> str:
    named = [AliasedExpr(expr=column, alias=f"c{i}") for i, column in enumerate(columns)]
    return MSSQL.compile(Select(columns=named, from_=From(source="[t]"), **parts))


def _tuples(args: list[Expr], kinds: list[str | None], *, distinct: bool = True) -> str:
    call = FunctionCall(name="COUNT", args=args, distinct=distinct, argument_types=kinds)
    return MSSQL.compile_expr(call)


def test_registered() -> None:
    assert isinstance(DialectRegistry.get("mssql"), MSSQLDialect)


class TestNamesAndText:
    def test_brackets_quote_a_name(self) -> None:
        """They hold whatever ``QUOTED_IDENTIFIER`` is; ``sqlcmd`` turns it off."""
        assert MSSQL.quote_identifier("Order]s") == "[Order]]s]"

    @pytest.mark.parametrize(("text", "sql"), [("it's", "'it''s'"), ("日本", "N'日本'")])
    def test_only_text_past_ascii_is_a_national_literal(self, text: str, sql: str) -> None:
        """``'日'`` is ``'?'``, and ``N''`` against a ``varchar`` column reads no index."""
        assert MSSQL.quote_string_literal(text) == sql

    def test_a_pattern_matches_case_and_a_bracket_is_a_character(self) -> None:
        """The server's collation ignores case, and ``[`` opens a set in ``LIKE``."""
        sql = MSSQL.compile_like_match(A, "a[%", negated=False)
        assert sql == f"[a] LIKE N'a\\[%' {BIN} ESCAPE '\\'"


class TestRowsAndOrder:
    def test_a_limit_is_top(self) -> None:
        assert _select(A, limit=5) == "SELECT TOP (5) [a] AS [c0]\nFROM [t]"

    def test_an_offset_needs_an_order(self) -> None:
        sql = _select(A, limit=5, offset=2)
        assert sql.endswith("ORDER BY (SELECT NULL)\nOFFSET 2 ROWS\nFETCH NEXT 5 ROWS ONLY")

    def test_no_rows_past_an_offset(self) -> None:
        """``FETCH NEXT 0 ROWS`` is refused (error 10744)."""
        assert _select(A, limit=0, offset=2).startswith("SELECT TOP (0)")

    @pytest.mark.parametrize(
        ("desc", "nulls_last", "null_key"),
        [
            (False, False, None),
            (False, True, "CASE WHEN [a] IS NULL THEN 1 ELSE 0 END"),
            (True, False, "CASE WHEN [a] IS NULL THEN 0 ELSE 1 END"),
            (True, True, None),
        ],
    )
    def test_nulls_are_placed_by_a_key(
        self, desc: bool, nulls_last: bool, null_key: str | None
    ) -> None:
        """There is no ``NULLS LAST``; an expression cannot read an output name."""
        item = OrderByItem(expr=ColumnRef(name="c0"), desc=desc, nulls_last=nulls_last)
        key = f"[c0] {'DESC' if desc else 'ASC'}"
        if null_key:
            key = f"{null_key}, [a] {'DESC' if desc else 'ASC'}"
        assert _select(A, order_by=[item]).endswith(f"ORDER BY {key}")

    def test_a_key_is_named_once(self) -> None:
        """A second is refused (error 169)."""
        item = OrderByItem(expr=ColumnRef(name="c0"))
        assert _select(A, order_by=[item, item]).endswith("ORDER BY [c0] ASC")

    def test_distinct_rows_are_sorted_outside(self) -> None:
        item = OrderByItem(expr=ColumnRef(name="c0"), nulls_last=True)
        sql = _select(A, distinct=True, order_by=[item])
        assert "FROM (\nSELECT DISTINCT [a] AS [c0]\nFROM [t]\n) AS " in sql
        assert sql.endswith("ORDER BY CASE WHEN [c0] IS NULL THEN 1 ELSE 0 END, [c0] ASC")

    def test_a_nested_query_has_no_order(self) -> None:
        """It is refused there without a limit (error 1033)."""
        inner = Select(
            columns=[AliasedExpr(expr=A, alias="a")],
            from_=From(source="[t]"),
            order_by=[OrderByItem(expr=A)],
        )
        sql = MSSQL.compile(Select(columns=[A], from_=From(source=inner, alias="q")))
        assert "ORDER BY" not in sql

    def test_groups_are_named_by_expression_and_not_by_a_constant(self) -> None:
        sql = _select(A, Literal(value=1), group_by=[A, Literal(value=1)])
        assert sql.endswith("GROUP BY [a]")

    def test_grouped_by_constants_alone_no_rows_make_no_group(self) -> None:
        sql = _select(Literal(value=1), group_by=[Literal(value=1)])
        assert sql.endswith("HAVING COUNT_BIG(*) > 0")

    def test_a_cube_has_at_most_twelve_keys(self) -> None:
        keys: list[Expr] = [ColumnRef(name=f"k{i}") for i in range(13)]
        assert "CUBE" in _select(A, group_by=keys[:12], grouping="cube").upper()
        with pytest.raises(UnsupportedGroupingError, match="12"):
            _select(A, group_by=keys, grouping="cube")


class TestConditions:
    def test_a_condition_as_a_value_is_1_or_0(self) -> None:
        """There is no boolean value; the rewrite is
        :attr:`Dialect.has_boolean_values`'s."""
        condition = BinaryOp(left=A, op="=", right=B)
        assert "THEN 1 WHEN NOT" in MSSQL.compile_expr(condition)
        assert _select(A, where=condition).endswith("WHERE [a] = [b]")

    def test_a_day_is_compared_as_a_date(self) -> None:
        day = ColumnRef(name="d", abstract_type="date")
        low, high = Literal.string("2024-01-01"), Literal.string("2024-01-31")
        sql = MSSQL.compile_condition(Between(expr=day, low=low, high=high))
        assert sql.count("AS DATE)") == 2, sql


class TestAggregates:
    @pytest.mark.parametrize(
        ("name", "kind", "sql"),
        [
            ("COUNT", "int", "COUNT_BIG([a])"),
            ("ANY_VALUE", "string", "MAX([a])"),
            ("AVG", "int", "AVG([a] + 0.0)"),
            ("AVG", "float", "AVG([a])"),
            ("SUM", "boolean", "SUM(CAST([a] AS INT))"),
        ],
    )
    def test_an_aggregate(self, name: str, kind: str, sql: str) -> None:
        """``COUNT`` stops at 2^31, ``AVG`` of an integer is one, a ``BIT`` has no sum."""
        call = FunctionCall(name=name, args=[ColumnRef(name="a", abstract_type=kind)])
        assert MSSQL.compile_expr(call) == sql

    @pytest.mark.parametrize("name", ["MAX", "MIN", "SUM", "ANY_VALUE"])
    def test_a_bit_in_a_measures_filter_is_an_integer(self, name: str) -> None:
        """The filter wraps the column in a ``CASE``: a ``BIT`` still (error 8117)."""
        flag = ColumnRef(name="flag", abstract_type="boolean")
        case = CaseExpr(when_clauses=[(BinaryOp(left=A, op="=", right=B), flag)])
        sql = MSSQL.compile_expr(FunctionCall(name=name, args=[case]))
        assert sql.endswith("THEN [flag] END AS INT))"), sql

    def test_a_case_of_a_bit_and_a_number_is_no_bit(self) -> None:
        flag = ColumnRef(name="flag", abstract_type="boolean")
        price = ColumnRef(name="price", abstract_type="decimal")
        case = CaseExpr(when_clauses=[(BinaryOp(left=A, op="=", right=B), flag)], else_clause=price)
        assert "AS INT" not in MSSQL.compile_expr(FunctionCall(name="MAX", args=[case]))

    @pytest.mark.parametrize(
        ("first", "second", "given"),
        [("a", "a", True), ("a", "a,b", True), ("a", "", True), ("a", "b", False)],
    )
    def test_the_orders_of_two_lists(self, first: str, second: str, given: bool) -> None:
        """One ``SELECT`` sorts its rows once (error 8711)."""

        def listagg(keys: str) -> FunctionCall:
            order = [OrderByItem(expr=ColumnRef(name=k)) for k in keys.split(",") if k]
            return FunctionCall(name="LISTAGG", args=[A], order_by=order)

        if given:
            assert _select(listagg(first), listagg(second)).count("STRING_AGG") == 2
        else:
            with pytest.raises(IncompatibleListaggOrdersError, match="same order"):
                _select(listagg(first), listagg(second))

    def test_a_tuple_is_compared_as_its_fields_are(self) -> None:
        """Under the columns' collation, and without the spaces at a field's end.
        The checksum is of the column's own type: one ``NVARCHAR`` in the tuple
        compares a ``VARCHAR`` beside it by other rules."""
        sql = _tuples([ColumnRef(name="name"), B], ["string", None])
        texts = [f"CONCAT([{c}], CAST('' AS VARCHAR(MAX)))" for c in ("name", "b")]
        fields = [f"CONCAT(CHECKSUM({t}), ':', REPLACE(RTRIM({t}), '|', '|1'))" for t in texts]
        assert f"THEN {fields[0]} + '|0' + {fields[1]} END" in sql
        assert "DATALENGTH" not in sql and "COLLATE" not in sql

    @pytest.mark.parametrize("distinct", [True, False])
    def test_a_count_of_several_columns_is_no_int(self, distinct: bool) -> None:
        """``COUNT`` overflows past 2,147,483,647, whatever its result is cast to."""
        assert _tuples([A, B], [None, None], distinct=distinct).startswith("COUNT_BIG(")

    def test_a_tuple_has_no_most_columns(self) -> None:
        """``CONCAT`` takes 254 arguments (error 189), and one of text fields took
        four for each."""
        sql = _tuples([A] * 100, ["string"] * 100)
        assert sql.count("'|0'") == 99
        assert max(call.count(",") for call in sql.split(" + '|0' + ")[1:-1]) < 20

    @pytest.mark.parametrize("kind", ["float", "decimal", "int"])
    @pytest.mark.parametrize("columns", [1, 2])
    def test_a_counted_number_keeps_its_type_beside_another_fact(
        self, kind: str, columns: int
    ) -> None:
        """A union with a NULL of the declared type rounded it: 1.000000000001 and
        1.000000000002 were one value."""
        yaml = f"""
version: 1.0
dataObjects:
  F:
    code: f
    columns:
      X: {{code: x, abstractType: {kind}}}
      Y: {{code: y, abstractType: {kind}}}
  G: {{code: g, columns: {{N: {{code: n, abstractType: int}}}}}}
measures:
  Values:
    columns: [{", ".join(f"{{dataObject: F, column: {c}}}" for c in "XY"[:columns])}]
    aggregation: count_distinct
    resultType: int
  Other: {{columns: [{{dataObject: G, column: N}}], aggregation: sum, resultType: int}}
"""
        raw, source_map = TrackedLoader().load_string(yaml)
        model, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        sql = _compile({"select": {"measures": ["Values", "Other"]}}, model)
        assert len(re.findall(r" NULL AS \[Values", sql)) == columns
        assert "SELECT [F].[x] AS [Values" in sql

    @pytest.mark.parametrize("filtered", [False, True])
    @pytest.mark.parametrize(
        ("kind", "aggregation", "result", "sql"),
        [
            ("boolean", "min", "boolean", "MIN(CAST({x} AS INT))"),
            ("boolean", "max", "float", "MAX(CAST({x} AS INT))"),
            ("boolean", "any_value", "boolean", "MAX(CAST({x} AS INT))"),
            ("boolean", "stddev", "float", "STDEV(CAST({x} AS INT))"),
            ("float", "listagg", "string", "ELSE {x} END, 3)"),
            ("date", "listagg", "string", "CONVERT(NVARCHAR(MAX), {x}, 121)"),
        ],
    )
    def test_an_aggregate_beside_another_fact_knows_its_type(
        self, kind: str, aggregation: str, result: str, sql: str, filtered: bool
    ) -> None:
        """It reads the column of a union there. Without its type a ``BIT`` was
        refused (error 8117), and a float was written with six digits."""
        where = (
            "{column: {dataObject: F, column: K}, operator: equals, "
            "values: [{dataType: int, valueInt: 1}]}"
        )
        yaml = f"""
version: 1.0
dataObjects:
  F:
    code: f
    columns:
      X: {{code: x, abstractType: {kind}}}
      K: {{code: k, abstractType: int}}
  G: {{code: g, columns: {{N: {{code: n, abstractType: int}}}}}}
measures:
  Value:
    columns: [{{dataObject: F, column: X}}]
    aggregation: {aggregation}
    resultType: {result}
    filters: [{where if filtered else ""}]
  Other: {{columns: [{{dataObject: G, column: N}}], aggregation: sum, resultType: int}}
"""
        raw, source_map = TrackedLoader().load_string(yaml)
        model, resolution = ReferenceResolver().resolve(raw, source_map)
        assert resolution.valid, resolution.errors
        compiled = _compile({"select": {"measures": ["Value", "Other"]}}, model)
        assert sql.format(x="[composite_01].[Value]") in compiled

    @pytest.mark.parametrize("aggregation", ["sum", "avg", "max", "stddev"])
    def test_a_boolean_made_a_number_stays_one_beside_another_fact(self, aggregation: str) -> None:
        """The union made it a ``BIT`` again, which no aggregate takes."""
        yaml = f"""
version: 1.0
dataObjects:
  F: {{code: f, columns: {{X: {{code: x, abstractType: boolean}}}}}}
  G: {{code: g, columns: {{N: {{code: n, abstractType: int}}}}}}
measures:
  Value:
    columns: [{{dataObject: F, column: X}}]
    aggregation: {aggregation}
    resultType: float
    dataType: "decimal(18, 2)"
  Other: {{columns: [{{dataObject: G, column: N}}], aggregation: sum, resultType: int}}
"""
        raw, source_map = TrackedLoader().load_string(yaml)
        model, resolution = ReferenceResolver().resolve(raw, source_map)
        assert resolution.valid, resolution.errors
        compiled = _compile({"select": {"measures": ["Value", "Other"]}}, model)
        assert "SELECT CAST([F].[x] AS INT) AS [Value]" in compiled
        assert "BIT" not in compiled

    @pytest.mark.parametrize(
        "spelling", ['expression: "{[F].[X]}"', "columns: [{dataObject: F, column: X}]"]
    )
    def test_a_list_of_an_expression_beside_another_fact(self, spelling: str) -> None:
        """A float is written with every digit, in either spelling."""
        yaml = f"""
version: 1.0
dataObjects:
  F: {{code: f, columns: {{X: {{code: x, abstractType: float}}}}}}
  G: {{code: g, columns: {{N: {{code: n, abstractType: int}}}}}}
measures:
  Value: {{{spelling}, aggregation: listagg, resultType: string}}
  Other: {{columns: [{{dataObject: G, column: N}}], aggregation: sum, resultType: int}}
"""
        raw, source_map = TrackedLoader().load_string(yaml)
        model, resolution = ReferenceResolver().resolve(raw, source_map)
        assert resolution.valid, resolution.errors
        compiled = _compile({"select": {"measures": ["Value", "Other"]}}, model)
        legs, _, outer = compiled.partition("\n)\nSELECT")
        assert "3)" not in legs and "3)" in outer

    def test_a_null_text_widens_no_column(self) -> None:
        """In a union, ``NVARCHAR`` would make a ``VARCHAR`` column one."""
        null = Cast(expr=Literal.null(), type_name="string")
        assert MSSQL.compile_expr(null) == "CAST(NULL AS VARCHAR(MAX))"
        assert MSSQL.compile_expr(Cast(expr=A, type_name="string")) == "CAST([a] AS NVARCHAR(MAX))"

    @pytest.mark.parametrize(
        ("kind", "text"),
        [
            ("timestamp_tz", "CONVERT(VARCHAR(MAX), SWITCHOFFSET({x}, 0), 121)"),
            ("timestamp", "CONVERT(VARCHAR(MAX), {x}, 121)"),
            *(
                (
                    kind,
                    "CASE WHEN {x} = 0 THEN '0' ELSE CONCAT(CONVERT(VARCHAR(MAX), {x}, 2), ' ', "
                    "CONVERT(VARCHAR(MAX), {x}, 3)) END",
                )
                for kind in ("float", "decimal", "int", "boolean")
            ),
        ],
    )
    @pytest.mark.parametrize("computed", [False, True])
    def test_a_field_is_written_by_its_declared_type(
        self, kind: str, text: str, computed: bool
    ) -> None:
        """Its SQL does not show it. The text SQL Server writes by itself keeps six
        digits of a float: 1234567 and 1234568 were one value."""
        value: Expr = ColumnRef(name="x")
        if computed:
            value = FunctionCall(name="own", args=[value])
        x = "own([x])" if computed else "[x]"
        assert text.format(x=x) in _tuples([value, B], [kind, None])

    @pytest.mark.parametrize("name", ["median", "mode", "first", "last", "corr"])
    def test_what_it_has_no_aggregate_for_is_refused(self, name: str) -> None:
        with pytest.raises(UnsupportedAggregationError, match="mssql"):
            MSSQL.compile_expr(FunctionCall(name=name.upper(), args=[A]))


class TestNumbers:
    def test_a_quotient_is_a_float(self) -> None:
        """A decimal one is cut at six places, an integer one at none."""
        assert _function("{[S].[N]} / 2") == "CAST([S].[N] AS FLOAT) / 2"

    def test_a_null_divisor_has_a_type(self) -> None:
        """``NULLIF(NULL, 0)`` is refused (error 4151)."""
        assert _function("{[S].[N]} / NULL").endswith("/ CAST(NULL AS FLOAT)")

    def test_a_rounded_decimal_has_room_for_a_digit(self) -> None:
        """9.5 as ``DECIMAL(2, 1)`` rounds to 10.0, which that type cannot hold."""
        assert _function("round({[S].[N]}, 1)") == "ROUND([S].[N] + 0.0, 1)"

    @pytest.mark.parametrize("formula", ["coalesce(NULL, NULL)", "nullif(NULL, 1)"])
    def test_a_null_of_no_type(self, formula: str) -> None:
        assert _function(formula) == "(NULL)"

    def test_a_case_of_nulls(self) -> None:
        """It is refused (error 8133)."""
        null = Literal(value=None)
        case = CaseExpr(when_clauses=[(BinaryOp(left=A, op="=", right=B), null)], else_clause=null)
        assert MSSQL.compile_expr(case) == "NULL"


class TestText:
    @pytest.mark.parametrize("call", ["floor({x})", "ceil({x})", "trunc({x}, 8)", "{x}"])
    def test_a_float_is_written_with_every_digit(self, call: str) -> None:
        """Six digits by itself. The exact style refuses ``-0``."""
        value = parse_expression(tokenize_metric_formula(call.format(x="{[S].[X]}")))
        column = ColumnRef(name="x", abstract_type="float")
        value = map_nodes(value, lambda e: column if isinstance(e, ColumnRef) else None)
        sql = MSSQL.compile_expr(FunctionCall(name="concat", args=[value, Literal.string("m")]))
        guarded = r"CASE WHEN (.*) = 0 THEN CAST\(0 AS BIT\) ELSE \1 END"
        assert re.search(rf"CONVERT\(NVARCHAR\(MAX\), {guarded}, 3\)", sql)
        assert "0E0" not in sql  # a DECIMAL declared a float would become one

    @pytest.mark.parametrize(
        ("formula", "sql"),
        [
            # LEN leaves trailing spaces out.
            ("length({[S].[T]})", "(LEN(CAST([S].[T] AS NVARCHAR(MAX)) + 'x') - 1)"),
            # SUBSTRING takes three arguments.
            ("substring({[S].[T]}, 2)", "SUBSTRING([S].[T], 2, 2147483647)"),
            ("position('a', {[S].[T]})", f"CHARINDEX(N'a' {BIN}, [S].[T])"),
        ],
    )
    def test_a_text_function(self, formula: str, sql: str) -> None:
        assert _function(formula) == sql

    def test_replace_matches_case_and_keeps_the_collation(self) -> None:
        sql = _function("replace({[S].[T]}, 'a', 'b')")
        assert BIN in sql and sql.endswith("COLLATE DATABASE_DEFAULT)"), sql

    def test_a_long_concatenation_is_not_cut(self) -> None:
        """Without a ``MAX`` argument the result ends at 4,000 characters."""
        sql = _function("concat('x', {[S].[T]}, {[S].[U]})")
        assert "CONCAT('x', CAST([S].[T] AS NVARCHAR(MAX)), [S].[U])" in sql

    @pytest.mark.parametrize(("formula", "side"), [("starts_with", "LEFT"), ("ends_with", "RIGHT")])
    def test_a_long_text_looked_for_is_compared_whole(self, formula: str, side: str) -> None:
        """``CHARINDEX`` takes 4,000 characters: a written text of as many."""
        condition = parse_expression(
            tokenize_metric_formula(f"{formula}({{[S].[T]}}, {{[S].[U]}})")
        )
        sql = MSSQL.compile_condition(condition)
        assert sql.startswith(f"({side}(") and "NVARCHAR(4000)" not in sql, sql
        for length, by_position in ((4000, True), (4001, False)):
            call = FunctionCall(name=formula, args=[A, Literal.string("a" * length)])
            assert ("CHARINDEX" in MSSQL.compile_condition(call)) == by_position

    def test_a_field_is_found_by_position(self) -> None:
        """A marker put in the text would be taken for one the text has, and
        ``JSON_VALUE`` returns no field of more than 4,000 characters."""
        sql = _function("split_part({[S].[T]}, '--', 3)")
        assert sql.startswith("(SUBSTRING(CAST([S].[T] AS NVARCHAR(MAX))"), sql
        assert "REPLICATE(CAST(N'--' AS NVARCHAR(MAX)), 3)" in sql
        assert "NCHAR" not in sql and "JSON" not in sql

    def test_the_added_delimiters_stand_apart(self) -> None:
        assert "+ N'!' + REPLICATE" in _function("split_part({[S].[T]}, '--', 1)")
        assert "+ N'\"' + REPLICATE" in _function("split_part({[S].[T]}, '!', 1)")

    @pytest.mark.parametrize("args", ["{[S].[U]}, 1", "',', {[S].[N]}"])
    def test_a_computed_delimiter_or_field_is_refused(self, args: str) -> None:
        with pytest.raises(UnsupportedArgumentError, match="written out"):
            _function(f"split_part({{[S].[T]}}, {args})")

    def test_a_position_of_a_long_text_is_refused(self) -> None:
        assert "CHARINDEX" in _function(f"position('{'a' * 4000}', {{[S].[T]}})")
        with pytest.raises(UnsupportedArgumentError, match="4000 characters"):
            _function(f"position('{'a' * 4001}', {{[S].[T]}})")

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            ("a\\\nb", "a\\\\\n\nb"),
            ("a\\\r\nb", "a\\\\\r\n\r\nb"),
            ("a\\\rb", "a\\\\\rb"),
            ("a\\\r\r\nb", "a\\\\\r\r\nb"),
            ("a\\\\\rb", "a\\\\\\\rb"),
            ("a\\b\n\r", "a\\b\n\r"),
        ],
    )
    def test_a_backslash_before_a_line_break_is_kept(self, value: str, written: str) -> None:
        """It continues the string on the next line. Before ``\\n`` and ``\\r\\n``
        the server drops both, and before ``\\r`` alone the backslash."""
        assert MSSQL.quote_string_literal(value) == f"'{written}'"

    def test_the_last_field(self) -> None:
        assert len(_function("split_part({[S].[T]}, ',', 100)")) < 100_000
        with pytest.raises(UnsupportedArgumentError, match="first 100 fields"):
            _function("split_part({[S].[T]}, ',', 101)")

    @pytest.mark.parametrize(
        ("call", "most"),
        [("split_part({}, ',', 2)", 3), ("lpad({}, 9, '*')", 5), ("split_part({}, ',', 90)", 1)],
    )
    def test_nested_functions_have_a_size(self, call: str, most: int) -> None:
        """Each writes its argument several times, so in each other they multiply."""

        def nested(depth: int) -> str:
            formula = "{[S].[T]}"
            for _ in range(depth):
                formula = call.replace("{}", formula)
            return _function(formula)

        assert len(nested(most)) <= 100_000
        for depth in (most + 1, most + 20):
            with pytest.raises(UnsupportedArgumentError, match="100,000 characters"):
                nested(depth)

    def test_regex_is_refused(self) -> None:
        with pytest.raises(UnsupportedFunctionError, match="regex"):
            MSSQL.compile_regex_match(A, "^a", negated=False)


class TestDates:
    @pytest.mark.parametrize(
        ("formula", "sql"),
        [
            ("date_trunc('month', {[S].[D]})", "DATETRUNC(month, [S].[D])"),
            # A week of DATETRUNC(week) follows the session's DATEFIRST.
            ("date_trunc('week', {[S].[D]})", "DATETRUNC(iso_week, [S].[D])"),
            ("date_add('day', 2, {[S].[D]})", "DATEADD(day, 2, [S].[D])"),
            ("date_diff('day', {[S].[D]}, {[S].[E]})", "DATEDIFF_BIG(day, [S].[D], [S].[E])"),
            ("last_day({[S].[D]})", "EOMONTH([S].[D])"),
        ],
    )
    def test_a_date_function(self, formula: str, sql: str) -> None:
        assert _function(formula) == sql

    def test_the_spine_of_a_range_the_wrong_way_round_is_empty(self) -> None:
        """``DATEDIFF`` counts boundaries: March 1st to February 1st is no quarter,
        so the series alone still gave one row."""
        sql = MSSQL.render_date_spine_cte_sql("[lo]", "[hi]", "quarter", -1, "quarter")
        assert (
            "TOP (CASE WHEN [lo] <= [hi] THEN DATEDIFF(quarter, [lo], [hi]) + 1 ELSE 0 END)" in sql
        )

    def test_the_spine_is_cut_from_a_fixed_series(self) -> None:
        """Of ``GENERATE_SERIES(0, DATEDIFF(...))`` compatibility level 170 expects
        one row: a period over period of ten years by day then never ended."""
        sql = MSSQL.render_date_spine_cte_sql("[lo]", "[hi]", "week", -1, "week")
        assert "THEN DATEDIFF(day, [lo], [hi]) / 7 + 1 ELSE" in sql
        assert "GENERATE_SERIES(0, 2147483646, 1)\n      ORDER BY value" in sql

    def test_a_zone_has_its_windows_name(self) -> None:
        """``AT TIME ZONE 'Europe/Berlin'`` is refused (error 9820)."""
        clock = InTimeZone(
            expr=ColumnRef(name="ts", abstract_type="timestamp"),
            zone="Europe/Berlin",
            from_zone="UTC",
        )
        sql = MSSQL.compile_expr(clock)
        assert "'W. Europe Standard Time'" in sql and "Berlin" not in sql

    def test_a_zone_without_one_is_refused(self) -> None:
        with pytest.raises(UnsupportedTimeZoneError, match="Antarctica/Troll"):
            MSSQL._quote_zone("Antarctica/Troll")


def test_an_array_column_is_json() -> None:
    node = Unnest(
        parent_alias="C",
        column="Labels",
        alias="L",
        columns=(("Key", "NVARCHAR(64)"),),
        outer=True,
    )
    sql = MSSQL.render_unnest(node)
    assert sql.startswith("OUTER APPLY") and "OPENJSON(" in sql, sql


def test_a_compiled_query(sales_model: SemanticModel) -> None:
    sql = _compile(
        {
            "select": {"dimensions": ["Customer Country"], "measures": ["Revenue"]},
            "orderBy": [{"field": "Revenue", "direction": "desc"}],
            "limit": 10,
        },
        sales_model,
    )
    assert sql.startswith("SELECT TOP (10) [Customers].[COUNTRY] AS [Customer Country]")
    assert "[PUBLIC].[ORDERS] AS [Orders]" in sql
    assert "GROUP BY [Customers].[COUNTRY]" in sql
    assert '"' not in sql and "LIMIT" not in sql


def test_a_join_key_is_the_same_for_texts_the_column_calls_equal() -> None:
    """Two legs of a federated query are joined in DuckDB, by bytes. ``=`` ignores
    spaces at the end, and case where the collation does. Run on SQL Server over
    every character of eight collations."""
    dialect = DialectRegistry.get("mssql")
    key = dialect.match_key(ColumnRef(name="k"), "string")

    assert key is not None
    assert dialect.compile_expr(key) == (
        "CASE WHEN LOWER(RTRIM([k])) = UPPER(RTRIM([k])) THEN UPPER(RTRIM([k])) ELSE RTRIM([k]) END"
    )
    assert dialect.match_key(ColumnRef(name="k"), "int") is None
