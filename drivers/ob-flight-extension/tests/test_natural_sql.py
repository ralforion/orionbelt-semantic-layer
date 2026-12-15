# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""End-to-end smoke tests for the Flight natural-SQL surface.

Tests use the real OrionBelt parser/compiler/translator but mock the
SessionManager so no warehouse round-trip happens. Covers:

* virtual table listed in catalog
* CMD_GET_COLUMNS returns dim/measure/metric labels
* Semantic QL → translated → compiled (no DB)
* raw SQL rejected when flag off
* GROUP BY silently ignored in semantic mode
* measure reference in WHERE routed to HAVING

Spec: design/PLAN_flight_natural_sql.md.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pyarrow as pa
import pytest
from orionbelt.compiler.fanout import FanoutError
from orionbelt.dialect.base import UnsupportedAggregationError
from orionbelt.models.semantic import DataType, Measure
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import gap_log
from orionbelt.service.compilation_cache import CompilationCache
from pyarrow import flight

from ob_flight.catalog import (
    model_to_flight_infos,
    model_to_virtual_table_schema,
)
from ob_flight.flight_sql import build_columns_table, build_tables_table
from ob_flight.server import OBFlightServer
from ob_flight.server_execution import semantic_result_schema

# Inline a small OBML model — independent of the main project's fixtures.
_MODEL_YAML = """\
version: 1.0
dataObjects:
  Customers:
    code: CUSTOMERS
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Customer ID:
        code: CUSTOMER_ID
        abstractType: string
      Country:
        code: COUNTRY
        abstractType: string
  Orders:
    code: ORDERS
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Order ID:
        code: ORDER_ID
        abstractType: string
      Order Customer ID:
        code: CUSTOMER_ID
        abstractType: string
      Amount:
        code: AMOUNT
        abstractType: float
        numClass: additive
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer ID]
        columnsTo: [Customer ID]
dimensions:
  Customer Country:
    dataObject: Customers
    column: Country
    resultType: string
measures:
  Total Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: sum
"""


@pytest.fixture
def model():
    loader = TrackedLoader()
    raw, source_map = loader.load_string(_MODEL_YAML)
    resolver = ReferenceResolver()
    m, result = resolver.resolve(raw, source_map)
    assert result.valid
    # The server stamps _ob_model_id on the model after pulling it from
    # the SessionManager — mirror that here so the virtual-table name
    # resolver returns the BI-friendly default the tests expect.
    m.__dict__["_ob_model_id"] = "sample_model"
    return m


def _make_server(model: object) -> OBFlightServer:
    """Build a server with a SessionManager mock that returns ``model``.

    The mock returns ``model_id="sample_model"`` so the server's
    ``_get_model`` stamps the same virtual-table id the fixture uses.

    No governance kwargs: v2.4.0+ removed the FLIGHT_ALLOW_* flags. Raw
    SQL is always rejected; write operations are always rejected;
    catalog queries are always routed to model-backed responses.
    """
    store = MagicMock()
    store.list_models.return_value = [MagicMock(model_id="sample_model")]
    store.get_model.return_value = model
    store.perspective_for.return_value = None  # a session in no perspective
    mgr = MagicMock()
    mgr.compilation_cache = CompilationCache()
    mgr.get_store.return_value = store

    # Avoid binding a real gRPC socket — the tests only exercise the
    # translation/classification methods.
    server = OBFlightServer.__new__(OBFlightServer)
    server._session_manager = mgr
    server._default_dialect = "duckdb"
    server._batch_size = 1024
    import threading

    server._lock = threading.Lock()
    server._pending = {}
    server._prepared = {}
    server._pending_ttl = 300
    server._cache = None
    server._cache_config = None
    return server


# --- catalog ------------------------------------------------------------------


class TestVirtualTableInCatalog:
    def test_virtual_table_is_first_entry(self, model) -> None:
        infos = model_to_flight_infos(model, "default")
        assert infos[0].descriptor.path[-1] == b"sample_model"

    def test_data_objects_hidden(self, model) -> None:
        """Data objects are never exposed in v2.4.0 — the virtual table is
        the only queryable surface."""
        infos = model_to_flight_infos(model, "default")
        labels = {info.descriptor.path[-1] for info in infos}
        assert b"Customers" not in labels
        assert b"Orders" not in labels

    def test_virtual_table_schema_lists_dims_and_measures(self, model) -> None:
        schema = model_to_virtual_table_schema(model)
        names = [f.name for f in schema]
        assert "Customer Country" in names
        assert "Total Revenue" in names


