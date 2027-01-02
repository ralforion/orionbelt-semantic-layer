---
description: "PEP 249 DB-API 2.0 drivers for 10 databases plus an Arrow Flight SQL server extension, so DBeaver, Tableau and Python clients query OrionBelt models directly."
---

# DB-API 2.0 Drivers & Arrow Flight SQL

OrionBelt provides PEP 249 DB-API 2.0 drivers for 10 databases and an Arrow Flight SQL server extension that enables BI tools like DBeaver, Tableau, and Power BI to run OBML queries directly.

All drivers work against the **OrionBelt REST API in admin-curated mode** (`MODEL_FILES=<path>`). OBML queries are compiled transparently via `POST /v1/query/sql` — the user writes OBML, the driver returns SQL results.

## Package Overview

| Package               | Database                | Native Connector             | Dialect      | paramstyle | Arrow Support         |
| --------------------- | ----------------------- | ---------------------------- | ------------ | ---------- | --------------------- |
| `ob-driver-core`      | —                       | —                            | —            | —          | —                     |
| `ob-bigquery`         | BigQuery                | `google-cloud-bigquery`      | `bigquery`   | `pyformat` | `to_arrow()`          |
| `ob-duckdb`           | DuckDB                  | `duckdb`                     | `duckdb`     | `qmark`    | `fetch_arrow_table()` |
| `ob-postgres`         | PostgreSQL              | `adbc-driver-postgresql`     | `postgres`   | `qmark`    | ADBC native           |
| `ob-snowflake`        | Snowflake               | `snowflake-connector-python` | `snowflake`  | `pyformat` | `fetch_arrow_all()`   |
| `ob-clickhouse`       | ClickHouse              | `clickhouse-connect`         | `clickhouse` | `pyformat` | `query_arrow()`       |
| `ob-dremio`           | Dremio                  | `adbc-driver-flightsql`      | `dremio`     | `qmark`    | ADBC native           |
| `ob-databricks`       | Databricks              | `databricks-sql-connector`   | `databricks` | `pyformat` | `fetchall_arrow()`    |
| `ob-mysql`            | MySQL                   | ADBC MySQL driver (PyMySQL without it) | `mysql` | `format` | ADBC native |
| `ob-oracle`           | Oracle 23ai and later   | `oracledb` (thin mode)       | `oracle`     | `named`    | `fetch_arrow_table()` |
| `ob-mssql`            | SQL Server 2022 and later, Azure SQL | ADBC SQL Server driver (python-tds without it) | `mssql` | `format` | ADBC native |
| `ob-flight-extension` | Arrow Flight SQL server | `pyarrow.flight`             | all          | —          | —                     |

`ob-driver-core` is the shared foundation — PEP 249 exceptions, type codes, OBML detection, and the REST compilation bridge. All vendor drivers depend on it.

## How Drivers Work

```
Your Python App               OrionBelt API           Database
┌───────────────┐   HTTP      ┌───────────────┐
│ import ob_*   │ ─────────►  │ /v1/query/sql │  OBML → SQL
│               │ ◄─────────  │ (MODEL_FILES) │
│ cursor        │             └───────────────┘
│  .execute()   │   native protocol
│  .fetchall()  │ ─────────────────────────────► Snowflake / PG / ...
└───────────────┘
```

1. `cur.execute(query)` checks if the query is OBML (starts with `select:` + has `dimensions`/`measures`)
2. If OBML: sends `POST /v1/query/sql?dialect=<vendor>` to the API, gets back compiled SQL
3. Executes the compiled SQL on the database via the native connector
4. Plain SQL queries bypass the API entirely

## Prerequisites

The OrionBelt REST API must be running with at least one model preloaded:

```bash
# Multi-model (preferred): name each model with the OBML `name:` field
MODEL_FILES=models/sales.obml.yaml,models/marketing.obml.yaml uv run orionbelt-api
```

The driver picks a model via the `database` parameter (matches the OBML `name:`). With a single file loaded, the `/v1/query/sql` shortcut auto-resolves it without a `database` hint.

## Usage Examples

### DuckDB (in-process, no server needed)

