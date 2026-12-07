# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Unit tests for pgwire/catalog.py — CatalogEmulator (DuckDB-backed)."""

from __future__ import annotations

import duckdb
import pytest

from orionbelt.pgwire.catalog import CatalogEmulator, _postgres_column_names, _rewrite_for_duckdb
from orionbelt.service.session_manager import SessionManager
from tests.conftest import SAMPLE_MODEL_YAML


@pytest.fixture
def manager_with_model() -> SessionManager:
    mgr = SessionManager()
    store = mgr.get_or_create_named("commerce")
    store.load_model(SAMPLE_MODEL_YAML)
    return mgr


#: The sample model with its revenue measure declared as a fixed-scale decimal.
#: The default fixture types every measure as float, which is exactly why the
#: typmod defect below survived: nothing in the suite produced a NUMERIC column.
DECIMAL_MODEL_YAML = SAMPLE_MODEL_YAML.replace(
    """  Total Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: sum""",
    """  Total Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    dataType: decimal(18,2)
    aggregation: sum""",
)


@pytest.fixture
def manager_with_decimal_measure() -> SessionManager:
    mgr = SessionManager()
    mgr.get_or_create_named("commerce").load_model(DECIMAL_MODEL_YAML)
    return mgr


def test_refresh_creates_one_table_per_model(manager_with_model: SessionManager) -> None:
    """v2.5.0 layout: database=orionbelt, schema=<model>, table='model'."""

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    result = emu.execute(
        "SELECT n.nspname, c.relname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
        "ORDER BY 1, 2"
    )
    rows = [(row[0], row[1]) for row in result.rows]
    assert ("commerce", "model") in rows


def test_table_has_expected_columns(manager_with_model: SessionManager) -> None:
    """All model dimensions, measures, and metrics are exposed as columns."""

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    result = emu.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='commerce' AND table_name='model' ORDER BY ordinal_position"
    )
    columns = [row[0] for row in result.rows]
    # SAMPLE_MODEL_YAML exposes one dim, three measures, and two metrics.
    assert "Customer Country" in columns
    assert "Total Revenue" in columns
    assert "Order Count" in columns
    assert "Grand Total Revenue" in columns
    assert "Revenue per Order" in columns
    assert "Revenue Share" in columns


def test_refresh_is_idempotent(manager_with_model: SessionManager) -> None:
    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    emu.refresh(manager_with_model)
    result = emu.execute(
        "SELECT count(*) FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind='r' AND n.nspname='commerce' AND c.relname='model'"
    )
    assert result.rows[0][0] == 1


def test_information_schema_schemata_hides_main(manager_with_model: SessionManager) -> None:
    """``information_schema.schemata`` must not leak DuckDB's ``main`` schema.

    DuckDB auto-creates a ``main`` schema in every attached database. Tools
    that enumerate schemas through information_schema would otherwise see it
    beside the model schema. The shadow view filters it out while keeping
    the per-model schema visible.
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)

    result = emu.execute("SELECT schema_name FROM information_schema.schemata")
    schemas = {row[0] for row in result.rows}
    assert "commerce" in schemas
    assert "main" not in schemas

    # Catalog-qualified pushdown form (``<db>.information_schema.schemata``)
    # must be rewritten too — Tableau / Dremio emit the three-part name.
    qualified = emu.execute("SELECT schema_name FROM orionbelt.information_schema.schemata")
    assert "main" not in {row[0] for row in qualified.rows}


# Spellings of a system relation Postgres reads as the plain one the rewrites
# match: quoted names, and the brand database in front. The first four reach a shadow view
# (``pg_namespace`` and ``schemata`` hide ``main``); ``pg_proc`` has none.
_SYSTEM_RELATION_SPELLINGS = [
    (plain, spelling)
    for plain, spellings in (
        (
            "pg_catalog.pg_namespace",
            [
                '"pg_catalog"."pg_namespace"',
                'pg_catalog."pg_namespace"',
                "orionbelt.pg_catalog.pg_namespace",
                '"orionbelt"."pg_catalog"."pg_namespace"',
                'orionbelt."pg_catalog".pg_namespace',
                "ORIONBELT.PG_CATALOG.pg_namespace",
            ],
        ),
        ("pg_catalog.pg_class", ['"pg_catalog"."pg_class"', "orionbelt.pg_catalog.pg_class"]),
        ("information_schema.schemata", ['"information_schema"."schemata"']),
        (
            "information_schema.tables",
            ['"orionbelt"."information_schema"."tables"', "orionbelt.information_schema.tables"],
        ),
        ("pg_catalog.pg_proc", ['"orionbelt"."pg_catalog"."pg_proc"']),
    )
    for spelling in spellings
]


@pytest.mark.parametrize(("plain", "spelling"), _SYSTEM_RELATION_SPELLINGS)
def test_a_system_relation_reads_alike_in_every_spelling(
    manager_with_model: SessionManager, plain: str, spelling: str
) -> None:
    """Quotes and the brand database qualifier change nothing (#759)."""

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    sql = "SELECT * FROM {} ORDER BY ALL"
    expected = emu.execute(sql.format(plain)).rows
    assert expected
    assert emu.execute(sql.format(spelling)).rows == expected


@pytest.mark.parametrize(
    "sql",
    [
        # Another database: Postgres refuses a cross-database reference.
        "SELECT * FROM shop.pg_catalog.pg_class",
        # A quoted name keeps its case: Postgres has no ``PG_CATALOG`` schema.
        'SELECT * FROM "PG_CATALOG"."pg_class"',
    ],
)
def test_a_system_relation_postgres_would_not_find_fails(
    manager_with_model: SessionManager, sql: str
) -> None:
    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    with pytest.raises(duckdb.Error):
        emu.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'orionbelt.pg_catalog.x' AS a, '\"pg_catalog\".\"pg_proc\"' AS b",
        "SELECT $$orionbelt.information_schema.tables$$",
        'SELECT $t$"pg_catalog"."pg_proc"$t$',
        "SELECT E'it\\'s orionbelt.pg_catalog.x'",
        "-- don't\nSELECT 'orionbelt.pg_catalog.x'",
        "/* it's */ SELECT 'orionbelt.pg_catalog.x' -- orionbelt.pg_catalog.x",
        "SELECT 1 AS \"it's\", 'orionbelt.pg_catalog.x'",
        'SELECT 1 AS "x orionbelt.pg_catalog.x"',
        "SELECT $é$orionbelt.information_schema.tables$é$",
        "SELECT name'a\\', 'orionbelt.pg_catalog.x'",
    ],
)
def test_names_in_literals_comments_and_other_quoted_names_are_left_alone(sql: str) -> None:
    assert _rewrite_for_duckdb(sql) == sql


