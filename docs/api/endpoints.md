---
description: "Reference for every OrionBelt REST endpoint: sessions, model loading, query compilation and execution, validation, dialects and health, with the request and response shape of each."
---

# API Endpoints

Complete reference for all OrionBelt REST API endpoints.

## Health Check

### `GET /health`

Returns the service status and version.

**Response:**

```json
{
 "status": "ok",
 "version": "3.4.0"
}
```

---

## Sessions

### `POST /v1/sessions`

Create a new session. Each session has its own model store.

**Request (optional):**

```json
{
 "metadata": {
 "user": "alice",
 "purpose": "revenue analysis"
 },
 "perspective": "finance"
}
```

`perspective` (optional) is the session's [perspective](../guide/model-format.md#perspectives): every query and listing on a model of the session that declares it is in it, unless it names another. A model without it is read whole.

**Response (201):**

```json
{
 "session_id": "a1b2c3d4e5f6",
 "created_at": "2025-01-15T10:30:00Z",
 "last_accessed_at": "2025-01-15T10:30:00Z",
 "model_count": 0,
 "metadata": {
 "user": "alice",
 "purpose": "revenue analysis"
 }
}
```

### `GET /v1/sessions`

List all active sessions.

**Response (200):**

```json
{
 "sessions": [
 {
 "session_id": "a1b2c3d4e5f6",
 "created_at": "2025-01-15T10:30:00Z",
 "last_accessed_at": "2025-01-15T10:35:00Z",
 "model_count": 2,
 "metadata": {}
 }
 ]
}
```

### `GET /v1/sessions/{session_id}`

Get info for a specific session. Also refreshes the session's last-accessed time.

**Response (200):** Same as single session in list response.

**Error (404):** Session not found.

