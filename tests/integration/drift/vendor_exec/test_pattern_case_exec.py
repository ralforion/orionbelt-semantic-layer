# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``contains``, ``starts_with``, ``ends_with`` and ``like`` match case, and
``ilike``, ``icontains``, ``istarts_with`` and ``iends_with`` ignore it, on
every engine, accents kept apart either way.

Each pattern filter is a ``LIKE``. MySQL compares text by the column's
collation, whose default ignores case and accents, so ``contains 'Smith'``
found ``smith`` and ``SMITH`` there alone. The rows are read as they are
(``select.fields``): grouped by the name, MySQL's collation would also make
``Smith`` and ``smith`` one group, which is its equality, not the filter's.

=====  ======
id     name
=====  ======
p1     Smith
p2     smith
p3     SMITH
p4     Café
p5     Cafe
p6     a_b
p7     axb
=====  ======
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

MODEL_YAML = """
version: "1.0"
name: pattern_case
dataObjects:
  People:
    code: pattern_case_people
    schema: '{schema}'
    columns:
      Person ID: {{code: id, abstractType: string, primaryKey: true}}
      Name: {{code: name, abstractType: string}}
dimensions:
  Name: {{dataObject: People, column: Name}}
"""

NAMES = ["Smith", "smith", "SMITH", "Café", "Cafe", "a_b", "axb"]

#: (operator, value, the names kept).
CASES: list[tuple[str, str, set[str]]] = [
    ("contains", "Smith", {"Smith"}),
    ("contains", "mith", {"Smith", "smith"}),
    ("notcontains", "mith", {"SMITH", "Café", "Cafe", "a_b", "axb"}),
    ("starts_with", "sm", {"smith"}),
    ("ends_with", "TH", {"SMITH"}),
    ("like", "S%", {"Smith", "SMITH"}),
    ("contains", "é", {"Café"}),
    ("like", "Caf_", {"Café", "Cafe"}),
    ("contains", "_", {"a_b"}),
    ("ilike", "%smith%", {"Smith", "smith", "SMITH"}),
    # Case folded, accents kept apart, as by every engine's ILIKE.
    ("ilike", "%É%", {"Café"}),
    ("icontains", "SMITH", {"Smith", "smith", "SMITH"}),
    ("istarts_with", "sM", {"Smith", "smith", "SMITH"}),
    ("iends_with", "Th", {"Smith", "smith", "SMITH"}),
    ("icontains", "É", {"Café"}),
    # The value is plain text: its _ matches itself.
    ("icontains", "A_B", {"a_b"}),
    # A regex matches case, and accents, as the pattern filters do.
    ("regex", "^Sm", {"Smith"}),
    ("regex", "SMITH", {"SMITH"}),
    ("notregex", "mith", {"SMITH", "Café", "Cafe", "a_b", "axb"}),
    ("regex", "é", {"Café"}),
]

#: Catalog text functions that compare text, and what each answers on every
#: engine: case and accents told apart, positions in characters.
FUNCTIONS: list[tuple[str, object]] = [
    ("position('S', 'smith')", 0),
    ("position('s', 'smith')", 1),
    ("position('Ä', 'äbcÄ')", 4),
    ("position('é', 'Cafe')", 0),
    ("starts_with('smith', 'SM')", False),
    ("starts_with('Smith', 'Sm')", True),
    ("ends_with('Smith', 'TH')", False),
    ("ends_with('Smith', 'th')", True),
    # A trailing space counts: MySQL's utf8mb4_bin pads with spaces.
    ("starts_with('abc', 'abc ')", False),
    ("ends_with('abc', 'abc ')", False),
    ("position('c ', 'abc')", 0),
    # NULL stays NULL, for an empty needle too.
    ("position('', NULL)", None),
]


def _prepare(target: VendorTarget) -> SemanticModel:
    _create(
        target,
        "pattern_case_people",
        [("id", 0), ("name", 0)],
        [(f"p{n}", name) for n, name in enumerate(NAMES, start=1)],
    )
    raw, source_map = TrackedLoader().load_string(
        MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    )
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _answer(value: Any) -> object:
    """A function's answer as the test compares it: a boolean as one, whether
    the engine returns it as a boolean or as 0 and 1."""
    if isinstance(value, bool) or value is None:
        return value
    return int(value)


