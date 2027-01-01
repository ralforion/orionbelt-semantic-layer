---
description: "Feature comparison between OrionBelt Semantic Layer and LookML, the modelling language behind Looker: explores and joins against OBML models, plus governance and API access."
---

# OBSL vs LookML / Looker

A feature comparison between **OrionBelt Semantic Layer (OBSL)** and **LookML**, the modeling language behind Google Cloud's **Looker** BI platform. Captured 2026-05-23, refreshed 2026-07-31.

---

## TL;DR

- **LookML wins on**: deep BI integration (drill fields, parameters, Liquid templating, PDTs, access filters/grants), `dimension_group` auto-timeframe expansion, symmetric aggregates (Looker invented the term), the broadest warehouse connector portfolio, and a polished proprietary IDE/UI.
- **OBSL wins on**: being **source-available (BUSL-1.1) and self-hostable** (LookML is Looker-only — proprietary, paid, vendor-locked), a **language-agnostic JSON Query API** consumable by any client, **richer modeling topologies** (multi-rooted DAG with first-class named secondary join paths) where LookML's explore is a single-rooted tree, **first-class metric types** for cumulative (with `partitionBy`), period-over-period, and **window** (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) where LookML expresses these via table calculations or filtered measures — not declarative metric types, **9 statistical aggregates** (CORR / COVAR_* / REGR_* / STDDEV_* / VAR_*), an **RDF/SPARQL graph view** of the model, and an explicit **CFL multi-fact planner**. (An MCP server is no longer an OBSL differentiator here: Looker shipped a managed MCP server in 2026, alongside the LookML Agent for AI-assisted modeling and a GA Conversational Analytics API.)
- **Different niches**: LookML is "the modeling language for Looker, your BI platform." OBSL is "an embeddable semantic compiler that exposes metrics over a stable API to apps, agents, and BI tools you didn't have to buy."

LookML and Looker are inseparable in practice — you cannot run LookML without Looker. So this is also a comparison of build-vs-buy on the runtime.

---

## 1. Modeling philosophy

