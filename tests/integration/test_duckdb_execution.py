# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Integration tests: compile queries and execute against in-memory DuckDB.

Validates that the DuckDB dialect produces correct, executable SQL that
returns expected results for deterministic test data.  Covers star-schema,
multi-measure, filtered, total (window), metric, and CFL (multi-fact) queries.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest

duckdb = pytest.importorskip("duckdb", reason="duckdb package required for execution tests")

from httpx import ASGITransport, AsyncClient  # noqa: E402

from orionbelt.api.app import create_app  # noqa: E402
from orionbelt.api.deps import init_session_manager, reset_session_manager  # noqa: E402
from orionbelt.compiler.pipeline import CompilationPipeline  # noqa: E402
from orionbelt.models.query import (  # noqa: E402
    FilterOperator,
    Grouping,
    QueryFilter,
    QueryObject,
    QueryOrderBy,
    QuerySelect,
    SortDirection,
)
from orionbelt.models.semantic import SemanticModel  # noqa: E402
from orionbelt.parser.loader import TrackedLoader  # noqa: E402
from orionbelt.parser.resolver import ReferenceResolver  # noqa: E402
from orionbelt.service.db_executor import ExecutionResult  # noqa: E402
from orionbelt.service.session_manager import SessionManager  # noqa: E402
from orionbelt.settings import Settings  # noqa: E402
from tests.conftest import SALES_MODEL_DIR, SAMPLE_MODEL_YAML  # noqa: E402

# ---------------------------------------------------------------------------
# Test data
# ---------------------------------------------------------------------------

_SETUP_SALES_SQL = """\
CREATE SCHEMA IF NOT EXISTS PUBLIC;

CREATE TABLE PUBLIC.CUSTOMERS (
    CUSTOMER_ID VARCHAR, NAME VARCHAR, COUNTRY VARCHAR, SEGMENT VARCHAR
);
INSERT INTO PUBLIC.CUSTOMERS VALUES
    ('C1', 'Alice',   'US', 'SMB'),
    ('C2', 'Bob',     'UK', 'Enterprise'),
    ('C3', 'Charlie', 'US', 'MidMarket');

CREATE TABLE PUBLIC.PRODUCTS (
    PRODUCT_ID VARCHAR, NAME VARCHAR, CATEGORY VARCHAR
);
INSERT INTO PUBLIC.PRODUCTS VALUES
    ('P1', 'Widget', 'Hardware'),
    ('P2', 'Gadget', 'Software');

CREATE TABLE PUBLIC.ORDERS (
    ORDER_ID VARCHAR, ORDER_DATE DATE, CUSTOMER_ID VARCHAR,
    PRODUCT_ID VARCHAR, QUANTITY INTEGER, PRICE DOUBLE
);
INSERT INTO PUBLIC.ORDERS VALUES
    ('O1', '2024-01-15', 'C1', 'P1', 10,  5.0),
    ('O2', '2024-01-20', 'C1', 'P2',  2, 25.0),
    ('O3', '2024-02-10', 'C2', 'P1',  5,  5.0),
    ('O4', '2024-02-15', 'C3', 'P2',  1, 100.0),
    ('O5', '2024-03-01', 'C2', 'P1',  3,  5.0);
"""

# Pre-calculated expected values:
# Revenue per order: O1=50, O2=50, O3=25, O4=100, O5=15
# Revenue by country:  US = 200.0  (C1: 50+50, C3: 100)
#                       UK = 40.0   (C2: 25+15)
# Order count:         US = 3, UK = 2
# Grand Total Revenue: 240.0
# Revenue per Order:   US ≈ 66.667, UK = 20.0
# Revenue Share:       US ≈ 0.833,  UK ≈ 0.167

# CFL model: Orders + Returns as independent fact tables sharing Customers
_CFL_MODEL_YAML = """\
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
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom:
          - Order Customer ID
        columnsTo:
          - Customer ID

  Returns:
    code: RETURNS
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Return ID:
        code: RETURN_ID
        abstractType: string
      Return Customer ID:
        code: CUSTOMER_ID
        abstractType: string
      Refund:
        code: REFUND
        abstractType: float
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom:
          - Return Customer ID
        columnsTo:
          - Customer ID

dimensions:
  Customer Country:
    dataObject: Customers
    column: Country
    resultType: string

measures:
  Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: sum
  Total Refunds:
    columns:
      - dataObject: Returns
        column: Refund
    resultType: float
    aggregation: sum
  Return Count:
    columns:
      - dataObject: Returns
        column: Return ID
    resultType: int
    aggregation: count_distinct
"""

_SETUP_CFL_SQL = """\
CREATE TABLE PUBLIC.RETURNS (
    RETURN_ID VARCHAR, CUSTOMER_ID VARCHAR, REFUND DOUBLE
);
INSERT INTO PUBLIC.RETURNS VALUES
    ('R1', 'C1', 20.0),
    ('R2', 'C2', 10.0);

-- CFL also needs ORDERS with an AMOUNT column
CREATE OR REPLACE TABLE PUBLIC.ORDERS AS (
    SELECT ORDER_ID, CUSTOMER_ID, PRODUCT_ID, QUANTITY, PRICE,
           (PRICE * QUANTITY) AS AMOUNT, ORDER_DATE
    FROM PUBLIC.ORDERS
);
"""

