---
description: "Connect one OrionBelt server to several databases, including two of the same dialect, by naming them in the environment and letting each model pick its own with settings.defaultDataSource."
---

# Data Sources

A **data source** is a database the server can run queries on. Configured the
classic way, with `DB_VENDOR` and one set of variables per dialect
(`POSTGRES_HOST`, `SNOWFLAKE_ACCOUNT`, ...), a server reaches one database per
dialect. **Named data sources** lift that limit: declare as many as you need in
the environment, two Postgres databases included, and let each model say which
one its queries run on.

Nothing changes for a deployment that declares no named sources: every query
runs on the dialect's variables as before, and result-cache keys stay the same.

## Declaring data sources

List the names in `OBSL_DATABASES` and give each its dialect and connection
settings behind a `DB_<NAME>_` prefix:

```bash
OBSL_DATABASES=crm,shop-eu,shop-us

DB_CRM_TYPE=postgres
DB_CRM_DESCRIPTION=CRM: customers, returns
DB_CRM_POSTGRES_HOST=crm.internal
DB_CRM_POSTGRES_DBNAME=crm

DB_SHOP_EU_TYPE=mysql
DB_SHOP_EU_DESCRIPTION=EU web shop
DB_SHOP_EU_MYSQL_HOST=eu.shop.internal
DB_SHOP_US_TYPE=mysql
DB_SHOP_US_MYSQL_HOST=us.shop.internal

# Unprefixed values are defaults every named source of that dialect shares
MYSQL_USER=reporting
MYSQL_PASSWORD=...
MYSQL_DATABASE=shop
```