class TestBuildTablesTable:
    def test_lists_virtual_table_first(self, model) -> None:
        t = build_tables_table(model)
        table_names = t.column("table_name").to_pylist()
        # v2.5.0 layout: data virtual table is literal ``"model"``,
        # mirrors pgwire's ``orionbelt.<schema>.model``.
        assert table_names[0] == "model"
        # v2.4.0+: data objects are never exposed.
        assert "Customers" not in table_names
        assert "Orders" not in table_names

    def test_metadata_views_have_view_type(self, model) -> None:
        t = build_tables_table(model)
        rows = list(
            zip(
                t.column("table_name").to_pylist(),
                t.column("table_type").to_pylist(),
                strict=True,
            )
        )
        for name, type_ in rows:
            if name in {"dimensions", "measures", "metrics"}:
                assert type_ == "VIEW"

    def test_catalog_name_is_orionbelt(self, model) -> None:
        """v2.5.0 layout: a single ``orionbelt`` catalog regardless of
        how many models are loaded. Models surface as schemas, not as
        catalogs — see ``test_db_schema_name_follows_stamped_model_id``.
        """
        model.__dict__["_ob_model_id"] = "commerce"
        t = build_tables_table(model)
        catalogs = set(t.column("catalog_name").to_pylist())
        assert catalogs == {"orionbelt"}, catalogs

    def test_db_schema_name_follows_stamped_model_id(self, model) -> None:
        """v2.5.0 layout: the model name surfaces as the
        ``db_schema_name`` so BI clients render the tree as
        ``orionbelt > <model_name> > model``. ``_ob_model_id`` is the
        per-model stamp set by the server's ``_stamp_model``.
        """
        model.__dict__["_ob_model_id"] = "commerce"
        t = build_tables_table(model)
        schemas = set(t.column("db_schema_name").to_pylist())
        assert schemas == {"commerce"}, schemas


class TestBuildColumnsTable:
    def test_includes_dim_and_measure(self, model) -> None:
        t = build_columns_table(model)
        cols = t.column("column_name").to_pylist()
        assert "Customer Country" in cols
        assert "Total Revenue" in cols

    def test_data_object_columns_hidden(self, model) -> None:
        """v2.4.0+: data-object physical columns are never exposed."""
        t = build_columns_table(model)
        tables = set(t.column("table_name").to_pylist())
        assert "Customers" not in tables
        assert "Orders" not in tables


# --- translator + governance --------------------------------------------------