# CFL expected: Revenue by country: US=200, UK=40; Refunds: US=20, UK=10


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def duckdb_conn() -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB with test tables matching the sales model."""
    conn = duckdb.connect(":memory:")
    conn.execute(_SETUP_SALES_SQL)
    conn.execute(_SETUP_CFL_SQL)
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def sales_model() -> SemanticModel:
    loader = TrackedLoader()
    resolver = ReferenceResolver()
    raw, source_map = loader.load(SALES_MODEL_DIR / "model.yaml")
    model, result = resolver.resolve(raw, source_map)
    assert result.valid
    return model


@pytest.fixture(scope="module")
def cfl_model() -> SemanticModel:
    loader = TrackedLoader()
    resolver = ReferenceResolver()
    raw, source_map = loader.load_string(_CFL_MODEL_YAML)
    model, result = resolver.resolve(raw, source_map)
    assert result.valid
    return model


@pytest.fixture(scope="module")
def pipeline() -> CompilationPipeline:
    return CompilationPipeline()


def pa_types_is_null(t) -> bool:
    import pyarrow as pa

    return bool(pa.types.is_null(t))


def _split_result_frame(content: bytes):
    """Split the ``format=arrow`` result frame into (json envelope, arrow table).

    Wire shape: ``[u32 big-endian json_len][json meta][gzip'd Arrow IPC data]``.
    """
    import gzip
    import json

    import pyarrow as pa

    meta_len = int.from_bytes(content[:4], "big")
    meta = json.loads(content[4 : 4 + meta_len].decode("utf-8"))
    table = pa.ipc.open_stream(gzip.decompress(content[4 + meta_len :])).read_all()
    return meta, table


def _execute(conn: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    """Execute SQL on the test DuckDB and return rows as tuples."""
    return conn.execute(sql).fetchall()


def _execute_dict(conn: duckdb.DuckDBPyConnection, sql: str) -> list[dict[str, Any]]:
    """Execute SQL and return rows as dicts keyed by column name."""
    from decimal import Decimal

    result = conn.execute(sql)
    cols = [d[0] for d in result.description]
    rows: list[dict[str, Any]] = []
    for row in result.fetchall():
        rows.append(
            {k: float(v) if isinstance(v, Decimal) else v for k, v in zip(cols, row, strict=False)}
        )
    return rows


# ---------------------------------------------------------------------------
# Star-schema queries
# ---------------------------------------------------------------------------


class TestStarSchemaExecution:
    """Compile and execute single-fact star-schema queries."""

    def test_revenue_by_country(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Revenue"] for r in rows}
        assert by_country["US"] == pytest.approx(200.0)
        assert by_country["UK"] == pytest.approx(40.0)

    def test_order_count_by_country(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Order Count"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Order Count"] for r in rows}
        assert by_country["US"] == 3
        assert by_country["UK"] == 2

    def test_synthesized_count_matches_declared(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """The synthesized ``Orders Count`` is grain-anchored: grouping by a
        many-to-one dimension does NOT inflate the fact's row count, so it
        equals the hand-declared ``Order Count`` (COUNT(DISTINCT ORDER_ID))."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Orders Count"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Orders Count"] for r in rows}
        assert by_country["US"] == 3
        assert by_country["UK"] == 2
        assert sum(by_country.values()) == 5  # true row count, not inflated

    def test_synthesized_count_alone(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(select=QuerySelect(measures=["Orders Count"]))
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute(duckdb_conn, sql)
        assert rows == [(5,)]

    def test_multi_measure(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Multiple measures in a single query."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Order Count"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r for r in rows}
        assert by_country["US"]["Revenue"] == pytest.approx(200.0)
        assert by_country["US"]["Order Count"] == 3
        assert by_country["UK"]["Revenue"] == pytest.approx(40.0)
        assert by_country["UK"]["Order Count"] == 2

    def test_revenue_by_product_category(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Join through Products dimension table."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Product Category"],
                measures=["Revenue"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_cat = {r["Product Category"]: r["Revenue"] for r in rows}
        assert by_cat["Hardware"] == pytest.approx(90.0)  # P1: 50+25+15
        assert by_cat["Software"] == pytest.approx(150.0)  # P2: 50+100

    def test_average_order_value(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """AVG aggregation."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Average Order Value"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Average Order Value"] for r in rows}
        assert by_country["US"] == pytest.approx(200.0 / 3, rel=1e-3)
        assert by_country["UK"] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# Filtered queries
# ---------------------------------------------------------------------------


class TestFilteredExecution:
    """Queries with WHERE filters, ORDER BY, and LIMIT."""

    def test_where_in_filter(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """IN filter narrows the result set."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue"],
            ),
            where=[
                QueryFilter(
                    field="Customer Segment",
                    op=FilterOperator.IN,
                    value=["SMB", "MidMarket"],
                ),
            ],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # Only US customers: C1 (SMB) and C3 (MidMarket)
        assert len(rows) == 1
        assert rows[0]["Customer Country"] == "US"
        assert rows[0]["Revenue"] == pytest.approx(200.0)

    def test_where_eq_filter(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue"],
            ),
            where=[
                QueryFilter(field="Customer Country", op=FilterOperator.EQ, value="UK"),
            ],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        assert len(rows) == 1
        assert rows[0]["Revenue"] == pytest.approx(40.0)

    def test_order_by_desc_with_limit(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue"],
            ),
            order_by=[QueryOrderBy(field="Revenue", direction=SortDirection.DESC)],
            limit=1,
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        assert len(rows) == 1
        assert rows[0]["Customer Country"] == "US"
        assert rows[0]["Revenue"] == pytest.approx(200.0)


# ---------------------------------------------------------------------------
# Total measures (window functions)
# ---------------------------------------------------------------------------


class TestTotalMeasureExecution:
    """Queries with total=true measures (OVER () window aggregation)."""

    def test_grand_total_revenue(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Grand Total Revenue"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # Grand total should be 240 for every row
        assert len(rows) == 2
        for row in rows:
            assert row["Grand Total Revenue"] == pytest.approx(240.0)

    def test_regular_and_total_together(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Regular measure + total measure in the same query."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Grand Total Revenue"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r for r in rows}
        assert by_country["US"]["Revenue"] == pytest.approx(200.0)
        assert by_country["US"]["Grand Total Revenue"] == pytest.approx(240.0)
        assert by_country["UK"]["Revenue"] == pytest.approx(40.0)
        assert by_country["UK"]["Grand Total Revenue"] == pytest.approx(240.0)


# ---------------------------------------------------------------------------
# Metrics (derived measures)
# ---------------------------------------------------------------------------


class TestMetricExecution:
    """Queries with metric expressions (derived from measures)."""

    def test_revenue_per_order(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue per Order"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Revenue per Order"] for r in rows}
        assert by_country["US"] == pytest.approx(200.0 / 3, rel=1e-3)
        assert by_country["UK"] == pytest.approx(20.0)

    def test_revenue_share(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Metric using a total measure — Revenue / Grand Total Revenue."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue Share"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r["Revenue Share"] for r in rows}
        assert by_country["US"] == pytest.approx(200.0 / 240.0, rel=1e-3)
        assert by_country["UK"] == pytest.approx(40.0 / 240.0, rel=1e-3)

    def test_metric_with_regular_measures(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Metric + regular measures in the same query."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Order Count", "Revenue per Order"],
            ),
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        by_country = {r["Customer Country"]: r for r in rows}
        us = by_country["US"]
        assert us["Revenue"] == pytest.approx(200.0)
        assert us["Order Count"] == 3
        assert us["Revenue per Order"] == pytest.approx(200.0 / 3, rel=1e-3)


# ---------------------------------------------------------------------------
# CFL (Composite Fact Layer) — multi-fact queries
# ---------------------------------------------------------------------------


class TestCFLExecution:
    """CFL queries spanning independent fact tables (UNION ALL strategy)."""

    def test_cfl_revenue_and_refunds(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        cfl_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Total Refunds"],
            ),
        )
        result = pipeline.compile(query, cfl_model, "duckdb")
        assert "composite_01" in result.sql  # CFL activated (UNION ALL strategy)
        rows = _execute_dict(duckdb_conn, result.sql)

        by_country = {r["Customer Country"]: r for r in rows}
        assert by_country["US"]["Revenue"] == pytest.approx(200.0)
        assert by_country["US"]["Total Refunds"] == pytest.approx(20.0)
        assert by_country["UK"]["Revenue"] == pytest.approx(40.0)
        assert by_country["UK"]["Total Refunds"] == pytest.approx(10.0)

    def test_cfl_with_where_filter(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        cfl_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Total Refunds"],
            ),
            where=[
                QueryFilter(field="Customer Country", op=FilterOperator.EQ, value="US"),
            ],
        )
        result = pipeline.compile(query, cfl_model, "duckdb")
        rows = _execute_dict(duckdb_conn, result.sql)

        assert len(rows) == 1
        assert rows[0]["Customer Country"] == "US"
        assert rows[0]["Revenue"] == pytest.approx(200.0)
        assert rows[0]["Total Refunds"] == pytest.approx(20.0)

    def test_cfl_with_order_by_and_limit(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        cfl_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Total Refunds"],
            ),
            order_by=[QueryOrderBy(field="Revenue", direction=SortDirection.DESC)],
            limit=1,
        )
        result = pipeline.compile(query, cfl_model, "duckdb")
        rows = _execute_dict(duckdb_conn, result.sql)

        assert len(rows) == 1
        assert rows[0]["Customer Country"] == "US"

    def test_cfl_count_distinct_null_padding_type(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        cfl_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """NULL padding for COUNT_DISTINCT must use the source column type (string),
        not the measure result_type (int), to avoid UNION ALL type mismatch."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "Return Count"],
            ),
        )
        result = pipeline.compile(query, cfl_model, "duckdb")
        assert "composite_01" in result.sql
        rows = _execute_dict(duckdb_conn, result.sql)

        by_country = {r["Customer Country"]: r for r in rows}
        assert by_country["US"]["Return Count"] == 1
        assert by_country["UK"]["Return Count"] == 1


# ---------------------------------------------------------------------------
# API endpoint integration (POST /query/execute)
# ---------------------------------------------------------------------------

# For the SAMPLE_MODEL_YAML, tables are: PUBLIC.CUSTOMERS, PUBLIC.ORDERS
_SETUP_SAMPLE_SQL = """\
CREATE SCHEMA IF NOT EXISTS PUBLIC;

CREATE OR REPLACE TABLE PUBLIC.CUSTOMERS (
    CUSTOMER_ID VARCHAR, COUNTRY VARCHAR
);
INSERT INTO PUBLIC.CUSTOMERS VALUES ('C1', 'US'), ('C2', 'UK');

CREATE OR REPLACE TABLE PUBLIC.ORDERS (
    ORDER_ID VARCHAR, CUSTOMER_ID VARCHAR, AMOUNT DOUBLE
);
INSERT INTO PUBLIC.ORDERS VALUES
    ('O1', 'C1', 100.0),
    ('O2', 'C1', 50.0),
    ('O3', 'C2', 75.0);
"""


def _make_execute_sql(conn: duckdb.DuckDBPyConnection):
    """Create a mock execute_sql that uses the test DuckDB connection.

    Delegates result shaping to the production helper
    (``duckdb_execution_result``) so column metadata and row
    serialisation are literally the same code the real ``execute_sql``
    runs. Only the connection differs: these tests must query the
    fixture's in-memory database rather than one opened from credentials.

    Sharing the helper is deliberate — this mock previously reimplemented
    the shaping and went stale the moment the production path learned to
    prefer an Arrow fetch.
    """

    import time

    from orionbelt.service.db_executor import duckdb_execution_result

    def execute_sql(
        sql: str,
        *,
        dialect: str,
        source: Any = None,
        tz: Any = None,
        override_db_tz: bool = False,
    ) -> ExecutionResult:
        return duckdb_execution_result(conn.sql(sql), time.monotonic(), tz=tz)

    return execute_sql


# ---------------------------------------------------------------------------
# Cumulative metrics (running total / rolling window)
# ---------------------------------------------------------------------------

# Revenue by month: Jan=100, Feb=125, Mar=15
# Running: Jan=100, Feb=225, Mar=240
# Rolling 3m: Jan=100, Feb=225, Mar=240


class TestCumulativeExecution:
    """Cumulative metrics executed against real DuckDB."""

    def test_running_total(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Order Date"],
                measures=["Revenue", "Running Revenue"],
            ),
            order_by=[QueryOrderBy(field="Order Date")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        assert len(rows) == 3
        assert rows[0]["Revenue"] == pytest.approx(100.0)
        assert rows[0]["Running Revenue"] == pytest.approx(100.0)
        assert rows[1]["Revenue"] == pytest.approx(125.0)
        assert rows[1]["Running Revenue"] == pytest.approx(225.0)
        assert rows[2]["Revenue"] == pytest.approx(15.0)
        assert rows[2]["Running Revenue"] == pytest.approx(240.0)

    def test_rolling_3m(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Order Date"],
                measures=["Revenue", "Rolling 3m Revenue"],
            ),
            order_by=[QueryOrderBy(field="Order Date")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        assert len(rows) == 3
        # All 3 months fit within a 3-month window
        assert rows[0]["Rolling 3m Revenue"] == pytest.approx(100.0)
        assert rows[1]["Rolling 3m Revenue"] == pytest.approx(225.0)
        assert rows[2]["Rolling 3m Revenue"] == pytest.approx(240.0)


# ---------------------------------------------------------------------------
# Period-over-period metrics (MoM change)
# ---------------------------------------------------------------------------

# Revenue by month: Jan=100, Feb=125, Mar=15
# MoM difference: Jan=NULL, Feb=125-100=25, Mar=15-125=-110


class TestFilteredMeasureExecution:
    """Filtered measures (CASE WHEN) executed against real DuckDB."""

    def test_filtered_revenue_us_only(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """US Revenue should only include US customers (C1=200, C3 not counted separately)."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["US Revenue"],
            ),
            order_by=[QueryOrderBy(field="Customer Country")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # US Revenue is filtered: only US customers contribute
        us_row = next(r for r in rows if r["Customer Country"] == "US")
        uk_row = next(r for r in rows if r["Customer Country"] == "UK")
        assert us_row["US Revenue"] == pytest.approx(200.0)
        assert uk_row["US Revenue"] is None  # no US revenue for UK rows

    def test_filtered_and_unfiltered_together(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """Both US Revenue (filtered) and Revenue (unfiltered) in same query."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["Revenue", "US Revenue"],
            ),
            order_by=[QueryOrderBy(field="Customer Country")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        us_row = next(r for r in rows if r["Customer Country"] == "US")
        uk_row = next(r for r in rows if r["Customer Country"] == "UK")
        assert us_row["Revenue"] == pytest.approx(200.0)
        assert us_row["US Revenue"] == pytest.approx(200.0)
        assert uk_row["Revenue"] == pytest.approx(40.0)
        assert uk_row["US Revenue"] is None

    def test_ratio_metric_with_filtered_measure(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        """US Revenue Share = US Revenue / Revenue — verify percentages."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country"],
                measures=["US Revenue Share"],
            ),
            order_by=[QueryOrderBy(field="Customer Country")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        us_row = next(r for r in rows if r["Customer Country"] == "US")
        uk_row = next(r for r in rows if r["Customer Country"] == "UK")
        # US: 200/200 = 1.0
        assert us_row["US Revenue Share"] == pytest.approx(1.0)
        # UK: None/40 = None (NULL / 40)
        assert uk_row["US Revenue Share"] is None


class TestPoPExecution:
    """Period-over-period metrics executed against real DuckDB."""

    def test_mom_difference(
        self,
        duckdb_conn: duckdb.DuckDBPyConnection,
        sales_model: SemanticModel,
        pipeline: CompilationPipeline,
    ) -> None:
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Order Date"],
                measures=["Revenue", "Revenue MoM Change"],
            ),
            order_by=[QueryOrderBy(field="Order Date")],
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        assert len(rows) == 3
        assert rows[0]["Revenue MoM Change"] is None  # no prior month
        assert rows[1]["Revenue MoM Change"] == pytest.approx(25.0)
        assert rows[2]["Revenue MoM Change"] == pytest.approx(-110.0)