```python
import ob_duckdb

conn = ob_duckdb.connect(database=":memory:")
with conn.cursor() as cur:
    # OBML query — compiled via API, executed on DuckDB
    cur.execute("""
select:
  dimensions:
    - Region
  measures:
    - Revenue
limit: 10
""")
    print(cur.fetchall())

    # Plain SQL — executed directly, no API call
    cur.execute("SELECT * FROM orders LIMIT 5")
    print(cur.fetchall())
```

### PostgreSQL

```python
import ob_postgres

conn = ob_postgres.connect(
    host="db.example.com",
    port=5432,
    dbname="analytics",
    user="app",
    password="secret",
)
with conn.cursor() as cur:
    cur.execute("""
select:
  dimensions:
    - Country
  measures:
    - Revenue
    - Order Count
""")
    for row in cur:
        print(row)
```

### Snowflake

```python
import ob_snowflake

conn = ob_snowflake.connect(
    account="xy12345",
    user="svc_orionbelt",
    password="secret",
    database="ANALYTICS",
    schema="PUBLIC",
    warehouse="COMPUTE_WH",
)
with conn.cursor() as cur:
    cur.execute("select:\n  measures:\n    - Revenue\n")
    print(cur.fetchone())
```

### ClickHouse

```python
import ob_clickhouse

conn = ob_clickhouse.connect(
    host="clickhouse.example.com",
    port=8123,
    username="default",
    password="secret",
    database="analytics",
)
with conn.cursor() as cur:
    cur.execute("select:\n  dimensions:\n    - Region\n  measures:\n    - Revenue\n")
    print(cur.fetchall())
```

### Databricks

```python
import ob_databricks

conn = ob_databricks.connect(
    server_hostname="adb-1234567890.azuredatabricks.net",
    http_path="/sql/1.0/warehouses/abc123",
    access_token="dapi...",
    catalog="hive_metastore",
    schema="default",
)
with conn.cursor() as cur:
    cur.execute("select:\n  dimensions:\n    - Region\n  measures:\n    - Revenue\n")
    print(cur.fetchall())
```

### Dremio

```python
import ob_dremio

conn = ob_dremio.connect(
    host="dremio.example.com",
    port=32010,
    username="user",
    password="secret",
    tls=True,
)
with conn.cursor() as cur:
    cur.execute("select:\n  dimensions:\n    - Region\n  measures:\n    - Revenue\n")
    print(cur.fetchall())
```

### Oracle

```python
import ob_oracle

conn = ob_oracle.connect(
    host="oracle.example.com",
    port=1521,
    service_name="FREEPDB1",
    user="obsl",
    password="secret",
    schema="SALES",
)
with conn.cursor() as cur:
    cur.execute("select:\n  dimensions:\n    - Region\n  measures:\n    - Revenue\n")
    print(cur.fetchall())
```

`ob-oracle` reads Oracle through python-oracledb in thin mode, so no Oracle
Instant Client is needed, and it refuses a server older than 23ai, naming its
version. Every query is fetched as Arrow. A `NUMBER(p, s)` arrives as the exact
decimal it is, and a whole `NUMBER` of up to 19 digits as `int64`; a `NUMBER`
without a precision arrives as a double, as python-oracledb reads it. Each
session sets ISO date formats, a point as the decimal character and a binary
sort, so a value does not depend on the client machine's language settings.

### SQL Server

```python
import ob_mssql

conn = ob_mssql.connect(
    host="sql.example.com",
    database="sales",
    user="obsl",
    password="secret",
)
with conn.cursor() as cur:
    cur.execute("select:\n  dimensions:\n    - Region\n  measures:\n    - Revenue\n")
    print(cur.fetchall())
```

`ob-mssql` needs no ODBC driver. It works as installed, through python-tds. For
large results, install the ADBC driver too: `ob-mssql` then uses it, and read
300,000 rows in 0.3 seconds instead of 2.2 in our test.

```bash
pip install dbc
dbc install mssql
```

The ADBC driver comes from Columnar as a closed-source binary under its own
licence, the Permissive Binary License. Both return the same Arrow types. The
Docker images that carry `ob-mssql` already have it.

The connection is encrypted and the server's certificate is checked:

