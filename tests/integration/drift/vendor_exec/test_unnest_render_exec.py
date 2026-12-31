# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Every dialect's unnest rendering, executed against a real engine.

The shapes are not variations on one another - a comma-lateral, an ``ARRAY
JOIN``, a ``LATERAL VIEW``, a ``JSON_TABLE`` - so a rendering that looks right
is worth nothing until the engine parses it. This module runs each dialect's
own fragment against that dialect.

Two rows, the second carrying an empty array, so both halves of ``outer`` are
checked: the inner form drops that parent and the outer form keeps it. Empty
arrays are the common case rather than an edge one - 61% of the charges in a
real billing export carry no labels - which is why ``outer`` is the default.

Dremio is absent because it has no FROM-clause unnest at all: ``FLATTEN`` is a
projection function and needs a derived table, which the planner will build.
``render_unnest`` refuses there, and ``test_nested_data_objects`` pins that.
Oracle is absent too: it has no ``UNNEST``, and its ``render_unnest`` refuses
with the ``code`` workaround (``test_oracle_dialect``).
"""

from __future__ import annotations

import contextlib

import pytest

from orionbelt.ast.nodes import Unnest
from orionbelt.dialect.registry import DialectRegistry

from .conftest import VendorTarget

pytestmark = pytest.mark.docker

#: How each engine spells "a two-row table with an array-of-struct column, the
#: second row's array empty". No portable literal exists for this, which is the
#: reason the nested work needs seeded fixtures rather than expression tests.
SOURCES = {
    "duckdb": """(SELECT 1 AS @ID@, 100 AS @COST@,
                         [{'Key':'team','Value':'core'},{'Key':'env','Value':'prod'}] AS @LABELS@
                  UNION ALL SELECT 2, 50, [])""",
    "mssql": """(SELECT 1 AS @ID@, 100 AS @COST@,
                        '[{"Key":"team","Value":"core"},{"Key":"env","Value":"prod"}]' AS @LABELS@
                 UNION ALL SELECT 2, 50, '[]')""",
    "postgres": """(SELECT 1 AS @ID@, 100 AS @COST@,
                           ARRAY[ROW('team','core'),ROW('env','prod')]::kvpair[] AS @LABELS@
                    UNION ALL SELECT 2, 50, ARRAY[]::kvpair[])""",
    "clickhouse": """(SELECT 1 AS @ID@, 100 AS @COST@,
                             CAST([('team','core'),('env','prod')] AS
                                  Array(Tuple(Key String, Value String))) AS @LABELS@
                      UNION ALL SELECT 2, 50,
                             CAST([] AS Array(Tuple(Key String, Value String))))""",
    "mysql": """(SELECT 1 AS @ID@, 100 AS @COST@,
                        CAST('[{"Key":"team","Value":"core"},
                                {"Key":"env","Value":"prod"}]' AS JSON) AS @LABELS@
                 UNION ALL SELECT 2, 50, CAST('[]' AS JSON))""",
    "bigquery": """(SELECT 1 AS @ID@, 100 AS @COST@,
                           [STRUCT('team' AS Key,'core' AS Value), STRUCT('env','prod')] AS @LABELS@
                    UNION ALL SELECT 2, 50, [])""",
    "snowflake": """(SELECT 1 AS @ID@, 100 AS @COST@,
                            ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('Key','team','Value','core'),
                                            OBJECT_CONSTRUCT('Key','env','Value','prod'))
                                AS @LABELS@
                     UNION ALL SELECT 2, 50, ARRAY_CONSTRUCT())""",
    "databricks": """(SELECT 1 AS @ID@, 100 AS @COST@,
                             array(named_struct('Key','team','Value','core'),
                                   named_struct('Key','env','Value','prod')) AS @LABELS@
                      UNION ALL SELECT 2, 50, array())""",
}

# The field accessor comes from the dialect rather than a table here. Hand
# writing it is what let a real defect hide: this module used the correct
# Snowflake path while ``nested_field`` did not exist, so the AST produced
# `L."Key"`, which does not compile there at all (review of #344). Asking the
# dialect means the test exercises what the planner will emit.


def _prepare(target: VendorTarget) -> None:
    """Postgres needs a composite type declared before an array of it exists."""
    if target.dialect != "postgres":
        return
    create = 'CREATE TYPE kvpair AS ("Key" text, "Value" text)'
    for stmt in ("DROP TYPE IF EXISTS kvpair CASCADE", create):
        # DDL returns no cursor description for the fixture to read
        with contextlib.suppress(TypeError):
            target.execute(stmt)


def _run(target: VendorTarget, outer: bool) -> list[dict]:
    dialect = DialectRegistry.get(target.dialect)
    node = Unnest(
        parent_alias="C",
        column="x_Labels",
        alias="L",
        columns=(("Key", "VARCHAR(64)"), ("Value", "VARCHAR(64)")),
        outer=outer,
    )
    fragment = dialect.render_unnest(node)
    q = dialect.quote_identifier
    source = (
        SOURCES[target.dialect]
        .replace("@ID@", q("id"))
        .replace("@COST@", q("cost"))
        .replace("@LABELS@", q("x_Labels"))
    )
    key = dialect.compile_expr(dialect.nested_field("L", "Key"))
    sql = (
        f"SELECT {q('C')}.{q('id')} AS {q('id')}, {key} AS {q('k')} "
        f"FROM {source} AS {q('C')} {fragment} ORDER BY 1, 2"
    )
    return target.execute(sql)


def _assert_both_forms(target: VendorTarget) -> None:
    _prepare(target)

    def ids(rows: list[dict]) -> list[int]:
        return [next(v for k, v in r.items() if k.lower() == "id") for r in rows]

    inner = _run(target, outer=False)
    assert ids(inner) == [1, 1], (
        f"{target.name}: the inner form should drop the parent whose array is empty: {inner}"
    )

    outer = _run(target, outer=True)
    assert ids(outer) == [1, 1, 2], (
        f"{target.name}: the outer form should keep it, with a NULL child: {outer}"
    )


def test_duckdb_unnest(vendor_duckdb: VendorTarget) -> None:
    _assert_both_forms(vendor_duckdb)


def test_postgres_unnest(vendor_postgres: VendorTarget) -> None:
    _assert_both_forms(vendor_postgres)


def test_mssql_unnest(vendor_mssql: VendorTarget) -> None:
    _assert_both_forms(vendor_mssql)


def test_mysql_unnest(vendor_mysql: VendorTarget) -> None:
    _assert_both_forms(vendor_mysql)


def test_clickhouse_unnest(vendor_clickhouse: VendorTarget) -> None:
    _assert_both_forms(vendor_clickhouse)


def test_bigquery_unnest(vendor_bigquery: VendorTarget) -> None:
    _assert_both_forms(vendor_bigquery)


def test_snowflake_unnest(vendor_snowflake: VendorTarget) -> None:
    _assert_both_forms(vendor_snowflake)


def test_databricks_unnest(vendor_databricks: VendorTarget) -> None:
    _assert_both_forms(vendor_databricks)


#: Child field names that pass through two escaping regimes: a JSON-path
#: expression inside a SQL string literal. ``DataObjectColumn.code`` is a
#: physical field name and is unconstrained, so all of these are legal to
#: declare.
AWKWARD_CODES = ["plain", "has space", "a.b", 'q"t', "q't", "a\\b"]


def test_mysql_json_paths_survive_awkward_field_names(vendor_mysql: VendorTarget) -> None:
    """Escaping only the JSON layer failed three ways, and one was silent.

    Measured against MySQL 8 before the fix: ``q"t`` gave an invalid JSON path,
    ``q't`` a SQL syntax error, and ``a\\b`` **NULL instead of the value**. The
    unit test asserts the strings; this asserts the engine accepts them and
    returns the right field, which is the only thing that actually settles it.
    """
    import json

    dialect = DialectRegistry.get("mysql")
    doc = json.dumps([{name: f"v-{i}" for i, name in enumerate(AWKWARD_CODES)}])
    node = Unnest(
        parent_alias="C",
        column="x_Labels",
        alias="L",
        columns=tuple((name, "VARCHAR(64)") for name in AWKWARD_CODES),
        outer=False,
    )
    escaped_doc = doc.replace("\\", "\\\\").replace("'", "''")
    source = f"(SELECT CAST('{escaped_doc}' AS JSON) AS `x_Labels`)"
    projection = ", ".join(
        f"{dialect.compile_expr(dialect.nested_field('L', name))} AS `c{i}`"
        for i, name in enumerate(AWKWARD_CODES)
    )
    rows = vendor_mysql.execute(
        f"SELECT {projection} FROM {source} AS `C` {dialect.render_unnest(node)}"
    )
    assert rows == [{f"c{i}": f"v-{i}" for i in range(len(AWKWARD_CODES))}], rows


# ---------------------------------------------------------------------------
# An array nested inside a struct: ``x_Project.Ancestors`` in the Google export.
#
# Built as real tables where the engine allows one, not inline literals. Two
# dialects were nearly written off during this work because a literal failed to
# parse while the engine itself was fine - ClickHouse here, and Dremio, whose
# FLATTEN raises "Flatten does not support empty list" on a schemaless
# CONVERT_FROM('[]') literal and reads the same empty array fine out of a
# typed column. A literal is not evidence about an engine's capabilities.
# ---------------------------------------------------------------------------

NESTED_DDL = {
    "duckdb": [
        "DROP TABLE IF EXISTS nested_probe",
        "CREATE TABLE nested_probe (x_Project STRUCT(Id VARCHAR, "
        "Ancestors STRUCT(DisplayName VARCHAR)[]))",
        "INSERT INTO nested_probe VALUES ({'Id':'p1','Ancestors':[{'DisplayName':'Eng'}]})",
    ],
    "mssql": [
        "DROP TABLE IF EXISTS nested_probe",
        "CREATE TABLE nested_probe (x_Project NVARCHAR(MAX))",
        """INSERT INTO nested_probe VALUES ('{"Id":"p1","Ancestors":[{"DisplayName":"Eng"}]}')""",
    ],
    "postgres": [
        "DROP TABLE IF EXISTS nested_probe",
        "DROP TYPE IF EXISTS anc CASCADE",
        "DROP TYPE IF EXISTS proj CASCADE",
        'CREATE TYPE anc AS ("DisplayName" text)',
        'CREATE TYPE proj AS ("Id" text, "Ancestors" anc[])',
        'CREATE TABLE nested_probe ("x_Project" proj)',
        """INSERT INTO nested_probe VALUES (ROW('p1', ARRAY[ROW('Eng')::anc])::proj)""",
    ],
    "clickhouse": [
        "DROP TABLE IF EXISTS nested_probe",
        "CREATE TABLE nested_probe (x_Project Tuple(Id String, "
        "Ancestors Array(Tuple(DisplayName String)))) ENGINE = Memory",
        "INSERT INTO nested_probe VALUES (('p1',[('Eng')]))",
    ],
    "mysql": [
        "DROP TABLE IF EXISTS nested_probe",
        "CREATE TABLE nested_probe (x_Project JSON)",
        """INSERT INTO nested_probe VALUES ('{"Id":"p1","Ancestors":[{"DisplayName":"Eng"}]}')""",
    ],
}


def _assert_dotted_path(target: VendorTarget) -> None:
    """``x_Project.Ancestors`` reaches the array inside the struct.

    Three engines cannot read the dotted identifier chain the other four take,
    and each fails differently: Postgres reports a missing FROM-clause entry,
    MySQL an unknown column, Snowflake a compilation error. Each has its own
    form, and this is the only thing that shows the right one was chosen.
    """
    for stmt in NESTED_DDL[target.dialect]:
        with contextlib.suppress(TypeError):
            target.execute(stmt)
    dialect = DialectRegistry.get(target.dialect)
    node = Unnest(
        parent_alias="C",
        column="x_Project.Ancestors",
        alias="L",
        columns=(("DisplayName", "VARCHAR(64)"),),
        outer=False,
    )
    field = dialect.compile_expr(dialect.nested_field("L", "DisplayName"))
    rows = target.execute(
        f"SELECT {field} AS {dialect.quote_identifier('d')} "
        f"FROM nested_probe AS {dialect.quote_identifier('C')} {dialect.render_unnest(node)}"
    )
    assert [next(iter(r.values())) for r in rows] == ["Eng"], rows


def test_duckdb_dotted_path(vendor_duckdb: VendorTarget) -> None:
    _assert_dotted_path(vendor_duckdb)


def test_postgres_dotted_path(vendor_postgres: VendorTarget) -> None:
    _assert_dotted_path(vendor_postgres)


def test_mssql_dotted_path(vendor_mssql: VendorTarget) -> None:
    _assert_dotted_path(vendor_mssql)


def test_clickhouse_dotted_path(vendor_clickhouse: VendorTarget) -> None:
    _assert_dotted_path(vendor_clickhouse)


def test_mysql_dotted_path(vendor_mysql: VendorTarget) -> None:
    _assert_dotted_path(vendor_mysql)