# A quote Postgres reads as part of a comment, an escape string, a dollar quote
# or a quoted name, and a ``$`` it reads as part of a name: the name after it is
# still spelled for the rewrites, and not taken for the inside of a string.
@pytest.mark.parametrize(
    "sql",
    [
        "-- don't\nSELECT nspname FROM {} WHERE nspname <> 'x'",
        "/* it's */ SELECT nspname FROM {} WHERE nspname <> 'x'",
        "SELECT E'\\'' AS q, nspname FROM {} WHERE nspname <> 'x'",
        "SELECT $$'$$ AS q, nspname FROM {} WHERE nspname <> 'x'",
        "SELECT nspname AS \"it's\" FROM {} WHERE nspname <> 'x'",
        "SELECT $é$'$é$ AS q, nspname FROM {} WHERE nspname <> 'x'",
        "SELECT nspname AS a$b$c FROM {} WHERE nspname <> 'x'",
    ],
)
def test_a_quote_in_a_comment_or_another_quote_ends_nothing(
    manager_with_model: SessionManager, sql: str
) -> None:
    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    expected = emu.execute(sql.format("pg_catalog.pg_namespace")).rows
    assert expected
    assert emu.execute(sql.format('"pg_catalog"."pg_namespace"')).rows == expected


def test_pg_tables_pg_views_hide_main(manager_with_model: SessionManager) -> None:
    """``pg_tables`` / ``pg_views`` must not expose the ``main`` schema.

    Dremio's Postgres-source connector derives its schema list from the
    ``schemaname`` column of pg_tables/pg_views (``SELECT schemaname FROM
    pg_tables UNION ALL SELECT schemaname FROM pg_views``), NOT from
    pg_namespace or information_schema.schemata. DuckDB's built-in objects
    (``duckdb_*`` / ``sqlite_*``) and OBSL's own shadow views all live in
    ``main``, so without the shadow Dremio shows a spurious ``main`` schema.
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)

    # The exact shape Dremio sends (minus its PG_CATALOG/INFO_SCHEMA/SYS filter).
    result = emu.execute(
        "SELECT schemaname FROM pg_catalog.pg_tables "
        "UNION ALL SELECT schemaname FROM pg_catalog.pg_views"
    )
    schemas = {row[0] for row in result.rows}
    assert "commerce" in schemas
    assert "main" not in schemas

    # Bare (unqualified) forms must be rewritten too.
    bare = emu.execute("SELECT schemaname FROM pg_tables UNION ALL SELECT schemaname FROM pg_views")
    assert "main" not in {row[0] for row in bare.rows}


def test_refresh_drops_stale_models() -> None:
    """A model removed from the SessionManager disappears from the catalog."""

    mgr = SessionManager()
    store = mgr.get_or_create_named("temp_model")
    store.load_model(SAMPLE_MODEL_YAML)
    emu = CatalogEmulator()
    emu.refresh(mgr)
    # Reset SessionManager to empty and refresh.
    empty = SessionManager()
    emu.refresh(empty)
    result = emu.execute("SELECT count(*) FROM pg_catalog.pg_namespace WHERE nspname='temp_model'")
    assert result.rows[0][0] == 0


def test_admin_curated_mode_hides_user_sessions() -> None:
    """In admin-curated mode only curated models surface; scratch sessions don't.

    Transient user sessions (REST clients, the Gradio playground) are seeded
    with the protected model but must not clutter the BI catalog with one
    schema per session id.
    """

    mgr = SessionManager(is_single_model_mode=True)
    mgr.get_or_create_named("commerce").load_model(SAMPLE_MODEL_YAML)
    scratch = mgr.create_session()
    mgr.get_store(scratch.session_id).load_model(SAMPLE_MODEL_YAML)

    emu = CatalogEmulator()
    emu.refresh(mgr)
    result = emu.execute(
        "SELECT nspname FROM pg_catalog.pg_namespace "
        "WHERE nspname NOT IN ('pg_catalog','information_schema','main','temp','pg_temp')"
    )
    schemas = {row[0] for row in result.rows}
    assert "commerce" in schemas
    assert scratch.session_id not in schemas


def test_dynamic_mode_surfaces_user_sessions() -> None:
    """Outside admin-curated mode, REST-loaded user sessions still light up."""

    mgr = SessionManager(is_single_model_mode=False)
    scratch = mgr.create_session()
    mgr.get_store(scratch.session_id).load_model(SAMPLE_MODEL_YAML)

    emu = CatalogEmulator()
    emu.refresh(mgr)
    result = emu.execute(
        f"SELECT count(*) FROM pg_catalog.pg_namespace WHERE nspname='{scratch.session_id}'"
    )
    assert result.rows[0][0] == 1


def test_metrics_metadata_exposes_formula(manager_with_model: SessionManager) -> None:
    """The ``_metrics_metadata`` view must surface a derived metric's expression.

    Regression: the builder read a non-existent ``formula`` attribute (the field
    was renamed to ``expression``), so the column came back empty for every
    metric.
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    result = emu.execute(
        'SELECT name, formula FROM "commerce"."_metrics_metadata" '
        "WHERE name = 'Revenue per Order'"
    )
    assert result.rows, "expected a row for the derived metric"
    assert result.rows[0][1] == "{[Total Revenue]} / {[Order Count]}"


