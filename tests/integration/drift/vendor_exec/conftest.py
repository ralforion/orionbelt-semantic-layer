# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Vendor-execution fixtures (Phase A — local testcontainers).

Spins up Postgres, MySQL, ClickHouse, Oracle and SQL Server containers once per
session and seeds each with the bundled commerce dataset. Each fixture
yields a ``VendorTarget`` — a small dataclass the parametrized
test consumes uniformly regardless of which engine is underneath.

All vendor-exec tests are gated by the ``docker`` pytest marker, so
the regular suite (``pytest`` without `-m docker`) skips them. Run
the full vendor-exec sweep with::

    uv run pytest -m docker tests/integration/drift/vendor_exec/
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

import pytest

from orionbelt.dialect.registry import DialectRegistry

# Each container library is optional — skip the corresponding tests
# rather than failing collection if the import is missing.
testcontainers_postgres = pytest.importorskip(
    "testcontainers.postgres", reason="testcontainers[postgres] required for vendor_exec"
)
testcontainers_mysql = pytest.importorskip(
    "testcontainers.mysql", reason="testcontainers[mysql] required for vendor_exec"
)
testcontainers_clickhouse = pytest.importorskip(
    "testcontainers.clickhouse", reason="testcontainers[clickhouse] required for vendor_exec"
)

from testcontainers.clickhouse import ClickHouseContainer  # noqa: E402
from testcontainers.mysql import MySqlContainer  # noqa: E402
from testcontainers.postgres import PostgresContainer  # noqa: E402

from ._seed import (  # noqa: E402
    SCHEMA as SEED_SCHEMA,
)
from ._seed import (  # noqa: E402
    seed_clickhouse,
    seed_duckdb,
    seed_mssql,
    seed_mysql,
    seed_oracle,
    seed_postgres,
)

# Row count of the bundled commerce ``sales`` table. A cloud vendor whose
# seed does not match this is stale, and every comparison against the DuckDB
# golden would fail for that reason rather than a real dialect difference.
EXPECTED_SALES_ROWS = 10000


def _require_seed(
    vendor: str,
    execute: Callable[[str], list[dict[str, Any]]],
    sales_ref: str,
) -> None:
    """Skip unless *vendor* carries a current commerce seed.

    Cloud vendors are seeded once, out of band, so a missing or stale schema
    is reported here with the command that fixes it rather than surfacing as a
    row mismatch in every test.
    """
    try:
        row = execute(f"SELECT COUNT(*) AS n FROM {sales_ref}")[0]
    except Exception as exc:  # noqa: BLE001 — any failure here means "not seeded"
        pytest.skip(
            f"{vendor} schema '{SEED_SCHEMA}' is not loaded ({exc}). Seed it with:\n"
            f"  uv run python scripts/seed_cloud_vendor.py {vendor}"
        )
    count = next(iter(row.values()))
    if count != EXPECTED_SALES_ROWS:
        raise AssertionError(
            f"{vendor} '{SEED_SCHEMA}'.sales has {count} rows, expected "
            f"{EXPECTED_SALES_ROWS}. Re-seed with: "
            f"uv run python scripts/seed_cloud_vendor.py {vendor}"
        )


