---
description: "OBML reference for OrionBelt Semantic Layer: YAML format for defining data objects, dimensions, measures, metrics, joins, and filters that compile to analytical SQL."
---

# OrionBelt ML (OBML) Model Format

OrionBelt ML (OBML) is the YAML-based format for defining semantic models in OrionBelt. A model describes your data warehouse tables (data objects), business dimensions, aggregate measures, and composite metrics.

## Top-Level Structure

```yaml
# yaml-language-server: $schema=schema/obml-schema.json
version: 1.0
owner: team-data # Optional: model-level owner

exposeCounts: true # Optional: synthesize per-object row-count measures (default true)
countLabelPattern: "{object} Count" # Optional: count label template ({object} token only)

settings: # Optional: model-level compilation settings
  defaultNumericDataType: "decimal(18, 4)"
  defaultTimezone: "Europe/Zagreb"
  defaultLocale: "de-DE" # BCP-47; default locale for result value formatting

ontology: # Optional: prefixes for externalConceptMappings (see External Concept Mappings)
  prefixes:
    corp: "https://ontology.example.com/business/"

dataObjects: # Database tables/views with columns and joins
  ...

dimensions: # Named dimensions referencing data object columns
  ...

measures: # Aggregations with expressions
  ...

metrics: # Composite metrics combining measures
  ...

filters: # Optional: static WHERE conditions applied to every query
  ...

rules: # Optional: business rules (see Business Rules)
  ...

perspectives: # Optional: named subsets of the model (see Perspectives)
  ...
```

The four main sections (`dataObjects`, `dimensions`, `measures`, `metrics`) are dictionaries keyed by name. The optional `filters` section is a list.

### Owner Field

Every level of the model supports an optional `owner` field — a free-text string identifying the responsible team or person. The owner is returned in model discovery API responses.

```yaml
version: 1.0
owner: team-data

dataObjects:
  Orders:
    owner: team-sales
    columns:
      Price:
        owner: team-finance
dimensions:
  Country:
    owner: team-analytics
measures:
  Revenue:
    owner: team-analytics
metrics:
  Revenue per Order:
    owner: team-analytics
```

### Composing Models: `extends` and `inherits`

A model can be assembled from parts. `extends` lists fragment files (or, through the API, inline YAML fragments) merged into the model in order. `inherits` names a parent model the child builds on; the child cannot also use `extends`, and neither a fragment nor a child may declare `dataObjects`.

Every top-level key of a fragment or child is either merged or refused. The fragment or child is the *source* below, merged onto the model or parent:

| Key | Merge |
|---|---|
| `dimensions`, `measures`, `metrics`, `rules` | By name; the source's definition replaces one of the same name, with a warning |
| `examples` | By `name`; the source's example replaces one of the same name (with a warning), others are appended |
| `filters` | Appended: static filters accumulate with AND, so a source can narrow the model but never widen it |
| `settings` | Key by key; the source's value wins, with a warning when it changes one |
| `exposeCounts`, `countLabelPattern` | The source's value wins, with a warning when it changes one |
| `customExtensions`, `externalConceptMappings` | Appended |
| `ontology` | Prefixes are unioned; rebinding a prefix is refused (`ONTOLOGY_PREFIX_CONFLICT`) |
| `description`, `owner` | The source's value wins when set |
| `version` | An inheriting child's wins; a fragment's is the OBML version it was written for |
| `name` | An inheriting child's wins; refused in a fragment (`EXTENDS_CONTAINS_MODEL_NAME`) |

A fragment that uses `inherits` is refused (`EXTENDS_CONTAINS_INHERITS`), and so is an inline fragment that uses `extends` (`EXTENDS_NESTED_INLINE`), since it has no location to resolve file paths against. Any other key is refused with `UNKNOWN_PROPERTY`, and a section of the wrong shape (`settings` that is not a mapping, `filters` that is not a list) with `INVALID_FRAGMENT_SECTION`.

Through the API, `inherits` is the `model_id` of a model already loaded in the same session. The child is only part of a model, so it is checked against the OBML JSON Schema (`schema/obml-schema.json`) after the merge, as a whole model.

### Adding measures and metrics to a curated model

With `MODEL_FILES`, the server serves curated models, and a session cannot upload a model of its own. With `CURATED_EXTENSIONS_ENABLED=true`, a session can still load one kind of model: a fragment that inherits a curated model and adds measures and metrics to it. An agent can define the measure a question needs, query it, and hand the fragment to the model's owner.

```yaml
measures:
  Average Order Amount:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: float
    aggregation: avg
metrics:
  Revenue per Customer:
    expression: '{[Total Revenue]} / {[Customers Count]}'
```

Load it with a curated model as its parent:

| Request | The curated model it builds on |
|---|---|
| `POST /v1/sessions/{session_id}/models` with `inherits: <model_id>` | The copy of the curated model a new session starts with (with one curated model) |
| `POST /v1/sessions/{session_id}/models` with `inherits_curated: <name>` | A curated model by name, as `GET /v1/models` lists it |
| `POST /v1/oneshot/batch` with `model_yaml` and `inherits` or `inherits_curated` | Either, for one call |

The fragment's measures read the curated model's data object columns, and its metrics read the curated model's measures and the fragment's own. The extended model is validated like any model, every refusal of a query (fanout, grain) applies to it, and the curated model's static filters stay in force.

Anything else is refused with **403** and a code:

| Rule | Code |
|---|---|
| The fragment is a mapping, each of its sections maps names to definitions, and it adds at least one measure or metric | `CURATED_FRAGMENT_SHAPE` |
| The fragment holds only `measures` and `metrics` (and `version`), and the load has no `extends` | `CURATED_FRAGMENT_KEYS` |
| Every name is new: a dimension, measure, synthesized count or metric of the curated model is refused, so "Revenue" always means what the curated model says. Names are compared without case, as OBSQL compares them: `total revenue` is `Total Revenue` | `CURATED_NAME_TAKEN` |
| The load has no `datasource`: queries run on the curated model's data source | `CURATED_DATASOURCE` |
| The parent is the curated model itself, never a model extended from one. To change a fragment, load the corrected one over the curated model | `CURATED_BASE_REQUIRED` |
| The fragment loads into a session of your own, not into a curated model's session | `CURATED_SESSION` |
| The load names a curated parent (`inherits` or `inherits_curated`) | `CURATED_FRAGMENT_REQUIRED` |
| `CURATED_EXTENSIONS_ENABLED` is on; it is off by default | `CURATED_EXTENSIONS_DISABLED` |

The extended model belongs to your session and expires with it. You can remove it with `DELETE`; the curated model and your session's copy of it stay. Other users do not see it, and neither do BI tools, which select curated models by name.

To make a measure part of the curated model, paste it from the fragment into the model file. OrionBelt never changes `MODEL_FILES`.

`GET /v1/settings` says what a client may load, in `model_extensions`:

| Deployment | `model_extensions` |
|---|---|
| No `MODEL_FILES` | `full`: any model, with full `inherits` |
| `MODEL_FILES` and `CURATED_EXTENSIONS_ENABLED=true` | `measures_metrics` |
| `MODEL_FILES` (default) | `none` |

## Data Objects

A **data object** maps to a database table or custom SQL statement. Each data object declares its columns and optional join relationships.

```yaml
dataObjects:
  Orders:
    code: ORDERS # Table name or custom SQL
    database: WAREHOUSE # Database/catalog
    schema: PUBLIC # Schema
    columns:
      Order ID:
        code: ORDER_ID # Physical column name
        abstractType: string
      Order Date:
        code: ORDER_DATE
        abstractType: date
      Customer ID:
        code: CUSTOMER_ID
        abstractType: string
      Price:
        code: PRICE
        abstractType: float
        numClass: non-additive
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom:
        - Customer ID
        columnsTo:
        - Customer ID
```

### Data Object Properties

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `code` | string | Yes | Table name or SQL statement |
| `database` | string | Yes | Database/catalog name |
| `schema` | string | Yes | Schema name |
| `columns` | map | Yes | Dictionary of column definitions |
| `joins` | list | No | Join relationships to other data objects |
| `comment` | string | No | Documentation |
| `synonyms` | list | No | Alternative names or terms (LLM hints) |
| `owner` | string | No | Responsible team or person |
| `dataSource` | string | No | Name of the configured [data source](data-sources.md) the object's table is read from, overriding `settings.defaultDataSource`. A query reading objects of several sources is a [federated query](federation.md) |
| `countable` | bool | No | Synthesize a row-count measure for this object (default `true`); see [Row-Count Measures](#row-count-measures-auto-synthesized) |
| `countLabel` | string | No | Name/label for this object's synthesized count measure (overrides `countLabelPattern`) |
| `externalConceptMappings` | list | No | Links to concepts in an external ontology; see [External Concept Mappings](concept-mappings.md) |
| `nestedIn` | object | No | Take this object's rows by unnesting an array column on another object instead of from a table — see [Nested data objects](#nested-data-objects-nestedin) |

### Nested data objects (`nestedIn`)

Some tables carry a column that is itself a little table: a repeated record, an
`ARRAY<STRUCT>`. Cloud billing exports do this for labels and credits, and so
does anything landed from a document store.

A repeated column *is* a table — one per parent row — so OBSL models it as a
data object whose rows come from unnesting it, rather than reaching into it with
an accessor:

```yaml
dataObjects:
  Charges:
    code: charges
    database: WAREHOUSE
    schema: FINOPS
    columns:
      Charge Id:
        code: id
        abstractType: string
        primaryKey: true
      Cost:
        code: cost
        abstractType: float

  Charge Labels:
    nestedIn:
      dataObject: Charges     # the object holding the array
      column: Labels          # the array column on it
    columns:
      Label Key:
        code: Key             # a field of the array's element
        abstractType: string
      Label Value:
        code: Value
        abstractType: string
```

`Charge Labels` has no `code`, `database` or `schema`, because it has no table of
its own. Everything above it is ordinary: dimensions, measures and queries treat
it like any other data object.

**What this buys you.** The label *keys* stay data. Asking "how much spend carries
each label key?" is a normal group-by, where a flattened model would need one
declared column per key and could never answer for a key nobody thought of:

```yaml
dimensions:
  Label Key:   {dataObject: Charge Labels, column: Label Key}
  Label Value: {dataObject: Charge Labels, column: Label Value}
```

#### Three rules worth knowing before you use it

**1. The parent needs a `primaryKey` if you group its measures by a nested
dimension.** One charge carrying two labels appears twice under the unnest, so
`SUM(Cost)` by label value would count it twice. OBSL deduplicates on the
parent's key instead — and refuses the query, naming this rule, if the parent
declares no key. Measures on the *nested* object need nothing: each element
appears exactly once, which is why two identical credit lines both still count.

**2. A charge with an empty array keeps its row.** The unnest is an outer one, so
a charge with no labels still contributes its cost, under a NULL label. That is
almost always what you want for a total — on a real billing export, 61% of rows
carry no labels, and dropping them loses most of the spend.

**3. It is reached through its parent, never selected from.** Nothing joins *to*
a nested object, it cannot be a query's base object, and it cannot appear in a
multi-fact union — its rows exist only inside its parent's. OBSL refuses each of
those with an error saying so, rather than emitting SQL that cannot run.

An `exists` / `nonexists` filter reaches it the same way: the subquery unnests
it from its parent. Over a charge's own labels (`Charges.Charge Id` exists in
`Charge Labels`), the subquery re-reads the charge under an alias of its own,
matched on the parent's primary key, and unnests its array there; a parent
without a key is refused (`NESTED_OBJECT_IN_SUBQUERY`). An empty array is no
row, so it does not satisfy `exists`. A subquery that walks through the nested
object, or filters on it, unnests it from the parent already in the subquery.
Dremio and Oracle, which have no `FROM`-clause unnest, refuse such a filter.

#### Dialect support

Eight of the ten dialects unnest in the `FROM` clause, each in its own way —
`UNNEST` on BigQuery and DuckDB, `LATERAL FLATTEN` on Snowflake, `LATERAL VIEW
explode` on Databricks, `ARRAY JOIN` on ClickHouse, `LATERAL UNNEST` on
PostgreSQL, `JSON_TABLE` on MySQL, `OPENJSON` on SQL Server. You write the model once; OBSL renders the
right shape.

Dremio and Oracle have no `FROM`-clause unnest. Declare `code` alongside `nestedIn` and
OBSL reads that flattening view there instead, warning you which source it used:

```yaml
  Charge Labels:
    nestedIn: {dataObject: Charges, column: Labels}
    code: v_charge_labels     # fallback where the dialect cannot unnest
    database: WAREHOUSE
    schema: FINOPS
    joins:                    # a view is a separate table, so it needs a key
      - joinType: many-to-one
        joinTo: Charges
        columnsFrom: [Charge Id]
        columnsTo: [Charge Id]
    columns:
      Charge Id: {code: charge_key, abstractType: string}
      Label Value: {code: Value, abstractType: string}
```

A dotted `column` reaches an array nested inside a struct — `column:
Project.Ancestors` addresses the array without any further declaration.

### Columns

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `code` | string | Yes (or `expression`) | Physical column name in the database. Mutually exclusive with `expression` |
| `expression` | string | Yes (or `code`) | SQL-style expression that references sibling columns via single-brace `{Column}` placeholders. Defines a **computed column** — see below. Mutually exclusive with `code` |
| `abstractType` | enum | Yes | `string`, `int`, `float`, `decimal`, `date`, `time`, `time_tz`, `timestamp`, `timestamp_tz`, `boolean`, `json` |
| `sqlType` | string | No | Informational: SQL data type (e.g. `VARCHAR`, `INTEGER`, `NUMERIC(10,2)`) |
| `sqlPrecision` | int | No | Informational: numeric precision |
| `sqlScale` | int | No | Informational: numeric scale |
| `numClass` | enum | No | Classification of numeric columns to control aggregation behavior. `categorical` (IDs/codes), `additive` (sum-safe), `non-additive` (rates/ratios) |
| `grain` | enum | No | The time grain the column's values already hold, e.g. `month` for a column of month starts. A finer grain asked of it is refused with `GRAIN_FINER_THAN_DECLARED`; see [Columns that hold a grain](#columns-that-hold-a-grain). Requires a date-bearing `abstractType` |
| `primaryKey` | bool | No | Marks the column as part of the data object's primary key. Informational only — set on multiple columns for composite keys. Rendered as `PK` in the ER diagram and emitted as `obsl:primaryKey` in the OBSL graph. |
| `comment` | string | No | Documentation |
| `synonyms` | list | No | Alternative names or terms (LLM hints) |
| `owner` | string | No | Responsible team or person |

#### Exact and floating-point numbers

`float` is a binary floating-point number: a measurement, a ratio, a score.
`decimal` is an exact one: money, or anything else that has to add up to the
cent. Both are numbers to the compiler, which aligns, pads and defaults them
alike, and both take `numClass`, `sqlPrecision` and `sqlScale`.

They differ where an abstract type becomes a SQL type of its own - the typed
NULLs that pad a multi-fact query's legs, or a field read out of a nested
array. A `float` renders as the engine's floating-point type, a `decimal` as
its exact decimal type:

| Engine | `decimal` renders as |
|---|---|
| BigQuery | `BIGNUMERIC` |
| ClickHouse | `Decimal(38, 10)` |
| MySQL | `DECIMAL(65, 10)` |
| PostgreSQL, DuckDB, Snowflake, Databricks, Dremio, Oracle, SQL Server | `DECIMAL(38, 10)` |

A column the database stores as a floating-point number should stay `float`.

A `decimal` column that declares `sqlPrecision` and `sqlScale` is advertised to
Arrow Flight SQL clients at that width; without them it is advertised as
`decimal(38, 10)`, so declare the width of a column whose scale
is larger than 10.

A measure filter value of type `decimal` compares the number written:
`valueFloat: 9007199254740993` stays that integer and `1.0000000000000001` keeps
every digit, where a `float` value becomes the nearest double (9007199254740992,
1.0). The digits are read from the model's YAML. A number written with a decimal
point or exponent that arrives without them, in a `model_json` body or an
`extends`/`inherits` fragment, may already have been rounded, so a `decimal`
value there is refused with `INEXACT_DECIMAL_VALUE` unless it is an integer.

The digits can also be given as text, which no JSON or YAML writer rounds:

```yaml
values:
  - dataType: decimal
    valueString: "1.0000000000000001"
```

The OSI export writes a `decimal` value this way, so it comes back exact.

#### Timestamps carry a zone only when you say so

`timestamp` is a wall clock: a reading with no zone attached. `timestamp_tz`
is an instant, and describes a stored column only -- it is not something a
dimension or measure can be cast to.

Wherever a declared `timestamp` produces a cast, it renders to the engine's own
wall-clock type: `DATETIME` on BigQuery and MySQL, `TIMESTAMP_NTZ` on Databricks
and Snowflake, `DATETIME2` on SQL Server, `TIMESTAMP` on PostgreSQL, DuckDB and Dremio. A `timestamp`
therefore means the same reading on every dialect, rather than picking up
whichever zone the session happened to be set to.

ClickHouse is the exception, and it is the engine's rather than the model's:
every `DateTime64` carries a zone, defaulting to the server's. The reading is
preserved, but the label follows the server, so the same model can report a
different zone on a different ClickHouse.

To move a reading into a zone deliberately, set `defaultTimezone` and
`queryTimezone` in model settings rather than relying on a cast.

#### Columns that hold a grain

A column of month starts holds months. Truncated to a day, a month start is
itself, so `"Order Month:day"` would return one row per month under a label
that says day, with nothing to show the rows are not days. Such a request is
refused with `GRAIN_FINER_THAN_DECLARED`:

```yaml
columns:
  Order Month:
    expression: "date_trunc('month', {Order Date})"   # holds month: read from the call
    abstractType: date
  Month Key:
    code: month_start
    abstractType: date
    grain: month                                      # holds month: declared
```

| Asked of a month column | Result |
|---|---|
| `month`, `quarter`, `year` | Answered: each is a set of whole months |
| `fiscal_quarter`, `fiscal_year` | Answered: each is a set of whole months, whatever month the [fiscal year](#fiscal-year) starts in |
| `day`, `hour`, ... | Refused: the month starts would be labelled as days |
| `week` | Refused: a week is no set of whole months, nor a month of whole weeks |

A column of calendar quarters answers `fiscal_quarter` and `fiscal_year` only when the fiscal year starts in January, April, July or October, and a column of calendar years answers `fiscal_year` only when it starts in January: a fiscal quarter from February to April is no set of whole calendar quarters.

A week column answers only `week`. A computed column whose whole expression is
one `date_trunc('<grain>', ...)` call needs no declaration; a physical column of
month starts, or an expression of another shape, declares `grain`. The declared
value wins. The rule holds every grain a model or query names over the column:
a dimension's `timeGrain`, a reaggregate metric's `per` grain, a
period-over-period metric's `grain` and a cumulative metric's `grainToDate` are
refused at load, a query's
`"dimension:grain"` when it is compiled.

A dimension's `timeGrain` over a column of days is a default bucket, not a
grain the values hold: `"Order Date:day"` over a `timeGrain: month` dimension
still returns days.

#### Computed Columns

A column with `expression` instead of `code` defines a **computed column**: a column-level SQL expression that references *sibling columns of the same data object* via single-brace `{Column}` placeholders. The expression is inlined wherever the column is referenced — there's no materialization, no extra join.

```yaml
dataObjects:
  Date:
    code: date_dim
    columns:
      Year:
        code: d_year
        abstractType: int
      Month of Year:
        code: d_moy
        abstractType: int
      Year-Month:
        # Combines year and month-of-year into one int like 200011 — useful
        # as a sortable, single-column time bucket.
        expression: "({Year} * 100 + {Month of Year})"
        abstractType: int
```

The `Year-Month` column behaves like any other column afterwards: surface it through a dimension, group by it, sort by it.

```yaml
dimensions:
  Year-Month:
    dataObject: Date
    column: Year-Month
    resultType: int
```

Generated SQL substitutes the expression in place of the column reference:

```sql
SELECT (("Date"."d_year" * 100) + "Date"."d_moy") AS "Year-Month",
 SUM("Store Sales"."ss_ext_sales_price") AS "Store Sales Amount"
FROM "tpcds"."store_sales" AS "Store Sales"
LEFT JOIN "tpcds"."date_dim" AS "Date" ON ...
GROUP BY (("Date"."d_year" * 100) + "Date"."d_moy")
ORDER BY (("Date"."d_year" * 100) + "Date"."d_moy") ASC
```

**Reference syntax recap:**

| Syntax | Where used | What it references |
|---|---|---|
| `{Column}` (single brace) | column-level `expression`, `Date.columns.Year-Month` | a sibling column in the **same** data object |
| `{[DataObject].[Column]}` (double brace + brackets) | column-level and measure-level `expression` | any column anywhere in the model |
| `{[Measure Name]}` (double brace + brackets) | metric-level `expression` | a measure by name |

**Constraints:**

- `expression` and `code` are mutually exclusive on a single column.
- The expression is parsed and rendered through the dialect's `compile_expr` like any other AST node. Arithmetic, comparisons, `CASE` in **both** SQL forms (`CASE WHEN <condition> THEN ...` and `CASE <subject> WHEN <value> THEN ...`, the second parsed into the first), `IS [NOT] NULL`, `IN`, `BETWEEN`, `LIKE`, and the operators below are part of OBML's own grammar and therefore portable; function calls are portable when the function is in the [portable function catalog](functions.md), and passed through to the database verbatim when it is not.
- Four more standard SQL operators, each written in forms every engine runs:

    | Operator | Means | Written as |
    |---|---|---|
    | `a % b` | Remainder of `a` divided by `b`, with the sign of `a`: `-7 % 3` is `-1` | The catalog's [`mod`](functions.md): `MOD(a, b)`; BigQuery has no `%` |
    | `a \|\| b` | `a` and `b` joined as text; a NULL operand makes the result NULL | The catalog's [`concat`](functions.md): `\|\|` on PostgreSQL and DuckDB, whose `CONCAT` skips NULLs; `CONCAT` on the other engines (MySQL reads `\|\|` as OR), with a NULL check on Dremio |
    | `a [NOT] ILIKE 'pattern'` | `LIKE` ignoring case; `\` escapes `%`, `_` and itself, as in a query filter's `ilike` | `ILIKE`, `LOWER(a) LIKE LOWER('pattern')` on BigQuery and MySQL, `ILIKE(a, 'pattern', '\')` on Dremio. The pattern is a string literal |
    | `a IS [NOT] DISTINCT FROM b` | Equality that treats NULL as a value: `NULL IS NOT DISTINCT FROM NULL` is true, never NULL | `IS [NOT] DISTINCT FROM`; `a <=> b` on MySQL, which has no such operator, and `NOT (a <=> b)` for `IS DISTINCT FROM`. Each operand is evaluated once |

    `%` binds like `*` and `/`, and `||` binds looser than `+` and `-` and tighter than a comparison, so `'n' || 1 + 2` is `'n' || (1 + 2)`.
- The two `CASE` forms mean the same thing, because the standard defines the simple one as the searched one: `CASE x WHEN a THEN r` *is* `CASE WHEN x = a THEN r`, and that carries the NULL rule with it — `WHEN NULL` matches nothing in either form, since `x = NULL` is unknown rather than false. Write the simple form when a single subject is being mapped to labels; it is the one that does not repeat the subject on every branch. A *condition* in the value position (`CASE x WHEN y > 5 THEN ...`) is refused rather than compared against the subject: it is legal SQL meaning `x = (y > 5)`, which is a type error on most engines and a silent coercion on MySQL.
- Every `{Column}` placeholder must name a sibling column of the same data object. An unresolvable placeholder is rejected at validation time with `UNKNOWN_COLUMN_IN_EXPRESSION` — it is not silently dropped, so a typo cannot reach the database as a string literal.
- A column of a *different* data object is referenced with the qualified `{[DataObject].[Column]}` form. This is what makes a column-to-column comparison across objects expressible — the thing query filters cannot do, since they compare a column to a literal:

    ```yaml
    Store:
      columns:
        Store Zip: { code: s_zip, abstractType: string }
        Zip Matches Customer:
          expression: "SUBSTRING({Store Zip}, 1, 5) = {[Customer Address].[Zip 5]}"
          abstractType: boolean
    ```

    The result is an ordinary column: use it as a dimension, filter it (`{field: Store.Zip Matches Customer, op: "=", value: false}`), or read it from a measure. The compiler joins the referenced data object into the query the same way it joins one a dimension names, so an unknown object or column is rejected with `UNKNOWN_DATA_OBJECT_IN_EXPRESSION` / `UNKNOWN_COLUMN_IN_EXPRESSION`, and one the query's base object cannot reach is rejected with `UNREACHABLE_REQUIRED_OBJECT`. Reachability follows the usual rule — joins are traversed forward, so the referenced object must sit on the *one* side of the path, which is also what keeps the reference from multiplying rows.

- A computed column may reference another computed column, on its own data object or another; the referenced expression is inlined recursively (`{doubled} * 2` where `doubled` is `{amount} * 2` compiles to `amount * 2 * 2`). A reference cycle is rejected with `CYCLIC_COMPUTED_COLUMN`, across data objects as well as within one.
- Because a referenced column is written out in full each time it is named, naming one twice doubles the expression. An expression that comes to more than 100,000 tokens (names, numbers, operators, parentheses) is rejected with `EXPRESSION_TOO_LARGE`, and so is a model whose computed columns and measure expressions come to more than 1,000,000 together. Compute the shared part in the source view instead.
- Braces inside a single-quoted string literal are data, never placeholders. A regex quantifier such as `regexp_extract({Zip}, '[0-9]{5}')` keeps its `{5}`, and `'{Zip}'` stays the literal five characters rather than becoming a column reference. Validation and compilation apply the same rule.
- Both halves of a column reference are required wherever one appears (`dimensions`, a measure's `columns`, `withinGroup`, measure filters). Omitting `dataObject` or `column` is rejected with `INCOMPLETE_COLUMN_REF`, because an omitted half would otherwise reach SQL as an empty identifier.
- A computed column is row-level: it is read once per row, so an aggregate (`SUM`, `COUNT`, `AVG`, ...) or a window function in its body is refused at load with `AGGREGATE_IN_COLUMN_EXPRESSION`. As a dimension it would be taken for a measure and the query would return one row over everything. Aggregate in a [measure](#measures); to band rows by a grouped value, use a [reaggregate metric](#reaggregate-metrics) with `having`.
- A computed column must carry its own guards. Filters do not protect it: engines are free to evaluate the projection before, or regardless of, a predicate that would have made it safe. `({Dependent Count} * 1.000) / {Vehicle Count}` alongside a `Vehicle Count > 0` filter is tolerated by DuckDB and raises `Division by zero` on ClickHouse. Write the guard into the expression — `CASE WHEN {Vehicle Count} > 0 THEN ... ELSE NULL END`, or `NULLIF({Vehicle Count}, 0)` as the divisor — and it holds everywhere.
- A computed column declaring `abstractType: date` returns a date on every engine. The engines disagree about what a date function returns: over a `DATE`, `date_trunc` comes back a timestamp on DuckDB and Databricks and a timestamptz on PostgreSQL, and `date_add` a timestamp on DuckDB and PostgreSQL and a `DATETIME` on BigQuery, where MySQL, ClickHouse, Snowflake, Dremio and Oracle keep the date. So the column is cast to a date, as a dimension with a `timeGrain` is; a body that is already a date column is left as it is. On ClickHouse the cast is to `Date32`, which holds every date that engine does, where `Date` stops at 1970. A computed `timestamp` is not cast, so it keeps the precision the engine computes it with: a cast would have to pick one, and ClickHouse's `DateTime64(3)` and MySQL's `DATETIME` would drop digits. The cast is on the column, so it applies wherever the column is a dimension, a filter subject or a raw field. Another expression that references the column inlines its body as written, and is typed by its own declaration.
- ORDER BY on a computed column works correctly — the planner emits the inlined expression, not the alias, in `ORDER BY` (the recent compiler fix in the [Compilation guide](compilation.md)).

### Portable functions in expressions

A function call inside an `expression` — a computed column, a measure
expression, a metric formula — is either **in the catalog**, in which case OBSL
owns what it means and renders it per dialect, or **outside it**, in which case
the call is emitted verbatim and the model is pinned to whatever engines happen
to spell it that way.

The 41 entries, what each is pinned to mean, JSON access, and the
`expressionMode` setting are in **[Portable Functions](functions.md)**.

### Joins

Joins define relationships between data objects. The data object that declares the join is the "from" side.

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `joinType` | enum | Yes | `many-to-one`, `one-to-one`, `many-to-many` |
| `joinTo` | string | Yes | Target data object name |
| `columnsFrom` | list | Yes | Column names in this data object (join keys). At least one |
| `columnsTo` | list | Yes | Column names in the target data object that `columnsFrom` matches, in the same order. As many as `columnsFrom` |
| `secondary` | bool | No | Mark as a secondary (alternative) join path (default: `false`) |
| `pathName` | string | No | Unique name for this join path (required when `secondary: true`) |
| `required` | bool | No | Whether a row without a match survives the join (default: `false` → `LEFT JOIN`; `true` → `INNER JOIN`) |

!!! note "Fact tables declare joins"
 By convention, fact tables (e.g., `Orders`) declare joins to dimension tables (e.g., `Customers`, `Products`). The compiler uses this to identify fact tables — data objects with joins are preferred as base objects during query resolution.

### Required Joins

Joins compile to `LEFT JOIN`, so a fact row whose foreign key matches nothing
still appears, with NULLs on the other side. Where the key is mandatory in the
data and an unmatched row is meaningless, say so:

```yaml
joins:
  - joinType: many-to-one
    joinTo: Store
    columnsFrom: [Store Key]
    columnsTo: [Store Key]
    required: true          # INNER JOIN — unmatched rows drop
```

This is not the same statement as `joinType`, which is a *cardinality* — how
many rows meet how many — and says nothing about whether the match is optional.

It is worth stating in the model rather than filtering per query, because the
filter that stands in for it is not portable. `WHERE right.key IS NOT NULL`
works on most engines and **silently keeps every row on ClickHouse**, where an
unmatched right-side column comes back as the type's default (`0`, `''`) rather
than NULL. Which side of the join to test is not something a model author
should have to know.

### Secondary Joins

When a data object has multiple relationships to the same target (e.g., a `Flights` table joining to `Airports` via both departure and arrival), mark the additional joins as `secondary` with a unique `pathName`:

```yaml
dataObjects:
  Flights:
    code: FLIGHTS
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Departure Airport:
        code: DEP_AIRPORT
        abstractType: string
      Arrival Airport:
        code: ARR_AIRPORT
        abstractType: string
    joins:
      - joinType: many-to-one
        joinTo: Airports
        columnsFrom:
        - Departure Airport
        columnsTo:
        - Airport ID
      - joinType: many-to-one
        joinTo: Airports
        secondary: true
        pathName: arrival
        columnsFrom:
        - Arrival Airport
        columnsTo:
        - Airport ID
```

Rules:

- Every secondary join **must** have a `pathName`
- `pathName` must be unique per `(source, target)` pair (not globally)
- Secondary joins are excluded from cycle detection and multipath validation
- Queries use `usePathNames` to select a secondary join instead of the default primary — see [Query Language](query-language.md#secondary-join-paths)
- A dimension with `via` + `pathName` always reads through that join, and several such roles can share one query; see [Several Roles in One Query](#several-roles-in-one-query-pathname)

## Column References

Columns are referenced using the `dataObject` + `column` pair throughout the model:

```yaml
dimensions:
  Product Name:
    dataObject: Products
    column: Product Name
    resultType: string
```

Column names must be unique within each data object. Dimensions, measures, and metrics must have unique names across the whole model.

## Dimensions

A **dimension** defines a business attribute used for grouping (GROUP BY) in queries.

```yaml
dimensions:
  Customer Country:
    dataObject: Customers
    column: Country
    resultType: string

  Order Date:
    dataObject: Orders
    column: Order Date
    resultType: date
    timeGrain: month
```

### Dimension Properties

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `dataObject` | string | Yes | Source data object name |
| `column` | string | Yes | Column name in the data object |
| `resultType` | enum | Yes | Data type of the result. A temporal `resultType` over a `timeGrain` is emitted as a CAST, so the dimension keeps its declared type rather than whatever the engine's truncation returns. It must be wide enough to hold the bucket: an hour, minute or second grain needs `timestamp`, and neither `time` nor `time_tz` ever holds a grain, because a grain always carries a date. A narrower declaration is rejected at load with `RESULT_TYPE_LOSES_GRAIN`, because the cast is applied in the `GROUP BY` too and would merge buckets and change the measures. The same rule holds a query-time `"dimension:grain"` override, which names a grain the model never declared |
| `timeGrain` | enum | No | Time grain: `year`, `quarter`, `month`, `week`, `day`, `hour`, `minute`, `second`, and the [fiscal](#fiscal-year) `fiscal_quarter` and `fiscal_year`. The underlying column's `abstractType` must be `date`, `timestamp`, or `timestamp_tz` — validation rejects `timeGrain` on string/numeric columns (error code `TIME_GRAIN_ON_NON_TEMPORAL`). For text columns that encode dates (e.g. `'2024-03'`), define a computed column with `to_date()` first and point the dimension at that. |
| `via` | string | No | Force join path through this intermediate data object (role-playing dimensions) |
| `pathName` | string | No | Pin the dimension to the join of this `pathName` from `via` to `dataObject` (primary or secondary); each such role is joined under its own alias. Requires `via`. See [Several roles in one query](#several-roles-in-one-query-pathname) |
| `format` | string | No | Display format pattern (e.g. `#,##0.00`, `0.00%`) |
| `synonyms` | list | No | Alternative names or terms (LLM hints) |
| `valueSearch` | boolean | No | Whether the [value search](../api/endpoints.md#post-v1sessionssession_idmodelsmodel_idvalues) may list this dimension's values (default `true`). Set `false` for a column whose values must not be enumerated, such as an email address or a national ID; queries may still filter on it |
| `owner` | string | No | Responsible team or person |
| `externalConceptMappings` | list | No | Links to concepts in an external ontology; see [External Concept Mappings](concept-mappings.md) |

### Role-Playing Dimensions (via)

When multiple fact tables join to the same dimension table, use `via` to scope a dimension to a specific join path. This is called a **role-playing dimension** — the same physical table serves different business roles depending on which fact table provides the context.

```yaml
dimensions:
  # Without via: reached from the nearest object the query names; a tie is refused
  EmployeeName:
    dataObject: Employees
    column: employeename
    resultType: string

  # With via: scoped to Sales context — joins Sales → Employees
  SalesEmployee:
    dataObject: Employees
    column: employeename
    resultType: string
    via: Sales

  # With via: scoped to Returns context — joins Returns → Employees
  ReturnEmployee:
    dataObject: Employees
    column: employeename
    resultType: string
    via: Returns
```

The `via` data object must be reachable from the query's base object, and the dimension's `dataObject` must be reachable from `via` in the directed join graph. The compiler validates this at model load time.

The `via` object can be any ancestor on the path — it doesn't have to be the immediate parent. For example, `via: Sales` on a dimension targeting `Regions` would force the path `Sales → Clients → Countries → Regions`.

A filter on a dimension with `via` takes the same route as selecting it. Without `via`, the route follows what the query names; see [When a Data Object Can Be Reached Two Ways](query-language.md#when-a-data-object-can-be-reached-two-ways).

The validator will emit `MISSING_VIA` warnings when a dimension's target is reachable from multiple fact tables without `via` set.

### Several Roles in One Query (pathName)

`via` picks the fact a dimension is read from, but not *which* join when that fact joins the dimension table more than once. An order with a sales employee and a support employee has two joins from `Orders` to `Employees`, and `via: Orders` alone always reads through the primary one. Add `pathName` to pin a dimension to one of those joins:

```yaml
dataObjects:
  Orders:
    joins:
      - joinType: many-to-one
        joinTo: Employees
        pathName: sales
        columnsFrom: [Sales Employee ID]
        columnsTo: [Employee ID]
      - joinType: many-to-one
        joinTo: Employees
        secondary: true
        pathName: support
        columnsFrom: [Support Employee ID]
        columnsTo: [Employee ID]

dimensions:
  Sales Employee:
    dataObject: Employees
    column: Name
    resultType: string
    via: Orders
    pathName: sales

  Support Employee:
    dataObject: Employees
    column: Name
    resultType: string
    via: Orders
    pathName: support
```

Each role is joined under its own alias, so both can appear in one query:

```sql
SELECT "Employees__Orders__sales"."name" AS "Sales Employee",
       "Employees__Orders__support"."name" AS "Support Employee",
       SUM("Orders"."amount") AS "Revenue"
FROM orders AS "Orders"
LEFT JOIN employees AS "Employees__Orders__sales"
  ON "Orders"."sales_employee_id" = "Employees__Orders__sales"."employee_id"
LEFT JOIN employees AS "Employees__Orders__support"
  ON "Orders"."support_employee_id" = "Employees__Orders__support"."employee_id"
GROUP BY ...
```

Rules:

- `pathName` requires `via`, and `via` must declare a join to the dimension's `dataObject` with that `pathName`, primary or secondary. Anything else is rejected at load with `INVALID_DIMENSION_PATH`, which lists the path names `via` does declare.
- Dimensions naming the same role share one join. A role is joined under the alias `<dataObject>__<via>__<pathName>`. If that name is already taken, by a data object or by another role spelling the same name, the alias gets a `__2`, `__3`, ... suffix.
- Composability discovery (`composables`) sees roles the way the compiler does, and reports a role's anchor under its `dataObject`.
- A role is pinned: a query's [`usePathNames`](query-language.md#secondary-join-paths) switches the join for dimensions *without* `pathName` and leaves roles alone.
- The role's copy of the table carries none of that table's own joins, so a role reaches only the columns of its `dataObject`. A dimension on an object *beyond* it, such as the support employee's department, is not supported yet.
- `via` without `pathName`, where `via` joins the dimension's `dataObject` more than once, loads with an `AMBIGUOUS_VIA` warning, because the dimension silently reads through the primary join.

### Time Dimensions

Set `timeGrain` to apply time grain truncation:

```yaml
dimensions:
  Order Month:
    dataObject: Orders
    column: Order Date
    resultType: date
    timeGrain: month
```

This generates `date_trunc('month', col)` in Postgres/Snowflake or `dateTrunc('month', toDate32(col))` in ClickHouse.

You can also apply time grain at query time using the `"dimension:grain"` syntax — see [Query Language](query-language.md).

## Measures

A **measure** defines an aggregate computation over data object columns.

### Simple Measure (single column)

```yaml
measures:
  Order Count:
    columns:
      - dataObject: Orders
        column: Order ID
    resultType: int
    aggregation: count
```

### Row-Count Measures (auto-synthesized)

Row counting is first-class in OBSL without exposing a `dataObject` as a queryable
artifact and without ad-hoc `COUNT(*)` in queries. Every countable data object
yields a **grain-anchored** count measure whose **name and label are the same
human string** (default `"Sales Count"`) — exactly like a declared measure such as
`"Order Count"`. It appears in the model's measure list, on the discovery API, in
the BI catalog, and in composability results.

```yaml
select:
dimensions: [Customer Country]
measures:
  - Sales Count # synthesized COUNT(*) anchored on Sales, integer-typed
```

Because the count is anchored on its object and rides the normal planner, a
many-to-one join does not inflate it, and fan-trap prevention still applies.

Knobs:

| Knob | Level | Default | Effect |
|------|-------|---------|--------|
| `countable` | dataObject | `true` | Set `false` to opt a data object out of count synthesis |
| `countLabel` | dataObject | — | Name/label for this object's count (overrides the pattern) |
| `exposeCounts` | model | `true` | Set `false` to suppress all synthesized counts |
| `countLabelPattern` | model | `"{object} Count"` | Name/label template; the only valid token is `{object}` (interpolates the object's display label) |

The count measure's **name is its label** (name precedence: `countLabel` >
`countLabelPattern` > `"{object} Count"`), so you reference it exactly as it reads
(`measures: [Sales Count]`). Declaring a measure with that same name overrides
synthesis — the escape hatch for self-fanning models (e.g. `aggregation:
count_distinct` on a primary key). Synthesized counts are derived on read and
never roundtrip through YAML/OSI; the knobs above do.

### Expression Measure (computed from columns)

Reference columns directly in the expression using `{[DataObject].[Column]}`:

```yaml
measures:
  Revenue:
    resultType: decimal
    aggregation: sum
    expression: '{[Orders].[Price]} * {[Orders].[Quantity]}'
```

```yaml
measures:
  Profit:
    resultType: decimal
    aggregation: sum
    expression: '{[Sales].[Salesamount]} - {[Sales].[Salescosts]}'
    total: true
```

### Measure Properties

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `columns` | list | No | List of column references (`dataObject`+`column`) for simple single-column measures |
| `resultType` | enum | No | Data type of the result. Emitted as a CAST around the aggregate, so the measure carries its declared precision and type. When omitted it is inferred from the aggregation and the columns read, see [Inferred result type](#inferred-result-type) |
| `aggregation` | enum | Yes | `sum`, `count`, `count_distinct`, `avg`, `min`, `max`, `any_value`, `median`, `mode`, `listagg`; statistical: `stddev`, `stddev_pop`, `variance`, `var_pop`, `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept`; engine-evaluated: `measure` — see [Aggregation Types](#aggregation-types) for dialect coverage |
| `expression` | string | No | Expression with `{[DataObject].[Column]}` placeholders. It has to parse: a body the expression parser does not accept is refused at load with `INVALID_MEASURE_EXPRESSION`, the way a computed column's is with `INVALID_COLUMN_EXPRESSION` |
| `distinct` | bool | No | Apply DISTINCT to aggregation |
| `total` | bool | No | Grand total shorthand (equivalent to `grain: { mode: FIXED }`) |
| `anchor` | string | No | [Data object whose grain a cross-fact expression is evaluated at](compilation.md#cross-fact-measure-expressions). Only meaningful when the expression reads facts no join path reaches together |
| `grain` | object | No | [Grain override](grain-filter-context.md#grain-override) -- controls aggregation grain independently from query dimensions |
| `filterContext` | object | No | [Filter context override](grain-filter-context.md#filter-context) -- controls which query WHERE filters apply |
| `delimiter` | string | No | Separator for `listagg` aggregation (default: `","`) |
| `percentile` | number | With `percentile_cont` / `percentile_disc` | The percentile's fraction, between 0 and 1 exclusive with at most 9 decimal places (`0.9` for the 90th percentile). Required by the two percentile aggregations, refused with any other |
| `withinGroup` | object | With `first` / `last` | The key of `first` / `last` (its `column`; no `order`), or the ordering clause for `listagg` — specifies `column` and `order` (`ASC`/`DESC`). The `column` must resolve to a real data object column (`UNKNOWN_DATA_OBJECT` / `UNKNOWN_COLUMN`). With `distinct: true` it must additionally be the one being aggregated (error code `WITHIN_GROUP_NOT_IN_DISTINCT_ARGS`). |
| `dataType` | string | No | OBML data type (e.g. `decimal(18, 4)`, `bigint`). Overrides automatic type inference for CAST wrapping. |
| `format` | string | No | Display format pattern (e.g. `#,##0.00`, `0.00%`) |
| `description` | string | No | Business description |
| `filters` | list | No | Filters applied to this measure (supports AND/OR/NOT groups) |
| `allowFanOut` | bool | No | Allow fan-out joins (default: false) |
| `defaultValue` | str/number/bool | No | Value to report when the aggregate has nothing to add up (emitted as `COALESCE` around the aggregate). Unset keeps the SQL-standard NULL. |
| `synonyms` | list | No | Alternative names or terms (LLM hints) |
| `owner` | string | No | Responsible team or person |
| `externalConceptMappings` | list | No | Links to concepts in an external ontology; see [External Concept Mappings](concept-mappings.md) |

#### Inferred result type

A measure that omits `resultType` takes it from what it aggregates:

| Aggregation | Over one column | Over an expression or several columns |
|---|---|---|
| `count`, `count_distinct` | `int` | `int` |
| `sum` | the column's type when it is `int`, `decimal` or `float`, else `decimal` | `float` if any column read is `float`, else `decimal` |
| `min`, `max`, `first`, `last`, `any_value`, `mode`, `percentile_disc` | the column's type | `float` if any column read is `float`, else `decimal` |
| `avg`, `median`, `percentile_cont` | `float` over a `float` column, else `decimal` | `float` if any column read is `float`, else `decimal` |
| `listagg` | `string` | `string` |
| statistical (`stddev`, `corr`, `regr_slope` ...) | `float` | `float` |

An undeclared column or an unknown aggregation gives `decimal`, and a `float`
column declaring both `sqlPrecision` and `sqlScale` counts as `decimal`. An `int`
answer becomes `decimal` when the measure has a fractional `defaultValue`
(`0.5`), which an integer type would round on an empty set. A declared
`resultType` always wins. The inferred type is what the result surfaces
advertise (Arrow Flight SQL, the PostgreSQL wire catalog, the REST type
hints), and an inferred `int` on a `sum` compiles to `bigint` exactly as a
declared one does.

### Aggregation Types

| Type | SQL | Example |
|------|-----|---------|
| `sum` | `SUM(expr)` | Total revenue |
| `count` | `COUNT(expr)` | Number of orders |
| `count_distinct` | `COUNT(DISTINCT expr)` | Unique customers |
| `avg` | `AVG(expr)` | Average price |
| `min` | `MIN(expr)` | Earliest date |
| `max` | `MAX(expr)` | Latest date |
| `any_value` | `ANY_VALUE(expr)` | Any single value from the group (`any()` in ClickHouse) |
| `median` | `MEDIAN(expr)` | Exact, continuous median: the mean of the two middle values of an even count, on every dialect but SQL Server, which refuses it ([per-dialect SQL](dialects.md#median)) |
| `percentile_cont` | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY expr)` | Exact, continuous percentile at `percentile: p`, interpolated between the two values around position `p * (n - 1)` (90th percentile order value); see [Percentiles](#percentiles) |
| `percentile_disc` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY expr)` | Exact, discrete percentile: the first value whose cumulative share of the group reaches `p`, a value from the data; see [Percentiles](#percentiles) |
| `first` | the value at the least `withinGroup` key | Opening price, first status of each group; see [First and last](#first-and-last) |
| `last` | the value at the greatest `withinGroup` key | Closing price, latest status of each group; see [First and last](#first-and-last) |
| `mode` | `MODE(expr)` | Most frequent value, NULLs ignored. Of values as frequent as each other, the smallest on PostgreSQL, DuckDB, ClickHouse, Databricks and Oracle; one of them on Snowflake, whose `MODE` picks, and on BigQuery, whose `APPROX_TOP_COUNT` is approximate. Not supported on MySQL, Dremio and SQL Server |
| `listagg` | `LISTAGG(expr, sep)` | Concatenated values (dialect-specific: `STRING_AGG` in Postgres, `ARRAY_JOIN(COLLECT_LIST(...))` in Databricks, `arrayStringConcat(groupArray(...))` in ClickHouse) |
| `measure` | `MEASURE(col)` | A measure of a Databricks metric view, evaluated by the engine; Databricks only, see [Engine-evaluated measures](#engine-evaluated-measures) |

#### Percentiles

`percentile_cont` and `percentile_disc` take the fraction in `percentile` and one column (or an `expression`):

```yaml
measures:
  P90 Order Value:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: percentile_cont    # 9.1 for the values 1 to 10
    percentile: 0.9
  P90 Order Value (Observed):
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: percentile_disc    # 9 for the values 1 to 10
    percentile: 0.9
```

| | `percentile_cont` | `percentile_disc` |
|---|---|---|
| Value | interpolated between the two values around position `p * (n - 1)` | the first value whose cumulative share of the group reaches `p` |
| At 0.3 of 1 to 10 | 3.7 | 3 |
| At 0.5 | the `median` | the lower middle value of an even count |
| Result type | as `median`: a floating-point number on most engines | a value of the column (a DOUBLE on MySQL and Dremio) |

`percentile` is required by the two percentile aggregations and refused with any other; `distinct` is refused with them. Like `median`, a percentile cannot be a `total` (each window would need its own ordering). Both answer the same on every dialect that has them, which SQL Server does not; see [per-dialect SQL](dialects.md#percentile_cont-and-percentile_disc).

#### First and last

`first` and `last` take the value of one row per group: the row with the least (`first`) or greatest (`last`) key, named in `withinGroup`:

```yaml
measures:
  Closing Price:
    columns: [{dataObject: Trades, column: Price}]
    aggregation: last
    withinGroup:
      column: {dataObject: Trades, column: Traded At}
```

By ticker and month this is each ticker's last price of the month. The value keeps the column's type, a string or a date as well as a number.

- Rows whose value or key is NULL are skipped (the last value there is, not the value of the last row); a group without such a row is NULL.
- A tie on the key goes to the greatest value for `last` and the least for `first`, so every dialect answers the same.
- `withinGroup` is required and takes no `order`: `last` is always the greatest key. One column (or an `expression`), no `distinct`, no `total`.
- A timestamp key orders by its instants, not in the model's `queryTimezone`: where a zone falls back, the wall-clock times of one hour repeat, and the instants still order truly. The value itself is read in the query timezone as usual.
- Repeated rows leave the answer as it is, so a fanned-out join does not change it, as for `min` and `max`.
- Not available on MySQL or Dremio (`UNSUPPORTED_AGGREGATION_FOR_DIALECT`): MySQL's only ordered aggregate, `GROUP_CONCAT`, returns a string whatever the column's type, and Dremio's ordered `ARRAY_AGG` returns an empty array for a group whose key is NULL, a wrong NULL rather than an error.

This is one row's value per group. The total across accounts of each one's last balance, a semi-additive sum, is this measure reaggregated with `sum` per account (see [Semi-additive measures](#semi-additive-measures)). It is not the `first_value` / `last_value` [window metric](#window-metrics), which reads the rows of the query's result. See [per-dialect SQL](dialects.md#first-and-last).

#### Statistical aggregates

Single-column aggregates take exactly one entry in `columns`; two-column aggregates take exactly two (arity is enforced at model-load time, error code `INVALID_AGGREGATION_INPUTS`). Dialect coverage varies — MySQL has no correlation / covariance / regression; Dremio has no correlation or regression; BigQuery and ClickHouse lack the linear-regression family. Unsupported combinations raise `UNSUPPORTED_AGGREGATION_FOR_DIALECT` at compile time. See [Trend Analysis](trend-analysis.md#statistical-aggregates-on-measure) for the full coverage matrix and a worked example.

| Type | SQL | Arity |
|------|-----|:---:|
| `stddev`, `stddev_samp` | `STDDEV_SAMP(x)` | 1 |
| `stddev_pop` | `STDDEV_POP(x)` | 1 |
| `variance`, `var_samp` | `VAR_SAMP(x)` | 1 |
| `var_pop` | `VAR_POP(x)` | 1 |
| `corr` | `CORR(x, y)` | 2 |
| `covar_pop` | `COVAR_POP(x, y)` | 2 |
| `covar_samp` | `COVAR_SAMP(x, y)` | 2 |
| `regr_slope` | `REGR_SLOPE(y, x)` | 2 |
| `regr_intercept` | `REGR_INTERCEPT(y, x)` | 2 |

#### Engine-evaluated measures

A Databricks metric view defines its measures itself. A query reads them with `MEASURE(<column>)`, and Databricks aggregates them by the view's own definition. `aggregation: measure` (aliases `agg`, `aggregate`) hands a measure to that function. Map the metric view as a data object, and name its measure column in `columns`:

```yaml
dataObjects:
  Sales:
    code: sales_mv          # the metric view
    database: main
    schema: gold
    columns:
      Region: {code: region, abstractType: string}
      Total Revenue: {code: total_revenue, abstractType: decimal}

measures:
  Total Revenue:
    columns: [{dataObject: Sales, column: Total Revenue}]
    aggregation: measure
```

By `Region` this compiles to:

```sql
SELECT `Sales`.`region` AS `Region`, MEASURE(`Sales`.`total_revenue`) AS `Total Revenue`
FROM `main`.`gold`.`sales_mv` AS `Sales`
GROUP BY ALL
```

Dimensions of tables the view joins to, derived metrics over the measure, and cumulative (without `windowSpan`), window and reaggregate metrics all work: each evaluates `MEASURE()` over the view itself.

| Rule | Why | What to do instead |
|---|---|---|
| Databricks only. Every other dialect refuses it with `UNSUPPORTED_AGGREGATION_FOR_DIALECT` | Only Databricks has `MEASURE()`. A Snowflake semantic view is read through `SEMANTIC_VIEW(...)`, which OBML does not write | Define the measure with an ordinary aggregation over the base table |
| `columns` names at most one column, a stored one of a data object that is not nested (`INVALID_MEASURE_COLUMN`) | The column is the metric view's measure column, and a computed or nested column is not one | Name the measure column of the view |
| Without `columns`, it compiles to `MEASURE(<measure name>)` with no data object | The engine then finds the measure by the OBML name | Add `columns` so OBML knows which view the query reads from |
| The query has to read from the metric view. A query whose measures span facts that cannot be joined, or whose rows come from another data object, is refused (`INCOMPATIBLE_COMBINATION`) | `MEASURE()` is only valid over the view itself | Query it with dimensions the view reaches, without measures of other data objects |
| A period-over-period metric over it, or in the same query as it, is refused (`INVALID_METRIC`) | The comparison aggregates every measure of the query over rows it selects around a date spine, where there is no metric view | Query it by the time dimension, apart from the comparison, or define the comparison in the metric view |
| A cumulative metric over it with `windowSpan` does not load (`WINDOW_SPAN_NOT_SUPPORTED`) | A span aggregates the rows in each window, and the view's measure has none to read | Use `window: N`, which combines the values per period |
| No `expression`, `filters`, `total` or `defaultValue` | The engine reads no row values, so there is nothing for them to act on | Define them in the metric view |

A timestamp measure is converted to the model's `queryTimezone` like any other.

### Expression Placeholders

| Placeholder | Resolves to |
|-------------|-------------|
| `{[DataObject].[Column]}` | Column reference by data object and column name |

### Measure Filters

Apply filters to a measure so it only aggregates matching rows. The `filters` property accepts a list of leaf filters and filter groups.

#### Single filter

```yaml
measures:
  Sales Profit Ratio:
    resultType: float
    aggregation: sum
    expression: '({[Sales].[Salesamount]} / {[Sales].[Salescosts]}) * 100'
    filters:
      - column:
          dataObject: Sales
          column: Salescosts
        operator: gt
        values:
      - dataType: float
        valueFloat: 100.00
```

#### Multiple filters with AND/OR logic

Use filter groups for boolean combinations:

```yaml
measures:
  Domestic Revenue:
    columns:
      - dataObject: Line Items
        column: Extended Price
    resultType: decimal
    aggregation: sum
    filters:
      - logic: or
        filters:
        - column:
            dataObject: Nations
            column: Name
          operator: equals
          values:
        - dataType: string
          valueString: UNITED STATES
        - column:
            dataObject: Nations
            column: Name
          operator: equals
          values:
        - dataType: string
          valueString: CANADA
```

#### Filter Group Properties

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `logic` | enum | `and` | `and` or `or` — how to combine child filters |
| `filters` | list | — | Child filters (leaf filters or nested filter groups) |
| `negated` | bool | `false` | Wrap the combined expression with `NOT` |

Multiple top-level filters are combined with **AND**. Filter groups and leaf filters can be mixed freely and nested recursively.

#### How Measure Filters Compile

Filtered measures compile to `CASE WHEN` inside the aggregate function. The implicit `ELSE NULL` is ignored by all aggregate functions (SUM, COUNT, AVG, etc.):

```sql
-- Unfiltered: SUM("extendedprice" * (1 - "discount"))
-- Filtered: SUM(CASE WHEN "returnflag" = 'R'
-- THEN "extendedprice" * (1 - "discount") END)
```

This works with all planners (star, CFL, cumulative, period-over-period) and all 10 dialects. Filtered measures can be combined with unfiltered measures in ratio metrics:

```yaml
metrics:
  Return Rate:
    expression: "{[Returned Revenue]} / {[Revenue]}"
```

### Empty-Set Values

An aggregate over no rows is NULL in standard SQL, and a filtered measure
reaches that state routinely — the group exists, the filter matches none of it.
Whether that should read as NULL or as zero is a modelling decision, and
engines do not agree on the default: ClickHouse answers `0` for an aggregate
over an empty row set where Postgres, DuckDB and the rest answer NULL.

`defaultValue` settles it in the model, on every dialect:

```yaml
measures:
  Returned Revenue:
    columns: [{dataObject: Returns, column: Amount}]
    aggregation: sum
    defaultValue: 0          # COALESCE(SUM(...), 0) — omit to keep NULL
    filters:
      - column: {dataObject: Returns, column: Status}
        operator: equals
        values: [{dataType: string, valueString: refunded}]
```

It wraps the aggregate rather than its input: `COALESCE(SUM(x), 0)` answers 0
when the aggregate saw nothing, where `SUM(COALESCE(x, 0))` would answer 0 for
a row whose value is missing — a different claim.

Reach for it especially on a measure used as a divisor. A NULL denominator
yields NULL, but a `0` denominator is a division-by-zero error on some engines,
so a metric over filtered measures is one empty group away from failing on one
engine and not another.

### LISTAGG Measures

Use `listagg` to concatenate column values into a delimited string. OrionBelt renders the correct SQL for each database dialect automatically.

```yaml
measures:
  Product Names:
    columns:
      - dataObject: Products
        column: Product Name
    resultType: string
    aggregation: listagg
    delimiter: ', '
    withinGroup:
      column:
        dataObject: Products
        column: Product Name
      order: ASC
```

The `delimiter` defaults to `","` if omitted. The `withinGroup` clause is optional and specifies ordering of the concatenated values.

With `distinct: true`, `withinGroup.column` must be the column the measure aggregates. SQL restricts a DISTINCT
aggregate's `ORDER BY` to expressions in its argument list — the engine sorts values it has already deduplicated,
so it cannot order them by something it collapsed away. Postgres, DuckDB and BigQuery all reject it (*"In a
DISTINCT aggregate, ORDER BY expressions must appear in the argument list"*). Model validation catches this up
front (`WITHIN_GROUP_NOT_IN_DISTINCT_ARGS`) rather than letting every query on the measure fail at execution
time. Order by the aggregated column, or drop `distinct: true` if the ordering matters more.

## Metrics

Metrics come in five types: **derived** (composite expression), **cumulative** (window function over a measure), **period-over-period** (time comparison), **window** (rank / lag / lead / ntile / first/last value — single-row window functions), and **reaggregate** (a measure aggregated at a finer grain, then aggregated again).

### Derived Metrics

A **derived metric** combines multiple measures into a KPI. The expression references measures by name using `{[Measure Name]}` template syntax.

```yaml
metrics:
  Revenue per Order:
    expression: '{[Revenue]} / {[Order Count]}'

  Net Revenue:
    expression: '{[Sales Amount]} - {[Return Amount]}'
```

All artefacts (data objects, dimensions, measures, metrics) have unique names. A `{[Name]}` placeholder must match one exactly — a measure, another derived metric, or a window metric. See [Metric Expression Placeholders](#metric-expression-placeholders) for what may be referenced where.

### Cumulative Metrics

A **cumulative metric** applies a window function to an existing measure, ordered by a time dimension. Four patterns are supported:

| Pattern | Configuration | SQL |
|---------|--------------|-----------|
| Running total | (default — no `window` or `grainToDate`) | `ROWS UNBOUNDED PRECEDING` |
| Rolling window | `window: N` | the N periods ending at each period: a self-join on `date_diff(grain, prior, current) <= N-1` |
| Grain-to-date | `grainToDate: month` | `PARTITION BY DATE_TRUNC('month', ...)` + unbounded |
| Fiscal year to date | `grainToDate: fiscal_year` (or `fiscal_quarter`) | `PARTITION BY` the [fiscal year](#fiscal-year) + unbounded |
| Rolling time span | `windowSpan: {count: 90, unit: day}` | the measure over its rows in the span ending at each period's end: a range join on the rows |

```yaml
metrics:
  # Running total (unbounded cumulative sum)
  Cumulative Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Date
    description: Running total of revenue

  # Rolling 7-period average
  7-Day Rolling Avg Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Date
    cumulativeType: avg
    window: 7

  # Month-to-Date (resets each month)
  MTD Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Date
    grainToDate: month

  # Year-to-Date (resets each year)
  YTD Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Date
    grainToDate: year

  # Rolling peak
  30-Day Peak Revenue:
    type: cumulative
    measure: Revenue
    timeDimension: Order Date
    cumulativeType: max
    window: 30

  # Distinct customers in the 90 days up to the end of each period
  Customers 90d:
    type: cumulative
    measure: Customer Count
    timeDimension: Order Date
    windowSpan: {count: 90, unit: day}
```

!!! tip "A rolling time span re-aggregates the rows"
 `window: N` combines the values the query computed per period: summed monthly distinct customers count a customer once for every month. `windowSpan: {count, unit}` instead evaluates the measure over its source rows whose time falls in the span ending at the end of each period: over `Order Month`, `{count: 90, unit: day}` for March reads the rows from 90 days before 1 April up to 31 March. Any aggregation is right: a distinct count counts a customer once in the span, an average weighs every row, `first` / `last` read the earliest or latest row, and the span need not be whole periods. `unit` is any time grain (`day`, `week`, `month`, ...). Time filters pick the periods shown and do not clip the span; every other filter applies to the rows, and other selected dimensions give each group its own window. `windowSpan` is exclusive with `window`, `grainToDate`, `cumulativeType` and `partitionBy`, and the query must select the time dimension, without `grouping: rollup` / `cube` (`WINDOW_SPAN_NOT_SUPPORTED`). A measure deduplicated per row of a join (a one-side measure read through a many-side join) is refused, as are a measure with a `filterContext` and a coalesce dimension beside it. The `measure` must be a measure: over a reaggregate metric, whose values exist only per period, the model does not load. With `fill: true`, an empty period reads the rows in its span like any other.

!!! note "Without the time dimension: as of one period"
 A query that does not select the `timeDimension` evaluates the metric *as of* one period, per group of its other dimensions: `Region, Revenue YTD` gives each region the year-to-date its row for that month would show with `Order Month` selected. The period is the one holding the query's [`asOf`](query-language.md#as-of-date-asof) date, or else the latest period with data under the query's filters, so a filter `Order Month < 2025-07-01` evaluates year-to-date as of June. A period without data of its own still reads the periods before it. Two cases still require the time dimension in the SELECT: `grouping: rollup` / `cube`, and another dimension over the same date column (`Order Year` beside a metric over `Order Month`).

!!! tip "Partition by dimension"
 A cumulative metric accumulates per group of the query's other selected dimensions: `Country, Order Month, Revenue YTD` gives each country its own year-to-date. Dimensions over the same date column at another grain (`Order Year` next to `Order Month`) do not partition. Add `partitionBy: [Country, ...]` for extra keys; every entry must be a model dimension present in the query's SELECT. A row whose date is NULL comes after every period on every engine: a running total there includes all of its group's periods, and a grain-to-date metric shows the row's own value, since no year or quarter holds it. See [Trend Analysis](trend-analysis.md#1-partitioned-rolling-windows) for worked examples.

!!! tip "Rolling windows count calendar periods"
 `window: N` reaches back N periods of the time dimension's grain, not N rows: over `Order Month`, `window: 3` for May reads March, April and May, also when one of them has no data. A period without data contributes nothing, so `cumulativeType: avg` averages the periods in the window that have data. A time dimension without a grain counts days. A row whose date is NULL has no periods before it and shows its own value. Under `grouping: rollup` / `cube` a rolling window still counts rows, since a subtotal row has no single group to read its periods from.

!!! warning "A cumulative sum adds up values per period"
 `cumulativeType` aggregates the measure's value for each period, so a `sum` equals the measure over the whole range only when the measure adds up across periods: a `sum` or a `count`. Summed monthly distinct customers count a customer once for every month they bought in, and summed monthly averages are not an average. Such a metric loads with a `NON_ADDITIVE_CUMULATIVE_SUM` warning when its measure aggregates with anything but `sum` or `count`, or aggregates distinct values. A column's `numClass` does not count: a non-additive price summed as `price * quantity` adds up. `avg`, `min` and `max` over the values per period are well defined (the average monthly distinct customers this year) and do not warn.

!!! tip "Time filters pick the periods shown"
 A filter on the time dimension, or on another dimension over the same date column (`Order Year` next to `Order Month`), selects which periods are *shown*; it does not cut what the metric reads. Filtered to March-April, `Revenue YTD` for March still includes January and February, and a running total still starts at the first period with data. The plain measures in the same query respect the filter as usual: a filter on a grained dimension admits whole periods ([Filtering a time-grained dimension](query-language.md#filtering-a-time-grained-dimension)), one on the date itself can end inside a period. A filter group counts when every filter in it is on that column, such as a date range written as one `and` group. Every other filter (another dimension, a group mixing columns, a static model filter) still limits the history. Period-over-period metrics follow the same rule: the first period shown compares with the one before it.

A cumulative metric's `measure` may also name a [reaggregate metric](#reaggregate-metrics): the running, grain-to-date or rolling window then runs over the reaggregate metric's finished values per period, after its two stages. Any other metric there is refused with `CUMULATIVE_MEASURE_ONLY`:

```yaml
metrics:
  Running Avg Customer Revenue:
    type: cumulative
    measure: Avg Revenue per Customer
    timeDimension: Order Month
    cumulativeType: sum
```

It reads past a filter on its time dimension as every cumulative metric does: shown from March, the running value still adds January and February, read from the reaggregate metric planned again without that filter. Its time dimension has to be selected (`CUMULATIVE_TIME_DIMENSION_NOT_IN_SELECT`); evaluating it as of one period is not available.

### Period-over-Period Metrics

A **period-over-period metric** compares a measure against a prior time period. The `expression` references the base measure, and the `periodOverPeriod` block configures how to shift time and compute the comparison.

```yaml
metrics:
  Revenue YoY Growth:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Date
      grain: month
      offset: -1
      offsetGrain: year
      comparison: percentChange

  Revenue MoM Diff:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Date
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
```

Four comparison modes are available:

| Comparison | Formula | Use case |
|------------|---------|----------|
| `percentChange` | `current / NULLIF(prev, 0) - 1` | YoY growth rate |
| `ratio` | `current / NULLIF(prev, 0)` | Current-to-previous ratio |
| `difference` | `current - prev` | Absolute change |
| `previousValue` | `prev` | Prior period value alongside current |

`percentChange` and `ratio` are true divisions on every dialect, like a formula's `/` (see [Division by Zero](#division-by-zero)): a month of 3 sales after one of 2 has a ratio of 1.5 on PostgreSQL and Dremio too, not the 1 their integer division gives.

!!! note "Time dimension requirement"
 The `timeDimension` must be included in the query's selected dimensions. All PoP metrics in a single query must share the same `timeDimension` and `grain`.

For a detailed guide on PoP metrics, including CTE architecture, filter push-down, and dialect-specific SQL examples, see the [Period-over-Period Metrics](period-over-period.md) guide.

### Window Metrics

A **window metric** wraps a single-row SQL window function — `RANK`, `DENSE_RANK`, `ROW_NUMBER`, `NTILE`, `LAG`, `LEAD`, `FIRST_VALUE`, `LAST_VALUE` — or a moving aggregate — `SUM`, `AVG`, `MIN`, `MAX`, `COUNT` over a `frame` of rows. Use `partitionBy:` to scope to subgroups and `orderDirection:` to flip ranking direction. A NULL is ordered last either way, on every database: a month without revenue ranks last, and a row without a date is no period before the first one.

```yaml
metrics:
  # Rank revenue within each quarter
  Revenue Rank by Quarter:
    type: window
    windowFunction: dense_rank
    measure: Revenue
    orderDirection: desc
    partitionBy: [Quarter]

  # Prior-month revenue side-by-side with the current row
  Revenue Prior Month:
    type: window
    windowFunction: lag
    measure: Revenue
    offset: 1
    timeDimension: Order Date
    partitionBy: [Country]

  # Quartile bucket
  Revenue Quartile:
    type: window
    windowFunction: ntile
    measure: Revenue
    buckets: 4
    partitionBy: [Year]

  # Three-row moving average: this row and the two before it in time
  Revenue Moving Avg 3:
    type: window
    windowFunction: avg
    measure: Revenue
    timeDimension: Order Date
    frame: {preceding: 2}
```

!!! tip "Rows, not calendar periods"
    A `frame` counts the rows the query returns, ordered by `timeDimension` (required, selected) ascending, per group of the query's other dimensions and `partitionBy`: a month with no rows is not in the frame, where a cumulative metric's `window: 3` counts three calendar months. The frame is required for `sum`, `avg`, `min`, `max` and `count` and refused for the other functions, which also means no `offset`, `buckets`, `defaultValue` or `orderDirection` beside it. It is refused with ROLLUP / CUBE (`WINDOW_FRAME_NOT_SUPPORTED`) and, like every window metric, with `fill`.

Window metrics compose freely with derived metrics — `expression: '{[Revenue]} - {[Revenue Prior Month]}'` yields a MoM delta without writing any SQL.

A window metric's `measure` may also name a [reaggregate metric](#reaggregate-metrics): the window then runs over the reaggregate metric's finished values, after its two stages, so a prior month's or a rank of the average customer's revenue reads the same numbers that metric shows. Any other metric there is refused with `WINDOW_MEASURE_ONLY`:

```yaml
metrics:
  Avg Customer Revenue Prior Month:
    type: window
    windowFunction: lag
    measure: Avg Revenue per Customer
    offset: 1
    timeDimension: Order Month

  Avg Customer Revenue MoM:
    expression: '{[Avg Revenue per Customer]} - {[Avg Customer Revenue Prior Month]}'
```

The reaggregate metric need not be selected, and a formula reading such a window (here the MoM change) is computed over the finished rows too, with any other measures or window metrics it reads. As for every window metric, the window sees the rows the query returns: a `where` that removes January leaves February with no prior month. See [Trend Analysis](trend-analysis.md#2-window-metrics-rank-lag-lead-ntile-firstlast-value) for the full feature surface, validation rules, and dialect coverage.

### Reaggregate Metrics

A **reaggregate metric** answers questions such as "average revenue per customer, by country": a measure is aggregated at a finer grain than the query asks for, and those values are aggregated again to the query's grain.

```yaml
metrics:
  Avg Revenue per Customer:
    type: reaggregate
    measure: Revenue          # stage 1: an existing measure, unchanged
    per: [Customer]           # dimensions added to the query's grain for stage 1
    aggregation: avg          # stage 2: sum | avg | min | max | count | median | percentile_cont | percentile_disc | first | last

  Avg Orders per Customer:
    type: reaggregate
    measure: Orders Count     # a synthesized count works as-is
    per: [Customer]
    aggregation: avg

  Best Customer Revenue:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: max

  Active Customers:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: count
```

With `Country` in the query, `Avg Revenue per Customer` is computed in two stages:

| Stage | Computes | Grouped by |
|-------|----------|------------|
| 1 | `Revenue`, exactly as the measure is defined (its filters, anchor, type, `total`, `grain`, `filterContext` and deduplication apply) | the query's dimensions plus `per`: `Country, Customer` |
| 2 | `avg` over the stage-1 values | the query's dimensions: `Country` |

Each customer counts once in the average, however many orders they placed, so it differs from a row-weighted average. The stages compile into CTEs that join back to the query's rows on its dimensions, NULL values included. Without dimensions, stage 2 is one row.

A `per` entry can name a time bucket, also of a date the query groups by at a coarser grain:

```yaml
metrics:
  Avg Daily Revenue:
    type: reaggregate
    measure: Revenue
    per: ['Order Date:day']
    aggregation: avg
```

By `Order Date:month`, stage 1 groups by month and day and stage 2 averages the daily totals within each month. Only days with orders count: a month with ten trading days averages ten values. A `per` bucket that does not nest in the query's is still split by it: under `Order Date:week`, a `per` of `'Order Date:month'` takes a week that crosses a month boundary as two values.

!!! note "Which groups are counted"
    Stage 1 groups the rows that reach the measure after the query's `where`, so a customer without orders in the filtered range is not part of the average, and `count` counts customers with a non-NULL stage-1 value. A query's `having` on the metric filters the final rows, like any metric; the metric's own `having` (below) filters the stage-1 groups. To count every customer, buyers or not, take the population from the dimension (below).

`population: dimension` takes the stage-1 groups from the `per` dimensions themselves, every member of them, instead of the groups the measure has rows for:

```yaml
measures:
  Revenue or Zero:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
    defaultValue: 0

metrics:
  Avg Revenue per Customer (all):
    type: reaggregate
    measure: Revenue or Zero
    per: [Customer]
    aggregation: avg
    population: dimension
```

By `Country`, stage 1 lists every customer of each country from the customer data object, joins each to its revenue, and stage 2 averages over all of them: a customer without orders counts as 0. A member without rows takes the measure's `defaultValue`, or 0 for a `count` / `count_distinct` measure, which is what a count reports over no rows; without either it is NULL, which `avg`, `sum`, `min`, `max` and `count` skip, so the default is what brings a non-buyer into an average. With `aggregation: count` it counts every member.

- Each `per` entry is a plain dimension of its own data object: no time grain, written (`'Order Date:month'`) or declared (`timeGrain`), and no `via` role reached through a fact, since a period or a role has no table of members (`REAGGREGATE_POPULATION_PER`; so is a cumulative `measure`, whose `per` is its time dimension). One of the `per` dimensions' data objects has to reach the others' along the joins; the members are listed from it also when the query already groups by that dimension.
- A query dimension either describes the members, reached from that data object as a customer's country is, or reads none of the members' data objects, as an order month does. The members are crossed with the second kind, its values the ones the facts have after the query's filters: by `Order Month`, every customer counts in every month with orders, one without orders in a month with the default value. A dimension reading both, such as a customer column computed from the orders, or a role (`via`), is refused (`REAGGREGATE_POPULATION_GROUPING` at compile time): a dimension, of the query or in `per`, counts with every data object its computed column reads, and a `per` dimension has to describe the members.
- A query filter limits the members when every column it tests is on the members' data objects (`Country = Germany`); a filter on the facts (an order date range) limits the measure, not who counts, so a customer without orders in the range counts with the default value. Each condition of an `and` group stands alone, so the member conditions in it apply; an `or` or negated group mixing both is all or nothing, and does not limit the members. An `exists` / `nonexists` filter limits them only when its subquery and its filters read the members' data objects too: "has orders" tests the facts. A computed column counts with every data object its expression reads, so a client column computed from the sales is a fact condition.
- `having` is refused (`REAGGREGATE_POPULATION_HAVING`): a member it removed would come back with the default value. Filter the members with the query instead.
- `carryForward: true` gives a member with no row in a period its latest earlier value instead of the default; see [Semi-additive measures](#semi-additive-measures).
- Facts that belong to no member keep a group of their own: by `Region`, the orders of customers without a region (and of orders without a customer) are the NULL region, with their own values, so the rows add up to the whole; with `carryForward` its balances are carried like a member's, also past the query's date filter. A filter on the member columns removes the group like any other, from the members and the facts alike: `{field: Region, op: set}`.
- Every member is a row of the query too: by `Country`, a country whose customers have no orders at all; by `Customer` and `Order Month`, every customer in every month with orders. Another measure selected beside the metric reports there what it does over no rows: its `defaultValue`, 0 for a count, otherwise NULL (a `total` or `grain` measure too), and a derived metric its expression over those. A cumulative metric over a selected time dimension reads its window as of the row, as with [`fill`](query-language.md#filling-empty-periods-fill): a customer with orders in January has its January running total in March too, one without earlier orders none (0 for a count). Without its time dimension selected, it reads its value as of the query's period, as the member's row would with data: a customer without orders in a March-filtered query still has its January running total. A window or period-over-period metric is NULL there. The query's `having` filters these rows like any other.

#### Semi-additive measures

A balance, an inventory level or a headcount adds up across accounts but not across time: the total balance for a month is the sum over accounts of each one's last balance in the month, not the sum of every snapshot. That is a [`last` measure](#first-and-last) reaggregated with `sum` per account:

```yaml
measures:
  Last Balance:
    columns: [{dataObject: Snapshots, column: Balance}]
    aggregation: last
    withinGroup:
      column: {dataObject: Snapshots, column: Snapshot Date}

metrics:
  Closing Balance:
    type: reaggregate
    measure: Last Balance
    per: [Account]
    aggregation: sum
```

By month, stage 1 takes each account's last balance in the month and stage 2 adds them up; by branch and quarter, each account's last balance in the quarter, summed per branch. `first` instead of `last` gives the opening balance, and `aggregation: avg` over the same stage 1 the average closing balance per account. The average daily total over a period is the other common form: a `sum` measure reaggregated with `avg` per `'Snapshot Date:day'`.

- Two snapshots of one account at the same last time are a tie, which `last` resolves to the greater value.
- Not on MySQL or Dremio, as for `first` / `last`.

As written, an account with no snapshot in a period contributes nothing to it. That fits a snapshot table with a row per account and period. For sparse snapshots, where an account has a row only when its balance changes, `carryForward` carries each account's balance into the periods it has no snapshot in:

```yaml
metrics:
  Closing Balance:
    type: reaggregate
    measure: Last Balance
    per: [Account]
    aggregation: sum
    population: dimension
    carryForward: true
```

By `Snapshot Date:month`, stage 1 lists every account in every month with snapshots (see [`population: dimension`](#reaggregate-metrics)), and an account with no snapshot in a month takes its balance from its latest earlier month with one. An account with no earlier snapshot takes the measure's `defaultValue`, or NULL.

- `carryForward` needs `population: dimension` (`REAGGREGATE_CARRY_FORWARD_POPULATION`): carrying needs a row for every account in every period, which only the members have.
- The periods are the query's dimensions on one date: a grain (`Snapshot Date:month`), or a date or timestamp dimension; grains of one date order coarsest first. Two different dates are refused (`REAGGREGATE_CARRY_FORWARD_AXIS`). Another period, such as a product, keeps balances of its own: an account's balance in a product carries only that product's snapshots. Without a date in the query there is one period and nothing to carry.
- A filter on the date limits the periods shown, not the snapshots read: from February on, February still carries an account's January balance, as a cumulative metric reads the months before its first.
- The periods are the ones with any snapshot after the filters, so a month with no snapshot from any account is not a row. Every account, and every branch with accounts, is a row in each of them: by account and month, an account's balance in a month without its own snapshot is its carried one.
- A value is a period's measure: one whose measure is NULL carries the one before it.
- It works on every engine (a running count and a `MAX` over each run, not `IGNORE NULLS`); the `last` measure is what MySQL and Dremio refuse, and a `max` or `sum` measure carries there too.

The metric's `having` keeps only the stage-1 groups that meet every condition, each over a measure at the query's dimensions plus `per`:

```yaml
metrics:
  Avg Revenue per Repeat Customer:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
    having:
      - field: Orders Count
        op: ">"
        value: 5
```

By `Country`, stage 1 computes revenue and the order count per country and customer, keeps the customers with more than five orders, and stage 2 averages their revenue. The condition's measure need not be the metric's own; it is computed in stage 1 and not returned. A country with no customer left has NULL, or 0 for `count`.

A reaggregate metric over another one adds a stage. Its stage 1 is the inner metric, computed as a query at the query's dimensions plus the outer `per` would compute it, in its own two stages:

```yaml
metrics:
  Peak Month Avg Customer:
    type: reaggregate
    measure: Avg Revenue per Customer
    per: ['Order Date:month']
    aggregation: max
```

By `Country`, this averages revenue per customer within each country and month, then takes each country's best month.

!!! tip "Composes like a measure"
    A reaggregate metric can be selected beside any other measure or metric (other facts, totals and grain overrides, filterContext, cumulative, period-over-period and window metrics), used in `having` and `orderBy`, referenced from a derived metric: `expression: '{[Avg Revenue per Customer]} / {[Revenue]}'`, and named as a [window](#window-metrics) or [cumulative](#cumulative-metrics) metric's `measure`.

Rules:

- `measure` names a measure, another reaggregate metric, or a cumulative metric; any other metric is refused (`REAGGREGATE_MEASURE_ONLY`), and so is a chain that leads back to itself, through reaggregate and cumulative metrics alike (`REAGGREGATE_CYCLE`). Over a cumulative metric, `per` has to name its `timeDimension` (`REAGGREGATE_CUMULATIVE_TIME_DIMENSION`), so stage 1 holds one running value per period: `measure: YTD Revenue`, `per: [Order Month]`, `aggregation: avg` is the average month-end year-to-date, and `last` the year-end one. The cumulative reads past a time filter as always; an `avg` over a running average is an average of averages (`REAGGREGATE_AVG_OF_AVG`), over a running sum it is not. A measure with `total`, `grain` or `filterContext` is allowed, and is computed as a query at the stage-1 grouping would compute it: a `total` is over every stage-1 row, a `grain` override is relative to the stage-1 dimensions, and a `filterContext` changes the query's `where` for stage 1. A `grain` with `mode: FIXED` has to be covered by the query's dimensions plus `per`, as in any query (`GRAIN_NOT_SUBSET`, prefixed with the stage it was raised in).
- `first` / `last` take the value of the earliest / latest stage-1 group, ordered by the one time dimension in `per`: an entry with a grain (`'Order Date:month'`), a dimension that declares a `timeGrain`, or a date or timestamp dimension. None or several is `REAGGREGATE_ORDER_KEY`. A closing value per year:

    ```yaml
    Year-End Active Customers:
      type: reaggregate
      measure: Active Customers
      per: ['Order Date:month']
      aggregation: last
    ```

    By year, each year's last month with data (its value, not the year's). Groups whose value is NULL are skipped, and a tie on the time key (other `per` entries beside it) goes to the greatest value for `last`, the least for `first`, as for the [`first` / `last` measures](#first-and-last). When the query already groups as finely as the time entry (by month here), each group has one value, the measure's. Not on MySQL or Dremio.
- `having` is a list of conditions, all of which a stage-1 group has to meet. Each takes a query filter's `field`, `op` and `value` (any operator but `exists` / `nonexists`), and `field` names a measure, a synthesized count included: a metric is refused (`REAGGREGATE_HAVING_MEASURE_ONLY`), an unknown name is `UNKNOWN_MEASURE`. Metrics that differ only in their `aggregation` share stage 1 when their `having` is the same too.
- `per` lists model dimensions (`REAGGREGATE_UNKNOWN_DIMENSION`), each optionally at a time grain (`'Order Date:day'`); a bare name groups by the dimension's declared `timeGrain`. The grain needs a date-bearing column and a `resultType` that can hold the bucket, as in a query.
- If every `per` dimension is already in the query, at its grain or a finer one, each group has one stage-1 value; the query compiles with a `REAGGREGATE_NO_OP` warning. Not with `population: dimension`: the metric then lists every member, those without rows too, so it is no no-op.
- An average of averages is refused (`REAGGREGATE_AVG_OF_AVG`): `aggregation: avg` over a measure with `aggregation: avg`, over a reaggregate metric with `aggregation: avg`, or over a `min`, `max`, `median`, `percentile_cont` or `percentile_disc` reaggregate metric of either, which picks one of those averages (or a point between two). Each group would count alike however many rows its average covers. A `sum` or `count` over averages is no longer an average, so `avg` over it is allowed, as are `sum`, `min`, `max`, `count`, `median` and the percentiles over an average. To average over the finer groups instead, name both dimensions in one `per`.
- Result type: `avg` returns the model's default numeric type and is exact over integer values on every dialect; `count` returns a big integer; `sum`, `min` and `max` keep the measure's type; `median` is the exact, continuous median of the stage-1 values (the mean of the two middle ones for an even count), typed as a `median` measure is on each dialect (see [Dialects](dialects.md#median)); `percentile_cont` and `percentile_disc` take `percentile:` as the measure aggregations do and are typed as they are. A declared `dataType` wins.
- Not available: `grouping: rollup` / `cube` (`REAGGREGATE_WITH_ROLLUP`), since each subtotal row needs a first stage of its own. A derived metric that combines a reaggregate metric with a total, grain override, filterContext, cumulative or period-over-period component in one formula, or with a window over anything but a reaggregate metric (`REAGGREGATE_COMBINATION_NOT_SUPPORTED`); select those metrics side by side instead. A window metric over a reaggregate metric is available, and so is a formula reading one; see [Window Metrics](#window-metrics). So is a [cumulative metric](#cumulative-metrics) over one.

### Metric Properties

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `type` | `"derived"` \| `"cumulative"` \| `"period_over_period"` \| `"window"` \| `"reaggregate"` | `"derived"` | Metric category |
| `expression` | string | — | Expression with `{[Measure Name]}` placeholders (required for derived and period_over_period) |
| `measure` | string | — | Name of base measure (required for cumulative, window and reaggregate; a reaggregate metric may name another reaggregate metric) |
| `timeDimension` | string | — | Dimension used for ordering (required for cumulative and for lag/lead window metrics) |
| `cumulativeType` | `"sum"` \| `"avg"` \| `"min"` \| `"max"` \| `"count"` | `"sum"` | Window aggregation function |
| `window` | integer | — | Rolling window size in periods of the time dimension's grain, counted on the calendar (mutually exclusive with `grainToDate`) |
| `grainToDate` | `"year"` \| `"quarter"` \| `"month"` \| `"week"` | — | Reset boundary (mutually exclusive with `window`) |
| `partitionBy` | list | `[]` | Dimensions used as `PARTITION BY` keys for cumulative or window metrics. Each entry must be a model dimension in the query's SELECT. Cumulative metrics are also partitioned by the query's other dimensions. |
| `per` | list | — | Dimensions added to the query's grain for the first stage (required for reaggregate) |
| `aggregation` | `"sum"` \| `"avg"` \| `"min"` \| `"max"` \| `"count"` \| `"median"` \| `"percentile_cont"` \| `"percentile_disc"` \| `"first"` \| `"last"` | — | Second-stage aggregation (required for reaggregate) |
| `percentile` | number | — | Fraction of a `percentile_cont` / `percentile_disc` second stage, between 0 and 1 exclusive (reaggregate only) |
| `having` | list | — | Conditions (`field`, `op`, `value`) over measures that each stage-1 group has to meet (reaggregate only) |
| `population` | `"facts"` \| `"dimension"` | `"facts"` | Where the stage-1 groups come from: the measure's rows, or every member of the `per` dimensions (reaggregate only) |
| `carryForward` | boolean | `false` | With `population: dimension`, a member with no row in a period takes its latest earlier value: a balance carried between snapshots (reaggregate only; see [Semi-additive measures](#semi-additive-measures)) |
| `periodOverPeriod` | object | — | Period-over-period configuration (required for period_over_period) |
| `windowFunction` | `"rank"` \| `"dense_rank"` \| `"row_number"` \| `"ntile"` \| `"lag"` \| `"lead"` \| `"first_value"` \| `"last_value"` \| `"sum"` \| `"avg"` \| `"min"` \| `"max"` \| `"count"` | — | Window function family (required for window metrics) |
| `frame` | `{preceding: N}` | — | Rows before the current one a `sum` / `avg` / `min` / `max` / `count` window metric aggregates over, N >= 1 (required for those, refused otherwise) |
| `offset` | integer | — | Row offset for `lag` / `lead` (>= 1) |
| `buckets` | integer | — | Bucket count for `ntile` (>= 2) |
| `orderDirection` | `"asc"` \| `"desc"` | `"desc"` | Window `ORDER BY` direction |
| `defaultValue` | scalar | — | Default value for `lag` / `lead` when the offset row is absent |
| `dataType` | string | — | OBML data type (e.g. `decimal(18, 4)`). Overrides automatic type inference for CAST wrapping. |
| `description` | string | — | Business description |
| `format` | string | — | Display format pattern (e.g. `#,##0.00`, `0.00%`) |
| `synonyms` | list | — | Alternative names or terms (LLM hints) |
| `owner` | string | — | Responsible team or person |
| `externalConceptMappings` | list | — | Links to concepts in an external ontology; see [External Concept Mappings](concept-mappings.md) |

### Metric Expression Placeholders

| Placeholder | Resolves to |
|-------------|-------------|
| `{[Measure Name]}` | Named reference to any defined measure, or to another derived, window or reaggregate metric (derived metrics only) |

A metric expression may reference another **derived** metric, at any depth, so a
KPI can be named once and reused:

```yaml
metrics:
  Margin:
    expression: '{[Revenue]} - {[Total Cost]}'
  Margin Pct:
    expression: '{[Margin]} / {[Revenue]}'
```

The planner expands the inner metric in place, down to real aggregates, so
`Margin Pct` compiles exactly as if its formula had been written out in full.

!!! warning "Cumulative and period-over-period metrics do not nest"
    Referencing a **cumulative** or **period-over-period** metric from another
    metric is rejected at model load with `UNSUPPORTED_METRIC_REF`. Those are
    computed by their own wrapper, which only runs when the metric carrying the
    feature is selected directly, so wrapping one in a derived metric would
    skip the wrapper and leave its placeholder in the SQL as a bare column name
    no engine can bind. Reference the base measure instead.

    A **window** metric is the exception (`'{[Revenue]} - {[Revenue Prior
    Month]}'`): the window wrapper follows derived references and projects the
    window metric's base measure as a column of its base CTE.

## Data Types & Numerical Precision

OrionBelt automatically wraps aggregate expressions with `CAST` to ensure consistent numerical precision across dialects. Each measure and metric resolves to an **OBML data type** that maps to the appropriate SQL type per dialect.

### OBML Data Types

| Type | Example | Description |
|------|---------|-------------|
| `decimal(p, s)` | `decimal(18, 2)` | Fixed-point numeric with precision and scale |
| `bigint` | — | 64-bit integer |
| `integer` | — | 32-bit integer |
| `double` | — | 64-bit floating point |
| `date` | — | Calendar date |
| `timestamp` | — | Date and time with timezone |
| `time` | — | Time of day |
| `string` | — | Text |
| `boolean` | — | True/false |

### Type Resolution Order

The effective data type for a measure or metric is resolved in this order (first match wins):

1. **Explicit declaration** — `dataType` on the measure or metric
2. **Structural inference** — COUNT/COUNT_DISTINCT → `bigint`; a SUM/AVG measure whose `resultType` is `float` → `double`, unless `settings.defaultNumericDataType` is set or its `float` columns are fixed-point (see below); division in expression → `decimal(18, 6)`; a measure whose `resultType` is `int`, declared or [inferred](#inferred-result-type) from an `int` column, aggregated with SUM → `bigint`
3. **Model-level default** — `settings.defaultNumericDataType`
4. **Built-in default** — `decimal(18, 2)` for SUM/AVG aggregations

!!! note "`float` is a float, `decimal` is exact"

    A SUM or AVG measure declaring `resultType: float` returns the engine's
    `double`: an average of 1, 1, 1 and 1.25 is 1.0625, where the
    `decimal(18, 2)` default rounded it to 1.06. A double is not exact,
    so declare money measures `resultType: decimal`, which keeps the
    exact defaults above.

    Three things keep a `float` measure exact anyway: its own `dataType`,
    `settings.defaultNumericDataType`, and fixed-point columns. A `float`
    measure whose `float` columns all declare `sqlPrecision` and `sqlScale`
    gets the decimal default, the way models described a money column
    before OBML had `decimal`. Every result surface (Arrow Flight SQL, the
    PostgreSQL wire catalog, the REST type hints) advertises the type the
    measure is cast to.

Pass-through (no CAST emitted): `min`, `max`, `any_value`, `median`, `mode`, `listagg`.

!!! note "A column declared wider than the default"

    The built-in default carries 16 integer digits. If a column declares both
    `sqlPrecision` and `sqlScale`, and that width holds more integer digits
    than the default, the inferred type widens to fit - the precision moves,
    the scale stays, since the scale is the rounding the model asked for.

    ```yaml
    Wide: {code: amt, abstractType: float, sqlPrecision: 38, sqlScale: 15}
    # a SUM over this emits DECIMAL(25, 2), not DECIMAL(18, 2)
    ```

    Both halves are required. `sqlPrecision` alone says nothing about scale,
    and assuming zero there rounds every row before the aggregate sees it.

    An **undeclared** column cannot be widened, because nothing in the model
    says how large its values are. A total that outgrows `decimal(18, 2)` then
    fails on PostgreSQL, DuckDB and ClickHouse. It does not fail on MySQL,
    whose casts carry 38 digits precisely because it would otherwise saturate
    rather than refuse (see [Numeric Overflow](#numeric-overflow)) - so a model
    that only ever runs there will not notice. Declare the column width, or pin
    the measure's `dataType`, if your totals can reach 16 digits.

!!! note "Large integer measures"

    The built-in default holds only 16 integer digits, but a 64-bit column
    needs 19. Left to default, `SUM` over a `BIGINT` produced a value the
    engine computed correctly and then failed to cast, so the query errored on
    a perfectly legal figure. A measure whose `resultType` is `int`, declared
    or inferred from an `int` column, therefore infers `bigint` for `SUM`.

    **On two engines the sum itself is rewritten**, because their accumulator
    is 64-bit and *wraps* rather than overflowing. Measured on two rows of
    `9000000000000000000`, ClickHouse and Dremio both returned
    `-446744073709551616`, a negative total from two positive rows, where
    DuckDB, PostgreSQL, BigQuery and Databricks raise and Snowflake answers
    exactly. No output type repairs that: `sumWithOverflow` gives the same
    value on ClickHouse, and so does casting the result to `DECIMAL(38, 0)`,
    because the accumulator has already wrapped. So the **argument** is widened
    instead, and the result carries `decimal(38, 0)`. It is on SQL Server too,
    whose own `SUM` of an `INT` is an `INT` and raises past 2,147,483,647:

    | dialect | `SUM` over a 64-bit measure |
    | --- | --- |
    | ClickHouse | `SUM(toDecimal128(x, 0))` |
    | Dremio, SQL Server | `SUM(CAST(x AS DECIMAL(38, 0)))` |
    | everyone else | plain `SUM`, cast to `bigint` |

    Only a `resultType` of `int` is rewritten, and only a plain `SUM`. A windowed sum
    inside a cumulative or period-over-period metric keeps the engine's own
    behaviour; the measure it aggregates is already rewritten inside the CTE,
    which is where the accumulation over rows happens.

    **`AVG` over an integer measure is rewritten** on the engines that need
    it, rather than widened. See the note below for which, and why the
    distinction matters.

!!! note "`AVG` above ~15 significant digits"

    `AVG` is a floating-point aggregate on several engines **whatever the
    input type**, so it drifts once the average passes a `double` mantissa.
    This is not limited to integer columns: a wide `DECIMAL` measure drifts
    too. On DuckDB, averaging `9223372036854775807.12` and `...807.24` returns
    `9.223372036854776e+18` rather than `9223372036854775807.18`, while `SUM`
    over the same column stays exact - see
    [duckdb/duckdb#6829](https://github.com/duckdb/duckdb/issues/6829), closed
    as not planned.

    Because the loss is inside the aggregate, no output type repairs it. A
    measure declaring `resultType: int` therefore has its **expression**
    rewritten into an exact form, by whichever route the engine offers:

    | dialect | `AVG` over a 64-bit value | what OBSL emits |
    | --- | --- | --- |
    | PostgreSQL, MySQL, Snowflake | already exact | plain `AVG`, widened result type |
    | BigQuery | FLOAT64, drifts | `AVG(CAST(x AS NUMERIC))`, BIGNUMERIC above scale 9 |
    | Dremio, Databricks | drift | `CAST(SUM(CAST(x AS DECIMAL(38, 0))) AS DECIMAL(38, s)) / COUNT(x)` |
    | ClickHouse | Float64, drifts | `divideDecimal(SUM(toDecimal128(x, 0)), toDecimal128(COUNT(x), 0), s)`, guarded against a zero count |
    | SQL Server | cut to a whole number | `AVG(CAST(x AS DECIMAL(38, s + 1)))`, rounded to `s` places by the measure's type |
    | DuckDB | DOUBLE, drifts | `(2 * (SUM(x) * 10^s) + SIGN(SUM(x)) * COUNT(x)) // (2 * COUNT(x)) * 10^-s`, guarded against a zero count - no exact *division* exists there, so the average is assembled from integer arithmetic |

    **The inner cast is the load-bearing part** of the Dremio and Databricks
    form, and of the ClickHouse one. `SUM` over a 64-bit column accumulates in
    64 bits, so widening afterwards only widens a number that has already
    overflowed: two rows of 9000000000000000000 summed to
    -446744073709551616 on Dremio and ClickHouse, silently, and raise
    `ARITHMETIC_OVERFLOW` on Databricks. Casting the argument first is what
    makes the running total exact. A plain `SUM` measure meets the same
    accumulator and is rewritten the same way - see the note above.

    The divisor is also NULLIF-guarded, as every division is - see
    [Division by Zero](#division-by-zero) above.

    **The result type is widened wherever the average is exact**, whether it
    got there natively or by rewrite, since an exact average the declared type
    cannot hold is no better than an inexact one. `decimal(18, 2)` carries 16
    integer digits and a 64-bit value needs 19. Measured, the default made
    PostgreSQL raise and MySQL return `9999999999999999.99` for a true
    `1000000000000000003` - a saturated cast, which its widened cast now holds
    (see [Numeric Overflow](#numeric-overflow)), but the widened *result type*
    is what keeps the exact average on the other engines. An explicit
    `dataType` is respected as declared.


    **DuckDB is the awkward one**, and is exact now too. Every division there
    returns `DOUBLE` — decimal over decimal, `SUM`/`COUNT` with either operand
    cast, `AVG` over a cast input — so there is nothing exact to divide *with*.
    Its integer arithmetic is exact, though, so the average is assembled rather
    than divided: scale the sum by `10^s`, take the rounded quotient with `//`,
    and put the scale back by *multiplying* by a decimal constant, since
    dividing by `10^s` would go back to floating point.

    ```sql
    CASE WHEN COUNT(qty) = 0 THEN NULL ELSE
      (2 * (SUM(qty) * 100) + SIGN(SUM(qty)) * COUNT(qty)) // (2 * COUNT(qty))
        * CAST(0.01 AS DECIMAL(3, 2))
    END
    ```

    Ties go **away from zero**, which is what `round` pins and what the engines
    that were already exact answer: measured against PostgreSQL at `2.365` and
    `-2.365`, all three say 2.37 and -2.37. The remaining limit is loud rather
    than quiet: `2 * SUM * 10^s` has to fit 128 bits, so a total beyond about
    8.5x10^35 at scale 2 raises rather than drifting.

    Only integer-sourced measures are rewritten. A `float` measure keeps the
    plain `AVG` everywhere: BigQuery's `NUMERIC` is (38, 9), so casting a float
    column with more decimals would trade one silent error for another.

### Division by Zero

**A zero divisor yields NULL, on every dialect.** Every division OBSL compiles
gets its divisor wrapped in `NULLIF(..., 0)` - in a metric expression, in a
measure expression, and in the divisions OBSL generates itself (such as an
`AVG` with `total: true`).

This exists because the engines disagree completely. Measured on
`SUM(amt) / SUM(qty)` with a zero divisor:

| dialect | without the guard |
| --- | --- |
| DuckDB | `inf` |
| MySQL | `NULL` |
| PostgreSQL | raises `division by zero` |
| BigQuery | raises `400 division by zero` |
| ClickHouse | raises code 153 |

The same model and the same query would otherwise return a number on one
warehouse, NULL on another, and fail outright on three. NULL was chosen because
it reads naturally as "no value" in a BI tool, it matches what MySQL already
did, and it removes DuckDB's `inf` - the only outcome that can flow on into
downstream aggregation and formatting rather than stopping.

Division is also a true division on every dialect. PostgreSQL and Dremio divide
two integers as integers, so a count over 4 was 0 there, not 0.25, and Dremio's
`SUM` of an integer column stays one too. Their dividend is promoted first, which
makes an integer an exact decimal and leaves a double or a decimal at its own type
and precision: times `1.0` on PostgreSQL, and through `COALESCE` with a
`DECIMAL(1, 1)` NULL on Dremio, where any arithmetic takes scale from a decimal of
precision 38. Integer division is `div(a, b)`.

A literal divisor that is plainly not zero is left unwrapped:

```yaml
Halved:
  expression: "{[S].[Amt]} / 2"     # emits  amt / 2, no guard
Rate:
  expression: "{[S].[Amt]} / {[S].[Qty]}"   # emits  amt / NULLIF(qty, 0)
```

!!! note "Named division functions follow the same rule"

    The two catalog functions that divide internally are covered too, each by
    its own entry rather than by this one:

    - `div(a, b)` yields NULL when `b` is zero.
    - `log(base, x)` yields NULL outside its domain: a base of 0 or 1, or a
      value of 0 or less. A base of 1 is the subtle case, since `LOG10(1)` is
      zero and two dialects rewrite the call as `log10(x) / log10(base)`.

    They needed pinning for the same reason the operator did. Measured, `div(7,
    0)` returned NULL on two engines and raised on four, and `log` outside its
    domain had four different answers - including `inf`, `-0.0`, `-inf` and
    `nan` on ClickHouse, which is the silent case NULL exists to remove.

### Numeric Overflow

**A value that outgrows its type is an error on every engine but MySQL, which
returns a wrong number instead, and Dremio, where OBSL tests it.** Measured on
the same measure over the same data, a true total of `100000000000000000` under
`dataType: "decimal(18, 2)"`:

| dialect | result |
| --- | --- |
| DuckDB | raises `Conversion Error` |
| PostgreSQL | raises `numeric field overflow` |
| ClickHouse | raises code 407 |
| Snowflake | raises |
| Databricks | raises |
| SQL Server | raises error 8115, `Arithmetic overflow error` |
| BigQuery | `100000000000000000` - its `NUMERIC` is (38, 9), so the value fits |
| MySQL | `9999999999999999.99` - saturated |
| Dremio | `0.00` from the engine's own cast; now raises `OBSL: a value past DECIMAL(18, 2)` |

MySQL attaches warning 1264 to that row, but a warning is not an error and no
driver on this stack surfaces one, so what reaches a dashboard is a plausible
wrong number. No session setting changes it: `STRICT_ALL_TABLES`,
`STRICT_TRANS_TABLES` and `TRADITIONAL` all saturate exactly as the default
does, because those modes govern writes rather than a `SELECT`-time `CAST`.

So on MySQL a measure's decimal cast is widened to at least 38 digits, and the
overflow stops being reachable rather than being caught:

```sql
CAST(SUM(`s`.`amt`) AS DECIMAL(38, 2))   -- MySQL; DECIMAL(18, 2) elsewhere
```

Only the **precision** moves. The scale is what shapes the value and is carried
through exactly as declared, so `decimal(18, 2)` still rounds to two places and
only stops refusing totals the source holds legally. A model that declares more
than 38 keeps what it declared.

38 and no further, though MySQL itself allows 65: it is what every other
supported engine accepts, so a value MySQL now returns is one a portable model
could have carried anyway. Widening to 65 would let this one engine answer
where the other seven cannot, which reverses the divergence rather than
removing it.

Dremio casts a value past a decimal's integer digits to 0, from a decimal, a
double, an integer or a string alike, and raises no warning. Widening its cast
as MySQL's would cost places instead: past 38 digits Dremio cuts the scale of a
product or quotient, so `cast(x, 'decimal(18, 12)') * 1.0` of `1e-11` read `0`.
So on Dremio the cast keeps its declared type, and a cast that comes back 0 for
a value of at least one unit of the type's last place fails the query with
`OBSL: a value past DECIMAL(18, 2)`, a string Dremio cannot cast to an integer.
The cast is Dremio's own, so it fits exactly where Dremio holds the value, 38
digits included (`decimal(38, 38)` holds no 1), and the value is compared as a
double, which holds anything. Dremio's planner casts a constant itself, to the
true value rather than 0, so the value is also compared with the type's bound
at 38 digits, which the planner computes exactly:

```sql
CASE WHEN CAST(CASE WHEN CAST(SUM("s"."amt") AS DECIMAL(18, 2)) = 0
                     AND ABS(CAST(SUM("s"."amt") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE)
                      OR ABS(CAST(SUM("s"."amt") AS DECIMAL(38, 2))) >= 10000000000000000
               THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0
THEN CAST(SUM("s"."amt") AS DECIMAL(18, 2)) END
```

!!! warning "One case is still saturated: a 64-bit integer cast"

    A measure that resolves to `bigint` casts to `SIGNED`, which is MySQL's
    only 64-bit integer cast target - its `CAST` vocabulary has no wider one.
    A `SUM` over a bigint column past `9223372036854775807` therefore still
    returns `9223372036854775807` on MySQL where the other engines raise.

    Widening it would mean casting every count to `DECIMAL`, changing the type
    family of the most common measure in a model to reach a value no real count
    has. If your integer totals can pass 9.2 quintillion, declare a
    `dataType: "decimal(38, 0)"` on the measure, which is not affected.

### Explicit Data Type

```yaml
measures:
  Revenue:
    resultType: decimal
    aggregation: sum
    expression: "{[Orders].[Price]}"
    dataType: "decimal(38, 8)"
```

### Model-Level Default

Override the built-in default for all numeric measures/metrics in the model:

```yaml
version: 1.0
settings:
  defaultNumericDataType: "decimal(18, 4)"

dataObjects:
# ...
measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Price]}"

    # Will use decimal(18, 4) instead of built-in decimal(18, 2)```

### Dialect-Specific Type Mapping

| OBML Type | Postgres | Snowflake | ClickHouse | BigQuery | MySQL | Databricks | Oracle | SQL Server |
|-----------|----------|-----------|------------|----------|-------|------------|--------|------------|
| `decimal(18, 2)` | `NUMERIC(18, 2)` | `NUMBER(18, 2)` | `Decimal(18, 2)` | `NUMERIC(18, 2)` | `DECIMAL(18, 2)` | `DECIMAL(18, 2)` | `DECIMAL(18, 2)` | `DECIMAL(18, 2)` |
| `bigint` | `BIGINT` | `NUMBER(38, 0)` | `Int64` | `INT64` | `BIGINT` | `BIGINT` | `NUMBER(19)` | `BIGINT` |
| `double` | `DOUBLE PRECISION` | `FLOAT` | `Float64` | `FLOAT64` | `DOUBLE` | `DOUBLE` | `BINARY_DOUBLE` | `FLOAT` |

Each dialect enforces its own maximum decimal precision (Postgres: 131072; Snowflake/DuckDB/Databricks/Dremio/Oracle/SQL Server: 38; ClickHouse: 76; MySQL: 65). Values exceeding the limit are automatically clamped.

### Generated SQL Example

```yaml
measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Price]}"
    dataType: "decimal(18, 2)"
```

Compiles to:

=== "Postgres"

 ```sql
 SELECT CAST(SUM("Orders"."PRICE") AS NUMERIC(18, 2)) AS "Revenue"
 ```

=== "Snowflake"

 ```sql
 SELECT CAST(SUM("Orders"."PRICE") AS NUMBER(18, 2)) AS "Revenue"
 ```

=== "ClickHouse"

 ```sql
 SELECT CAST(SUM("Orders"."PRICE") AS Decimal(18, 2)) AS "Revenue"
 ```

## Display Formatting

Dimensions, measures, and metrics support a `format` property that defines how values are displayed in the UI and returned in the execute response metadata.

### Format Patterns

| Pattern | Description | Example Output |
|---------|-------------|----------------|
| `#,##0.00` | Thousands separator, 2 decimals | `1,399.86` |
| `#,##0` | Thousands separator, no decimals | `1,400` |
| `0.00%` | Percentage with 2 decimals | `12.34%` |
| `0.00` | No thousands separator, 2 decimals | `1399.86` |

### Example

```yaml
measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Price]}"
    dataType: "decimal(18, 2)"
    format: "#,##0.00"

metrics:
  Return Rate:
    expression: "{[Total Returns]} / {[Total Sales]}"
    dataType: "decimal(5, 4)"
    format: "0.00%"
```

### Locale-Aware Rendering

The Gradio UI detects the browser's locale via the `Accept-Language` header and applies locale-specific separators automatically. For example, the pattern `#,##0.00` renders as:

| Locale | Output |
|--------|--------|
| `en-US` | `1,399.86` |
| `de-DE` | `1.399,86` |
| `fr-FR` | `1.399,86` |

### Execute Response

Format patterns are returned in the column metadata of the execute response:

```json
{
 "columns": [
 {"name": "Revenue", "type": "decimal(18, 2)", "format": "#,##0.00"},
 {"name": "Return Rate", "type": "decimal(5, 4)", "format": "0.00%"}
 ]
}
```

The `type` field uses the model's `dataType` when set, falls back to `settings.defaultNumericDataType`, then to a simple hint (`number`, `string`, `datetime`).

## Timezone Settings

Every query reads and reports the model's timestamps in one zone, written into its SQL, and its results are labeled with that zone in ISO 8601. The same query answers the same rows on every engine and every surface, whatever zone the database session or the server runs in.

### Configuration

```yaml
version: 1.0
settings:
  defaultTimezone: "Europe/Zagreb"
```

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `defaultTimezone` | string | — | IANA zone (e.g. `Europe/Zagreb`, `America/New_York`, `UTC`) the model's `timestamp` columns (without a zone) were written in. Without a `queryTimezone`, the model's queries are in it too. |
| `overrideDatabaseTimezone` | boolean | `false` | Deprecated, no effect: results are labeled with the zone written into the SQL, never the database session's. |
| `defaultDialect` | string | — | One of the 10 registered dialects (`bigquery`, `clickhouse`, `databricks`, `dremio`, `duckdb`, `mssql`, `mysql`, `oracle`, `postgres`, `snowflake`). Used by `/v1/query/{sql,execute}` when the request omits `dialect`. Resolution order at request time: explicit `dialect` → `settings.defaultDialect` → `DB_VENDOR` env → `postgres`. |
| `defaultDataSource` | string | — | Name of the configured data source the model's queries run on (`OBSL_DATABASES`, listed by [`GET /v1/datasources`](../api/endpoints.md#get-v1datasources) and `obsl datasources`). A name only, never credentials: the server's environment says where the source is and how to connect, so one model file runs unchanged against a test and a production database. Unset, a query runs on the sole data source of its dialect. Where queries execute, a name that is not configured, or a source of another dialect than the model's, fails the load. |
| `defaultLocale` | string | — | BCP-47 locale tag (e.g. `en-US`, `de-DE`). Default locale for result value formatting (thousand/decimal separators) on `/v1/query/execute?format_values=true`. Resolution order at request time: explicit `?locale=` → `settings.defaultLocale` → `DEFAULT_LOCALE` env. |
| `expressionMode` | `permissive` \| `portable` | `permissive` | How function calls in expressions are held to the catalog. See [The escape hatch](functions.md#the-escape-hatch). |
| `queryTimezone` | string | `defaultTimezone`, else `UTC` | IANA zone (e.g. `Europe/Zagreb`) that timestamp columns are read in, so which day or week a row falls in is the model's decision rather than the warehouse session's. Today's date, for `current_date()` and `relative` filters, is counted in it too, and so is the clock of `current_timestamp()` and `current_time()`. A request can ask for another zone. See below. |
| `repeatedDSTHour` | `merge` \| `separate` | `merge` | How a `timestamp_tz` is grouped in the hour the clocks go back over, without a grain or by the hour, minute or second: one row per clock time, or one per moment. See [The hour the clocks go back over](#the-hour-the-clocks-go-back-over). |
| `weekStart` | `monday` \| `sunday` | `monday` | Which day a week begins on, for `date_trunc('week', …)` and the boundaries `date_diff('week', …)` counts. ISO 8601 by default; `sunday` for a US retail calendar. Week *numbering* from `extract('week', …)` stays ISO either way — see below. |
| `fiscalYearStartMonth` | integer 1-12 | `1` | The month the fiscal year starts in, for the `fiscal_quarter` and `fiscal_year` grains. See [Fiscal Year](#fiscal-year). |

### Which zone a query is in

A query reads and reports the model's timestamps in one zone, the first of:

1. **The request's** - `?timezone=` on REST, `--timezone` in the CLI, `SET TIME ZONE` on the Postgres wire, the `x-obsl-timezone` header on Flight SQL
2. **`settings.queryTimezone`**
3. **`settings.defaultTimezone`**
4. **UTC**

That zone is written into the SQL: a `timestamp_tz` column is converted to it, a
period is cut at its midnight, and "today" is its date. Results are labeled with
it. The database session's zone and the server's never decide a result, so the
same query answers the same rows in a BI tool, the CLI and the REST API.

Each surface carries that label its own way, for a `timestamp_tz` shown in
Berlin:

| Surface | 00:30 on April 1 in Berlin |
|---|---|
| REST, the CLI | `2024-04-01T00:30:00+02:00` |
| Flight SQL | the moment, typed `timestamp[us, tz=Europe/Berlin]` |
| Postgres wire | `2024-04-01 00:30:00`, the zone's clock time (the column carries no offset) |

A `timestamp` (without a zone) is its clock time on all four, labeled with the
zone's offset on REST and the CLI.

### The hour the clocks go back over

In the night Berlin's clocks go back, they show each time from 02:00 to 02:59
twice: 02:30 at 00:30 and again at 01:30 UTC. `repeatedDSTHour` says how a
`timestamp_tz` is grouped then, without a grain or by the hour, minute or second:

| `repeatedDSTHour` | The time itself, two rows at 02:30 | By the hour |
|---|---|---|
| `merge` (default) | one row, `02:30+02:00`, the first of the two offsets | one row, `02:00+02:00` |
| `separate` | two rows, `02:30+02:00` and `02:30+01:00` | two rows, `02:00+02:00` and `02:00+01:00` |

A day and longer is one period either way. A `timestamp` column holds no offset,
so its two 02:30s are one value in both.

Raw rows (`select.fields`) show such a time as the dimension without a grain
over its column does: with `merge` both rows show `02:30+02:00`, with `separate`
one shows `02:30+02:00` and the other `02:30+01:00`, on every engine.

Some times are grouped by their clock time with `separate` too:

| What | Grouped by | Why |
|---|---|---|
| A computed column that is a column with a zone, or chooses one of several (`COALESCE`, `CASE`, `GREATEST`, `LEAST`, `NULLIF`) | Each moment, as above. The choice is made on the clock times in the query's zone, as written: `CASE WHEN extract('hour', {At}) < 2 THEN {At} END` reads the hour in Berlin | The setting changes how a time is grouped, never which time is chosen |
| Any other computed column, `date_add('minute', 30, {At})` | Its clock time | Its result is a clock time already, its two 02:30s one value |
| A coalesced dimension (`coalesce: [...]`) where one member is grouped by its clock time | Every member's clock time | Clock times beside moments in one column would be two rows of the same hour |
| Hours in a zone that changed its offset within an hour since 1970: Lord Howe Island goes back from 02:00 to 01:30, the Chatham Islands from 03:45 to 02:45, and about 40 zones in all, Newfoundland and Tehran among them | Their clock time. Their times, minutes and seconds are still kept apart | Such an hour starts at a time the zone does not have with its offset: Lord Howe Island's second 01:00 hour starts at 01:30 |

With `separate`:

| What | How |
|---|---|
| A filter value with an offset, `Hour = '2024-10-27T02:00:00+01:00'` | One of the two hours, in `where` and in `having` |
| A value without one, `Hour = '2024-10-27 02:00:00'` | Both, as with `merge` |
| Period-over-period by an hour, a minute or a second | The period that long before: an hour before the second 02:00 is the first |
| Period-over-period by a day or longer | The same clock time, at the same offset where that day has it, else at its other one. A clock time the clocks skip that day has no prior period |
| Cumulative metrics | A running total and a rolling window step through the periods in order; a week or quarter to date counts the weeks and quarters of the query's zone |
| Postgres wire | The column is a `timestamptz`, and the connection is told the query's zone as its `TimeZone`: `psql` shows `02:00:00+02` and `02:00:00+01`. A BI tool may show a `timestamptz` in the computer's zone instead |
| MySQL, Dremio, BigQuery | The SQL returns the UTC time of each moment, which every surface reads as UTC's and shows in the query's zone. MySQL and Dremio have no type that holds a moment, and BigQuery groups a value only as it is selected |

A `timestamp` column (without a zone) was written in the model's
`defaultTimezone`. It is converted from there into the query's zone, and left
as it is when the two are the same. Without a `defaultTimezone`, nobody knows its
zone: it is left as stored and labeled with the query's zone (UTC unless the
model or the request names one).

| You have | Set |
|---|---|
| Timestamps with a zone, reports in one zone | `queryTimezone`, or `defaultTimezone` if your naive timestamps are in that zone too |
| Naive timestamps written in a known zone | `defaultTimezone`: they are read there |
| Nothing set | Everything is read and reported in UTC |

A query [federated across data sources](federation.md#timestamps-without-a-time-zone) reads them in the same zone. Where the model has no `defaultTimezone`, each leg converts its naive timestamps from its source's session timezone, `DB_<NAME>_TIMEZONE` where the data source declares it, else detected from the connection:

| Dialect | Detection Query |
|---------|----------------|
| Snowflake | `SELECT CURRENT_TIMEZONE()` |
| Postgres | `SELECT current_setting('TIMEZONE')` |
| MySQL | `SELECT @@session.time_zone, @@system_time_zone`: the session's zone, an offset (`+02:00`) read as its zone; for `SYSTEM`, the server's where it is UTC (an abbreviation such as `EST` names a fixed offset, not the server's zone) |
| DuckDB | `SELECT current_setting('TimeZone')` |
| ClickHouse | `SELECT timezone()` |
| SQL Server | `SELECT CURRENT_TIMEZONE_ID()`: the server's zone where it is UTC, as on Azure SQL and in containers (any other name stands for several zones: declare it with `DB_<NAME>_TIMEZONE`) |
| BigQuery | Fixed: UTC |
| Databricks | Not detected (declare with `DB_<NAME>_TIMEZONE`) |
| Dremio | Not detected (declare with `DB_<NAME>_TIMEZONE`) |

### Serialization Rules

| Input | Output |
|-------|--------|
| Naive datetime + resolved TZ | ISO 8601 with offset: `2026-04-19T14:30:00+02:00` |
| UTC datetime | ISO 8601 with Z: `2026-04-19T14:30:00Z` |
| TZ-aware datetime | Preserved as-is: `2026-04-19T14:30:00+02:00` |
| Date | ISO 8601: `2026-04-19` |
| Time (no microseconds) | `14:30:00` |
| Time (with microseconds) | `14:30:00.123456` |

Zero microseconds are elided for cleaner output. UTC offsets (`+00:00`) use the compact `Z` suffix.

### Example

```yaml
version: 1.0
settings:
  defaultNumericDataType: "decimal(18, 2)"
  defaultTimezone: "Europe/Zagreb"

dataObjects:
  Orders:
    code: ORDERS
    columns:
      Order Date: { code: ORDER_DATE, abstractType: timestamp }
      Price: { code: PRICE, abstractType: float }

dimensions:
  Order Date:
    dataObject: Orders
    column: Order Date
    resultType: date

measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Price]}"
    dataType: "decimal(18, 2)"
```

The `Order Date` column holds Zagreb's clock times, and the model's queries are in Zagreb too, so it is left as stored and serialized with Zagreb's offset (`+01:00` in winter, `+02:00` in summer). A request with `?timezone=UTC` converts it into UTC in the SQL.

## Fiscal Year

`settings.fiscalYearStartMonth` (1 to 12, default 1) is the month the model's fiscal year starts in. A fiscal year is named after the year it ends in: with `fiscalYearStartMonth: 7`, FY2027 runs from 1 July 2026 to 30 June 2027, and its first quarter is July to September 2026.

```yaml
settings:
  fiscalYearStartMonth: 7
```

| Where | Fiscal form |
|---|---|
| A dimension's `timeGrain`, a query's `"dimension:grain"` | `fiscal_quarter`, `fiscal_year`: `"Order Date:fiscal_quarter"` |
| A cumulative metric's `grainToDate` | `fiscal_year` (fiscal year to date), `fiscal_quarter` |
| A period-over-period metric | `grain: fiscal_quarter`, `offset: -1`, `offsetGrain: fiscal_year`: the same fiscal quarter a year before |
| A `relative` filter's `unit` | `{unit: fiscal_year, count: 1, calendar: true}`: this fiscal year |
| A period literal | `'FY2027'`, `'FY2027-Q1'`; see [Period Literals](query-language.md#period-literals) |

A fiscal bucket is the period's first day, as for the other grains: with a July start, every sale from July to September 2026 is in `2026-07-01`. With the default January start, `fiscal_quarter` is `quarter` and `fiscal_year` is `year`.

- A fiscal quarter can be read from a column of months for any start month, but from a column of calendar quarters only when the fiscal year starts in January, April, July or October. See [Columns that hold a grain](#columns-that-hold-a-grain).
- A rolling `window`, or a `windowSpan` in fiscal quarters or years, is the same as one in calendar quarters or years: they are as long.
- `date_trunc` in an expression takes no fiscal unit; a dimension's grain does.

Apache Ossie has no fiscal calendar. The [Ossie export](osi.md) keeps `fiscalYearStartMonth` and a fiscal `timeGrain` for the round trip, and writes a metric over a fiscal period with `DATEADD` and `DATE_TRUNC`, so another tool computes the same periods.

## Synonyms

All five element levels (data object, column, dimension, measure, metric) support an optional `synonyms` list. Synonyms provide alternative names or terms that help LLMs map natural-language questions to the correct model element.

```yaml
dataObjects:
  Customers:
    code: CUSTOMERS
    database: WAREHOUSE
    schema: PUBLIC
    synonyms: [client, buyer, purchaser]
    columns:
      Country:
        code: COUNTRY
        abstractType: string
        synonyms: [nation, region]

dimensions:
  Customer Country:
    dataObject: Customers
    column: Country
    synonyms: [client country, buyer country]

measures:
  Revenue:
    aggregation: sum
    expression: '{[Orders].[Amount]}'
    synonyms: [sales, income, turnover]
```

Synonyms are surfaced in the `describe_model` response (REST API and MCP) so LLMs can match user intent to the correct dimension, measure, or data object even when the user uses different terminology.

## Custom Extensions

All six levels (model, data object, column, dimension, measure, metric) support an optional `customExtensions` array for vendor-specific metadata. OrionBelt preserves these during parsing and compilation but does not interpret them.

```yaml
customExtensions:
  - vendor: OSI
    data: '{"instructions": "Use for retail analytics", "synonyms": ["sales"]}'
  - vendor: GOVERNANCE
    data: '{"owner": "data-team", "classification": "internal"}'
```

### Custom Extension Properties

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `vendor` | string | Yes | Vendor or format identifier (e.g. `OSI`, `GOVERNANCE`) |
| `data` | string | Yes | Opaque data payload (typically a JSON string) |

Use cases:

- **OSI interoperability**: Preserving `ai_context` (instructions, synonyms, examples) from OSI models during conversion
- **Governance tags**: Owner, classification, cost center, lineage information
- **Vendor-specific metadata**: Any key-value data that OrionBelt should pass through without interpretation

## External Concept Mappings

The model, a data object, a dimension, a measure or a metric may link to concepts in an external business ontology (a corporate glossary, FIBO, schema.org) with an `externalConceptMappings` list, using prefixes declared under the top-level `ontology.prefixes` block. Mappings are descriptive: they never change compiled SQL, planning or execution.

```yaml
ontology:
  prefixes:
    corp: "https://ontology.example.com/business/"

measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Amount]}"
    externalConceptMappings:
      - concept: corp:NetRevenue
        relation: exact           # exact | close | broader | narrower | related
        justification: curated    # curated | imported | generated | inferred | lexical
        source: enterprise-finance-ontology
```

`relation` reads artefact first, in the SKOS direction: `broader` means the external concept is the broader one. The full syntax, the relation vocabulary, the validation rules and how mappings surface over REST, RDF and OSI are in [External Concept Mappings](concept-mappings.md).

## Static Filters

A model can declare **static filters** — mandatory WHERE conditions applied to every query against the model. Use them to restrict data by business unit, region, status, time range, or any column-level condition.

```yaml
filters:
  - dataObject: Orders
    column: Status
    operator: equals
    value: completed
  - dataObject: Orders
    column: Order Date
    operator: ">="
    value: 2026-01-01
  - dataObject: Customers
    column: Region
    operator: in
    values:
    - EMEA
    - APAC
```

Multiple static filters are combined with **AND**. They are always injected before any query-time filters and cannot be overridden at query time.

### Filter Properties

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `dataObject` | string | Yes | Data object containing the column |
| `column` | string | Yes | Column name in the data object |
| `operator` | string | Yes | Comparison operator (see table below) |
| `value` | scalar | No | Single comparison value |
| `values` | list | No | List of values (for `in` / `not_in` / `between`) |
| `enforce` | string | No | `relevant` (default) or `always`. See [Filters the Query Cannot Reach](#filters-the-query-cannot-reach) |

### Supported Operators

| Operator | SQL | Example |
|----------|-----|---------|
| `equals` | `= 'val'` | Exact match |
| `!=` | `<> 'val'` | Not equal |
| `>` | `> val` | Greater than |
| `>=` | `>= val` | Greater than or equal |
| `<` | `< val` | Less than |
| `<=` | `<= val` | Less than or equal |
| `in` | `IN ('a', 'b')` | Match any value in list (use `values`) |
| `not_in` | `NOT IN ('a', 'b')` | Exclude values in list (use `values`) |
| `is_not_null` | `IS NOT NULL` | Column is not null (no `value` needed) |
| `is_null` | `IS NULL` | Column is null (no `value` needed) |
| `between` | `BETWEEN a AND b` | Range (use `values` with two elements) |
| `contains` | `LIKE '%val%'` | Substring match |
| `starts_with` | `LIKE 'val%'` | Prefix match |
| `ends_with` | `LIKE '%val'` | Suffix match |
| `icontains` | `ILIKE '%val%'` | Substring match, case-insensitive (rendered per dialect) |
| `istarts_with` | `ILIKE 'val%'` | Prefix match, case-insensitive |
| `iends_with` | `ILIKE '%val'` | Suffix match, case-insensitive |
| `like` / `notlike` | `[NOT] LIKE 'pattern'` | Pattern match, case-sensitive; `\` escapes `%`, `_` and `\` |
| `ilike` / `notilike` | `[NOT] ILIKE 'pattern'` | Pattern match, case-insensitive (rendered per dialect); `\` escapes as for `like` |

### Date and Timestamp Values

Date and timestamp values follow ISO 8601 format. They can be written as bare YAML dates/timestamps or quoted strings — both produce valid SQL:

```yaml
filters:
  # Bare date — YAML parses as date, coerced to ISO string
  - dataObject: Orders
    column: Order Date
    operator: ">="
    value: 2026-01-01

  # ISO timestamp with timezone
  - dataObject: Orders
    column: Created At
    operator: ">="
    value: 2026-01-01T00:00:00Z

  # ISO timestamp with offset
  - dataObject: Orders
    column: Created At
    operator: "<"
    value: 2026-07-01T00:00:00+02:00

  # Quoted string — works identically
  - dataObject: Orders
    column: Order Date
    operator: "<"
    value: "2027-01-01"

  # Date range
  - dataObject: Orders
    column: Order Date
    operator: between
    values:
    - "2026-01-01"
    - "2026-12-31"
```

All ISO 8601 variants are supported:

| Format | Example | Notes |
|--------|---------|-------|
| Date | `2026-01-01` | Bare or quoted |
| Timestamp | `2026-01-01T14:30:00` | ISO with `T` separator |
| Timestamp (space) | `2026-01-01 14:30:00` | YAML-style space separator |
| UTC | `2026-01-01T00:00:00Z` | Zulu/UTC timezone |
| Offset | `2026-01-01T14:30:00+02:00` | Explicit timezone offset |

### Auto-Join Extension

If a static filter references a data object that is not already in the query's join path, the compiler automatically extends the join graph to include it. For example, a filter on `Customers.Region` will add the `Customers` join even if the query only selects measures from `Orders`.

### Filters the Query Cannot Reach

Joins are traversed forward only, so a query cannot always reach a static filter's data object: a filter on `Orders` is out of reach for a query that reads only `Returns`, and so is one leg of a multi-fact union whose fact does not join `Orders`. What happens then is set per filter with `enforce`:

| `enforce` | Query or union leg that cannot reach the filter |
|---|---|
| `relevant` (default) | Skips it and returns a `STATIC_FILTER_NOT_APPLIED` warning naming the filter. Use for filters that describe one fact, such as `Orders.Status = completed`. |
| `always` | Is refused with `STATIC_FILTER_UNREACHABLE`. No `filterContext` drops it either. Use for tenant and other row-level restrictions that must never fail open. |

`always` holds on every scan a query plans, not only the main one. The candidate values of a `dimensionsExclude` query, the member list of a `population: dimension` metric, the body of an `exists` / `nonexists` subquery and each leg of a multi-fact raw query are scans of their own; each applies an enforced filter or refuses the query. A subquery needs nothing for a filter on its correlation subject, whose rows the outer query has already filtered. A `dimensionsExclude` query over independent dimension groups is therefore refused unless every group reaches the filtered data object.

```yaml
filters:
  - dataObject: Customers
    column: Tenant ID
    operator: equals
    value: 42
    enforce: always # refuse any query that cannot be scoped to tenant 42
  - dataObject: Orders
    column: Status
    operator: equals
    value: completed # default: applied wherever Orders is read
```

`enforce: always` is not a security boundary on its own: a caller who can load models can load one without the filter. Pair it with an admin-curated deployment (`MODEL_FILES`) where clients query models they cannot change.

### Interaction with Query-Time Filters

Static filters are injected **before** query-time `where` filters. Both sets are combined with AND in the final SQL. Static filters cannot be removed or overridden by the query.

```yaml
# Model-level: always applied
filters:
  - dataObject: Orders
    column: Status
    operator: equals
    value: completed
```

```json
// Query-time: added on top
{
 "select": { "dimensions": ["Customer Country"], "measures": ["Total Revenue"] },
 "where": [{ "field": "Customer Country", "op": "equals", "value": "Germany" }]
}
```

Produces: `WHERE "STATUS" = 'completed' AND "COUNTRY" = 'Germany'`

## Business Rules

A `rules` block declares business rules as conditions over dimensions, measures and metrics, without SQL. A rule over dimensions only is row-level (a `WHERE` predicate); one over a measure or metric is aggregate, evaluated at its `grain` (a `HAVING` predicate). `classification` and `eligibility` rules describe members; `validation` and `constraint` rules state an invariant whose violations an evaluation reports.

```yaml
rules:
  High Return Rate:
    type: classification
    grain: [Product Category]
    condition: {field: Return Rate, op: ">", value: 0.1}
  Healthy Category:
    type: validation
    severity: warning
    grain: [Product Category]
    condition:
      all:
        - {field: Total Sales, op: ">", value: 0}
        - {not: {rule: High Return Rate}}
```

The full syntax, the condition tree, the validation rules and the API are in [Business Rules](business-rules.md).

## Perspectives

A perspective is a named subset of a model: the dimensions, measures, metrics and rules one task or one team needs. An agent working in a perspective sees a shorter list of names, so it picks the right one more often. A BI tool sees the perspective as a table of its own.

```yaml
perspectives:
  finance:
    description: Sales here are net of returns.
    dimensions: [Region Name, Country Name, Sales Date]
    measures: [Total Sales, Total Returns, Sales Count]
    metrics: [Gross Margin, Return Rate]
    rules: [High Value Client]
  clients:
    dimensions: [Client Name]
    measures: [Total Sales]
```

| Property | Meaning |
|---|---|
| `description` | What the perspective is for, written for agents. Say here what a word means in it, for example "revenue here means net of returns". |
| `dimensions`, `measures`, `metrics`, `rules` | Names from the model. `measures` takes the synthesized counts too (`Sales Count`). |

A perspective's name is also its table in SQL clients, so it must be lower case: a letter, then letters, digits or underscores, at most 63 characters. It cannot be a reserved name (`model`, `dimensions`, `measures`, `metrics`, `public`, ...) or the model's own name.

### What changes in a perspective

| Where | In perspective `finance` |
|---|---|
| A query with `"perspective": "finance"` | It may name only the perspective's dimensions, measures and metrics. Any other name, or a column (`Sales.Amount` in raw mode or in a filter), is refused with `NOT_IN_PERSPECTIVE`. The SQL is the same as without the perspective. |
| A metric in the perspective | It still reads the measures it is built on, listed or not: `Gross Margin` works without `Total Purchases` in the list. |
| "Did you mean" suggestions | Only the perspective's names. |
| The listings with `?perspective=finance` | `schema`, `dimensions`, `measures`, `metrics`, `find`, `explain`, `rules`, `composables` and `examples` show only its members, and no data objects. An example is listed when its query names only members. |
| The session | Set once with `POST /v1/sessions` `{"perspective": "finance"}` or `PATCH /v1/sessions/{id}`: every query and listing in the session that names no other perspective is in it, over REST, the Postgres wire and Flight SQL. A model of the session without that perspective is read whole. `{"perspective": null}` clears it. A session every caller shares (an admin-managed model's, `__default__`) takes none: `SHARED_SESSION`. |
| OBSQL, Postgres wire, Flight SQL | The perspective is a table in the model's schema: `SELECT "Country Name", "Total Sales" FROM finance`, or `FROM <model>.finance`. BI tools list it with its columns, beside `model`. A trailing `WITH ROLLUP` / `WITH CUBE` works as on `model`. On a connection to the model, `FROM finance` is the perspective even when another loaded model is named `finance`: write `FROM finance.model` for that model. |
| A curated model (`CURATED_EXTENSIONS_ENABLED`) | The measures and metrics a session adds are in every perspective. |
| `extends` and `inherits` | A fragment's perspective replaces the one of the same name. |

A perspective is not a security boundary: a caller can query the whole model, or another perspective. To limit the rows a user sees, sign in to the warehouse as that user ([warehouse sign-in](warehouse-sso/index.md)).

### Errors

| Code | When | What to do |
|---|---|---|
| `NOT_IN_PERSPECTIVE` | A query names a dimension, measure or metric the perspective does not list, or a column. `context` names the perspective and the artefact. | Use a suggested name, add the name to the perspective, or query without the perspective. |
| `UNKNOWN_PERSPECTIVE` | A query, listing or session names a perspective the model does not declare. | Use one of `context.perspectives`. |
| `UNKNOWN_PERSPECTIVE_MEMBER` | The model lists a name it does not have, or lists it under the wrong key (`metrics: [Total Sales]`). | Fix the name, or list it where the message says. |
| `INVALID_PERSPECTIVE_NAME` | The name is not lower case, is reserved, or is the model's name. | Rename it: `finance`, `sales_ops`. |
| `EMPTY_PERSPECTIVE` | The perspective lists no dimension, measure or metric. | List at least one. |
| `PERSPECTIVE_PARSE_ERROR` | `perspectives` is not a mapping, or a list is not a list of names. | Write it as in the example above. |

## Refresh contracts

The optional `refresh:` block on a `dataObject` declares the freshness contract of the physical table that the dataObject maps to. It drives the result-cache TTL: a query's effective TTL is the minimum across the refresh contracts of every physical table it touches. See the dedicated guide page for full details: [Freshness contracts](freshness-contracts.md).

```yaml
dataObjects:
  Orders:
    code: ORDERS
    database: WAREHOUSE
    schema: PUBLIC
    refresh:
      mode: interval # or: heartbeat | static
      interval: 1h # required for interval mode
    columns:
      ...
```

Two `dataObject` entries that map to the same physical table should declare equivalent contracts. When they disagree, OBSL emits a `SHARED_TABLE_CONTRACT_DISAGREEMENT` warning at load time and applies the strictest contract.

## Examples

The optional top-level `examples:` block lists canonical queries authored alongside the model — the kinds of questions the model is designed to answer. Surfaced through `GET /v1/sessions/{sid}/models/{mid}/examples` so agents can ground on the model in one round trip without guessing from dimension and measure names alone. The [UI](ui.md) lists them in its **Example queries** dropdown, labelled from `name` (`revenue_by_country` reads "Revenue by country"), and hides the dropdown for a model without examples.

```yaml
examples:
  - name: revenue_by_country
    description: "Total completed-order revenue, broken down by customer country, last 90 days."
    intent_tags: [revenue, geography, "trailing window"]
    query:
      select:
        dimensions: ["Customer Country"]
        measures: ["Total Revenue"]
      where:
        - field: "Order Date"
          op: ">="
          value: "2026-01-01"
      orderBy:
        - { field: "Total Revenue", direction: "desc" }
      limit: 100

  - name: refund_rate_by_product
    description: "Returns as percentage of sales, by product."
    intent_tags: [returns, rate, product]
    query:
      select:
        dimensions: ["Product Name"]
        measures: ["Refund Rate"]
```

| Field | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | Snake_case identifier, unique within the examples block. |
| `description` | string | yes | One- or two-sentence explanation of what this example shows. |
| `intent_tags` | list of strings | no | Free-form tags. The `?intent=` query parameter on the examples list endpoint matches against these (exact → contains → fuzzy fallback). camelCase alias `intentTags` is accepted. |
| `query` | object | yes | Full QueryObject payload — same shape accepted by `/query/sql`. |

The single-example endpoint (`GET .../examples/{name}`) returns the full query plus a best-effort `compiled_sql_preview` so agents can inspect what the example would produce without executing it.

## Validation Rules

OrionBelt validates models against these rules:

1. **Unique identifiers** — Column names unique within each data object; dimension, measure, and metric names unique across the model
2. **No cyclic joins** — Join graph must be acyclic (secondary joins are excluded)
3. **No multipath joins** — No ambiguous diamond patterns (secondary joins are excluded). A **canonical join exception** applies: when a data object has a direct join to a target AND also an indirect path through intermediaries, the direct join is treated as canonical and no error is raised. Only true diamonds (two indirect paths to the same target) are flagged.
4. **Secondary join constraints** — Every secondary join must have a `pathName`; `pathName` must be unique per `(source, target)` pair
   A dimension's `pathName` must name a join from its `via` to its `dataObject` (`INVALID_DIMENSION_PATH`)
5. **Measures resolve** — All column references in measures must point to existing data object columns
6. **Join targets exist** — All `joinTo` targets must be defined data objects
   A join lists at least one column on each side (`EMPTY_JOIN_COLUMNS`), the same number on both (`JOIN_COLUMN_COUNT_MISMATCH`), and every column exists in its data object (`UNKNOWN_JOIN_COLUMN`). The columns pair up in order: the first of `columnsFrom` matches the first of `columnsTo`
7. **References resolve** — All dimension references (dataObject/column) must resolve
8. **Static filters resolve** — Filter `dataObject` and `column` must reference existing data objects and columns
9. **External concept mappings resolve** — Every `concept` expands to an absolute IRI with a declared or built-in prefix, `relation` is required, and one IRI carries one relation per artefact; see [External Concept Mappings](concept-mappings.md#rules-the-resolver-enforces) for the error codes
10. **Perspectives resolve** — Every name a perspective lists is a dimension, measure, metric or rule of the model, under its own key; see [Perspectives](#perspectives)

Validation errors include source positions (line/column) when available.

## Full Example

See the [Sales Model Walkthrough](../examples/sales-model.md) for a complete annotated example.