class TestClassifySQL:
    def test_virtual_table_is_semantic(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model', model
        )
        assert mode == "semantic"

    def test_data_object_label_rejected(self, model) -> None:
        """v2.4.0+: FROM <data-object-label> is no longer a distinct mode —
        it rejects as raw."""
        server = _make_server(model)
        mode = server._classify_sql('SELECT * FROM "Customers"', model)
        assert mode == "rejected"

    def test_raw_target_rejected(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql("SELECT 1 FROM other_thing", model)
        assert mode == "rejected"

    def test_information_schema_is_catalog(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql("SELECT * FROM information_schema.tables", model)
        assert mode == "catalog"

    def test_pg_catalog_is_catalog(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql("SELECT * FROM pg_catalog.pg_class", model)
        assert mode == "catalog"

    def test_scalar_probe_wrapping_catalog_subquery_is_not_catalog(self, model) -> None:
        # A top-level no-FROM scalar probe whose *subquery* selects from
        # information_schema must not be misrouted to catalog mode by a
        # recursive FROM lookup — only the statement's own FROM counts.
        server = _make_server(model)
        mode = server._classify_sql("SELECT EXISTS(SELECT 1 FROM information_schema.tables)", model)
        assert mode != "catalog"

    def test_show_tables_is_catalog(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql("SHOW TABLES", model)
        assert mode == "catalog"

    def test_describe_is_catalog(self, model) -> None:
        server = _make_server(model)
        mode = server._classify_sql("DESCRIBE sample_model", model)
        assert mode == "catalog"

    def test_select_one_is_catalog(self, model) -> None:
        """Bare SELECT 1 — connectivity probe, never reaches warehouse."""
        server = _make_server(model)
        assert server._classify_sql("SELECT 1", model) == "catalog"

    def test_select_version_is_catalog(self, model) -> None:
        server = _make_server(model)
        assert server._classify_sql("SELECT version()", model) == "catalog"

    def test_metadata_view_is_catalog(self, model) -> None:
        """`SELECT * FROM _<kind>_metadata` → introspection rows (catalog mode)."""
        server = _make_server(model)
        assert server._classify_sql("SELECT * FROM _dimensions_metadata", model) == "catalog"
        assert server._classify_sql("SELECT * FROM _measures_metadata", model) == "catalog"
        assert server._classify_sql("SELECT * FROM _metrics_metadata", model) == "catalog"

    def test_label_view_is_semantic(self, model) -> None:
        """`SELECT "X" FROM _<kind>` → compiled through the semantic pipeline."""
        server = _make_server(model)
        assert (
            server._classify_sql('SELECT "Customer Country" FROM dimensions', model) == "semantic"
        )
        assert server._classify_sql('SELECT "Total Revenue" FROM measures', model) == "semantic"

    def test_no_from_with_known_columns_is_semantic(self, model) -> None:
        """SELECT "dim", "measure" without FROM resolves to the implicit model."""
        server = _make_server(model)
        sql = 'SELECT "Customer Country", "Total Revenue"'
        assert server._classify_sql(sql, model) == "semantic"

    def test_no_from_with_unknown_columns_is_rejected(self, model) -> None:
        """Unknown identifiers without FROM don't silently route to semantic."""
        server = _make_server(model)
        assert server._classify_sql('SELECT "nope", "also_nope"', model) == "rejected"


class TestPrepareSQL:
    def test_semantic_compiles(self, model) -> None:
        server = _make_server(model)
        sql, dialect, _m, schema, mode, _cache = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model'
        )
        assert mode == "semantic"
        assert "SELECT" in sql.upper()
        assert dialect == "duckdb"
        assert schema is not None
        names = [f.name for f in schema]
        assert "Customer Country" in names
        assert "Total Revenue" in names

    def test_repeated_semantic_query_hits_the_compilation_cache(self, model) -> None:
        server = _make_server(model)
        server._session_manager.compilation_cache = CompilationCache(max_entries=10)
        sql = 'SELECT "Customer Country", "Total Revenue" FROM sample_model'
        first = server._prepare_sql(sql)[0]
        second = server._prepare_sql(sql)[0]
        stats = server._session_manager.compilation_cache.stats()
        assert second == first
        assert (stats.misses, stats.hits) == (1, 1)

    def test_semantic_group_by_ignored(self, model) -> None:
        server = _make_server(model)
        sql, *_ = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model '
            'GROUP BY "Customer Country"'
        )
        # The translator silently drops the explicit GROUP BY and the
        # planner re-injects it from the SELECT dims.
        assert "GROUP BY" in sql.upper()

    def test_semantic_measure_in_where_routes_to_having(self, model) -> None:
        server = _make_server(model)
        sql, *_ = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model '
            'WHERE "Total Revenue" > 1000'
        )
        assert "HAVING" in sql.upper()

    def test_raw_sql_always_rejected(self, model) -> None:
        """No flag to bypass — raw SQL never reaches the warehouse."""
        server = _make_server(model)
        with pytest.raises(flight.FlightServerError, match="RAW_SQL_REJECTED"):
            server._prepare_sql("SELECT * FROM warehouse_only_table")

    def test_data_object_label_always_rejected(self, model) -> None:
        """v2.4.0+: FROM-<data-object-label> rejects, no flag to enable it."""
        server = _make_server(model)
        with pytest.raises(flight.FlightServerError, match="RAW_SQL_REJECTED"):
            server._prepare_sql('SELECT * FROM "Customers"')

    def test_translator_error_surfaces_as_flight_error(self, model) -> None:
        server = _make_server(model)
        with pytest.raises(
            flight.FlightServerError, match="OrionBelt Semantic QL translation failed"
        ):
            server._prepare_sql('SELECT "Bogus" FROM sample_model')

    def test_catalog_query_routes_to_catalog_mode(self, model) -> None:
        """information_schema / SHOW / DESCRIBE return mode=catalog."""
        server = _make_server(model)
        _sql, _d, _m, _schema, mode, _cache = server._prepare_sql(
            "SELECT * FROM information_schema.tables"
        )
        assert mode == "catalog"

    def test_show_tables_routes_to_catalog_mode(self, model) -> None:
        server = _make_server(model)
        _sql, _d, _m, _schema, mode, _cache = server._prepare_sql("SHOW TABLES")
        assert mode == "catalog"


class TestCompiledSQLRunsAsCompiled:
    """Flight runs the SQL the compiler wrote, as REST does.

    It used to replace each quoted data object name in the compiled SQL with
    the object's code, unquoted: a file path became ``AS /data/orders.parquet``
    and a result column named like a data object lost its name.
    """

    @staticmethod
    def _model(yaml: str) -> Any:
        raw, source_map = TrackedLoader().load_string(yaml)
        m, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        return m

    def test_a_data_object_reading_a_file(self, tmp_path: Any) -> None:
        import duckdb

        path = tmp_path / "orders.parquet"
        duckdb.sql(
            "COPY (SELECT * FROM (VALUES (1, 'c0', 1.0), (2, 'c0', 2.0), (3, 'c1', 7.0)) "
            f"t(id, cust, amount)) TO '{path}' (FORMAT parquet)"
        )
        model = self._model(
            f"""\
version: 1.0
dataObjects:
  Orders:
    code: {path}
    schema: ""
    columns:
      Order Id: {{code: id, abstractType: int}}
      Order Customer: {{code: cust, abstractType: string}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Customer: {{dataObject: Orders, column: Order Customer, resultType: string}}
measures:
  Revenue:
    columns: [{{dataObject: Orders, column: Amount}}]
    resultType: float
    aggregation: sum
"""
        )
        server = _make_server(model)
        sql, *_ = server._prepare_sql('SELECT "Customer", "Revenue" FROM sample_model')

        assert 'AS "Orders"' in sql
        rows = duckdb.connect().execute(sql + " ORDER BY 1").fetchall()
        assert rows == [("c0", 3.0), ("c1", 7.0)]

    def test_a_result_column_named_like_a_data_object(self) -> None:
        import duckdb

        model = self._model(
            """\
version: 1.0
dataObjects:
  Orders:
    code: orders
    schema: main
    columns:
      Order Id: {code: id, abstractType: int}
      Order Customer: {code: cust, abstractType: string}
dimensions:
  Customer: {dataObject: Orders, column: Order Customer, resultType: string}
measures:
  Orders:
    columns: [{dataObject: Orders, column: Order Id}]
    resultType: int
    aggregation: count
"""
        )
        server = _make_server(model)
        sql, _dialect, _m, schema, *_ = server._prepare_sql(
            'SELECT "Customer", "Orders" FROM sample_model'
        )

        con = duckdb.connect()
        con.execute(
            "CREATE TABLE orders AS "
            "SELECT * FROM (VALUES (1, 'c0'), (2, 'c0'), (3, 'c1')) t(id, cust)"
        )
        result = con.execute(sql + " ORDER BY 1")
        assert [d[0] for d in result.description] == [f.name for f in schema]
        assert result.fetchall() == [("c0", 2), ("c1", 1)]


class TestWriteOperationBlocking:
    """v2.4.0+: DDL / DML / TCL never reach the warehouse."""

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO sample_model VALUES (1)",
            "UPDATE \"Customers\" SET name = 'x'",
            'DELETE FROM "Customers"',
            "DROP TABLE sample_model",
            "CREATE TABLE x (a INT)",
            "ALTER TABLE x ADD COLUMN b INT",
            "TRUNCATE TABLE x",
        ],
    )
    def test_write_operations_rejected(self, model, sql: str) -> None:
        server = _make_server(model)
        with pytest.raises(flight.FlightServerError, match="WRITE_OPERATION_REJECTED"):
            server._prepare_sql(sql)


