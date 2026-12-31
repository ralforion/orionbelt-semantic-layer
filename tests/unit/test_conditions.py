# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Conditions on an engine without a boolean type (``has_boolean_values``).

No dialect turns it off yet: SQL Server's will. DuckDB takes both spellings, so
it stands in: what it answers with booleans and without them has to agree.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from orionbelt.ast.nodes import (
    AliasedExpr,
    Between,
    BinaryOp,
    CaseExpr,
    ColumnRef,
    Exists,
    Expr,
    From,
    FunctionCall,
    InList,
    IsNull,
    Join,
    JoinType,
    LikeMatch,
    Literal,
    OrderByItem,
    RawSQL,
    Select,
    UnaryOp,
)
from orionbelt.compiler.condition_order import key_sql
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.base import NestedConditionError
from orionbelt.dialect.duckdb import DuckDBDialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver


class NoBooleans(DuckDBDialect):
    """DuckDB, written as if it had no boolean type."""

    has_boolean_values = False


BOOLEANS, NUMBERS = DuckDBDialect(), NoBooleans()
A, B, FLAG, S = (ColumnRef(name=name) for name in ("a", "b", "flag", "s"))
TRUE, FALSE, NULL = Literal(value=True), Literal(value=False), Literal(value=None)
GREATER = BinaryOp(A, ">", B)
NUMBERS_GREATER = 'CASE WHEN "a" > "b" THEN 1 WHEN NOT "a" > "b" THEN 0 END'


@pytest.mark.parametrize(
    ("expr", "value", "condition"),
    [
        (GREATER, NUMBERS_GREATER, '"a" > "b"'),
        (FLAG, '"flag"', '"flag" = 1'),
        (TRUE, "1", "1 = 1"),
        (FALSE, "0", "1 = 0"),
        (NULL, "NULL", "NULL = 1"),
        (IsNull(A), 'CASE WHEN "a" IS NULL THEN 1 ELSE 0 END', '"a" IS NULL'),
        (
            BinaryOp(A, "IS DISTINCT FROM", B),
            'CASE WHEN "a" IS DISTINCT FROM "b" THEN 1 ELSE 0 END',
            '"a" IS DISTINCT FROM "b"',
        ),
        (BinaryOp(GREATER, "=", TRUE), NUMBERS_GREATER, '"a" > "b"'),
        (BinaryOp(FALSE, "<>", BinaryOp(GREATER, "=", TRUE)), NUMBERS_GREATER, '"a" > "b"'),
        (
            BinaryOp(GREATER, "=", FALSE),
            'CASE WHEN NOT "a" > "b" THEN 1 WHEN NOT NOT "a" > "b" THEN 0 END',
            'NOT "a" > "b"',
        ),
        (
            BinaryOp(FLAG, "=", TRUE),
            'CASE WHEN "flag" = 1 THEN 1 WHEN NOT "flag" = 1 THEN 0 END',
            '"flag" = 1',
        ),
        (
            BinaryOp(FLAG, "AND", UnaryOp("NOT", FLAG)),
            'CASE WHEN "flag" = 1 AND NOT "flag" = 1 THEN 1'
            ' WHEN NOT ("flag" = 1 AND NOT "flag" = 1) THEN 0 END',
            '"flag" = 1 AND NOT "flag" = 1',
        ),
        (
            CaseExpr(when_clauses=[(FLAG, GREATER)], else_clause=FALSE),
            'CASE WHEN "flag" = 1 THEN CASE WHEN "a" > "b" THEN 1 WHEN NOT "a" > "b" THEN 0 END'
            " ELSE 0 END",
            'CASE WHEN "flag" = 1 THEN CASE WHEN "a" > "b" THEN 1 WHEN NOT "a" > "b" THEN 0 END'
            " ELSE 0 END = 1",
        ),
        (RawSQL("x < 1"), "x < 1", "x < 1"),
        (BinaryOp(A, "+", B), '"a" + "b"', '"a" + "b" = 1'),
    ],
)
def test_each_place_is_written_as_the_engine_reads_it(
    expr: Expr, value: str, condition: str
) -> None:
    assert NUMBERS.compile_expr(expr) == value
    assert NUMBERS.compile_condition(expr) == condition


