---
description: "Feature comparison between OrionBelt Semantic Layer and Malloy, the open-source data language and modelling tool: query semantics, model reuse, dialects, queries across databases, access control and how each reaches BI tools."
---

# OBSL vs Malloy

A feature comparison between **OrionBelt Semantic Layer (OBSL)** and **Malloy** (the open-source data language and semantic modeling tool from the Malloy Data project), together with **Publisher**, the server that serves Malloy models over REST and MCP. Captured 2026-05-23, refreshed 2026-12-14 against Malloy 0.0.443 (`@malloydata/malloy` on npm) and Publisher 0.25.0. A feature Malloy marks experimental (switched on with a `##! experimental...` flag) is labelled so below.

---

## TL;DR

- **Malloy wins on**: an expressive query language (pipelines with `->`, refinements, nesting), **aggregate locality**, which picks in each expression the table a sum or an average counts by (both tools keep sums, counts and averages right across joins, see 3.1), hierarchical query results via `nest:`, **ungrouped aggregates** (`all()`, `exclude()`) for totals and percent of total, written in a single query or once as a source measure, a polished VS Code extension with autocomplete, inline visualizations and a no-code Explorer, a chart and dashboard renderer, **materialization** of sources and rollups (persistence in Malloy, `#(materialize)` in Publisher), and Trino / Presto support.
- **OBSL wins on**: **queries across databases** (a model whose tables live in several warehouses, answered as one query; Malloy refuses a join between two connections), more dialects where they differ (ClickHouse, Dremio and Oracle in OBSL, and SQL Server, which Malloy has as an experiment; Malloy adds Trino and Presto), **richer modeling topologies** (multi-rooted DAG with first-class named secondary join paths) where Malloy roots each source at one table, **first-class metric types** for cumulative, period-over-period, window and re-aggregation where Malloy writes these per query or per view, **23 aggregations** on every engine that has them (median, percentiles, mode, first / last, correlation, covariance, regression), each deduplicated when a join repeats its rows, where Malloy's portable set is the basic six plus `stddev` and `string_agg`, **fiscal years** and **empty periods filled**, **SQL wire protocols** for BI tools (Arrow Flight SQL, PostgreSQL wire) and DB-API drivers, **built-in sign-in** (API keys, OpenID Connect, BI tokens) with **warehouse single sign-on**, a result cache with freshness contracts, **lineage** of every artefact and query, business rules, an RDF / SPARQL view of the model, and Apache Ossie interchange.
- **Different niches**: Malloy is "a new query language with semantic modeling baked in", best for analyst-driven exploration and BI development. OBSL is "an API-first semantic compiler", best for embedding into SaaS products and exposing metrics to LLMs, agents, BI tools and external apps without teaching them a DSL.

---

## 1. Modeling philosophy

| Aspect | OBSL (OBML) | Malloy |
|---|---|---|
| Format | Declarative YAML (`OBML`) | A purpose-built **language** (`.malloy` files) for both modeling *and* querying |
| Source of truth | YAML model file | `.malloy` source files: <pre><code>source: foo is<br> duckdb.table('...')<br> extend { ... }</code></pre> |
| Top-level objects | `dataObjects`, `dimensions`, `measures`, `metrics`, `filters`, `rules`, `perspectives`, `settings` | `source` with extensions: `dimension:`, `measure:`, `view:`, `join_one:`, `join_many:`, `join_cross:` |
| Queries | JSON `QueryObject` (`select`, `where`, `having`, `orderBy`, ...) or OBSQL | Malloy query syntax: <pre><code>run: source -> {<br> group_by: ...<br> aggregate: ...<br> nest: ...<br>}</code></pre> |
| Subsets of a model | **Perspectives**: named lists of dimensions, measures, metrics and rules, each with a description for agents, and a table of its own on the BI surfaces | Access modifiers (`public` / `internal` / `private`) and an `include { ... }` block on a source (experimental), and an `export { ... }` statement for what a model exports |
| Embedding | Drop-in compiler, no client language needed | Requires a Malloy-aware client or parser |

**Key cultural difference**: Malloy is a *language*; OBSL is a *contract*. Malloy gives expressiveness in a `.malloy` file. OBSL gives a stable JSON over HTTP, and SQL over two wire protocols, that any tool, agent, or LLM can call without learning a DSL.

---

## 2. Query model

### Malloy

```malloy
source: flights is duckdb.table('flights.parquet') extend {
 measure: flight_count is count()
 view: by_carrier is {
 group_by: carrier
 aggregate: flight_count
 limit: 10
 }
}

run: flights -> by_carrier + {
 where: distance > 1000
 nest: top_origins is {
 group_by: origin
 aggregate: flight_count
 limit: 3
 }
}
```

### OBSL

```yaml
# Model: the row count needs no declaration. Every countable data object
# yields one, named after it: "Flights Count"
```

```json
// Query
{
 "select": { "dimensions": ["Carrier"], "measures": ["Flights Count"] },
 "where": [{ "field": "Distance", "op": ">", "value": 1000 }],
 "limit": 10
}
```

**Trade-off**: Malloy's pipeline-and-refinement syntax is more expressive and composable; OBSL's JSON is plainer but trivial for any client (curl, Python, an LLM tool call) to produce.

---

## 3. The headline Malloy features