class TestCatalogHandling:
    """Catalog queries answered from the model — never touch the warehouse."""

    def test_show_tables_lists_virtual_table(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SHOW TABLES", model)
        # v2.5.0 layout: data virtual table is the literal "model" (not
        # the model name itself, which is now the schema).
        names = table.column("table_name").to_pylist()
        assert "model" in names

    def test_information_schema_tables_returns_data(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT * FROM information_schema.tables", model)
        assert "table_name" in [f.name for f in table.schema]
        # v2.5.0 layout: virtual table is "model" (the model name is the schema).
        assert "model" in table.column("table_name").to_pylist()

    def test_information_schema_columns_returns_data(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT * FROM information_schema.columns", model)
        cols = table.column("column_name").to_pylist()
        assert "Customer Country" in cols
        assert "Total Revenue" in cols

    def test_scalar_probe_wrapping_catalog_subquery_is_not_tables_listing(self, model) -> None:
        # The subquery's information_schema FROM must not leak into a top-level
        # no-FROM probe and turn it into the full tables listing.
        server = _make_server(model)
        table = server._handle_catalog_sql(
            "SELECT EXISTS(SELECT 1 FROM information_schema.tables)", model
        )
        assert "table_name" not in [f.name for f in table.schema]

    def test_select_one_returns_canned_value(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT 1", model)
        # SELECT 1 → one row, one column, value "1"
        assert table.num_rows == 1

    def test_select_version_returns_obsl_brand(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT version()", model)
        values = table.column(0).to_pylist()
        assert any("OrionBelt" in v for v in values)

    def test_select_current_schema(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT current_schema()", model)
        assert table.num_rows == 1

    def test_select_dimensions_metadata_virtual_table(self, model) -> None:
        server = _make_server(model)
        table = server._handle_catalog_sql("SELECT * FROM _dimensions_metadata", model)
        # _dimensions_metadata view — should contain the model's dim names
        names = table.column("name").to_pylist()
        assert "Customer Country" in names

    def test_unknown_probe_returns_empty(self, model) -> None:
        server = _make_server(model)
        # Made-up system function — never seen
        table = server._handle_catalog_sql("SELECT some_unknown_func()", model)
        assert table.num_rows == 1  # but value is empty string
        assert table.column(0)[0].as_py() == ""


class TestSchemaProbeShortcut:
    def test_semantic_query_returns_arrow_schema_without_db(self, model) -> None:
        server = _make_server(model)
        _sql, _d, _m, schema, _mode, _cache = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model '
            "WHERE \"Customer Country\" = 'US'"
        )
        # Result schema should be inferred from the model — no DB needed.
        assert schema is not None
        assert schema.field(0).name == "Customer Country"
        assert schema.field(1).name == "Total Revenue"

    def test_rollup_adds_grouping_flag_columns(self, model) -> None:
        server = _make_server(model)
        _sql, _d, _m, schema, _mode, _cache = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM sample_model WITH ROLLUP'
        )
        assert schema is not None
        names = [f.name for f in schema]
        assert "_g_Customer Country" in names


def _sum_measure(data_type: str | None = None) -> Measure:
    """A ``float`` sum over no column, typed by its declarations alone."""
    return Measure(name="m", aggregation="sum", result_type=DataType.FLOAT, data_type=data_type)


class TestSemanticResultSchemaDecimals:
    """A governed DECIMAL measure/metric is advertised as an exact Arrow decimal
    so the FlightInfo schema matches the high-precision value the stream carries
    (issue #136), sourced from the declared ``dataType`` like pgwire (#116)."""

    def _query(self, measures: list[str]) -> SimpleNamespace:
        return SimpleNamespace(
            select=SimpleNamespace(dimensions=["Region"], measures=measures),
            grouping=None,
        )

    def _model(self, **kw: Any) -> SimpleNamespace:
        dim = SimpleNamespace(result_type=SimpleNamespace(value="string"))
        measures = kw.get("measures", {})
        return SimpleNamespace(
            dimensions={"Region": dim},
            measures=measures,
            # A real model exposes both: ``effective_measures`` adds the
            # synthesized counts to the declared ones, and it is what resolves
            # a measure label - the declared-only map does not know a count
            # exists. The double carried only ``measures``, so it agreed with
            # code that looked in the wrong place.
            effective_measures=measures,
            metrics=kw.get("metrics", {}),
            settings=SimpleNamespace(default_numeric_data_type=kw.get("default_numeric_data_type")),
        )

    def test_declared_decimal_measure_advertised_as_decimal(self) -> None:
        model = self._model(measures={"Revenue": _sum_measure(data_type="decimal(18, 2)")})
        schema = semantic_result_schema(None, self._query(["Revenue"]), model)
        assert schema.field("Revenue").type == pa.decimal128(18, 2)

    def test_float_measure_stays_double(self) -> None:
        model = self._model(measures={"Ratio": _sum_measure()})
        schema = semantic_result_schema(None, self._query(["Ratio"]), model)
        assert schema.field("Ratio").type == pa.float64()

    def test_declared_decimal_metric_advertised_as_decimal(self) -> None:
        model = self._model(
            metrics={
                "Margin": SimpleNamespace(
                    data_type="decimal(30, 4)",
                    result_type=SimpleNamespace(value="float"),
                )
            }
        )
        schema = semantic_result_schema(None, self._query(["Margin"]), model)
        assert schema.field("Margin").type == pa.decimal128(30, 4)

    def test_default_numeric_data_type_fallback(self) -> None:
        model = self._model(
            measures={"Amount": _sum_measure()},
            default_numeric_data_type="decimal(12, 3)",
        )
        schema = semantic_result_schema(None, self._query(["Amount"]), model)
        assert schema.field("Amount").type == pa.decimal128(12, 3)

    def test_declared_precision_beyond_arrow_limit_degrades_to_float(self) -> None:
        # OBML permits precisions wider than Arrow's decimal256 max (76); such a
        # declared type must degrade to float64, not raise during FlightInfo
        # schema construction (issue #136 P2b).
        model = self._model(measures={"Huge": _sum_measure(data_type="decimal(100, 2)")})
        schema = semantic_result_schema(None, self._query(["Huge"]), model)
        assert schema.field("Huge").type == pa.float64()


class TestSemanticResultSchemaRawFields:
    """A raw field's column is advertised under the name its SQL gives it:
    without the dot on BigQuery, or the stream contradicts the schema ("endpoint
    0 returned inconsistent schema"). An orionbelt that takes no dialect is
    asked without one."""

    MODEL = """
version: 1.0
dataObjects:
  Events:
    code: events
    columns:
      Event ID: {code: id, abstractType: string, primaryKey: true}
      At: {code: at_tz, abstractType: timestamp_tz}
"""

    def _schema(self, dialect: str) -> pa.Schema:
        from orionbelt.models.query import QueryObject

        raw, source_map = TrackedLoader().load_string(self.MODEL)
        model, result = ReferenceResolver().resolve(raw, source_map)
        assert result.valid, result.errors
        query = QueryObject.model_validate({"select": {"fields": ["Events.At"]}})
        return semantic_result_schema(None, query, model, dialect=dialect)

    def test_bigquery_names_the_column_without_the_dot(self) -> None:
        schema = self._schema("bigquery")
        assert schema.names == ["Events__At"]
        assert schema.field(0).type.tz is not None

    def test_another_engine_keeps_the_reference(self) -> None:
        assert self._schema("duckdb").names == ["Events.At"]

    def test_an_earlier_orionbelt_is_asked_without_a_dialect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from orionbelt.service import result_schema

        declared = result_schema.declared_result_schema

        def earlier(query: Any, model: Any, zone: str | None = None) -> pa.Schema:
            return declared(query, model, zone)

        monkeypatch.setattr(result_schema, "declared_result_schema", earlier)
        assert self._schema("duckdb").names == ["Events.At"]


class _Context:
    """A call context whose routing middleware selects ``model``, as the header does."""

    def __init__(self, model: str) -> None:
        self._middleware = SimpleNamespace(selected_model=model)

    def get_middleware(self, key: str) -> Any:
        return self._middleware


def _make_multi_model_server(*names: str) -> OBFlightServer:
    """A server over a real SessionManager holding one model per name."""
    from orionbelt.service.session_manager import SessionManager

    mgr = SessionManager()
    for name in names:
        mgr.get_or_create_named(name).load_model(_MODEL_YAML)
    server = _make_server(None)
    server._session_manager = mgr
    return server


def _values(table: pa.Table) -> set[Any]:
    return {value for column in table.columns for value in column.to_pylist()}


class TestAnotherModelNamed:
    """A connection reads only the model its header selects (#752)."""

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "Customer Country" FROM shop',
            'SELECT "Customer Country" FROM shop.model',
            'SELECT "Customer Country" FROM shop."model"',
            'SELECT "Customer Country" FROM "orionbelt"."shop"."model"',
            'SELECT "Customer Country" FROM shop.measures',
            "SELECT * FROM shop._measures_metadata",
            'SELECT * FROM "orionbelt"."shop"."_measures_metadata"',
            "DESCRIBE shop",
            "SHOW COLUMNS FROM shop",
            "SHOW COLUMNS FROM model IN shop",
            "SHOW COLUMNS FROM model FROM shop",
            'DESCRIBE "orionbelt" . "shop" . "model"',
            "DESCRIBE orionbelt . shop . model",
            "SHOW TABLES FROM orionbelt.shop",
            "SELECT * FROM commerce.measures JOIN shop.measures ON 1 = 1",
            "DESCRIBE TABLE shop.model TYPE = COLUMNS",
            "DESCRIBE shop.model 'Customer%'",
            "DESCRIBE EXTENDED shop",
            "DESCRIBE FORMATTED shop.model",
            "SHOW COLUMNS FROM model IN orionbelt.shop",
        ],
    )
    def test_a_statement_naming_another_model_is_refused(self, sql: str) -> None:
        server = _make_multi_model_server("commerce", "shop")
        with pytest.raises(flight.FlightServerError, match=r"MODEL_MISMATCH.*'shop'"):
            server._prepare_sql(sql, context=_Context("commerce"))

    @pytest.mark.parametrize(
        "sql",
        [
            "SHOW TABLES",
            "SHOW COLUMNS FROM model",
            "SHOW COLUMNS FROM model IN commerce",
            "SHOW COLUMNS FROM model LIKE 'shop%'",
            'DESCRIBE "orionbelt" . "commerce" . "model"',
            "DESCRIBE commerce",
            "DESCRIBE TABLE commerce.model TYPE = COLUMNS",
            "DESCRIBE commerce.model 'Customer%'",
            "DESCRIBE EXTENDED commerce",
        ],
    )
    def test_a_catalog_statement_on_the_connected_model_answers(self, sql: str) -> None:
        server = _make_multi_model_server("commerce", "shop")
        _sql, _d, model, _s, mode, _c = server._prepare_sql(sql, context=_Context("commerce"))
        assert mode == "catalog"
        assert model._ob_model_id == "commerce"

    @pytest.mark.parametrize(
        ("sql", "named"),
        [
            ("DESCRIBE date", "date"),
            ("DESCRIBE text", "text"),
            ("SHOW COLUMNS FROM model IN date", "date"),
            ("SHOW TABLES FROM orionbelt.date", "date"),
            ('DESCRIBE "orionbelt" . "text" . "model"', "text"),
        ],
    )
    def test_a_model_named_after_a_keyword_is_refused(self, sql: str, named: str) -> None:
        server = _make_multi_model_server("commerce", "date", "text")
        with pytest.raises(flight.FlightServerError, match=rf"MODEL_MISMATCH.*'{named}'"):
            server._prepare_sql(sql, context=_Context("commerce"))

    @pytest.mark.parametrize(
        "sql",
        [
            "DESCRIBE commerce.measures",
            "SHOW COLUMNS FROM commerce.measures",
            "SHOW COLUMNS FROM measures IN commerce",
            'DESCRIBE "orionbelt"."commerce"."dimensions"',
        ],
    )
    def test_a_view_qualified_by_the_connected_model_answers(self, sql: str) -> None:
        """A view qualified by the connected model is its view, not another model."""
        server = _make_multi_model_server("commerce", "shop")
        _sql, _d, model, _s, mode, _c = server._prepare_sql(sql, context=_Context("commerce"))
        assert mode == "catalog"
        assert model._ob_model_id == "commerce"

    def test_the_connected_model_is_read_as_before(self) -> None:
        server = _make_multi_model_server("commerce", "shop")
        context = _Context("commerce")
        _sql, _d, _m, schema, mode, _c = server._prepare_sql(
            'SELECT "Customer Country", "Total Revenue" FROM commerce', context=context
        )
        assert mode == "semantic"
        assert "Total Revenue" in schema.names
        prepared, _d, model, _s, mode, _c = server._prepare_sql(
            "SELECT * FROM commerce._measures_metadata", context=context
        )
        assert mode == "catalog"
        assert "Total Revenue" in _values(server._handle_catalog_sql(prepared, model))

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "Customer Country" FROM commerce WHERE EXISTS (SELECT 1 FROM "Customers")',
            'SELECT "Customer Country" FROM measures',
        ],
    )
    def test_a_subquery_or_view_name_is_not_a_model(self, sql: str) -> None:
        """A data object in a subquery, or a label view, may share a model's name."""
        from ob_flight.server_execution import other_model_named

        server = _make_multi_model_server("commerce", "customers", "measures")
        own = server._get_model(_Context("commerce"))[0]
        assert other_model_named(server, sql, own) is None


