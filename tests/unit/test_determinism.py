# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for cache.determinism — non-deterministic SQL detection.

The cache hashes on compiled SQL; same SQL must mean same result. SQL
that reads the clock, RNG, or samples violates that invariant. These
tests pin down the detector's recognition and false-positive resistance.
"""

from __future__ import annotations

import json

import pytest

from orionbelt.cache import is_nondeterministic_sql
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser import ReferenceResolver, TrackedLoader
from orionbelt.service.query_execution import is_nondeterministic

ORACLE = DialectRegistry.get("oracle")
DIALECTS = sorted(DialectRegistry.available())
LAST_WEEK = {"unit": "day", "count": 7, "direction": "past"}


class TestRandomFunctions:
    @pytest.mark.parametrize(
        "fn",
        [
            "RAND",
            "RANDOM",
            "UUID",
            "UUID_STRING",
            "NEWID",
            "GEN_RANDOM_UUID",
            "GENERATEUUIDV4",
            "RANDOMBYTES",
            "RANDOM_BYTES",
        ],
    )
    def test_random_function_detected(self, fn: str) -> None:
        nondet, name = is_nondeterministic(f"SELECT {fn}() FROM t", "postgres")
        assert nondet
        assert name == fn


class TestClockFunctions:
    @pytest.mark.parametrize(
        "fn",
        [
            "NOW",
            "GETDATE",
            "GETUTCDATE",
            "SYSTIMESTAMP",
            "UNIX_TIMESTAMP",
            "CURDATE",
            "CURTIME",
            "UTC_DATE",
            "UTC_TIME",
            "UTC_TIMESTAMP",
        ],
    )
    def test_clock_function_call_detected(self, fn: str) -> None:
        nondet, name = is_nondeterministic(f"SELECT {fn}() FROM t", "postgres")
        assert nondet
        assert name == fn

    @pytest.mark.parametrize(
        "kw",
        [
            "CURRENT_DATE",
            "CURRENT_TIMESTAMP",
            "CURRENT_TIME",
            "LOCALTIME",
            "LOCALTIMESTAMP",
            "SYSDATE",
            "SYSTIMESTAMP",
        ],
    )
    def test_bare_clock_keyword_detected(self, kw: str) -> None:
        nondet, name = is_nondeterministic(f"SELECT {kw} FROM t", "postgres")
        assert nondet
        assert name == kw

    def test_current_date_in_where_clause_detected(self) -> None:
        """The canonical trap: rolling window with CURRENT_DATE in WHERE."""
        sql = "SELECT SUM(amount) FROM sales WHERE date >= CURRENT_DATE - INTERVAL '7 days'"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert nondet
        assert name == "CURRENT_DATE"

    def test_current_date_with_parens_detected(self) -> None:
        """Some dialects allow CURRENT_DATE()."""
        nondet, name = is_nondeterministic("SELECT CURRENT_DATE()", "postgres")
        assert nondet
        assert name == "CURRENT_DATE"


class TestSamplingClauses:
    def test_tablesample_detected(self) -> None:
        sql = "SELECT * FROM sales TABLESAMPLE BERNOULLI(10)"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert nondet
        assert name == "TABLESAMPLE"


class TestOracle:
    """Oracle reads its clock and draws random numbers without parentheses."""

    @pytest.mark.parametrize(
        ("clock_sql", "clock"),
        [
            (ORACLE.current_date_sql(), "SYSDATE"),
            (ORACLE._render_today_in_zone("Europe/Berlin"), "SYSTIMESTAMP"),
            (ORACLE._render_now_in_zone("Europe/Berlin"), "SYSTIMESTAMP"),
        ],
        ids=["today", "today in a zone", "now in a zone"],
    )
    def test_a_clock_read_is_never_cached(self, clock_sql: str, clock: str) -> None:
        """In a model's queryTimezone, today is ``SYSTIMESTAMP`` read in the
        zone: cached as deterministic, yesterday's rows came back today."""
        assert is_nondeterministic(f"SELECT 1 FROM t WHERE d >= {clock_sql}", "postgres") == (
            True,
            clock,
        )

    def test_a_random_sample_is_never_cached(self) -> None:
        draw = ORACLE.random_fraction_sql()
        sql = f'SELECT "x" FROM t WHERE {draw} < 0.01'
        assert is_nondeterministic(sql, "postgres") == (True, "DBMS_RANDOM")

    def test_a_name_like_the_package_is_not_a_draw(self) -> None:
        sql = 'SELECT "DBMS_RANDOM"."VALUE", \'DBMS_RANDOM.VALUE\' FROM t'
        assert is_nondeterministic(sql, "postgres") == (False, None)