@dataclass
class VendorTarget:
    """Single contract every vendor fixture must satisfy.

    ``execute(sql) -> list[dict]`` is the only operation the test runs;
    each fixture wraps its native driver call so the test stays
    driver-agnostic. ``dialect`` is the OBSL dialect name passed to
    the compiler (``"postgres"`` etc.).
    """

    name: str
    dialect: str
    execute: Callable[[str], list[dict[str, Any]]]
    # How this engine spells "these literal values, as a table" (#330). The
    # corpus seed is the right source for almost everything, but an aggregate
    # that only misbehaves past a double mantissa needs values the seed does
    # not contain, and every engine spells an inline row set differently.
    # Defaults to the UNION ALL form, which six of the eight accept.
    literal_rows: Callable[[str, str, list[int | None]], str] | None = None
    # The variables OBSL's own driver reads to reach this engine, for a test
    # that runs through ``db_executor.execute_sql`` and so sees the result
    # metadata a deployment sees. Set by the container fixtures; the cloud
    # fixtures connect with the variables already in the environment, and
    # DuckDB's database is in-memory, out of the driver's reach.
    connection_env: dict[str, str] = field(default_factory=dict)

    def day(self, value: date) -> date | datetime:
        """*value* as this engine's driver returns a date.

        Oracle has no type for a day alone: a ``DATE`` is a timestamp, and a
        date the SQL makes a day arrives as its midnight. OBSL reads it back as
        the date by the query's types (``result_schema.day_labels``); a test
        reading the driver's rows expects the midnight, so a time of day left
        in the value still fails.
        """
        if DialectRegistry.get(self.dialect).dates_as_timestamps:
            return datetime.combine(value, time())
        return value

    def create_as(self, table: str, select: str, options: str = "") -> str:
        """The statement that makes *table* of the rows of *select*."""
        if self.dialect == "mssql":
            return f"SELECT * INTO {table} FROM ({select}) AS made"
        return f"CREATE TABLE {table}{options} AS {select}"

    def rows_of(self, alias: str, column: str, values: list[int | None]) -> str:
        """A FROM-able source of one integer column holding *values*."""
        if self.literal_rows is not None:
            return self.literal_rows(alias, column, values)
        return _union_all_rows(alias, column, values, self.dialect)


def _cast_int(value: int | None, dialect: str) -> str:
    """A 64-bit integer literal, spelled for *dialect*."""
    # The 64-bit integer type is spelled differently per engine, and the NULL
    # case has to use the same spelling or the UNION legs disagree.
    type_name = {
        "clickhouse": "Nullable(Int64)",
        "bigquery": "INT64",
        "mysql": "SIGNED",
        "oracle": "NUMBER(19)",
    }.get(dialect, "BIGINT")
    return f"CAST({'NULL' if value is None else value} AS {type_name})"


def _union_all_rows(alias: str, column: str, values: list[int | None], dialect: str) -> str:
    legs = " UNION ALL ".join(f"SELECT {_cast_int(v, dialect)} AS {column}" for v in values)
    return f"({legs}) {alias}"