def _function_failures(dialect: str, scalar: Callable[[str], object]) -> dict[str, object]:
    """Each of :data:`FUNCTIONS` over literals, as *dialect* compiles it, run by
    *scalar* (SQL to its one value); the calls that answer otherwise. On MySQL a
    literal takes the connection's collation, which ignores case."""
    from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
    from orionbelt.dialect.registry import DialectRegistry

    engine = DialectRegistry.get(dialect)
    failures: dict[str, object] = {}
    for call, want in FUNCTIONS:
        sql = engine.compile_expr(parse_expression(tokenize_metric_formula(call)))
        try:
            got = _answer(scalar(f"SELECT {sql} AS answer"))
        except Exception as exc:  # each call's outcome, not just the first
            got = str(exc).splitlines()[0][:160]
        if got != _answer(want):
            failures[call] = got
    return failures


def _assert_all(target: VendorTarget) -> None:
    model = _prepare(target)
    named = {f"p{n}": name for n, name in enumerate(NAMES, start=1)}
    failures: dict[str, Any] = {}
    for op, value, kept in CASES:
        if target.dialect == "mssql" and op in ("regex", "notregex"):
            continue  # refused: SQL Server 2022 has no regular expressions
        query = {
            "select": {"fields": ["People.Person ID"]},
            "where": [{"field": "Name", "op": op, "value": value}],
        }
        try:
            rows = _run(target, model, QueryObject.model_validate(query))
            # One column, People.Person ID (People__Person ID on BigQuery).
            got: Any = {named[str(next(iter(row.values()))).strip()] for row in rows}
        except Exception as exc:  # each case's outcome, not just the first
            got = str(exc).splitlines()[0][:160]
        if got != kept:
            failures[f"{op} {value!r}"] = got
    failures |= _function_failures(
        target.dialect, lambda sql: next(iter(target.execute(sql)[0].values()))
    )
    assert not failures, f"{target.name}: {failures}"


def test_duckdb_pattern_case(vendor_duckdb: VendorTarget) -> None:
    _assert_all(vendor_duckdb)


def test_postgres_pattern_case(vendor_postgres: VendorTarget) -> None:
    _assert_all(vendor_postgres)


def test_oracle_pattern_case(vendor_oracle: VendorTarget) -> None:
    _assert_all(vendor_oracle)


def test_mssql_pattern_case(vendor_mssql: VendorTarget) -> None:
    _assert_all(vendor_mssql)


def test_mysql_pattern_case(vendor_mysql: VendorTarget) -> None:
    _assert_all(vendor_mysql)


@pytest.mark.parametrize("charset", ["latin1", "utf8"])
def test_mysql_pattern_case_on_another_connection_charset(
    vendor_mysql: VendorTarget, charset: str
) -> None:
    """A literal is in the connection's character set, and a ``latin1`` or
    ``utf8`` (``utf8mb3``) one takes no ``utf8mb4`` collation: ``'x' COLLATE
    utf8mb4_bin`` failed there (error 1253). The pattern is converted first."""
    pymysql = pytest.importorskip("pymysql")
    from orionbelt.compiler.pipeline import CompilationPipeline

    model = _prepare(vendor_mysql)
    named = {f"p{n}": name for n, name in enumerate(NAMES, start=1)}
    env = vendor_mysql.connection_env
    conn = pymysql.connect(
        host=env["MYSQL_HOST"],
        port=int(env["MYSQL_PORT"]),
        user=env["MYSQL_USER"],
        password=env["MYSQL_PASSWORD"],
        database=env["MYSQL_DATABASE"],
        charset=charset,
    )
    failures: dict[str, Any] = {}
    try:
        for op, value, kept in CASES:
            query = {
                "select": {"fields": ["People.Person ID"]},
                "where": [{"field": "Name", "op": op, "value": value}],
            }
            sql = (
                CompilationPipeline().compile(QueryObject.model_validate(query), model, "mysql").sql
            )
            try:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    got: Any = {named[str(row[0]).strip()] for row in cur.fetchall()}
            except Exception as exc:  # each case's outcome, not just the first
                got = str(exc).splitlines()[0][:160]
            if got != kept:
                failures[f"{op} {value!r}"] = got

        def scalar(sql: str) -> object:
            with conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetchone()[0]

        failures |= _function_failures("mysql", scalar)
    finally:
        conn.close()
    assert not failures, f"mysql over {charset}: {failures}"


def test_clickhouse_pattern_case(vendor_clickhouse: VendorTarget) -> None:
    _assert_all(vendor_clickhouse)


def test_bigquery_pattern_case(vendor_bigquery: VendorTarget) -> None:
    _assert_all(vendor_bigquery)


def test_snowflake_pattern_case(vendor_snowflake: VendorTarget) -> None:
    _assert_all(vendor_snowflake)


def test_databricks_pattern_case(vendor_databricks: VendorTarget) -> None:
    _assert_all(vendor_databricks)


def test_dremio_pattern_case(vendor_dremio: VendorTarget) -> None:
    _assert_all(vendor_dremio)