def test_psql_dt_style_query_returns_rows(manager_with_model: SessionManager) -> None:
    """\\dt's actual SQL must surface the model table at <model>.model."""

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    sql = (
        "SELECT n.nspname AS schema, c.relname AS name "
        "FROM pg_catalog.pg_class c "
        "LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r','p','') "
        "AND n.nspname NOT IN ('pg_catalog','information_schema') "
        "ORDER BY 1,2"
    )
    result = emu.execute(sql)
    rows = [(row[0], row[1]) for row in result.rows]
    assert ("commerce", "model") in rows


def test_empty_session_manager_yields_no_tables() -> None:
    emu = CatalogEmulator()
    emu.refresh(SessionManager())
    result = emu.execute("SELECT relname FROM pg_catalog.pg_class WHERE relkind='r'")
    assert result.rows == []


def test_shadow_views_hidden_from_get_tables(
    manager_with_model: SessionManager,
) -> None:
    """Tableau's getTables query lists every visible table/view in the
    schema browser. The shadow views (_obsl_pg_attribute / _obsl_pg_type)
    are implementation details and must not show up there.

    They're created as ``TEMP VIEW`` — DuckDB puts temp objects in a
    catalog where ``pg_class.relnamespace`` is NULL, so the
    ``WHERE nspname NOT IN ('pg_catalog', 'information_schema')`` filter
    in pgjdbc's getTables excludes them (``NULL NOT IN (…)`` is NULL,
    which the WHERE drops).
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    result = emu.execute(
        "SELECT n.nspname, c.relname, c.relkind "
        "FROM pg_catalog.pg_namespace n "
        "JOIN pg_catalog.pg_class c ON (c.relnamespace = n.oid) "
        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
        "AND c.relkind IN ('r', 'v') "
        "ORDER BY 1, 2"
    )
    visible_pairs = {(row[0], row[1]) for row in result.rows}
    # Shadow views must be hidden (TEMP scope → relnamespace IS NULL).
    visible_names = {pair[1] for pair in visible_pairs}
    assert "_obsl_pg_attribute" not in visible_names
    assert "_obsl_pg_type" not in visible_names
    # The user-facing model table is still listed at <schema>.model.
    assert ("commerce", "model") in visible_pairs


def test_pg_attribute_atttypid_returns_real_postgres_oids(
    manager_with_model: SessionManager,
) -> None:
    """Tableau's pgjdbc reads pg_attribute.atttypid to learn each column's
    Postgres OID. DuckDB's native pg_attribute stores DuckDB internal
    type ids (DOUBLE → 23, BIGINT → 14, DATE → 15), which collide with
    different Postgres OIDs (Postgres 23 = INT4). The shadow view +
    rewrite translate to real Postgres OIDs so a JOIN with pg_type works
    and pgjdbc allocates the right-width column reader. Without this
    fix Tableau measures arrive as NULL / 0 because the 8-byte FLOAT8
    wire bytes get parsed as an INT4.
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    result = emu.execute(
        "SELECT a.attname, a.atttypid, t.typname "
        "FROM pg_attribute a "
        "JOIN pg_class c ON a.attrelid = c.oid "
        "JOIN pg_namespace n ON c.relnamespace = n.oid "
        "JOIN pg_type t ON a.atttypid = t.oid "
        "WHERE n.nspname = 'commerce' AND c.relname = 'model' AND a.attnum > 0 "
        "ORDER BY a.attnum"
    )
    by_name = {row[0]: (row[1], row[2]) for row in result.rows}
    # Total Revenue is a measure with DOUBLE backing — must surface as
    # FLOAT8 (OID 701) so pgjdbc allocates an 8-byte Double reader.
    assert by_name["Total Revenue"][0] == 701  # FLOAT8
    assert by_name["Total Revenue"][1] == "float8"
    assert by_name["Order Count"][0] == 20  # INT8 (BIGINT)
    assert by_name["Customer Country"][0] == 25  # TEXT


def test_pg_expandarray_resolves_for_jdbc_get_primary_keys(
    manager_with_model: SessionManager,
) -> None:
    """JDBC's getPrimaryKeys query references ``information_schema._pg_expandarray``.

    DuckDB doesn't ship that helper. We add a stub macro + a SQL
    rewrite that strips the ``information_schema.`` prefix so the
    function resolves. Tableau hit this during connect-check.
    """

    emu = CatalogEmulator()
    emu.refresh(manager_with_model)
    # The shape pgjdbc actually emits — works on a literal array
    # because our virtual tables have no indexes for the FROM side.
    result = emu.execute("SELECT (information_schema._pg_expandarray(ARRAY[1,2,3])).n AS key_seq")
    # Stub returns a STRUCT with NULL fields — only needs to resolve.
    assert list(result.rows[0]) == [None]