# ---------------------------------------------------------------------------
# API endpoint integration (POST /query/execute)
# ---------------------------------------------------------------------------


def _add_revenue_format(yaml_text: str) -> str:
    """Append ``format: '#,##0.00'`` to the Total Revenue measure block."""
    # Match the closing line of that block; YAML pairs are unique so a
    # plain str.replace on this anchor is safe enough for the fixture.
    end = "    resultType: float\n    aggregation: sum"
    return yaml_text.replace(end + "\n", end + "\n    format: '#,##0.00'\n", 1)


class TestAPIExecuteEndpoint:
    """POST /query/execute against a real DuckDB via mocked execute_sql."""

    @pytest.fixture
    def api_duckdb(self) -> duckdb.DuckDBPyConnection:
        conn = duckdb.connect(":memory:")
        conn.execute(_SETUP_SAMPLE_SQL)
        yield conn
        conn.close()

    async def test_execute_returns_rows(self, api_duckdb: duckdb.DuckDBPyConnection) -> None:
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            assert data["row_count"] == 2
            assert len(data["rows"]) == 2
            assert len(data["columns"]) == 2
            assert data["dialect"] == "duckdb"
            assert "sql" in data
            assert data["execution_time_ms"] > 0

            # Verify actual values
            col_names = [c["name"] for c in data["columns"]]
            rows_as_dicts = [dict(zip(col_names, row, strict=False)) for row in data["rows"]]
            by_country = {r["Customer Country"]: r for r in rows_as_dicts}
            # The REST/JSON surface delivers a DECIMAL measure as an exact
            # decimal *string*, never a lossy float (see ``_serialize_value``
            # and ``api.schemas.ColumnMetadata.type``, issue #136).
            assert Decimal(by_country["US"]["Total Revenue"]) == Decimal("150.00")
            assert Decimal(by_country["UK"]["Total Revenue"]) == Decimal("75.00")
        finally:
            reset_session_manager()

    async def test_execute_shortcut_endpoint(self, api_duckdb: duckdb.DuckDBPyConnection) -> None:
        """Top-level /v1/query/execute shortcut auto-resolves a single
        loaded model across sessions."""
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(
            mgr,
            query_execute_enabled=True,
            db_vendor="duckdb",
        )
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            # Only query_cache.execute_sql needs patching now; the shortcut
            # delegates to _run_with_cache → query_cache.execute_sql.
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    # Load a single model into a session so the shortcut has
                    # exactly one model to auto-resolve to.
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    assert load.status_code in (200, 201), load.text
                    response = await c.post(
                        "/v1/query/execute",
                        json={
                            "select": {
                                "dimensions": ["Customer Country"],
                                "measures": ["Order Count"],
                            },
                        },
                        params={"dialect": "duckdb"},
                    )
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["row_count"] == 2

            col_names = [c["name"] for c in data["columns"]]
            rows_as_dicts = [dict(zip(col_names, row, strict=False)) for row in data["rows"]]
            by_country = {r["Customer Country"]: r for r in rows_as_dicts}
            assert by_country["US"]["Order Count"] == 2
            assert by_country["UK"]["Order Count"] == 1
        finally:
            reset_session_manager()

    async def test_execute_format_values_returns_formatted_strings(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """?format_values=true renders numeric cells as locale-aware strings."""
        # Model with an explicit format pattern so the locale path is exercised.
        model_yaml_with_format = _add_revenue_format(SAMPLE_MODEL_YAML)
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": model_yaml_with_format},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format_values=true&locale=de",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            col_names = [c["name"] for c in data["columns"]]
            idx = col_names.index("Total Revenue")
            for row in data["rows"]:
                assert isinstance(row[idx], str)
                # de locale → comma is the decimal separator
                assert "," in row[idx]
        finally:
            reset_session_manager()

    async def test_execute_format_values_default_locale_from_settings(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """When ``locale`` is omitted the configured DEFAULT_LOCALE is used."""
        model_yaml_with_format = _add_revenue_format(SAMPLE_MODEL_YAML)
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        # Configure default_locale at startup to "de"
        init_session_manager(
            mgr,
            query_execute_enabled=True,
            db_vendor="duckdb",
            default_locale="de",
        )
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": model_yaml_with_format},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format_values=true",  # no locale param
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            col_names = [c["name"] for c in data["columns"]]
            idx = col_names.index("Total Revenue")
            # de locale fell through from settings → comma decimal separator
            for row in data["rows"]:
                assert "," in row[idx]
        finally:
            reset_session_manager()

    async def test_execute_format_values_locale_from_model_settings(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """Model ``settings.defaultLocale`` drives formatting when no ?locale= and
        no DEFAULT_LOCALE env are set (precedence: ?locale= -> settings.defaultLocale
        -> DEFAULT_LOCALE env)."""
        model_yaml = _add_revenue_format(SAMPLE_MODEL_YAML)
        model_yaml = 'settings:\n  defaultLocale: "de-DE"\n' + model_yaml
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        # No default_locale configured at startup → env default is en-style.
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": model_yaml},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format_values=true",  # no locale param
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            idx = [c["name"] for c in data["columns"]].index("Total Revenue")
            # de-DE from model settings → comma decimal separator
            for row in data["rows"]:
                assert "," in row[idx]
        finally:
            reset_session_manager()

    async def test_execute_format_tsv_returns_tab_separated_body(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """?format=tsv returns text/tab-separated-values, not JSON."""
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format=tsv",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/tab-separated-values")
            body = response.text
            lines = body.rstrip("\n").split("\n")
            # Header + at least one row
            assert lines[0] == "Customer Country\tTotal Revenue"
            assert len(lines) >= 2
            # Each data line has exactly one tab
            for line in lines[1:]:
                assert line.count("\t") == 1
        finally:
            reset_session_manager()

    async def test_execute_format_arrow_returns_ipc_stream(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """?format=arrow returns a gzip'd Arrow IPC stream matching the JSON rows."""
        pytest.importorskip("pyarrow", reason="pyarrow required for arrow format")
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            body = {
                "model_id": None,
                "query": {
                    "select": {
                        "dimensions": ["Customer Country"],
                        "measures": ["Total Revenue"],
                    },
                },
                "dialect": "duckdb",
            }
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    mid = (
                        await c.post(
                            f"/v1/sessions/{sid}/models",
                            json={"model_yaml": SAMPLE_MODEL_YAML},
                        )
                    ).json()["model_id"]
                    body["model_id"] = mid

                    json_resp = await c.post(f"/v1/sessions/{sid}/query/execute", json=body)
                    arrow_resp = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format=arrow",
                        json=body,
                        headers={"Accept-Encoding": "gzip"},
                    )
                    # Accept-header negotiation reaches the same Arrow stream.
                    accept_resp = await c.post(
                        f"/v1/sessions/{sid}/query/execute",
                        json=body,
                        headers={"Accept": "application/vnd.apache.arrow.stream"},
                    )

            assert arrow_resp.status_code == 200
            assert arrow_resp.headers["content-type"].startswith("application/vnd.orionbelt.result")
            assert accept_resp.headers["content-type"].startswith(
                "application/vnd.orionbelt.result"
            )

            # The result frame separates a fresh JSON envelope from the gzip'd
            # Arrow data; both carry the same columns + rows as the JSON shape.
            env, table = _split_result_frame(arrow_resp.content)
            data = json_resp.json()
            assert table.column_names == [c["name"] for c in data["columns"]]

            # Same values, deliberately different encodings: Arrow carries a
            # DECIMAL measure as decimal128 (``Decimal``), JSON as an exact
            # decimal string. Normalise before comparing rather than assert
            # one surface uses the other's representation.
            def _norm(v: Any) -> Any:
                return str(v) if isinstance(v, Decimal) else v

            assert [{k: _norm(v) for k, v in r.items()} for r in table.to_pylist()] == [
                dict(zip(table.column_names, row, strict=True)) for row in data["rows"]
            ]
            assert env["sql"] == data["sql"]
            assert env["dialect"] == data["dialect"]
            assert env["columns"] == data["columns"]
            assert env["row_count"] == data["row_count"]
        finally:
            reset_session_manager()

    async def test_execute_format_arrow_builds_no_python_rows(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """The Arrow frame carries the driver's table, so the Python rows the JSON
        shape needs are not built for it: they cost 39 ms on a 100k-row result
        an Arrow response then never read. Formatted values still need them."""
        pytest.importorskip("pyarrow", reason="pyarrow required for arrow format")
        from orionbelt.service import db_executor

        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        built: list[int] = []
        to_rows = db_executor._arrow_to_rows

        def counting_to_rows(table: Any, tz: Any) -> list[list[Any]]:
            built.append(table.num_rows)
            return to_rows(table, tz)

        try:
            body = {
                "model_id": None,
                "query": {
                    "select": {"dimensions": ["Customer Country"], "measures": ["Total Revenue"]}
                },
                "dialect": "duckdb",
            }
            with (
                patch("orionbelt.api.query_cache.execute_sql", _make_execute_sql(api_duckdb)),
                patch.object(db_executor, "_arrow_to_rows", counting_to_rows),
            ):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    body["model_id"] = (
                        await c.post(
                            f"/v1/sessions/{sid}/models",
                            json={"model_yaml": SAMPLE_MODEL_YAML},
                        )
                    ).json()["model_id"]
                    url = f"/v1/sessions/{sid}/query/execute"

                    arrow = await c.post(f"{url}?format=arrow", json=body)
                    after_arrow = len(built)
                    formatted = await c.post(f"{url}?format=arrow&format_values=true", json=body)
                    after_formatted = len(built)
                    as_json = await c.post(url, json=body)

            assert [arrow.status_code, formatted.status_code, as_json.status_code] == [200] * 3
            assert after_arrow == 0
            assert after_formatted == 1
            assert len(built) == 2
            _, table = _split_result_frame(arrow.content)
            assert table.num_rows == as_json.json()["row_count"] > 0
        finally:
            reset_session_manager()

    async def test_execute_format_arrow_empty_result_keeps_declared_types(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """An empty result must not decode as null-typed Arrow columns.

        The blob is type-inferred from row values, so a zero-row result had
        every column come back as ``null`` while the envelope's column
        metadata still described them as numeric -- one payload contradicting
        itself, and a raw-arrow cache hit serves that blob verbatim. The
        executor's Arrow schema now rescues exactly those columns.
        """
        pytest.importorskip("pyarrow", reason="pyarrow required for arrow format")
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            body = {
                "model_id": None,
                "query": {
                    "select": {
                        "dimensions": ["Customer Country"],
                        "measures": ["Total Revenue"],
                    },
                    # No country matches, so the result is empty.
                    "where": [{"field": "Customer Country", "op": "equals", "value": "__none__"}],
                },
                "dialect": "duckdb",
            }
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    mid = (
                        await c.post(
                            f"/v1/sessions/{sid}/models",
                            json={"model_yaml": SAMPLE_MODEL_YAML},
                        )
                    ).json()["model_id"]
                    body["model_id"] = mid
                    resp = await c.post(f"/v1/sessions/{sid}/query/execute?format=arrow", json=body)

            assert resp.status_code == 200, resp.text
            env, table = _split_result_frame(resp.content)
            assert table.num_rows == 0
            assert env["row_count"] == 0
            # The blob's schema must agree with the envelope, not collapse to null.
            assert [f.name for f in table.schema] == [c["name"] for c in env["columns"]]
            assert not any(pa_types_is_null(f.type) for f in table.schema), [
                (f.name, str(f.type)) for f in table.schema
            ]
        finally:
            reset_session_manager()

    async def test_arrow_returns_warehouse_types_and_a_hit_returns_the_same(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """A date column arrives as ``date32``, and the cache does not change it.

        ``format=arrow`` used to encode rows that had already been serialised,
        so a temporal column shipped as an ISO ``string`` under an envelope
        whose own column metadata called it a datetime. The cache stored that
        same flattening - while Flight, sharing the key, stored the native
        type - so the answer depended on which surface ran the query first.

        This asserts both halves: the fresh response carries the warehouse's
        type, and a second identical request carries it too, with rows the
        JSON surface agrees with.
        """
        pytest.importorskip("pyarrow", reason="pyarrow required for arrow format")
        import pyarrow as pa

        # Its own table and model: the shared sample fixture has no temporal
        # column, and adding one to it would reach every other test here.
        api_duckdb.execute(
            """
            CREATE OR REPLACE TABLE PUBLIC.SHIPMENTS (
                SHIPMENT_ID VARCHAR, SHIPPED_ON DATE, WEIGHT DOUBLE
            );
            INSERT INTO PUBLIC.SHIPMENTS VALUES
                ('S1', DATE '2024-01-15', 10.0),
                ('S2', DATE '2024-02-20', 25.0);
            """
        )
        model_yaml = """
version: 1.0
dataObjects:
  Shipments:
    code: SHIPMENTS
    schema: PUBLIC
    columns:
      Shipment ID:
        code: SHIPMENT_ID
        abstractType: string
        primaryKey: true
      Shipped On:
        code: SHIPPED_ON
        abstractType: date
      Weight:
        code: WEIGHT
        abstractType: float
dimensions:
  Shipped On:
    dataObject: Shipments
    column: Shipped On
    resultType: date
measures:
  Total Weight:
    resultType: float
    aggregation: sum
    expression: "{[Shipments].[Weight]}"
"""
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            body = {
                "model_id": None,
                "query": {
                    "select": {"dimensions": ["Shipped On"], "measures": ["Total Weight"]},
                    "orderBy": [{"field": "Shipped On"}],
                },
                "dialect": "duckdb",
            }
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    loaded = await c.post(
                        f"/v1/sessions/{sid}/models", json={"model_yaml": model_yaml}
                    )
                    assert loaded.status_code == 201, loaded.text
                    body["model_id"] = loaded.json()["model_id"]

                    fresh = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format=arrow", json=body
                    )
                    again = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format=arrow", json=body
                    )
                    as_json = await c.post(f"/v1/sessions/{sid}/query/execute", json=body)

            assert fresh.status_code == 200, fresh.text
            _, fresh_table = _split_result_frame(fresh.content)
            shipped = fresh_table.schema.field("Shipped On").type
            assert pa.types.is_date(shipped) or pa.types.is_timestamp(shipped), (
                f"Shipped On shipped as {shipped}"
            )

            # The second response has to agree, hit or miss - a cache that
            # stores a different representation is exactly the defect, so this
            # passes for the right reason either way.
            _, again_table = _split_result_frame(again.content)
            assert again_table.schema == fresh_table.schema
            assert again_table.to_pylist() == fresh_table.to_pylist()

            # And the JSON surface serialises the same data, as it always did.
            json_rows = as_json.json()["rows"]
            assert json_rows[0][0] == fresh_table.column("Shipped On")[0].as_py().isoformat()
        finally:
            reset_session_manager()

    async def test_execute_format_arrow_format_values_bakes_display_strings(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """?format=arrow&format_values=true bakes locale display strings; raw stays typed."""
        pytest.importorskip("pyarrow", reason="pyarrow required for arrow format")
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            body = {
                "model_id": None,
                "query": {
                    "select": {
                        "dimensions": ["Customer Country"],
                        "measures": ["Total Revenue"],
                    },
                },
                "dialect": "duckdb",
            }
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    mid = (
                        await c.post(
                            f"/v1/sessions/{sid}/models",
                            json={"model_yaml": SAMPLE_MODEL_YAML},
                        )
                    ).json()["model_id"]
                    body["model_id"] = mid

                    raw_resp = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format=arrow",
                        json=body,
                    )
                    fmt_resp = await c.post(
                        f"/v1/sessions/{sid}/query/execute"
                        "?format=arrow&format_values=true&locale=de",
                        json=body,
                    )

            _, raw_tbl = _split_result_frame(raw_resp.content)
            fmt_env, fmt_tbl = _split_result_frame(fmt_resp.content)
            assert raw_tbl.column_names == fmt_tbl.column_names

            raw_rev = raw_tbl.column("Total Revenue").to_pylist()
            fmt_rev = fmt_tbl.column("Total Revenue").to_pylist()
            # Raw arrow ships typed numeric values (UI round trip formats
            # client-side). A DECIMAL measure arrives as decimal128, so the
            # Python value is ``Decimal`` -- exact by design, not a float.
            assert all(isinstance(v, (int, float, Decimal)) for v in raw_rev if v is not None)
            # format_values bakes locale-aware display strings into the data,
            # exactly as the shared value_formatting helper would render them.
            from orionbelt.service.value_formatting import format_number

            fmt_pattern = next(
                c.get("format") for c in fmt_env["columns"] if c["name"] == "Total Revenue"
            )
            assert all(isinstance(v, str) for v in fmt_rev if v is not None)
            assert fmt_rev == [
                format_number(v, fmt_pattern, "de") if v is not None else None for v in raw_rev
            ]
        finally:
            reset_session_manager()

    async def test_execute_raw_mode_format_values_uses_executor_type_hint(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """Raw-mode field cells get classified via the executor's type_hint.

        Raw-mode ``select.fields`` references physical columns that aren't
        exposed via the dimension/measure/metric layer, so the model-level
        type_map has no entry for them. The merged type_map (model +
        executor hints) lets ``format_row`` still classify them — and
        crucially, integer keys without a format pattern come back as
        ``"52965"`` not ``"52965.0"``.
        """
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format_values=true&locale=de",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "fields": ["Orders.Order ID", "Orders.Amount"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            # Both raw-field columns come back; format_values=true was honored
            # for raw mode (numeric cells render as strings even though the
            # fields aren't in the model's type_map).
            assert len(data["rows"]) > 0
            col_names = [c["name"] for c in data["columns"]]
            assert col_names == ["Orders.Order ID", "Orders.Amount"]
            for row in data["rows"]:
                assert isinstance(row[0], str)  # Order ID — string column
                assert isinstance(row[1], str)  # Amount — numeric, now stringified
        finally:
            reset_session_manager()

    async def test_execute_raw_mode_auto_default_format_for_floats(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """Auto-default: raw float columns get ``"#,##0.00"`` from the
        executor's Arrow type even with no model annotation. Integer
        columns stay unformatted so IDs render as plain digits.
        """
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="duckdb")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute?format_values=true&locale=de",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "fields": ["Orders.Order ID", "Orders.Amount"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            cols = {c["name"]: c for c in data["columns"]}

            # Order ID is a string column → no auto-format suggested.
            assert cols["Orders.Order ID"]["format"] is None

            # Amount is a float column → auto-defaulted to "#,##0.00", visible
            # both in column metadata and in the rendered cell text.
            assert cols["Orders.Amount"]["format"] == "#,##0.00"
            for row in data["rows"]:
                amount = row[1]
                assert isinstance(amount, str)
                # de locale uses comma as the decimal separator
                assert "," in amount
        finally:
            reset_session_manager()

    async def test_execute_omits_dialect_uses_model_default(
        self, api_duckdb: duckdb.DuckDBPyConnection
    ) -> None:
        """When the request omits ``dialect``, the API falls back to
        ``model.settings.defaultDialect`` so tenants pin their dialect on the
        model and never have to repeat it on every query.
        """
        model_yaml_with_dialect = "settings:\n  defaultDialect: duckdb\n" + SAMPLE_MODEL_YAML
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        # DB_VENDOR=postgres so the test proves the model default wins over env.
        init_session_manager(mgr, query_execute_enabled=True, db_vendor="postgres")
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": model_yaml_with_dialect},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            # ``dialect`` deliberately omitted
                        },
                    )
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["dialect"] == "duckdb"
        finally:
            reset_session_manager()

    async def test_execute_with_limit(self, api_duckdb: duckdb.DuckDBPyConnection) -> None:
        """Default limit is applied when query has no explicit limit."""
        settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
        app = create_app(settings=settings)
        mgr = SessionManager(
            ttl_seconds=settings.session_ttl_seconds,
            cleanup_interval=settings.session_cleanup_interval,
        )
        init_session_manager(
            mgr, query_execute_enabled=True, db_vendor="duckdb", query_default_limit=1
        )
        try:
            mock_exec = _make_execute_sql(api_duckdb)
            with patch("orionbelt.api.query_cache.execute_sql", mock_exec):
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as c:
                    sid = (await c.post("/v1/sessions")).json()["session_id"]
                    load = await c.post(
                        f"/v1/sessions/{sid}/models",
                        json={"model_yaml": SAMPLE_MODEL_YAML},
                    )
                    mid = load.json()["model_id"]
                    response = await c.post(
                        f"/v1/sessions/{sid}/query/execute",
                        json={
                            "model_id": mid,
                            "query": {
                                "select": {
                                    "dimensions": ["Customer Country"],
                                    "measures": ["Total Revenue"],
                                },
                            },
                            "dialect": "duckdb",
                        },
                    )
            assert response.status_code == 200
            data = response.json()
            # Default limit=1, so only one row
            assert data["row_count"] == 1
            assert "LIMIT 1" in data["sql"]
        finally:
            reset_session_manager()


# ---------------------------------------------------------------------------
# Grouping operators (ROLLUP / CUBE) — real execution
# ---------------------------------------------------------------------------


class TestDuckDBRollupCube:
    """End-to-end: compile WITH ROLLUP/CUBE and execute against real DuckDB.

    Verifies that the dialect emits executable SQL, that the auto-order
    NULLS FIRST default brings subtotals + grand total to the top of the
    result, and that GROUPING() flag columns correctly identify aggregate
    rows.
    """

    def test_rollup_single_dim_row_count_and_grand_total(
        self, duckdb_conn, sales_model, pipeline
    ) -> None:
        """ROLLUP over 1 dim → N detail rows + 1 grand total."""
        query = QueryObject(
            select=QuerySelect(dimensions=["Customer Country"], measures=["Revenue"]),
            grouping=Grouping.ROLLUP,
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # 2 countries (US, UK) + 1 grand total = 3 rows.
        assert len(rows) == 3
        # NULLS FIRST default puts grand total at the top.
        assert rows[0]["Customer Country"] is None
        assert float(rows[0]["Revenue"]) == pytest.approx(240.0)
        # GROUPING flag column identifies the rolled-up total row.
        assert int(rows[0]["_g_Customer Country"]) == 1
        details = {r["Customer Country"]: r for r in rows[1:]}
        assert float(details["US"]["Revenue"]) == pytest.approx(200.0)
        assert int(details["US"]["_g_Customer Country"]) == 0
        assert float(details["UK"]["Revenue"]) == pytest.approx(40.0)

    def test_rollup_two_dims_country_subtotals(self, duckdb_conn, sales_model, pipeline) -> None:
        """ROLLUP over 2 dims → details + per-first-dim subtotals + grand."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country", "Product Category"],
                measures=["Revenue"],
            ),
            grouping=Grouping.ROLLUP,
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # Detail combinations: US×Hardware, US×Software, UK×Hardware = 3
        # Country subtotals (Product Category rolled up): US, UK = 2
        # Grand total: 1
        # Total: 6 rows
        assert len(rows) == 6

        # Grand total: both dims NULL, both GROUPING flags 1.
        grand = next(
            r for r in rows if r["Customer Country"] is None and r["Product Category"] is None
        )
        assert float(grand["Revenue"]) == pytest.approx(240.0)
        assert int(grand["_g_Customer Country"]) == 1
        assert int(grand["_g_Product Category"]) == 1

        # US subtotal: Country present, Product Category NULL.
        us_subtotal = next(
            r for r in rows if r["Customer Country"] == "US" and r["Product Category"] is None
        )
        assert float(us_subtotal["Revenue"]) == pytest.approx(200.0)
        assert int(us_subtotal["_g_Customer Country"]) == 0
        assert int(us_subtotal["_g_Product Category"]) == 1

    def test_cube_two_dims_full_lattice(self, duckdb_conn, sales_model, pipeline) -> None:
        """CUBE over 2 dims → all subtotals on every axis + grand total."""
        query = QueryObject(
            select=QuerySelect(
                dimensions=["Customer Country", "Product Category"],
                measures=["Revenue"],
            ),
            grouping=Grouping.CUBE,
        )
        sql = pipeline.compile(query, sales_model, "duckdb").sql
        rows = _execute_dict(duckdb_conn, sql)

        # CUBE: 3 details + 2 country subtotals + 2 category subtotals + 1 grand = 8
        assert len(rows) == 8

        # Hardware category subtotal across all countries.
        hw_subtotal = next(
            r for r in rows if r["Customer Country"] is None and r["Product Category"] == "Hardware"
        )
        assert float(hw_subtotal["Revenue"]) == pytest.approx(90.0)
        assert int(hw_subtotal["_g_Customer Country"]) == 1
        assert int(hw_subtotal["_g_Product Category"]) == 0

        # Software category subtotal.
        sw_subtotal = next(
            r for r in rows if r["Customer Country"] is None and r["Product Category"] == "Software"
        )
        assert float(sw_subtotal["Revenue"]) == pytest.approx(150.0)
