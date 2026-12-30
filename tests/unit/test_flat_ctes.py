# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Every statement has one ``WITH``, at its top (``compiler/flat_ctes.py``)."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

import duckdb
import pytest

from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    ColumnRef,
    From,
    Join,
    JoinType,
    Literal,
    RawSQL,
    Select,
    UnionAll,
)
from orionbelt.compiler.flat_ctes import flat_ctes
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

DUCKDB = DialectRegistry.get("duckdb")


def _value(number: int) -> Select:
    return Select(columns=[AliasedExpr(expr=Literal.number(number), alias="x")])


def _read(source: str | Select, alias: str | None = None, **more: Any) -> Select:
    name = alias or (source if isinstance(source, str) else None)
    x = AliasedExpr(expr=ColumnRef(name="x", table=name), alias="x")
    return Select(columns=[x], from_=From(source=source, alias=alias), **more)


def _rows(ast: Select, *setup: str) -> list[Any]:
    con = duckdb.connect()
    for statement in setup:
        con.execute(statement)
    return sorted(con.execute(DUCKDB.compile(ast)).fetchall())


def test_a_statement_nesting_no_cte_is_the_same_object() -> None:
    ast = _read("a", ctes=[CTE(name="a", query=_value(1))])
    assert flat_ctes(ast, DUCKDB) is ast


def test_nested_names_the_statement_uses_take_a_number() -> None:
    """``base`` in a CTE, in a derived table and at the top: three CTEs. The
    statement's own keeps its name, and each reader still reads its own."""
    in_cte = _read("base", ctes=[CTE(name="base", query=_value(1))])
    in_from = _read("base", ctes=[CTE(name="base", query=_value(2))])
    branch = _read("base", ctes=[CTE(name="base", query=_value(3))])
    ast = _read(
        "every",
        ctes=[
            CTE(name="inner", query=in_cte),
            CTE(name="base", query=_value(4)),
            CTE(
                name="every",
                query=UnionAll(
                    queries=[_read("inner"), _read(in_from, "sub"), branch, _read("base")]
                ),
            ),
        ],
    )
    flat = flat_ctes(ast, DUCKDB)
    assert [c.name for c in flat.ctes] == ["base_2", "inner", "base", "base_3", "base_4", "every"]
    assert DUCKDB.compile(flat).count("WITH") == 1
    assert _rows(flat) == [(1,), (2,), (3,), (4,)]


def test_a_nested_cte_takes_no_tables_place() -> None:
    """The query reads a table called ``base`` beside a nested CTE of that
    name, as the dialect quotes it or in SQL written as text: at the top, the
    CTE would be read in the table's place."""
    nested = _read("base", ctes=[CTE(name="base", query=_value(1))])
    ast = _read(
        "own",
        ctes=[
            CTE(name="own", query=nested),
            CTE(name="text", query=RawSQL(sql='SELECT x FROM "other"')),
        ],
        joins=[
            Join(join_type=JoinType.CROSS, source='"base"', alias="t"),
            Join(join_type=JoinType.CROSS, source="text", alias="u"),
        ],
    )
    flat = flat_ctes(ast, DUCKDB)
    assert [c.name for c in flat.ctes] == ["base_2", "own", "text"]
    tables = ("CREATE TABLE base AS SELECT 7 AS y", "CREATE TABLE other AS SELECT 8 AS x")
    assert _rows(flat, *tables) == [(1,)]

    renamed = _read("other", ctes=[CTE(name="other", query=_value(2))])
    ast = _read(
        renamed,
        "s",
        ctes=[CTE(name="text", query=RawSQL(sql='SELECT x FROM "other"'))],
        joins=[Join(join_type=JoinType.CROSS, source="text", alias="u")],
    )
    flat = flat_ctes(ast, DUCKDB)
    assert [c.name for c in flat.ctes] == ["text", "other_2"]
    assert '"other"' in DUCKDB.compile(flat)


def test_text_reads_a_renamed_cte_by_its_new_name() -> None:
    """A period-over-period CTE names others in its text, with an alias or
    without, qualifying columns by the name; a column of that name stays."""
    text = (
        'SELECT "base"."x" + "b"."x" AS "base" FROM "base"\n'
        '  JOIN "base" AS "b" ON 1 = 1 WHERE "base"."x" = (SELECT MAX(x) FROM "base")'
    )
    nested = Select(
        columns=[AliasedExpr(expr=ColumnRef(name="base", table="t"), alias="x")],
        from_=From(source="t"),
        ctes=[CTE(name="base", query=_value(5)), CTE(name="t", query=RawSQL(sql=text))],
    )
    ast = _read(nested, "s", ctes=[CTE(name="base", query=_value(1))])
    flat = flat_ctes(ast, DUCKDB)
    assert [c.name for c in flat.ctes] == ["base", "base_2", "t"]
    assert _rows(flat) == _rows(ast) == [(10,)]