# ---------------------------------------------------------------------------
# DuckDB (in-memory, fed by the same seed loader so it's byte-comparable
# to the other vendors — *not* the bundled .duckdb file path)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_duckdb() -> VendorTarget:
    duckdb_mod = pytest.importorskip("duckdb", reason="duckdb required for duckdb vendor exec")
    conn = duckdb_mod.connect(":memory:")
    seed_duckdb(conn)

    def _execute(sql: str) -> list[dict[str, Any]]:
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

    try:
        yield VendorTarget(name="duckdb", dialect="duckdb", execute=_execute)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_postgres() -> VendorTarget:
    psycopg2 = pytest.importorskip("psycopg2", reason="psycopg2 required for postgres vendor exec")
    with PostgresContainer("postgres:16") as pg:
        conn = psycopg2.connect(
            host=pg.get_container_host_ip(),
            port=pg.get_exposed_port(5432),
            user=pg.username,
            password=pg.password,
            dbname=pg.dbname,
        )
        # Seed inside an explicit transaction so the bulk inserts commit
        # atomically; flip to autocommit afterwards so a single failing
        # test query doesn't abort the connection state and cascade into
        # ``InFailedSqlTransaction`` errors on every subsequent test.
        conn.autocommit = False
        seed_postgres(conn)
        conn.autocommit = True

        def _execute(sql: str) -> list[dict[str, Any]]:
            # Close cursor after every query so a failure in one test
            # never leaks into the next; psycopg2's per-cursor state is
            # surprisingly sticky when a query raises mid-fetch.
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

        env = {
            "POSTGRES_HOST": pg.get_container_host_ip(),
            "POSTGRES_PORT": str(pg.get_exposed_port(5432)),
            "POSTGRES_DBNAME": pg.dbname,
            "POSTGRES_USER": pg.username,
            "POSTGRES_PASSWORD": pg.password,
            "POSTGRES_SCHEMA": "public",
        }
        try:
            yield VendorTarget(
                name="postgres", dialect="postgres", execute=_execute, connection_env=env
            )
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_mysql() -> VendorTarget:
    pymysql = pytest.importorskip("pymysql", reason="pymysql required for mysql vendor exec")
    with MySqlContainer("mysql:8.0") as my:
        # Seed as root so the GRANT step succeeds; the test's actual
        # connection then uses the regular ``test`` user.
        root_conn = pymysql.connect(
            host=my.get_container_host_ip(),
            port=int(my.get_exposed_port(3306)),
            user="root",
            password=my.root_password,
            database=my.dbname,
        )
        try:
            seed_mysql(root_conn, grant_user=my.username)
        finally:
            root_conn.close()

        conn = pymysql.connect(
            host=my.get_container_host_ip(),
            port=int(my.get_exposed_port(3306)),
            user=my.username,
            password=my.password,
            database=my.dbname,
        )

        def _execute(sql: str) -> list[dict[str, Any]]:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

        env = {
            "MYSQL_HOST": my.get_container_host_ip(),
            "MYSQL_PORT": str(my.get_exposed_port(3306)),
            "MYSQL_DATABASE": my.dbname,
            "MYSQL_USER": my.username,
            "MYSQL_PASSWORD": my.password,
        }
        try:
            yield VendorTarget(name="mysql", dialect="mysql", execute=_execute, connection_env=env)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# ClickHouse
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_clickhouse() -> VendorTarget:
    clickhouse_connect = pytest.importorskip(
        "clickhouse_connect", reason="clickhouse-connect required for clickhouse vendor exec"
    )
    # Access management lets a test create a user whose profile is read-only.
    container = ClickHouseContainer("clickhouse/clickhouse-server:latest").with_env(
        "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT", "1"
    )
    with container as ch:
        client = clickhouse_connect.get_client(
            host=ch.get_container_host_ip(),
            port=int(ch.get_exposed_port(8123)),
            username=ch.username,
            password=ch.password,
            database=ch.dbname,
        )
        seed_clickhouse(client)

        def _execute(sql: str) -> list[dict[str, Any]]:
            res = client.query(sql)
            return [dict(zip(res.column_names, row, strict=True)) for row in res.result_rows]

        env = {
            "CLICKHOUSE_HOST": ch.get_container_host_ip(),
            "CLICKHOUSE_PORT": str(ch.get_exposed_port(8123)),
            "CLICKHOUSE_USERNAME": ch.username,
            "CLICKHOUSE_PASSWORD": ch.password,
            "CLICKHOUSE_DATABASE": ch.dbname,
        }
        try:
            yield VendorTarget(
                name="clickhouse", dialect="clickhouse", execute=_execute, connection_env=env
            )
        finally:
            client.close()


# ---------------------------------------------------------------------------
# Oracle
# ---------------------------------------------------------------------------

#: Oracle AI Database Free, the release line the dialect is written for (23ai,
#: renamed 26ai). ``slim`` leaves out features no test needs.
ORACLE_IMAGE = "gvenzl/oracle-free:23-slim"