def test_catalog_type_uses_default_numeric_data_type() -> None:
    """A numeric measure/metric with no explicit dataType falls back to
    settings.defaultNumericDataType for its catalog column type, matching the
    RowDescription / compiler (issue #116)."""

    from types import SimpleNamespace

    from orionbelt.models.semantic import DataType, Measure, ModelSettings, SemanticModel
    from orionbelt.pgwire.catalog import _measure_sql_type, _metric_sql_type

    governed = SemanticModel(settings=ModelSettings(default_numeric_data_type="decimal(18, 2)"))
    no_dt = Measure(name="m", aggregation="sum", result_type=DataType.FLOAT)
    assert _measure_sql_type(no_dt, governed) == "DECIMAL(18, 2)"
    no_dt_metric = SimpleNamespace(data_type=None)
    assert _metric_sql_type(no_dt_metric, "decimal(18, 2)") == "DECIMAL(18, 2)"
    # Explicit dataType wins over the default.
    explicit = no_dt.model_copy(update={"data_type": "decimal(10, 4)"})
    assert _measure_sql_type(explicit, governed) == "DECIMAL(10, 4)"
    # No default + no dataType -> coarse DOUBLE.
    assert _measure_sql_type(no_dt, SemanticModel()) == "DOUBLE"


class TestSqlalchemyPostgresReflection:
    """The catalog probes SQLAlchemy 1.4's psycopg2 dialect sends.

    Superset runs them on "Test connection" (hstore) and on dataset / SQL Lab
    table reflection (the rest). Each one used to fail the bind.
    """

    def test_hstore_probe_binds(self, manager_with_model: SessionManager) -> None:
        """Sent on every connect. No hstore exists, so no rows, but no error."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT t.oid, typarray FROM pg_type t "
            "JOIN pg_namespace ns ON typnamespace = ns.oid "
            "WHERE typname = 'hstore'"
        )
        assert result.rows == []
        int4 = emu.execute("SELECT typarray FROM pg_type WHERE typname = 'int4'")
        assert int4.rows[0][0] == 1007

    def test_domain_lookup_binds(self, manager_with_model: SessionManager) -> None:
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT t.typname as name, "
            "pg_catalog.format_type(t.typbasetype, t.typtypmod) as attype, "
            "not t.typnotnull as nullable, t.typdefault as default, "
            "pg_catalog.pg_type_is_visible(t.oid) as visible, n.nspname as schema "
            "FROM pg_catalog.pg_type t "
            "LEFT JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
            "WHERE t.typtype = 'd'"
        )
        assert result.rows == []

    def test_constraint_def_accepts_pretty_flag(self, manager_with_model: SessionManager) -> None:
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute("SELECT pg_catalog.pg_get_constraintdef(1, true)")
        assert result.rows == [[None]]

    def test_index_reflection_binds(self, manager_with_model: SessionManager) -> None:
        """``a.attnum = ANY(ix.indkey)`` in an outer join to the attribute shadow."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT i.relname, ix.indisunique, a.attname, c.conrelid, am.amname "
            "FROM pg_class t "
            "join pg_index ix on t.oid = ix.indrelid "
            "join pg_class i on i.oid = ix.indexrelid "
            "left outer join pg_attribute a "
            "on t.oid = a.attrelid and a.attnum = ANY(ix.indkey) "
            "left outer join pg_constraint c on (ix.indrelid = c.conrelid "
            "and ix.indexrelid = c.conindid and c.contype in ('p', 'u', 'x')) "
            "left outer join pg_am am on i.relam = am.oid "
            "WHERE t.relkind IN ('r', 'v', 'f', 'm', 'p') and ix.indisprimary = 'f'"
        )
        assert result.rows == []

    @pytest.mark.parametrize(
        "sql",
        [
            # Part of a larger expression: rewriting would split it.
            "SELECT 1 + a.attnum = ANY(ix.indkey) FROM t",
            "SELECT * FROM t WHERE a.attnum = ANY(ix.indkey) = false",
            # Other columns: ``= ANY`` keeps its NULL outcome.
            "SELECT * FROM t WHERE t.col = ANY(t.arr)",
        ],
    )
    def test_any_rewrite_leaves_other_shapes_alone(self, sql: str) -> None:
        assert _rewrite_for_duckdb(sql) == sql

    def test_any_rewrite_keeps_null_semantics(self, manager_with_model: SessionManager) -> None:
        """``2 = ANY([1, NULL])`` is NULL in Postgres, not false."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT (t.col = ANY(t.arr)) IS NULL FROM (SELECT 2 AS col, [1, NULL] AS arr) t"
        )
        assert result.rows == [[True]]

    def test_identity_details_bind(self, manager_with_model: SessionManager) -> None:
        """Column reflection builds identity details with ``json_build_object``."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute("SELECT json_build_object('always', true, 'start', 1)")
        assert result.rows == [['{"always":true,"start":1}']]

    def test_sql_lab_backend_pid_and_cancel(self, manager_with_model: SessionManager) -> None:
        """SQL Lab reads the PID per query and terminates it to stop one."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        assert emu.execute("SELECT pg_backend_pid()").rows == [[10000]]
        assert emu.execute("SELECT pg_terminate_backend(10000)").rows == [[False]]
        assert emu.execute("SELECT pg_cancel_backend(10000)").rows == [[False]]

    def test_format_type_names_postgres_types(
        self, manager_with_decimal_measure: SessionManager
    ) -> None:
        """SQLAlchemy maps a reflected column's type from this string."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_decimal_measure)
        result = emu.execute(
            "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON a.attrelid = c.oid "
            "WHERE c.relname = 'model' AND a.attnum > 0"
        )
        types = dict(result.rows)
        assert types["Customer Country"] == "text"
        assert types["Total Revenue"] == "numeric(18,2)"
        assert "unknown" not in types.values()