class TestCaseInsensitive:
    def test_lowercase_rand(self) -> None:
        nondet, name = is_nondeterministic("SELECT rand() FROM t", "postgres")
        assert nondet
        assert name == "RAND"

    def test_mixed_case_now(self) -> None:
        nondet, name = is_nondeterministic("SELECT NoW() FROM t", "postgres")
        assert nondet
        assert name == "NOW"

    def test_mixed_case_bare_keyword(self) -> None:
        nondet, name = is_nondeterministic("SELECT cUrReNt_DaTe FROM t", "postgres")
        assert nondet
        assert name == "CURRENT_DATE"


class TestFalsePositives:
    def test_aggregate_functions_pass(self) -> None:
        sql = "SELECT SUM(amount), AVG(price), COUNT(*), MIN(x), MAX(y) FROM sales"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet
        assert name is None

    def test_string_literal_containing_rand(self) -> None:
        """A string literal 'RAND()' must not trigger."""
        sql = "SELECT 'RAND()' AS label, SUM(x) FROM t"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_string_literal_containing_current_date(self) -> None:
        sql = "SELECT 'as of CURRENT_DATE' AS note FROM t"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_quoted_identifier_named_now(self) -> None:
        """A column quoted as "NOW" must not match the NOW() pattern."""
        sql = 'SELECT "NOW" FROM t'
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_quoted_identifier_named_rand(self) -> None:
        sql = 'SELECT "RAND", SUM(x) FROM t'
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_doubled_quote_escape_in_string(self) -> None:
        """SQL string escape: 'it''s RAND' has 'RAND' inside a string."""
        sql = "SELECT 'it''s RAND()' AS msg FROM t"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_column_name_today_is_safe(self) -> None:
        """``today`` as a column reference (no parens, no keyword conflict).

        ``TODAY`` is in the blocklist as a function form. Bare ``today`` (no
        parens) does NOT match the bare-keyword regex (which only lists
        SQL-standard reserved keywords), so it correctly passes.
        """
        sql = "SELECT today FROM date_dim"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet

    def test_function_named_random_value_passes_when_not_in_list(self) -> None:
        """A function not in the blocklist must pass even if names sound random."""
        sql = "SELECT pseudo_random_seed() FROM t"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet


class TestEdgeCases:
    def test_empty_string(self) -> None:
        nondet, name = is_nondeterministic("", "postgres")
        assert not nondet
        assert name is None

    def test_whitespace_only(self) -> None:
        nondet, name = is_nondeterministic("   \n\t  ", "postgres")
        assert not nondet
        assert name is None

    def test_first_match_wins(self) -> None:
        """When multiple non-det functions appear, returns the first by position."""
        sql = "SELECT NOW(), RAND() FROM t"
        nondet, name = is_nondeterministic(sql, "postgres")
        assert nondet
        assert name == "NOW"

    def test_typical_deterministic_query(self) -> None:
        sql = (
            'SELECT "Region", SUM("amount") AS "Revenue" '
            'FROM "sales" GROUP BY "Region" ORDER BY "Region" LIMIT 100'
        )
        nondet, name = is_nondeterministic(sql, "postgres")
        assert not nondet


def _reads_clock_last(dialect: str, name: str, text: str) -> str:
    """The dimension *name* and a measure of the customer *text*, before a relative date."""
    model = f"""
version: 1.0
dataObjects:
  Orders:
    code: orders
    columns:
      Customer: {{code: customer, abstractType: string}}
      Day: {{code: day, abstractType: date}}
      Amount: {{code: amount, abstractType: int}}
dimensions:
  {json.dumps(name)}: {{dataObject: Orders, column: Customer, resultType: string}}
  Day: {{dataObject: Orders, column: Day, resultType: date}}
measures:
  Theirs:
    columns: [{{dataObject: Orders, column: Amount}}]
    aggregation: sum
    resultType: int
    filters:
      - column: {{dataObject: Orders, column: Customer}}
        operator: equals
        values: [{{dataType: string, valueString: {json.dumps(text)}}}]
"""
    raw, source_map = TrackedLoader().load_string(model)
    resolved, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    query = {
        "select": {"dimensions": [name], "measures": ["Theirs"]},
        "where": [{"field": "Day", "op": "relative", "value": LAST_WEEK}],
    }
    return CompilationPipeline().compile(QueryObject.model_validate(query), resolved, dialect).sql