These are genuinely distinctive, and OBSL has no direct equivalent for most of them:

### 3.1 Symmetric aggregates (fanout safety)

Malloy computes `count`, `sum` and `avg` (and `stddev`, except on BigQuery) at the grain of the table the value comes from, which it calls *aggregate locality*: `line_items.amount.sum()` is right however the joins fan out, and `min`, `max` and distinct counts are safe anyway. It is not entirely hands-off: a bare `sum(join.x)` draws a warning asking for `join.x.sum()` or `source.sum(join.x)`, and some paths across a `join_many` or a `join_cross` are compile errors. Since 0.0.439 the sums are exact on engines with 38-digit decimals.

OBSL takes a different route: it **detects** fanout statically (`compiler/fanout.py` raises `FanoutError`), uses the **CFL planner** to emit `UNION ALL` legs across independent fact paths, and rewrites measures sourced from the *one* side of a join into a [grain-dedup CTE](../guide/compilation.md#phase-22-grain-deduplication-wrap) aggregated over rows deduplicated on that object's key. Different mechanism, same result in the common case. A measure of the *one* side grouped by a field of the *many* side, such as an order's shipping by the product on its line items, counts each order once per product in both tools, and so does an average. Neither needs a declared key for it: OBSL deduplicates on the columns the join reaches the table by, and Malloy generates a row key.

| | Malloy | OBSL |
|---|---|---|
| Strategy | Symmetric aggregates (aggregate locality, per-aggregate path qualification) | Static fanout detection + CFL `UNION ALL` planner + grain-dedup CTE for one-side measures |
| Visibility | Implicit, with a warning where the grain is ambiguous | Explicit error or plan; CFL is inspectable; a warning that deduplicated groups overlap, so they do not add up to the grand total |
| User experience | "It just works" for sum, count and average | "It just works" for every aggregation, and the compiler tells you what it did |
| Keys | None needed: a table without `primary_key` gets a generated row key, also as the parent of a nested array | None needed for a joined table, whose join columns identify its rows; the parent of a nested array needs a `primaryKey` (see 3.2a) |
| Which table an aggregate counts by | Chosen in each expression: `aircraft_models.seats.avg()` averages over models, `source.avg(aircraft_models.seats)` over aircraft | Chosen per measure: deduplicated on its own table by default, or every repeated row counted with `allowFanOut: true` |
| Coverage | `count`, `sum`, `avg`, `stddev` across the join graph; Malloy has no median, percentile or other aggregate that would need it | A curated envelope: a deduplicated measure composes with `total`, a `grain` override, `filterContext`, cumulative, window, derived and period-over-period metrics, `ROLLUP` / `CUBE` (each grouping set deduplicated on its own rows), multi-fact queries and `HAVING`, for every aggregation. A few combinations are refused rather than answered wrong, such as period-over-period together with a total or a window, or `ROLLUP` / `CUBE` with a `grain` override on the deduplicated measure ([the full list](../guide/compilation.md#refused-combinations)). `allowFanOut: true` opts a measure out |

The trade, stated plainly: where both answer, the numbers agree, and neither asks the modeler to think about fanout. Malloy also lets a query choose the table an aggregate counts by, and reads a nested array without a key. OBSL protects every aggregation rather than only sums, counts and averages, says when the groups overlap, and names the reason when it refuses a combination, which is a worse experience than an answer and a better one than a silently inflated number.

### 3.2 Nested queries (`nest:`)

Malloy returns hierarchical (tree-shaped) results in a single query: a parent `group_by` row contains a child query result inline. This is uniquely powerful for dashboard-style "row + drill-down" data. Every dialect supports it except the experimental SQL Server one.

```malloy
run: flights -> {
 group_by: origin
 aggregate: flight_count
 nest: top_carriers is { group_by: carrier; aggregate: flight_count; limit: 3 }
}
```

OBSL has **no equivalent**. OBSL queries return flat tabular result sets. To produce a parent/child shape you'd run multiple queries.

### 3.2a Nested *source* data (`ARRAY<STRUCT>`)

Worth separating from `nest:` above, because the two sound alike and are not the
same thing. `nest:` is about the **shape of the result**. This is about a
**repeated column in the source table**: the `ARRAY<STRUCT>` that BigQuery,
Athena and every document-derived table produce.

Both tools handle it, and both treat it as a join rather than an accessor.

| | Malloy | OBSL |
|---|---|---|
| How it is modelled | A repeated record is a built-in `join_many`; read with dot notation | Declared as a data object with `nestedIn: {dataObject, column}` |
| Ceremony | None: it is simply there in the schema | One declaration per array column |
| Dialect reach | DuckDB, BigQuery, Snowflake, Trino and Presto read record and array columns; Postgres, MySQL, Databricks and SQL Server do not | 8 of 10 dialects unnest natively; Dremio and Oracle, which have no `FROM`-clause unnest, read a flattening view declared as `code` beside `nestedIn` |
| Double counting a parent measure | Handled by symmetric aggregates; a parent without `primary_key` gets a generated row key | Deduplicated on the parent's `primaryKey`; refused if it has none |

Malloy has the nicer ergonomics here, and it is the tool's home ground: reading
nested data is a founding use case rather than a later addition. What OBSL adds
is reach and an explicit answer to the arithmetic for every aggregation: summing a *parent* measure
grouped by a nested field double-counts any row whose array has more than one
element, and OBSL either deduplicates on the parent key or tells you it cannot.

See [Nested data objects](../guide/model-format.md#nested-data-objects-nestedin).

### 3.3 Refinements (`+ { ... }`)

Malloy lets you take a named view and add filters/limits/aggregates inline:

```malloy
run: flights -> by_carrier + { where: carrier = 'WN'; limit: 5 }
```

OBSL has no named-view-with-refinements concept. Queries are constructed fresh each call (though the Query API is small enough that programmatic composition is straightforward). A model's `examples` hold named queries for the playground and agents, but they are not refined at call time.

### 3.4 Ungrouped aggregates (`all()`, `exclude()`)

Malloy's `all(flight_count)` is the grand total in every row of a query, `all(flight_count, carrier)` the total per carrier ignoring the other `group_by` fields, and `exclude(flight_count, origin)` the value with one grouping removed. Percent of total is `flight_count / all(flight_count)`, written in a query, in a view, or once as a measure of the source (`measure: pct_of_flights is flight_count / all(flight_count)`) that every query reuses. Since 0.0.443 they also work in `having:`.

OBSL declares the same on the measure instead: `total: true` is the grand total in every row, a `grain` override aggregates at a coarser set of dimensions, and `filterContext` keeps or drops filters for that measure. A derived metric over them gives percent of total. Both define it once in the model and reuse it in every query: Malloy as a source measure, OBSL as a measure with `total` or `grain` plus a derived metric. The difference is that Malloy can also write one inside a single query without touching the model; an OBSL query selects only what the model declares.

---

## 4. Metric types

### 4.1 Aggregation surface on `Measure`

| Family | OBSL | Malloy |
|---|---|---|
| Standard | `sum`, `count`, `count_distinct`, `avg`, `min`, `max` | `count()`, `count(expr)` (a distinct count), `sum`, `avg`, `min`, `max`, on every dialect |
| Shape | `any_value`, `median`, `percentile_cont`, `percentile_disc`, `first`, `last`, `mode`, `listagg` | `string_agg` (every dialect) and `string_agg_distinct` (all but SQL Server). Per dialect only: `count_approx`, `max_by` / `min_by`, `approx_percentile` (Trino / Presto). No median, exact percentile, mode, any_value or first / last aggregate |
| Statistical | `stddev`, `stddev_pop`, `variance`, `var_pop` | `stddev` on every dialect; `variance` on Trino / Presto only |
| Association / regression | `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept` | `corr` on Trino / Presto only; elsewhere a raw SQL call such as `corr!number(x, y)`, which the compiler does not treat as an aggregate, and which restricted mode rejects |
| Grand totals | `total: true` on the measure; `grain` override for a subtotal | `all()` / `exclude()`, in a query, a view or a source measure (see 3.4) |

**The honest difference**: both expose declarative measure aggregations (closer parity than with Cube / LookML / AtScale). The gap is everything past the basic six: Malloy's portable set adds `stddev` and `string_agg`, and the rest is a dialect function or a raw `!` call. In OBSL each of the 23 aggregations is first-class, written once and compiled per engine, with a compile-time error on an engine that lacks one (`UNSUPPORTED_AGGREGATION_FOR_DIALECT`, e.g. `mode` on MySQL) instead of a database error. (`# percent` in Malloy is a renderer tag for formatting a number, not an aggregation.)

### 4.2 Metric types

| OBSL | Malloy | Notes |
|---|---|---|
| `Metric` `type: derived` (`{[Measure A]}/{[Measure B]}`), nesting other derived metrics at any depth | Composed by referencing other measures inside aggregate expressions | Both first-class and both composable |
| `Metric` `type: cumulative` (running, rolling over N periods or a `windowSpan` of time, grain-to-date, **per-dimension `partitionBy`**) | Window functions in `calculate:`: `sum_cumulative`, `min_cumulative`, `max_cumulative`, `avg_moving`, `sum_window` / `min_window` / `max_window` | OBSL is declarative; Malloy writes it per query or in a named view |
| `Metric` `type: period_over_period` with 4 comparison modes (`ratio`, `difference`, `previousValue`, `percentChange`) | No construct. The documented year-over-year patterns are filtered aggregates (`flight_count { where: dep_time = @2003 }`), `lag` in `calculate:`, and relative filters; the renderer's <pre><code>big_value {<br> comparison_field = ...<br>}</code></pre> computes a percent change in the chart only | OBSL has a dedicated metric type; Malloy treats it as "just write the query" |
| `Metric` `type: window`: <br>`rank`, `dense_rank`, `row_number`, `ntile`,<br>`lag`, `lead`, `first_value`, `last_value`,<br>`sum` / `avg` / `min` / `max` / `count` over a row `frame` | Calculations in a query or view: `row_number`, `rank`, `lag`, `lead`, `first_value`, `last_value`, the moving and cumulative functions above (`dense_rank` is in the library but undocumented; no `ntile`). `partition_by` / `order_by` options are documented as experimental. A calculation cannot be declared in a source, only in a view | OBSL exposes these as declarative reusable metric types; Malloy keeps them per query or per view (matching its "expressive queries" philosophy) |
| `Metric` `type: reaggregate`: a measure aggregated per `per` group, then again (`sum` / `avg` / `min` / `max` / `count` / `median` / percentiles / `first` / `last`) | A query pipeline: one stage groups by customer, the next (`->`) aggregates its output; a named view in a source can carry the stages | OBSL declares it as one reusable metric (with a first-stage `having`, `population: dimension`, `carryForward`); Malloy writes the stages per query or per view |

**Different philosophies**: OBSL prefers reusable metric definitions (write once, every query gets PoP / window / cumulative). Malloy prefers expressive ad-hoc queries (write the comparison in the query itself, or in a named view). Either fits depending on whether you're publishing a metrics catalog or empowering analysts. See [Trend Analysis](../guide/trend-analysis.md) for the full metric and aggregation surface.

---

## 5. Joins

| | OBSL | Malloy |
|---|---|---|
| Definition site | YAML `joins:` array on each `DataObject` | `join_one:`, `join_many:`, `join_cross:` inside `source extend { ... }` |
| Cardinality | `joinType`: `many-to-one`, `one-to-one`, `many-to-many` | Cardinality is part of the join keyword: `join_one`, `join_many`, `join_cross` |
| Inner or outer | LEFT JOIN by default; `required: true` on a join emits an INNER JOIN | LEFT JOIN by default; written INNER when a `where:` needs a match (0.0.439); `left` / `inner` / `right` / `full` on the join statement (experimental) |
| What cardinality drives | Static fanout detection + CFL multi-fact planning + grain dedup for one-side measures | Symmetric aggregate logic |
| Multiple paths between same tables | First-class via `secondary: true` + named `pathName`, selected per-query via `usePathNames: [{source, target, pathName}]`, or per dimension via `via` + `pathName` (role-playing, several roles in one query) | Several joins of one source under different names (`join_one: origin_airport is airports with origin`); no path-name primitive |
| Across databases | A join may cross data sources: the query is federated (see section 8) | Refused: a join to a source on another connection is a compile error since 0.0.429 |
| Cycle / multi-path validation | Built into resolver | Compiler-level checks |

OBSL's named secondary paths are more explicit for ambiguous join graphs; Malloy's cardinality keywords are more elegant for the symmetric-aggregate runtime.

## 6. Data modeling topology (a major differentiator)

Malloy `source`s are **rooted at a single table** and extended outward via `join_one`/`join_many`. Conceptually that's a tree from the perspective of any one query, and Malloy's symmetric aggregates make that tree query-safe, but multi-rooted scenarios (querying across two unrelated facts in one go) and multi-path scenarios (two valid joins between the same pair of tables) are not first-class.

OBSL is built on a **directed join graph (DAG)** with explicit support for richer topologies:

| Topology | Star (single fact + dims) | Snowflake (chained dims) | Multi-rooted (multiple facts) | Multi-path (alt. joins between same pair) | Cycles |
|---|---|---|---|---|---|
| **OBSL** | ✅ | ✅ | ✅ via CFL `UNION ALL` legs with per-leg common root | ✅ first-class via `secondary: true` + `pathName` + per-query `usePathNames`, or pinned per dimension (`via` + `pathName`) so several roles share one query | Detected and rejected |
| **Malloy** | ✅ | ✅ | Workaround: a source rooted at the shared dimension with a `join_many` to each fact (symmetric aggregates keep each fact's sums right), or separate sources; no multi-fact union planner | Workaround: the same source joined under several names; no path-name primitive | Implicit |

**Why this matters**: Real-world warehouses are messy. You routinely need a customer→order→order_item path *and* a customer→returns path queryable together, or to choose between "ship_address_id" and "billing_address_id" joins to the same address dimension per query. In Malloy you build a source per fact, or pre-join upstream; OBSL lets you model the graph as-is and resolve it at query time.

---

## 7. Dialects

| Dialect | OBSL | Malloy |
|---|---|---|
| BigQuery | ✅ | ✅ |
| Postgres | ✅ | ✅ |
| MySQL | ✅ | ✅ |
| DuckDB | ✅ (MotherDuck too) | ✅ (Malloy's reference dialect; MotherDuck too) |
| Snowflake | ✅ | ✅ |
| Databricks | ✅ | ✅ (since March 2026) |
| ClickHouse | ✅ | ❌ |
| Dremio | ✅ | ❌ |
| Oracle | ✅ (Database 23ai and later) | ❌ |
| Trino | ❌ | ✅ |
| Presto | ❌ | ✅ |
| SQL Server | ✅ (2022 and later) | Experimental (`##! experimental.dialect.sqlserver`, 0.0.435), also against the Microsoft Fabric SQL endpoint; no `nest:` |

**OBSL: 10 dialects. Malloy: 8, plus experimental SQL Server.** Six are shared, and SQL Server is a seventh, experimental in Malloy. OBSL adds ClickHouse, Dremio and Oracle; Malloy adds Trino and Presto. Both projects have strong DuckDB stories.

---

## 8. Queries across databases

This is the newest gap between the two, and it runs in OBSL's favour.

**OBSL** lets a model's data objects live in different databases: each data object names its [data source](../guide/data-sources.md) (`dataSource`), and a query that reads several is a [federated query](../guide/federation.md). OBSL splits it into one query per source, runs them at once, and combines their results in an in-memory DuckDB. The answer is the one a single database holding all the tables would return, or the query is refused with a named `FEDERATION_*` error and a hint. Sums, counts, averages, distinct counts and variances combine from each source's partial results; a median, a percentile or a correlation is computed from rows. A filter on one source can narrow another source's leg to the keys it kept. Cumulative, period-over-period, window and re-aggregation metrics, `ROLLUP` / `CUBE` and role-playing dimensions all work across sources, and any of the ten engines can be a source.

**Malloy** binds every source to one connection. Since 0.0.429 (August 2026), joining a source on another connection is a compile error ("Cannot join '…', which is on connection '…', into a source on connection '…'"); before that, the query was sent to the first connection without a warning. The documented route across databases is DuckDB's `ATTACH`: Publisher can attach BigQuery, Snowflake and Postgres databases to a DuckDB connection (`attachedDatabases`), and DuckDB then reads the remote tables itself.

| | OBSL | Malloy |
|---|---|---|
| One query over tables in several databases | ✅ federated, any of the ten engines as a source | ❌ refused; DuckDB `ATTACH` as a workaround (BigQuery, Snowflake, Postgres via Publisher) |
| Where the work runs | Each source's own engine, then a DuckDB combine step | One engine per query |
| Limits stated | ✅ every refusal named, and [listed](../guide/federation.md#limitations) | n/a |

---

## 9. APIs / interfaces

| | OBSL | Malloy |
|---|---|---|
| Query language | **OBSQL** (BI-style SQL: `SELECT "dim", "measure" FROM <model>` or no FROM) **+** native JSON `QueryObject` | **Malloy DSL**: language-defined query syntax (`run: source -> { group_by: x, aggregate: y }`) |
| Natural SQL surface | **OrionBelt Semantic QL (OBSQL)** through the same Flight SQL and PostgreSQL wire endpoints BI tools use; aggregate-wrap matching against declared aggregation; `WITH ROLLUP` / `WITH CUBE` first-class | No SQL over the model. Publisher's SQL routes (`sqlQuery`, `sqlSource`, `sqlTemporaryTable`) run raw SQL against a connection. An early-prototype DuckDB extension, outside the `malloydata` organisation, embeds Malloy queries in DuckDB SQL |
| Dimension-value search | `POST /v1/values`, `obsl values`: exact, prefix and contains matches, then fuzzy for misspellings; min / max for a date or number; static and tenant filters apply; `valueSearch: false` opts a column out | ✅ the `index` query operator builds a search index of field / value pairs weighted by cardinality, optionally `sample:`d, searched with a regular expression on `fieldValue`; documented for filter suggestions and LLMs (the runtime `search()` helper over it is deprecated since 0.0.441) |
| Catalog discovery from BI tools | `SHOW TABLES`, `DESCRIBE`, `information_schema.*`, `pg_catalog.*` answered from the model in-process | n/a (Malloy clients call the Malloy language) |
| Governance | **Closed by design**: `RAW_SQL_REJECTED` / `WRITE_OPERATION_REJECTED`. No env flag to bypass. | **Restricted mode** (`loadRestrictedQuery`, 0.0.396) rejects `import`, `given:`, `##!` flags, `connection.table()` / `.sql()` and raw `!` calls in a query loaded with it; the CLI's MCP server has a `restricted` option |
| REST API | Yes: first-party FastAPI service in this repo | Yes: via **Publisher** (`/api/v0`; a v1 API is proposed) |
| Arrow Flight SQL | Yes: gRPC server on port 8815; BI tools (DBeaver, Tableau, Power BI) connect via Arrow Flight SQL JDBC. Multi-model addressing via the `database` gRPC header. | No |
| PostgreSQL wire | Yes: Tableau, Power BI, DBeaver, Superset, Metabase, `psql` and DuckDB `ATTACH` | No |
| JDBC / ODBC | Yes: via the Arrow Flight SQL and PostgreSQL drivers | No |
| DB-API 2.0 drivers | Yes: 10 drivers shipped | No |
| MCP | Yes: first-party server | Yes: Publisher (`/mcp`, ten tools), `malloy-cli mcp` (stdio), and `malloyyo` (MCP with role-based access) |
| GraphQL | No | No |
| Native SDK | Python: 10 DB-API 2.0 drivers (`ob-*`) and the `obsl` CLI; no TypeScript SDK | TypeScript (`@malloydata/malloy`, `@malloydata/malloy-query-builder`) and a React SDK for Publisher (`@malloy-publisher/sdk`). The Python package `malloy` was last released in 2024, and Publisher states there is no supported Python client |
| Command-line interface | `obsl`: `execute` (OBSQL or a query file), `compile`, `validate` (also online against the warehouse), `describe`, `values`, `diagram`, `graph`, `sparql`, `rules`, `lineage`, `convert`, locally or against a deployment | `malloy-cli`: `run`, `compile`, `build` (persist sources), `connections`, `fmt`, `mcp` |
| UI / Playground | Interactive Gradio playground (SQL Compiler, Query Results, Mermaid ER, Lineage, interactive RDF ontology graph, SPARQL, Business Rules, OSI import/export), a `/tokens` page for BI tokens, **plus** a Jupyter notebook (`examples/quickstart.ipynb`) that runs natively in VS Code or in **Google Colab** with one click | VS Code extension (very polished: schema browsing, autocomplete, results with visualizations, `.malloynb` notebooks, the no-code **Explorer**) + Publisher's web console (Explorer, reports, data apps) |
| Lineage | ✅ of a dimension, measure, metric, rule or query, down to the tables, as Mermaid, Markdown, JSON or Turtle, over REST, the CLI and the UI | ❌ none documented; Publisher carries data-classification labels along the fields a field reads, and column lineage is a proposal |
| RDF graph + SPARQL | Yes (`/graph`, `/sparql`) | No |
| Format conversion | OSI ↔ OBML (`/convert/*`) | No; a Publisher design for Apache Ossie import and export is proposed, nothing ships |

Both projects converge on REST + MCP for serving models. OBSL additionally exposes **two SQL wire protocols** for BI tool integration: PostgreSQL wire (works with Tableau / DBeaver / Superset / Power BI / `psql` / Dremio's Postgres-source connector) and Arrow Flight SQL (gRPC, columnar; JDBC/ODBC via Flight SQL drivers). Malloy has no BI-tool wire protocol; a BI tool reaches a Malloy model through Publisher's REST API.

The authoring story differs more than it looks at first glance:

- **Malloy's VS Code extension** is a language-aware editor with autocomplete, inline visualizations, notebooks and a no-code Explorer. Strong for analysts writing `.malloy` files by hand.
- **OBSL's Jupyter notebook** (`examples/quickstart.ipynb`, also one-click in **Google Colab**) gives a Python-driven authoring loop that runs natively inside VS Code without any extension. Edit OBML, compile, execute, inspect results, iterate. Different shape, same goal: a real editor-resident dev loop. Plus the Gradio playground for browser-based model exploration with interactive ER, lineage and ontology graphs.

---

## 10. Time handling

| | OBSL | Malloy |
|---|---|---|
| Time grain | `timeGrain` on dimensions and queries (year / quarter / month / week / day / hour / minute / second, plus `fiscal_quarter` / `fiscal_year`) | First-class truncations: `field.year`, `.quarter`, `.month`, `.week`, `.day`, `.hour`, `.minute`, `.second`; extraction functions such as `day_of_week()`, `month()` |
| Week start | `settings.weekStart` | Sunday |
| Fiscal years | ✅ `settings.fiscalYearStartMonth`, fiscal grains, FY period literals, fiscal year to date | ❌ |
| Time zones | `settings.queryTimezone` converts timestamps in SQL; a source can declare its session zone (`DB_<NAME>_TIMEZONE`); `repeatedDSTHour` decides how the hour the clocks show twice is grouped | `timezone:` on a source, query or nest converts in SQL on every dialect, though the docs advise avoiding it for now (the renderer is not zone-aware) |
| Date filters | Relative filters (`last 7 days`, `this month`, year to date), calendar-aligned, and period literals | Filter expressions (`f'...'`) for strings, numbers, dates and booleans; relative time (`now.year - 1 year`) |
| Period comparison | Dedicated `period_over_period` metric type (4 comparison modes) | Ad-hoc query patterns (see 4.2) |
| Cumulative / windowed | Dedicated `cumulative` metric type (running, rolling, grain-to-date) | Window functions in `calculate:` |
| Empty periods | `fill: true` on a query returns every period of its time dimension in the `where` range | ❌ no gap filling or date spine |

Malloy's time syntax is more ergonomic in a query; OBSL's metric types and settings are more reusable across queries, and OBSL covers fiscal calendars and empty periods, which Malloy does not.

---

## 11. Access, security and operations

| | OBSL | Malloy (with Publisher) |
|---|---|---|
| Who may call | Built in: `AUTH_MODE` `api_key` or `oidc` (your identity provider's access tokens), on REST, Flight SQL and the PostgreSQL wire alike; long-lived **BI tokens** for tools that cannot sign in; TLS and mutual TLS on every surface | None built in: Publisher "has no user accounts and does not authenticate anyone"; a gateway in front authenticates and passes identity on |
| Warehouse login as the user | ✅ **single sign-on** to Databricks, Snowflake and BigQuery: the warehouse applies the user's own grants, row-level security and masking, and its audit log names the user | Per-connection credentials; BigQuery can impersonate a service account per connection, and per-tenant BigQuery credentials come from connection config overlays |
| Row-level filters in the model | Static model filters with `enforce: always`, which refuse any query that cannot be scoped (e.g. to a tenant); per-user rows come from the warehouse through single sign-on | **Givens** (experimental): `where: orders.tenant_id = $TENANT` written once, the value set per caller by the host; Publisher adds `#(authorize)` and `#(access_filter)` annotations |
| Audit log | ✅ `AUDIT_LOG`: who did what, to a log, a file or a sink of your own | Not assessed here |
| Result cache | ✅ keyed per query, with TTLs from [freshness contracts](../guide/freshness-contracts.md) and invalidation by an ETL heartbeat | ❌ no result cache; compiled models are cached |
| Materialization / pre-aggregation | ❌ | ✅ persistence (`#@ persist`, built with `malloy-cli build`, experimental) and Publisher's `#(materialize)` with schedules, `#(rollup)` and extracts |

Malloy's givens put a per-caller filter into the model itself, which OBSL does not have: OBSL leaves per-user rows to the warehouse through single sign-on, and enforces model-wide filters. OBSL, in turn, signs callers in and reaches the warehouse as them, which Publisher leaves to a gateway.

---

## 12. Licensing

| | OBSL | Malloy |
|---|---|---|
| License | Source-available (BUSL-1.1) | MIT (the language and Publisher alike) |
| Cost | Free under BUSL-1.1, in production too, for your own use; a commercial license for production use as part of a commercial product or service for others | Free |
| Commercial offering | Commercial license for products and services for others · commercial cloud offering · consulting + support | Credible, the company that maintains Publisher, offers a hosted, governed engine around it |
| Self-host parity | Every feature ships under BUSL-1.1; the commercial license grants the right to use OBSL in products and services for others, never extra features | Malloy and Publisher are fully open source |

---

## 13. Other distinctives

| Feature | OBSL | Malloy |
|---|---|---|
| Hierarchical / nested results | ❌ flat tables only | ✅ `nest:` is a headline feature |
| Sums, counts and averages kept right across joins | ✅ deduplicated on the table's key or join columns, for every aggregation; independent facts as CFL legs | ✅ symmetric aggregates, for `count`, `sum`, `avg`, `stddev` |
| Choosing in a query which table an aggregate counts by | ❌ fixed per measure (`allowFanOut`) | ✅ aggregate locality |
| A parent measure by a nested array field, with no key declared | ❌ refused; declare a `primaryKey` | ✅ generated row key |
| Pipeline operator / refinements | ❌ JSON queries are atomic | ✅ `->` and `+ { ... }` |
| Percent of total, defined once and reused | ✅ `total` / `grain` measures and a derived metric | ✅ a source measure with `all()` / `exclude()` |
| Percent of total written ad hoc in one query | ❌ a query selects what the model declares | ✅ `all()` / `exclude()` |
| Queries across databases | ✅ federated across data sources | ❌ one connection per query |
| RDF/SPARQL graph view | ✅ | ❌ |
| Lineage of artefacts and queries | ✅ REST, CLI, UI | ❌ |
| Business rules compiled to findings | ✅ `rules:` compiled to the query that reports findings (members or violations), evaluated over REST and MCP | ❌ no rule or assertion construct in the language; annotations are stored verbatim and "the compiler does not interpret them" (a Publisher `#(test)` design is a proposal) |
| Links into an external ontology | ✅ `externalConceptMappings` with SKOS relations + provenance, projected to RDF and discoverable over REST | ❌ only annotations (`# tag`), which the compiler hands back uninterpreted |
| Named secondary join paths | ✅ | ❌ |
| Explicit CFL multi-fact planner | ✅ | n/a (symmetric aggregates) |
| OSI ↔ OBML conversion | ✅ | ❌ |
| First-class PoP metric type | ✅ | ❌ (ad-hoc) |
| First-class cumulative metric type | ✅ (running, rolling over N periods or a `windowSpan` of time, grain-to-date, `partitionBy`) | ❌ (calculations) |
| First-class window metric type (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) | ✅ | ❌ (calculations per query or view) |
| Median, percentiles, mode, first / last as measures | ✅ | ❌ (`approx_percentile` on Trino / Presto only) |
| First-class association / regression aggregates (`corr`, `covar_*`, `regr_*`) | ✅ | ❌ (`corr` on Trino / Presto; otherwise a raw `!` call) |
| Fiscal years, empty periods filled | ✅ | ❌ |
| Perspectives / model subsets | ✅ | Access modifiers and `include { ... }` (experimental) |
| Per-caller filters in the model | ❌ (warehouse row-level security via single sign-on) | ✅ givens (experimental) |
| Built-in sign-in and warehouse single sign-on | ✅ | ❌ (a gateway in front of Publisher) |
| Result cache | ✅ | ❌ |
| Materialization / rollups | ❌ | ✅ |
| Dialect breadth (ClickHouse / Dremio / Oracle) | ✅ | ❌ |
| SQL Server | ✅ | Experimental |
| Trino / Presto | ❌ | ✅ |
| VS Code-native authoring | ✅ via Jupyter notebook (also one-click in Colab) | ✅ first-party extension with autocomplete, inline viz and Explorer |
| Visualization renderer | ❌ (results tables in the playground) | ✅ first-class chart and dashboard renderer |
| BI tools over SQL (Flight SQL, PostgreSQL wire, JDBC) | ✅ | ❌ |
| LLM/agent-friendly query API | ✅ JSON or SQL, no DSL to learn | Through Publisher's MCP tools, which speak Malloy, so the agent has to write it |

---

## 14. When to pick which

### Pick **Malloy** when:

- Your audience is analysts/engineers who'll write queries by hand and care about expressiveness.
- You need **hierarchical / nested** result shapes for dashboards (this is the killer feature).
- You want to choose **in each query** which table a sum or an average counts by (aggregate locality).
- You want **materialized** sources and rollups managed by the semantic layer.
- You're heavy on Trino / Presto.
- You want a **language-aware** VS Code editor with autocomplete, inline visualizations and a no-code Explorer (OBSL has a Jupyter-notebook path in VS Code / Colab, which is a great Python-driven loop but not a language-aware editor for OBML itself).
- You want an MIT-licensed stack.

### Pick **OBSL** when:

- Your consumers are **applications, agents, LLMs or BI tools**, not humans writing a DSL: a stable JSON Query API and SQL over Flight SQL and the PostgreSQL wire are features, not limitations.
- Your tables live in **more than one database** and you need them in one answer.
- You need first-class, *reusable* **cumulative**, **period-over-period**, **window** and **re-aggregation** metric definitions (vs. embedding window logic in each query), or **fiscal years**.
- You need **median, percentiles, mode, correlation or regression** as measures on every engine that has them.
- You target **ClickHouse, Dremio, Oracle or SQL Server**.
- You need **named alternative join paths** for ambiguous graphs.
- You want the layer to **sign users in** and reach the warehouse **as them**, so its row-level security applies.
- You want a **graph view of the model** (RDF/SPARQL) and **lineage per artefact and per query** (REST, CLI, UI) for governance tooling.
- You want a **fully self-hostable, embeddable** semantic engine with no DSL dependency on the consumer side.

### They could coexist

It's plausible to use both: Malloy as the analyst-facing modeling/exploration layer and OBSL as the API-facing metrics service for embedded/agent/BI use cases. The models would be expressed twice, but neither is a strict superset of the other.

---

## 15. Gap analysis

### To match Malloy, OBSL would need:

1. **Nested query results**: return tree-shaped data structures from a single query. This is the biggest functional gap and would require new AST nodes (`NestedQuery`) and result shape changes.
2. **Aggregate locality in a query**: choosing in each expression which table an aggregate counts by, where OBSL fixes it per measure; and a generated row key for the parent of a nested array that declares none. OBSL already keeps sums, counts and averages right across joins, for every aggregation (see 3.1).
3. **Materialization**: persisted sources and rollups the layer builds and routes queries to.
4. **Per-caller filters in the model**, like Malloy's givens, for row-level access without warehouse single sign-on.
5. **Trino / Presto dialects**: straightforward to add given the existing dialect plugin system.
6. **Named views with refinements**: a way to register a parameterized query template and apply per-call overrides.
7. **A language-aware authoring experience**: a VS Code extension for `.obml` with autocomplete, inline diagnostics, and inline visualizations. The Jupyter notebook + Colab + Gradio playground combination covers the dev loop, but a first-class editor extension would close the polish gap.

### To match OBSL, Malloy would need:

1. **Queries across databases**: a join between connections answered, not refused.
2. **First-class cumulative, period-over-period, window and re-aggregation metric types**: declarative versions of what's currently expressed per query.
3. **Median, percentiles, mode, first / last, correlation and regression** as portable aggregates.
4. **Fiscal calendars and empty-period filling.**
5. **Named secondary join paths** with per-query selection.
6. **More warehouse dialects**: ClickHouse, Dremio, Oracle, and SQL Server past the experiment.
7. **A SQL surface for BI tools**: a wire protocol (Flight SQL or PostgreSQL) over the model.
8. **Built-in sign-in and warehouse single sign-on** in Publisher.
9. **Lineage, business rules and an RDF/SPARQL graph surface** for governance.
10. **A consumer-friendly JSON Query API**: Publisher gets close, but the schema is Malloy-shaped, so consumers still benefit from understanding Malloy.

---

## References

- Malloy: https://github.com/malloydata/malloy
- Malloy docs: https://docs.malloydata.dev/
- Malloy database support: https://docs.malloydata.dev/documentation/setup/database_support
- Malloy aggregates and aggregate locality: https://docs.malloydata.dev/documentation/language/aggregates
- Malloy ungrouped aggregates (`all()`, `exclude()`): https://docs.malloydata.dev/documentation/language/ungrouped-aggregates
- Malloy functions (including raw `!` calls): https://docs.malloydata.dev/documentation/language/functions
- Malloy calculations and window functions: https://docs.malloydata.dev/documentation/language/calculations_windows
- Malloy year-over-year patterns: https://docs.malloydata.dev/documentation/patterns/yoy
- Malloy time zones: https://docs.malloydata.dev/documentation/language/timezones
- Malloy filter expressions: https://docs.malloydata.dev/documentation/language/filter-expressions
- Malloy givens (experimental): https://docs.malloydata.dev/documentation/experiments/givens
- Malloy persistence (experimental): https://docs.malloydata.dev/documentation/experiments/persistence
- Malloy dimensional search indexes (`index`): https://docs.malloydata.dev/documentation/patterns/dim_index
- Malloy tags and annotations: https://docs.malloydata.dev/documentation/language/tags
- Malloy query stages and views: https://docs.malloydata.dev/documentation/language/query
- Malloy cross-connection joins refused (0.0.429): https://github.com/malloydata/malloy/pull/3032
- Malloy Publisher (REST + MCP server for Malloy models): https://github.com/malloydata/publisher
- OBSL `MetricType` enum: `src/orionbelt/models/semantic.py`
- OBSL CFL planner: `src/orionbelt/compiler/cfl.py`
- OBSL fanout detection: `src/orionbelt/compiler/fanout.py`
- OBSL docs: [Model Format](../guide/model-format.md), [Period-over-Period Metrics](../guide/period-over-period.md), [Compilation Pipeline](../guide/compilation.md), [Federated Queries](../guide/federation.md), [Authentication](../guide/authentication.md), [Warehouse Single Sign-On](../guide/warehouse-sso/index.md)
