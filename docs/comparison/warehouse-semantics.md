---
description: "Semantic capabilities of OrionBelt Semantic Layer compared with Snowflake Semantic Views and Databricks Metric Views: model shape, measures, metric types, time, query surface, governance and interchange."
---

# OBSL vs Snowflake Semantic Views and Databricks Metric Views

Snowflake **Semantic Views** and Databricks **Metric Views** are semantic objects inside one warehouse: a schema object that names tables, joins, dimensions and measures, queried in that warehouse's SQL. They are not products you buy on their own, so this page leaves out licensing, pricing and deployment and compares **semantic capabilities** only: what each can express, and what a query can ask of it.

OBSL compiles to both warehouses, and reads a Databricks Metric View's measures in place (see [Using them together](#using-them-together)), so the three are as often combined as chosen between.

Captured 2026-12-14 from the Snowflake and Databricks documentation and release notes. A vendor feature in preview is marked *(Preview)*. Both are changing quickly, so check the linked pages for anything newer.

---

## In short

- **Common ground**: all three declare tables, joins, dimensions and measures once, and compute each measure at the right grain. All have metrics over metrics, filtered measures (on Snowflake through the expression), semi-additive measures (a last balance), level-of-detail measures (on Snowflake in preview) and window-based running totals.
- **The warehouse objects are ahead** where the data already lives: privileges, row-level policies, lineage, tags and certification in the warehouse's own catalog; sharing to other accounts; **pre-aggregation with automatic query rewrite** (both GA in 2026, which OBSL does not have); and their own AI assistants (Cortex Agents, Genie) and BI integrations (a Tableau data source from Snowflake *(Preview)*, a Power BI semantic model from Databricks).
- **OBSL is ahead** on reach and on semantics: one model on **ten engines**, and **across databases** in one query with each part run on its own engine (Databricks reaches other databases through Lakehouse Federation, on its own compute); **governed extension** (a session or an agent adds measures and metrics to a curated model, never tables or joins); **join topology** (several roles of one table in one query, the path chosen per query or per dimension, measures of several facts by any shared dimension); **double counting refused, never silent** (Databricks takes the first match of a many-to-many join); **first-class metric types** (period over period against calendar periods, re-aggregation with `population` and `carryForward`); **fiscal years, time zones and empty periods**, which neither warehouse object documents; aggregations with **one meaning on every engine**; any BI tool over **Arrow Flight SQL and the PostgreSQL wire protocol**; and **lineage per query**, business rules, ontology links and a result cache.

---