class TestTextIsReadAsTheDialectQuotesIt:
    """Read another way, a string or a name swallows the clock read after it."""

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_a_relative_date_beside_a_like(self, dialect: str, sales_model: SemanticModel) -> None:
        """On DuckDB, Dremio and Oracle the ``ESCAPE '\\'`` clause hid today, and
        "the last 7 days" was cached past midnight."""
        query = {
            "select": {"dimensions": ["Customer Country"], "measures": ["Revenue"]},
            "where": [
                {"field": "Customer Country", "op": "contains", "value": "a"},
                {"field": "Order Date", "op": "relative", "value": LAST_WEEK},
            ],
        }
        result = CompilationPipeline().compile(
            QueryObject.model_validate(query), sales_model, dialect
        )
        assert is_nondeterministic(result.key_sql, dialect)[0], result.key_sql

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("name", ["Customer's Country", 'Customer "Country', "Country\\"])
    @pytest.mark.parametrize("text", ["O'Brien", "C:\\", 'the "best'])
    def test_a_relative_date_after_a_name_and_a_value(
        self, dialect: str, name: str, text: str
    ) -> None:
        if dialect == "bigquery" and name.endswith("\\"):
            pytest.skip("BigQuery cannot run it: the backslash escapes the closing backtick")
        sql = _reads_clock_last(dialect, name, text)
        assert is_nondeterministic(sql, dialect)[0], sql

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("text", ["it's now()", "C:\\", "rand() -- `"])
    def test_words_in_a_name_or_a_value_read_no_clock(self, dialect: str, text: str) -> None:
        own = DialectRegistry.get(dialect)
        name, value = own.quote_identifier("CURRENT_DATE"), own.quote_string_literal(text)
        sql = f"SELECT {name} FROM t WHERE a = {value} AND {name} > 1"
        assert is_nondeterministic(sql, dialect) == (False, None), sql


class TestWithoutADialect:
    """``orionbelt.cache`` exports the scan, and callers pass it the SQL alone."""

    @pytest.mark.parametrize(
        ("sql", "clock"),
        [
            ("SELECT \"NOW\" FROM t WHERE a = 'now()'", None),
            ("SELECT 1 WHERE d = CURRENT_DATE", "CURRENT_DATE"),
            (r"SELECT 1 WHERE a = 'O\'Brien' AND d = CURRENT_DATE AND b = 'c'", "CURRENT_DATE"),
            ("SELECT [Customer's Country] WHERE d = SYSDATETIMEOFFSET()", "SYSDATETIMEOFFSET"),
            (r"SELECT 1 WHERE a LIKE 'x' ESCAPE '\' AND d = NOW() AND b = 'c'", "NOW"),
        ],
    )
    def test_the_sql_alone(self, sql: str, clock: str | None) -> None:
        assert is_nondeterministic_sql(sql) == (clock is not None, clock)


class TestSQLServer:
    @pytest.mark.parametrize("name", ["Customer's Country", 'a "b', "a]'b", "a `b"])
    def test_a_name_in_brackets_hides_no_clock(self, name: str) -> None:
        dialect = DialectRegistry.get("mssql")
        sql = f"SELECT {dialect.quote_identifier(name)}, SYSDATETIMEOFFSET() AS [now]"
        pattern = dialect.quoted_text_pattern()
        assert is_nondeterministic_sql(sql, pattern) == (True, "SYSDATETIMEOFFSET")

    def test_a_name_in_brackets_reads_no_clock(self) -> None:
        pattern = DialectRegistry.get("mssql").quoted_text_pattern()
        assert is_nondeterministic_sql("SELECT [GETDATE()] FROM t", pattern) == (False, None)
        # An array subscript elsewhere, and read.
        pattern = DialectRegistry.get("duckdb").quoted_text_pattern()
        assert is_nondeterministic_sql("SELECT a[random()]", pattern)[0]