| Your server | What to pass |
|---|---|
| Azure SQL, or a certificate from a public authority | Nothing |
| A certificate your company's own authority signed | `ssl_ca="/path/to/authority.pem"` |
| The certificate SQL Server makes for itself when it is given none | `trust_server_certificate=True`, with the ADBC driver. Someone between you and the server could then read the connection |
| No encryption, on a test machine | `encrypt=False`. The password is sent in the clear |

On Azure SQL you can sign in with Microsoft Entra ID instead of a user and
password:

| What signs in | What to pass |
|---|---|
| An app registration (service principal) | `entra_auth="service_principal"`, `tenant_id`, `client_id` and `client_secret` |
| The Azure resource the program runs on | `entra_auth="managed_identity"`; for a user-assigned identity, its `client_id` too |
| You, on your own machine, after `az login` | `entra_auth="cli"` |
| Whichever of these Azure's own search order finds first | `entra_auth="default"` |

The app or identity needs a user in the database. An Entra administrator of the
server creates it, here one that may only read:

```sql
CREATE USER [my-app] FROM EXTERNAL PROVIDER;
ALTER ROLE db_datareader ADD MEMBER [my-app];
```

The ADBC driver needs nothing more for this. Without it, install
`pip install "ob-mssql[entra]"`.

The connection has to be encrypted, so `encrypt=False`, or an `encrypt` in
`options` that turns encryption off, is refused.

A serverless Azure SQL database that is paused wakes up when it is connected to.
`connect()` waits for it, for up to two minutes.

It refuses a server older than SQL Server 2022, naming its version. A column of type
`SQL_VARIANT`, `GEOGRAPHY`, `GEOMETRY` or `HIERARCHYID` cannot be read: cast it
in the query.

There is no `read_only`, because SQL Server has no read-only session. Use a
login that may only read.