Each source reads its dialect's usual variables (see
[Drivers](../drivers.md#db_vendor-and-credentials)) with the prefix in front. A
variable the source does not set falls back to the unprefixed one, so the two
shops above share a user, password and database name and differ only in host.

A DuckDB source can also read Parquet, CSV and JSON files and Iceberg tables in
place, with no database file: see [Files and Lakehouse
Tables](files-and-lakehouse.md) for its setup statements and memory settings.

| Rule | Behavior |
|---|---|
| `OBSL_DATABASES` | Comma-separated names. Their order is the order sources are listed in |
| Prefix | `DB_` + the name upper-cased, every run of other characters turned into `_`: `shop-eu` reads `DB_SHOP_EU_*` |
| `DB_<NAME>_TYPE` | Required. One of `bigquery`, `clickhouse`, `databricks`, `dremio`, `duckdb`, `mssql` (SQL Server), `mysql`, `oracle`, `postgres`, `snowflake` (`postgresql` is accepted for `postgres`) |
| `DB_<NAME>_DESCRIPTION` | Optional. What the source holds, shown wherever sources are listed |
| `DB_<NAME>_POOL_SIZE` | Optional. Idle connections kept for the source; falls back to `DB_POOL_SIZE`, then 5 |
| `DB_<NAME>_CONNECTION_IDLE_SECONDS` | Optional. How long an idle connection is kept; falls back to `DB_CONNECTION_IDLE_SECONDS`, then 300 seconds on SQL Server and no limit elsewhere |
| `DB_<NAME>_MAX_CONNECTIONS` | Optional. Connections of the source in use at once, by REST, pgwire, Flight SQL and federated legs together; falls back to `DB_MAX_CONNECTIONS`, then 10. `0` means no limit. A query past it waits its turn, in order of arrival |
| `DB_<NAME>_ACQUIRE_TIMEOUT_SECONDS` | Optional. How long a query waits for one of those connections; falls back to `DB_ACQUIRE_TIMEOUT_SECONDS`, then 30. A query still waiting then is refused with `DATA_SOURCE_BUSY` (HTTP 503), naming the source and the setting to raise |
| `DB_<NAME>_KEY_INJECTION_MAX_KEYS` | Optional. The most keys a [federated query](federation.md#key-injection) lists or [maps](federation.md#key-maps) in a leg on this source; falls back to `DB_KEY_INJECTION_MAX_KEYS`, then the engine's measured limit. `0` turns lists and maps off |
| `DB_<NAME>_TIMEZONE` | Optional. The IANA zone the source's sessions run in, which its timestamps without a zone are in; falls back to `DB_TIMEZONE`, then the zone [detected](model-format.md#which-zone-a-query-is-in) from the session. Declare it where none is detected (Databricks, Dremio) or the timestamps were written in another. A [federated query](federation.md#timestamps-without-a-time-zone) converts from it where the model has no `defaultTimezone`; results are labeled with the zone written into the SQL, not with it |
| Variable lookup | `DB_<NAME>_<VAR>`, then the unprefixed `<VAR>`, each under its own name before its [alternative spellings](#orionbelt-analytics-variable-names). A source's own value always wins over a shared default |
| Names | Compared ignoring case, spaces, dashes and underscores, so `Shop EU` means `shop-eu` |

The server refuses a declaration it cannot use, and says why: a name listed
twice, a name with no letters or digits, two names that would read the same
`DB_<NAME>_` variables (`shop.eu` and `shop/eu`), or a missing or unknown
`TYPE`.

### Dialects configured without a name

A dialect configured the classic way, with its unprefixed variables
(`POSTGRES_HOST`, `DUCKDB_DATABASE`, `SNOWFLAKE_ACCOUNT`, ...), is still a
source, **named after the dialect**: `postgres`, `duckdb`, ... That is how every
deployment worked before named sources, and how it keeps working. Once a
dialect has a named source, its unprefixed variables are only the shared
defaults of its named sources and no longer a source of their own.

## Choosing a model's data source

A model names the source its queries run on in its settings:

```yaml
settings:
  defaultDialect: mysql
  defaultDataSource: shop-eu
```

It is a name only, never credentials: the environment says where `shop-eu` is
and how to sign in, so the same model file runs unchanged against a test and a
production database. For every query the server picks the source in this order:

1. the source the model names in `settings.defaultDataSource`;
2. otherwise the only named source of the query's dialect;
3. otherwise, when the dialect has no named source, the dialect's own variables.

Two or more named sources of the dialect and no name in the model is an error,
not a guess: the query is refused with the candidates, for example
*"Model 'sales' runs on mysql, and 2 mysql data sources are configured
(shop-eu, shop-us). Set settings.defaultDataSource, or load the model with a
datasource."*

The source must be of the model's dialect. Where queries execute
(`QUERY_EXECUTE=true` or Flight), a model naming a source that is not
configured, or one of another dialect, fails to load with
`DATA_SOURCE_UNAVAILABLE`. For `MODEL_FILES` that is at startup, so a typo in a
name stops the deployment instead of failing its first query. The error's `context.reason`
says which case it is (`unknownSource`, `dialectMismatch`, `ambiguousSource`,
`invalidConfiguration`, `extensionOutdated`), and a misspelt name is answered with
the configured names it is close to: *"Did you mean 'shop-eu'?"*

### A data object's own source

A data object can name its source in `dataSource`, which wins over the model's
`settings.defaultDataSource`:

```yaml
dataObjects:
  Orders:
    code: orders
    dataSource: shop-eu
```

A data object read through `nestedIn` comes from its parent's table and takes
the parent's source. Load-time checks cover these names too: where queries
execute, an unknown one fails the load at `dataObjects.<name>.dataSource`.

### Queries across data sources

A query reading data objects of several sources is a *federated query*: it is
compiled into one query per source, a *leg*, each written in its source's
dialect, and a DuckDB query combining their results. Every surface that
executes queries runs it the same way, through the result cache they share.
The answer is the one a single database holding all the tables would return,
or the query is refused with a named `FEDERATION_*` error.

A query on such a model that reads only one source is not split: it runs on
that source, written in its dialect.

[Federated Queries](federation.md) explains how a query is split, where each
filter runs, how each aggregation is combined, the run time settings, and every
limitation.

### One model on several databases

[Model load](../api/endpoints.md#post-v1sessionssession_idmodels) takes a
`datasource` that replaces the model's `settings.defaultDataSource`:

```bash
curl -X POST "$OBSL/v1/sessions/$SESSION/models" -H 'Content-Type: application/json' \
  -d "{\"model_yaml\": $(jq -Rs . < sales.yaml), \"datasource\": \"shop-us\"}"
```

The same YAML loaded with another source is another model, with its own
`model_id` and its own result-cache entries. The override replaces the model's
default only: a data object naming its own `dataSource` keeps it. With `MODEL_FILES`, keep one file
per source, each with its own `name:` and `defaultDataSource`, so BI tools pick
`sales_eu` or `sales_us` by their database field.

From the command line, `--datasource` does the same for a local run:

```bash
obsl execute sales.yaml -q query.json --datasource shop-us
```

## Listing the data sources

```bash
obsl datasources                      # local configuration
obsl datasources --server https://your-host
curl "$OBSL/v1/datasources"
```

```json
{
  "datasources": [
    {"name": "crm", "dialect": "postgres", "description": "CRM: customers, returns",
     "target": {"dbname": "crm"}},
    {"name": "shop-eu", "dialect": "mysql", "description": "EU web shop",
     "target": {"database": "shop"}}
  ]
}
```

A listing shows the name, dialect, description and **target**, the database it
reads, and never a host, user, password or token. What may be shown is a fixed
list per dialect, so a credential variable added to a driver later stays
hidden:

| Dialect | Target shown |
|---|---|
| BigQuery | project |
| ClickHouse | database |
| Databricks | catalog, schema |
| MySQL, SQL Server | database |
| Oracle | service name, schema |
| Postgres | dbname, schema |
| Snowflake | database, schema |
| DuckDB, Dremio | nothing (a MotherDuck database string can carry its token) |

The model's own setting shows in `model_settings.defaultDataSource` of
[`GET /v1/settings`](../api/endpoints.md#get-v1settings).

## Where it applies

Every surface that runs a model's SQL picks the source the same way, so the
same model reaches the same database however it is queried: REST
`query/execute`, `query/semantic-ql`, rule evaluation, the one-shot batch, value
search, the database `EXPLAIN` of `query/plan`, online validation, Arrow Flight
SQL, PostgreSQL wire and the CLI.

Online validation (`validate --online`, `POST .../validate?online=true`) probes
the source the model names. A model whose data objects are read from several
sources has each data object probed on its own source, in that source's
dialect, as its queries read it, and a data object read through `nestedIn` on
its parent's source; a source that cannot be reached is reported
where it is named, and the others are probed all the same. An explicit
`dialect` cannot point the probe at another source: one that differs from a
source's dialect is reported as `DATASOURCE_UNAVAILABLE`, naming both dialects.

A Flight query runs on the source it was planned with: the ticket is fetched by
a later call, which need not name the model again.

## Connection pools and the result cache

Connections are pooled per source, and the [result cache](result-cache.md) is
scoped to it. Both are keyed by a fingerprint of the source's dialect and
connection settings, secrets included, so:

- two names for the same database with the same credentials share a pool and
  cache entries, since they return the same rows;
- the same database reached with another user, password or key is another pool
  and another cache scope;
- a dialect configured without a name is scoped the same way, by its own
  settings. Its results cached before this rule were stored under the dialect
  alone, so they are read again once from the database after an upgrade.

The fingerprint is a hash and shows nothing of what went into it. For a key file,
BigQuery's credentials or Snowflake's private key, the file's content counts, not
only its path: a key replaced in place is a new login. Each query reads the key
file once, when it starts: its cache scope is built from that content, and its
connection signs in with that content, so a file replaced while the query runs
changes neither. This matters because a BigQuery credentials file can name
another service account, with other grants. The next query uses the new key.
A key file that cannot be read when the query starts fails the query; it is
not read again later. For DuckDB the
[setup and connection statements, memory, thread, spill and path settings](files-and-lakehouse.md)
count too: a pool hands out connections opened with one set of them, and the
paths a source may read decide what its queries can return.

Each pool also bounds the source's connections in use at once
(`MAX_CONNECTIONS`, default 10), whether a query runs through REST, pgwire,
Flight SQL or as a leg of a federated query, and whether its connection is
pooled or opened for it alone. Two names sharing a pool share that bound, set
by the first name a query used. Idle connections kept for reuse do not count
against it; at most `POOL_SIZE` of them are kept, and never more than the
bound. Waiting queries are served in order of arrival, so a steady stream of
new ones cannot starve one that came first.

## Logging in as the signed-in user

By default a data source logs in with one account for everyone: the
credentials in its variables. With `DB_<NAME>_AUTH=user` it logs in as the
**user who called OrionBelt** instead, so the database applies that user's own
grants, row-level security and masking, and its audit log names them.

```bash
OBSL_DATABASES=lakehouse
DB_LAKEHOUSE_TYPE=databricks
DB_LAKEHOUSE_AUTH=user
DB_LAKEHOUSE_DATABRICKS_SERVER_HOSTNAME=dbc-1234.cloud.databricks.com
DB_LAKEHOUSE_DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/abc123
```

It works for Databricks, Snowflake and BigQuery, and needs `AUTH_MODE=oidc`: OrionBelt
exchanges the caller's token for one issued for the database. Such a source
shares no connections between users, and caches results per user, for at most
five minutes. Set it up with
[Warehouse Single Sign-On](warehouse-sso/index.md): an overview, a guide per
warehouse, and a way to try it with a local Keycloak.

## How OBSL names itself to your database

Each connection OBSL opens to a data source carries the name
`orionbelt-semantic-layer/<version>`, for example
`orionbelt-semantic-layer/3.4.0`. Your database shows it next to the queries
OBSL runs, so you can tell them apart from other tools' queries.

| Database | Sent as | Where you see it |
| --- | --- | --- |
| BigQuery | The start of the User-Agent | Cloud Audit Logs: `protoPayload.requestMetadata.callerSuppliedUserAgent` |
| ClickHouse | The start of the User-Agent | `http_user_agent` in `system.query_log` and `system.processes` |
| Databricks | Inside the User-Agent | The Source column of Query History, and `user_agent` in `system.access.audit` |
| DuckDB, MotherDuck | DuckDB's `custom_user_agent` | MotherDuck: `USER_AGENT` in `MD_INFORMATION_SCHEMA.QUERY_HISTORY` (Business plan). Files read over HTTP: the User-Agent of each request |
| MySQL | The `program_name` connection attribute | `performance_schema.session_connect_attrs` |
| Oracle | The session's `PROGRAM` | `PROGRAM` in `V$SESSION` |
| Postgres | `application_name` | `pg_stat_activity` |
| SQL Server | The session's `program_name` | `program_name` in `sys.dm_exec_sessions` |
| Snowflake | Nothing | Snowflake's `application` setting is for its registered partners |
| Dremio | Nothing | |

## OBSL only reads, one statement at a time

OBSL only reads from your databases. Each connection it opens ends every
statement's transaction as soon as the statement finishes (auto-commit), so a
connection waiting in OBSL's pool holds no transaction and no lock. Where the
database has a setting for it, OBSL also opens the session read-only, so the
database itself refuses a write.

| Database | Auto-commit | Read-only session |
| --- | --- | --- |
| Postgres | Yes | Yes, `default_transaction_read_only=on`, sent as a startup option |
| MySQL | Yes | Yes, `SET SESSION TRANSACTION READ ONLY` |
| Oracle | No transaction stays open between reads: a query opens none | Yes, `ALTER SESSION SET READ_ONLY = TRUE` (Oracle refuses a write with ORA-28193) |
| Snowflake | Yes, also where an account or user turned `AUTOCOMMIT` off | No. What OBSL may write is what its role may write |
| SQL Server | Yes | No: it has no such setting. What OBSL may write is what its login may write |
| Dremio | Yes | No. What OBSL may write is what its user may write |
| DuckDB, MotherDuck | Yes | Yes, the database is opened read-only |
| ClickHouse | No transaction stays open between reads | Yes, `readonly = 2`, sent with each query. Level 2 still allows the `SETTINGS join_use_nulls = 1` that a query with an outer join ends with; level 1 would refuse it. A user whose profile already sets `readonly` keeps its own level, because ClickHouse doesn't let it be changed |
| BigQuery, Databricks | No transaction stays open between reads | No. What OBSL may write is what its account may write |

The read-only session is a second guard, against a mistake in OBSL itself.
What keeps OBSL from writing is the login it uses: give it one that can only
read, on every database.

Before 3.3.1, Postgres and MySQL connections did not auto-commit. After its
first query, a pooled connection stayed *idle in transaction* and held a lock on
every table it had read, so a `DROP TABLE`, `TRUNCATE` or `ALTER TABLE` from
another session (a nightly load, for example) waited for as long as OBSL ran.
On MySQL, every later query on that connection also read the data as it was at
the first one.

A connection pooler in front of Postgres, such as PgBouncer, has to pass the
`options` startup parameter through (PgBouncer: `ignore_startup_parameters`
must not list `options`). That was already needed when `POSTGRES_SCHEMA` is
set, which is sent the same way.

## OrionBelt Analytics variable names

The `DB_<NAME>_` prefix and naming rules match OrionBelt Analytics, so one
`.env` can declare the sources of both. OBSL keeps its own list variable
(`OBSL_DATABASES`, where Analytics reads `OBA_DATABASES`), as the two products
rarely serve the same set. Analytics' variable spellings are accepted when
OBSL's own are unset:

| OBSL | Also accepted |
|---|---|
| `POSTGRES_DBNAME` | `POSTGRES_DATABASE` |
| `POSTGRES_USER` | `POSTGRES_USERNAME` |
| `MYSQL_USER` | `MYSQL_USERNAME` |
| `SNOWFLAKE_USER` | `SNOWFLAKE_USERNAME` |
| `BIGQUERY_PROJECT` | `BIGQUERY_PROJECT_ID` |
| `BIGQUERY_CREDENTIALS_FILE` | `BIGQUERY_CREDENTIALS_PATH` |
| `DUCKDB_DATABASE` | `DUCKDB_DATABASE_PATH` |
| `DATABRICKS_ACCESS_TOKEN` | `DATABRICKS_TOKEN` |
| `MOTHERDUCK_ACCESS_TOKEN` | `MOTHERDUCK_TOKEN`, `motherduck_token` |

## Deployment

Data sources are plain environment variables, so they deploy like any other
setting.

**Docker:** put them in the env file:

```bash
docker run -p 8080:8080 -p 8815:8815 --env-file .env ralforion/orionbelt-semantic-layer-flight
```

**Cloud Run:** pass the settings as environment variables and the secrets from
Secret Manager. `OBSL_DATABASES` holds commas, so give `--set-env-vars` another
delimiter (`^;^` makes `;` separate the variables).

Pick an image with the drivers your sources need. The published API image
(`orionbelt-semantic-layer-api`) carries the DuckDB driver only; the Flight
image (`orionbelt-semantic-layer-flight`) carries all ten, and so does an API
image built with `docker build --build-arg OB_EXTRA=flight .`:

```bash
gcloud run deploy orionbelt-api --image ralforion/orionbelt-semantic-layer-flight \
  --set-env-vars "^;^QUERY_EXECUTE=true;OBSL_DATABASES=crm,shop-eu;DB_CRM_TYPE=postgres;DB_CRM_POSTGRES_HOST=10.0.0.5;DB_CRM_POSTGRES_DBNAME=crm;DB_SHOP_EU_TYPE=mysql;DB_SHOP_EU_MYSQL_HOST=10.0.0.6" \
  --set-secrets "DB_CRM_POSTGRES_PASSWORD=crm-postgres-password:latest,MYSQL_PASSWORD=shop-mysql-password:latest"
```

A changed source takes a restart (on Cloud Run, a new revision), like any
other setting. `/health` never connects to a database, so a slow or
unreachable warehouse cannot fail it.

There is no per-request choice of source. A model that names one, in
`settings.defaultDataSource` or with `datasource` at load, is bound to it: a
request cannot point it at another database, and a request for another dialect
is refused. A model that names none is not bound: each query runs on the source
of its dialect, the model's `defaultDialect` or a dialect the request asks for.
Name the source to bind a governed model.
