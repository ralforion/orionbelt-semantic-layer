---
description: "Feature comparison between OrionBelt Semantic Layer and Cube, the open-source semantic layer from Cube Dev: modelling language, caching, APIs and multi-fact handling."
---

# OBSL vs Cube

A feature comparison between **OrionBelt Semantic Layer (OBSL)** and **Cube** (formerly Cube.js — the open-source semantic layer from Cube Dev). Captured 2026-05-23, refreshed 2026-07-31 against **Cube Core v1.7** (Tesseract GA, 2026-07-08); role-playing rows checked against the Cube docs on 2026-09-24.

---

## TL;DR

- **Cube wins on**: **pre-aggregations** (its flagship feature — materialized rollups with refresh, partitioning, and lambda strategies), GraphQL alongside REST, first-class multi-tenancy and row-level security via `query_rewrite` + JWT security contexts + **data access policies with conditional masking**, Twig templating for dynamic models, a **curated-view surface** (folders, view groups, hierarchies, AI context), **custom granularities and calendar cubes** (4-5-4, custom periods), **multi-stage calculations**, and the broadest data-source portfolio of the OSS semantic layers.
- **OBSL wins on**: **first-class declarative metric types** for cumulative (with `partitionBy`), period-over-period, and **window** (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) where Cube has `rolling_window`, `time_shift`, and multi-stage measures but no declarative rank/lag metric *type*; **9 statistical aggregates** (CORR / COVAR_* / REGR_* / STDDEV_* / VAR_*); **named secondary join paths with per-query selection** (`pathName` + `usePathNames`), which Cube has no primitive for; an **RDF/SPARQL graph view** of the model and a matching **interactive ontology-graph playground**; **two SQL wire protocols** — PostgreSQL wire AND Arrow Flight SQL (v2.5.0+) — where Cube ships Postgres wire only; 8 first-class **DB-API 2.0 drivers**; a **`UNION ALL` CFL multi-fact planner** that needs no per-fact-to-shared-dimension direct join; **per-query lineage**; and a simpler operational footprint (no Redis, no scheduler, no separate query orchestrator).
- **Changed since the 2026-05 capture**: multi-fact modeling is **no longer an OBSL-only capability**. Cube Core v1.7 made **Tesseract** the default planner and graduated **multi-fact views** to GA — a view spanning several fact tables now compiles to one aggregating subquery per fact, `FULL JOIN`ed on the shared dimensions. The remaining topology difference is narrower and more specific (see [§6](#6-data-modeling-topology-still-a-differentiator-but-a-narrower-one)).
- **Different niches**: Cube is "the production semantic-layer + caching + API gateway" — built to serve high-volume embedded analytics with millisecond response times. OBSL is "an embeddable semantic compiler with a clean REST surface and rich modeling primitives" — best when you don't need pre-aggregation infrastructure and want a smaller dependency footprint.

Cube is the closest peer to OBSL — both are self-hostable, both target embedded analytics, both expose REST/MCP. The interesting differences are in modeling topology, metric expressivity, and the caching/pre-aggregation layer.

---

## 1. Modeling philosophy

| Aspect | OBSL (OBML) | Cube |
|---|---|---|
| Format | Declarative YAML (`OBML`) | YAML or JavaScript (`.yml` or `.js` cube definitions); supports Twig/Jinja templating |
| Source of truth | YAML model files | `model/cubes/*.{yml,js}` and `model/views/*.{yml,js}` files |
| Top-level constructs | `dataObjects`, `dimensions`, `measures`, `metrics`, `filters` | `cubes` (with `measures`, `dimensions`, `segments`, `joins`, `pre_aggregations`), `views` (combining cubes), `pre_aggregations` |
| Repeated columns (`ARRAY<STRUCT>`) | Declared as a data object with `nestedIn`; unnested per dialect — see [Nested data objects](../guide/model-format.md#nested-data-objects-nestedin) | Flatten in the cube's `sql` / a pre-aggregation |
| Object scoping | Each `DataObject` has `columns:`; dimensions/measures/metrics live at model scope | Measures and dimensions live *inside* each `cube`; `view`s expose a curated subset for end users |
| Templating | None (static YAML) | Twig (Jinja2-like) — `COMPILE_CONTEXT` for compile-time multi-tenancy, dynamic SQL, masking |
| Runtime | Source-available (BUSL-1.1), self-hosted (single Python service) | OSS Cube Core (Node.js + Cube Store + optional Redis) **or** Cube Cloud (managed, paid). Since v1.7 the **Tesseract** planner and the native query orchestrator are on by default |
| Curation layer | [`perspectives`](../guide/model-format.md#perspectives): named subsets of dimensions, measures, metrics and rules, with a description for agents; a query in one names only its members; a table per perspective over the Postgres wire and Flight SQL. No folders, hidden members or access policy: not a security boundary | `views` are the primary consumer-facing surface: curated members, folders, view groups, hierarchies, access policies, AI context |

---

## 2. Concept mapping

| OBSL | Cube | Notes |
|---|---|---|
| `DataObject` | `cube` | Both wrap a physical table or SQL block |
| `DataObject.columns` | `dimensions` on a cube | |
| `Dimension` (model-scoped) | n/a — dimensions live inside cubes | OBSL has model-scoped dimensions; Cube does not |
| `Measure` | `measures` on a cube | |
| `Metric` `type: derived` | `measure: { type: number; sql: ... }` referencing other measures | Both first-class |
| `Metric` `type: cumulative` | <pre><code>measure:<br> type: sum<br> rolling_window:<br> trailing: 7 day</code></pre> | Cube has rolling windows but they live on individual measures, not as a separate metric type |
| `Metric` `type: period_over_period` | `time_shift` in queries (`compareDateRange`, or <pre><code>time_shift:<br> interval: 1 year<br> type: prior</code></pre>) | Cube does PoP at *query time*, not in the model |
| `DataObjectJoin` | `joins:` inside a cube with `relationship: many_to_one`/`one_to_many`/`one_to_one` | Cube uses relationship-driven symmetric aggregates |
| Combining multiple data objects in one query | Native via join graph + CFL | `view` entity required to combine cubes; views are first-class but distinct from cubes |
| `secondary: true` + `pathName` | n/a — multiple joins between the same pair require workarounds | No path-name primitive |
| Dimension `via` + `pathName` (role-playing) | A second cube over the same table per role (`extends: users`), each with its own join | Cube supports one join per pair of cubes, so each role is a cube; it inherits every member of the parent, measures included |
| `QueryObject` JSON | Cube REST query shape (`measures`, `dimensions`, `filters`, `timeDimensions`, `segments`, `order`, `limit`) | Different shape but same idea |
| `Filter` (named, reusable) | `segments` (named WHERE-style filters reusable in queries) | |

---

## 3. The headline Cube features

### 3.1 Pre-aggregations (Cube's flagship)

Pre-aggregations are materialized rollups that Cube builds, refreshes, and routes queries through automatically. This is the single biggest Cube feature OBSL has no answer for.

```yaml
cubes:
  - name: orders
    pre_aggregations:
      - name: monthly_revenue
        measures: [total_revenue, order_count]
        dimensions: [status]
        time_dimension: created_at
        granularity: month
        partition_granularity: month
        refresh_key:
          every: 1 hour
          build_range_start:
            sql: SELECT DATE('2020-01-01')
          build_range_end:
            sql: SELECT NOW()
```

Capabilities:
- **Rollup** (most common), **original_sql**, **rollup_join**, **rollup_lambda** strategies
- **Partitioning** for incremental refresh
- **Cube Store** — Cube's columnar materialization engine (SQLite/Parquet-backed)
- **Query routing** — Cube transparently rewrites incoming queries to hit the matching pre-aggregation
- Sub-second query response times even on billion-row source tables

**OBSL** has no materialization story. "Make this faster" is the warehouse's job (materialized views, dbt models, scheduled jobs).

### 3.2 SQL wire protocols for BI tools (OBSL has both; Cube has Postgres wire only)

Both projects expose a SQL wire protocol so BI tools can connect to the semantic layer like a database. As of OBSL v2.5.0, **OBSL ships two wires side-by-side** so you can pick the right transport per consumer:

| | OBSL | Cube |
|---|---|---|
| PostgreSQL wire | ✅ port 5432 (configurable via `PGWIRE_PORT`) — works with Tableau, DBeaver, Superset, Metabase, Power BI, plain `psql`, **Dremio's Postgres-source connector**, anything with a Postgres driver | ✅ port 15432 |
| Apache Arrow Flight SQL | ✅ gRPC port 8815 — columnar transport, JDBC/ODBC via Flight SQL drivers, `pyarrow.flight` programmatic | ❌ |
| DB-API 2.0 drivers (PEP 249) | ✅ 10 first-party packages (`ob-{bigquery,snowflake,postgres,mysql,mssql,duckdb,clickhouse,databricks,dremio,oracle}`) for direct programmatic access | ❌ (SQL API supplants this) |
| Read-only governance | Closed by design: raw SQL → `RAW_SQL_REJECTED`, DDL/DML → `WRITE_OPERATION_REJECTED`, catalog probes answered from the model | Cube SQL API rejects writes; raw SELECTs flow through |
| Transport security on the wire surface | ✅ TLS and **mutual TLS** on all three surfaces: pgwire answers the `SSLRequest` and upgrades the socket (`PGWIRE_TLS_CERT` / `_KEY` / `_CLIENT_CA`), Flight serves `grpc+tls` (`FLIGHT_TLS_*`), and REST serves HTTPS (`API_TLS_*`). One setting alone refuses to start rather than falling back to plaintext | ❌ on the listener itself — see below |
| Local analytical engine as a client (DuckDB) | ✅ `ATTACH … (TYPE postgres)` mounts a model as a table, or `adbc_scanner` over Flight SQL; documented and tested against the real extension | Plausible, untested by us, undocumented by Cube — the catalog surface is there |
| Self-hostable | Postgres wire is built into the API process; Flight SQL via `ob-flight-extension` daemon thread | Built into Cube core |

### Transport security, specifically

Cube's SQL API speaks the Postgres wire protocol, so the client asks for TLS the
same way it would of any Postgres server: an `SSLRequest`, answered `S` to
upgrade the socket or `N` to decline. `cubesql` answers `N` unconditionally.
There is no branch to `S` - the response type is defined as

```rust
impl Serialize for SSLResponse {
    const CODE: u8 = b'N';
```

in [`rust/cubesql/pg-srv/src/protocol.rs`](https://github.com/cube-js/cube/blob/master/rust/cubesql/pg-srv/src/protocol.rs),
and the SQL API reference documents `CUBEJS_SQL_PASSWORD` and `checkSqlAuth`
for authentication while never mentioning TLS, SSL or encryption at all.

This is not a criticism of the deployment model: Cube Cloud terminates TLS at
its edge, and a self-hosted Cube behind a reverse proxy or inside a service mesh
is encrypted by the thing in front of it. It is a difference in *where* the
boundary sits. OBSL ships the boundary in the listener, which matters when there
is no proxy to put in front - a LAN deployment, a BI tool connecting directly,
or a mutual-TLS requirement that needs the client certificate to reach the
server that checks it.

Worth being precise about the credential too: OBSL's pgwire uses SCRAM-SHA-256
by default under `AUTH_MODE=api_key`, so the key is not sent in the clear even
without TLS. The query results still are, which is why the guide says to pair
them.

So OBSL covers the **same broad-BI-tool surface** as Cube (Postgres wire is everywhere), **plus** Arrow Flight SQL for consumers that benefit from modern columnar transport (cheaper round-trips for analytical payloads), **plus** DB-API drivers for Python-native programmatic access. Pick the wire that matches the consumer — for an existing Tableau farm, point it at OBSL's pgwire and it just works.

### 3.3 Multi-API parity

Cube exposes the same semantic model through:
- **REST API** (`/cubejs-api/v1/load`)
- **GraphQL API** (`/graphql`)
- **SQL API** (Postgres wire on port 15432)
- **MCP** (Model Context Protocol)

OBSL exposes:
- **REST API** (FastAPI)
- **PostgreSQL wire** (TCP port 5432, v2.5.0+, BI-tool / `psql` / Dremio-source compatible)
- **Arrow Flight SQL** (gRPC port 8815, JDBC/ODBC via Arrow Flight SQL drivers)
- **DB-API 2.0 drivers** (10 PEP 249 packages)
- **MCP**

Cube uniquely has GraphQL; OBSL uniquely has Arrow Flight SQL, DB-API drivers, and the RDF/SPARQL surface. Both have REST + Postgres-wire SQL + MCP.

### 3.4 Multi-tenancy and row-level security

Cube has first-class multi-tenancy:

- **Compile-time multi-tenancy** via `COMPILE_CONTEXT` in Twig templates — generate different schemas per tenant.
- **Runtime RLS** via `query_rewrite(query, { securityContext })` — inject filters based on JWT claims.
- **Member-level access control** via `public: false` on dimensions/measures, conditional masking in Twig.
- **JWT-based authentication** built into the API gateway.

**OBSL** has session-scoped models (TTL, max-age, rate limits) and no first-class *user* model: there is no logged-in identity whose attributes filter rows, so per-user authorization and row-level security remain the host application's job.

It does authenticate the *caller*, which is a different axis: `AUTH_MODE=api_key` requires a credential on every surface - pgwire over SCRAM-SHA-256, so the key never crosses the wire, Flight over a bearer token - and all three surfaces take TLS and mutual TLS ([below](#transport-security-specifically)). Every authenticated caller still sees the same rows; what Cube's JWT gateway adds on top is the per-user security context that drives `query_rewrite`.

### 3.5 Caching: different goals, different shapes

Both projects have caching, but they're solving adjacent problems with different primitives.

**Cube** has a tiered caching architecture aimed at high-throughput dashboard serving: in-memory query cache, optional Redis, and **Cube Store** (its purpose-built rollup store backing pre-aggregations). TTL is configured on each cube/measure as a refresh-key SQL or interval — the model author decides when entries are stale, and Cube's scheduler refreshes pre-aggs in the background. This is built for embedded-analytics workloads serving thousands of requests per second.

**OBSL** has a **result cache based on freshness inheritance** (`CACHE_BACKEND=file`, off by default). The structural difference is where the freshness contract lives:

- **Cube**: TTL is attached to the *abstraction* (cube / pre-agg / measure). Two cubes reading the same physical table each declare their own TTL — and they can drift.
- **OBSL**: TTL is derived from the `refresh:` contract on each touched physical `dataObject`. The minimum contribution wins. Two `dataObject` entries on the same warehouse table inherit the same contract automatically. One ETL `POST /v1/heartbeat` invalidates every cached query that depends on the refreshed table — across every dataObject and every session, in one call.

OBSL ships `static | scheduled | heartbeat | unknown` modes and exposes `GET /v1/cache/stats`, `POST /v1/cache/sweep`, `POST /v1/cache/clear` for observability and manual control. The backend is single-process (DuckDB metadata + Arrow IPC result files), so it's per-replica — not a tiered store like Cube's. **For multi-replica deployments**, OBSL still recommends `CACHE_BACKEND=noop` until a shared backend (Redis or similar) lands.

**Pre-aggregations are still Cube-only.** OBSL caches *the result of a query that ran against the warehouse*; Cube can additionally pre-materialise rollups in Cube Store and route queries through them, which is a different category of optimisation. If your bottleneck is repeat queries, OBSL's result cache helps. If it's queries that scan billions of rows even on first hit, you still need Cube's pre-aggs (or warehouse-side materialised views, or dbt incremental models).

---

## 4. Metric types

### 4.1 Aggregation surface on `Measure`

| Family | OBSL | Cube |
|---|---|---|
| Standard | `sum`, `count`, `count_distinct`, `avg`, `min`, `max` | `sum`, `count`, `count_distinct`, `count_distinct_approx`, `avg`, `min`, `max` |
| Shape | `any_value`, `median`,<br>`percentile_cont`, `percentile_disc`,<br>`first`, `last`, `mode`, `listagg` | `string`, `time`, `boolean`,<br>`number` (generic — wraps any<br>aggregate SQL expression) |
| Statistical | `stddev`, `stddev_pop`, `variance`, `var_pop` | Via `type: number` + raw `sql: STDDEV(...)` — not a first-class measure type |
| Association / regression | `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept` | Via `type: number` + raw SQL — not a first-class measure type |
| Grand totals | `total: bool` on the measure | n/a — done at query/visualization time |

**The honest difference**: Cube's `type: number` is a generic escape hatch — anything the warehouse can express in SQL is reachable, but the model authors write raw SQL that's dialect-specific, arity-unchecked, and opaque to validation. OBSL ships these as first-class declarative aggregations with arity validation (2-column for `corr` / `covar_*` / `regr_*`), per-dialect gating (`UNSUPPORTED_AGGREGATION_FOR_DIALECT` at compile time), and identical YAML across all 10 dialects. Both approaches reach the same SQL functions in the end; the difference is who owns dialect portability.

### 4.2 Metric types

| OBSL | Cube | Notes |
|---|---|---|
| `Metric` `type: derived` — references measures **and other derived metrics, at any depth** | <pre><code>measure:<br> type: number<br> sql: "{revenue} / {orders}"</code></pre>, plus `multi_stage:` measures for staged aggregation (Tesseract) | Both first-class and both composable; Cube's `multi_stage` chains stages freely (`group_by`, `reduce_by`, `add_group_by`), where OBSL types the common nested shape as a `reaggregate` metric, which nests in another for more stages |
| `Metric` `type: cumulative` (running, rolling over N periods or a `windowSpan` of time, grain-to-date, **per-dimension `partitionBy`**) | <pre><code>measure:<br> type: sum<br> rolling_window:<br> trailing: 7 day<br> offset: end</code></pre> also `trailing: unbounded` (running) and `type: to_date` with a `granularity` | Comparable coverage of running, rolling and to-date windows. Cube's windows live on a measure and are always spans of time; its docs describe no declarative `partitionBy`. OBSL rolls over N periods or a `windowSpan` of time |
| `Metric` `type: period_over_period` (4 comparison modes) | Query-side: `compareDateRange` parameter, or <pre><code>time_shift:<br> interval: 1 year<br> type: prior</code></pre> | Cube does PoP at query time, not as a model-defined metric |
| `Metric` `type: window` — <br>`rank`, `dense_rank`, `row_number`, `ntile`,<br>`lag`, `lead`, `first_value`, `last_value`,<br>`sum` / `avg` / `min` / `max` / `count` over a row `frame` | Via `type: number` + raw window-function SQL | OBSL ships these as declarative metric types; Cube reaches them via the same `type: number` escape hatch. A moving aggregate over the last N rows has no `rolling_window` form, whose windows are spans of time |
| Reusable filter context / filtered measures | `segments` + per-measure `filters` | Comparable |

**Different philosophies**: OBSL bakes time-aware metrics into the model (write once, every query gets the comparison). Cube treats time comparisons as query-time concerns (more flexible, but the consumer has to know how to ask). Either fits depending on whether you're publishing a metrics catalog or empowering query authors.

**Cube's multi-stage measures** (GA with Tesseract in v1.7) are the generic version of this axis: `multi_stage: true` with `group_by` / `reduce_by` / `add_group_by` directives expresses staged aggregations — ratios against a partition total, rankings, nested aggregates. OBSL covers those three with typed constructs: a `grain` / `total` override for the partition total, a `window` metric for rankings, and a [`reaggregate` metric](../guide/model-format.md#reaggregate-metrics) for a nested aggregate (`add_group_by` plus an outer aggregate: average revenue per customer, by country). More stages nest by naming one reaggregate metric as another's `measure`, and a metric's `having` keeps only the first-stage groups that meet a condition (customers with more than five orders), `population: dimension` takes the first stage from every member of the dimension (customers without orders count, at the measure's default), and window and cumulative metrics run over a reaggregated value, or a reaggregate over a cumulative one (the average month-end year-to-date); Cube chains stages as a DAG of its own. v1.7 added grain directives and filter directives on top. OBSL is cleaner and more portable where it has a first-class type; Cube is more flexible for shapes the type system didn't anticipate.

### 4.3 Empty periods

OBSL has a query-level option that fills the periods without rows in the compiled SQL, for any measure or metric. Cube has no such option: its general-purpose fill runs in the JavaScript SDK, after the query returned. The exception is a `rolling_window` measure (cumulative, trailing, to-date): queried with a granularity, Cube joins it to a date series generated in the SQL, so its empty periods come back from every API with the window carried. The legacy planner needs a `dateRange` for that; Tesseract takes the time dimension's min and max without one.

| | OBSL | Cube |
|---|---|---|
| Where | Per query: `fill: true`, in the SQL | Client-side: `fillMissingDates` in the `pivotConfig` of the JS SDK's `ResultSet` (on by default); in the SQL only for `rolling_window` measures |
| Range | The periods the query's `where` admits, crossed with every other dimension of the query | The query's `dateRange`; without one, between the first and last data point |
| Empty value | A count is 0, a measure with a `defaultValue` reads it, anything else is NULL; a cumulative metric shows its window as of the period | `fillWithValue`, else 0, for every measure; a `rolling_window` measure its window as of the period |
| Consumers | Every client of a query object (REST); not OBSQL, Flight SQL or the Postgres wire | JS SDK only, except `rolling_window` measures: the REST, GraphQL and SQL APIs otherwise return the rows the warehouse returned |
| Limits | Not beside period-over-period or window metrics, ROLLUP / CUBE, `having` or totals (`FILL_COMBINATION_NOT_SUPPORTED`) | `fillMissingDates` overrides the query's `order` |

See [Filling Empty Periods](../guide/query-language.md#filling-empty-periods-fill).

See [Trend Analysis](../guide/trend-analysis.md) for OBSL's full v2.6 surface (window functions, statistical aggregates, dialect coverage matrix).

---

## 5. Joins

| | OBSL | Cube |
|---|---|---|
| Definition site | `joins:` array on `DataObject` | `joins:` block inside each `cube` |
| Cardinality | `joinType`: `many-to-one`, `one-to-one`, `many-to-many` | `relationship`: `one_to_one`, `one_to_many`, `many_to_one` |
| What cardinality drives | Static fanout detection + CFL multi-fact planning + grain dedup for one-side measures | Symmetric aggregates |
| Join condition | `columnsFrom`/`columnsTo` arrays | `sql: "{CUBE}.id = {other.foo_id}"` (free-form SQL with `{CUBE}` reference) |
| Multiple paths | First-class via `secondary: true` + named `pathName`, query-time selection via `usePathNames`, or per dimension via `via` + `pathName` (role-playing, several roles in one query) | No path-name primitive; a second cube per role via `extends` (one join per pair of cubes), exposed through a view by `join_path` + `prefix` |
| Join direction | Directed, declared per data object | Bidirectional inference based on `relationship:` |
| Symmetric aggregates | ❌ — CFL, plus a grain-dedup CTE covering the one-side-measure case | ✅ general-purpose |

Cube's `relationship:` keyword drives symmetric aggregate logic (similar to LookML and Malloy). OBSL takes the static-fanout-detection + CFL approach instead, with a [grain-dedup CTE](../guide/compilation.md#phase-22-grain-deduplication-wrap) for the case a purely structural approach cannot cover: a measure sourced from the *one* side of a join, which the join replicates.

The dedup envelope has widened since it shipped. A deduplicated measure now composes with `total: true`, with cumulative and window metrics, with **derived metrics** (each component is computed on its own, the deduplicated ones in their own CTE, and the formula is rebuilt in the outer projection) and with **`HAVING`** (predicates naming a deduplicated measure move to the wrapper's outer `WHERE`, while base-grain predicates stay in `HAVING`). What the rewrite still cannot express — `filterContext`, period-over-period, `ROLLUP`/`CUBE`, a `grain` override on a deduplicated measure — raises a fanout-class error rather than returning an inflated number.

This is the structural trade against symmetric aggregates: Cube corrects fanout during aggregation for a broad class of queries and is quiet when it does; OBSL rewrites the query for the cases it can express and **refuses** the rest with a named reason. Neither is strictly better — a refusal is a worse experience than an answer, and a silently wrong number is worse than both.

---

## 6. Data modeling topology (still a differentiator, but a narrower one)

**This section changed materially in Cube Core v1.7 (2026-07-08).** The older framing — "Cube is single-rooted, OBSL is the only one that can span independent facts" — is no longer accurate and is corrected here.

Cube now ships **multi-fact views**, powered by the **Tesseract** planner (GA and default-on as of v1.7; before that it was behind `CUBEJS_TESSERACT_SQL_PLANNER`). When a view includes measures from several fact tables, Cube picks the root dynamically per query and compiles:

1. one **independent aggregating subquery per fact**, joining only the tables that fact needs, filtering, and grouping by the shared dimensions;
2. a **`FULL JOIN` across those subqueries** on all common dimension columns, so rows present in only one fact survive;
3. a side-by-side projection, `NULL` where a fact has no matching row.

A dedicated view isn't even required: through the SQL API, joining two views on shared dimensions and grouping by them is recognised and rewritten into the same multi-fact execution.

That is a genuine peer of OBSL's CFL, reached by a different SQL shape — and it is the same shape dbt MetricFlow uses (`FULL OUTER JOIN` on the shared entity), not the `UNION ALL` shape CFL uses.

| Topology | Star (single fact + dims) | Snowflake (chained dims) | Multi-rooted (multiple facts) | Multi-path (alt. joins between same pair) | Cycles |
|---|---|---|---|---|---|
| **OBSL** | ✅ | ✅ | ✅ via CFL `UNION ALL` legs with per-leg common root | ✅ first-class via `secondary: true` + `pathName` + per-query `usePathNames`, or pinned per dimension (`via` + `pathName`) so several roles share one query | Detected and rejected |
| **Cube** | ✅ | ✅ | ✅ via multi-fact views — per-fact subqueries `FULL JOIN`ed on shared dimensions (Tesseract) | A second cube per role via `extends`, or a `view` pinning a `join_path` | Implicit |

**What still differs**, now that "can you query two facts at once" is answered yes on both sides:

| | OBSL (CFL) | Cube (multi-fact views) |
|---|---|---|
| Plan shape | `UNION ALL` legs, NULL-padded, re-aggregated in an outer query | Per-fact subqueries `FULL JOIN`ed on the shared dimension columns |
| Facts in one `FROM` | Never — the chasm trap is impossible by construction | Never in the *inner* subqueries either; the `FULL JOIN` is over pre-aggregated results |
| Requires a curated view | No — resolved from the join graph per query | Optional, but the modeling is view-shaped; the SQL API can infer it from a join of two views |
| Shared-dimension requirement | Each leg anchors on its own common root, found by graph search; intermediate hops are fine | Every fact cube must declare a **direct** join to each shared dimension, at a root-level join path |
| Time dimensions | Grain handled per leg | Join-key granularity must match the `GROUP BY` granularity |
| Path ambiguity | Per-query `usePathNames` selects the named path; a role dimension (`via` + `pathName`) pins its own | Dijkstra + member-type heuristic; pin with a view's `join_path` at model-design time |

So the honest summary is: **Cube closed the multi-fact gap; it did not close the multi-path gap.** Choosing between `ship_address_id` and `billing_address_id` joins to the same address dimension is still a model-design decision in Cube (pin it in a view) and still a per-query one in OBSL. And Cube's multi-fact requirement that every fact join each conformed dimension *directly* is a real modeling constraint that CFL's common-root search does not impose.

### Role-playing dimensions: several roles of one table in one query

An order has a sales employee and a support employee, both rows of `employees`. Showing revenue by both at once needs the table joined twice. Both tools can do it; they differ in what has to be modelled and what the query surface then shows.

**OBSL.** Two named joins on the fact, and a dimension per role that pins its join with `via` + `pathName`. Each role is joined under its own alias at compile time; nothing is duplicated in the model.

```yaml
dataObjects:
  Orders:
    joins:
      - {joinType: many-to-one, joinTo: Employees, pathName: sales,
         columnsFrom: [Sales Employee ID], columnsTo: [Employee ID]}
      - {joinType: many-to-one, joinTo: Employees, secondary: true, pathName: support,
         columnsFrom: [Support Employee ID], columnsTo: [Employee ID]}
dimensions:
  Sales Employee:   {dataObject: Employees, column: Name, resultType: string, via: Orders, pathName: sales}
  Support Employee: {dataObject: Employees, column: Name, resultType: string, via: Orders, pathName: support}
```

```sql
-- OBSQL
SELECT "Sales Employee", "Support Employee", "Revenue" FROM sales
```

**Cube.** The joins documentation states that only one join per pair of cubes is supported, and that the same table is joined through a second key by creating a second cube with `extends` and joining that. The extended cube inherits the parent's measures, dimensions, segments and joins. For the SQL API, Cube recommends a view that includes each role by its join path:

```yaml
cubes:
  - name: employees
    sql_table: employees
  - name: support_employees
    extends: employees
  - name: orders
    sql_table: orders
    joins:
      - name: employees
        sql: "{CUBE}.sales_employee_id = {employees}.id"
        relationship: many_to_one
      - name: support_employees
        sql: "{CUBE}.support_employee_id = {support_employees}.id"
        relationship: many_to_one
views:
  - name: orders_view
    cubes:
      - join_path: orders
        includes: [revenue]
      - join_path: orders.employees
        prefix: true
        includes: [name]
      - join_path: orders.support_employees
        prefix: true
        includes: [name]
```

```sql
-- Cube SQL API
SELECT employees_name, support_employees_name, MEASURE(revenue) FROM orders_view GROUP BY 1, 2
```

The view and the SQL API query are composed from Cube's joins, extending-cubes and views documentation rather than run against a Cube deployment.

| | OBSL | Cube |
|---|---|---|
| Declaring a role | One dimension per attribute the role needs | Two lines (`extends`) plus a join, however many attributes |
| What consumers see | Exactly the declared role dimensions | The whole cube again under the role's name, measures included (`support_employees.count`), usually curated by a view |
| Measures | Stay on their own data object; roles only group and filter | Duplicated per role, each counting through its own join |
| Query | Name the dimensions | Name prefixed view members, or `CROSS JOIN` the cubes (Cube calls that advanced and recommends views) |
| Joins beyond the role (the support employee's department) | ❌ a role reaches only its own data object's columns | ✅ the extended cube inherits the parent's joins |
| Switching a path per query instead | ✅ `usePathNames` | ❌ |

---

## 7. Dialects / data sources

Cube supports a very broad list including all OBSL dialects plus more.

| Source | OBSL | Cube |
|---|---|---|
| BigQuery | ✅ | ✅ |
| Snowflake | ✅ | ✅ |
| Postgres | ✅ | ✅ |
| MySQL | ✅ | ✅ |
| DuckDB | ✅ | ✅ |
| Databricks | ✅ | ✅ |
| ClickHouse | ✅ | ✅ |
| Dremio | ✅ | ❌ |
| Redshift | ❌ | ✅ |
| Trino / Presto | ❌ | ✅ |
| SQL Server / Oracle | ✅ (SQL Server 2022 and later, Oracle 23ai and later) | ✅ |
| Druid | ❌ | ✅ |
| Athena, Hive, Vertica, etc. | ❌ | ✅ |

Cube wins on breadth (especially legacy enterprise sources); OBSL covers modern cloud warehouses well and is competitive on Databricks/ClickHouse, with Dremio unique to OBSL.

---

## 8. APIs / interfaces

| | OBSL | Cube |
|---|---|---|
| Dimension-value search | `POST /v1/values`, `obsl values`: exact, prefix and contains matches, then fuzzy for misspellings; min / max for a date or number; static and tenant filters apply; `valueSearch: false` opts a column out | Via queries: a dimension-only query returns its unique values (the documented recipe for filter dropdowns), narrowed with case-insensitive `contains` / `startsWith` filters; no ranking or fuzzy match |
| REST API | Yes — first-party FastAPI service | Yes — `/cubejs-api/v1/load`, mature |
| GraphQL | No | Yes |
| SQL wire protocol | **PostgreSQL wire** (port 5432) **AND Apache Arrow Flight SQL** (gRPC, columnar) — pick per consumer | **Postgres wire** (port 15432) only |
| DB-API 2.0 drivers | Yes — 10 PEP 249 drivers shipped (`ob-{bigquery,snowflake,postgres,mysql,mssql,duckdb,clickhouse,databricks,dremio,oracle}`) | No (SQL API supplants this) |
| MCP | Yes — first-party server | Yes — first-party server |
| Native SDKs | Python (FastAPI client) + DB-API drivers | JS/TS (`@cubejs-client/*`), React, Vue, Angular bindings |
| UI / Playground | Interactive Gradio playground: SQL Compiler, Query Results, auto-generated Mermaid ER diagrams, **interactive RDF/OBSL ontology graph** (vis-network), OSI import/export, settings panel | Cube Playground (OSS): query builder, schema browser, generated SQL preview. Cube Cloud Studio (paid) adds advanced workspace features |
| RDF graph + SPARQL | Yes (`/graph`, `/sparql`) | No |
| Format conversion | OSI / Apache Ossie ↔ OBML (`/convert/*`, `obsl convert`, UI) | Apache Ossie import and export through the Cube CLI and Platform API (Oct 2026; CLI in preview) |

Cube's SQL API is a structural advantage for BI-tool connectivity. OBSL's RDF/SPARQL surface is unique for governance/lineage tooling.

---

## 9. Licensing vs. commercial story

Both projects can be self-hosted for free and sell something on top, but different things:

| | OBSL | Cube |
|---|---|---|
| Core license | Source-available (BUSL-1.1) | Apache 2.0 |
| Self-hostable | ✅ (one Python service) | ✅ (Cube Core: Node.js + optional Cube Store + optional Redis) |
| Commercial offering | Commercial license for products and services for others · commercial cloud offering · consulting + support | Cube Cloud — managed runtime, multi-cluster, advanced security, Studio IDE, paid |
| Operational footprint | Light: one process, in-memory sessions, optional file-backed result cache (DuckDB metadata + Arrow IPC) on local disk | Heavier: API server + Cube Store + Redis (optional) + scheduler + refresh workers in production |
| Self-host parity | Every feature ships under BUSL-1.1; the commercial license grants the right to use OBSL in products and services for others, never extra features | Many advanced features (Studio, advanced workspaces, AI features) are Cube Cloud-only |

For a small embedded-analytics use case OBSL is operationally simpler. For high-throughput multi-tenant production with heavy caching across replicas, Cube's architecture is purpose-built and Cube Cloud provides the managed experience. OBSL's file cache based on freshness inheritance (v2.2.0) covers single-replica result-caching workloads — agents, dev/staging, modest production — without standing up Redis or a rollup store.

---

## 10. Other distinctives

| Feature | OBSL | Cube |
|---|---|---|
| Pre-aggregations / materialized rollups | ❌ | ✅ flagship |
| SQL wire protocol for BI tools | ✅ PostgreSQL wire **+** Arrow Flight SQL (two wires side-by-side, v2.5.0+) | ✅ Postgres wire only |
| DB-API 2.0 drivers (PEP 249) | ✅ 10 drivers shipped | ❌ |
| Interactive RDF/ontology graph in playground | ✅ vis-network ontology view | ❌ (schema browser only) |
| GraphQL API | ❌ | ✅ |
| Twig/Jinja templating | ❌ | ✅ |
| Multi-tenancy primitives | Session-scoped only | ✅ first-class (compile-time + runtime) |
| Row-level security in model | ❌ | ✅ via `query_rewrite` **and** declarative data access policies |
| Field-level masking | ❌ | ✅ via Twig conditionals **and** conditional masking in access policies (v1.7) |
| Curated business-facing surface | ✅ [`perspectives`](../guide/model-format.md#perspectives) with a description for agents, plus `examples`; no folders or hierarchies | ✅ views with folders, view groups, hierarchies, AI context |
| Dimension hierarchies / drill paths | ❌ | ✅ `hierarchies` on cubes, surfaced through views |
| Custom granularities / fiscal calendars | ⚠️ fiscal quarters and years (`fiscalYearStartMonth`); no custom granularities or 4-5-4 | ✅ custom granularities + calendar cubes (4-5-4, fiscal) |
| Multi-stage / staged calculations | Partial: a typed `reaggregate` metric, nestable for more stages, with a first-stage `having`, a population of every dimension member, and window / cumulative metrics over it (or it over a cumulative); no generic stage DAG | ✅ `multi_stage` measures (Tesseract) |
| First-class PoP metric type | ✅ (4 comparison modes) | ❌ (`time_shift` at query time) |
| First-class cumulative metric type | ✅ (running, rolling over N periods or a `windowSpan` of time, grain-to-date, `partitionBy`) | Partial (`rolling_window` only) |
| First-class window metric type (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) | ✅ | Via `type: number` + raw SQL |
| Empty periods filled | ✅ in the SQL (`fill: true`), crossed with the other dimensions | Client-side in the JS SDK (`fillMissingDates`), with 0 or `fillWithValue` for every measure; in the SQL only for `rolling_window` measures |
| Statistical aggregates (`stddev`, `variance`, `corr`, `covar_*`, `regr_*`) as first-class measure types | ✅ 9 declarative aggregations | Via `type: number` + raw SQL |
| Multi-rooted DAG modeling | ✅ via CFL (`UNION ALL` legs, common root per leg) | ✅ via multi-fact views (per-fact subqueries `FULL JOIN`ed on shared dims) — **new in v1.7** |
| Named secondary join paths, selectable per query | ✅ | ❌ (pin a path in a view at design time) |
| Several roles of one table in one query | ✅ role dimensions (`via` + `pathName`); only the declared dimensions are exposed, measures not duplicated | ✅ a second cube per role (`extends`), which re-exposes every member including measures; usually curated by a view |
| Symmetric aggregates | ❌ (uses CFL) | ✅ |
| RDF/SPARQL graph view | ✅ | ❌ |
| Business rules compiled to findings | ✅ `rules:` compiled to the query that reports findings (members or violations), evaluated over REST and MCP | ❌ the `cube` object has no test, assertion or rule parameter (its parameters: `sql`, `measures`, `dimensions`, `segments`, `joins`, `pre_aggregations`, `hierarchies`, `access_policy`, `meta`, ...) |
| Links into an external ontology | ✅ `externalConceptMappings` with SKOS relations + provenance, projected to RDF and discoverable over REST | Free-form `meta` ("can be used to pass any information to the frontend"), with an `ai_context` key that gives an agent free-text guidance; no IRI or relation vocabulary |
| Apache Ossie conversion | ✅ both ways | ✅ both ways (Cube CLI and Platform API, Oct 2026) |
| Lineage | ✅ per artefact and per query, down to columns and the joins chosen | Partial: Cube Cloud Metadata API, cubes and members to source tables; no per-query lineage |
| Built-in caching layer | ❌ | ✅ multi-tier |
| Cube Store / materialization engine | n/a | ✅ |
| Operational simplicity | Single Python process | Multiple services in production |

---

## 11. When to pick which

### Pick **Cube** when:

- You need **pre-aggregations** for sub-second analytics on large datasets — this is Cube's defining feature and OBSL has no equivalent.
- You need **GraphQL** alongside REST (e.g. for a frontend that already uses Apollo).
- You need first-class **multi-tenancy + RLS** without writing it yourself.
- Your model needs **dynamic SQL via templating** (Twig/Jinja) — per-tenant table names, masking, conditional logic.
- You're building **high-throughput embedded analytics** with thousands of concurrent dashboard requests.
- You're willing to operate Node.js + Cube Store + Redis, or pay for Cube Cloud.
- Your model needs **hierarchies, folders, custom granularities, or a 4-5-4 calendar** — all first-class in Cube, none present in OBSL (which has fiscal quarters and years, through `fiscalYearStartMonth`).
- You need **staged calculations** (`multi_stage`) beyond what a typed metric system anticipates.

### Pick **OBSL** when:

- You need **per-query join-path selection** — two valid joins between the same pair of objects, chosen by the consumer rather than pinned in a view at design time. (Multi-fact alone is no longer a reason: Cube v1.7 does that too.)
- Your facts reach shared dimensions **through intermediate hops** — Cube's multi-fact views require each fact to join every shared dimension directly.
- You want **role-playing dimensions as plain named dimensions** (`Sales Employee`, `Support Employee`) in one query, without a second cube per role that duplicates every member, or a view to hide the duplicates.
- You want **first-class declarative cumulative and period-over-period metric types** instead of expressing them via query-time `time_shift` or per-measure `rolling_window`.
- You want a **graph view of the model** (RDF/SPARQL) and **lineage per artefact and per query** (REST, CLI, UI) for governance tooling.
- Your operational appetite is small — **one Python service**, no Redis, no scheduler, no separate query orchestrator.
- You're targeting **Dremio** or otherwise want full feature parity self-hosted without a Cloud upgrade path.
- Your consumers are **agents/LLMs** primarily — both projects expose MCP, but OBSL's smaller surface is easier to point an agent at without query-shape ambiguity.

### They could coexist

A workable hybrid: use Cube as the production query gateway with pre-aggregations and a SQL API for BI tools, and OBSL as a complementary modeling/governance surface (RDF graph, OSI export, richer topology modeling, result cache based on freshness inheritance for agent workloads) that you can keep authoritative and mirror into Cube definitions. Two semantic surfaces is operationally heavier, but it's defensible if you need both Cube's pre-aggs and OBSL's modeling primitives.

---

## 12. Gap analysis

### To match Cube, OBSL would need:

1. **Pre-aggregations / materialization** — declarative rollup definitions, refresh strategies, query routing. This is a major piece of infrastructure (a Cube-Store-equivalent or an integration with an external materialization engine like dbt/MaterializedView). OBSL's result cache shipped in v2.2.0 (file backend, freshness-derived TTL) addresses the "repeat-query" axis but not the "first-hit on a billion rows" axis pre-aggs cover.
2. **GraphQL API** — modest effort given the existing FastAPI surface.
3. **Templating in the model** — Jinja2 or similar for compile-time dynamism.
4. **Multi-tenancy primitives** — compile-time per-tenant model generation, runtime RLS hooks, JWT integration.
5. **Field-level masking and access grants** — analogous to LookML's `required_access_grants`.
6. **More dialects** — Trino/Presto, Redshift if those markets matter.
7. **Shared cache backend** for multi-replica deployments — current file backend is per-replica; Cube's Redis/Cube-Store layer is shared across the cluster.
8. **Folders, hidden members and access policy on curated views** — Cube's `views` are now the primary user-facing surface, carrying folders, view groups, hidden members, access policy, and AI context. OBSL has [perspectives](../guide/model-format.md#perspectives) (a named subset with a description for agents, a table per perspective for BI tools), but no folders or hidden members, and a perspective is not a security boundary.
9. **Dimension hierarchies and drill paths** — `hierarchies` on cubes, surfaced through views for BI drill-down.
10. **Custom granularities and calendar cubes** — retail 4-5-4, custom periods. OBSL has fiscal quarters and years (`fiscalYearStartMonth`) and Sunday weeks (`weekStart`), but no custom granularities.
11. **Multi-stage calculations** — a generic staged-aggregation surface (`group_by` / `reduce_by` / `add_group_by`) alongside the existing typed metrics. The `reaggregate` metric covers nested aggregates at any depth (one nested in another) with a first-stage `having`, a population of every dimension member (every customer, also in every month), window and cumulative metrics over it, and itself over a cumulative metric (not over a window metric); shapes outside those typed combinations are not expressible.
12. **Joins beyond a role** — a role dimension (`via` + `pathName`) reaches only its own data object's columns; Cube's extended cube inherits the parent's joins, so the support employee's department is one more member.

### To match OBSL, Cube would need:

1. **First-class cumulative & period-over-period metric types** — declarative versions of what's currently `rolling_window` and query-side `time_shift`, including per-dimension `partitionBy` on cumulative.
2. **First-class window metric type** — `rank`, `dense_rank`, `row_number`, `ntile`, `lag`, `lead`, `first_value`, `last_value` as declarative metric types rather than reaching them through `type: number` + raw window-function SQL.
3. **First-class statistical / regression aggregations** — `stddev`, `variance`, `corr`, `covar_*`, `regr_slope`, `regr_intercept` as declarative measure types with arity validation and per-dialect gating, rather than via `type: number` + raw SQL.
4. ~~Multi-rooted DAG modeling~~ — **closed by Cube v1.7's multi-fact views.** What remains is narrower: multi-fact views require every fact cube to declare a *direct* join to each shared dimension at a root-level join path, where CFL anchors each leg on a common root found by graph search, so intermediate hops are fine and no view has to be authored up front.
5. **Named secondary join paths** with per-query selection — still no Cube primitive; the planner resolves by Dijkstra + a member-type heuristic, and a `view`'s `join_path` pins the choice at model-design time rather than per query.
6. **RDF/SPARQL graph surface** for governance/lineage.
7. **Apache Arrow Flight SQL** as a columnar wire protocol option alongside Postgres wire — modern analytical payloads transfer more efficiently in Arrow.
8. **First-class DB-API 2.0 drivers** for direct programmatic access from Python (PEP 249).
9. **Interactive RDF/ontology graph visualization** in the playground (vis-network-style) — Cube Playground's schema browser is functional but not graph-shaped.
10. **A query-level fill option for any measure** — today only `rolling_window` measures get their empty periods in the SQL; for the rest, REST, GraphQL and SQL API consumers get no fill, and the SDK fills a count and every other measure alike with 0 rather than NULL.

---

## References

- Cube recipe, unique values for a field: https://docs.cube.dev/recipes/core-data-api/getting-unique-values-for-a-field
- Cube REST query format (`contains`, `startsWith`): https://docs.cube.dev/reference/core-data-apis/rest-api/query-format
- Cube Metadata API lineage (changelog, Aug-Oct 2026): https://cube.dev/changelog
- Cube Apache Ossie integration (2026-10-16): https://cube.dev/changelog/2026-10-16-changelog-apache-ossie-integration
- Cube `cube` reference (parameters, `meta`, `ai_context`): https://docs.cube.dev/reference/data-modeling/cube
- OBSL `MetricType` enum: `src/orionbelt/models/semantic.py`
- OBSL CFL planner: `src/orionbelt/compiler/cfl.py`
- OBSL fanout detection: `src/orionbelt/compiler/fanout.py`
- OBSL docs: [Model Format](../guide/model-format.md), [Period-over-Period Metrics](../guide/period-over-period.md), [Compilation Pipeline](../guide/compilation.md)
- OBSL grain dedup: `src/orionbelt/compiler/grain_dedup.py`, `src/orionbelt/compiler/metric_expansion.py`
- Cube docs: https://cube.dev/docs
- Cube data modeling reference: https://cube.dev/docs/product/data-modeling/reference
- Cube multi-fact views: https://docs.cube.dev/docs/data-modeling/multi-fact-views
- Cube joins (one join per pair of cubes; `extends` for a second key): https://docs.cube.dev/docs/data-modeling/joins
- Cube extending cubes (members and joins inherited): https://docs.cube.dev/docs/data-modeling/extending-cubes
- Cube views (`join_path`, `prefix`): https://docs.cube.dev/docs/data-modeling/views
- Cube SQL API joins (`CROSS JOIN`, `__cubeJoinField`, views recommended): https://github.com/cube-js/cube/blob/master/docs-mintlify/reference/core-data-apis/sql-api/joins.mdx
- Cube hierarchies: https://cube.dev/docs/product/data-modeling/reference/hierarchies
- Cube calendar cubes: https://cube.dev/docs/product/data-modeling/concepts/calendar-cubes
- Cube data access policies: https://cube.dev/docs/reference/data-modeling/data-access-policies
- Cube JS SDK `fillMissingDates` / `fillWithValue`: https://docs.cube.dev/reference/javascript-sdk/reference/cubejs-client-core
- Cube rolling-window date series (legacy planner, `dateRange` required): https://github.com/cube-js/cube/blob/master/packages/cubejs-schema-compiler/src/adapter/BaseQuery.ts
- Cube multi-stage calculations (Tesseract: rolling windows without a date range): https://docs.cube.dev/docs/data-modeling/concepts/multi-stage-calculations
- Cube pre-aggregations: https://cube.dev/docs/product/caching/using-pre-aggregations
- Cube SQL API: https://cube.dev/docs/product/apis-integrations/sql-api
- Cube Core v1.7 (Tesseract GA, 2026-07-08): https://cube.dev/blog/cube-core-v1-7-tesseract-ga-data-modeling-performance