def test_a_catalog_function_that_answers_a_boolean_is_a_condition() -> None:
    call = FunctionCall(name="starts_with", args=[S, Literal(value="x")])
    condition = BOOLEANS.compile_expr(call)
    assert NUMBERS.compile_condition(call) == condition
    value = f"CASE WHEN {condition} THEN 1 WHEN NOT {condition} THEN 0 END"
    assert NUMBERS.compile_expr(call) == value


def test_sql_server_alone_has_no_boolean_values() -> None:
    without = [
        n for n in DialectRegistry.available() if not DialectRegistry.get(n).has_boolean_values
    ]
    assert without == ["mssql"]


@pytest.mark.parametrize("name", sorted(set(DialectRegistry.available()) - {"mssql"}))
def test_every_other_engine_writes_a_condition_as_a_value(name: str) -> None:
    dialect = DialectRegistry.get(name)
    for expr in (GREATER, FLAG, TRUE, UnaryOp("NOT", GREATER), BinaryOp(FLAG, "OR", GREATER)):
        assert dialect.compile_condition(expr) == dialect.compile_expr(expr)


@pytest.mark.parametrize("dialect", [*DialectRegistry.available(), "no booleans"])
@pytest.mark.parametrize("op", ["AND", "OR"])
def test_a_long_chain_takes_no_stack(op: str, dialect: str) -> None:
    """A chain nests as deep as it is long: 2,000 conditions are past the
    recursion limit, and rendered all the same, each without parentheses."""
    own = NUMBERS if dialect == "no booleans" else DialectRegistry.get(dialect)
    chain: Expr = GREATER
    for _ in range(1999):
        chain = BinaryOp(chain, op, GREATER)
    one = own.compile_expr(GREATER) if own.has_boolean_values else own.compile_condition(GREATER)
    assert own.compile_condition(chain) == f" {op} ".join([one] * 2000)


@pytest.mark.parametrize("dialect", DialectRegistry.available())
@pytest.mark.parametrize("logic", ["and", "or"])
def test_a_query_with_600_filters_compiles(logic: str, dialect: str) -> None:
    filters = [{"field": "Name", "op": "!=", "value": f"n{i}"} for i in range(600)]
    query = {
        "select": {"dimensions": ["Name"], "measures": ["Revenue"]},
        "where": filters if logic == "and" else [{"logic": "or", "filters": filters}],
    }
    sql = CompilationPipeline().compile(QueryObject.model_validate(query), _model(), dialect).sql
    assert all(f"'n{i}'" in sql for i in range(600))


def test_a_condition_tested_for_true_again_and_again_is_written_once() -> None:
    expr: Expr = GREATER
    for n in range(50):
        expr = BinaryOp(expr, "=", TRUE) if n % 3 else BinaryOp(expr, "<>", TRUE)
    # 17 of the 50 negate it.
    assert NUMBERS.compile_condition(expr) == 'NOT "a" > "b"'
    assert len(NUMBERS.compile_expr(expr)) < 100


def test_conditions_compared_with_each_other_too_deep_are_refused() -> None:
    """Each is written twice as a value, so each level doubles the last."""

    def nested(levels: int) -> Expr:
        expr: Expr = GREATER
        for _ in range(levels):
            expr = BinaryOp(expr, "=", BinaryOp(FLAG, "=", FLAG))
        return expr

    assert len(NUMBERS.compile_condition(nested(5))) < 10_000
    for levels in (6, 60):
        with pytest.raises(NestedConditionError, match="AND, OR and NOT"):
            NUMBERS.compile_condition(nested(levels))
    # The next expression starts afresh.
    assert NUMBERS.compile_expr(GREATER) == NUMBERS_GREATER


def test_a_deep_condition_beside_another_has_one_cache_key() -> None:
    """The key sorts AND-ed conditions by their text: as conditions, for as a
    value the deepest one allowed is a level too deep."""
    deep: Expr = GREATER
    for _ in range(5):
        deep = BinaryOp(deep, "=", BinaryOp(FLAG, "=", FLAG))
    keys = {
        key_sql(Select(columns=[A], from_=From(source='"t"'), where=where), NUMBERS)
        for where in (BinaryOp(deep, "AND", FLAG), BinaryOp(FLAG, "AND", deep))
    }
    assert len(keys) == 1