@pytest.fixture(scope="session")
def vendor_oracle() -> VendorTarget:
    """Oracle Free in a container, read through ``ob-oracle`` as OBSL reads it.

    The image creates the app user the tests query as; the seed runs as
    ``SYSTEM``, which can create the ``orionbelt_1`` schema (a user) and grant
    the app user ``SELECT`` on it. Reading through the driver gives the tests
    the values and the session OBSL gets: exact decimals, ISO date formats and
    a binary sort, whatever the machine's language settings.
    """
    oracledb = pytest.importorskip("oracledb", reason="oracledb required for oracle vendor exec")
    ob_oracle = pytest.importorskip("ob_oracle", reason="ob-oracle required for oracle vendor exec")
    # Here rather than at the top, so that a testcontainers without the module
    # skips Oracle alone and not every vendor.
    oracle_containers = pytest.importorskip(
        "testcontainers.community.oracle", reason="testcontainers' Oracle module required"
    )
    container = oracle_containers.OracleDbContainer(
        ORACLE_IMAGE, username="obsl", password="obsl_vendor_exec"
    )
    with container as ora:
        host = ora.get_container_host_ip()
        port = int(ora.get_exposed_port(1521))
        admin = oracledb.connect(
            user="system", password=ora.oracle_password, dsn=f"{host}:{port}/FREEPDB1"
        )
        try:
            seed_oracle(admin, grant_user=ora.username)
        finally:
            admin.close()

        conn = ob_oracle.connect(
            host=host,
            port=port,
            service_name="FREEPDB1",
            user=ora.username,
            password=ora.password,
            autocommit=True,
        )

        def _execute(sql: str) -> list[dict[str, Any]]:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

        env = {
            "ORACLE_HOST": host,
            "ORACLE_PORT": str(port),
            "ORACLE_SERVICE_NAME": "FREEPDB1",
            "ORACLE_USER": ora.username,
            "ORACLE_PASSWORD": ora.password,
        }
        try:
            yield VendorTarget(
                name="oracle", dialect="oracle", execute=_execute, connection_env=env
            )
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# SQL Server
# ---------------------------------------------------------------------------

#: The oldest release ``ob-mssql`` connects to, unless a run names another:
#: ``OBSL_TEST_MSSQL_RELEASE=2025`` has the optimizer of compatibility level 170,
#: which Azure SQL has too, and on which a query can be a thousand times slower.
MSSQL_RELEASE = os.environ.get("OBSL_TEST_MSSQL_RELEASE") or "2022"
MSSQL_IMAGE = f"mcr.microsoft.com/mssql/server:{MSSQL_RELEASE}-latest"


@pytest.fixture(scope="session")
def vendor_mssql() -> VendorTarget:
    """SQL Server in a container, read through ``ob-mssql`` as OBSL reads it.

    Starting it accepts Microsoft's licence terms for the image
    (``ACCEPT_EULA``, which testcontainers sets). Not encrypted: the server's
    certificate is one it made itself, which python-tds cannot accept.

    ``ob-mssql`` reads through the ADBC driver where it finds one, and OBSL's
    own connections, some in a process of their own, choose the same way. A run
    meant for one client names it in ``OBSL_TEST_MSSQL_BACKEND`` (``adbc`` or
    ``pytds``) and fails here if the other is chosen.
    """
    ob_mssql = pytest.importorskip("ob_mssql", reason="ob-mssql required for mssql vendor exec")
    mssql_containers = pytest.importorskip(
        "testcontainers.community.mssql", reason="testcontainers' SQL Server module required"
    )
    container = mssql_containers.SqlServerContainer(
        MSSQL_IMAGE, password="Obsl_vendor_exec1"
    ).with_env("MSSQL_MEMORY_LIMIT_MB", "2048")
    with container as ms:
        host, port = ms.get_container_host_ip(), int(ms.get_exposed_port(1433))
        sign_in = {"user": ms.username, "password": ms.password, "encrypt": False}
        with ob_mssql.connect(host, port=port, autocommit=True, **sign_in) as admin:
            admin.cursor().execute("CREATE DATABASE obsl")
        conn = ob_mssql.connect(host, port=port, database="obsl", autocommit=True, **sign_in)
        wanted = os.environ.get("OBSL_TEST_MSSQL_BACKEND") or conn.backend
        assert conn.backend == wanted, f"ob-mssql reads through {conn.backend}, not {wanted}"
        seed_mssql(conn)

        def _execute(sql: str) -> list[dict[str, Any]]:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

        env = {
            "MSSQL_HOST": host,
            "MSSQL_PORT": str(port),
            "MSSQL_DATABASE": "obsl",
            "MSSQL_USER": ms.username,
            "MSSQL_PASSWORD": ms.password,
            "MSSQL_ENCRYPT": "false",
        }
        try:
            yield VendorTarget(name="mssql", dialect="mssql", execute=_execute, connection_env=env)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Snowflake (live account — no container exists for it)