@pytest.mark.parametrize("dialect", DialectRegistry.available())
@pytest.mark.parametrize(
    "kept",
    [
        *('FROM "base"', "it's FROM `base` AS x", "FROM `base`\\", 'a\\\' JOIN "base"', "\\"),
        *("-- '", "/* '", '"', "`"),
    ],
)
def test_only_a_relation_is_renamed_in_text(dialect: str, kept: str) -> None:
    """A filter's value is data, and a quoted name is a name, whatever words
    and quotes they hold: the CTE read before and after them is renamed, and
    they stay as they are, however the dialect escapes a quote."""
    own = DialectRegistry.get(dialect)
    base, value = own.quote_identifier("base"), own.quote_string_literal(kept)
    # A backslash ends no name here: BigQuery, which escapes with it, allows none.
    column = own.quote_identifier(f"o'clock FROM {kept.rstrip(chr(92))}")
    text = f"SELECT {column} FROM {base} WHERE {column} = {value} OR 1 IN (SELECT 1 FROM {base})"
    nested = _read("t", ctes=[CTE("base", _value(5)), CTE("t", RawSQL(sql=text))])
    flat = flat_ctes(_read(nested, "s", ctes=[CTE(name="base", query=_value(1))]), own)
    assert [c.name for c in flat.ctes] == ["base", "base_2", "t"]
    renamed = own.alias_relation(own.quote_identifier("base_2"), base)
    assert flat.ctes[-1].query == RawSQL(
        sql=f"SELECT {column} FROM {renamed} WHERE {column} = {value}"
        f" OR 1 IN (SELECT 1 FROM {renamed})"
    )


@pytest.mark.parametrize("as_", ["", "AS "])
def test_every_relation_of_a_join_is_renamed(as_: str) -> None:
    """Oracle writes an alias without ``AS``. Its opening quote was taken with
    the relation before it, and the scan read on from inside the name: the next
    relation kept its old name, and read the statement's own CTE."""
    text = (
        f'SELECT "a"."x" + "b"."x" + "c"."x" AS "x" FROM "base" {as_}"a"'
        f' JOIN "other" {as_}"b" ON 1 = 1 JOIN "other" {as_}"c" ON 1 = 1'
    )
    ctes = [CTE("base", _value(5)), CTE("other", _value(3)), CTE("t", RawSQL(sql=text))]
    own = [CTE(name="base", query=_value(70)), CTE(name="other", query=_value(200))]
    ast = _read(_read("t", ctes=ctes), "s", ctes=own)
    flat = flat_ctes(ast, DUCKDB)
    assert [c.name for c in flat.ctes] == ["base", "other", "base_2", "other_2", "t"]
    assert _rows(flat) == _rows(ast) == [(11,)]


def test_a_comment_is_no_relation() -> None:
    text = 'SELECT x -- it\'s FROM "base"\n/* JOIN "base" isn\'t */ FROM "base"'
    nested = _read("t", ctes=[CTE("base", _value(5)), CTE("t", RawSQL(sql=text))])
    flat = flat_ctes(_read(nested, "s", ctes=[CTE(name="base", query=_value(1))]), DUCKDB)
    assert flat.ctes[-1].query == RawSQL(sql=text.removesuffix('"base"') + '"base_2" AS "base"')
    assert _rows(flat) == [(5,)]


def test_a_numbered_name_fits_postgres() -> None:
    long = "b" * 63
    nested = _read(long, ctes=[CTE(name=long, query=_value(1))])
    ast = _read(nested, "s", ctes=[CTE(name=long, query=_value(2))])
    assert [c.name for c in flat_ctes(ast, DUCKDB).ctes] == [long, "b" * 61 + "_2"]


MODEL_YAML = """
version: "1.0"
name: flat_ctes
dataObjects:
  Customers:
    code: customers
    columns:
      Cust Id: {code: id, abstractType: string, primaryKey: true}
      Name: {code: name, abstractType: string}
  Orders:
    code: orders
    columns:
      Order Id: {code: id, abstractType: string, primaryKey: true}
      Customer: {code: customer_id, abstractType: string}
      Order Date: {code: order_date, abstractType: date}
      Amount: {code: amount, abstractType: float}
    joins:
      - {joinType: many-to-one, joinTo: Customers, columnsFrom: [Customer], columnsTo: [Cust Id]}
dimensions:
  Customer Name: {dataObject: Customers, column: Name, resultType: string}
  Order Month: {dataObject: Orders, column: Order Date, resultType: date, timeGrain: month}
measures:
  Revenue: {columns: [{dataObject: Orders, column: Amount}], aggregation: sum, resultType: float}
  All Revenue:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: sum
    resultType: float
    total: true
metrics:
  Prior Revenue:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      {timeDimension: Order Month, grain: month, offset: -1, offsetGrain: month,
       comparison: previousValue}
  Revenue Change:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      {timeDimension: Order Month, grain: month, offset: -1, offsetGrain: month,
       comparison: difference}
  Largest Customer:
    type: reaggregate
    measure: All Revenue
    per: [Customer Name]
    aggregation: max
"""

SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES ('a', 'Ann'), ('b', 'Bob')) t(id, name);
CREATE TABLE orders AS SELECT * FROM (VALUES
  ('o1', 'a', DATE '2025-01-05', 10.0), ('o2', 'b', DATE '2025-01-09', 50.0),
  ('o3', 'b', DATE '2025-02-01', 5.0), ('o4', 'a', DATE '2025-03-03', 30.0)
) t(id, customer_id, order_date, amount);
"""

QUERIES: dict[str, dict[str, Any]] = {
    "two period comparisons": {
        "select": {"dimensions": ["Order Month"], "measures": ["Prior Revenue"]},
        "orderBy": [{"field": "Revenue Change", "direction": "desc"}],
    },
    "a reaggregate over a total, sorted by itself": {
        "select": {"dimensions": ["Order Month"], "measures": ["All Revenue"]},
        "orderBy": [
            {"field": "Largest Customer", "direction": "desc"},
            {"field": "Order Month", "direction": "desc"},
        ],
    },
}


def _model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _nested_withs(sql: str) -> list[str]:
    """The text at each ``WITH`` that opens a query inside parentheses, but for
    MySQL's date spine, which its dialect writes as text around a
    ``WITH RECURSIVE`` of its own."""
    nested = re.finditer(r"\(\s*WITH\b(?! RECURSIVE numbers)", sql, re.IGNORECASE)
    return [sql[m.start() :][:60] for m in nested]


@pytest.mark.parametrize("dialect", DialectRegistry.available())
@pytest.mark.parametrize("query", QUERIES.values(), ids=QUERIES)
def test_no_dialect_nests_a_with(query: dict[str, Any], dialect: str) -> None:
    result = CompilationPipeline().compile(QueryObject.model_validate(query), _model(), dialect)
    assert _nested_withs(result.sql) == []
    assert result.sql_valid, result.warnings


@pytest.mark.parametrize("dialect", DialectRegistry.available())
def test_a_numbered_cte_reads_numbered_ctes(dialect: str) -> None:
    """Two period comparisons, one of them the sort key: each CTE of the second
    reads the second's, by every relation in its text."""
    own = DialectRegistry.get(dialect)
    query = QueryObject.model_validate(QUERIES["two period comparisons"])
    sql = CompilationPipeline().compile(query, _model(), dialect).sql
    names = ["date_range", "date_spine", "pop_base", "pop_compare"]
    starts = [sql.index(f"{own.quote_identifier(f'{name}_2')} AS (") for name in names]
    assert starts == sorted(starts)
    second = sql[starts[0] : sql.index(own.quote_identifier("sorted_rows"), starts[-1])]
    read = re.findall(r"\b(?:FROM|JOIN)\s+[\"`\[](\w+)", second)
    for name in names[:-1]:
        assert f"{name}_2" in read
        assert name not in read


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "two period comparisons",
            [(date(2025, 3, 1), 5.0), (date(2025, 2, 1), 60.0), (date(2025, 1, 1), None)],
        ),
        (
            "a reaggregate over a total, sorted by itself",
            [(date(2025, 3, 1), 95.0), (date(2025, 2, 1), 95.0), (date(2025, 1, 1), 95.0)],
        ),
    ],
)
def test_the_rows_and_their_order_hold(query: str, expected: list[Any]) -> None:
    sql = (
        CompilationPipeline()
        .compile(QueryObject.model_validate(QUERIES[query]), _model(), "duckdb")
        .sql
    )
    con = duckdb.connect()
    con.execute(SETUP)
    assert con.execute(sql).fetchall() == expected


def test_a_filter_value_naming_a_cte_is_kept() -> None:
    """A customer called ``FROM "date_spine"``, in a query that sorts by an
    unselected period comparison, whose CTEs are numbered: the value was
    rewritten with them, the filter matched no customer, and the months came
    back in another order."""
    name = 'FROM "date_spine"'
    query = {
        **QUERIES["two period comparisons"],
        "where": [{"field": "Customer Name", "op": "equals", "value": name}],
    }
    sql = CompilationPipeline().compile(QueryObject.model_validate(query), _model(), "duckdb").sql
    assert '"date_spine_2" AS "date_spine"' in sql
    con = duckdb.connect()
    con.execute(SETUP)
    con.execute("UPDATE customers SET name = ? WHERE id = 'b'", [name])
    con.execute("INSERT INTO orders VALUES ('o5', 'b', DATE '2025-03-09', 70.0)")
    assert con.execute(sql).fetchall() == [
        (date(2025, 3, 1), 5.0),
        (date(2025, 2, 1), 50.0),
        (date(2025, 1, 1), None),
    ]