class TestSqlalchemy2Reflection:
    """Probes SQLAlchemy 2.x sends on top of 1.4's, and psycopg 3's type lookup."""

    @pytest.fixture
    def emu(self, manager_with_model: SessionManager) -> CatalogEmulator:
        emulator = CatalogEmulator()
        emulator.refresh(manager_with_model)
        return emulator

    def test_regclass_and_oid_casts_bind(self, emu: CatalogEmulator) -> None:
        result = emu.execute(
            "SELECT CAST(CAST(pg_catalog.pg_get_serial_sequence("
            "CAST(CAST(1 AS REGCLASS) AS TEXT), 'x') AS REGCLASS) AS OID), "
            "CAST('some_table' AS REGCLASS)"
        )
        assert result.rows == [[None, "some_table"]]

    def test_collation_join_binds(self, emu: CatalogEmulator) -> None:
        result = emu.execute(
            "SELECT pg_catalog.pg_collation.collname, pg_catalog.pg_namespace.nspname "
            "FROM pg_catalog.pg_collation JOIN pg_catalog.pg_namespace "
            "ON pg_catalog.pg_namespace.oid = pg_catalog.pg_collation.collnamespace "
            "WHERE pg_catalog.pg_collation_is_visible(pg_catalog.pg_collation.oid)"
        )
        assert result.rows == []

    def test_index_nulls_not_distinct_binds(self, emu: CatalogEmulator) -> None:
        """Postgres 15+ column; we report server_version 15."""
        result = emu.execute(
            "SELECT pg_catalog.pg_index.indnullsnotdistinct FROM pg_catalog.pg_index"
        )
        assert all(row == [False] for row in result.rows)

    def test_opclass_and_inherits_are_empty(self, emu: CatalogEmulator) -> None:
        opclass = emu.execute(
            "SELECT pg_catalog.pg_opclass.oid, pg_catalog.pg_opclass.opcname "
            "FROM pg_catalog.pg_opclass WHERE NOT pg_catalog.pg_opclass.opcdefault"
        )
        inherits = emu.execute(
            "SELECT inhrelid, inhparent FROM pg_catalog.pg_inherits "
            "JOIN pg_catalog.pg_class ON pg_inherits.inhparent = pg_class.oid"
        )
        assert opclass.rows == []
        assert inherits.rows == []

    def test_reloptions_is_an_empty_text_array(self, emu: CatalogEmulator) -> None:
        """psycopg decodes ``text[]`` ``{}`` to ``[]``; pgjdbc still reads ``{}``."""
        result = emu.execute(
            "SELECT relacl, reloptions FROM pg_catalog.pg_class WHERE relname = 'model'"
        )
        assert [c.type_hint for c in result.columns] == ["text_array", "text_array"]
        assert result.rows == [[[], []]]

    @pytest.mark.parametrize(
        ("call", "expected"),
        [
            ("current_setting('default_table_access_method')", "heap"),
            # psycopg 3 binds the name server-side; the router inlines it cast.
            ("current_setting(CAST('default_table_access_method' AS TEXT))", "heap"),
            ("pg_catalog.current_setting('server_version_num')", "150000"),
            # The Postgres row wins over DuckDB's own TimeZone setting.
            ("current_setting('timezone')", "UTC"),
            ("current_setting('no_such_setting', true)", None),
        ],
    )
    def test_current_setting_reads_postgres_settings(
        self, emu: CatalogEmulator, call: str, expected: str | None
    ) -> None:
        assert emu.execute(f"SELECT {call}").rows == [[expected]]

    def test_current_setting_of_a_column_uses_the_callers_row(self, emu: CatalogEmulator) -> None:
        """An unqualified column argument must not bind inside the macro's lookup."""
        result = emu.execute(
            "SELECT name, current_setting(name) FROM pg_settings "
            "WHERE name IN ('server_version', 'server_encoding') ORDER BY name"
        )
        assert result.rows == [["server_encoding", "UTF8"], ["server_version", "15.0"]]

    def test_to_regtype_of_a_column_uses_the_callers_row(self, emu: CatalogEmulator) -> None:
        """Was a multiple-row scalar-subquery error."""
        result = emu.execute(
            "SELECT typname, to_regtype(typname) FROM pg_type "
            "WHERE typname IN ('int4', 'text', 'bool') ORDER BY typname"
        )
        assert result.rows == [["bool", 16], ["int4", 23], ["text", 25]]

    def test_psycopg3_type_lookup(self, emu: CatalogEmulator) -> None:
        """psycopg 3's TypeInfo query: hstore is absent, int4 resolves."""
        query = (
            "SELECT typname AS name, oid, typarray AS array_oid, "
            "oid::regtype::text AS regtype, typdelim AS delimiter "
            "FROM pg_type t WHERE t.oid = to_regtype('{}') ORDER BY t.oid"
        )
        assert emu.execute(query.format("hstore")).rows == []
        assert emu.execute(query.format("int4")).rows == [["int4", 23, 1007, "23", ","]]