To run OrionBelt's own queries on SQL Server, set `DB_VENDOR=mssql` and the
variables [below](#db_vendor-and-credentials).

### Custom API URL

All drivers default to `http://localhost:8000`. Override with `ob_api_url`:

```python
conn = ob_duckdb.connect(ob_api_url="http://my-api:9000")
```

## connect() Parameters

### Common OrionBelt parameters (all drivers)

| Parameter    | Default                 | Description                                 |
| ------------ | ----------------------- | ------------------------------------------- |
| `ob_api_url` | `http://localhost:8000` | OrionBelt REST API URL                      |
| `ob_timeout` | `30`                    | HTTP timeout (seconds) for OBML compilation |

### Vendor-specific parameters

| Driver          | Parameters                                                                                |
| --------------- | ----------------------------------------------------------------------------------------- |
| `ob-duckdb`     | `database` (`:memory:`), `read_only`, `config`, `init_sql` (run on the connection and every cursor) |
| `ob-postgres`   | `dsn`, `host`, `port`, `dbname`, `user`, `password`, `sslmode`, `schema`, `autocommit`, `read_only` |
| `ob-mysql`      | `host`, `port`, `database`, `user`, `password`, `ssl_ca`, `ssl_cert`, `ssl_key`, `backend`, `autocommit`, `read_only` |
| `ob-snowflake`  | `account`, `user`, `password`, `database`, `schema`, `warehouse`, `role`, `authenticator`, `token`, `autocommit` |
| `ob-clickhouse` | `host`, `port`, `username`, `password`, `database`, `secure`, `read_only`, `settings` |
| `ob-dremio`     | `host`, `port`, `username`, `password`, `tls`, `db_kwargs`                                |
| `ob-databricks` | `server_hostname`, `http_path`, `access_token`, `catalog`, `schema`                       |
| `ob-oracle`     | `dsn`, `host`, `port`, `service_name`, `user`, `password`, `schema`, `client_name`, `autocommit`, `read_only`, `options`, `batch_size` |
| `ob-mssql`      | `host`, `port`, `database`, `user`, `password`, `entra_auth`, `tenant_id`, `client_id`, `client_secret`, `encrypt`, `trust_server_certificate`, `ssl_ca`, `backend`, `client_name`, `autocommit`, `options` |

The drivers' defaults are unchanged, so a program can write through them:
`ob-postgres`, `ob-mysql` and `ob-oracle` keep `autocommit` and `read_only` off, as the
DB-API specifies, `ob-mssql` keeps `autocommit` off, `ob-clickhouse` keeps `read_only` off, and `ob-snowflake`
keeps the account's or user's `AUTOCOMMIT` unless `autocommit` is passed. OBSL
turns them on for its own connections: see
[OBSL only reads, one statement at a time](guide/data-sources.md#obsl-only-reads-one-statement-at-a-time).

### Client name

`ob-bigquery`, `ob-clickhouse`, `ob-databricks`, `ob-duckdb`, `ob-mssql`,
`ob-mysql`, `ob-oracle` and `ob-postgres` take `client_name`, a `name/version` string that the database
shows next to the connection's queries. If you leave it unset, the driver sends
its vendor library's default. OBSL's own connections send
`orionbelt-semantic-layer/<version>`. The
[Data Sources guide](guide/data-sources.md#how-obsl-names-itself-to-your-database)
lists where each database shows it.

```python
conn = ob_postgres.connect(host="localhost", dbname="analytics", client_name="my-app/1.0")
```

## Running Driver Tests

Drivers are workspace packages. Tests run without external services — all native connectors and the REST API are mocked:

```bash
# Individual driver
uv run --package ob-duckdb --with pytest python -m pytest drivers/ob-duckdb/tests/ -v

# All drivers
for pkg in ob-driver-core ob-bigquery ob-duckdb ob-postgres ob-snowflake ob-clickhouse ob-dremio ob-databricks ob-mssql ob-mysql ob-oracle ob-flight-extension; do
  echo "=== $pkg ==="
  uv run --package $pkg --with pytest python -m pytest drivers/$pkg/tests/ -v
done
```

---

## DuckDB as a client

Besides being one of the ten warehouses OBSL compiles *to*, DuckDB can sit in
front of it and query the model, over either surface:

```sql
-- Postgres wire: the model becomes a table
INSTALL postgres; LOAD postgres;
SET pg_use_text_protocol = true;
SET pg_enable_remote_pushdown = false;  -- DuckDB 2.0.1 and later
ATTACH 'host=localhost port=5432 dbname=commerce user=obsl'
    AS obsl (TYPE postgres, READ_ONLY);

SELECT "Country Name", "Total Sales" FROM obsl.commerce.model;
```

Both routes, with TLS, authentication and their limitations, are covered in
**[Using DuckDB as a client](guide/duckdb.md)**.

## Arrow Flight SQL Server

The `ob-flight-extension` package adds an Arrow Flight SQL endpoint to the OrionBelt API. This enables BI tools that support the Arrow Flight protocol — DBeaver, Tableau (via JDBC), Power BI (via ODBC bridge) — to run OBML queries directly.

### Architecture

```
DBeaver / Tableau / Power BI
        │ Arrow Flight (gRPC, port 8815)
        ▼
┌────────────────────────────────┐
│  OrionBelt API                 │
│  ├── REST API  (:8080)         │  FastAPI endpoints
│  └── Flight SQL (:8815)        │  Arrow Flight server (daemon thread)
│        ├── OBML detection      │
│        ├── CompilationPipeline │  (direct, no HTTP hop)
│        └── Vendor driver       │  executes compiled SQL
└────────────┬───────────────────┘
             │ outbound TCP/HTTPS
             ▼
   Snowflake / PostgreSQL / ClickHouse / Databricks / Dremio / DuckDB / MySQL / Oracle / SQL Server
   (cloud or on-premise, wherever the database is)
```

The Flight server runs **inside** the API process as a daemon thread — it uses the `CompilationPipeline` directly (no REST call for compilation) and executes queries via the OB vendor drivers.

### Configuration

All settings are in `.env` (or environment variables). Pydantic-settings reads them automatically.

```env
# .env

# --- Core API (unchanged) ---
MODEL_FILES=models/sales.obml.yaml
API_SERVER_PORT=8000
LOG_LEVEL=INFO

# --- Arrow Flight SQL ---
FLIGHT_ENABLED=true
FLIGHT_PORT=8815
# AUTH_MODE=api_key            # require a key on every surface, Flight included
# API_KEYS=obsl_pat_...

# --- Database vendor ---
DB_VENDOR=postgres             # which driver to use for query execution

# --- Vendor credentials (match DB_VENDOR) ---
POSTGRES_HOST=db.example.com
POSTGRES_PORT=5432
POSTGRES_DBNAME=analytics
POSTGRES_USER=app
POSTGRES_PASSWORD=secret
```

### Settings Reference

| Variable           | Default  | Description                               |
| ------------------ | -------- | ----------------------------------------- |
| `FLIGHT_ENABLED`   | `false`  | Enable the Flight SQL server              |
| `FLIGHT_PORT`      | `8815`   | gRPC listen port                          |
| `DB_VENDOR`        | `duckdb` | Default vendor driver for query execution |

### DB_VENDOR and Credentials

`DB_VENDOR` selects which database driver the Flight server uses to execute compiled SQL:

| DB_VENDOR    | Driver        | Credential Environment Variables                                                                                             |
| ------------ | ------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `duckdb`     | ob-duckdb     | `DUCKDB_DATABASE` (a file, `:memory:`, or `md:<db>` for MotherDuck), `MOTHERDUCK_ACCESS_TOKEN` (required for `md:`), `DUCKDB_INIT_SQL`, `DUCKDB_CONNECTION_SQL`, `DUCKDB_ALLOWED_PATHS`; `DUCKDB_MEMORY_LIMIT`, `DUCKDB_THREADS`, `DUCKDB_SPILL_DIR`, `DUCKDB_SPILL_MAX_MB` ([Files and Lakehouse Tables](guide/files-and-lakehouse.md)); `DUCKDB_BACKEND=hardcharger` and `HARDCHARGER_*` to run a named source's queries on Hardcharger workers ([DuckDB Workers](guide/duckdb-workers.md)) |
| `postgres`   | ob-postgres   | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DBNAME`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_SCHEMA`                 |
| `snowflake`  | ob-snowflake  | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, `SNOWFLAKE_PASSWORD` or `SNOWFLAKE_PRIVATE_KEY_FILE` (key pair; `SNOWFLAKE_PRIVATE_KEY_FILE_PWD` for an encrypted key), `SNOWFLAKE_DATABASE`, `SNOWFLAKE_SCHEMA`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_ROLE` |
| `clickhouse` | ob-clickhouse | `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT`, `CLICKHOUSE_USERNAME`, `CLICKHOUSE_PASSWORD`, `CLICKHOUSE_DATABASE`                    |
| `dremio`     | ob-dremio     | `DREMIO_HOST`, `DREMIO_PORT`, `DREMIO_USERNAME`, `DREMIO_PASSWORD`                                                           |
| `databricks` | ob-databricks | `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`, `DATABRICKS_ACCESS_TOKEN` (or `DATABRICKS_TOKEN`), `DATABRICKS_CATALOG`, `DATABRICKS_SCHEMA` |
| `bigquery`   | ob-bigquery   | `BIGQUERY_PROJECT`, `BIGQUERY_LOCATION`, `BIGQUERY_CREDENTIALS_FILE`                                                         |
| `mssql`      | ob-mssql      | `MSSQL_HOST`, `MSSQL_PORT`, `MSSQL_DATABASE`, `MSSQL_USER`, `MSSQL_PASSWORD`, or `MSSQL_ENTRA_AUTH` with `MSSQL_TENANT_ID`, `MSSQL_CLIENT_ID`, `MSSQL_CLIENT_SECRET`; `MSSQL_SSL_CA`, `MSSQL_TRUST_SERVER_CERTIFICATE`, `MSSQL_ENCRYPT` ([which to set](#sql-server)) |
| `mysql`      | ob-mysql      | `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_DATABASE`, `MYSQL_USER`, `MYSQL_PASSWORD`                                                  |
| `oracle`     | ob-oracle     | `ORACLE_HOST`, `ORACLE_PORT`, `ORACLE_SERVICE_NAME` (or `ORACLE_DSN` for all three, not both), `ORACLE_USER`, `ORACLE_PASSWORD`, `ORACLE_SCHEMA` |

These variables configure one database per dialect. To reach several, two
Postgres databases for instance, declare them as
[named data sources](guide/data-sources.md) (`OBSL_DATABASES`): each reads the
same variables behind a `DB_<NAME>_` prefix, and each model picks its own with
`settings.defaultDataSource`.

### Running Locally

```bash
uv sync

# Start API + Flight SQL
FLIGHT_ENABLED=true MODEL_FILES=models/sales.obml.yaml uv run orionbelt-api
```

Or with a `.env` file:

```bash
uv sync
uv run orionbelt-api
# reads FLIGHT_ENABLED=true from .env
```

### Docker

Use `Dockerfile.flight` for on-premise deployments with Flight SQL enabled:

```bash
# Build
docker build -f Dockerfile.flight -t orionbelt-semantic-layer-flight .

# Run with .env file
docker run -p 8080:8080 -p 8815:8815 \
  --env-file .env \
  -v ./models:/models:ro \
  orionbelt-semantic-layer-flight
```

Or with explicit environment variables:

```bash
docker run -p 8080:8080 -p 8815:8815 \
  -e MODEL_FILES=/models/sales.obml.yaml \
  -e FLIGHT_ENABLED=true \
  -e DB_VENDOR=snowflake \
  -e SNOWFLAKE_ACCOUNT=xy12345 \
  -e SNOWFLAKE_USER=svc_orionbelt \
  -e SNOWFLAKE_PRIVATE_KEY_FILE=/secrets/svc_orionbelt.p8 \
  -e SNOWFLAKE_DATABASE=ANALYTICS \
  -e SNOWFLAKE_SCHEMA=PUBLIC \
  -e SNOWFLAKE_WAREHOUSE=COMPUTE_WH \
  -v ./models:/models:ro \
  -v ./secrets:/secrets:ro \
  orionbelt-semantic-layer-flight
```

Snowflake signs a service user in with a key pair rather than a password: a user
created with `TYPE = SERVICE` has no password at all. Generate the pair, give
Snowflake the public key, and point `SNOWFLAKE_PRIVATE_KEY_FILE` at the private one:

```bash
openssl genrsa 2048 | openssl pkcs8 -topk8 -nocrypt -out svc_orionbelt.p8
openssl rsa -in svc_orionbelt.p8 -pubout   # the public key: copy it without the BEGIN and END lines
```

```sql
CREATE USER svc_orionbelt TYPE = SERVICE RSA_PUBLIC_KEY = 'MIIBIjANBgkq...';
```

The image runs as a non-root user, so the key file it mounts must be readable by
that user. `SNOWFLAKE_PASSWORD` still works where Snowflake allows it. A source
signs in one way: a named source's own key file or password decides, and a shared
one counts only where it sets neither. Both set side by side are refused, with a
message naming them. Replacing the key file is a new login: connections and cached
results of the old key are not reused. Each query reads the key file once and signs
in with what it read, so a key replaced while a query runs takes effect from the next
query. It needs snowflake-connector-python 3.8.1 or later.

The container makes **outbound** connections to the database — no extra port mapping needed for that. Works with cloud databases (Snowflake, Databricks, etc.) out of the box.

### Docker Compose

```yaml
services:
  orionbelt:
    build:
      dockerfile: Dockerfile.flight
    ports:
      - "8080:8080" # REST API
      - "8815:8815" # Flight SQL
    env_file: .env
    volumes:
      - ./models:/models:ro
    restart: unless-stopped

  # Optional: local PostgreSQL for development
  postgres:
    image: postgres:16
    environment:
      POSTGRES_DB: analytics
      POSTGRES_USER: app
      POSTGRES_PASSWORD: secret
    ports:
      - "5432:5432"
```

With `.env`:

```env
MODEL_FILES=/models/sales.obml.yaml
FLIGHT_ENABLED=true
DB_VENDOR=postgres
POSTGRES_HOST=postgres
POSTGRES_PORT=5432
POSTGRES_DBNAME=analytics
POSTGRES_USER=app
POSTGRES_PASSWORD=secret
```

### Cloud Run

The Flight extension is **not needed** for Cloud Run deployments. Cloud Run uses the original `Dockerfile` (REST API only). The Flight SQL server is designed for on-premise or hybrid deployments where BI tools need direct database access via Arrow Flight.

### DBeaver Setup

1. **Download** the [Arrow Flight SQL JDBC driver](https://central.sonatype.com/artifact/org.apache.arrow/flight-sql-jdbc-driver) JAR (19.0.0 or newer) and install in Driver Manager:

<p align="center">
  <img src="../assets/apache_arrow_flight_driver.png" alt="Apache Arrow Flight SQL JSDB Driver" width="600">
</p>

2. **New Connection** > Apache Arrow Flight SQL
3. **Host:** your Docker host IP or `localhost`
4. **Port:** `8815`
5. **Database** (multi-model only): the model name (one of `GET /v1/models`). Leave empty in single-model mode — auto-resolve picks the only loaded model. The driver maps this field to the gRPC `database` metadata header.
6. **Authentication:** leave empty without auth; with `AUTH_MODE` on, any username and an API key (or, under `oidc`, an access token) as the password ([authentication](guide/authentication.md))
7. **Test Connection** > should show "Connected", `Server: OrionBelt Semantic Layer`, and the driver version.
8. In the SQL editor, write [OrionBelt Semantic QL](guide/semantic-ql.md):

```sql
-- aggregate, FROM the model's virtual table (or omit FROM entirely)
SELECT "Region", "Total Sales"
FROM   sales
WHERE  "Year" = 2025
ORDER  BY "Total Sales" DESC
LIMIT  100

-- hierarchical subtotals
SELECT "Region", "Country", "Total Sales"
FROM   sales
WITH ROLLUP

-- detail rows (raw mode) via qualified `"DataObject"."column"` refs
SELECT "Customers"."Customer Name", "Customers"."Country"
FROM   sales
LIMIT  100
```

Each loaded model appears in the schema browser as its own schema
(`orionbelt.<model_name>`) containing a virtual table named `model`
(columns = all dimensions + measures + metrics) and six introspection
views: `dimensions` / `measures` / `metrics` for BI-tool picker side
panels (one column per label) and `_dimensions_metadata` /
`_measures_metadata` / `_metrics_metadata` for full attribute rows
(name, data object, type, time grain, description, …). `SHOW TABLES`,
`DESCRIBE`, `information_schema.*`, and `pg_catalog.*` queries are
answered from the model and never touch the warehouse.

<p align="center">
  <img src="../assets/arrow_flight_dbeaver.png" alt="Arrow Flight DBeaver" width="900">
</p>

You can also query the virtual OBML tables:

<p align="center">
  <img src="../assets/arrow_flight_dbeaver_metrics.png" alt="Arrow Flight DBeaver" width="900">
</p>

#### Troubleshooting

| Symptom | Fix |
|---|---|
| **"Cannot cast GenericDataSource to SQLiteDataSource"** | DBeaver workspace stored the connection with the wrong provider (often after a DBeaver upgrade). Delete the connection and recreate it from scratch via *Database → New Database Connection → Apache Arrow Flight SQL*. Don't edit the workspace JSON in place. |
| **"No suitable driver found for jdbc:arrow-flight-sql://..."** | The Arrow Flight SQL driver lost its class registration. *Database → Driver Manager → Apache Arrow Flight SQL → Edit → Libraries* → re-download the JAR (19.0.0+), then use *Find Class* to re-register `org.apache.arrow.driver.jdbc.ArrowFlightJdbcDriver`. |
| **`Server: ?` in the connection-test dialog** | Server is on an older OBSL build that didn't populate `CommandGetSqlInfo`. Upgrade to v2.4.0+ — DBeaver will then show `Server: OrionBelt Semantic Layer`. |
| **`[NO_MODEL_SELECTED]` on connect** | Multiple models are loaded and you didn't set *Database*. Either set it to one of the names from `GET /v1/models`, or restart the server with a single model. |
| **`[RAW_SQL_REJECTED]` on a query you think is valid** | OBSL is a semantic layer — `SELECT * FROM <physical_table>` is rejected by design. Use the model's virtual table name (or omit `FROM`) and reference dim/measure labels. There is no flag to enable raw SQL. |
| **Smoke-test without DBeaver** | Run `uv run python examples/obsql.py 'SELECT version()'` — same Flight surface, no GUI dependencies. |

### Tableau Setup

1. Download the [Arrow Flight SQL JDBC driver](https://central.sonatype.com/artifact/org.apache.arrow/flight-sql-jdbc-driver) JAR
2. **Connect** > Other Databases (JDBC)
3. **URL:** `jdbc:arrow-flight-sql://host:8815?useEncryption=false`
4. Use Custom SQL with OBML query or plain SQL
