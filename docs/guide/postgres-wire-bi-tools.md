---
description: "The Postgres wire surface lets psql, JDBC, ODBC and BI tools connect to OrionBelt semantic models as though they were a Postgres database, with no BI connector to write."
---

# Connecting BI tools via the Postgres wire surface

OrionBelt's Postgres wire surface (`PGWIRE_ENABLED=true`) lets any
Postgres-compatible client query a loaded OBSL model — without
installing a custom JDBC driver, ODBC bridge, or Arrow Flight client.
Most BI tools ship a built-in Postgres connector that "just works".

This page is a step-by-step manual checklist for the four tools
covered by Step 5 of the
[Postgres wire plan](https://github.com/ralforion/orionbelt-semantic-layer/blob/main/design/PLAN_postgres_wire.md):
DBeaver, Tableau Desktop, Power BI Desktop, and Metabase.

## The Semantic Loop — Dremio + OrionBelt

![Dremio + OrionBelt Semantic Layer — the Full Circle: Dremio (Query Engine) → Postgres wire → OBSL → Dremio (Execution Engine)](../assets/dremio-orionbelt-full-circle.png)

Dremio is the flagship pgwire consumer in v2.5: register OBSL as a
Postgres source, and Dremio's federation engine pushes queries down
over the wire. With a Dremio-backed OBSL model (OBML
``settings.defaultDialect: dremio``) the loop closes — Dremio
queries OBSL via Postgres, OBSL compiles to Dremio's SQL dialect,
ob-dremio's Arrow Flight driver streams the result back through
Dremio's own execution engine. Governed semantics, no extra hop.

## TLS

The pgwire surface takes the same two settings the Flight one does, read by the
same loader:

```bash
PGWIRE_ENABLED=true \
PGWIRE_TLS_CERT=/certs/server.crt \
PGWIRE_TLS_KEY=/certs/server.key \
uv run orionbelt-api
```

Postgres does not start encrypted. The client sends an `SSLRequest`, the server
answers `S` or `N`, and only then is the socket upgraded — so configuring a
certificate makes the server *offer* TLS rather than demand it, and
`sslmode=disable` still connects. That is the protocol's own semantics, not a
weakening.

Measured against libpq (psycopg 3):

| `sslmode` | Result |
|---|---|
| `disable` | connects in the clear |
| `prefer` | encrypted when a certificate is configured, plaintext when not |
| `require` | encrypted, certificate not checked (but see [*certificate verify failed* with `require`](#certificate-verify-failed-with-require)) |
| `verify-ca` with `sslrootcert` | encrypted, certificate chain checked |
| `verify-full` | as above, plus the hostname |
| `verify-ca` with the wrong CA | **refused** |

Both settings or neither, and the same non-root file-permission caveat applies
as for Flight — see [Connecting via ADBC](adbc.md#from-docker). A
misconfiguration stops startup rather than silently answering `N` to every
`SSLRequest`, which would leave clients in the clear against a configuration
that reads as encrypted.

### Which certificate to deploy

The server holds one certificate; every client that checks it (`verify-ca`,
`verify-full`) must trust the authority that signed it. Which certificate the
server gets therefore decides what each BI user has to install:

| Server certificate (`PGWIRE_TLS_CERT`) | What a client needs to check it |
|---|---|
| From a public CA (Let's Encrypt, say) for the name clients connect to, `obsl.example.com` | Nothing to install: the CA is in every trust store. libpq 16 and later read the system's with `sslrootcert=system`; otherwise point `sslrootcert` at the CA's root certificate (ISRG Root X1 for Let's Encrypt) |
| From your organization's CA | That CA's certificate, given as `sslrootcert` |
| Self-signed | The certificate itself, given as `sslrootcert`, again at every renewal |

A certificate from a public CA is the one that asks nothing of the users, and
the server does not have to be reachable from the internet to get one: Let's
Encrypt's DNS challenge proves the name through a DNS record. Whatever its
source:

- `PGWIRE_TLS_CERT` holds the server's certificate followed by any
  intermediate ones, and `PGWIRE_TLS_KEY` its private key.
- The certificate names the host clients type (its Subject Alternative Name),
  or `verify-full`, which checks the name, refuses it.
- Clients connect with `sslmode=verify-full`, which checks both the authority
  and the name. `require` encrypts but would talk to any server that answers.

In a connection string, for libpq clients (`psql`, psycopg, psqlODBC, the
DuckDB postgres extension):

```text
host=obsl.example.com port=5432 dbname=<model> user=obsl sslmode=verify-full sslrootcert=/path/ca.crt
```

The PostgreSQL JDBC driver (DBeaver, DataGrip) takes the same two settings as
driver properties, `sslmode` and `sslrootcert`. Other tools set them wherever
their PostgreSQL driver keeps its SSL options.

### *certificate verify failed* with `require`

`sslmode=require` does not check the certificate, except in one case: given no
`sslrootcert`, libpq reads `~/.postgresql/root.crt`, and when that file exists
it checks the server against it, as `verify-ca` would. A user who keeps a root
certificate there for another database (a hosted Postgres with a Let's Encrypt
certificate, say) then gets

```text
SSL error: certificate verify failed
```

from an OrionBelt server whose certificate another authority signed. The file
is not wrong, it trusts a different authority. Any one of these fixes it:

- Give OrionBelt a certificate the file already trusts, as in the table above.
- Append OrionBelt's CA to `~/.postgresql/root.crt`; one file holds several
  certificates, one after another.
- Name the CA for this connection: `sslrootcert=/path/ca.crt`, best with
  `sslmode=verify-full`.

## 1. Common configuration

Start the OBSL server with the wire surface enabled:

```bash
DB_VENDOR=duckdb \
DUCKDB_DATABASE=examples/orionbelt_1_commerce.duckdb \
QUERY_EXECUTE=true \
PGWIRE_ENABLED=true \
PGWIRE_PORT=5432 \
MODEL_FILES=examples/orionbelt_1_commerce.yaml \
uv run orionbelt-api
```

Every client uses the same connection details:

| Setting | Value |
|---|---|
| Host | the machine running `orionbelt-api` (`localhost` for local dev) |
| Port | `PGWIRE_PORT` (default `5432`) |
| Database | the model addressing name — the OBML `name:` field or, lacking that, the file stem (e.g. `orionbelt_1_commerce`); or `orionbelt` to reach every loaded model, see [Several models in one connection](#several-models-in-one-connection) |
| Username | see [Logging in](#logging-in); in `trust` mode any non-empty string (`obsl`, the tool's default) |
| Password | see [Logging in](#logging-in); empty in `trust` mode |
| TLS / SSL | `disable` unless the server was started with `PGWIRE_TLS_CERT` / `PGWIRE_TLS_KEY` - see [TLS](#tls) above |

To list available model names, query the REST `GET /v1/models`
endpoint or check the server startup log.

### Logging in

What goes into a tool's username and password fields depends on how the
server signs callers in (`AUTH_MODE`):

| Server | Username | Password | TLS |
|---|---|---|---|
| `AUTH_MODE=none`, the default (`trust`) | any, `obsl` | empty | optional |
| `AUTH_MODE=api_key` | any | the API key | optional |
| `AUTH_MODE=oidc`, with a [BI token](bi-tokens.md) | the token's id: the 12 characters after `obsl_tok_`, as in `3f2a9c41b7e0` | the token, `obsl_tok_3f2a9c41b7e0_…` | optional; over TLS any username works |
| `AUTH_MODE=oidc`, with a service key | `obsl`; any name but a token's id, see below | a key from `API_KEYS` | optional |

Without TLS, the server checks the password with SCRAM-SHA-256: the key or
token never crosses the network, but the query results do, so use TLS on a
network you do not trust. SCRAM-SHA-256 has been PostgreSQL's default
password method since version 14, so current drivers handle it.

Without TLS, under `AUTH_MODE=oidc` with BI tokens on (`TOKEN_STORE_PATH`),
two forms of username are reserved for BI tokens: 12 lowercase hex
characters (`3f2a9c41b7e0`) and `tok_` followed by them (`tok_3f2a9c41b7e0`).
The server checks the password against that token only, so a service key
sent with such a username is refused. Log in with a service key as `obsl`.

A BI token acts as the person who created it, with the scopes they gave it,
until it expires or they revoke it. Revoking it also ends a connection that
is already open, at its next query. Create one on OrionBelt's `/tokens` page,
see [Tokens for BI Tools](bi-tokens.md). When you replace a token with a new
one, change both fields: without TLS the username is the token's id, and the
new token with the old id fails with "BI token is not valid". Your identity
provider's own access token works as the password too, over TLS only, but it
expires within the hour: a BI tool needs a BI token.

### Time zone

A query reads and reports the model's timestamps in one zone, written into its
SQL: the model's `queryTimezone`, else its `defaultTimezone`, else UTC. To ask
for another zone on one connection, set it there, as in Postgres:

```sql
SET TIME ZONE 'America/New_York';      -- also: SET timezone TO 'America/New_York'
SHOW timezone;                         -- America/New_York
SELECT "Order Date", "Total Sales" FROM commerce;
RESET timezone;                        -- the model's zone again; SET TIME ZONE DEFAULT does the same
```

| Case | What happens | What to do |
|---|---|---|
| The `TimeZone` a driver sends when it connects | Ignored. JDBC drivers such as DBeaver's send the computer's zone, so results would depend on whose computer ran the report | Send `SET TIME ZONE` once the connection is open, for example in the tool's connection init SQL |
| `SET TIME ZONE '+02:00'`, `SET TIME ZONE -7` | Refused: an offset says nothing about the clock changes | Name the zone: `'Europe/Berlin'` |
| `SET LOCAL TIME ZONE ...` | No effect: it lasts for a transaction, which OBSL does not keep | Use `SET TIME ZONE` |

A `timestamp_tz` column is sent as its clock time in that zone, a `timestamp`.
Where the model keeps the two times the clocks show twice apart
(`repeatedDSTHour: separate`), a column that tells them apart is a `timestamptz`
instead, and the connection is told the query's zone as its `TimeZone`, so
`psql` shows `2024-10-27 02:00:00+02` and `2024-10-27 02:00:00+01`. A BI tool may
show a `timestamptz` in the computer's zone. See
[The hour the clocks go back over](model-format.md#the-hour-the-clocks-go-back-over).

### Column types

Each column has the type the model declares for it, the same in a query result,
in `information_schema.columns` and `pg_attribute`, and in a zero-row probe
(`SELECT * FROM model WHERE 1=0`). A BI tool reads the type from any of these,
so they have to agree.

| Declared in the model | Postgres type |
|---|---|
| `int` | `bigint` (`int8`) |
| `float` | `double precision` (`float8`) |
| `decimal`, with `dataType: decimal(p, s)` or `sqlPrecision` / `sqlScale` | `numeric(p, s)` |
| `decimal` without a width | `numeric`, at the width the database returns |
| `date` | `date` |
| `timestamp`, `timestamp_tz` | `timestamp` (see [Time zone](#time-zone)) |
| `boolean` | `boolean` |
| `string` | `text` |

Where the database returns a column in a type the declared one cannot hold,
the column keeps the database's type. This depends on the type, never on the
values, so a prepared statement is sent the type it was described with:

| Case | Sent as |
|---|---|
| An integer total ClickHouse and Dremio sum in a decimal, exact past the `bigint` range | `numeric` |
| A `date` column the database returns as a timestamp | `timestamp` |

A decimal is padded to its declared scale but never rounded to it: a value
with more digits is sent as the database returned it.

Before 3.3.1 a query result sent an `int` as `float8`, a `decimal` dimension as
`float8` (losing its scale, and digits past about 15) and a `date` as
`timestamp`, while the catalog said `bigint`, `numeric` and `date`.

### Several models in one connection

Load several models with `MODEL_FILES=commerce.yaml,support.yaml`. You can
connect once per model, with the model's name as the database. Or connect
once with the database `orionbelt` and name the model in each query's
`FROM`:

```sql
SELECT "Country Name", "Total Sales" FROM commerce;
SELECT "Country Name", "Ticket Count" FROM support;

-- the support query again, in the forms BI tools write
SELECT "Country Name", "Ticket Count" FROM support."model";
SELECT "Country Name", "Ticket Count" FROM "orionbelt"."support"."model";
```

On this connection each model is a schema with a table `model`, and a
table for each of its [perspectives](model-format.md#perspectives). A BI
tool's schema browser lists every model under the one connection. A
connection to one model (`database=commerce`) lists that model only.

| Case | What happens | What to do |
|---|---|---|
| A query names two models (`JOIN`, `UNION`, a subquery) | Refused: a query reads one model | Attach the server in DuckDB and join the models there, see [DuckDB](#7-duckdb) |
| `FROM model`, no model name, several models loaded | Refused: the server cannot tell which model you mean | Write the model name: `FROM support."model"` |
| A `database=commerce` connection, a query naming another model (`FROM support`) | Refused (`MODEL_MISMATCH`): this connection reads only `commerce` | Connect with `database=support`, or with `database=orionbelt` and name the model in `FROM` |

### Perspectives

A model's perspective is a table beside `model`, named as the perspective,
with only its columns. Point a report at it and its field list is the
perspective's, not the whole model's:

```sql
SELECT "Country Name", "Total Sales" FROM finance;
SELECT * FROM commerce.finance;  -- every column of the perspective
```

`SELECT *` asks for every column at once. A model that cannot answer them
together (two measures that cannot be combined, say) refuses it with
`ALL_COLUMNS_UNANSWERABLE`, naming the reasons: select the columns you need.

A query of a perspective's table that names a column outside it is refused
with `NOT_IN_PERSPECTIVE`. Query `model` for the whole model. Arrow Flight
SQL lists the same tables.

A BI tool asks for a table's columns with `SELECT * FROM finance LIMIT 0`
(or `WHERE 1=0`), and gets them with no rows. A table named without its
schema (`finance`, `model`, `dimensions`) is the connected model's, as
Postgres reads it from the schema `current_schema()` reports. On
`database=orionbelt` with several models loaded, name the schema:
`commerce.finance`.

## 2. DBeaver

DBeaver Community speaks pgwire natively via its bundled PostgreSQL
JDBC driver.

1. **New Connection → PostgreSQL.** Fill in host, port, database
   (the model name), and the username and password from
   [Logging in](#logging-in) (`trust` mode: `obsl`, no password).
2. **Driver properties → SSL.** Against a server started without
   `PGWIRE_TLS_CERT`, `sslmode = disable`: the default `prefer` falls back
   to plaintext anyway. Against one with a certificate, `sslmode = verify-full`
   and `sslrootcert` set to the issuing CA's certificate, see
   [Which certificate to deploy](#which-certificate-to-deploy).
3. **Test connection.** DBeaver issues a flurry of pg_catalog probes
   immediately. Expect success.
4. **Schema browser → "main" schema → Tables.** You should see one
   entry per loaded model. Right-click → "View data" returns rows.
5. **SQL editor.** Try:

    ```sql
    SELECT "Sales Year", "Total Sales"
    FROM orionbelt_1_commerce
    LIMIT 10;
    ```

| Behaviour | Expected |
|---|---|
| Schema tree populates | ✅ |
| Column types displayed correctly | ✅ (via `information_schema.columns`) |
| Bind-parameterised query (DBeaver "Generate SELECT * LIMIT 100") | ✅ (extended-query protocol, Step 4) |
| `\d`-style metadata dialog | ⚠ partial — DBeaver may fall back to information_schema (works) |

## 3. Tableau Desktop

Tableau's PostgreSQL connector lives under **Connect → To a Server →
PostgreSQL**.

1. Enter the connection details from §1, with the username and password
   from [Logging in](#logging-in). Tick **Require SSL** only against a
   server with a certificate.
2. Tableau may probe `pg_catalog.pg_class` and `information_schema.tables`
   at connect time — these are answered by the catalog emulator. Its
   temp-table connect check (create a `"#..."` table, insert, read back,
   drop) also runs there.

!!! note "What the catalog emulator runs"
    Statements that are not semantic queries go to an in-memory catalog
    with no access outside the process. It accepts one statement at a time:
    a `SELECT` over `pg_catalog`, `information_schema` or a loaded model's
    OBSL objects (`model`, `dimensions`, `measures`, `metrics` and their
    `_*_metadata` views), or the `"#..."` temp-table cycle above. Anything
    else is refused with SQLSTATE `42501` and `CATALOG_QUERY_REJECTED`. If a
    BI tool's connect or browse step fails with that code, please report the
    statement it sent.
3. Once connected, drag the model table from the left panel onto the
   canvas to use it as a data source.
4. Drag a dimension (e.g. `Sales Year`) to *Rows* and a measure
   (e.g. `Total Sales`) to *Columns*. A bar chart renders.

| Behaviour | Expected |
|---|---|
| Connect succeeds | ✅ |
| Table list populates | ✅ |
| Live (non-extract) data refresh | ✅ |
| Custom SQL with parameters | ⚠ depends on the SQL — only `SELECT dim, measure FROM model` shapes round-trip |

## 4. Power BI Desktop (Windows only)

1. **Get Data → PostgreSQL database.** Server: `host:port`. Database:
   the model name.
2. Authentication: **Database** tab, with the user name and password from
   [Logging in](#logging-in); in `trust` mode leave the password empty.
3. After connecting, the Navigator shows the model table. Tick it and
   load.
4. Build a visual — drag the dimension and measure onto a chart.

Power BI defaults to *Import* mode. *DirectQuery* will run live
queries through pgwire on every interaction — works, but every chart
becomes a network round-trip.

## 5. Metabase

Self-hosted Metabase ships a Postgres connector.

1. **Admin → Databases → Add database → PostgreSQL.**
2. Fill in the connection details from §1, with the username and password
   from [Logging in](#logging-in). Leave SSL off against a server
   started without `PGWIRE_TLS_CERT`; against one with a certificate, turn it
   on and give it the issuing CA's certificate, see
   [Which certificate to deploy](#which-certificate-to-deploy).
3. Metabase scans `information_schema` at connect time to populate the
   "Data Reference" panel.
4. Build a Question via the GUI — the table appears under the
   database; pick a dimension + measure aggregation. Metabase
   generates `SELECT "Dimension", AGG("Measure") FROM table GROUP BY 1`,
   which OBSL routes through OBSQL.

| Behaviour | Expected |
|---|---|
| Database scan succeeds | ✅ |
| Question builder lists columns | ✅ |
| Aggregation queries return rows | ✅ |
| Custom-SQL questions with raw SQL | ⚠ only OBSL-shaped SQL works |

## 6. Dremio SQL Runner — catalog flip & Calcite quirks

Dremio is a federated query engine, not a passive Postgres client: every
query you write in its SQL Runner is parsed and validated by Apache
Calcite before any pushdown to OBSL. That introduces two shape
constraints that tools connecting directly to pgwire (DBeaver, Tableau,
psql) never hit.

### Dremio in front of OrionBelt with sign-in

When OrionBelt runs with `AUTH_MODE=oidc`, Dremio logs in with a
[BI token](bi-tokens.md). Create one on OrionBelt's `/tokens` page, then add
the source in Dremio:

1. **Add Source → PostgreSQL.** The host and port of the wire surface;
   **Database Name**: the model name (or `orionbelt` for every model).
2. **Authentication: Master Credentials.** Username: the token's id, the
   12 characters after `obsl_tok_`. Password: the token.
3. **Encrypt connection** only against a server with a certificate. Without
   it, the token is checked by SCRAM-SHA-256 and never crosses the network.

Dremio logs in with this one token for everyone who queries the source, so
they all query as the token's owner, with its scopes. Once the token is
revoked, the source fails at its next query ("BI token was revoked"). Before
the token expires, create a new one and change both of the source's
credentials: the username to the new token's id, the password to the new
token. The Dremio test stack checks this setup end to end
(`test_dremio_bi_token.py`).

### Address the model as `<schema>."model"`

The v2.5 pgwire catalog layout is
`database=<source>, schema=<model_name>, table=model`. Dremio's catalog
reflection sees `<model_name>` as a **schema (CONTAINER)** — you cannot
write `FROM <model_name>` in Dremio because Calcite will not bind a
`FROM` clause to a schema. The pgwire surface exposes a special `model`
view in each schema that routes through OBSQL — that's the queryable
dataset.

```sql
-- ❌ wrong: Dremio resolves the schema, not a table
SELECT "Country Name", "Total Sales"
  FROM obsl_pg.orionbelt_1_commerce;
-- Error: Object 'obsl_pg.orionbelt_1_commerce' not found

-- ✅ right: 3-part name with the magic "model" table
SELECT "Country Name", "Total Sales"
  FROM obsl_pg.orionbelt_1_commerce."model";
```

Tools that connect direct to pgwire (`localhost:5432`, no Dremio in the
middle) accept the bare model name because they do not pre-validate
against pg_class — the bare name is unwrapped server-side. The 3-part
form also works direct, so it's the portable shape.

### Calcite ROLLUP / CUBE syntax, not MySQL `WITH ROLLUP`

OBSL's pgwire accepts both MySQL trailing `... WITH ROLLUP` and standard
`GROUP BY ROLLUP(...)`. Calcite only knows the standard form, so through
Dremio:

```sql
-- ❌ MySQL syntax — Calcite parser error
GROUP BY "Country Name" WITH ROLLUP

-- ✅ Calcite-standard
GROUP BY ROLLUP("Country Name")
GROUP BY CUBE("Country Name", "Sales Year")
GROUP BY GROUPING SETS (("Country Name"), ("Sales Year"), ())
```

### Aggregation through Dremio: what actually works

Calcite enforces "expression must be aggregated or appear in GROUP BY"
whenever there is a `GROUP BY`. OBSL measures arrive on the wire as
**already-aggregated values**, so OBSL refuses any wrapping aggregate
that would *change* the measure's declared math. The supported shims
are:

| OBSL accepts | Meaning |
|---|---|
| Bare measure label | Works **only without `GROUP BY`** — Dremio pushes the SELECT down whole, OBSL applies the OBML `aggregation:` server-side |
| Wrapping aggregate that **matches** the measure's declared agg | e.g. `SUM("Total Sales")` on a `sum:`-declared measure, `COUNT(DISTINCT "Returns Count")` on a `count_distinct:`-declared measure |
| `MEASURE("<label>")` | The portable semantic shim — but **Calcite has no `MEASURE()` operator** ([CALCITE-4496](https://issues.apache.org/jira/browse/CALCITE-4496)), so Dremio rejects it before it reaches the wire |

Calcite also **rewrites** several aggregates into subqueries that OBSL
does not support — `AVG(x)` → `SUM(x)/COUNT(x)`, `COUNT(DISTINCT x)` →
correlated subquery — so even the "matching wrapper" pattern often
fails to pass through Dremio cleanly. In practice this means:

| Through Dremio | Result |
|---|---|
| Bare measure, no `GROUP BY` | ✅ works for **any** aggregation type |
| `SUM(<sum-declared measure>)` with `GROUP BY` / `ROLLUP` / `CUBE` | ✅ wrapper accepted; OBML aggregation applied |
| `SUM(<non-sum measure>)` with `GROUP BY` | ❌ OBSL: *"Measure `…` is declared as `…` — applying `SUM` would change its math"* |
| `COUNT(DISTINCT <count-distinct measure>)` | ❌ Dremio rewrites as subquery → OBSL: *"Subqueries not supported"* |
| `AVG(<any measure>)` | ❌ Dremio rewrites as `SUM/COUNT` subqueries |
| `MEASURE(<any measure>)` | ❌ Calcite: *"No match found for function signature MEASURE(…)"* |
| `COUNT(*)` | ❌ OBSL: *"`COUNT(*)` counts rows, and a semantic model has no fixed rows to count. Use a count measure: …"* |

```sql
-- ✅ Bare label — works for any measure, no GROUP BY:
SELECT "Country Name", "Returns Count", "Total Sales"
  FROM obsl_pg.orionbelt_1_commerce."model"
  LIMIT 10;

-- ✅ SUM-wrap on a sum-declared measure, with grouping:
SELECT "Country Name", SUM("Total Sales") AS sales
  FROM obsl_pg.orionbelt_1_commerce."model"
  GROUP BY ROLLUP("Country Name");
```

### Working around the AVG / COUNT_DISTINCT gap through Dremio

If you need an averaged or count-distinct measure **with `GROUP BY`** in
Dremio, three options:

1. **Skip Dremio for the measure query** — point the BI tool directly at
   OBSL pgwire (`:5432`). Bare measure labels work in `GROUP BY` /
   `ROLLUP` / `HAVING` because OBSL parses the SQL itself; the
   Calcite-imposed "wrap or group" rule never applies.
2. **Express the average as a sum-decomposed derived metric in OBML.**
   `expression: '{[Total Sales]} / {[Sales Count]}'` — both inputs
   are SUM/COUNT-style measures, the metric inherits the
   `aggregation: sum` shim path, and through Dremio you wrap the metric
   in `SUM(...)` like any other additive measure.
3. **Wait for Calcite `MEASURE()` support to land in Dremio** — Calcite
   has parser tokens for SQL:2023 `MEASURE` / `AGG()` but no
   implementation. Until [CALCITE-4496](https://issues.apache.org/jira/browse/CALCITE-4496)
   ships and Dremio picks it up, semantic-aware aggregation through
   Calcite is blocked upstream.

## 7. DuckDB

DuckDB's bundled `postgres` extension attaches the wire surface as a catalog,
so the model becomes an ordinary table in a local DuckDB session:

```sql
INSTALL postgres;
LOAD postgres;

SET pg_use_text_protocol = true;       -- required; the default reads with binary COPY
SET pg_enable_remote_pushdown = false;  -- DuckDB 2.0.1+: DuckDB computes count(*) itself

ATTACH 'host=127.0.0.1 port=5432 dbname=commerce user=obsl'
    AS obsl (TYPE postgres, READ_ONLY);

SELECT "Country Name", "Total Sales" FROM obsl.commerce.model;
```

From there it is ordinary DuckDB: the model joins to local Parquet and CSV,
aggregates further, and lands in `CREATE TABLE AS`.

Attach `dbname=orionbelt` instead to reach every loaded model, each as
`obsl.<model>.model`, and join them in DuckDB:

```sql
ATTACH 'host=127.0.0.1 port=5432 dbname=orionbelt user=obsl'
    AS obsl (TYPE postgres, READ_ONLY);

SELECT c."Country Name", c."Total Sales", s."Ticket Count"
FROM obsl.commerce.model AS c
JOIN obsl.support.model AS s USING ("Country Name");
```

`sslmode`, `sslrootcert` and `password` work exactly as they do for `psql`,
because the extension is libpq underneath. With a [BI token](bi-tokens.md),
the user is the token's id and the password the token:

```sql
ATTACH 'host=127.0.0.1 port=5432 dbname=commerce
        user=3f2a9c41b7e0 password=obsl_tok_3f2a9c41b7e0_…'
    AS obsl (TYPE postgres, READ_ONLY);
```

See **[Using DuckDB as a client](duckdb.md)** for the full guide: both routes
(this one and Arrow Flight SQL), TLS and authentication, which predicates reach
the warehouse, and the limitations of each.

## Known limitations

These constraints are documented in
[design/PLAN_postgres_wire.md §10](https://github.com/ralforion/orionbelt-semantic-layer/blob/main/design/PLAN_postgres_wire.md):

| Limitation | Reason | Workaround |
|---|---|---|
| `psql \d <table>` partially works (psql 16 RLS-policy probe hits DuckDB's correlated-UNNEST limit) | DuckDB engine, not the wire protocol | Use BI tools (they query `information_schema`) or `\dt` |
| Binary-format Bind parameters decode for the common scalar OIDs only (bool, bytea, int2/4/8, float4/8, text, varchar, name, bpchar) | Anything else would be mangled bytes, so it raises instead | Force text format if the driver supports it; the error names the OID |
| Authentication is off by default (`trust`) | `AUTH_MODE` governs every surface and ships as `none` | Set `AUTH_MODE=api_key` and `API_KEYS=<key>`, or `AUTH_MODE=oidc` for BI tokens; see [Logging in](#logging-in). `PGWIRE_AUTH_MODE=password` drops to cleartext for clients without SCRAM, so pair it with TLS |
| DuckDB `ATTACH` needs `SET pg_use_text_protocol = true` | The default reads with `COPY ... TO STDOUT (FORMAT binary)`, which the semantic surface does not implement | Set it once per session, before the first read - see [7. DuckDB](#7-duckdb) |
| DuckDB 2.0.1+ sends `count(*)` and other aggregates to the server | Remote pushdown, on by default; OBSQL refuses a row count and aggregates of dimensions | `SET pg_enable_remote_pushdown = false` before `ATTACH` - see [Using DuckDB as a client](duckdb.md#pg_enable_remote_pushdown-on-duckdb-201-and-later) |
| Write operations (`INSERT` / `UPDATE` / `DELETE` / DDL) | Read-only semantic layer | Use the REST API for model management; data writes go to the warehouse, not OBSL |

## Reporting a tool that fails

Catalog probes that OBSL doesn't understand log a single warning per
unique SQL shape:

```
WARNING ... PGWIRE_CATALOG_PROBE_UNHANDLED dialect=duckdb error=...
```

If a BI tool fails to connect, scrape that line out of the server log
and open an issue against
[orionbelt-semantic-layer](https://github.com/ralforion/orionbelt-semantic-layer/issues)
with the captured SQL. We extend the catalog rewriter (see
`src/orionbelt/pgwire/catalog.py`) per-tool until it lights up.
