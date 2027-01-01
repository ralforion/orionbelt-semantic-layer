---
description: Honest, two-sided comparisons of OrionBelt Semantic Layer (OBSL) against dbt Semantic Layer, Malloy, LookML, Cube, and AtScale, including gap analyses in both directions.
---

# Comparison with Other Semantic Layers

How OrionBelt Semantic Layer (OBSL) stacks up against the leading semantic layer / metrics tools. These pages are honest, two-sided comparisons including gap analyses in both directions — useful when evaluating which tool fits your stack.

## At a glance

<div class="compact-table" markdown>

| | OBSL | dbt SL | Malloy | LookML | Cube | AtScale |
|---|---|---|---|---|---|---|
| License | Source-available (BUSL-1.1) | Definitions OSS; runtime in dbt Cloud | Open source | Proprietary | Apache 2.0 (core) + Cube Cloud | Proprietary; **free Developer Community Edition** for non-prod |
| Self-hostable | ✅ | Definitions yes, runtime no | ✅ | ❌ | ✅ | ✅ (licensed) |
| Standalone (no transformation tool dep.) | ✅ | ❌ requires dbt | ✅ | ✅ | ✅ | ✅ |
| Format | YAML (`OBML`) | YAML on dbt models | DSL (`.malloy`) | DSL (`.lkml`) | YAML / JS + Twig | Visual designer |
| Query interface | **[OrionBelt Semantic QL](../guide/semantic-ql.md)** (OBSQL) + **Arrow Flight SQL** + **PostgreSQL wire** + REST + DB-API | GraphQL/JDBC (Cloud) | Malloy language | Looker UI / API | **Cube SQL API** (Postgres-wire) + REST + GraphQL | **MDX + DAX** + JDBC/ODBC + REST |
| First-class cumulative metric (running / rolling over N periods or a `windowSpan` of time / grain-to-date, `partitionBy`) | ✅ | ✅ (no `partitionBy`) | Per-query | Partial | ✅ `rolling_window` on a measure (running, span of time, `to_date`) | Via MDX |
| First-class period-over-period metric | ✅ | Via `offset_window` | Per-query | Via table calc | Query-time `time_shift` | Via MDX |
| First-class window metric (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) | ✅ declarative | ❌ | Per-query calculations (`avg_moving` over rows) | Table calcs (UI-side) | Via `type: number` + raw SQL | Via MDX calculated members |
| First-class re-aggregation (a measure aggregated per group, then again: average revenue per customer, by country) | ✅ declarative [`reaggregate` metric](../guide/model-format.md#reaggregate-metrics): `sum` / `avg` / `min` / `max` / `count` / `median` / `percentile_cont` / `percentile_disc` / `first` / `last` over the `per` groups, a first-stage `having`, a population of every dimension member (`population: dimension`: customers without orders count), nestable for more stages, window / cumulative metrics over it and it over a cumulative; a semi-additive closing balance is a `last` measure reaggregated with `sum`, carried across periods without a snapshot with `carryForward`; an average of averages is refused | ❌ no metric type; a dbt model at the inner grain | Per-query (multi-stage views, `->`) | Via derived tables (a measure may not aggregate another aggregate) | ✅ `multi_stage` measures (`add_group_by`) | Via MDX calculated members (`AVG` over a member set) |
| Empty periods filled (a month without orders shown, a count as 0) | ✅ query-level [`fill: true`](../guide/query-language.md#filling-empty-periods-fill): every period of the time dimension in the `where` range, crossed with the other dimensions; a count reads 0, a cumulative metric its window as of the period (not beside PoP, window metrics or ROLLUP) | ✅ `join_to_timespine` + `fill_nulls_with` on a metric | No documented construct | ✅ Explore-time dimension fill (`allow_fill`), also over several dimensions and pivots; automatic with one dimension or pivot and no measure filters | Client-side `fillMissingDates` on the result set, over the query's `dateRange` (without one, between the first and last data point); in the SQL only for `rolling_window` measures (a generated date series) | MDX: a time axis without `NON EMPTY` keeps the empty members |
| Statistical / regression aggregates as first-class measure types (`stddev`, `variance`, `corr`, `covar_*`, `regr_*`) | ✅ 9 declarative aggregations (arity-validated, per-dialect gated) | Basic `stddev` only as first-class | Basic `stddev` only as first-class | Via `type: number` + raw SQL | Via `type: number` + raw SQL | Via MDX calculated members |
| String / list aggregation (`listagg`) | ✅ first-class `listagg` (per-dialect `STRING_AGG`/`GROUP_CONCAT`/`LISTAGG`/`arrayStringConcat`; `DISTINCT` + `WITHIN GROUP` ordering) | ❌ no string-agg measure type | ✅ `string_agg` helper | ✅ `list` measure type | ✅ generic `string` type wraps aggregate SQL | ❌ semi-additive only |
| Portable scalar-function catalog in expressions | ✅ **41 entries** (string, numeric, conditional, date/time, JSON). The *answer* is pinned, not just the spelling — see [below](#what-portable-means-here) | ✅ cross-database macros (`dateadd`, `datediff`, `split_part`, `listagg`, …) | ✅ standard function set, implemented per dialect | ❌ native SQL per dialect | ❌ raw SQL passthrough | MDX function layer |
| JSON access in expressions | ✅ `json_value(x, path)` on all 10 dialects, with one meaning: NULL for a missing path **and** for one pointing at an object or array | Via warehouse SQL | Via warehouse SQL | Via warehouse SQL | Via warehouse SQL | Via warehouse SQL |
| Conversion / funnel metrics | ❌ | ✅ | Patterns | Patterns | Patterns | Patterns |
| Same number on every engine (zero divisor, overflow, integer `AVG`/`SUM`) | ✅ pinned and executed: `x/0` is NULL everywhere, an overflowing cast never returns a rounded-down number, integer averages stay exact — see [below](#what-portable-means-here) | Inherits engine semantics | Partly normalized: `greatest` / `least` NULL if any argument is, `round` half away from zero, `length` in characters; `x / 0` is left to the engine (`inf` on DuckDB), and "perfect compatibility across all dialects for all functions is not guaranteed" | Inherits engine semantics | Inherits engine semantics | Inherits engine semantics |
| Symmetric aggregates | ❌ same result another way: one-side measures deduplicated on their table's key, independent facts as `UNION ALL` legs (CFL) | ❌ | ✅ | ✅ | ✅ | ✅ (OLAP) |
| Hierarchical subtotals (`WITH ROLLUP` / `WITH CUBE`) | ✅ first-class in **Semantic QL** (trailing modifier + `GROUPING()` flag columns; dialect-portable across all 10 drivers) | ❌ presentation concern | ❌ | UI-only checkbox; no LookML construct | "Rollup" means pre-aggregation tables, not the SQL operator | Via MDX/DAX |
| Natural SQL query surface | ✅ **Semantic QL** (OBSQL) with explicit `MEASURE()` marker + aggregate-wrap matching — over **Arrow Flight SQL AND PostgreSQL wire** (v2.5.0+) | ❌ | n/a (Malloy DSL) | n/a (LookML DSL) | ✅ Cube SQL API (Postgres-wire) | n/a (MDX/DAX) |
| Read-only governance — **no raw-SQL or write-op escape hatch** | ✅ closed by design: raw SQL → `RAW_SQL_REJECTED`, DDL/DML → `WRITE_OPERATION_REJECTED`, catalog probes answered from the model | dbt SL is read-only by API shape; no raw-SQL surface | Malloy emits its own queries | Looker SQL Runner allows raw SQL | Cube SQL API rejects writes; raw SELECTs flow through | AtScale routes through MDX/DAX |
| Multi-rooted modeling (peer-rooted facts) | ✅ independent `dataObjects` | ✅ independent `semantic_models` | ❌ single-rooted `source` | ❌ single-rooted `explore` (joined facts only) | ✅ independent cubes | ✅ multiple facts in one Cube via conformed dims |
| Multi-fact query plan | `UNION ALL` legs (CFL) | `FULL OUTER JOIN` on shared entities | n/a | JOIN inside explore (symmetric agg) | Per-fact subqueries `FULL JOIN`ed on shared dimensions (**multi-fact views**, Tesseract, v1.7+) | JOIN with OLAP aggregation |
| Multi-path joins (between same pair) | ✅ per-query selection via `pathName` + `usePathNames`, or per-dimension roles (`via` + `pathName`), several in one query | ❌ no path-name primitive | ❌ aliased sources (model-time) | `from` aliasing (model-time) | Dijkstra + member-type priority heuristic; pin via `views` | Role-playing dimensions (model-time) |
| Composability discovery — given a partial query, which artefacts can still be added | ✅ **[ACR](../guide/composability.md)** (`composables` endpoint) — bidirectional, member-level, **fanout-aware** and CFL-aware; governed REST surface over a multi-fact model + guided UI highlighting | Partial — programmatic but **metric-anchored & asymmetric**: dimensions-for-metrics (`mf list dimensions --metrics`, GraphQL `dimensionsPaginated(metrics:)`, JDBC `metrics_for_dimensions`) | ✅ headless query-builder `ASTQuery.getInputSchema()` ("fields that can be added") — **editor-oriented, single-rooted `source` scope** | ❌ only static per-field attributes via `lookml_model_explore`; picker not selection-aware | ❌ `/meta` is a static schema dump; incompatible members surface only as a query-time error | ❌ implicit in cube relationships / conformed dimensions; no composability API |
| Dimension-value search (which values a column holds, to write a filter that matches) | ✅ `POST /v1/values` and `obsl values` list a dimension's values or search them: exact, prefix and contains matches in the database, then a fuzzy pass for misspellings (`Germny` finds `Germany`); a date or number dimension returns its minimum and maximum. Each step is an ordinary dimension-only query through the compile and cached-execute path, so static and tenant filters restrict the values; `valueSearch: false` keeps a column's values from being listed — see [the endpoint](../api/endpoints.md#post-v1sessionssession_idmodelsmodel_idvalues) | Lists, does not search: `list dimension-values --dimension --metrics` (`mf` / `dbt sl`), and a query with only a group-by returns a dimension's values (JDBC, GraphQL); narrowing them takes a `where` filter | ✅ the `index` query operator builds a search index of field / value pairs weighted by cardinality, optionally `sample:`d, searched with a regular expression on `fieldValue`; documented for filter suggestions and LLMs | ✅ filter suggestions: a `SELECT DISTINCT` on the field, matched against the typed term (API `model_fieldname_suggestions`, `term` evaluated as `%term%`); `full_suggestions: yes` applies the Explore's joins, `sql_always_where` and `access_filter`; `suggestable: no` turns a field off | Via queries: a dimension-only query returns its unique values (the documented recipe for filter dropdowns), narrowed with case-insensitive `contains` / `startsWith` filters; no ranking or fuzzy match | Excel add-in: member values match as you type in Filter by Values; no value search API found in the documentation |
| Nested / hierarchical results | ❌ | ❌ | ✅ (`nest`) | ❌ | ❌ | ❌ |
| Repeated columns (`ARRAY<STRUCT>`) queryable in the model | ✅ **`nestedIn`** — an array column is declared as a data object and unnested per dialect on 8 of 10 engines (Dremio and Oracle read a view instead). Its keys stay *data*, so "spend by label key" needs no column per key — see [Nested data objects](../guide/model-format.md#nested-data-objects-nestedin) | Flatten upstream in dbt | ✅ first-class — a repeated record is a built-in `join_many`, read with dot notation | Via an `UNNEST` derived table | Flatten in the cube's SQL | Flatten upstream |
| OLAP hierarchies (multi-level, parent-child) | ❌ | ❌ | ❌ | Partial | Partial — level-based `hierarchies` + view folders; no parent-child / ragged | ✅ first-class |
| Custom granularities / fiscal calendars | ⚠️ fiscal quarters and years (`fiscalYearStartMonth`); no custom granularities | ✅ `custom_granularities` on a time spine | ❌ | Via `dimension_group` + derived tables | ✅ custom granularities + calendar cubes (4-5-4, fiscal) | ✅ first-class time dimensions |
| MDX / Excel pivot tables | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ unique |
| RDF/SPARQL view of the model itself | ✅ the model exports as an OWL + SHACL graph and answers read-only SPARQL, so *"which measures read this column?"* is a query rather than a code search | ❌ | ❌ | ❌ | ❌ | ❌ |
| Lineage of artefacts and queries | ✅ for each dimension, measure, metric and rule, and **per query** (the joins the planner chose, multi-fact `UNION ALL` legs, `exists` subqueries), down to columns and tables; JSON, Mermaid or Turtle linked into the model graph (`prov:wasDerivedFrom`); REST, CLI (`obsl lineage`) and UI; downstream impact (*"what reads this column?"*) is a SPARQL query over the model graph — see [Lineage](../api/endpoints.md#lineage) | Partial: the Catalog DAG includes semantic models, metrics and saved queries; column-level lineage covers only models, sources and snapshots (Catalog on Enterprise tiers, free locally with dbt v2); no per-query lineage; Discovery API (GraphQL) | ❌ none documented | Partial: object-level lineage from BigQuery tables to views, Explores, Looks and dashboards in Knowledge Catalog (Looker Google Cloud core only, Preview, no column-level); the IDE shows where a field is used | Partial: Cube Cloud Metadata API: lineage from cubes and members to source tables, with database names and SQL expressions, for catalog integrations; no per-query lineage | Partial: the Design Center Lineage panel links SML objects within a repository, upstream and downstream; the Queries page lists the attributes and metrics a query used |
| Business rules in the model, compiled to the query that reports their findings | ✅ `rules:` over dimensions, measures and metrics, no SQL: a row-level rule becomes a `WHERE`, an aggregate rule a `HAVING` at its declared grain, through the same planner as any query; classification / eligibility rules return members, validation / constraint rules return violations; `GET .../rules`, `POST .../rules/{name}/evaluate` and `POST .../rules/evaluate` (report), `obsl rules evaluate` in the CLI, the UI's Business Rules tab, and MCP tools — see [Business Rules](../guide/business-rules.md) | Data tests only: SQL assertions (`unique`, `not_null`, singular tests) on models, sources, seeds, snapshots and columns that return failing rows; not defined on a metric or at a grouping grain | ❌ no rule or assertion construct in the language; annotations are stored verbatim and "the compiler does not interpret them" | Partial: `test:` blocks with `explore_source` + `assert` evaluate a yesno expression on every row of an Explore query, so an assertion over an aggregate is possible; run by the CI Assert Validator, not served as a query surface | ❌ the `cube` object has no test, assertion or rule parameter (its parameters: `sql`, `measures`, `dimensions`, `segments`, `joins`, `pre_aggregations`, `hierarchies`, `access_policy`, `meta`, ...) | ❌ none found: SML's documented objects (datasets, dimensions, metrics, calculations, perspectives, row security) carry no rule or assertion |
| Links from artefacts into an external ontology (SKOS mapping relations, provenance) | ✅ `externalConceptMappings` on the model, data objects, dimensions, measures, metrics and rules: a concept IRI, a SKOS relation (`exact` / `close` / `broader` / `narrower` / `related`) and provenance, with `ontology.prefixes`; projected as `skos:*Match` triples in the RDF graph and discoverable over `GET .../concept-mappings` (+ `/namespaces`, `/unmapped`) — see [External Concept Mappings](../guide/concept-mappings.md) | Free-form `meta` on semantic models, dimensions, entities and metrics; dbt "treats `meta` as metadata only" and does not interpret it | ❌ only annotations (`# tag`), which the compiler hands back uninterpreted | Free-form `tags` strings on fields, "not used by the Looker model" but passed to integrations and the API | Free-form `meta` ("can be used to pass any information to the frontend"), with an `ai_context` key that gives an agent free-text guidance; no IRI or relation vocabulary | ❌ none found in SML's documented objects |
| MCP server | ✅ | ✅ (dbt-mcp) | ✅ (Publisher; `malloy-cli mcp` over stdio) | ✅ managed Looker MCP server + MCP Toolbox (2026) | ✅ | ✅ |
| Command-line interface | ✅ `obsl` — **queries from the terminal** (`execute --sql '<OBSQL>'` or `-q query.json`, locally or against a deployment's curated model), **compiles to SQL without touching a warehouse**, and adds `validate` / `describe` / `diagram` (Mermaid ER, raw or Markdown) / `graph` (RDF Turtle) / `sparql` (SELECT or ASK over the model graph) / `rules list` / `rules compile` / `rules evaluate` / `lineage` (a dimension, measure, metric, rule or query, as Mermaid, Markdown, JSON or Turtle) / `convert` (OSI ↔ OBML) / `dialects`; `-o` writes a file, and `--server` runs against a deployment's curated model (so `diagram`, `graph` and `lineage` download from it). `validate` exits non-zero on an invalid model, and `rules compile` / `rules evaluate` on a rule that fails to compile or run, so a change can gate a PR; rule findings do not change the exit code (see [CLI](../guide/cli.md)) | ✅ CLI-first as a product; MetricFlow adds `mf query`, `mf validate-configs` and `mf list metrics` / `mf list dimensions` (`dbt sl …` on the platform). Queries and validates; model introspection and lineage come from `dbt docs` as a generated site rather than terminal output | ✅ `malloy-cli` — `run` (execute), `compile` (to SQL), `build` (persist sources), `connections`, `fmt`, `mcp` (an MCP server over stdio) | ❌ no first-party CLI; the community [spectacles](https://github.com/spectacles-ci/spectacles) validates LookML through the Looker API for CI | ✅ broad, on a different axis — **two CLIs**: the legacy `cubejs-cli` (`create` / `generate` / `validate` / `token` / `deploy`) and the current single-binary `cube`, a Rust rewrite covering the platform API: `deploy` / `data-model` / `deployments` / `environments` / `variables` / `github`, `workbooks` / `reports` / `workspace`, and `users` / `groups` / `policies` / `scim` / `oidc`, with OAuth device-flow login, JSON output and deterministic exit codes throughout. Cloud-oriented. **Neither runs a semantic query** - there is no query command and no generic API passthrough | Partial — `sml-cli` deploys models (incl. to Tableau Server) for CI/CD and `sml-converters` converts dbt→SML; querying goes through the AI-Link Python SDK |
| Interactive playground / UI | ✅ Gradio (incl. RDF ontology graph) | dbt Cloud Studio (paid) | VS Code + Publisher | ✅ Looker IDE | Cube Playground / Studio | ✅ Design Center |
| Notebook authoring (VS Code / Colab) | ✅ `quickstart.ipynb` runs natively in VS Code or Colab | Via dbt-cli in any notebook | Notebook tutorials | ❌ | ❌ | ❌ |
| Built-in BI dashboards | ❌ | ❌ | ✅ renderer dashboards in VS Code, reports in Publisher | ✅ Looker | ❌ | Via MDX in Tableau/Excel |
| Pre-aggregations / materialization | ❌ | Via dbt models | ✅ persistence (`#@ persist`, built by `malloy-cli build`; experimental) and Publisher's `#(materialize)` with schedules, `#(rollup)` and extracts | ✅ (PDTs) | ✅ flagship | ✅ autonomous |
| Result cache | ✅ file cache based on freshness inheritance (TTL from `dataObject.refresh`; ETL heartbeat invalidation) | dbt Cloud query cache | ❌ | Looker query cache (`persist_for`) + aggregate awareness | Tiered (in-memory + optional Redis + Cube Store) with refresh-key TTL | Built-in cache + autonomous aggregates |
| Transport security on the self-hosted surfaces | ✅ **TLS on all three surfaces**: pgwire answers the `SSLRequest` and upgrades the socket, Flight SQL serves `grpc+tls` (both v2.28.0+), and REST serves HTTPS. Each takes a client CA for **mutual TLS** (`PGWIRE_TLS_*` / `FLIGHT_TLS_*` / `API_TLS_*`), read by one shared loader, and half a pair refuses to start rather than serving plaintext under a configuration that reads as encrypted. Verified against libpq, Python ADBC, the Flight SQL JDBC driver, DuckDB and curl | n/a — no self-hosted runtime; dbt Cloud terminates TLS at its edge | n/a for a wire protocol — the server surface is the **Publisher** companion (REST + MCP), not a SQL listener, so there is no `SSLRequest` to answer; Publisher's own HTTPS posture is not assessed here | n/a — no SQL wire listener; the API and JDBC driver are HTTPS | ❌ on the listener: the SQL API answers `N` to every `SSLRequest` ([`pg-srv/src/protocol.rs`](https://github.com/cube-js/cube/blob/master/rust/cubesql/pg-srv/src/protocol.rs) `SSLResponse` is `const CODE: u8 = b'N'`). Cube Cloud terminates TLS at its edge | ✅ TLS on ODBC/JDBC (SQL) and XMLA (MDX) |
| Local analytical engine as a client (DuckDB) | ✅ documented and tested end to end against the real extension, both ways: `ATTACH … (TYPE postgres)` mounts a model as a table, and `adbc_scanner` scans it over Flight SQL — see [the guide](../guide/duckdb.md) | ❌ | n/a — Malloy *runs on* DuckDB as an engine rather than exposing a surface for it to consume | ❌ | Plausible but untested by us: Cube emulates `pg_class` / `pg_namespace` / `pg_attribute` / `pg_type`, so `ATTACH` may work; we have not verified it and Cube does not document it | ❌ |
| Row-level security in model | ❌ | Via dbt | Experimental: **givens** (`where: orders.tenant_id = $TENANT`, set per caller by the host); Publisher adds `#(access_filter)`. Publisher itself authenticates no one | ✅ | ✅ (`query_rewrite`) | ✅ enterprise |
| Multi-tenancy primitives | Sessions only | Cloud-managed | Givens (experimental) and per-tenant connection config overlays (BigQuery) | ❌ | ✅ first-class | ✅ enterprise |
| OSI / Apache Ossie interoperability | ✅ converter, both ways, also standalone (`osi-orionbelt`) | ❌ | ❌ | ❌ | ✅ import and export via the Cube CLI and Platform API (Oct 2026; CLI in preview) | ✅ founding contributor |

</div>

## Detailed comparisons

- [vs. dbt Semantic Layer (MetricFlow)](dbt.md) — coupled to dbt projects, served via dbt Cloud
- [vs. Malloy](malloy.md) — a query language with semantic modeling, plus the Publisher REST/MCP server
- [vs. LookML / Looker](lookml.md) — the proprietary modeling language behind Google Cloud Looker
- [vs. Cube](cube.md) — the OSS production semantic layer with pre-aggregations and multi-API parity (Postgres wire, REST, GraphQL)
- [vs. AtScale](atscale.md) — the enterprise universal semantic layer with native MDX/DAX for Excel and Power BI live connections
- [vs. Snowflake Semantic Views and Databricks Metric Views](warehouse-semantics.md) — semantic capabilities compared, not products: the semantic objects inside one warehouse

## What "portable" means here

Three rows above claim something stronger than "it compiles on every engine", and
they are worth unpacking, because the usual meaning of portable is only the first
of them.

**The same call.** Most tools give you a function that exists everywhere. That is
spelling: `split_part` here, `SPLIT_PART` there, a macro somewhere else.

**The same answer.** Engines genuinely disagree about results, and a catalog that
only fixes spelling passes the disagreement through to your dashboard:

| expression | what engines do | what OBSL returns |
|---|---|---|
| `round(x)` where `x` is a float 2.5 | ClickHouse, PostgreSQL and MySQL round ties to even for their float type and answer 2 | **3**, everywhere and for both numeric types |
| `trunc(-1.9)` | Databricks has no numeric truncation at all | **-1**, everywhere |
| `greatest(1, NULL, 3)` | four engines skip the NULL and answer 3 | **NULL**, everywhere |
| `length('äbcd')` | ClickHouse and MySQL count bytes and answer 5 | **4** — characters |
| `x / 0` | `inf` on one engine, an error on four, NULL on the rest | **NULL**, everywhere |
| `json_value(doc, '$.a')` where `a` is an object | four engines return the serialized JSON | **NULL** — the path did not reach a scalar |

**Checked by running it.** Each row is executed against live engines and asserted
against the documented value, rather than derived from vendor documentation. That
distinction earned its place: several of the behaviours above are not what the
docs of the engine in question say.

If you would rather have the engine's own behaviour, you still can — the catalog
covers the calls it lists, and anything else passes through. Setting
`expressionMode: portable` flips that, turning an uncatalogued call into an error
so an engine dependency cannot be picked up by accident.

## Topology: a recurring theme

Most semantic layers assume a **single-rooted, tree-shaped** model (one fact at the center, dimensions fanning out). OBSL is built on a **directed join graph (DAG)** that supports:

- **Star** and **snowflake** schemas (the common cases)
- **Multi-rooted** models — query across multiple unrelated facts in a single semantic surface, resolved via the **CFL (Composite Fact Layer)** planner that emits `UNION ALL` legs
- **Multi-path** joins — multiple valid join paths between the same pair of objects, named via `pathName` and selected per query via `usePathNames`, or pinned per dimension (`via` + `pathName`) so several roles of one table appear in one query
- **Cycle detection** — explicit, not silent

This matters when your warehouse doesn't fit a clean star: you need ship-address vs. billing-address joins to the same dimension, or a single API surface that exposes revenue *and* support tickets together. See the [Compilation Pipeline](../guide/compilation.md) guide for how this flows through the planner.

### How each tool actually handles multi-fact queries

Two separate questions matter here, and they cut differently across tools:

1. **Modeling-time**: does the language let you declare independent peer entities (multiple facts) with their own joins to shared dimensions, or are joins scoped to a single base context (one explore, one source) so peer-rooted topology can't be expressed at all?
2. **Query-time**: when a query asks for measures from multiple facts, is the SQL plan a single `JOIN` graph (with fanout risk, mitigated by symmetric aggregates) or `UNION ALL` legs?

A constraint that's universal: every tool here requires you to **declare entities (tables/cubes/sources/dataObjects) first** — you can't ad-hoc add a join to an undefined table. The differences are about how those declared entities can be wired together.

| Tool | Peer-rooted modeling | Multi-fact query plan |
|---|---|---|
| **OBSL** | ✅ `dataObjects` are independent peers, each with its own joins | `UNION ALL` legs (CFL) with NULL-padding for missing measures |
| **dbt SL (MetricFlow)** | ✅ `semantic_models` are independent peers; joins via shared entities | `FULL OUTER JOIN` on the shared entity (per dbt's `join-logic.md`) |
| **Malloy** | ❌ every `source` is single-rooted; `join_one` / `join_many` always presume one root | n/a (separate queries) |
| **LookML** | ❌ joins live inside one `explore` (one base view + joined views) | JOIN inside the explore (symmetric agg) |
| **Looker (runtime)** | n/a | `merged_results` merges two queries' results in the API layer |
| **Cube** | ✅ cubes are independent peers with `joins` blocks; planner traverses the cube graph (Dijkstra) — *shortest path is not always the semantically correct one* | **Multi-fact views** (Tesseract, GA + default in Core v1.7): one aggregating subquery per fact, `FULL JOIN`ed on the shared dimensions. Single-fact queries still resolve to one JOIN path with symmetric aggregates |
| **AtScale** | ✅ multiple fact datasets in one Cube connected by conformed dimensions; virtual cubes compose Cubes | JOIN with OLAP-style aggregation |

So **peer-rooted modeling** isn't unique to OBSL — Cube, dbt MetricFlow, and AtScale all support it. **Single-rooted-only** sits with Malloy and LookML, by language design.

The **multi-fact query plans split three ways**, and the correctness story is non-trivial for two of them:

- **`UNION ALL` (OBSL)** — one leg per fact; each leg `SELECT … FROM fact_n JOIN dims … GROUP BY …`. The two facts are *never in the same `FROM` clause*, so the **chasm trap** (cross-product when both facts have multiple rows per shared dim key) cannot occur by construction. No symmetric-aggregate accounting required. The cost is two SQL passes, one per leg.

- **Pre-aggregated subqueries joined on shared keys (dbt MetricFlow, Cube)** — each fact is aggregated on its own first, then the results are joined on the conformed columns. **Correctness depends on that pre-aggregation**: if `sales` has 3 rows for user_1 and `returns` has 2, a raw `FROM sales FULL OUTER JOIN returns ON user_id` produces 6 rows and inflated sums. Both engines aggregate each side before the join, so the join is over one row per key per side.
    - *dbt MetricFlow* joins peer fact tables `FULL OUTER JOIN` on the shared entity (per its `join-logic.md`).
    - *Cube* does the same in **multi-fact views** (Tesseract, GA and default-on in Core v1.7): one independent subquery per fact joining only the tables that fact needs, `FULL JOIN`ed on all common dimension columns, `NULL` where a fact has no matching row. It requires each fact cube to declare a **direct** join to every shared dimension at a root-level join path, and the join-key granularity to match the `GROUP BY` granularity.

- **Single JOIN path with symmetric aggregates (LookML, AtScale, and Cube within one fact)** — planner picks one path through the join graph (explore-base-rooted in LookML; OLAP aggregation in AtScale; Dijkstra in Cube) and wraps each measure's aggregation in **symmetric-aggregate** SQL (DISTINCT-aware SUMs, COUNT(DISTINCT …) over surrogate keys, etc.) to undo the fanout the JOIN introduces. Works for many common shapes — but it's a *correction during aggregation* rather than a structural fix, and edge cases (multiple unique-distinct columns, nested aggregations, mixed COUNT/SUM) can still produce surprising numbers. Cube's own docs recommend `views` for "join predictability and stability" — i.e., pin the path at model-design time rather than trusting the planner to pick correctly.

OBSL's UNION ALL plan trades extra SQL passes for the absence of an entire class of fanout problem. Cube's and MetricFlow's pre-aggregate-then-join plan reaches the same safety through a different shape, at the cost (in Cube's case) of a stricter modeling requirement on how facts reach conformed dimensions.

For **multi-path joins** between the same pair of entities (e.g., `Order.ship_address_id` vs `Order.bill_address_id` both pointing to `Address`):

- **OBSL**: declare both with `secondary: true` + `pathName`; pick at query time via `usePathNames`. **Per-query selection — unique here.**
- **Cube**: graph allows multiple paths; planner resolves with Dijkstra + a member-type priority heuristic (measures → dimensions → segments → time dimensions); pin via a `view` for predictability. **Graph-aware but not per-query selectable** — and the choice of *shortest path* is a graph-theoretic answer to what is fundamentally a semantic question. When a query asks for "orders by address," shortest-path picks one of `ship_address_id` / `bill_address_id` based on edge weights, not on the consumer's intent. The two paths may yield genuinely different correct answers; Dijkstra picks the one the heuristic prefers. Views can pin the choice, but only at model-design time, not per query.
- **AtScale**: role-playing dimensions — same dim aliased into multiple roles (`OrderDate`, `ShipDate`). Model-time aliasing.
- **LookML**: `from` aliasing — same view declared twice in an explore under different aliases. Model-time.
- **Malloy**: aliased sources (`source: ship_addr is address`). Model-time.
- **dbt MetricFlow**: no first-class path-name primitive.

**What's structurally distinct about OBSL** after the corrections:

1. **`UNION ALL` plan avoids the chasm trap by construction** — the two facts never share a `FROM` clause, so cross-product fanout is impossible. LookML's and AtScale's single-JOIN-path approach has to *correct for* fanout with symmetric aggregates; CFL avoids needing a correction at all. (MetricFlow's and Cube's pre-aggregated-subquery joins are also structurally safe here — this point separates OBSL from the symmetric-aggregate tools, not from those two.)
2. **Per-query path selection** for multi-path joins — Cube has graph-aware multi-path resolution (heuristic) and can pin a path in a view, but OBSL is the only one where the *consumer of the query* picks the path explicitly. Shortest-path is a graph-theoretic answer to a semantic question.
3. **No direct-join requirement between facts and conformed dimensions** — CFL anchors each leg on a common root found by graph search, so a fact can reach a shared dimension through intermediate hops. Cube's multi-fact views require every fact cube to join each shared dimension directly, at a root-level join path.
4. **Static fanout detection** as an explicit error class (`compiler/fanout.py` raises `FanoutError`) — wrong-direction many-to-one joins fail at compile time rather than producing silently-wrong row counts. Where structure alone cannot decide — a measure sourced from the *one* side of a join, whose rows the join replicates — the [grain-dedup pass](../guide/compilation.md#phase-22-grain-deduplication-wrap) aggregates it over rows deduplicated on that object's key rather than over the flattened join. That rewrite now also composes with derived metrics (components split across dedup CTEs and rebuilt in the outer projection), with `HAVING` (predicates on a deduplicated measure move to the outer `WHERE`), and with `total` / cumulative / window metrics; what it cannot express is refused with a named reason rather than silently inflated.

AtScale's conformed-dimensions-within-a-Cube + virtual cubes, and Cube's multi-fact views since Core v1.7, are the closest peers in *modeling capability*. Nothing in this comparison set matches OBSL's *combination* of UNION-ALL multi-fact plan + per-query path selection.

## Where OBSL fits best

- **Embedded analytics** in a SaaS product where consumers (apps, agents, BI tools) need a stable JSON Query API and you don't want to ship a DSL interpreter. In a commercial product for others, that takes a commercial license from RALFORION.
- **Multi-tenant** semantic models with TTL-scoped sessions.
- **LLM/agent integration** via MCP — a clean, schema-driven query surface beats teaching the agent a new language.
- **Modern cloud warehouses** including ClickHouse, Databricks, Dremio, and DuckDB.
- **Source-available / self-hostable / air-gapped** deployments.

## Where another tool may be a better fit

- **dbt SL** if you've standardized on dbt and want metrics tightly coupled to your transformation pipeline, with dbt Cloud governance.
- **Malloy** for analyst-driven exploration and BI authoring, especially if you need hierarchical (`nest`) result shapes.
- **Looker** if you're buying an end-to-end BI platform with dashboards, alerts, RLS, and PDTs — and the per-user licensing fits your org.
- **Cube** if you need pre-aggregations for sub-second analytics on large datasets, first-class multi-tenancy/RLS, or a curated view layer with hierarchies, folders, and custom calendars (4-5-4) — and you're willing to operate (or pay for Cube Cloud to operate) the heavier runtime. (PostgreSQL-wire BI connectivity is no longer a Cube exclusive — OBSL also speaks it as of v2.5.0. Multi-fact querying is no longer an OBSL exclusive either — Cube Core v1.7 ships multi-fact views.)
- **AtScale** if your business users live in Excel pivot tables and need native MDX, or you need DAX for Power BI live connections — no other tool in this comparison set speaks those protocols.

These tools are not mutually exclusive — it's plausible to ship a BI platform (Looker / AtScale) for the human audience and OBSL alongside it for the embedded / API / agent audience.

---

## About OSI

Several comparisons reference **OSI (Open Semantic Interchange)** — an open standard for portable semantic models, founded to let metric and dimension definitions move between BI tools, semantic layers, and data platforms without rewriting. See [open-semantic-interchange.org](https://open-semantic-interchange.org/) for the specification.

OBSL ships bidirectional converters (`POST /v1/convert/osi-to-obml`, `POST /v1/convert/obml-to-osi`) and Import/Export buttons in the Gradio playground. AtScale is a founding contributor to the OSI initiative, and Cube imports and exports Apache Ossie through its CLI and Platform API (since October 2026; the CLI is in preview). dbt, Malloy and LookML do not currently support OSI directly. See the [OSI Interoperability](../guide/osi.md) guide for usage details.