def _boolean(rng: random.Random, depth: int) -> Expr:
    """A random expression that is true, false or NULL."""
    if depth == 0:
        return rng.choice([FLAG, ColumnRef(name="other"), TRUE, FALSE, IsNull(A), GREATER])
    one, two = _boolean(rng, depth - 1), _boolean(rng, depth - 1)
    number = Literal.number(rng.randint(0, 3))
    return rng.choice(
        [
            BinaryOp(one, rng.choice(["AND", "OR"]), two),
            BinaryOp(one, rng.choice(["=", "<>", "IS DISTINCT FROM"]), two),
            UnaryOp("NOT", one),
            IsNull(one, negated=rng.random() < 0.5),
            CaseExpr(when_clauses=[(one, two)], else_clause=rng.choice([None, TRUE, FLAG])),
            FunctionCall(name="COALESCE", args=[one, two]),
            Between(A, number, B, negated=rng.random() < 0.5),
            InList(A, [number, Literal.number(1)], negated=rng.random() < 0.5),
            LikeMatch(S, "x%", negated=rng.random() < 0.5),
            BinaryOp(CaseExpr(when_clauses=[(one, A)], else_clause=B), ">", number),
        ]
    )


ROWS = """
CREATE TABLE t AS
SELECT row_number() OVER () AS id, a, b, flag, other, s
FROM (VALUES (1), (2), (NULL)) a(a), (VALUES (1), (3), (NULL)) b(b),
     (VALUES (true), (false), (NULL)) f(flag), (VALUES (true), (false), (NULL)) o(other),
     (VALUES ('xy'), ('z'), (NULL)) s(s)
"""


def test_both_spellings_answer_alike() -> None:
    """400 random conditions, as a column and as a filter, over every
    combination of NULLs."""
    con = duckdb.connect()
    con.execute(ROWS)
    rng = random.Random(20261230)
    for n in range(400):
        expr = _boolean(rng, 1 + n % 3)
        ids: list[Any] = []
        values: list[Any] = []
        for dialect in (BOOLEANS, NUMBERS):
            column = Select(
                columns=[AliasedExpr(expr=expr, alias="v")],
                from_=From(source='"t"'),
                order_by=[OrderByItem(expr=ColumnRef(name="id"))],
            )
            found = con.execute(dialect.compile(column)).fetchall()
            values.append([None if v is None else bool(v) for (v,) in found])
            filtered = Select(columns=[ColumnRef(name="id")], from_=From(source='"t"'), where=expr)
            ids.append(sorted(con.execute(dialect.compile(filtered)).fetchall()))
        assert values[0] == values[1], NUMBERS.compile_expr(expr)
        assert ids[0] == ids[1], NUMBERS.compile_condition(expr)
        _assert_apart(NUMBERS.compile(column))
        _assert_apart(NUMBERS.compile(filtered))


def _is_condition(node: exp.Expression) -> bool:
    if isinstance(node, exp.Escape) or isinstance(node.parent, exp.Escape):
        return isinstance(node, exp.Escape)  # LIKE x ESCAPE y is one node over another
    return isinstance(node, (exp.Predicate, exp.And, exp.Or, exp.Not))


def _conditions_read(node: exp.Expression) -> Iterator[exp.Expression]:
    """Each expression *node* reads as a condition."""
    if isinstance(node, (exp.Where, exp.Having, exp.Not)):
        yield node.this
    elif isinstance(node, (exp.And, exp.Or)):
        yield from (node.left, node.right)
    elif isinstance(node, exp.Join) and node.args.get("on"):
        yield node.args["on"]
    elif isinstance(node, exp.Case):
        yield from (when.this for when in node.args["ifs"])


def _assert_apart(sql: str) -> None:
    """Every condition of *sql* stands where it reads one, and nothing else does."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    read = {id(e.unnest()) for node in tree.walk() for e in _conditions_read(node)}
    for node in tree.walk():
        assert not isinstance(node, exp.Boolean), sql
        assert _is_condition(node) == (id(node) in read), f"{node.sql()} in {sql}"


MODEL_YAML = """
version: "1.0"
name: conditions
dataObjects:
  Customers:
    code: customers
    columns:
      Cust Id: {code: id, abstractType: int, primaryKey: true}
      Active: {code: active, abstractType: boolean}
      Name: {code: name, abstractType: string}
      Is Big: {expression: "{[Customers].[Cust Id]} > 1", abstractType: boolean}
  Orders:
    code: orders
    columns:
      Order Id: {code: id, abstractType: int, primaryKey: true}
      Customer: {code: customer_id, abstractType: int}
      Order Date: {code: order_date, abstractType: date}
      Amount: {code: amount, abstractType: float}
      Paid: {code: paid, abstractType: boolean}
    joins:
      - {joinType: many-to-one, joinTo: Customers, columnsFrom: [Customer], columnsTo: [Cust Id]}