class TestTypeNamespaceResolves:
    """``pg_type.typnamespace`` has to point at a namespace that exists.

    DuckDB's ``postgres`` extension enumerates an attached catalog with one
    query that inner-joins ``pg_type.typnamespace`` to ``pg_namespace.oid``.
    An oid with no row behind it is not an error - the join simply matches
    nothing, the whole enumeration comes back empty, and DuckDB reports an
    attached database with no tables in it. Nothing anywhere says why.
    """

    def test_pg_catalog_is_a_namespace(self, manager_with_model: SessionManager) -> None:
        """DuckDB has no ``pg_catalog`` row of its own; Postgres always does."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute("SELECT oid FROM pg_namespace WHERE nspname = 'pg_catalog'")
        assert [row[0] for row in result.rows] == [11]

    def test_every_type_resolves_to_a_namespace(self, manager_with_model: SessionManager) -> None:
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT t.typname, n.nspname FROM pg_type t "
            "JOIN pg_namespace n ON t.typnamespace = n.oid"
        )
        resolved = {row[0]: row[1] for row in result.rows}
        total = emu.execute("SELECT count(*) FROM pg_type").rows[0][0]
        assert len(resolved) == total, "a type's namespace did not resolve"
        assert set(resolved.values()) == {"pg_catalog"}

    def test_the_enumeration_duckdb_actually_sends(
        self, manager_with_model: SessionManager
    ) -> None:
        """Verbatim in shape from the ``postgres`` extension's ATTACH probe.

        The ``type_ns`` join is the one that used to empty the result; the
        rest is here so the test fails for the same reason the extension
        would, rather than for a simplification of it.
        """
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        result = emu.execute(
            "SELECT pg_namespace.oid AS namespace_id, relname, attname, "
            "pg_type.typname AS type_name, attnum, type_ns.nspname AS type_schema "
            "FROM pg_class "
            "JOIN pg_namespace ON relnamespace = pg_namespace.oid "
            "JOIN pg_attribute ON pg_class.oid = pg_attribute.attrelid "
            "JOIN pg_type ON atttypid = pg_type.oid "
            "JOIN pg_namespace type_ns ON pg_type.typnamespace = type_ns.oid "
            "WHERE attnum > 0 AND relkind IN ('r', 'v', 'm', 'f', 'p') "
            "AND pg_namespace.nspname IN ('commerce') AND relname = 'model' "
            "ORDER BY attnum"
        )
        columns = [row[2] for row in result.rows]
        assert "Customer Country" in columns
        assert "Total Revenue" in columns
        assert {row[5] for row in result.rows} == {"pg_catalog"}


def test_the_shadow_pg_attribute_has_one_row_per_column(
    manager_with_decimal_measure: SessionManager,
) -> None:
    """Its types come from joining each row to the column's ``duckdb_columns()``
    row, which must neither drop a column nor repeat one."""
    emu = CatalogEmulator()
    emu.refresh(manager_with_decimal_measure)
    shadow = emu.execute("SELECT count(*) FROM pg_attribute").rows[0][0]
    columns = emu.execute("SELECT count(*) FROM duckdb_columns()").rows[0][0]
    assert shadow == columns > 0


class TestDecimalTypeModifier:
    """``atttypmod`` has to be in Postgres's encoding, not DuckDB's.

    The two disagree and nothing announces it: DuckDB packs a decimal as
    ``precision * 1000 + scale``, Postgres as ``((precision << 16) | scale) + 4``.
    Passing DuckDB's number through is not a wrong number, it is a number in the
    wrong encoding, so a client that decodes it gets a type nobody declared -
    DuckDB's own ``postgres`` extension read 18002 as ``DECIMAL(0, 78)`` and then
    refused every real value with a conversion error naming a perfectly valid
    string.
    """

    @staticmethod
    def _decode(typmod: int) -> tuple[int, int]:
        """Postgres's own numeric typmod decoding."""
        assert typmod > 0, "a declared decimal must carry a modifier"
        packed = typmod - 4
        return (packed >> 16) & 0xFFFF, packed & 0xFFFF

    def test_a_declared_decimal_decodes_to_its_precision_and_scale(
        self, manager_with_decimal_measure: SessionManager
    ) -> None:
        emu = CatalogEmulator()
        emu.refresh(manager_with_decimal_measure)
        result = emu.execute(
            "SELECT a.attname, a.atttypmod FROM pg_attribute a "
            "JOIN pg_class c ON a.attrelid = c.oid "
            "WHERE c.relname = 'model' AND a.attname = 'Total Revenue'"
        )
        assert result.rows, "the decimal measure must be in the catalog"
        assert self._decode(result.rows[0][1]) == (18, 2)

    def test_it_is_not_duckdbs_encoding(self, manager_with_decimal_measure: SessionManager) -> None:
        """The specific wrong value, named so a regression is unmistakable."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_decimal_measure)
        typmod = emu.execute(
            "SELECT a.atttypmod FROM pg_attribute a JOIN pg_class c ON a.attrelid = c.oid "
            "WHERE c.relname = 'model' AND a.attname = 'Total Revenue'"
        ).rows[0][0]
        assert typmod != 18002, "DuckDB's precision*1000+scale reached the wire"
        assert typmod == ((18 << 16) | 2) + 4

    def test_a_non_decimal_column_still_reports_no_modifier(
        self, manager_with_decimal_measure: SessionManager
    ) -> None:
        """-1 means the same thing in both encodings, so it must pass through."""
        emu = CatalogEmulator()
        emu.refresh(manager_with_decimal_measure)
        rows = emu.execute(
            "SELECT a.attname, a.atttypmod FROM pg_attribute a "
            "JOIN pg_class c ON a.attrelid = c.oid "
            "WHERE c.relname = 'model' AND a.attname IN ('Customer Country', 'Order Count')"
        ).rows
        assert len(rows) == 2
        assert all(row[1] == -1 for row in rows), dict(rows)


class TestEveryDataTypeMaps:
    """A sweep over the whole type surface, not the types a fixture happens to use.

    Two defects of the same shape shipped before this existed, and both were
    silent. ``atttypid`` is translated from DuckDB's numbering to Postgres's by
    a CASE whose ``ELSE`` passes the id through unchanged, and ``atttypmod`` by
    another; a type missing from either leaves as a plausible-looking number
    that means something else. DuckDB's TIMESTAMPTZ is 32, which is Postgres's
    ``pg_ddl_command``; its TIMETZ is 34, which is not a type OID at all; and
    DECIMAL's modifier used a different packing entirely.

    None of that was visible because the test models only ever used string,
    int, float and date. So this asserts the property for *every* member of
    ``DataType`` plus decimal, and a new one cannot be added without mapping
    it.
    """

    #: The OIDs the shadow ``pg_type`` declares. An advertised OID outside this
    #: set is one no client can resolve.
    DECLARED_OIDS = frozenset(
        {
            16,
            17,
            18,
            19,
            20,
            21,
            23,
            25,
            26,
            700,
            701,
            1042,
            1043,
            1082,
            1083,
            1114,
            1184,
            1186,
            1266,
            1700,
            2950,
        }
    )

    @staticmethod
    def _probe(sql_types: dict[str, str]) -> list[tuple[str, int, int]]:
        """(label, advertised oid, advertised typmod) for each SQL type.

        Read back through the emulator, so this exercises the ``pg_attribute``
        a client is actually served. Applying the translation expressions
        directly here was the first attempt and it was worth less than it
        looked: it would have caught a wrong CASE, but not a correct CASE that
        the view forgot to apply - which is one of the two defects this class
        exists for.
        """
        emu = CatalogEmulator()
        cols = ", ".join(f'"c{i}" {sql}' for i, sql in enumerate(sql_types.values()))
        emu.execute(f"CREATE TABLE probe ({cols})")
        result = emu.execute(
            "SELECT a.atttypid, a.atttypmod FROM pg_attribute a "
            "JOIN pg_class c ON a.attrelid = c.oid "
            "WHERE c.relname = 'probe' ORDER BY a.attnum"
        )
        return [(label, row[0], row[1]) for label, row in zip(sql_types, result.rows, strict=True)]

    @staticmethod
    def _all_types() -> dict[str, str]:
        from orionbelt.pgwire.catalog import _DATATYPE_TO_DUCKDB

        types = {dt.value: sql for dt, sql in _DATATYPE_TO_DUCKDB.items()}
        types["decimal(18,2)"] = "DECIMAL(18, 2)"
        types["decimal(38,6)"] = "DECIMAL(38, 6)"
        return types

    def test_every_type_advertises_an_oid_the_catalog_declares(self) -> None:
        unknown = {
            label: oid
            for label, oid, _ in self._probe(self._all_types())
            if oid not in self.DECLARED_OIDS
        }
        assert not unknown, (
            f"these types advertise an OID no client can resolve: {unknown}. "
            "Add the mapping to _OID_TRANSLATION_CASE, and the type to the "
            "shadow pg_type if it is not there."
        )

    def test_the_zoned_time_types_specifically(self) -> None:
        """Named, because they were wrong and the wrong values were plausible."""
        by_label = {label: oid for label, oid, _ in self._probe(self._all_types())}
        assert by_label["timestamp_tz"] == 1184, "32 is pg_ddl_command, not timestamptz"
        assert by_label["time_tz"] == 1266, "34 is not a type OID at all"

    def test_no_type_carries_a_modifier_it_should_not(self) -> None:
        """Only decimals declare one; everything else must say -1.

        A non -1 modifier on a type that has none is the decimal defect in its
        general form: a number in an encoding the reader does not share.
        """
        stray = {
            label: mod
            for label, oid, mod in self._probe(self._all_types())
            if mod != -1 and oid != 1700
        }
        assert not stray, f"non-decimal types carrying a type modifier: {stray}"

    def test_a_decimal_modifier_round_trips(self) -> None:
        types = self._all_types()
        probed = {label: mod for label, oid, mod in self._probe(types) if oid == 1700}
        assert len(probed) == 3, "the decimal type and both decimal widths must be probed"
        for label, mod in probed.items():
            precision, scale = ((mod - 4) >> 16) & 0xFFFF, (mod - 4) & 0xFFFF
            expected = types[label][len("DECIMAL(") : -1].split(",")
            assert (precision, scale) == (int(expected[0]), int(expected[1])), label


class TestCatalogIsolation:
    """The catalog connection answers from memory and reaches nothing else.

    Clients send it SQL of their own (catalog probes, BI temp-table checks),
    so it must not read or write files, attach databases, or load
    extensions, and a client must not be able to switch that back on.
    """

    def test_files_are_out_of_reach(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        import duckdb

        source = tmp_path / "outside.txt"
        source.write_text("outside the catalog\n")
        target = tmp_path / "written.csv"
        emu = CatalogEmulator()
        for sql in (
            f"SELECT * FROM read_text('{source}')",
            f"COPY (SELECT 1 AS a) TO '{target}'",
            f"ATTACH '{tmp_path / 'other.duckdb'}' AS other",
        ):
            with pytest.raises(duckdb.Error):
                emu.execute(sql)
        assert not target.exists()
        assert not (tmp_path / "other.duckdb").exists()

    def test_isolation_cannot_be_switched_back_on(self) -> None:
        import duckdb

        emu = CatalogEmulator()
        with pytest.raises(duckdb.Error):
            emu.execute("SET enable_external_access = true")
        with pytest.raises(duckdb.Error):
            emu.execute("SET lock_configuration = false")

    def test_catalog_probes_and_temp_table_cycle_still_work(
        self, manager_with_model: SessionManager
    ) -> None:
        emu = CatalogEmulator()
        emu.refresh(manager_with_model)
        tables = emu.execute("SELECT table_name FROM information_schema.tables")
        assert ("model",) in [tuple(r) for r in tables.rows]
        # The connect check Tableau runs: create, insert, read back, drop.
        emu.execute('CREATE TEMP TABLE "#probe" (a INTEGER)')
        emu.execute('INSERT INTO "#probe" VALUES (1)')
        assert [tuple(r) for r in emu.execute('SELECT a FROM "#probe"').rows] == [(1,)]
        emu.execute('DROP TABLE "#probe"')


@pytest.mark.parametrize(
    ("sql", "duckdb_names", "postgres_names"),
    [
        (
            "SELECT * FROM (SELECT current_database(), n.nspname FROM pg_catalog.pg_namespace n) c",
            ["current_database()", "nspname"],
            ["current_database", "nspname"],
        ),
        ("SELECT count(*) FROM t", ["count_star()"], ["count"]),
        (
            "SELECT pg_catalog.format_type(a.atttypid, a.atttypmod) FROM a",
            ["format_type(a.atttypid, a.atttypmod)"],
            ["format_type"],
        ),
        (
            "SELECT row_number() OVER (ORDER BY a) FROM t",
            ["row_number() OVER (ORDER BY a)"],
            ["row_number"],
        ),
        ("SELECT CAST(a AS text) FROM t", ["CAST(a AS VARCHAR)"], ["CAST(a AS VARCHAR)"]),
        # A measure named like a call, read through SELECT *.
        (
            "SELECT * FROM commerce.model WHERE 1=0",
            ["SUM(Revenue)", "Region"],
            ["SUM(Revenue)", "Region"],
        ),
        # An alias that looks like a call, with an escaped quote.
        ('SELECT lower(x) AS "lower(""x"")" FROM t', ['lower("x")'], ['lower("x")']),
        # A column named like the call beside it.
        (
            'SELECT sum(x), "SUM(Revenue)" FROM t',
            ["sum(x)", "SUM(Revenue)"],
            ["sum", "SUM(Revenue)"],
        ),
        ("SELECT current_database( FROM", ["current_database()"], ["current_database()"]),
        # A column read through a table's wildcard beside a call of the same name.
        (
            "SELECT m.*, SUM(1) OVER () FROM commerce.model m WHERE 1=0",
            ["Region", "SUM(Revenue)", "sum(1) OVER ()"],
            ["Region", "SUM(Revenue)", "sum"],
        ),
        # An unaliased call in a CTE the query does not read.
        (
            "WITH x AS (SELECT sum(1)) SELECT * FROM commerce.model WHERE 1=0",
            ["SUM(Revenue)"],
            ["SUM(Revenue)"],
        ),
        # A CTE the wildcard does read.
        (
            "WITH c AS (SELECT current_database()) SELECT * FROM c",
            ["current_database()"],
            ["current_database"],
        ),
        # Two wildcards: which column is which cannot be followed.
        ("SELECT *, * FROM (SELECT current_database()) c", ["current_database()"] * 2, None),
        # An inner c reading the outer one, not itself (it recursed for ever).
        (
            "WITH c AS (SELECT current_database()) "
            "SELECT * FROM (WITH c AS (SELECT * FROM c) SELECT * FROM c) x",
            ["current_database()"],
            ["current_database"],
        ),
        # A name an alias list gives, on a subquery and on a CTE.
        (
            "SELECT * FROM (SELECT current_database() FROM pg_catalog.pg_class) "
            'AS c("current_database()")',
            ["current_database()"],
            ["current_database()"],
        ),
        (
            'WITH c("current_database()") AS (SELECT current_database()) SELECT * FROM c',
            ["current_database()"],
            ["current_database()"],
        ),
        # A list naming the first column only.
        (
            "SELECT * FROM (SELECT current_database(), current_schema()) AS c(db)",
            ["db", "current_schema()"],
            ["db", "current_schema"],
        ),
    ],
)
def test_only_an_unaliased_function_call_is_named_as_postgres_names_it(
    sql: str, duckdb_names: list[str], postgres_names: list[str] | None
) -> None:
    """Postgres names an unaliased function call after the function, DuckDB by
    its text, which pgjdbc 42.7.5's getColumns() could not find. A name alone
    cannot tell a call from a column named like one, so the query decides."""
    assert _postgres_column_names(duckdb_names, sql) == (postgres_names or duckdb_names)


def test_a_measure_named_like_a_call_keeps_its_name_in_a_probe() -> None:
    """A zero-row probe of the model table reported ``SUM(Revenue)`` as ``sum``."""
    yaml = SAMPLE_MODEL_YAML.replace("Total Revenue", "SUM(Revenue)")
    manager = SessionManager()
    manager.get_or_create_named("commerce").load_model(yaml)
    emu = CatalogEmulator()
    emu.refresh(manager)

    for probe in (
        'SELECT * FROM "commerce"."model" WHERE 1=0',
        'SELECT m.*, SUM(1) OVER () FROM "commerce"."model" m WHERE 1=0',
    ):
        names = [column.name for column in emu.execute(probe).columns]
        assert "SUM(Revenue)" in names, (probe, names)


def test_a_nested_cte_reading_the_outer_one_runs(manager_with_model: SessionManager) -> None:
    """Resolved in its scope, ``WITH c AS (SELECT * FROM c)`` reads the outer
    ``c``; one map of every CTE made it read itself, until the recursion limit."""
    emu = CatalogEmulator()
    emu.refresh(manager_with_model)

    result = emu.execute(
        "WITH c AS (SELECT current_database()) "
        "SELECT * FROM (WITH c AS (SELECT * FROM c) SELECT * FROM c) x"
    )

    assert [column.name for column in result.columns] == ["current_database"]