**Error (410):** Session expired. Answered once: the session is dropped then, and its ID gets 404 afterwards (see [Session-Based Workflow](overview.md#session-based-workflow)).

### `PATCH /v1/sessions/{session_id}`

Set or clear the session's perspective.

```json
{"perspective": "finance"}
```

`{"perspective": null}` clears it. **Response (200):** the session, with `perspective`.

**Error (422):** `UNKNOWN_PERSPECTIVE` when the session holds models and none of them declares that perspective. A session without models takes any name.

**Error (403):** `SHARED_SESSION` for a session the server shares with every caller: an admin-managed model's (`MODEL_FILES`) and `__default__`. Its perspective would scope everyone's queries. Name the perspective in each query, or create a session of your own with `perspective`.

### `DELETE /v1/sessions/{session_id}`

Close a session and release its resources.

**Response (204):** No content.

**Error (404):** Session not found.

**Error (403):** The session holds an admin-managed model (`MODEL_FILES`). Those sessions stay loaded until the server stops.

---

## Pre-loaded Models

Models the server loads at startup from `MODEL_FILES`. Each one lives in its own session, whose id is the model's name. Use that name as the `{session_id}` in the session paths below.

### `GET /v1/models`

List the pre-loaded models. The list is empty when `MODEL_FILES` is not set.

**Response (200):**

```json
{
  "models": [
    {"name": "sales", "description": "Sales analytics", "dimensions": 12, "measures": 8, "metrics": 3, "data_objects": 4},
    {"name": "returns", "description": null, "dimensions": 9, "measures": 5, "metrics": 0, "data_objects": 3}
  ],
  "count": 2
}
```

### `GET /v1/models/{name}`

One pre-loaded model: its summary, its `model_id`, and the YAML it was loaded from. The UI uses it to show a model in its read-only editor.

**Response (200):**

```json
{
  "name": "sales",
  "description": "Sales analytics",
  "dimensions": 12,
  "measures": 8,
  "metrics": 3,
  "data_objects": 4,
  "model_id": "5947b71571b8e1c2",
  "model_yaml": "version: 1.0\nname: sales\n..."
}
```

With these, `POST /v1/sessions/sales/query/sql` and `{"model_id": "5947b71571b8e1c2", ...}` compile a query against the model.

**Error (404):** No pre-loaded model has that name. A session you created yourself is never one.

---

## Session Models

### `POST /v1/sessions/{session_id}/models`

Load an OBML semantic model into a session. The model is parsed, validated, and stored.

!!! note "Admin-curated mode"
 Returns **403 Forbidden** when `MODEL_FILES` is configured. Address the preloaded model via its named protected session instead (`/v1/sessions/<model_name>/...`). With `CURATED_EXTENSIONS_ENABLED=true`, a fragment that adds measures and metrics to a curated model still loads ([adding measures and metrics](../guide/model-format.md#adding-measures-and-metrics-to-a-curated-model)).

**Request:**

```json
{
 "model_yaml": "version: 1.0\ndataObjects:\n Orders:\n code: ORDERS\n ...",
 "dedup": true
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `model_yaml` | string | — | OBML YAML (or use `model_json`). |
| `model_json` | object/string | — | OBML as JSON (or use `model_yaml`). |
| `extends` | array | — | Inline YAML fragments to merge; see [Composing Models](../guide/model-format.md#composing-models-extends-and-inherits) for how each key merges. |
| `inherits` | string | — | Parent model_id to inherit from, in the same session. With `MODEL_FILES` it must be a curated model: the copy a new session starts with. |
| `inherits_curated` | string | — | Name of a curated model (`GET /v1/models`) to inherit from, in place of `inherits`. Only with `MODEL_FILES` and `CURATED_EXTENSIONS_ENABLED=true`. |
| `dedup` | bool | `true` | When true, identical OBML content already loaded in this session reuses the existing `model_id`. Set `false` to force a fresh parse. |
| `datasource` | string | — | Name of a configured data source ([`GET /v1/datasources`](#get-v1datasources)) to run this model's queries on, replacing its `settings.defaultDataSource`. The same YAML loaded with another data source is another model, with its own `model_id` and cache entries. |

Where queries execute (`QUERY_EXECUTE=true` or Flight), a model that names a data source, in
`settings.defaultDataSource` or with `datasource`, must name a configured one of the model's
dialect, or the load fails with **422** and `DATA_SOURCE_UNAVAILABLE` at
`settings.defaultDataSource`.
`context.reason` says which case it is: `unknownSource` (with `suggestions` for a
misspelt name and the configured names in `context.dataSources`), `dialectMismatch`
(`context.sourceDialect` and `context.dialect`), `ambiguousSource`,
`invalidConfiguration` or `extensionOutdated`.

**Response (201):**

```json
{
 "model_id": "abcd1234",
 "data_objects": 2,
 "dimensions": 3,
 "measures": 2,
 "metrics": 1,
 "warnings": [],
 "model_load": "fresh",
 "health": {
 "status": "ok",
 "data_objects": 2,
 "joins": 1,
 "orphan_data_objects": [],
 "fan_trap_risks": [],
 "unreachable_dimensions": [],
 "warnings_count": 0
 }
}
```

`model_load` is `"fresh"` when the OBML was parsed and loaded normally, `"reused"` when an identical model was already present in the session (no parsing/validation work was done; the existing `model_id` is returned). Dedup applies only to plain `model_yaml` loads — supplying `extends` or `inherits` always loads fresh.

#### `health` block

Structural health of the model's join graph, computed during load (no extra round trip required). Always present on `fresh` loads and on `reused` dedup hits. Fields:

| Field | Type | Description |
|---|---|---|
| `status` | string | `ok` when nothing surfaced, `warnings` when one or more risks were detected. |
| `data_objects` | int | Count of dataObjects in the model. |
| `joins` | int | Count of (non-secondary) joins detected. |
| `orphan_data_objects` | array of strings | DataObjects with no incoming or outgoing joins. May be intentional in single-table models. |
| `fan_trap_risks` | array of objects | Pairs of facts that share a dimension via the same FK columns. Each entry has `tables` (qualified physical names), `reason`, and `suggested_pattern` (typically `"composite_fact_layer"`). |
| `unreachable_dimensions` | array of strings | Dimensions whose dataObject is not reachable from any fact via directed joins. |
| `warnings_count` | int | Total warnings across orphans, fan-traps, and unreachable dims. |

#### Structured `warnings`

Every `warnings` list in this API uses the same shape so agents can branch on stable codes without parsing message text:

```json
{
 "code": "FAN_TRAP_RISK",
 "severity": "warning",
 "message": "Measure 'Revenue' (SUM): cross-join through 'Movie Directors' …",
 "path": "select.measures[0]",
 "hint": "Add the junction-table dimension to the GROUP BY, …",
 "context": { "measure": "Revenue", "junction": "Movie Directors" }
}
```

Initial warning code taxonomy: `GRAIN_OVERRIDE_INCOMPATIBLE`, `FILTER_CONTEXT_OVERRIDE_INCOMPATIBLE`, `POP_CONSTRAINT_VIOLATED`, `CUMULATIVE_CONSTRAINT_VIOLATED`, `FAN_TRAP_RISK`, `ORPHAN_DATA_OBJECT`, `SHARED_TABLE_CONTRACT_DISAGREEMENT`, `LARGE_RESULT_SET`, `CACHE_TTL_FLOOR_HIT`, `INCOMPATIBLE_COMBINATION`, `SQL_VALIDATION`, `MERGE_WARNING`, `DECLARED_TYPE_NOT_APPLIED`, `STATIC_FILTER_NOT_APPLIED`, `FILTER_NOT_APPLIED`. Codes are extended over time, never repurposed.

**Error (403):** With `MODEL_FILES`, a load that is not a fragment adding measures and metrics to a curated model. `detail` has a `code` and a `message`: `CURATED_EXTENSIONS_DISABLED` (the message starts with "Single-model mode: model upload is disabled"), `CURATED_FRAGMENT_REQUIRED`, `CURATED_FRAGMENT_SHAPE`, `CURATED_FRAGMENT_KEYS`, `CURATED_NAME_TAKEN`, `CURATED_DATASOURCE`, `CURATED_BASE_REQUIRED` or `CURATED_SESSION`; see [adding measures and metrics](../guide/model-format.md#adding-measures-and-metrics-to-a-curated-model).

**Error (404):** With `inherits_curated`, no curated model of that name.

**Error (422):** Model has validation errors. `errors` and `warnings` have the shape of the validate endpoint's, each with its `path` in the model and, where they apply, a `hint`, `suggestions` (the names a misspelt reference probably meant) and `context`. `message` repeats them on one line for clients that only print it:

```json
{
 "detail": {
 "message": "Invalid OBML model: [UNKNOWN_DATA_OBJECT] Dimension 'Customer Country' references unknown data object 'Customer' (at dimensions.Customer Country) Did you mean 'Customers'?",
 "errors": [
 {
 "code": "UNKNOWN_DATA_OBJECT",
 "message": "Dimension 'Customer Country' references unknown data object 'Customer'",
 "path": "dimensions.Customer Country",
 "severity": "error",
 "suggestions": ["Customers"]
 }
 ],
 "warnings": []
 }
}
```

**Error (404):** Session not found.

### `GET /v1/sessions/{session_id}/models`

List all models loaded in a session.

**Response (200):**

```json
[
 {
 "model_id": "abcd1234",
 "data_objects": 2,
 "dimensions": 3,
 "measures": 2,
 "metrics": 1
 }
]
```

### `GET /v1/sessions/{session_id}/models/{model_id}`

Describe a model's contents — data objects (with fields and joins), dimensions, measures, and metrics.

**Response (200):**

```json
{
 "model_id": "abcd1234",
 "data_objects": [
 {
 "label": "Orders",
 "code": "WAREHOUSE.PUBLIC.ORDERS",
 "columns": ["Order ID", "Price", "Quantity"],
 "join_targets": ["Customers"]
 }
 ],
 "dimensions": [
 {
 "name": "Country",
 "result_type": "string",
 "data_object": "Customers",
 "column": "Country",
 "time_grain": null
 }
 ],
 "measures": [...],
 "metrics": [...]
}
```

**Error (404):** Model or session not found.

### `DELETE /v1/sessions/{session_id}/models/{model_id}`

Remove a model from a session.

!!! note "Admin-curated mode"
 A curated model, and the copy of it a new session starts with, cannot be removed. A model extended from one can.

**Response (204):** No content.

**Error (403):** A curated model (`MODEL_FILES`): `detail.code` is `CURATED_MODEL`, and the message starts with "Single-model mode: model removal is disabled".

**Error (404):** Model or session not found.

---

## Session Validation

### `POST /v1/sessions/{session_id}/validate`

Validate OBML YAML within a session context. Does not store the model.

**Request:**

```json
{
 "model_yaml": "version: 1.0\ndataObjects:\n ..."
}
```

**Response (200):**

```json
{
 "valid": true,
 "errors": [],
 "warnings": []
}
```

**Validation failure:**

```json
{
 "valid": false,
 "errors": [
 {
 "code": "UNKNOWN_DATA_OBJECT",
 "message": "Data object 'Unknown' not found",
 "path": "dimensions.Bad.dataObject"
 }
 ],
 "warnings": []
}
```

#### Checking the model against the datasource

Validation is offline by default: the model is checked against itself and the
OBML schema, and no connection is opened. That leaves one thing unchecked — the
physical binding. A data object's `database` / `schema` / `code`, and each
column's `code`, are opaque strings to the validator, so a model can be valid in
every structural sense and still name a table that was dropped or a column that
was renamed. The first thing to say so is the warehouse, at query time.

`?online=true` closes that gap:

| Query param | Default | Meaning |
|---|---|---|
| `online` | `false` | Probe the datasource for every data object's table, declared columns, computed columns and nested fields |
| `dialect` | the model's data source, then `DB_VENDOR` | Which configured datasource to probe |
| `sample` | none | Also read a sample of each data object's rows: a count such as `1000`, or a percent such as `1%`. Implies `online=true`. See [Reading a sample of the rows](#reading-a-sample-of-the-rows) |

`dialect` here selects a *connection to open*. A model that names a configured
data source (`settings.defaultDataSource`) is probed on that source, the one its
queries open; otherwise the probe falls back to `DB_VENDOR` rather than to the
model's `settings.defaultDialect` — a model declaring `defaultDialect: snowflake`
on a DuckDB deployment would otherwise be probed by opening a Snowflake
connection that does not exist.

Each data object costs one round trip: a `SELECT ... LIMIT 0` that reads every
column the way a compiled query reads it. That plans without scanning, and proves
the columns can be read through the same connection and the same SQL real
queries use, which also settles identifier case without OBSL having to know
which engines fold it.

- A plain column is read by its `code`, quoted as a query quotes it.
- A computed column is read as its `expression`, written for that database the
  way a query writes it. A function the database lacks, or a column the
  expression reads that is gone, fails here instead of in the first query.
- A field of a `nestedIn` data object is read from the parent's array column,
  unnested as a query unnests it, on the parent's data source. On Dremio, which
  cannot unnest in a FROM clause, queries read the object's `code` table, and so
  does the check.

Only when that statement fails do narrower ones run: the plain columns alone,
then `SELECT * ... LIMIT 0` to tell a missing table from a missing column, and
each computed column and nested field on its own, to name the one that failed.

Findings are errors like any other, so `valid` goes to `false`:

```json
{
 "valid": false,
 "errors": [
 {
 "code": "DATASOURCE_COLUMN_MISSING",
 "message": "Column 'order_id' does not exist on main.orders (data object 'Orders').",
 "path": "dataObjects.Orders.columns.Order ID.code",
 "hint": "Correct the column's 'code', or drop the column from the model."
 },
 {
 "code": "DATASOURCE_TYPE_MISMATCH",
 "message": "Column 'amount' on data object 'Orders' is declared 'float' but the datasource returns a string column.",
 "path": "dataObjects.Orders.columns.Amount.abstractType"
 }
 ],
 "warnings": []
}
```

| Code | Meaning |
|---|---|
| `DATASOURCE_TABLE_MISSING` | The table a data object maps to could not be read. Carries the driver's own error. |
| `DATASOURCE_COLUMN_MISSING` | A declared `code` names no column on an existing table, or no field of a nested array's elements. |
| `DATASOURCE_COLUMN_CASE` | The column exists under a different letter case, and this engine rejected the model's spelling. The hint carries the real one. |
| `DATASOURCE_TYPE_MISMATCH` | The column's type, or the type a computed column's expression returns, is not in the family its `abstractType` declares. |
| `DATASOURCE_EXPRESSION_FAILED` | The database could not evaluate a computed column's expression. Points at the `expression` and carries the driver's error. |
| `DATASOURCE_UNNEST_FAILED` | The parent's column a `nestedIn` data object names could not be unnested. Points at `nestedIn.column` and carries the driver's error. |
| `DATASOURCE_UNAVAILABLE` | The check could not run at all — no driver, no credentials, no connection. Reported once, not per data object. |
| `DATASOURCE_UNSUPPORTED_DIALECT` | `dialect` names an engine OBSL has no dialect for. |
| `DATASOURCE_PROBE_FAILED` | The table and columns are all there, or each part reads on its own, but the read was still refused (a column-level grant, most likely). Carries the driver's error. |

Since the flag is opt-in, it fails closed: asking for a check that cannot run
returns `DATASOURCE_UNAVAILABLE` and `valid: false` rather than a green light.

Two things are deliberately out of scope. Type comparison is by *family* —
number, datetime, string, boolean, binary — so a `float` backed by `DECIMAL(38,9)`
or a `timestamp` backed by `DATE` is not drift; only a `float` backed by text
is. A `boolean` that comes back as an integer 0/1 is not drift on MySQL,
which has no boolean type, or on ClickHouse, where a comparison returns
`UInt8`; on the other six it is. And a column that comes back null-typed,
which a zero-row fetch is exactly where you find, is skipped rather than
reported.

The check reports what the database says, so some mistakes cannot be seen:

| Not detected | Why | Example |
|---|---|---|
| A nested field the elements lack, on Snowflake and MySQL | Both read a field by its path in a JSON-like value, and a missing path reads as NULL, cast to the declared type | `code: Valu` instead of `Value` passes on Snowflake |
| An expression that only fails on the values it reads | Some databases check types while planning, others only when rows are read, and `LIMIT 0` reads none | `{Name} * 2` fails on ClickHouse; Dremio converts it and returns a number, reported as a type mismatch if declared `string` |
| The type of a computed column declared `date` | Queries cast it to a date, and so does the check | Any expression declared `date` |
| A computed column that reads another data object | The check reads one data object at a time, and a query joins the other one first | `{[Customers].[Name]}` on `Orders` |

The first two rows are what a sample can find.

#### Reading a sample of the rows

`sample` reads rows as well, for what only a value shows. It runs after the
check above, and only for a data object that passed it.

| `sample` | What is read |
|---|---|
| `1000` | The first 1000 rows the database returns |
| `1%` | About 1% of the rows, drawn row by row, at most 1000 of them |

A percent works on every database and on views. On BigQuery it reads blocks of
a table instead (`TABLESAMPLE SYSTEM`), because that is the only way to pay for
less than the whole table there: a `LIMIT` is billed for every row of the
columns it reads. A view on BigQuery is read row by row. A table smaller than a
block, on BigQuery, comes back whole, and the 1000-row cap still applies.

What the sample finds is a **warning**, not an error: the model stays valid,
and `obsl validate` exits `0`. A sample that finds nothing proves nothing about
the rows it did not read.

| Code | Meaning | Example |
|---|---|---|
| `DATASOURCE_SAMPLE_FAILED` | Reading the sample failed on a value. Points at the computed column's `expression` or the nested field's `code` that fails on its own, else at the data object. Carries the driver's error. | `{Name} * 2` on Snowflake: `Numeric value 'Acme' is not recognized` |
| `DATASOURCE_SAMPLE_ALL_NULL` | A nested field is NULL on every sampled element. On Snowflake and MySQL, that is what a field the elements lack reads as. | `code: Valu` instead of `Value` on Snowflake |

The same options are on `POST /v1/validate` (stateless) and on the CLI as
`obsl validate --online` and `--sample`.

---

## Session Query Compilation & Execution

### `POST /v1/sessions/{session_id}/query/sql`

Compile a semantic query against a model loaded in the session.

**Request:**

```json
{
 "model_id": "abcd1234",
 "query": {
 "select": {
 "dimensions": ["Customer Country"],
 "measures": ["Revenue"]
 },
 "where": [
 {
 "field": "Customer Segment",
 "op": "in",
 "value": ["SMB", "MidMarket"]
 }
 ],
 "orderBy": [
 { "field": "Revenue", "direction": "desc" }
 ],
 "limit": 1000
 },
 "dialect": "postgres"
}
```

**Response (200):**

```json
{
 "sql": "SELECT ...",
 "dialect": "postgres",
 "sql_valid": true,
 "explain": {
 "planner": "Star Schema",
 "planner_reason": "All measures come from a single fact table",
 "base_object": "Orders",
 "base_object_reason": "Orders has the most joins and contains all requested measures",
 "joins": [
 {
 "from_object": "Orders",
 "to_object": "Customers",
 "join_columns": ["CUSTOMER_ID"],
 "reason": "Required for dimension 'Customer Country'"
 }
 ],
 "where_filter_count": 1,
 "having_filter_count": 0,
 "has_totals": false,
 "cfl_legs": 0
 },
 "warnings": []
}
```

For a query reading data objects of several [data sources](../guide/federation.md),
`federation` lists the query each source runs, and `sql` is the DuckDB query
combining them (`dialect` is then `duckdb`):

```json
{
 "sql": "SELECT \"leg_1\".\"Region\" AS \"Region\", ... FROM \"leg_0\" AS \"leg_0\" LEFT JOIN \"leg_1\" ...",
 "dialect": "duckdb",
 "federation": {
 "legs": [
 {"name": "leg_0", "data_source": "shop", "dialect": "mysql", "sql": "SELECT ...", "data_objects": ["Orders"]},
 {"name": "leg_1", "data_source": "crm", "dialect": "postgres", "sql": "SELECT ...", "data_objects": ["Customers"]}
 ],
 "combine_dialect": "duckdb"
 }
}
```

**Error responses:**

| Status | Cause |
|--------|-------|
| 400 | Unsupported dialect |
| 404 | Model or session not found |
| 422 | Resolution error or fanout refusal |

A 422 lists every error with what it takes to repair the query, so an agent can compile first and correct on refusal rather than check up front. Each error carries a stable `code`, and where they apply a `hint`, `suggestions` (names the query probably meant, matched on names and synonyms) and structured `context`:

```json
{
 "detail": {
 "error": "Query resolution failed",
 "errors": [
 {
 "code": "UNKNOWN_MEASURE",
 "message": "Unknown measure 'Customer Country'",
 "path": "select.measures",
 "severity": "error",
 "hint": "'Customer Country' is a dimension: list it under select.dimensions.",
 "context": {"measure": "Customer Country"},
 "suggestions": []
 }
 ]
 }
}
```

A fanout refusal (`"error": "Query fanout detected"`) has the same `errors` list, beside its `message`. Its codes are `FANOUT` (the context names the measure, the join, and the selected dimensions that force it), `NESTED_FANOUT`, `GRAIN_DEDUP_UNSUPPORTED`, `ANCHOR_NOT_CONFORMABLE` and `ANCHORED_FILTER_NOT_SUPPORTED`.

### `POST /v1/sessions/{session_id}/query/plan`

Return the planner's understanding of a query without compiling SQL or executing. Cheap by default (no warehouse round trip) — agents use it as a "would this work?" probe in their planning loop.

**Request:**

```json
{
 "model_id": "abcd1234",
 "query": {
 "select": {
 "dimensions": ["Customer Country"],
 "measures": ["Revenue"]
 }
 },
 "dialect": "postgres",
 "include_database_explain": false
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `model_id` | string | — | Loaded model id. |
| `query` | object | — | QueryObject (same shape as `/query/sql`). |
| `dialect` | string | model/env default | SQL dialect. |
| `include_database_explain` | bool | `false` | When `true`, also runs `EXPLAIN <sql>` against the configured warehouse and includes the raw output. Costs one round trip; some warehouses bill compute for `EXPLAIN`. Not on SQL Server. |

**Response (200, OBSL-only plan):**

```json
{
 "status": "ok",
 "planner": "Star Schema",
 "planner_reason": "All requested objects are reachable from a single base via directed joins",
 "physical_tables": ["WAREHOUSE.PUBLIC.ORDERS", "WAREHOUSE.PUBLIC.CUSTOMERS"],
 "join_path": [
 {
 "from_object": "Orders",
 "to_object": "Customers",
 "cardinality": "many-to-one",
 "fk": "CUSTOMER_ID = CUSTOMER_ID"
 }
 ],
 "filters_applied": 0,
 "warnings": [],
 "would_compile": true,
 "compiled_sql_length_estimate": 312,
 "database_explain": null
}
```

**Response (200, with `include_database_explain: true`):**

Adds a `database_explain` block. The `explain_output` is opaque text in the dialect's native EXPLAIN format — OBSL does not normalize across dialects.

```json
{
 "...": "...",
 "database_explain": {
 "dialect": "postgres",
 "compiled_sql": "SELECT ...",
 "explain_output": "Hash Join (cost=128.50..1247.30 rows=1042 width=48) ...",
 "explain_format": "text"
 }
}
```

**Failure modes:**

- Resolution / fanout / unsupported-aggregation errors → `status: "error"`, `would_compile: false`, structured `warnings` with the failure cause.
- `include_database_explain: true` but the warehouse rejects `EXPLAIN` → OBSL plan still returned with a `DATABASE_EXPLAIN_FAILED` warning describing why; `database_explain` is `null`.

- `include_database_explain: true` on SQL Server → the same warning. SQL Server has no `EXPLAIN` statement, so OBSL sends it nothing.

**A query across data sources** has no single statement to explain. `database_explain` is `null` and `database_explain_legs` holds one block per leg, explained on its own data source, with `leg` and `data_source` set. The step combining the legs runs in OBSL's in-memory DuckDB over their results, so no warehouse has a plan for it. A leg whose `EXPLAIN` fails is a `DATABASE_EXPLAIN_FAILED` warning naming the leg and its source; the other legs are still returned. A query on such a model that reads one source is explained as usual, in that source's dialect.

The plan endpoint never executes the actual query, even with `include_database_explain: true`.

### `POST /v1/sessions/{session_id}/query/execute`

Compile **and execute** a semantic query against the configured database. Requires `FLIGHT_ENABLED=true` with `DB_VENDOR` and vendor credentials configured.

If the query has no explicit `limit`, a default of 10,000 rows is enforced.

**Request:**

```json
{
 "model_id": "abcd1234",
 "query": {
 "select": {
 "dimensions": ["Customer Country"],
 "measures": ["Revenue"]
 },
 "limit": 100
 },
 "dialect": "postgres"
}
```

**Response (200):**

```json
{
 "sql": "SELECT ...",
 "dialect": "postgres",
 "columns": [
 {"name": "Customer Country", "type": "string"},
 {"name": "Revenue", "type": "decimal(18, 2)", "format": "#,##0.00"}
 ],
 "rows": [
 ["US", 15230.50],
 ["UK", 9870.00]
 ],
 "row_count": 2,
 "execution_time_ms": 42.5,
 "resolved": {
 "fact_tables": ["Orders"],
 "dimensions": ["Customer Country"],
 "measures": ["Revenue"]
 },
 "sql_valid": true,
 "warnings": [],
 "explain": { "..." : "..." }
}
```

#### Column types follow the model, not the engine

A result is reconciled against the type the model declares before it is
returned, so a column's type is a property of the model rather than of
whichever engine is behind it. The same query answers the same way on every
surface - REST, pgwire and Flight - and on a cache hit as on a miss.

It matters where an engine cannot express a declared type at all:

| Engine | Driver returns | You receive |
|---|---|---|
| MySQL (no boolean type) | `int64` `1` | `true` — and `BOOL` on pgwire |
| Dremio | `date64[ms]` | `date32[day]` |

This is an allowlist of exactly those cases, not a general cast. A `resultType`
names a *family*, so an engine answering **more** precisely than the
declaration - a `decimal(38, 2)` behind a measure declared `float` - is left
alone rather than narrowed. See
[Arrow type fidelity](../reference/type-fidelity.md) for the per-engine
measurements.

**When it is refused.** A declared boolean holding something other than `0`,
`1` or `NULL` is not cast: Arrow maps every nonzero to `true`, and asserting
that a column holding `7` is `true` invents content the model never claimed.
The column keeps the engine's type, `columns[].type` **reports that type**
rather than the declared one, and the declaration comes back as a warning:

```json
{
 "code": "DECLARED_TYPE_NOT_APPLIED",
 "severity": "warning",
 "message": "Column 'Tier' was not reconciled to its declared type: declared boolean but the column holds values other than 0 and 1; left as int64",
 "context": { "column": "Tier", "reason": "declared boolean but the column holds values other than 0 and 1" }
}
```

So `columns[].type` always describes the cells beside it, and `warnings` tells
you where the model wanted otherwise.

**Query parameters** (apply to both the session and shortcut form):

| Param | Type | Default | Description |
|---|---|---|---|
| `format` | `json` \| `tsv` \| `arrow` | `json` | When `tsv`, returns `text/tab-separated-values`; cells with tab/newline/CR/double-quote are RFC 4180-quoted (implies `format_values=true`). When `arrow`, returns a length-prefixed result frame (`application/vnd.orionbelt.result+arrow`): `[u32 big-endian json_len][JSON envelope][gzip'd Arrow IPC data]`. The JSON envelope carries every field of the JSON response except `rows` (columns with their types and formats, row count, execution time, timezone, cache status with the `ttl_*` fields, and `federation`, where each leg of a federated query ran) and is assembled fresh per request; the Arrow sub-part carries the row data (its own gzip). Content negotiation via the `Accept` header is also supported. |
| `format_values` | bool | `false` | When `true`, numeric cells in the JSON response are rendered as locale-aware display strings using each column's `format` pattern (matches the Gradio UI). |
| `locale` | string | model `settings.defaultLocale`, then `DEFAULT_LOCALE` env | BCP-47 tag (e.g. `de`, `en-US`). Drives thousand/decimal separators. When omitted, falls back to the model's `settings.defaultLocale`, then the `DEFAULT_LOCALE` env. |
| `timezone` | string | the model's `queryTimezone`, else its `defaultTimezone`, else `UTC` | IANA zone (e.g. `Europe/Berlin`, any case) the query reads and reports the model's timestamps in, written into its SQL over the model's own zone; the result is labeled with it. Also on `query/sql`, `query/plan` and `query/semantic-ql/compile`, so the SQL shown is the SQL run. A value that names no IANA zone (`+02:00`, `CEST`) is a 400. See [Which time zone a timestamp is read in](../guide/functions.md#which-time-zone-a-timestamp-is-read-in). |

**Example (TSV with German locale):**

```bash
curl -X POST 'http://localhost:8080/v1/query/execute?format=tsv&locale=de' \
 -H 'Content-Type: application/json' \
 -d '{ "select": { "dimensions": ["Customer Country"], "measures": ["Revenue"] } }'
```

```
Customer Country	Revenue
US	15.230,50
UK	9.870,00
```

**Error responses:**

| Status | Cause |
|--------|-------|
| 400 | Unsupported dialect |
| 404 | Model or session not found |
| 422 | Resolution error |
| 502 | Database execution failed; for a federated query, the error names the failing leg's data source |
| 503 | Query execution not available (`FLIGHT_ENABLED` not set), or `FEDERATION_BUSY` |

A query reading data objects of several [data sources](../guide/federation.md#running-a-federated-query)
runs each source's leg on that source and combines the results in DuckDB. The
response then carries `federation`, the legs as `query/sql` shows them, and
`sql` is the combine query. The result is cached like any other (`cached`).

**Top-level shortcut:** `POST /v1/query/execute` — auto-resolves session/model, auto-detects dialect from `DB_VENDOR`.

---

## One-shot Batch

### `POST /v1/oneshot/batch`

Load (or reference) a model and run multiple independent queries against it in a single round trip. An agent can author just the OBML needed for its current questions and submit that model together with the queries. With the default `fail_fast: false`, queries run under a server-capped concurrency limit. See [Agent Workflows: Model the Questions](../guide/agent-workflows.md) for a complete example.

**Request:**

```json
{
 "session_id": null,
 "model_yaml": "version: 1.0\ndataObjects: ...",
 "model_id": null,
 "queries": [
 {
 "id": "revenue_by_country",
 "query": {
 "select": {"dimensions": ["Customer Country"], "measures": ["Total Revenue"]},
 "limit": 100
 }
 },
 {
 "id": "revenue_by_product",
 "query": {"select": {"dimensions": ["Product"], "measures": ["Total Revenue"]}},
 "execute": false
 }
 ],
 "dialect": "postgres",
 "execute": true,
 "max_parallelism": 4,
 "fail_fast": false,
 "persist_model": false,
 "dedup": true
}
```

| Field | Type | Default | Description |
|---|---|---|---|
| `session_id` | string | auto-create | Existing session, otherwise OBSL creates one. |
| `model_yaml` | string | — | OBML YAML. Mutually exclusive with `model_id`. |
| `model_id` | string | — | ID of an already-loaded model in the session. Mutually exclusive with `model_yaml`. |
| `inherits` | string | — | With `model_yaml`: a model of the session that `model_yaml` builds on, as in a session load. |
| `inherits_curated` | string | — | With `model_yaml`: a curated model by name that `model_yaml` adds measures and metrics to ([adding measures and metrics](../guide/model-format.md#adding-measures-and-metrics-to-a-curated-model)). |
| `queries` | array | required | List of queries (1..max_queries). |
| `queries[].id` | string | auto (`q0`,`q1`,...) | Optional caller ID. Must be unique within the batch when supplied. Omit to let the server assign positional IDs. |
| `queries[].execute` | bool | inherits batch | Per-query override for compile-only vs. execute. |
| `queries[].dialect` | string | inherits batch | Per-query dialect override. |
| `dialect` | string | model/env | Default dialect for the batch. |
| `execute` | bool | `false` | Default execute flag for the batch. |
| `max_parallelism` | int | server cap | Concurrency cap (silently lowered to the server max). |
| `fail_fast` | bool | `false` | Cancel remaining queries on first failure. |
| `persist_model` | bool | `false` | Keep the model loaded after the batch (only for `model_yaml` loads). |
| `dedup` | bool | `true` | Reuse an existing identical model loaded in this session. |

**Response (200):**

```json
{
 "session_id": "a1b2c3d4...",
 "model_id": "abcd1234",
 "model_persisted": false,
 "model_load": "fresh",
 "results": [
 {
 "id": "revenue_by_country",
 "status": "ok",
 "sql": "SELECT ...",
 "dialect": "postgres",
 "sql_valid": true,
 "executed": true,
 "columns": [{"name": "Customer Country", "type": "string"}],
 "rows": [["US", 15230.5]],
 "row_count": 42,
 "execution_time_ms": 38.2,
 "warnings": []
 },
 {
 "id": "revenue_by_product",
 "status": "ok",
 "sql": "SELECT ...",
 "dialect": "postgres",
 "sql_valid": true,
 "executed": false,
 "warnings": []
 }
 ],
 "batch_warnings": []
}
```

`model_load` is `"fresh"` (parsed and loaded), `"reused"` (matched dedup index), or `"referenced"` (caller supplied `model_id`).

A query across data sources runs as `query/execute` runs it, through the same result cache, and its result carries `federation`: each leg's data source, dialect and SQL, compiled only or executed. `dialect` is the one the query was compiled for: a query reading one source of a model read from several is written in that source's.

A freshly loaded model is removed after the batch unless `persist_model: true`.
Reused and referenced models remain loaded. The session itself remains until
explicitly closed or expired; retaining a model does not extend it beyond that
session's lifetime. In admin-curated mode, inline `model_yaml` uploads are rejected;
use the existing model's `session_id` and `model_id`.

Per-query `status` is `"ok"`, `"error"` (with an `error` envelope: `{code, message, path, hint, context, suggestions}` for the first error, and `errors` listing every one in the shape `query/sql` reports), or `"cancelled"` (only when `fail_fast: true` triggers and remaining queries are short-circuited).

**Error (422):** Validation failure (duplicate query IDs, both/neither of `model_yaml`/`model_id`, batch over `ONESHOT_BATCH_MAX_QUERIES`, or model load failure).

**Error (404):** Session or `model_id` not found.

**Error (410):** Session expired.

**Limits** (configurable, see `GET /v1/settings.oneshot_batch`):

| Setting | Default |
|---|---|
| `ONESHOT_BATCH_MAX_QUERIES` | 50 |
| `ONESHOT_BATCH_MAX_PARALLELISM` | 8 |
| `ONESHOT_BATCH_DEFAULT_TIMEOUT_MS` | 30000 (per-query) |
| `ONESHOT_BATCH_BATCH_TIMEOUT_MS` | 120000 (whole batch) |

---

## OSI ↔ OBML Conversion

Stateless endpoints for converting between [OSI (Open Semantic Interchange)](https://github.com/apache/ossie) and OBML formats. No session required.

### `POST /v1/convert/osi-to-obml`

Convert an OSI YAML model to OBML format. OBSL reads [Apache Ossie 0.3.0.dev0](https://github.com/apache/ossie/blob/main/core-spec/ossie-schema.json) and 0.2.0.dev0 documents; v0.1.x inputs still load via a legacy reader shim.

**Request:**

```json
{
 "input_yaml": "version: \"0.3.0.dev0\"\nname: my_model\ndatasets:\n ..."
}
```

**Response (200):**

```json
{
 "output_yaml": "version: 1.0\ndataObjects:\n ...",
 "warnings": [
 "Relationship 'sales_to_date': no type specified, defaulting to many-to-one."
 ],
 "validation": {
 "schema_valid": true,
 "semantic_valid": true,
 "schema_errors": [],
 "semantic_errors": [],
 "semantic_warnings": []
 },
 "input_validation": {
 "schema_valid": true,
 "semantic_valid": true,
 "schema_errors": [],
 "semantic_errors": [],
 "semantic_warnings": []
 }
}
```

the new `input_validation` field carries the result of running the **OSI input** against the vendored schema of the version it declares (0.2.0.dev0, or else 0.3.0.dev0; Draft 2020-12). Advisory by default: the endpoint still returns 200 with the converted output when input fails strict validation, because the legacy reader shim still produces correct OBML for v0.1.x documents. Inspect `input_validation.schema_errors` if you need a hard gate on the source format.

The `validation` field (unchanged from v2.5) reports the OBML **output**.

**Error (400):** Invalid YAML input.

**Error (422):** Conversion failed (e.g. unsupported OSI structure).

### `POST /v1/convert/obml-to-osi`

Convert an OBML YAML model to OSI format. OBSL emits Apache Ossie 0.3.0.dev0 (`version: "0.3.0.dev0"` at the top level, `primary_key` / `unique_keys` first-class, dialects per expression, vendor state in `nonportable_extensions`).

**Request:**

```json
{
 "input_yaml": "version: 1.0\ndataObjects:\n ...",
 "model_name": "my_model",
 "model_description": "Sales analytics model",
 "ai_instructions": ""
}
```

The `model_name`, `model_description`, and `ai_instructions` fields are optional (defaults: `"semantic_model"`, `""`, `""`).

**Response (200):** Same structure as `POST /v1/convert/osi-to-obml`. The `input_validation` field is always `null` here — input-side OBML validation isn't wired on this endpoint yet (output-side `validation` still runs against the OSI v0.2 schema).

**Error (400):** Invalid YAML input.

**Error (422):** Conversion failed.

---

## Model Discovery

These endpoints provide structured access to model metadata. All fields include an optional `owner` property when set in the OBML model.

`schema`, `dimensions`, `measures`, `metrics` (and one of each by name), `explain`, `find`, `composables`, `rules` and `examples` take `?perspective=<name>`: they then show only that [perspective's](../guide/model-format.md#perspectives) members, and `schema` no data objects. Without it, the session's perspective applies where the model declares it. A perspective the model does not declare is a 422 `UNKNOWN_PERSPECTIVE`; a member outside it, asked by name, is a 404.

### `GET /v1/sessions/{session_id}/models/{model_id}/perspectives`

The model's perspectives: each with its `name`, `description`, `dimensions`, `measures`, `metrics` and `rules`. `schema` lists them too, under `perspectives`, and names the one it shows in `perspective`.

### `GET /v1/sessions/{session_id}/models/{model_id}/schema`

Full model structure as JSON, including all data objects, dimensions, measures, and metrics.

**Response (200):**

```json
{
 "model_id": "abcd1234",
 "version": 1.0,
 "owner": "team-data",
 "data_objects": [
 {
 "name": "Orders",
 "code": "ORDERS",
 "database": "WAREHOUSE",
 "schema": "PUBLIC",
 "columns": [
 { "name": "Price", "code": "PRICE", "abstract_type": "float" }
 ],
 "join_targets": ["Customers"],
 "owner": "team-sales"
 }
 ],
 "dimensions": [
 { "name": "Country", "data_object": "Customers", "column": "Country", "result_type": "string" }
 ],
 "measures": [
 { "name": "Revenue", "aggregation": "sum", "result_type": "float", "columns": [...] }
 ],
 "metrics": [
 { "name": "Revenue per Order", "expression": "...", "component_measures": ["Revenue", "Order Count"] }
 ]
}
```

### `GET /v1/sessions/{session_id}/models/{model_id}/dimensions`

List all dimensions.

**Response (200):** Array of dimension objects.

### `GET /v1/sessions/{session_id}/models/{model_id}/dimensions/{name}`

Get a single dimension by name.

**Response (200):**

```json
{
 "name": "Country",
 "data_object": "Customers",
 "column": "Country",
 "result_type": "string",
 "time_grain": null,
 "via": null,
 "path_name": null,
 "owner": null
}
```

**Error (404):** Dimension not found.

### `GET /v1/sessions/{session_id}/models/{model_id}/measures`

List all measures.

**Response (200):** Array of measure objects.

### `GET /v1/sessions/{session_id}/models/{model_id}/measures/{name}`

Get a single measure by name.

**Response (200):**

```json
{
 "name": "Revenue",
 "aggregation": "sum",
 "result_type": "float",
 "columns": [
 { "data_object": "Orders", "column": "Price" }
 ],
 "expression": "{[Orders].[Price]} * {[Orders].[Quantity]}",
 "total": false,
 "owner": null
}
```

**Error (404):** Measure not found.

### `GET /v1/sessions/{session_id}/models/{model_id}/metrics`

List all metrics.

**Response (200):** Array of metric objects.

### `GET /v1/sessions/{session_id}/models/{model_id}/metrics/{name}`

Get a single metric by name. Returns the expression formula and its component measures.

**Error (404):** Metric not found.

### `GET /v1/sessions/{session_id}/models/{model_id}/explain/{name}`

Explain the lineage of a dimension, measure, or metric — traces back through the dependency chain to the underlying data objects and columns.

**Response (200):**

```json
{
 "name": "Revenue",
 "type": "measure",
 "lineage": [
 { "type": "data_object", "name": "Orders" },
 { "type": "column", "name": "Price", "detail": "referenced in expression" },
 { "type": "column", "name": "Quantity", "detail": "referenced in expression" }
 ]
}
```

**Error (404):** Name not found in model.

### `POST /v1/sessions/{session_id}/models/{model_id}/find`

Search across model artefacts by name or synonym. When the query produces zero exact and zero synonym matches, deterministic fuzzy fallback (Levenshtein + trigram-Jaccard) returns the closest near-miss candidates. Threshold is 0.5; up to 10 results are returned.

**Request:**

```json
{
 "query": "Revenue",
 "types": ["measure", "metric"]
}
```

The `types` filter is optional. Valid types: `dimension`, `measure`, `metric`, `data_object`.

**Response (200, exact / synonym hits):**

```json
{
 "query": "Revenue",
 "results": [
 { "name": "Revenue", "type": "measure", "match_field": "name", "score": 1.0 },
 { "name": "Revenue per Order", "type": "metric", "match_field": "name", "score": 1.0 }
 ],
 "exact_matches": [...],
 "synonym_matches": [],
 "fuzzy_matches": []
}
```

**Response (200, no exact/synonym hit — fuzzy fallback fires):**

```json
{
 "query": "Custmr Cuntry",
 "results": [],
 "exact_matches": [],
 "synonym_matches": [],
 "fuzzy_matches": [
 {
 "name": "Customer Country",
 "kind": "dimension",
 "score": 0.78,
 "reason": "trigram overlap"
 }
 ]
}
```

`fuzzy_matches` is empty when the query produced exact or synonym hits, and also when nothing scored above the 0.5 threshold (truly no match).

### `POST /v1/sessions/{session_id}/models/{model_id}/values`

List or search the values a dimension holds, so an agent can ground a filter value (`Germany`, `DE` or `GERMANY`?) against the data instead of guessing. Shortcut: `POST /v1/values` (single loaded model).

Each step is an ordinary dimension-only query, compiled and executed through the same cache-aware pipeline as `query/execute`, so the model's static filters (a tenant filter included) restrict the values, and repeated lookups are served from the result cache. Requires `QUERY_EXECUTE=true` (**503** otherwise).

**Request:**

```json
{
 "dimension": "Customer Country",
 "search": "germ",
 "where": [{"field": "Customer Segment", "op": "=", "value": "SMB"}],
 "limit": 20
}
```

`search`, `where` (ordinary query filters that narrow the values), `limit` (default 20) and `dialect` are optional.

**Response (200):**

```json
{
 "dimension": "Customer Country",
 "values": [
 { "value": "Germany", "match": "prefix", "score": null },
 { "value": "East Germany", "match": "contains", "score": null }
 ],
 "truncated": false,
 "minimum": null,
 "maximum": null,
 "sql": ["SELECT ... WHERE ... ILIKE '%germ%' ..."],
 "warnings": []
}
```

How values are found and ranked:

| Case | Result |
|---|---|
| No `search` | The values in order (`match: listed`), up to `limit`; `truncated` when there are more. NULL is a value too |
| `search` on a string dimension | Case-insensitive `ilike '%term%'` in the database, ranked `exact`, `prefix`, `contains`, then alphabetically |
| Fewer than `limit` found | Fuzzy pass over the whole domain (`match: fuzzy` with a `score`), so a misspelling such as `Germny` finds `Germany`; only when the dimension has at most `VALUE_SEARCH_FUZZY_DOMAIN_MAX` values, else a warning says it was skipped |
| Date, time or number dimension | `minimum` and `maximum` instead of values; a `search` is **400** `VALUE_SEARCH_NOT_SUPPORTED` |

**Errors:** **403** `VALUE_SEARCH_DISABLED` for a dimension declaring `valueSearch: false` (its values are never listed; queries may still filter on it). **400** `UNKNOWN_DIMENSION`, `INVALID_LIMIT` (outside 1 to `VALUE_SEARCH_MAX_LIMIT`). **503** when value search or query execution is disabled. **504** after `VALUE_SEARCH_TIMEOUT_MS`.

**Settings:**

| Setting | Default |
|---|---|
| `VALUE_SEARCH_ENABLED` | `true` |
| `VALUE_SEARCH_MAX_LIMIT` | 200 |
| `VALUE_SEARCH_FUZZY_DOMAIN_MAX` | 10000 |
| `VALUE_SEARCH_TIMEOUT_MS` | 30000 (whole search) |

### `GET /v1/sessions/{session_id}/models/{model_id}/join-graph`

Return the join graph as nodes and edges.

**Response (200):**

```json
{
 "nodes": ["Orders", "Customers", "Products"],
 "edges": [
 {
 "from_object": "Orders",
 "to_object": "Customers",
 "cardinality": "many-to-one",
 "secondary": false
 }
 ]
}
```

---

## External Concept Mappings

Links from model artefacts to concepts in external ontologies, authored in OBML as `ontology.prefixes` plus `externalConceptMappings` on the model, a data object, a dimension, a measure, a metric or a rule. Descriptive metadata only: nothing here changes SQL. The describe endpoints above (`schema`, `dimensions/{name}`, `measures/{name}`, `metrics/{name}`) carry each artefact's mappings under `external_concept_mappings`; these endpoints answer the cross-cutting questions.

### `GET /v1/sessions/{session_id}/models/{model_id}/concept-mappings`

Every mapping in the model, with the artefact it sits on and the concept expanded to an absolute IRI. Filters combine.

| Param | Description |
|-------|-------------|
| `concept` | A compact IRI using the model's prefixes (`corp:NetRevenue`) or a full IRI. Returns the artefacts mapped to that concept; the response echoes the expanded IRI in `concept`. An undeclared prefix or a malformed IRI is **422**. |
| `namespace` | A declared or built-in prefix name (`corp`) or an absolute namespace IRI the target must start with. Anything else is **422**. |
| `relation` | One of `exact`, `close`, `broader`, `narrower`, `related`. |
| `types` | Comma-separated subset of `model`, `dataObject`, `dimension`, `measure`, `metric`, `rule`. |

**Response (200):**

```json
{
 "mappings": [
 {
 "object": {"type": "measure", "name": "Revenue"},
 "concept": "corp:NetRevenue",
 "expanded_iri": "https://ontology.example.com/business/NetRevenue",
 "relation": "exact",
 "justification": "curated",
 "source": "enterprise-finance-ontology",
 "ontology_version": "2026.1",
 "confidence": 1.0,
 "comment": "Approved by Finance Data Governance"
 }
 ],
 "total": 1,
 "concept": "https://ontology.example.com/business/NetRevenue"
}
```

`relation` reads artefact first, in the SKOS direction: `broader` means the external concept is the broader one (the artefact is a narrower notion of it), `narrower` means the external concept is the narrower one.

### `GET /v1/sessions/{session_id}/models/{model_id}/concept-mappings/namespaces`

The external namespaces the model links into, most used first, plus the declared `ontology.prefixes`. A target is attributed to the longest declared or built-in prefix that covers it; a full-IRI mapping outside every prefix is grouped by the IRI up to its last `#` or `/` (`prefix` is then `null`).

**Response (200):**

```json
{
 "prefixes": {"corp": "https://ontology.example.com/business/"},
 "namespaces": [
 {"prefix": "corp", "namespace": "https://ontology.example.com/business/", "mapping_count": 5, "object_count": 4},
 {"prefix": null, "namespace": "https://schema.org/", "mapping_count": 1, "object_count": 1}
 ]
}
```

### `GET /v1/sessions/{session_id}/models/{model_id}/concept-mappings/unmapped`

Artefacts in the mappable scope that carry no mapping yet: the model itself, data objects, dimensions, declared measures, metrics and rules. Synthesized count measures cannot carry mappings and are not listed. `types` (comma-separated) narrows the report.

**Response (200):**

```json
{
 "objects": [
 {"type": "dataObject", "name": "Customers"},
 {"type": "measure", "name": "Order Total"}
 ],
 "total": 2,
 "types": ["model", "dataObject", "dimension", "measure", "metric", "rule"]
}
```

---

## Business Rules

Declarative rules from the OBML `rules` block (see the [Business Rules guide](../guide/business-rules.md)). A rule compiles to an ordinary query whose rows are its findings: members for `classification` and `eligibility`, violations for `validation` and `constraint`.

### `GET /v1/sessions/{session_id}/models/{model_id}/rules`

Every rule with its derived facts and whether it compiles, plus statistics. `?dialect=` overrides the dialect (defaults like `query/sql`: model default, then `DB_VENDOR`).

**Response (200):**

```json
{
 "dialect": "duckdb",
 "rules": [
 {
 "name": "High Return Rate",
 "type": "classification",
 "level": "aggregate",
 "findings": "matches",
 "severity": null,
 "grain": ["Product Category"],
 "description": "Product categories returning more than a tenth of what they sell",
 "owner": null,
 "dimensions": ["Product Category"],
 "measures": ["Return Rate"],
 "depends_on": [],
 "executable": true,
 "error": null
 }
 ],
 "statistics": {
 "total": 6,
 "by_type": {"classification": 3, "eligibility": 1, "validation": 2},
 "by_level": {"row": 1, "aggregate": 5},
 "by_severity": {"error": 1, "warning": 1},
 "executable": 6,
 "not_executable": 0
 }
}
```

### `GET /v1/sessions/{session_id}/models/{model_id}/rules/{name}`

One rule: everything the list carries plus `condition` (as authored), `synonyms`, `external_concept_mappings` and `query` (the QueryObject whose rows are the findings). **404** for an unknown rule.

### `POST /v1/sessions/{session_id}/models/{model_id}/rules/{name}/compile`

Compile one rule. Body: `{"dialect": "postgres"}`, optional.

**Response (200):**

```json
{
 "name": "High Return Rate",
 "level": "aggregate",
 "findings": "matches",
 "dialect": "postgres",
 "sql": "SELECT ... GROUP BY ... HAVING ...",
 "query": {"select": {"dimensions": ["Product Category"], "measures": ["Return Rate"]}, "having": [{"field": "Return Rate", "op": ">", "value": 0.1}]},
 "warnings": []
}
```

Compile failures are reported the way `query/sql` reports them: **422** with structured errors, **400** for an unsupported dialect.

### `POST /v1/sessions/{session_id}/models/{model_id}/rules/{name}/evaluate`

Run one rule and return its findings: members for `classification` / `eligibility`, violations for `validation` / `constraint`. Goes through the same cache-aware pipeline as `query/execute`; requires `QUERY_EXECUTE=true` (**503** otherwise). Body, all optional: `dialect`, `limit` (default: the API's query limit), `format_values`.

```json
{
 "name": "High Return Rate", "type": "classification", "level": "aggregate", "findings": "matches",
 "severity": null, "dialect": "duckdb", "sql": "SELECT ...",
 "columns": [{"name": "Product Category", "type": "string"}, {"name": "Return Rate", "type": "float"}],
 "rows": [["Toys", 0.125]], "row_count": 1, "limit": 100,
 "execution_time_ms": 12.4, "cached": false, "warnings": []
}
```

### `POST /v1/sessions/{session_id}/models/{model_id}/rules/evaluate`

Run every rule, or a filtered subset, into a report. A report, not one result: each rule is a row with its status and nothing is hidden. Requires `QUERY_EXECUTE=true` unless `dry_run`.

| Body field | Default | Description |
|------------|---------|-------------|
| `dialect` | model default | target dialect |
| `types`, `severities` | all | only rules of these types / severities |
| `executable_only` | `false` | skip rules whose query does not compile instead of failing them |
| `max_rules` | all | stop after this many |
| `limit` | 20 | sample findings per rule |
| `dry_run` | `false` | compile only; status `compiled` |
| `stop_on_first_failure` | `false` | |
| `include_sql`, `include_rows` | `false`, `true` | what each row carries |
| `format_values` | `false` | render numeric cells with their display format |

```json
{
 "model_id": "…", "dialect": "duckdb", "generated_at": "2026-09-13T15:04:05+00:00",
 "filters": {"limit": 20, "dry_run": false, "stop_on_first_failure": false, "executable_only": false, "format_values": false},
 "summary": {"total": 6, "executed": 6, "compiled": 0, "skipped": 0, "failed": 0, "with_findings": 4},
 "results": [
 {"name": "High Return Rate", "type": "classification", "level": "aggregate", "findings": "matches", "severity": null,
 "status": "executed", "finding_count": 2, "columns": ["Product Category", "Return Rate"], "rows": [["Toys", 0.125]],
 "sql": null, "error": null, "cached": false, "elapsed_ms": 12.4}
 ],
 "elapsed_ms": 80.3
}
```

Statuses: `executed`, `compiled` (dry run), `skipped` (`executable_only` and the query does not compile), `failed` (compile or execution error, with `error`).

### `POST /v1/sessions/{session_id}/models/{model_id}/rules/compile`

Compile every rule. A rule that fails is a row with `status: "failed"` and its `error`; the response is always **200**.

```json
{
 "dialect": "duckdb",
 "results": [{"name": "Electronics Sale", "status": "compiled", "level": "row", "findings": "matches", "sql": "SELECT ...", "error": null}],
 "compiled": 6,
 "failed": 0
}
```

---

## Model Examples

Canonical example queries authored alongside the model in OBML's optional `examples:` block. Surfaced through these endpoints so agents can discover what kinds of questions a model is designed to answer in one round trip.

See `docs/guide/model-format.md` for the OBML `examples:` syntax.

### `GET /v1/sessions/{session_id}/models/{model_id}/examples`

List every example summary in the loaded model.

**Query parameters (optional):**

| Param | Description |
|---|---|
| `intent` | Filter by intent tag (case-insensitive). Resolution: exact tag match → substring match → fuzzy match against the tag corpus. |

**Response (200):**

```json
{
 "examples": [
 {
 "name": "revenue_by_country",
 "description": "Total completed-order revenue, broken down by customer country.",
 "intent_tags": ["revenue", "geography"]
 }
 ],
 "suggestion": null
}
```

**Response (200, `?intent=` did not match anything):**

```json
{
 "examples": [],
 "suggestion": "no examples for 'foo'; available tags: revenue, orders, geography"
}
```

### `GET /v1/sessions/{session_id}/models/{model_id}/examples/{example_name}`

Return a single example by name, with the full query payload and a best-effort compiled SQL preview.

**Response (200):**

```json
{
 "name": "revenue_by_country",
 "description": "Total completed-order revenue, broken down by customer country.",
 "intent_tags": ["revenue", "geography"],
 "query": {
 "select": {
 "dimensions": ["Customer Country"],
 "measures": ["Total Revenue"]
 }
 },
 "compiled_sql_preview": "SELECT ..."
}
```

`compiled_sql_preview` is `null` when the example fails to compile against the current model (e.g. the model has drifted since the example was authored).

**Error (404):** Example name not found in model.

---

## Gap Log

Queries the model refused, so its author can see what people and agents asked for that it could not answer. See [Gap Log](../guide/gap-log.md).

### `GET /v1/sessions/{session_id}/models/{model_id}/gaps`

Your own refused queries against this model: counted by error code and name, and the latest ones. A signed-in user with `obsl:admin` sees every caller's (`"scope": "all"`).

**Query parameters (optional):**

| Param | Description |
|---|---|
| `code` | Only this error code, e.g. `UNKNOWN_MEASURE` |
| `since` | Only refusals from this time on (ISO 8601; UTC when it names no zone) |
| `limit` | How many recent refusals to list, 0 to 200 (default 20) |

**Response (200):**

```json
{
  "model_id": "3f9a1c0b7e2d4a58",
  "mode": "names",
  "scope": "own",
  "gaps": [
    {
      "code": "UNKNOWN_MEASURE",
      "subject": "Net Rev",
      "count": 40,
      "callers": 1,
      "first_seen": "2026-11-26T08:02:11Z",
      "last_seen": "2026-11-26T09:12:40Z",
      "suggestions": ["Net Revenue"]
    }
  ],
  "recent": [
    {
      "at": "2026-11-26T09:12:40Z",
      "surface": "rest",
      "code": "UNKNOWN_MEASURE",
      "subject": "Net Rev",
      "suggestions": ["Net Revenue"],
      "dimensions": ["Customer Country"],
      "measures": ["Net Rev"],
      "fields": [],
      "message": null,
      "filters": null
    }
  ]
}
```

`message` and `filters` are filled only with `GAP_LOG=full`. With `GAP_LOG=off`, `mode` is `off` and both lists are empty.

**Error (404):** Session or model not found.

---

## Lineage

What a dimension, measure, metric, rule or query is built from, followed down to the tables it reads. Names are looked up per artefact type, because a rule may share its name with a measure, so each type has its own route.

| Lineage of | Endpoint |
|---|---|
| Dimension | `GET /v1/sessions/{session_id}/models/{model_id}/dimensions/{name}/lineage` |
| Measure | `GET /v1/sessions/{session_id}/models/{model_id}/measures/{name}/lineage` |
| Metric | `GET /v1/sessions/{session_id}/models/{model_id}/metrics/{name}/lineage` |
| Rule | `GET /v1/sessions/{session_id}/models/{model_id}/rules/{name}/lineage` |
| Query | `POST /v1/sessions/{session_id}/query/lineage`, body like `query/sql` |

A query is compiled first, so its lineage includes the joins the planner chose, across every leg of a multi-fact query. Each data object names the data source its table is read from (`dataSource`, else `settings.defaultDataSource`), so the lineage of a query across data sources shows which table comes from where; the Mermaid label adds `source: <name>`, the Turtle `obsl:dataSource`. An unknown name is a `404`; a query that does not resolve is a `422`, as at `query/sql`.

What each artefact depends on:

| Artefact | Sources |
|---|---|
| Dimension | Its column; the `via` data object |
| Measure | Its columns or expression columns; filter columns (`filter`); `withinGroup` column (`order`); grain-override dimensions (`grain`); `anchor` data object; a synthesized count reads its data object's rows (`rows`) |
| Metric | The measures and metrics its expression names; for cumulative and window metrics the measure plus the time (`time`) and partition (`partition`) dimensions; for reaggregate metrics the measure plus its `per` dimensions (`per`) and the measures its `having` reads (`having`) |
| Rule | The fields its condition reads (`condition`), the rules it references (`rule`), its grain dimensions (`grain`) |
| Query | Its dimensions, measures and metrics; raw `select.fields` columns (`field`); `where`, `having` and `order` fields; an `exists` / `nonexists` subquery's data object and filter fields (labelled with the operator); the planner's joins between data objects (`join on ...`, drawn as the model declares it, with the join's `pathName` as `path_name`; a role-playing dimension's join is named by its declared objects, not its alias). Fields resolve as the compiler reads them: a raw field is always its column, and inside a subquery a column of the subquery's data object shadows a same-named dimension. A multi-fact query adds a `union` node: each leg's measures feed it (`leg <fact>`), and the metrics and the query read those measures through it, as the `UNION ALL` that combines the legs does |

A computed column depends on the columns its expression reads (`expression`).

**`format` query parameter:**

| Value | Response |
|---|---|
| `json` (default) | `root`, `nodes` (`id`, `kind`, `name`, `detail`, and for a data object `data_source`), `edges` (`source`, `target`, `label`, `path_name`) and `mermaid`. Node kinds: `data_object`, `column`, `dimension`, `measure`, `metric`, `rule`, `union`, `query` |
| `mermaid` | The Mermaid flowchart as `text/vnd.mermaid` |
| `turtle` | `text/turtle` over the same IRIs as the model's [OBSL graph](#obsl-graph-sparql), so the two merge; each edge is `target prov:wasDerivedFrom source` (W3C PROV), and a query is derived from the IRI of each declared join it used, secondary joins included, and a query or union is a `prov:Entity`; a query is derived from the joins it used |

```bash
curl "http://127.0.0.1:8000/v1/metrics/Gross%20Margin/lineage?format=mermaid"
curl -X POST "http://127.0.0.1:8000/v1/query/lineage?format=turtle" \
  -H "Content-Type: application/json" \
  -d '{"select": {"dimensions": ["Country Name"], "measures": ["Total Sales"]}}'
```

## OBSL Graph & SPARQL

### `GET /v1/sessions/{session_id}/models/{model_id}/graph`

Return the OBSL-Core RDF graph as Turtle. The graph is generated at model load time.

**Response (200):** `text/turtle`

```turtle
@prefix obsl: <https://ralforion.com/ns/obsl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<https://ralforion.com/ns/model/abc123> a obsl:SemanticModel ;
 obsl:hasDataObject <.../data-object/orders> ;
 obsl:hasMeasure <.../measure/revenue> .
```

**Error (404):** Session or model not found.

### `POST /v1/sessions/{session_id}/models/{model_id}/sparql`

Execute a read-only SPARQL query against the model's OBSL graph.

**Request:**

```json
{
 "query": "PREFIX obsl: <https://ralforion.com/ns/obsl#> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?m a obsl:Measure ; rdfs:label ?label . }"
}
```

Only `SELECT` and `ASK` queries are allowed. The `query` field has a maximum length of 100,000 characters.

**Response (200):**

```json
{
 "type": "select",
 "variables": ["label"],
 "results": [
 {"label": "Revenue"},
 {"label": "Order Count"}
 ],
 "boolean": null,
 "warnings": []
}
```

For `ASK` queries:

```json
{
 "type": "ask",
 "variables": [],
 "results": [],
 "boolean": true,
 "warnings": []
}
```

`warnings` lists non-fatal findings. Today that is a variable that is ordered by or projected but never bound in a triple pattern, `BIND` or `VALUES`: valid SPARQL (an unbound variable compares equal everywhere, so it orders nothing and its column is empty) and nearly always a typo, e.g. `"ORDER BY ?lable: the variable is never bound, so it orders nothing"`.

**Error (400):** Update query rejected or invalid SPARQL syntax.

**Error (404):** Session or model not found.

---

## Result cache

See `docs/guide/result-cache.md` for the full design and operational notes. Cache is **off by default** (`CACHE_BACKEND=noop`). Enable with `CACHE_BACKEND=file` and a writable `CACHE_DIR`.

### `GET /v1/cache/stats`

Always responds — when `CACHE_BACKEND=noop` the response shows `backend: "noop"` with zero counters.

**Response (200):**

```json
{
 "backend": "file",
 "entry_count": 1247,
 "total_size_bytes": 234567890,
 "max_size_bytes": 5368709120,
 "hit_count_total": 9821,
 "miss_count_total": 4203,
 "hit_rate": 0.700,
 "oldest_entry": "2026-04-15T12:30:00Z",
 "next_sweep_at": "2026-04-15T12:45:00Z",
 "tracked_physical_tables": 8,
 "heartbeat_invalidations_total": 142
}
```

### `POST /v1/cache/sweep`

Triggers a single TTL + capacity eviction pass on demand — equivalent to one tick of the periodic sweeper. Safe to call at any time. With `CACHE_BACKEND=noop` returns zero counts.

**Response (200):**

```json
{
 "backend": "file",
 "ttl_evicted": 17,
 "capacity_evicted": 0
}
```

### `POST /v1/cache/clear`

Drops every cache entry regardless of TTL or freshness contract. Useful for manual resets and debugging. Counters (`hit_count_total`, `miss_count_total`, `heartbeat_invalidations_total`) are preserved as historical telemetry. With `CACHE_BACKEND=noop` returns zero.

**Response (200):**

```json
{
 "backend": "file",
 "entries_cleared": 1247
}
```

## Compilation cache

A separate, in-memory cache of **compiled SQL** (not rows): the SQL, warnings, validation status, explain plan and physical-table dependencies of a query, keyed by the loaded model, the dialect and the full query. A repeated query skips the compiler on every surface (REST, pgwire, Flight); result-cache freshness is still decided on every execution. It is **on by default** with `COMPILE_CACHE_MAX_ENTRIES=2048` (about 7.5 MB on the TPC-DS example); `0` disables it. `COMPILE_CACHE_MAX_BYTES` (default 64 MB) caps its estimated memory and `COMPILE_CACHE_MAX_ENTRY_BYTES` (default 1 MB) skips larger entries. Entries of a model go when the last session holding it releases it.

### `GET /v1/cache/compilation`

Always responds; `enabled` is `false` when `COMPILE_CACHE_MAX_ENTRIES=0`.

**Response (200):**

```json
{
 "enabled": true,
 "entries": 312,
 "bytes": 1843200,
 "max_entries": 2048,
 "max_bytes": 67108864,
 "hits": 9120,
 "misses": 312,
 "bypasses": 0,
 "evictions": 0
}
```

`bypasses` counts queries whose filter values have no exact typed key; they are compiled every time.

### `POST /v1/cache/compilation/clear`

Drops every compiled query. The result cache is not touched, and the counters are kept.

**Response (200):**

```json
{
 "entries_cleared": 312
}
```

### `POST /v1/heartbeat`

ETL pings this endpoint after refreshing a physical table. The cache invalidates every entry whose dependency set includes that table — across every dataObject and every session.

Authentication: `Authorization: Bearer <HEARTBEAT_AUTH_TOKEN>`. When the env var is unset, the route returns 404.

**Request:**

```json
{
 "database": "WAREHOUSE",
 "schema": "PUBLIC",
 "table": "ORDERS",
 "timestamp": "2026-04-29T14:32:15Z"
}
```

`timestamp` is optional; defaults to server `now()`. Future timestamps are clamped to `now()`.

**Response (200):**

```json
{
 "table_ref": "WAREHOUSE.PUBLIC.ORDERS",
 "recorded_at": "2026-04-29T14:32:15Z",
 "invalidated_cache_entries": 47,
 "affected_data_objects": ["Orders", "OrderReturns", "OrdersPivoted"]
}
```

`affected_data_objects` lists every OBML name tied to this physical table at the moment of the heartbeat — useful for verifying your model maps the way you expect.

| Status | Cause |
|--------|-------|
| 401 | Missing or invalid bearer token |
| 404 | Heartbeat endpoint disabled (no `HEARTBEAT_AUTH_TOKEN` configured) |
| 422 | Invalid timestamp format |

### Per-query response fields

Every `query/execute` JSON response gains a cache observability block:

| Field | Description |
|---|---|
| `cached` | Whether this result came from the cache. |
| `cached_at` | ISO 8601 timestamp the cached result was first computed (null when fresh). |
| `ttl_seconds` | Effective TTL applied to this entry. |
| `ttl_source` | `freshness_derived`, `caller_capped`, `user_login_capped`, `default_unknown`, `no_cache:<reason>`. |
| `ttl_limiting_table` | Physical table whose contract drove the effective TTL. |
| `physical_tables` | Deduplicated `database.schema.code` strings the query touched. |

`physical_tables` is also surfaced on `query/sql` responses for clients that want to inspect plan reach without executing.

**`execution_time_ms` on cache hits:** when `cached: true`, this field reports the wall-clock time spent reading and decoding the cached entry — *not* the original database run time. The cache keeps only the rows, so the original database run time is not kept. Combine with the `cached` flag to distinguish "fresh from warehouse" vs "served from cache" durations.

---

## Top-level Shortcuts

These endpoints auto-resolve the session and model when only one exists. They mirror the session-scoped model discovery endpoints without requiring session/model IDs.

Returns **404** if no sessions exist, **409 Conflict** if multiple sessions or models exist.

| Shortcut | Equivalent |
|----------|------------|
| `GET /v1/schema` | `GET /v1/sessions/{id}/models/{mid}/schema` |
| `GET /v1/dimensions` | `GET /v1/sessions/{id}/models/{mid}/dimensions` |
| `GET /v1/dimensions/{name}` | `GET /v1/sessions/{id}/models/{mid}/dimensions/{name}` |
| `GET /v1/measures` | `GET /v1/sessions/{id}/models/{mid}/measures` |
| `GET /v1/measures/{name}` | `GET /v1/sessions/{id}/models/{mid}/measures/{name}` |
| `GET /v1/metrics` | `GET /v1/sessions/{id}/models/{mid}/metrics` |
| `GET /v1/metrics/{name}` | `GET /v1/sessions/{id}/models/{mid}/metrics/{name}` |
| `GET /v1/explain/{name}` | `GET /v1/sessions/{id}/models/{mid}/explain/{name}` |
| `POST /v1/find` | `POST /v1/sessions/{id}/models/{mid}/find` |
| `POST /v1/values` | `POST /v1/sessions/{id}/models/{mid}/values` |
| `GET /v1/join-graph` | `GET /v1/sessions/{id}/models/{mid}/join-graph` |
| `GET /v1/concept-mappings` | `GET /v1/sessions/{id}/models/{mid}/concept-mappings` |
| `GET /v1/concept-mappings/namespaces` | `GET /v1/sessions/{id}/models/{mid}/concept-mappings/namespaces` |
| `GET /v1/concept-mappings/unmapped` | `GET /v1/sessions/{id}/models/{mid}/concept-mappings/unmapped` |
| `GET /v1/rules` | `GET /v1/sessions/{id}/models/{mid}/rules` |
| `GET /v1/rules/{name}` | `GET /v1/sessions/{id}/models/{mid}/rules/{name}` |
| `POST /v1/rules/{name}/compile` | `POST /v1/sessions/{id}/models/{mid}/rules/{name}/compile` |
| `POST /v1/rules/compile` | `POST /v1/sessions/{id}/models/{mid}/rules/compile` |
| `POST /v1/rules/{name}/evaluate` | `POST /v1/sessions/{id}/models/{mid}/rules/{name}/evaluate` |
| `GET /v1/{dimensions,measures,metrics,rules}/{name}/lineage` | `GET /v1/sessions/{id}/models/{mid}/{type}/{name}/lineage` |
| `POST /v1/query/lineage` | `POST /v1/sessions/{id}/query/lineage` |
| `POST /v1/rules/evaluate` | `POST /v1/sessions/{id}/models/{mid}/rules/evaluate` |
| `GET /v1/graph` | `GET /v1/sessions/{id}/models/{mid}/graph` |
| `POST /v1/sparql` | `POST /v1/sessions/{id}/models/{mid}/sparql` |
| `GET /v1/gaps` | `GET /v1/sessions/{id}/models/{mid}/gaps` (lists nothing with `AUTH_MODE=none`, which knows a caller only by the session it names) |
| `POST /v1/query/sql` | `POST /v1/sessions/{id}/query/sql` (auto-resolves model_id) |

---

## Settings

### `GET /v1/settings`

Return public configuration for API clients (UI, MCP, etc.).

**Query parameters (optional)** — both default to `null`:

| Param | Description |
|-------|-------------|
| `session_id` | Scope `model_settings`, `timezone`, and `dialect.model` to this session. If the session holds exactly one model, that model is used; otherwise the model-specific blocks are omitted (request `model_id` to disambiguate). |
| `model_id` | Pin to a specific model in `session_id`. Returns 400 without `session_id`, 404 if the session or model is unknown. |

**Resolution rules without query parameters:**

- single-model mode → uses the preloaded model
- multi-model mode → uses the unique model across all sessions if exactly one is loaded; otherwise the model-specific blocks are omitted

**Response (200) — multi-model mode:**

```json
{
 "version": "3.4.0",
 "api_version": "v1",
 "single_model_mode": false,
 "session_ttl_seconds": 1800,
 "session_max_age_seconds": 86400,
 "max_sessions": 500,
 "max_models_per_session": 10,
 "query_execute": false,
 "dialect": {
 "env": "duckdb",
 "effective": "duckdb"
 }
}
```

**Response (200) — admin-curated mode (`MODEL_FILES` is configured):**

```json
{
 "version": "3.4.0",
 "api_version": "v1",
 "single_model_mode": true,
 "model_yaml": null,
 "session_ttl_seconds": 1800,
 "session_max_age_seconds": 86400,
 "max_sessions": 500,
 "max_models_per_session": 10,
 "query_execute": true,
 "model_settings": {
 "defaultTimezone": "Europe/Berlin",
 "defaultDialect": "snowflake",
 "overrideDatabaseTimezone": false,
 "defaultNumericDataType": "decimal(38, 4)"
 },
 "timezone": {
 "model": "Europe/Berlin",
 "host": "Europe/Berlin",
 "database": null,
 "effective": "Europe/Berlin",
 "override_database_timezone": false,
 "now": "2026-04-29T15:30:00+02:00",
 "utc": "2026-04-29T13:30:00Z"
 },
 "dialect": {
 "model": "snowflake",
 "env": "duckdb",
 "effective": "snowflake"
 }
}
```

| Field | Type | Description |
|-------|------|-------------|
| `version` | string | OrionBelt Semantic Layer release version |
| `api_version` | string | REST API version prefix (`v1`) |
| `single_model_mode` | bool | Whether model upload/removal is disabled |
| `model_yaml` | string \| null | Pre-loaded OBML YAML (single-model mode only) |
| `session_ttl_seconds` | int | Session inactivity timeout |
| `session_max_age_seconds` | int | Absolute max session lifetime |
| `max_sessions` | int | Global concurrent session cap |
| `max_models_per_session` | int | Maximum models per session |
| `query_execute` | bool | Whether `POST /query/execute` is available |
| `model_extensions` | string | What a client may load on top of a model: `full` (no `MODEL_FILES`), `measures_metrics` (`CURATED_EXTENSIONS_ENABLED=true`) or `none` ([adding measures and metrics](../guide/model-format.md#adding-measures-and-metrics-to-a-curated-model)) |
| `flight` | object \| null | Arrow Flight SQL info (when Flight is enabled) |
| `model_settings` | object \| null | Loaded model's `settings:` block (single-model mode) |
| `timezone` | object \| null | Timezone resolution chain (single-model mode) |
| `dialect` | object | SQL dialect resolution chain (always present) |

**`model_settings`** mirrors the OBML `settings:` block in camelCase — `defaultNumericDataType`, `defaultTimezone`, `overrideDatabaseTimezone`, `defaultDialect`, `defaultDataSource`, `defaultLocale`, `queryTimezone`, `weekStart`, `fiscalYearStartMonth`, `expressionMode`. It reports the settings **in force**, not the keys the YAML wrote: a setting with a default (`overrideDatabaseTimezone`, `weekStart`, `fiscalYearStartMonth`, `expressionMode`) reports that default whether the model stated it or not, because a client asking which calendar or expression mode applies wants the answer, and an absent key cannot distinguish "unset" from "unsupported by this server". Settings with no default (`defaultTimezone`, `defaultDialect`, `defaultDataSource`, `defaultLocale`, `defaultNumericDataType`, `queryTimezone`) are absent when unset. A test asserts this mirror carries every field `ModelSettings` declares, with the same defaults, so a setting cannot be added to the model and go missing or disagree here.

**`timezone`** is the chain `db_executor.resolve_timezone()` walks at execute time. Always present so clients can show the wall clock even without a loaded model:

- `override_database_timezone: true` → `model` wins, falling back to `host` then `UTC`.
- otherwise → cached `database` session timezone wins (when known), then `model`, then `host`, then `UTC`.

The endpoint never probes the database — `database` is `null` until a query has run for that dialect. `effective` is the timezone that will be applied right now. `now` is the current wall-clock time in the effective TZ (ISO 8601 with offset suffix); `utc` is the same instant in UTC.

**`dialect`** mirrors how the planner resolves the dialect when the request body omits `dialect`: `model.defaultDialect` → `DB_VENDOR` env → `postgres`. `effective` is what would be used for a dialect-less request.

---

## Data Sources

### `GET /v1/datasources`

List the data sources a model can run on: the named sources of `OBSL_DATABASES` in their
declared order, then each dialect configured without a name. A model picks one with
`settings.defaultDataSource`; one that names none runs on the sole data source of its
dialect, and fails to execute when several are configured.

Each entry shows the name, dialect, description and `target`, the database, catalog, schema or
project it reads. Never a host, user, password or token: what may be shown is listed per
dialect, so a credential variable added later cannot appear here. A DuckDB source shows no
target, as a MotherDuck database string can carry its token.

**Response (200):**

```json
{
  "datasources": [
    {
      "name": "shop-eu",
      "dialect": "mysql",
      "description": "EU web shop",
      "target": {"database": "shop_eu"}
    },
    {
      "name": "postgres",
      "dialect": "postgres",
      "description": null,
      "target": {"dbname": "analytics", "schema": "public"}
    }
  ]
}
```

**503** when the data sources in the environment are not usable as written (a name declared
twice, or a missing or unknown `DB_<NAME>_TYPE`); the detail says which.

### `GET /v1/datasources/{name}/schemas`

List the schemas of a data source, read from its catalog, without the engine's own
(`information_schema`, `pg_catalog`, `system`, ...). A schema is a database on MySQL and
ClickHouse and a dataset on BigQuery. `{name}` is matched as in `settings.defaultDataSource`:
case, spaces, dashes and underscores are ignored.

```json
{"datasource": "shop-eu", "dialect": "mysql", "schemas": ["shop_eu", "staging"]}
```

### `GET /v1/datasources/{name}/schemas/{schema}/tables`

Describe the tables of a schema: each table's columns (engine type, position from 1,
nullability, comment), its primary key and foreign keys, as the catalog declares them. The
schema is read in one query per kind of fact, not one per table.

| Query parameter | Default | Description |
|---|---|---|
| `table` | all | Only these tables; repeat for several (`?table=orders&table=customers`). |
| `views` | `true` | List views and materialized views. |
| `view_definitions` | `false` | Include each view's SQL in `viewDefinition`. |

```json
{
  "datasource": "shop-eu",
  "dialect": "postgres",
  "schema": "sales",
  "tables": [
    {
      "name": "customer",
      "kind": "table",
      "comment": null,
      "columns": [
        {"name": "id", "dataType": "integer", "ordinal": 1, "nullable": false,
         "comment": null, "primaryKey": true},
        {"name": "region_id", "dataType": "integer", "ordinal": 2, "nullable": true,
         "comment": null, "primaryKey": false}
      ],
      "primaryKey": ["id"],
      "foreignKeys": [
        {"name": "customer_region_id_fkey", "columns": ["region_id"],
         "referredSchema": "sales", "referredTable": "region", "referredColumns": ["id"]}
      ],
      "viewDefinition": null
    }
  ],
  "warnings": []
}
```

`kind` is `table`, `view` or `materialized_view`. Keys come from declared constraints:
PostgreSQL, MySQL, DuckDB, Snowflake (`SHOW PRIMARY KEYS` / `SHOW IMPORTED KEYS`), Databricks,
BigQuery, SQL Server and Oracle (`ALL_CONSTRAINTS`) have primary and foreign keys; ClickHouse has its primary key only (the sorting
key's index prefix, not a uniqueness constraint), in the order the table declares it, where a
key expression such as `toDate(ts)` stands for the columns it reads; Dremio has neither, nor
comments. Dremio lists a table of a file source (such as `$scratch`) once it has been queried
or the source's metadata refreshed, as its own catalog does. A key or view query the catalog
refuses this user leaves those facts out and adds a `warnings` entry instead of failing the
request.

Each engine's catalog SQL is checked against a schema built for it by
`scripts/probe_schema_inspection.py`: composite keys declared in another order than their
columns, a composite foreign key, comments and a view, then the filters and an unknown schema.

Both endpoints connect to the database, so they require `QUERY_EXECUTE=true` (**503**
otherwise). **404** for an unknown data source or schema, with or without `table`; a `table`
that matches nothing in a known schema returns no tables. **502** when a catalog query fails,
**503** when the source cannot be connected to.

## BI tokens

Under `AUTH_MODE=oidc`: long-lived tokens users create for BI tools. See
[Tokens for BI Tools](../guide/bi-tokens.md). Without `oidc` (or with an empty
`TOKEN_STORE_PATH`) every endpoint here answers 404.

### `POST /v1/auth/tokens`

Create a token for yourself (`obsl:read`). Only a user signed in with the
identity provider may: an API key or a BI token gets 403
`BI_TOKEN_NEEDS_SIGN_IN`.

| Field | Default | Description |
|---|---|---|
| `label` | (required) | What the token is for, 1 to 100 characters |
| `scopes` | `["obsl:read"]` | A subset of your scopes (403 `SCOPE_NOT_HELD` otherwise); stored with what they imply |
| `days` | `TOKEN_DEFAULT_DAYS` | 1 to `TOKEN_MAX_DAYS` (422 `TOKEN_LIFETIME_TOO_LONG` beyond) |

**201:** `id`, `label`, `owner`, `scopes`, `created_at`, `expires_at`,
`last_used_at`, and `token`: the only time it is shown.

### `GET /v1/auth/tokens`

Your tokens that are not revoked, newest first, without their secret.
`?all=true`: everyone's (`obsl:admin`).

### `DELETE /v1/auth/tokens/{id}`

Revoke one of your tokens (an admin: anyone's). **204**; 404 when there is no
such token of yours.

### `DELETE /v1/auth/tokens?owner=<sub>`

Revoke every token of one user (`obsl:admin`), for example when they leave.
**200:** `{"revoked": <count>}`.

## Dialects

### `GET /v1/dialects`

List all available SQL dialects, their capability flags, and the vocabulary each one supports.

`capabilities` are structural SQL feature flags. `supported_aggregations` lists the OBML
`aggregation:` values the dialect can compute, and `supported_functions` the entries of the
[portable function catalog](../guide/functions.md) it can
render — both stated positively, so a client needs no second call to learn the full vocabulary
and subtract from it. Signatures, arity and pinned semantics for the functions are at
[`GET /v1/reference/functions`](../guide/functions.md).

**Response (200):**

```json
{
  "dialects": [
    {
      "name": "bigquery",
      "capabilities": {
        "supports_cte": true,
        "supports_qualify": true,
        "supports_arrays": true,
        "supports_window_filters": true,
        "supports_ilike": false,
        "supports_time_travel": false,
        "supports_semi_structured": true,
        "supports_union_all_by_name": false,
        "supports_group_by_all": true
      },
      "supported_aggregations": [
        "any_value", "avg", "corr", "count", "count_distinct", "covar_pop",
        "covar_samp", "first", "last", "listagg", "max", "median", "min", "mode",
        "percentile_cont", "percentile_disc", "stddev", "stddev_pop", "sum",
        "var_pop", "variance"
      ],
      "supported_functions": [
        "abs", "ceil", "coalesce", "concat", "div", "ends_with", "exp", "floor",
        "greatest", "least", "length", "ln", "log", "lower", "lpad", "ltrim",
        "mod", "nullif", "position", "power", "replace", "round", "rpad",
        "rtrim", "sign", "split_part", "sqrt", "starts_with", "substring",
        "trim", "trunc", "upper"
      ]
    },
    { "name": "clickhouse", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "databricks", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "dremio", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "duckdb", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "mysql", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "postgres", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] },
    { "name": "snowflake", "capabilities": { "...": true }, "supported_aggregations": ["..."], "supported_functions": ["..."] }
  ]
}
```

An aggregation absent from `supported_aggregations` is refused at compile time with a 422 rather
than emitted and failed at the warehouse: MySQL has no `mode`, `corr`, `covar_pop`,
`covar_samp`, `regr_slope` or `regr_intercept`, SQL Server none of these nor `median`, the percentiles,
`first` or `last`, and `measure` is Databricks-only. Every dialect
renders the whole function catalog today, since an entry is admitted only once all ten can
answer it.