dimensions:
  Active: {dataObject: Customers, column: Active, resultType: boolean}
  Big: {dataObject: Customers, column: Is Big, resultType: boolean}
  Name: {dataObject: Customers, column: Name, resultType: string}
  Paid: {dataObject: Orders, column: Paid, resultType: boolean}
  Order Month: {dataObject: Orders, column: Order Date, resultType: date, timeGrain: month}
measures:
  Revenue: {columns: [{dataObject: Orders, column: Amount}], aggregation: sum, resultType: float}
  Paid Revenue:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: sum
    resultType: float
    filters:
      - column: {dataObject: Orders, column: Paid}
        operator: equals
        values: [{dataType: boolean, valueBoolean: true}]
  Large Orders:
    expression: "CASE WHEN {[Orders].[Paid]} AND {[Orders].[Amount]} > 5 THEN 1 ELSE 0 END"
    aggregation: sum
    resultType: int
metrics:
  Prior Revenue:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      {timeDimension: Order Month, grain: month, offset: -1, offsetGrain: month,
       comparison: previousValue}
"""

SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES
  (1, true, 'Ann'), (2, false, 'Bob'), (3, NULL, 'Cy')) t(id, active, name);
CREATE TABLE orders AS SELECT * FROM (VALUES
  (1, 1, DATE '2025-01-05', 10.0, true), (2, 2, DATE '2025-01-09', 50.0, false),
  (3, 2, DATE '2025-02-01', 5.0, true), (4, 3, DATE '2025-02-03', 30.0, NULL),
  (5, NULL, DATE '2025-02-04', 7.0, true)
) t(id, customer_id, order_date, amount, paid);
"""

QUERIES: dict[str, dict[str, Any]] = {
    "boolean dimensions": {
        "select": {
            "dimensions": ["Active", "Big"],
            "measures": ["Revenue", "Paid Revenue", "Large Orders"],
        }
    },
    "a boolean filter": {
        "select": {"dimensions": ["Name"], "measures": ["Revenue"]},
        "where": [{"field": "Active", "op": "=", "value": True}],
    },
    "a computed boolean filter": {
        "select": {"dimensions": ["Name"], "measures": ["Revenue"]},
        "where": [{"field": "Big", "op": "!=", "value": True}],
    },
    "filters joined by or": {
        "select": {"dimensions": ["Name"], "measures": ["Revenue"]},
        "where": [
            {
                "logic": "or",
                "filters": [
                    {"field": "Active", "op": "is_null"},
                    {"field": "Name", "op": "starts_with", "value": "A"},
                ],
            }
        ],
        "having": [{"field": "Revenue", "op": ">", "value": 5}],
    },
    "a period comparison": {
        "select": {"dimensions": ["Order Month"], "measures": ["Prior Revenue"]},
        "where": [{"field": "Paid", "op": "=", "value": True}],
    },
}


def _model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.mark.parametrize("query", QUERIES.values(), ids=QUERIES)
def test_a_query_answers_alike(query: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    con = duckdb.connect()
    con.execute(SETUP)
    answers = []
    for booleans in (True, False):
        monkeypatch.setattr(DuckDBDialect, "has_boolean_values", booleans)
        sql = (
            CompilationPipeline().compile(QueryObject.model_validate(query), _model(), "duckdb").sql
        )
        rows = [tuple(map(_plain, row)) for row in con.execute(sql).fetchall()]
        answers.append(sorted(rows, key=str))
    _assert_apart(sql)
    assert answers[0] == answers[1]


def _plain(value: Any) -> Any:
    return int(value) if isinstance(value, bool) else value


def test_a_join_on_a_boolean_and_an_exists() -> None:
    own = Select(columns=[AliasedExpr(expr=Literal.number(1), alias="x")])
    select = Select(
        columns=[AliasedExpr(expr=Exists(own), alias="v")],
        from_=From(source='"t"', alias="t"),
        joins=[Join(join_type=JoinType.LEFT, source='"u"', alias="u", on=TRUE)],
        having=FLAG,
    )
    sql = NUMBERS.compile(select)
    assert "ON 1 = 1" in sql
    assert sql.endswith('HAVING "flag" = 1')
    assert "CASE WHEN EXISTS (" in sql