# ---------------------------------------------------------------------------


def snowflake_sign_in() -> dict[str, str]:
    """How the Snowflake test user signs in, chosen as OBSL chooses: a key
    pair (``SNOWFLAKE_PRIVATE_KEY_FILE``, and ``SNOWFLAKE_PRIVATE_KEY_FILE_PWD``
    for an encrypted key) or ``SNOWFLAKE_PASSWORD``.

    Both set are refused here as OBSL refuses them, with its message, rather
    than this fixture connecting and every test through OBSL failing.
    """
    from ob_flight.db_router import get_credentials

    credentials = get_credentials("snowflake")
    sign_in = {
        name: credentials[name]
        for name in ("password", "private_key_file_pwd")
        if credentials.get(name)
    }
    if credentials.get("private_key_file"):
        sign_in["private_key_file"] = os.path.expanduser(credentials["private_key_file"])
    return sign_in


@pytest.fixture(scope="session")
def vendor_snowflake() -> VendorTarget:
    """Live Snowflake, seeded out of band from ``seed_sql/snowflake/``.

    The cloud vendors have no testcontainer, so the seed is applied once by
    ``scripts/seed_cloud_vendor.py`` rather than per session: re-loading 26k
    rows over the network on every run would dominate the suite, and the data
    is static. The fixture asserts the schema is present and current rather
    than creating it, so a stale or missing seed fails loudly here instead of
    surfacing as a row-count mismatch in every test.

    Skipped unless ``SNOWFLAKE_ACCOUNT`` and friends are set, with a key file
    or a password (:func:`snowflake_sign_in`).
    """
    connector = pytest.importorskip(
        "snowflake.connector",
        reason="snowflake-connector-python required for snowflake vendor exec",
    )
    missing = [
        name
        for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_DATABASE")
        if not os.environ.get(name)
    ]
    if not (os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE") or os.environ.get("SNOWFLAKE_PASSWORD")):
        missing.append("SNOWFLAKE_PRIVATE_KEY_FILE or SNOWFLAKE_PASSWORD")
    if missing:
        pytest.skip(f"Snowflake credentials not configured: {', '.join(missing)}")

    conn = connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE"),
        database=os.environ["SNOWFLAKE_DATABASE"],
        **snowflake_sign_in(),
    )

    def _execute(sql: str) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(sql)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

    try:
        _require_seed("snowflake", _execute, f'"{SEED_SCHEMA}"."sales"')
        yield VendorTarget(name="snowflake", dialect="snowflake", execute=_execute)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# BigQuery (live project — no container exists for it)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_bigquery() -> VendorTarget:
    """Live BigQuery, seeded out of band from ``seed_sql/bigquery/``.

    ``orionbelt_1`` is the dataset; the project comes from the client, so the
    model's two-part ``dataset.table`` reference resolves without a
    ``database:`` field. Skipped unless ``BIGQUERY_PROJECT`` is set.
    """
    bigquery = pytest.importorskip(
        "google.cloud.bigquery", reason="google-cloud-bigquery required for bigquery vendor exec"
    )
    project = os.environ.get("BIGQUERY_PROJECT")
    if not project:
        pytest.skip("BIGQUERY_PROJECT not set")

    client = bigquery.Client(project=project, location=os.environ.get("BIGQUERY_LOCATION"))

    def _execute(sql: str) -> list[dict[str, Any]]:
        return [dict(row) for row in client.query(sql).result()]

    try:
        _require_seed("bigquery", _execute, f"`{SEED_SCHEMA}`.`sales`")
        yield VendorTarget(name="bigquery", dialect="bigquery", execute=_execute)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Databricks (live workspace — no container exists for it)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_databricks() -> VendorTarget:
    """Live Databricks SQL warehouse, seeded out of band from ``seed_sql/databricks/``.

    ``orionbelt_1`` is the schema and the catalog comes from the connection,
    so the model's two-part reference resolves as-is. Skipped unless the
    workspace variables are set, and again if the warehouse cannot be reached
    — a stopped warehouse answers ``BAD_REQUEST: Cannot create the resource``
    rather than a connection error, so that is treated as unavailable too.
    """
    dbsql = pytest.importorskip(
        "databricks.sql", reason="databricks-sql-connector required for databricks vendor exec"
    )
    host = os.environ.get("DATABRICKS_SERVER_HOSTNAME")
    http_path = os.environ.get("DATABRICKS_HTTP_PATH")
    token = os.environ.get("DATABRICKS_TOKEN") or os.environ.get("DATABRICKS_ACCESS_TOKEN")
    if not (host and http_path and token):
        pytest.skip("Databricks workspace variables not configured")

    try:
        conn = dbsql.connect(
            server_hostname=host,
            http_path=http_path,
            access_token=token,
            catalog=os.environ.get("DATABRICKS_CATALOG", "main"),
        )
    except Exception as exc:  # noqa: BLE001 — an unreachable warehouse is a skip, not a failure
        pytest.skip(f"Could not connect to Databricks: {exc}")

    def _execute(sql: str) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(sql)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

    try:
        _require_seed("databricks", _execute, f"`{SEED_SCHEMA}`.`sales`")
        yield VendorTarget(name="databricks", dialect="databricks", execute=_execute)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dremio (local container from ``demo/dremio`` - no testcontainer module)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vendor_dremio() -> VendorTarget:
    """Dremio over Arrow Flight SQL, with no commerce seed.

    Nothing seeds Dremio with the corpus, so only tests that build their own
    tables use this fixture, in ``$scratch``. Start the engine and its admin
    user as ``scripts/probe_types.py`` describes, then set ``DREMIO_HOST``,
    ``DREMIO_PORT``, ``DREMIO_USERNAME`` and ``DREMIO_PASSWORD``. Skipped
    unless ``DREMIO_HOST`` is set, and again if the engine cannot be reached.
    """
    flightsql = pytest.importorskip(
        "adbc_driver_flightsql.dbapi",
        reason="adbc-driver-flightsql required for dremio vendor exec",
    )
    host = os.environ.get("DREMIO_HOST")
    if not host:
        pytest.skip("DREMIO_HOST not set")
    options = {
        "username": os.environ.get("DREMIO_USERNAME", ""),
        "password": os.environ.get("DREMIO_PASSWORD", ""),
    }
    uri = f"grpc://{host}:{os.environ.get('DREMIO_PORT', '32010')}"
    try:
        conn = flightsql.connect(uri, db_kwargs=options, autocommit=True)
    except Exception as exc:  # noqa: BLE001 - an unreachable engine is a skip, not a failure
        pytest.skip(f"Could not connect to Dremio: {exc}")

    def _execute(sql: str) -> list[dict[str, Any]]:
        # One cursor per statement: ADBC skips re-preparing an unchanged
        # statement, and Dremio then answers with the previous rows.
        cur = conn.cursor()
        try:
            cur.execute(sql)
            if sql.lstrip().upper().startswith(("CREATE", "DROP")):
                # A statement only runs once its answer is fetched. A DROP
                # answer (ok, summary) is described NOT NULL and streamed
                # nullable, which ADBC refuses after the drop has happened;
                # nothing in it is needed.
                try:
                    cur.fetchall()
                except Exception as exc:  # noqa: BLE001 - re-raised unless it is that mismatch
                    if "inconsistent schema" not in str(exc):
                        raise
                return []
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
        finally:
            cur.close()

    try:
        yield VendorTarget(name="dremio", dialect="dremio", execute=_execute)
    finally:
        conn.close()
