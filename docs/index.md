---
description: OrionBelt Semantic Layer is a source-available Semantic and Context Layer and Rule Engine that runs as a Semantic Sidecar for agentic AI, analytics, data quality, and governance. YAML models compile to SQL across 10 dialects, exposed via REST, MCP, Arrow Flight SQL, and Postgres wire.
---

<p align="center">
  <img src="assets/ORIONBELT_Logo.png" alt="OrionBelt Logo" width="400">
</p>

# OrionBelt Semantic and Context Layer, Rule Engine, and Semantic Sidecar

**A source-available Semantic and Context Layer and Rule Engine, run as a Semantic Sidecar for agentic AI, analytics, data quality, and governance systems.**

**Inject governed semantics into systems that never had them.**

OrionBelt Semantic Layer (OBSL) is a thin runtime that sits *next to* existing platforms — AI agents, BI tools, data-quality pipelines, regulatory and KPI reporting — and injects governed business semantics without forcing those systems to absorb a new semantic infrastructure.

Define dimensions, measures, metrics, business rules, and semantic context in declarative YAML models. OBSL compiles and executes them as optimized, dialect-specific SQL across **BigQuery, ClickHouse, Databricks, Dremio, DuckDB / MotherDuck, MySQL, Oracle, PostgreSQL, Snowflake, and SQL Server** — surfaced over REST, MCP, Arrow Flight SQL, and the PostgreSQL wire protocol.

Query using **business concepts** — not raw tables and SQL. The same semantic model powers AI agents, analytics workflows, data-quality checks, regulatory and business KPIs, and reporting use cases. **Analytics as Code — and beyond.** The full loop from declarative YAML through executable SQL, DQ rules, KPIs, and semantic context to query results is programmable, reviewable, and reproducible — no BI tool in the middle.

!!! tip "Agents can model the questions"
    Start with a set of questions and define just the data objects, relationships, and calculations they need. Submit the OBML model and independent queries together to `POST /v1/oneshot/batch` for validation, compilation, and optional execution in one request. Fresh models are removed after the batch by default, or retained in the session for follow-ups. [Try the complete agent workflow](guide/agent-workflows.md).

## What is a Semantic Sidecar?

The *sidecar pattern* comes from container platforms: a small, focused process runs alongside a main application and adds capability the main process doesn't have, without changing it.

OBSL applies the same pattern to **semantics**:

- It's a **runtime, not a rewrite.** Existing BI tools, AI agents, governance systems, and DQ pipelines keep talking to their databases — OBSL attaches a governed semantic interface alongside them.
- It's **multi-surface by design.** The same model is reachable over REST (for agents and apps), MCP (for LLM clients), Arrow Flight SQL + PostgreSQL wire (for BI tools), and direct DB-API drivers (for Python). One model, many channels.
- It's **opinionated about correctness, not deployment.** Dialect-aware SQL generation, fan-trap-safe joins, and dimensional metrics are non-negotiable; where to run OBSL — embedded in your app, alongside a warehouse, behind a proxy, in a single container — is your call.
- It's **source-available, with a clock on it.** BUSL-1.1 today; each version converts to Apache 2.0 four years after its release. No SaaS lock-in is required to use the full v2.6 surface.

## What is a Context Layer?

A semantic layer tells a consumer *how* to compute a number: which table, which join, which aggregate. A context layer also tells it *what the number means* and what the business expects of it, in a form an agent can look up instead of guess. In OBSL that context lives in the same model as the metrics:

- **[Business rules](guide/business-rules.md)** state conditions over the model's dimensions, measures and metrics: who counts as a high-value client, which categories must not sell at a loss. The rule engine compiles each rule to the query that reports its members or violations, and evaluates one rule or all of them into a report over the API, MCP, the CLI (`obsl rules evaluate`) and the UI. The CLI exits non-zero when a rule fails to compile or run, not when it finds violations; a validation rule that runs and reports violations still exits 0, so check its findings (for example with `-f json`) to fail a data-quality job on them.
- **[External concept mappings](guide/concept-mappings.md)** link data objects, dimensions, measures, metrics and rules to the concepts your organisation already governs (schema.org, FIBO, an internal vocabulary), with provenance.
- **[The OBSL graph](guide/obsl.md)** exposes every loaded model as RDF, so its artefacts, joins, rules and concept links can be queried with SPARQL.
- **[Lineage](api/endpoints.md#lineage)** shows what a dimension, measure, metric, rule or query is built from, down to the tables and the joins the planner chose, as a graph (JSON, Mermaid, or Turtle linked into the OBSL graph) in the API, the CLI (`obsl lineage`) and the UI.
- **Descriptions, synonyms and owners** on each artefact give agents the vocabulary users actually speak.

Agents reach all of it over MCP and REST, next to the query tools, so the same model that computes a number can also explain it.

## The OrionBelt trio

OBSL ships three named pillars. You author models in **OBML**, query them in **OBSQL**, and run it all on **OBSL**.

| Short form | Full name | What it is | Reference |
|---|---|---|---|
| **OBSL** | OrionBelt **Semantic Layer** | The system itself — compiler, planner, runtime, REST / Flight / Postgres-wire surfaces | this site |
| **OBML** | OrionBelt **Modeling Language** | Declarative YAML format for defining models | [OBML Model Format](guide/model-format.md) |
| **OBSQL** | OrionBelt **Semantic QL** | SQL surface BI tools and humans actually write — bare-label or `MEASURE()` syntax, aggregation-match validation, `WITH ROLLUP` / `WITH CUBE`, no escape hatch to raw SQL | [OBSQL reference](guide/semantic-ql.md) |

OBSQL flows over **Apache Arrow Flight SQL** (v2.4+) and **PostgreSQL wire** (v2.5+). Same language, two transports — pick whichever your BI tool prefers.

## Why OrionBelt?

- **Model a task as it arrives** — An agent can author a small OBML model and submit it with multiple questions in one [one-shot batch](guide/agent-workflows.md), using the same compiler as shared models
- **One model, many consumers** — Author dimensions / measures / metrics / business rules once in YAML; agentic AI, BI tools, DQ pipelines, regulatory KPIs, and reporting all read from the same governed surface
- **Ontology links to schema.org, FIBO and your own glossary** — The model, data objects, dimensions, measures, metrics and rules link to the concepts your organisation already governs, each as a typed SKOS relation (`exact`, `close`, `broader`, `narrower`, `related`) with provenance (`justification`, `source`, `ontologyVersion`, `confidence`). Structured context rather than free-text notes: an undeclared prefix, a malformed IRI or two conflicting relations fail the model load with the YAML line. Agents look links up over REST, MCP and SPARQL; the compiled SQL never changes. See [External Concept Mappings](guide/concept-mappings.md)
- **Analytics as Code — and beyond** — Version-controlled YAML compiles to dialect-specific SQL, executable DQ rules, KPI definitions, and semantic context. No BI tool in the middle: the full loop from declarative model to query results is programmable, reviewable, and reproducible
- **One model, many dialects** — BigQuery, ClickHouse, Databricks, Dremio, DuckDB / MotherDuck, MySQL, Oracle, PostgreSQL, Snowflake, and SQL Server — no runtime lock-in to any single warehouse
- **The same answer on every engine** — `x / 0` is NULL everywhere, a float `2.5` rounds to 3 everywhere, `greatest()` with a NULL is NULL everywhere: results are pinned and executed against the live engines, not just compiled. `expressionMode: portable` turns an uncatalogued function into an error. See [what portable means here](comparison/index.md#what-portable-means-here)
- **One model, many transports** — REST + MCP (for agents), Arrow Flight SQL + PostgreSQL wire (for BI tools), DB-API drivers (for Python). Choose the surface; the semantics are the same
- **Open interchange** — Convert OBML to [Apache Ossie](guide/osi.md) (the Open Semantic Interchange standard, now at the Apache Incubator) and back, with schema validation in both directions; the converter also ships standalone as `osi-orionbelt`
- **Lineage for every number** — For each dimension, measure, metric, rule and query: the columns and tables it reads and the joins the planner chose, as JSON, Mermaid or Turtle linked into the [OBSL graph](guide/obsl.md). See [Lineage](api/endpoints.md#lineage)
- **Cross-schema & cross-database** — Model data objects across multiple schemas and databases; dimensions, measures, and metrics can span schema boundaries in a single query
- **Safe by construction** — AST-based SQL generation prevents injection and ensures syntactic correctness
- **Precise error reporting** — Validation errors include line and column numbers from your YAML source
- **Static model filters** — Bake mandatory WHERE conditions into the model (by status, region, date range, etc.) — applied to every query automatically, with auto-join extension and ISO 8601 date/timestamp support
- **Automatic join resolution** — Declare relationships between data objects; OrionBelt finds optimal join paths using graph algorithms
- **Multi-fact support** — Composite Fact Layer (CFL) planning handles queries spanning multiple fact tables with UNION ALL and CTE-based aggregation
- **Artefacts Composability Resolution (ACR)** — Given the query so far, the `composables` endpoint returns which dimensions, measures, and metrics can still be added and compile (including CFL candidates), powering guided query building for people and AI agents
- **Machine-readable semantics** — Every loaded model is exported as an OBSL-Core 0.2 RDF graph and queryable via a read-only SPARQL endpoint, so AI agents and knowledge-graph tools can reason over your model, ontology links included as `skos:*Match` triples
- **Session management** — TTL-scoped sessions isolate model state per client, enabling iterative development workflows

## Key Features

| Feature             | Description                                                                                                     |
| ------------------- | --------------------------------------------------------------------------------------------------------------- |
| 10 SQL Dialects     | BigQuery, ClickHouse, Databricks, Dremio, DuckDB/MotherDuck, MySQL, Oracle, Postgres, Snowflake, SQL Server     |
| OrionBelt ML (OBML) | YAML-based data objects, dimensions, measures, metrics, joins                                                   |
| Ontology Links      | Links to schema.org, FIBO or your own glossary on the model, data objects, dimensions, measures, metrics and rules: typed SKOS relations with provenance, checked at load, looked up over REST, MCP and SPARQL. See [External Concept Mappings](guide/concept-mappings.md) |
| Cross-Schema Queries | Dimensions, measures, and metrics can span multiple databases and schemas in a single query                     |
| Static Model Filters | Mandatory WHERE conditions on any column, auto-join, ISO 8601 dates, deduplicated with query-time filters       |
| Star Schema & CFL   | Automatic fact selection and join path resolution                                                               |
| Session Management  | TTL-scoped per-client sessions for the REST API                                                                 |
| REST API            | FastAPI endpoints for session-based model management, validation, compilation, execution, and OSI conversion               |
| Gradio UI           | Interactive web interface for model editing, query testing, SQL compilation, ER diagrams, the ontology graph, business rules, SPARQL, and OSI import/export |
| Business Rules      | Declarative rules over dimensions, measures and metrics (classification, eligibility, validation, constraint), compiled to the query that reports their findings and evaluated one at a time or as a report. See [Business Rules](guide/business-rules.md) |
| Custom Extensions   | Vendor-specific metadata at all model levels (model, data object, column, dimension, measure, metric)           |
| DB-API 2.0 Drivers  | PEP 249 drivers for all 10 databases with transparent OBML compilation                                          |
| Arrow Flight SQL    | Embedded gRPC server for DBeaver, Tableau, Power BI — single container, two ports                               |
| DuckDB as a Client  | A plain DuckDB shell queries the layer: `ATTACH ... (TYPE postgres)` mounts a model as a table, or `adbc_scanner` scans it over Flight SQL. Governed measures join to local Parquet and CSV. See [Using DuckDB as a client](guide/duckdb.md) |
| PostgreSQL Wire     | Native Postgres-protocol surface (v2.5.0+) — Tableau, DBeaver, Superset, Power BI, `psql`, and **Dremio as a federated Postgres source** connect via their built-in Postgres ODBC/JDBC driver; no new connector to install |
| OBSL Graph & SPARQL | Every loaded model is exported as an OBSL-Core 0.2 RDF graph (Turtle) with a read-only SPARQL (SELECT/ASK) endpoint, external concept mappings as SKOS links, and a SPARQL editor with a query gallery in the UI |
| Plugin Architecture | Extensible dialect system with capability flags                                                                 |
| Source Tracking     | Error messages with YAML line/column positions                                                                  |

## Try the demo

**Hosted Gradio UI:** [orionbelt.ralforion.com](https://orionbelt.ralforion.com/ui/?__theme=dark) — pre-loaded example model, compile across dialects, see SQL instantly. ([Swagger](https://orionbelt.ralforion.com/docs) · [ReDoc](https://orionbelt.ralforion.com/redoc))

The hosted demo runs on Cloud Run (HTTPS-only by design), so the **PostgreSQL wire** and **Arrow Flight SQL** transports can't be exposed publicly there. Spin the same demo up locally in one `docker run` — same image, same baked-in `orionbelt_1_commerce` DuckDB dataset, plus all three transports:

```bash
docker run --rm -d --name orionbelt-demo \
  -p 8080:8080 -p 5432:5432 -p 8815:8815 \
  -e PGWIRE_ENABLED=true \
  -e FLIGHT_ENABLED=true \
  ralforion/orionbelt-semantic-layer-api:latest

# REST + Gradio UI:
#   http://localhost:8080/ui
# pgwire (any psql / DBeaver / Tableau / Power BI / Superset / Metabase):
psql "host=localhost port=5432 user=obsl dbname=orionbelt_1_commerce sslmode=disable" \
  -c 'SELECT "Client Name", "Total Sales" LIMIT 5'
# Flight SQL smoke test:
uv run python examples/obsql.py 'SELECT "Client Name", "Total Sales" LIMIT 5'

docker stop orionbelt-demo
```

The container ships with `PGWIRE_AUTH_MODE=trust` (default) — fine for `localhost`, **not** safe to expose to the public internet until SCRAM / password auth lands on the pgwire surface.

## Quick Example

Define a semantic model in YAML:

```yaml
# yaml-language-server: $schema=schema/obml-schema.json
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
      Customer ID:
        code: CUSTOMER_ID
        abstractType: string
      Price:
        code: PRICE
        abstractType: float
        numClass: non-additive
      Quantity:
        code: QUANTITY
        abstractType: int
        numClass: additive
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom:
          - Customer ID
        columnsTo:
          - Customer ID

dimensions:
  Country:
    dataObject: Customers
    column: Country
    resultType: string

measures:
  Revenue:
    resultType: decimal
    aggregation: sum
    expression: "{[Orders].[Price]} * {[Orders].[Quantity]}"
```

Compile a query to SQL:

```python
result = pipeline.compile(query, model, "postgres")
```

```sql
SELECT
  "Customers"."COUNTRY" AS "Country",
  SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS "Revenue"
FROM WAREHOUSE.PUBLIC.ORDERS AS "Orders"
LEFT JOIN WAREHOUSE.PUBLIC.CUSTOMERS AS "Customers"
  ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
GROUP BY "Customers"."COUNTRY"
```

## Getting Started

Ready to dive in? Start with [Installation](getting-started/installation.md) and then follow the [Quick Start](getting-started/quickstart.md) tutorial.

## Commercial Offerings

OrionBelt Semantic Layer is source-available under BUSL-1.1, and each version converts to Apache-2.0 four years after its release. Every feature ships under it; there is no paid feature tier. You may use it for free, including in production and inside your company. RALFORION offers:

- **Commercial license**: for production use as part of a commercial product or service for others, for example embedded analytics in a SaaS product, or a service that runs OBSL behind the scenes (see [LICENSE](https://github.com/ralforion/orionbelt-semantic-layer/blob/main/LICENSE))
- **Commercial cloud offering**: a managed OrionBelt runtime with SLAs
- **Consulting and support**: implementation, modeling and production support

Contact [RALFORION d.o.o.](https://ralforion.com) for details, or licensing@ralforion.com for a commercial license.

---

<p align="center">
  <a href="https://ralforion.com"><img src="assets/RALFORION_doo_Logo.png" alt="RALFORION d.o.o." width="200"></a>
  <br>
  Copyright &copy; 2025-2026 RALFORION d.o.o. &mdash; Licensed under BUSL-1.1
  <br>
  OrionBelt&reg; is a trademark registered in the European Union (EUTM 019338987), owned by Ralf Becher and RALFORION d.o.o.
</p>