| Aspect | OBSL (OBML) | LookML |
|---|---|---|
| Format | Declarative YAML (`OBML`) | Domain-specific declarative language (`.lkml` files) |
| Source of truth | YAML model files | LookML files, hosted in a Looker project (Git-backed) |
| Top-level constructs | `dataObjects`, `dimensions`, `measures`, `metrics`, `filters` | `connection`, `model`, `view`, `explore`, `dimension`, `dimension_group`, `measure`, `parameter`, `filter`, `derived_table`, `access_filter`, `access_grant` |
| Object scoping | Each `DataObject` has `columns:`; dimensions/measures/metrics live at model scope | Dimensions and measures are *inside* `view`s; joins live in `explore`s in `model` files |
| Repeated columns (`ARRAY<STRUCT>`) | Declared as a data object with `nestedIn`; unnested per dialect — see [Nested data objects](../guide/model-format.md#nested-data-objects-nestedin) | An `UNNEST` derived table, or a view whose `sql_table_name` unnests |
| Runtime | Source-available (BUSL-1.1), self-hosted | **Looker proprietary platform only** (Google Cloud) |

---

## 2. Concept mapping

| OBSL | LookML | Notes |
|---|---|---|
| `DataObject` | `view` | Both wrap a physical table/SQL block |
| `DataObject.columns` | `dimension` declarations on a view | |
| `Dimension` (model-scoped) | n/a — dimensions live on views | LookML has no model-scoped dimensions; views are the unit of definition |
| `Measure` | `measure` (with `type: sum`, `count`, `count_distinct`, `avg`, `running_total`, etc.) | |
| `Metric` `type: derived` | `measure: { type: number; sql: ... ;; }` referencing other measures | |
| `Metric` `type: cumulative` | `measure: { type: running_total }` or table calculations in UI | LookML has narrow built-in support; richer cumulative is UI-side |
| `Metric` `type: period_over_period` | Liquid + filtered measures + table calculations | No first-class metric type |
| `DataObjectJoin` | `explore` `join:` blocks with `relationship: many_to_one` etc. | LookML's `relationship:` drives symmetric aggregates |
| `secondary: true` + `pathName` | Multiple aliased joins (`from:` clause + alternate names) | No first-class path naming |
| `QueryObject` JSON | Looker query (built via UI or sent via API; LookML files are not query targets directly) | |
| OBSL session-scoped REST | Looker API + SDK | |

---

## 3. The headline LookML features

### 3.1 Symmetric aggregates (the original)

Looker pioneered symmetric aggregates as a productionized concept. The `relationship:` keyword on each join (`one_to_one`, `many_to_one`, `one_to_many`, `many_to_many`) tells Looker how to wrap aggregates so joins can fan out without double-counting. OBSL uses a different approach: static fanout detection, the **CFL** planner emitting `UNION ALL` legs, and a [grain-dedup CTE](../guide/compilation.md#phase-22-grain-deduplication-wrap) for measures sourced from the *one* side of a join, which are aggregated over rows deduplicated on that object's key.

| | LookML | OBSL |
|---|---|---|
| Strategy | Symmetric aggregates driven by `relationship:` | Static fanout detection + CFL `UNION ALL` planner + grain-dedup CTE for one-side measures |
| User experience | Implicit, "it just works" if you set `relationship` correctly | Explicit error/plan; CFL output is inspectable |
| Failure mode | Wrong `relationship` → silently wrong numbers | Wrong join model → `FanoutError` raised at compile |
| Coverage | General-purpose across the explore's join graph | A curated envelope: a deduplicated measure composes with `total`, cumulative and window metrics, derived metrics, and `HAVING`; `filterContext`, period-over-period, `ROLLUP`/`CUBE`, and a `grain` override on a deduplicated measure are refused rather than answered wrong |

### 3.2 `dimension_group` (time auto-expansion)

A single LookML declaration generates many time-grain dimensions:

```lookml
dimension_group: created {
 type: time
 timeframes: [raw, date, week, month, quarter, year, day_of_week]
 sql: ${TABLE}.created_at ;;
}
```

That produces `created_raw`, `created_date`, `created_week`, etc. as separate dimensions, each ready to group by.

**OBSL**: a single `Dimension` carries a `timeGrain` enum, and queries pass the grain at query time. More compact in the model, less ergonomic from a "list everything available" UI perspective.

**Empty periods**: Looker fills missing dates in the Explore (`allow_fill`, on by default), also over several dimensions at once, pivots included. It fills automatically for a query with one dimension or pivot and no measure filters, and may turn fill off when it would add too many rows. OBSL fills them per query with `fill: true`, crossed with every other dimension of the query, a count reading 0 and a cumulative metric its window as of the period (see [Filling Empty Periods](../guide/query-language.md#filling-empty-periods-fill)).

### 3.3 Liquid templating + parameters

LookML embeds Liquid (Shopify's template language) for dynamic SQL and UI logic. Combined with `parameter:`, this drives dynamic dimensions, swappable measures, and personalization on user attributes.

```lookml
parameter: metric_selector {
 type: unquoted
 allowed_value: { value: "revenue" }
 allowed_value: { value: "profit" }
}

measure: selected_metric {
 type: sum
 sql: {% if metric_selector._parameter_value == 'revenue' %}
 ${TABLE}.revenue
 {% else %}
 ${TABLE}.profit
 {% endif %} ;;
}
```

**OBSL** has no equivalent. The model is static YAML — runtime swapping is handled by the consumer composing different queries, or by maintaining multiple measure definitions.

### 3.4 PDTs / NDTs (materialization)

Looker can materialize derived tables into the warehouse on a schedule — **PDTs** (Persistent Derived Tables) for SQL-defined datasets, **NDTs** (Native Derived Tables) for derived-from-explore datasets. Looker manages the build, dependency graph, and refresh cadence.

**OBSL** has no materialization story. It's a query-time compiler; "make this faster" is the warehouse's or upstream tool's job (e.g., dbt models, scheduled jobs, materialized views).

### 3.5 Access filters and access grants

LookML has fine-grained row-level security baked into the model: `access_filter: { field: ...; user_attribute: ... }` injects a WHERE based on the logged-in user, and `required_access_grants:` gates fields/measures by role.

**OBSL** has no first-class *user* model, and that is the real gap here: there is no notion of a logged-in user whose attributes filter rows, so nothing corresponds to `access_filter` or `required_access_grants`. Per-user row-level security is the host application's job.

What OBSL does have is *transport-level* authentication and encryption, which is a different axis and worth not conflating: `AUTH_MODE=api_key` requires a credential on every surface (pgwire over SCRAM-SHA-256, so the key never crosses the wire; Flight over a bearer token), and TLS with mutual TLS is available on all three surfaces. That authenticates the *caller*, not the *person* - every authenticated caller sees the same rows. (The public demo runs with no auth by design.)

### 3.6 Drill fields and visualization metadata

LookML carries UI metadata: `drill_fields: [order_id, customer_name, ...]`, `value_format`, `html`, `link`, label/group_label, etc. — Looker uses these to render a coherent BI experience.

**OBSL** carries minimal UI metadata. Rendering is the consumer's job.

---

## 4. Metric types

### 4.1 Aggregation surface on `Measure`

| Family | OBSL | LookML |
|---|---|---|
| Standard | `sum`, `count`, `count_distinct`, `avg`, `min`, `max` | `sum`, `count`, `count_distinct`, `average`, `min`, `max` |
| Shape | `any_value`, `median`,<br>`percentile_cont`, `percentile_disc`,<br>`first`, `last`, `mode`, `listagg` | `sum_distinct`, `average_distinct`,<br>`median`, `median_distinct`,<br>`percentile`, `percentile_distinct`,<br>`list`, `number`, `string`,<br>`date`, `yesno` |
| Statistical | `stddev`, `stddev_pop`, `variance`, `var_pop` | Via `type: number` + raw `sql: STDDEV(...)` — not first-class measure types |
| Association / regression | `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept` | Via `type: number` + raw SQL — not first-class measure types |
| Grand totals | `total: bool` on the measure | Looker UI checkbox (`totals: yes`) — visualization-time, not the model |

**The honest difference**: LookML wins decisively on aggregate-variant *shape* — `sum_distinct`, `average_distinct`, `median_distinct` and `percentile_distinct` are all first-class measure types Looker authors reach for daily. Both have a first-class percentile (OBSL's `percentile_cont` and `percentile_disc`, exact on every dialect but SQL Server, which has neither); OBSL's `any_value` / `mode` / `listagg` cover a different slice. On the statistical side, OBSL ships 9 first-class declarative aggregations with arity validation and per-dialect gating; LookML reaches the same SQL through `type: number` + raw SQL — works, but not validated and not portable across dialects.

### 4.2 Metric types

| OBSL | LookML | Notes |
|---|---|---|
| `Metric` `type: derived` | <pre><code>measure: revenue_per_order {<br> type: number<br> sql: ${revenue} / ${orders} ;;<br>}</code></pre> | Both first-class |
| `Metric` `type: cumulative` (running, rolling over N periods or a `windowSpan` of time, grain-to-date, **per-dimension `partitionBy`**) | `type: running_total` (basic), or table calculations in UI for richer cases | OBSL has richer **declarative** cumulative |
| `Metric` `type: period_over_period` (4 comparison modes) | Filtered measures with Liquid: <pre><code>{% if date.is_in_period %}<br> ...<br>{% endif %}</code></pre> or table calculations | OBSL has a dedicated metric type |
| `Metric` `type: window` — <br>`rank`, `dense_rank`, `row_number`, `ntile`,<br>`lag`, `lead`, `first_value`, `last_value`,<br>`sum` / `avg` / `min` / `max` / `count` over a row `frame` | Looker table calculations (`rank()`, `offset()`, `pivot_offset()`) — UI-side, not LookML model | OBSL ships these as declarative metric types reusable across every consumer; Looker's equivalents live in the dashboard layer |
| `Metric` `type: reaggregate`: a measure aggregated per `per` group, then again (`sum` / `avg` / `min` / `max` / `count` / `median` / percentiles / `first` / `last`) | Not in a measure: a `sum`, `average`, `min`, `max` or `list` measure may not reference another measure. The documented route is a derived table that computes the inner aggregate per group and "dimensionalizes" it, with the outer measure on that dimension | OBSL declares it as one reusable metric, with a first-stage `having`, `population: dimension` and `carryForward` |
| `Measure.filterContext` / `filteredMeasures` | <pre><code>measure: paid_revenue {<br> type: sum<br> filters: [is_paid: "yes"]<br>}</code></pre> | Comparable |

Bottom line: LookML wins on aggregate-variant *shape* (`sum_distinct`, `median_distinct`, `percentile_distinct`) and on UI-side table-calc breadth; OBSL wins on **first-class statistical/regression aggregates** and on **time/window/PoP/cumulative as declarative metric types** that survive across every consumer (BI tool, agent, JSON API) without re-implementing the table calc. See [Trend Analysis](../guide/trend-analysis.md) for the full v2.6 metric / aggregation surface.

---

## 5. Joins

| | OBSL | LookML |
|---|---|---|
| Definition site | `joins:` array on `DataObject` (model-level) | `join:` blocks inside an `explore` (explore-level) |
| Cardinality | `joinType`: `many-to-one`, `one-to-one`, `many-to-many` | `relationship`: `one_to_one`, `many_to_one`, `one_to_many`, `many_to_many` |
| What cardinality drives | Static fanout detection + CFL multi-fact planning + grain dedup for one-side measures | Symmetric aggregates |
| Join condition | `columnsFrom`/`columnsTo` arrays | `sql_on: ${a.id} = ${b.a_id} ;;` (free-form SQL) |
| Multiple paths | First-class via `secondary: true` + named `pathName`, query-time selection via `usePathNames`, or per dimension via `via` + `pathName` (role-playing, several roles in one query) | Multiple aliased joins via `from:` keyword + different names — no path naming primitive |
| Multiple "starting points" | Each query picks a base data object | Each `explore` is a separate starting point with its own join tree |

LookML's `sql_on:` is more flexible (any SQL); OBSL's column lists are more constrained but easier to validate and reason about programmatically.

## 6. Data modeling topology (a major differentiator)

LookML `explore`s are **single-rooted trees**: each explore has one base view and joins fan out from it. To query against two different fact tables you typically build two explores, or design carefully around a shared dimension. Multi-path scenarios (two valid joins between the same view pair) require duplicating the join with a `from:` alias, and there is no first-class "name this path and pick it per query" primitive — the consumer has to know which alias to use.

OBSL is built on a **directed join graph (DAG)** with explicit support for richer topologies:

| Topology | Star (single fact + dims) | Snowflake (chained dims) | Multi-rooted (multiple facts) | Multi-path (alt. joins between same pair) | Cycles |
|---|---|---|---|---|---|
| **OBSL** | ✅ | ✅ | ✅ via CFL `UNION ALL` legs with per-leg common root | ✅ first-class via `secondary: true` + `pathName` + per-query `usePathNames`, or pinned per dimension (`via` + `pathName`) so several roles share one query | Detected and rejected |
| **LookML** | ✅ | ✅ | One explore per fact; no in-explore multi-fact union | Workaround: `from:` aliasing; no path-name primitive | Implicit |

**Why this matters**: Looker's "explore-per-fact" pattern works well when the org's analytics are organized around a few well-curated explores. It works less well when you want a single semantic surface that an embedded app or agent can hit and ask "give me revenue *and* support tickets by customer this month," or when the same dimension table is joined by different keys in different contexts. OBSL's named secondary paths and CFL planner make those messy real-world topologies first-class rather than something to design around.

---

## 7. Dialect / warehouse support

LookML connects via Looker's connector library. Looker supports a very broad list including all the OBSL dialects plus many more (Redshift, Athena, Vertica, Teradata, Oracle, SQL Server, Spark SQL, etc.).

| Dialect | OBSL | Looker |
|---|---|---|
| BigQuery | ✅ | ✅ |
| Snowflake | ✅ | ✅ |
| Postgres | ✅ | ✅ |
| MySQL | ✅ | ✅ |
| DuckDB | ✅ | ❌ (not a typical Looker target) |
| Databricks | ✅ | ✅ |
| ClickHouse | ✅ | ✅ |
| Dremio | ✅ | ✅ |
| Redshift | ❌ | ✅ |
| Athena / Trino / Presto | ❌ | ✅ |
| SQL Server / Oracle | ✅ (SQL Server 2022 and later, Oracle 23ai and later) | ✅ |
| Teradata | ❌ | ✅ |

Looker is broader on enterprise legacy databases; OBSL is competitive on modern cloud warehouses and uniquely supports DuckDB out of the box.

---

## 8. APIs / interfaces

| | OBSL | LookML / Looker |
|---|---|---|
| Natural SQL surface | **OrionBelt Semantic QL (OBSQL)** — `SELECT "dim", "measure" FROM <model>` (or no FROM); `MEASURE()` marker; aggregate-wrap matching; `WITH ROLLUP` / `WITH CUBE` first-class. Routes BI-tool SQL through the same compiler as the JSON API. | Looker has a "SQL Runner" that runs raw warehouse SQL bypassing LookML — useful for inspection but not governed by the semantic layer. The semantic surface itself is reached only through the Looker UI or Looker API. |
| Dimension-value search | `POST /v1/values`, `obsl values`: exact, prefix and contains matches, then fuzzy for misspellings; min / max for a date or number; static and tenant filters apply; `valueSearch: false` opts a column out | ✅ filter suggestions: a `SELECT DISTINCT` on the field, matched against the typed term (API `model_fieldname_suggestions`, `term` evaluated as `%term%`); `full_suggestions: yes` applies the Explore's joins, `sql_always_where` and `access_filter`; `suggestable: no` turns a field off |
| Catalog discovery from BI tools | `SHOW TABLES`, `DESCRIBE`, `information_schema.*`, `pg_catalog.*` answered from the model in-process — BI tools browse the catalog without warehouse round-trips | n/a (Looker is the BI tool — no catalog endpoint to expose) |
| Governance | **Closed by design** — raw warehouse SQL and DDL/DML always reject (`RAW_SQL_REJECTED` / `WRITE_OPERATION_REJECTED`). No env flag to bypass. | SQL Runner is intentionally a hole; access grants gate the *Looker* surface, not raw SQL |
| REST API | Yes — first-party FastAPI service | Yes — Looker API (rich, mature, but proprietary) |
| Arrow Flight SQL | Yes — gRPC server on port 8815 for BI tool connectivity (DBeaver, Tableau, Power BI via Arrow Flight SQL JDBC/ODBC). Multi-model addressing via the `database` gRPC header. | No (Looker is the BI front-end itself) |
| JDBC | Yes — via Arrow Flight SQL JDBC driver | n/a (Looker is the BI tool) |
| DB-API 2.0 drivers | Yes — 10 drivers shipped | No |
| MCP | Yes — first-party server | Yes — managed Looker MCP server, plus the open-source MCP Toolbox (2026) |
| GraphQL | No | No |
| Native SDK | Python (FastAPI client) | Python, Ruby, TypeScript, Java, etc. (`looker-sdk`) |
| UI / Playground | Interactive Gradio playground: SQL Compiler, Query Results table, auto-generated Mermaid ER diagrams, interactive RDF/OBSL ontology graph (vis-network), OSI import/export, settings panel | Looker IDE (very polished) + Looker Explore + dashboards |
| RDF graph + SPARQL | Yes (`/graph`, `/sparql`) | No |
| Format conversion | OSI ↔ OBML (`/convert/*`) | n/a |
| Visualization | Not built-in | First-class: tables, charts, dashboards, alerts |

---

## 9. Licensing vs. proprietary

This is the most consequential difference and worth calling out separately.

| | OBSL | LookML |
|---|---|---|
| License | Source-available (BUSL-1.1) | Proprietary (Google Cloud / Looker) |
| Self-hostable | Yes — runs anywhere Python runs | Limited: Looker is a hosted SaaS; "Looker (original)" had a self-hosted option but is being deprecated |
| Cost | Free under BUSL-1.1, in production too, for your own use; a commercial license for production use as part of a commercial product or service for others | Per-user licensing on the Looker platform |
| Commercial offering | Commercial license for products and services for others · commercial cloud offering · consulting + support | Looker platform — per-user licensing, hosted by Google Cloud |
| Self-host parity | Every feature ships under BUSL-1.1; the commercial license grants the right to use OBSL in products and services for others, never extra features | n/a — Looker is not self-hostable in the modern offering |
| Vendor lock-in | None | LookML files only run inside Looker |
| Air-gapped deploy | Possible | Not supported |
| Format portability | OBML is plain YAML, can be read by any tool | LookML is a Looker-specific DSL with no widely-adopted external parser other than `pylookml` |

For embedded SaaS, multi-tenant analytics, or air-gapped/on-prem use cases, OBSL is the only option of the two.

---

## 10. Other distinctives

| Feature | OBSL | LookML |
|---|---|---|
| `dimension_group` time auto-expansion | ❌ (single dim + grain at query time) | ✅ |
| Liquid templating | ❌ | ✅ |
| `parameter:` runtime knobs | ❌ | ✅ |
| Persistent Derived Tables (PDTs) | ❌ (no materialization) | ✅ |
| Access filters / access grants | ❌ | ✅ |
| Drill fields / UI metadata | Minimal | ✅ |
| Symmetric aggregates | ❌ (uses CFL instead) | ✅ |
| First-class PoP metric type | ✅ | ❌ (table calc / filtered measures) |
| First-class cumulative metric type | ✅ (running, rolling over N periods or a `windowSpan` of time, grain-to-date, `partitionBy`) | Partial (`running_total` only) |
| First-class window metric type (rank / lag / lead / ntile / first_value / last_value, moving sum / avg / min / max / count over a row frame) | ✅ | ❌ (table calculations only — dashboard-side) |
| First-class statistical / regression aggregates as measure types | ✅ 9 declarative aggregations | Via `type: number` + raw SQL — not first-class measure types |
| First-class percentile measure types | ✅ `percentile_cont` / `percentile_disc` | ✅ `percentile` |
| First-class `sum_distinct` / `median_distinct` / `percentile_distinct` measure types | ❌ | ✅ |
| RDF/SPARQL graph view | ✅ | ❌ |
| Business rules compiled to findings | ✅ `rules:` compiled to the query that reports findings (members or violations), evaluated over REST and MCP | Partial: `test:` blocks with `explore_source` + `assert` evaluate a yesno expression on every row of an Explore query, so an assertion over an aggregate is possible; run by the CI Assert Validator, not served as a query surface |
| Links into an external ontology | ✅ `externalConceptMappings` with SKOS relations + provenance, projected to RDF and discoverable over REST | Free-form `tags` strings on fields, "not used by the Looker model" but passed to integrations and the API |
| Named secondary join paths | ✅ | ❌ |
| Explicit CFL multi-fact planner | ✅ | n/a |
| MCP server (LLM/agent) | ✅ | ✅ — managed Looker MCP server, plus open-source MCP Toolbox (2026) |
| AI-assisted model authoring | ❌ | ✅ LookML Agent in the Looker VS Code extension (natural language → LookML, model generation from BigQuery/AlloyDB datasets) |
| Conversational analytics | ❌ | ✅ Conversational Analytics API (GA) with SDK and iframe embedding |
| Reads other vendors' semantic models | OSI ↔ OBML conversion | ✅ reads BigQuery graph definitions and Snowflake semantic views natively |
| Source-available / self-hostable | ✅ | ❌ |
| Built-in BI front-end | ❌ | ✅ |

---

## 11. When to pick which

### Pick **Looker / LookML** when:

- You're already buying Looker, or your org needs an end-to-end BI platform (modeling + dashboards + alerts + governance).
- You need **fine-grained row/field-level security** baked into the model (`access_filter`, `access_grant`).
- You need **PDT/NDT materialization** managed by the modeling layer.
- You need **drill paths** and visualization metadata to drive a coherent BI UI.
- You're running on enterprise legacy warehouses (Redshift, Teradata, Vertica).
- Your team is happy living inside the Looker IDE.

### Pick **OBSL** when:

- You need a **source-available, self-hostable, embeddable** semantic layer — no vendor lock-in.
- Your consumers are **applications, agents, or LLMs** — a stable JSON Query API beats requiring callers to know LookML.
- You need first-class, *reusable* **cumulative** and **period-over-period** metric types instead of expressing them as table calculations.
- You target ClickHouse, Databricks, Dremio, or DuckDB.
- You want a **graph view of the model** (RDF/SPARQL) and **lineage per artefact and per query** (REST, CLI, UI) for governance tooling.
- You need **multi-tenant** semantic models (sessions, TTL) without provisioning a Looker instance per tenant.
- Cost matters and per-user Looker licensing isn't justifiable for your use case.

### They could coexist

A common hybrid: ship Looker for the human BI audience and run OBSL alongside it for the embedded / API / agent audience. The models are expressed twice (different formats), but neither is a strict superset of the other. OSI conversion may help if you're going from another semantic format into OBSL.

---

## 12. Gap analysis

### To match LookML, OBSL would need:

1. **`dimension_group`-style time auto-expansion** — a single dimension declaration that surfaces multiple grain variants in introspection / autocomplete.
2. **Templating / parameters** — a way to inject runtime values into measure SQL or pick between expressions (Liquid-equivalent or simpler conditionals).
3. **Materialization** — first-class PDT-style derived table support, or at least integration hooks to a materialization tool.
4. **Row-level security primitives** — access filters / grants tied to a session-level user attribute.
5. **Symmetric aggregates** as an alternative to (or alongside) CFL — let users pick the strategy.
6. **Drill paths and UI metadata** — `drill_fields:`, `value_format:`, etc., to enable consumer UIs to render coherently.
7. **More dialect coverage** for legacy enterprise databases (Redshift, Trino/Presto) if those markets matter.

### To match OBSL, LookML/Looker would need:

1. **Source-available / self-hostable runtime** (the structural blocker).
2. **First-class cumulative & period-over-period metric types** — declarative versions of what's currently table calculations.
3. **Named secondary join paths** with per-query selection.
4. **RDF/SPARQL graph surface** for governance/lineage.
5. ~~Native MCP server~~ — **closed**: Looker ships a managed MCP server alongside the open-source MCP Toolbox.
6. **OSI ↔ model round-trip** for portability.
7. **Re-aggregation in the model** — an aggregate over another measure's per-group values without a derived table.

---

## References

- Looker filter suggestions: https://docs.cloud.google.com/looker/docs/changing-filter-suggestions
- Looker API `model_fieldname_suggestions`: https://docs.cloud.google.com/looker/docs/reference/looker-api/latest/methods/Metadata/model_fieldname_suggestions
- Looker lineage in Knowledge Catalog (Looker Google Cloud core, Preview): https://docs.cloud.google.com/looker/docs/looker-core-lineage
- LookML `test` parameter (data tests): https://cloud.google.com/looker/docs/reference/param-model-test
- LookML `tags` parameter: https://docs.cloud.google.com/looker/docs/reference/param-field-tags
- OBSL `MetricType` enum: `src/orionbelt/models/semantic.py`
- OBSL CFL planner: `src/orionbelt/compiler/cfl.py`
- OBSL fanout detection: `src/orionbelt/compiler/fanout.py`
- OBSL docs: [Model Format](../guide/model-format.md), [Period-over-Period Metrics](../guide/period-over-period.md), [Compilation Pipeline](../guide/compilation.md)
- LookML docs: https://cloud.google.com/looker/docs/what-is-lookml
- Measures may not reference other aggregate measures: https://docs.cloud.google.com/looker/docs/best-practices/error-measures-with-looker-aggregations-reference-other-aggregations
- LookML `allow_fill`: https://docs.cloud.google.com/looker/docs/reference/param-field-allow-fill
- Looker API: https://cloud.google.com/looker/docs/api-and-integration
- pylookml (programmatic LookML generation): https://github.com/looker-open-source/pylookml