## 1. Where the semantics live

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Definition | OBML YAML: `dataObjects`, `dimensions`, `measures`, `metrics`, `filters`, `rules`, `perspectives` | `CREATE SEMANTIC VIEW` with `TABLES`, `RELATIONSHIPS`, `FACTS`, `DIMENSIONS`, `METRICS` clauses, or YAML through `SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML`; GA since June 2025 | `CREATE VIEW ... WITH METRICS LANGUAGE YAML AS $$ ... $$`, YAML with `source`, `joins`, `fields` (or `dimensions`), `measures`, `filter`, `parameters`, `materialization`; Public Preview since May 2025, with no general-availability note for the core yet (window measures, materialization and sharing are GA) |
| Object | A model loaded into OBSL from a file, the API or `MODEL_FILES`; one model spans many tables, and may span several databases | A schema-level object in one Snowflake account; shared or replicated to other accounts | A Unity Catalog view; shared with other Databricks accounts through OpenSharing (Databricks recipients only) |
| Engines it runs on | 10: BigQuery, ClickHouse, Databricks, Dremio, DuckDB, MySQL, Oracle, Postgres, Snowflake, SQL Server | Snowflake | Databricks |
| Authoring | YAML in any editor, validated on load (`obsl validate`, also online against the warehouse); Gradio playground; Jupyter notebook | DDL, YAML, Snowsight, Semantic View Autopilot (a wizard, which also imports Tableau, Power BI and Looker models *(Preview)*), Semantic Studio (Git-backed) | SQL, Catalog Explorer (a builder and a YAML editor), Genie Code from natural language, which also imports Tableau and Power BI files |
| Composing models | `extends` fragments and `inherits` of a parent model ([section 3](#3-composing-models)) | `IMPORTS (...)` of other semantic views *(Preview, December 2026)* | A metric view can be the `source` of another, reusing its measures with `MEASURE(source.m)` and its fields with `source.*` |

---

## 2. Model shape

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Tables and keys | `dataObjects`, each a table or a SQL statement, with `primaryKey: true` on its key columns | Logical tables (a table, view or SQL query) with `PRIMARY KEY` and `UNIQUE` | One `source` (a table, view, SQL query or metric view) and named `joins`; no key declaration (`rely: {at_most_one_match}` asserts one, unchecked) |
| Relationships | `joins` declared from the many side, `joinType` `many-to-one`, `one-to-one` or `many-to-many`; `required: true` for an inner join | `REFERENCES`, cardinality inferred from the keys: many-to-one or one-to-one; many-to-many *(Preview)*; `ASOF` and range joins *(Preview)* | `joins` with `on` or `using`, LEFT OUTER from the source; `cardinality` `many_to_one` (default) or `one_to_many`; a many-to-many join silently takes the first matching row |
| Chains (snowflake schema) | ✅ | ✅ derived transitively | ✅ nested `joins`, read by dot-path (`customer.nation.n_name`) |
| Several fact tables in one model | ✅ | ✅ | Partly: "a metric view models a single fact table"; facts joined `one_to_many` are aggregated apart and blended |
| Measures of two fact tables in one query | ✅ each fact aggregated on its own, then combined (`UNION ALL` legs) by the dimensions they share | ✅ when every dimension is reachable from every metric, at an equal or lower grain | Arithmetic over each fact's own aggregate in one metric view (one aggregate cannot span two sources); across metric views, query-time joins *(Beta)* |
| Same table in two roles (order date and ship date) | ✅ `secondary: true` joins with a `pathName`; a dimension picks its role with `via` + `pathName`, so several roles share one query | ✅ the table declared twice under two aliases | A join `name` is an alias, so a table can be joined twice (no documented example); relationships between metric views declare one per role *(Beta)* |
| Several join paths between two tables | ✅ chosen per query (`usePathNames`) or per dimension | Pinned per metric with `USING (relationship)` *(Preview)*; without it the query fails; not on derived metrics | One path per join name in the tree; relationships between metric views *(Beta)* leave the choice to "the tool that reads them" |
| Double counting across a join | Detected when the query compiles; a measure of the repeated table is deduplicated on its key, or the query is refused with a named error | A dimension finer than the metric's table is refused (error 010234); many-to-many is deduplicated, so its groups may add up to more than the total | `one_to_many` joins are aggregated at their own grain; otherwise nothing is refused: a many-to-many join takes the first match, and a wrong `rely` assertion "returns incorrect results" |
| Cycles | Detected and refused | Refused, as are self-references | A join tree by construction; a cycle of measure references is refused |
| Tables in several databases, one query | ✅ [federated](../guide/federation.md) across data sources: each source's part runs on its own engine, and OBSL combines the results, with no warehouse in the middle | ❌ one account | ✅ through [Lakehouse Federation](https://docs.databricks.com/aws/en/query-federation/): the `source` and a joined table can be foreign tables in PostgreSQL, MySQL, Oracle, SQL Server, Snowflake, BigQuery and other databases, read-only. Each database is a foreign catalog in Unity Catalog, and Databricks compute runs the query, pushing parts of it down to each database |
| Array columns | ✅ `nestedIn`: an array column declared once as a data object; OBSL writes each engine's unnest and deduplicates the parent's measures on its `primaryKey` | Not documented | Resolved by hand in the `source` SQL ([arrays and maps](https://docs.databricks.com/aws/en/uc-semantics/metric-views/basic-modeling#arrays-and-maps)): `explode()` makes each element a row, so a count counts elements, or `aggregate()`, `array_size()` and `reduce()` reduce the array to one value per row. To keep the parent's measures right, the exploded table is modelled as a `one_to_many` join. Fields, measures and joins read flat columns only |

---

## 3. Composing models

Snowflake added composable semantic views on 2026-12-11 *(Preview)*: one semantic view `IMPORTS` others. All three can now build a model on another one, but each composes something different. OBSL keeps tables and joins in one curated model: a child or fragment adds measures, metrics, rules and filters on top, never tables or joins, so whoever extends the model, an agent included, queries over the joins its owner curated. Snowflake combines several whole views, each possibly owned by another team, and a composed view can add tables and relationships of its own. Databricks builds one metric view on top of another.

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| How | `inherits` names a parent model; `extends` lists fragment files, merged in order ([composing models](../guide/model-format.md#composing-models-extends-and-inherits)) | `IMPORTS (sv_a, sv_b)` before the view's own `TABLES` *(Preview)* | A metric view as the `source` of another: `source.*` brings in its fields and measures (Databricks Runtime 18.2, YAML 1.1), `MEASURE(source.m)` uses one measure |
| Several models in one | One parent per model, by design: its tables and joins are the curated ones | ✅ several views imported into one. A view reached along two import paths is imported once; two imports that define one name differently (a table alias on two tables, a calculation with two SQL expressions) refuse the view | One `source`; separate metric views are combined in a query, by query-time joins *(Beta)* |
| Tables of its own | None, by design: a child or fragment declares no `dataObjects`, so it adds no tables and no joins | ✅ local `TABLES`, with relationships from them to the imported tables | Not documented |
| A subset | [Perspectives](../guide/model-format.md#perspectives) name subsets inside one model | `IMPORTS (sv DIMENSIONS (...) METRICS (...))` imports the items named, what they depend on, and the tables and joins between them; `*` and `table.*` import all | The fields and measures it names (`source.x`, `MEASURE(source.m)`), or `source.*` with `EXCEPT (...)` |
| Adding on top | ✅ dimensions, measures, metrics, rules and examples; a child's `filters` add to the parent's with AND, so it can narrow the model, never widen it. With `CURATED_EXTENSIONS_ENABLED`, a session adds measures and metrics to a curated model and queries them, and the curated model stays as it is | ✅ metrics on the imported tables (`orders.m_total * 2`) | ✅ measures over the source's (`MEASURE(source.total_revenue) / MEASURE(source.order_count)`) |
| Replacing an inherited item | ✅ by name, with a warning | No override documented; imported tables cannot be renamed, nor their join keys changed | Not documented; names are unique within a metric view |
| Chains | `extends` nests up to 5 deep; a parent model neither inherits nor extends | ✅ A imports B, which imports C | A metric view on a metric view; no depth limit documented |
| Cycles | Refused | Refused | Not documented for sources |
| When the parent changes | The child is merged and validated whole when it loads; a change to the parent reaches it when the child is loaded again | Resolved at query time: `*` picks up items added later, and an item removed from the source makes the composed view's queries fail (error 000904) | Wildcards expand when the view is created: recreate it (`CREATE OR REPLACE`, `ALTER`) to pick up new fields and measures |
| Privileges | The child is a model like any other: API keys, scopes and single sign-on apply to it | `REFERENCES` on each imported view to create one. Its tables are read with the source view owner's privileges, so the querying user needs none on them. A view with owner's rights cannot import one with caller's rights | Not documented for a metric view on a metric view |
| Where it is supported | Everywhere: the merged model is the model, on every surface and in the Ossie export | Not in Snowsight. Tableau and Ossie exports leave out what a view imports, and variables are not imported | Query-time joins cannot use a composed view whose source chain has a `one_to_many` join |

---

## 4. Dimensions and metadata

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Expressions | Computed columns with a [portable function catalog](../guide/functions.md), one meaning on every engine | Snowflake SQL, window functions included; `FACTS` for row-level values that are not grouping columns | Databricks SQL; a field may reference earlier fields; wildcards (`<join>.*`, `EXCEPT`) |
| Descriptions, synonyms, display format | `description`, `synonyms`, `owner`, `format` | `COMMENT`, `WITH SYNONYMS` | `comment`, `display_name`, `synonyms`, `format` (number, currency, percentage, byte, date) |
| Hiding items, subsets | [Perspectives](../guide/model-format.md#perspectives): named subsets with a description for agents, each a table on the BI surfaces | `PRIVATE` facts and metrics (not dimensions); a view importing some items of another *(Preview)* ([section 3](#3-composing-models)) | A metric view on another that names only some of its fields and measures ([section 3](#3-composing-models)) |
| Sample values | `POST /v1/values` searches a column's values (exact, prefix, contains, fuzzy) | `SAMPLE_VALUES`, `IS_ENUM`, a Cortex Search service per dimension | Not documented |
| Guidance for AI | Descriptions, perspectives, `examples` (named queries) | `AI_SQL_GENERATION`, `AI_QUESTION_CATEGORIZATION`, `AI_VERIFIED_QUERIES` | `comment`, `display_name`, `synonyms`, read by Genie and AI/BI dashboards |
| Named filters | Static model filters, applied to every query; `enforce: always` refuses a query they cannot reach | `LABELS = (FILTER)` on facts and dimensions | One `filter` on the whole view, applied to every query |
| Business rules | ✅ [`rules`](../guide/business-rules.md) compiled to the query that reports their findings | ❌ | ❌ |
| Links into an ontology | ✅ [`externalConceptMappings`](../guide/concept-mappings.md) with SKOS relations | Horizon Business Ontology can bind metrics *(Preview)* | Not documented |

---

## 5. Measures

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Aggregations | 23, written once and compiled per engine: `sum`, `count`, `count_distinct`, `avg`, `min`, `max`, `any_value`, `median`, `percentile_cont`, `percentile_disc`, `first`, `last`, `mode`, `listagg`, `stddev`, `stddev_pop`, `variance`, `var_pop`, `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept` | Any Snowflake aggregate function | Any Databricks SQL aggregate function |
| A row count per table | Synthesized for every table (`Orders Count`), no declaration | Declared | Declared |
| Metrics over metrics | `derived` metrics, nested at any depth | ✅ on the same table, and view-level derived metrics across tables | ✅ `MEASURE(other)` inside a measure |
| Ratio of two facts' measures | ✅ a derived metric | ✅ a view-level derived metric | Arithmetic over two `one_to_many` facts' aggregates; across metric views, query-time joins *(Beta)* |
| Filtered measures | ✅ `filters` on the measure | Through the expression (`SUM(CASE WHEN ...)`); no filter clause on a metric | ✅ `FILTER (WHERE ...)` in the definition, and `MEASURE(m) FILTER (WHERE ...)` in a query |
| Semi-additive (last balance per account, summed) | ✅ a `last` measure re-aggregated per account; `carryForward` fills periods without a row ([semi-additive measures](../guide/model-format.md#semi-additive-measures)) | ✅ `NON ADDITIVE BY (dimension)` | ✅ `semiadditive: first` or `last` on a window measure |
| Fixed grain, level of detail | ✅ `grain` override (`FIXED` or `RELATIVE`, `include` / `exclude` / `keepOnly`) and `filterContext` ([guide](../guide/grain-filter-context.md)) | `FIXED`, `INCLUDE`, `EXCLUDE DIMENSIONS` *(Preview, November 2026)*; not used by Cortex Analyst and Cortex Agents yet | ✅ `partition: {exclude: [...]}` for a coarser grain, `partition: {include: [...], outer_aggregate: ...}` for a finer one (GA September 2026), and a field `SUM(x) OVER (PARTITION BY d)` computed before the query's filters |
| Grand total in every row | ✅ `total: true` | A window metric | A window measure (`range: all`), or a SQL window in the measure (`SUM(SUM(x)) OVER ()`) |
| Empty result | `defaultValue` (a count is 0, never NULL) | Not documented | Not documented |

---

## 6. Metric types

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Running and rolling totals | `cumulative`: running, rolling over N periods or a `windowSpan` of time, grain-to-date, `partitionBy` | Window metrics: `SUM(m) OVER (... ORDER BY ... RANGE BETWEEN INTERVAL '6 days' PRECEDING AND CURRENT ROW)`; the query must return every dimension the window names | ✅ window measures (GA October 2026): `range: cumulative`, `trailing N day\|month\|year`, `leading`, `all`; year to date from two windows |
| Period over period | `period_over_period`: `ratio`, `difference`, `previousValue`, `percentChange` against a calendar period, on a date spine | A `LAG(m, n) OVER (...)` window metric, which compares rows, not calendar periods | ✅ `offset: -12 month` (or `-1` on an integer period) on a window measure |
| Rank, lag, lead, moving aggregates | `window`: `rank`, `dense_rank`, `row_number`, `ntile`, `lag`, `lead`, `first_value`, `last_value`, moving `sum` / `avg` / `min` / `max` / `count` over a row `frame` | Window metrics, with `PARTITION BY EXCLUDING` | SQL window functions inside a measure (since February 2026); `MEASURE()` itself cannot take `OVER` in a query |
| Aggregate, then aggregate again (average revenue per customer, by country) | `reaggregate`, with `having` on the first stage, `population: dimension` and `carryForward` | Nested aggregation over a coarser table (`AVG(SUM(...))`), and `INCLUDE DIMENSIONS` *(Preview)* | ✅ `partition: {include: [customer], outer_aggregate: AVG}` |

---

## 7. Time

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Grains | `timeGrain` on a dimension or in a query: year to second, plus fiscal grains | No grain keyword: a dimension per grain (`YEAR(o_orderdate)`), or `DATE_PART` in the query; `time_dimensions` in YAML only | No grain keyword: a `DATE_TRUNC` field per grain |
| Fiscal years | ✅ `fiscalYearStartMonth`, fiscal quarter and year, FY literals, fiscal year to date | ❌ (a range join to a fiscal calendar table *(Preview)*) | ❌ (an integer period index with unitless `offset` and `range`, from a calendar table) |
| Week start | `weekStart` | Not documented | Not documented |
| Time zones | `queryTimezone` converts in SQL; a source's session zone; `repeatedDSTHour` | Not documented (a description field only) | Not documented |
| Empty periods | ✅ `fill: true` returns every period in the range | Not documented | ❌ the docs advise densifying the source |
| Relative dates | Relative filters (`last 7 days`, `this month`, year to date), calendar-aligned, and period literals | Snowflake SQL in the `WHERE` clause | Databricks SQL in the `WHERE` clause |

---

## 8. Query surface

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Query form | A JSON `QueryObject` (dimensions, measures, `where`, `having`, `orderBy`, `limit`), or OBSQL: `SELECT "Region", "Revenue" FROM model` | `SELECT * FROM SEMANTIC_VIEW(sv DIMENSIONS ... METRICS ... WHERE ...)`, or since March 2026 standard SQL on the view: `SELECT dim, AGG(metric) FROM sv GROUP BY dim` | `SELECT field, MEASURE(m) FROM mv GROUP BY ALL` (`agg(m)` as a synonym); `SELECT *` is refused |
| `HAVING`, `ORDER BY`, `LIMIT` | ✅ including ordering by a measure the query does not select | ✅ in the standard SQL form; around `SEMANTIC_VIEW()` | ✅ (a measure in `GROUP BY` is refused) |
| Subtotals | ✅ `rollup` / `cube` (OBSQL `WITH ROLLUP` / `WITH CUBE`) | Through `GROUP BY` around `SEMANTIC_VIEW()` | Not documented |
| Joining the result with other tables | ❌ closed by design: raw SQL and writes are refused | ✅ `SEMANTIC_VIEW()` inside a join or CTE; not in the standard SQL form | Query-time joins *(Beta)*; otherwise aggregate in a CTE first |
| Parameters in the model | ❌ | `VARIABLES`, set per query | `parameters`, set per query as `mv(p => v)` (GA November 2026) |
| Row-level values without aggregation | Raw mode | `FACTS`, but not beside `METRICS` (and, since the 2026_07 behaviour change, not beside `DIMENSIONS`) | Not documented |

---

## 9. Who can query it

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| AI assistants | Any MCP client (first-party MCP server), and agents over REST | Cortex Analyst and Cortex Agents (Snowflake recommends Agents since August 2026) | Genie (up to 50 tables or metric views per Genie Agent), Genie Code, AI/BI dashboards |
| BI tools | Over Arrow Flight SQL and the PostgreSQL wire protocol: Tableau, Power BI, DBeaver, Superset, Metabase | Tableau through an exported data source (`SYSTEM$EXPORT_TDS_FROM_SEMANTIC_VIEW`, live connections only, *Preview*), without what a view imports; partners such as Sigma, Hex and ThoughtSpot | Power BI: published as a DirectQuery semantic model (GA December 2026; not for several facts). Tableau and Sigma: custom SQL with `MEASURE()`; a BI compatibility mode *(Beta)* rewrites `SUM` only. Excel and Google Sheets |
| Drivers | JDBC and ODBC through Flight SQL and PostgreSQL drivers; 9 Python DB-API drivers | Snowflake's JDBC, ODBC and SQL API (not the REST APIs) | Databricks JDBC and ODBC |
| Engines outside the vendor | Any of the 9 | ❌ executes in Snowflake only | ❌ executes on Databricks compute only |

---

## 10. Governance

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Who may query | API keys, OpenID Connect, BI tokens, with read and admin scopes | `SELECT` on the semantic view; with `EXECUTE AS CALLER` *(Preview)* the caller also needs it on the tables | Unity Catalog `SELECT` on the metric view; the sources are read with the owner's privileges |
| Row-level security, masking | The warehouse's own: with [single sign-on](../guide/warehouse-sso/index.md) OBSL queries Databricks, Snowflake and BigQuery as the signed-in user, so their policies apply per user; static filters with `enforce: always` | The base tables' row access and masking policies apply | The source tables' row filters and column masks apply to the querying user; ABAC policies cannot target the metric view, and these policies rule out materialization and sharing |
| Lineage | ✅ of every dimension, measure, metric, rule and query, down to the tables, over REST, the CLI and the UI | Object-level; no column lineage | ✅ Unity Catalog lineage (Catalog Explorer, system tables) |
| Tags, catalog | RDF graph of the model, SPARQL | `TAG` on the view and each item; `INFORMATION_SCHEMA` views (`SEMANTIC_VIEWS`, `SEMANTIC_METRICS`, ...) | Unity Catalog; certification (`certified` / `deprecated`) |
| Audit | `AUDIT_LOG` | Snowflake's own | Unity Catalog's audit log |

---

## 11. Interchange

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Read the definition back | The OBML YAML | `SYSTEM$READ_YAML_FROM_SEMANTIC_VIEW` | `DESCRIBE TABLE EXTENDED mv AS JSON` (`view_text`), `SHOW CREATE TABLE` |
| Apache Ossie (formerly OSI) | ✅ import and export, writing the current spec (`0.3.0.dev0`) and reading `0.1.1` too | Import (`SYSTEM$CREATE_SEMANTIC_VIEW_FROM_OSSIE_YAML`) and export (`SYSTEM$READ_OSSIE_YAML_FROM_SEMANTIC_VIEW`), spec `0.1.1` only *(Preview)*; ASOF and range joins, and what a view imports, are dropped on export | Not documented: `export_to_ossie` and `import_from_ossie` appear only on error-message pages (December 2026) |
| Other tools | Reads a Databricks metric view's measures in place (`aggregation: measure`) | dbt (`dbt_semantic_view` package, Snowflake Labs), Terraform | Genie Code imports Tableau and Power BI files |

---

## 12. Performance

| | OBSL | Snowflake Semantic Views | Databricks Metric Views |
|---|---|---|---|
| Pre-aggregation | ❌ | ✅ `ADD MATERIALIZATION` with `MAX_STALENESS`, GA November 2026; only `SUM`, `COUNT`, `MIN` and `MAX` re-aggregate from it, and window and level-of-detail metrics are not materialized | ✅ `materialization:` aggregated or unaggregated materialized views with a refresh policy and automatic query rewrite, GA July 2026; not with parameters, row filters or masks |
| Result cache | ✅ per query, with lifetimes from [freshness contracts](../guide/freshness-contracts.md) and invalidation by an ETL heartbeat | Not documented for semantic views | Not documented for metric views |

---

## 13. Where each is ahead

| | Ahead | Why |
|---|---|---|
| Governance in the warehouse | Snowflake, Databricks | Privileges, row-level policies, lineage and tags live in the warehouse's catalog with the tables. OBSL reaches the same policies by querying as the signed-in user ([warehouse single sign-on](../guide/warehouse-sso/index.md)), but its own model is not a catalog object |
| Pre-aggregation | Snowflake, Databricks | Materializations with automatic query rewrite, GA in 2026. OBSL caches results but does not build aggregate tables |
| AI assistants and BI publishing | Snowflake, Databricks | Cortex Agents and Genie read the objects natively; Databricks publishes a Power BI semantic model, Snowflake a Tableau data source |
| Engines and databases | OBSL | Ten engines from one model, and one query across several databases, each part run on its own engine. Each warehouse object runs only on its own warehouse's compute, which Databricks extends to other databases through Lakehouse Federation |
| Join topology | OBSL | Several roles of one table in one query, the join path chosen per query or per dimension, and measures of several facts grouped by any shared dimension. Snowflake pins a path per metric *(Preview)*; Databricks models one fact per metric view |
| Governed extension | OBSL | A curated model is extended only by measures, metrics, rules and filters that narrow it, never by tables or joins. An agent defines the measure a question needs (`CURATED_EXTENSIONS_ENABLED`) and queries it over the joins the model's owner curated, and the merged model is validated whole when it loads. A Snowflake composed view *(Preview)* can add tables and relationships and combine the views of several teams, and it resolves its imports at query time, so an item removed from a source fails the query |
| Correctness under joins | OBSL | Fan-out is detected when the query compiles: deduplicated or refused with a named error. Databricks takes the first match of a many-to-many join and trusts an unchecked `rely` assertion |
| Metric types | OBSL | Period over period on a calendar spine with four comparison modes, re-aggregation with `population: dimension` and `carryForward`, `rank` / `ntile` / moving aggregates declared once. Snowflake's `LAG` compares rows; Databricks has `offset` windows, close to OBSL here |
| Time | OBSL | Fiscal years, week start, query time zones and filled empty periods: neither warehouse object documents them |
| Portability | OBSL | 23 aggregations and a function catalog with one meaning on every engine; the warehouse objects take their engine's SQL as it is |
| Model knowledge | OBSL | Lineage per query, business rules, ontology links, an RDF / SPARQL view of the model, perspectives for agents |

---

## Using them together

OBSL is not an alternative to the warehouse objects so much as a layer that can sit beside them.

- **Same tables, more engines.** OBSL compiles to Snowflake and Databricks SQL, so a model can read the tables a semantic view or metric view reads, and add tables from other databases in the same query ([federation](../guide/federation.md)).
- **A Databricks metric view's measures, used in place.** Map the metric view as a data object and give a measure `aggregation: measure`: OBSL emits `MEASURE(...)` and Databricks evaluates it by the metric view's own definition, so the definition stays in Databricks ([engine-evaluated measures](../guide/model-format.md#engine-evaluated-measures)). Snowflake semantic views have no such route yet.
- **The warehouse's policies, per user.** With [warehouse single sign-on](../guide/warehouse-sso/index.md), OBSL queries Snowflake and Databricks as the signed-in user, so the row access policies, row filters and masks that protect the semantic objects protect OBSL's queries too.
- **Apache Ossie.** Snowflake imports and exports Ossie spec `0.1.1` only *(Preview)*, and OBSL writes the current spec (`0.3.0.dev0`), so an OBSL export does not load into Snowflake today. Databricks documents no Ossie functions yet.

## References

- Snowflake semantic views overview: https://docs.snowflake.com/en/user-guide/views-semantic/overview
- Snowflake composable semantic views (`IMPORTS`): https://docs.snowflake.com/en/user-guide/views-semantic/composable-semantic-views
- Snowflake `CREATE SEMANTIC VIEW`: https://docs.snowflake.com/en/sql-reference/sql/create-semantic-view
- Snowflake semantic view SQL (derived, window and level-of-detail metrics, `USING`): https://docs.snowflake.com/en/user-guide/views-semantic/sql
- Snowflake querying semantic views: https://docs.snowflake.com/en/user-guide/views-semantic/querying
- Snowflake validation rules: https://docs.snowflake.com/en/user-guide/views-semantic/validation-rules
- Snowflake semantic view materializations: https://docs.snowflake.com/en/user-guide/views-semantic/materializations
- Snowflake development best practices (BI tools, policies): https://docs.snowflake.com/en/user-guide/views-semantic/best-practices-dev
- Snowflake Ossie import: https://docs.snowflake.com/en/sql-reference/stored-procedures/system_create_semantic_view_from_ossie_yaml
- Snowflake Ossie export: https://docs.snowflake.com/en/sql-reference/functions/system_read_ossie_yaml_from_semantic_view
- Databricks metric views overview: https://docs.databricks.com/aws/en/uc-semantics/metric-views/
- Databricks metric view YAML reference: https://docs.databricks.com/aws/en/uc-semantics/metric-views/yaml-reference
- Databricks metric view joins: https://docs.databricks.com/aws/en/uc-semantics/metric-views/joins
- Databricks modeling (sources, arrays and maps): https://docs.databricks.com/aws/en/uc-semantics/metric-views/basic-modeling
- Databricks Lakehouse Federation: https://docs.databricks.com/aws/en/query-federation/
- Databricks window measures and advanced techniques (composability): https://docs.databricks.com/aws/en/uc-semantics/metric-views/advanced-techniques
- Databricks level of detail: https://docs.databricks.com/aws/en/uc-semantics/metric-views/level-of-detail
- Databricks materialization: https://docs.databricks.com/aws/en/uc-semantics/metric-views/materialization
- Databricks managing metric views (privileges, policies): https://docs.databricks.com/aws/en/uc-semantics/metric-views/manage
- Databricks metric views in BI tools: https://docs.databricks.com/aws/en/uc-semantics/metric-views/bi-tools
- Databricks `measure` function: https://docs.databricks.com/aws/en/sql/language-manual/functions/measure
- OBSL docs: [Model Format](../guide/model-format.md), [Grain and Filter Context](../guide/grain-filter-context.md), [Federated Queries](../guide/federation.md), [Warehouse Single Sign-On](../guide/warehouse-sso/index.md), [Business Rules](../guide/business-rules.md)