class TestGapLog:
    """A refused query is kept in the gap log, as REST and pgwire keep it."""

    @pytest.fixture(autouse=True)
    def _names_mode(self) -> Iterator[None]:
        gap_log.configure(gap_log.GAP_NAMES, 100)
        yield
        gap_log.configure(gap_log.GAP_OFF, 1)

    @staticmethod
    def _refused(server: OBFlightServer, sql: str) -> list[gap_log.GapRecord]:
        with pytest.raises(flight.FlightServerError):
            server._prepare_sql(sql)
        return gap_log.read("sample_model", caller=None, see_all=True)

    @pytest.mark.parametrize(
        ("sql", "code", "subject"),
        [
            ('SELECT "Bogus" FROM sample_model', "UNKNOWN_SELECT_ITEM", "Bogus"),
            (
                'SELECT "Customer Country", "Total Revenue" FROM sample_model WHERE "Nope" = 1',
                "UNKNOWN_FILTER_FIELD",
                "Nope",
            ),
        ],
    )
    def test_an_obsql_refusal(self, model, sql: str, code: str, subject: str) -> None:
        [record] = self._refused(_make_server(model), sql)
        assert (record.code, record.subject, record.surface) == (code, subject, "flight")

    def test_an_obml_refusal_keeps_what_it_asked(self, model) -> None:
        obml = "select:\n  dimensions: [Customer Country]\n  measures: [Total Revnue]\n"
        [record] = self._refused(_make_server(model), obml)
        assert (record.code, record.subject) == ("UNKNOWN_MEASURE", "Total Revnue")
        assert record.suggestions == ("Total Revenue",)
        assert record.dimensions == ("Customer Country",)
        assert record.measures == ("Total Revnue",)
        assert record.surface == "flight"

    @pytest.mark.parametrize(
        ("refusal", "raised"),
        [
            (FanoutError("Total Revenue would count rows twice"), flight.FlightServerError),
            (UnsupportedAggregationError("duckdb", "mode"), UnsupportedAggregationError),
        ],
    )
    def test_a_compile_refusal_of_an_obsql_query(
        self, model, refusal: Exception, raised: type[Exception]
    ) -> None:
        """Kept whether Flight answers it with its code or lets it through as before."""
        server = _make_server(model)
        server._session_manager.compilation_cache = MagicMock()
        server._session_manager.compilation_cache.compile.side_effect = refusal
        with pytest.raises(raised):
            server._prepare_sql('SELECT "Customer Country", "Total Revenue" FROM sample_model')
        [record] = gap_log.read("sample_model", caller=None, see_all=True)
        assert record.measures == ("Total Revenue",)
        assert record.surface == "flight"

    def test_a_refusal_that_is_no_obsl_query_is_not_kept(self, model) -> None:
        assert self._refused(_make_server(model), "SELECT * FROM warehouse_only_table") == []
