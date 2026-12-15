# OSI ↔ OBML Mapping Analysis

> Bidirectional conversion between [Open Semantic Interchange (OSI)](https://github.com/apache/ossie), now Apache Ossie, 0.3.0.dev0 (0.2.0.dev0 is still read) and [OrionBelt ML (OBML)](https://github.com/ralforion/orionbelt-semantic-layer) v1.0 semantic model formats. OSI v0.1.x inputs are still accepted on read via a legacy normalization shim; output targets v0.2.0.dev0.

## 1. Structural Comparison

| Aspect | Ossie 0.3.0.dev0 | OBML v1.0 |
|---|---|---|
| **Top-level** | One model per document, its properties at the root (`name`, `datasets`, `relationships`, `metrics`) | Single model with `dataObjects`, `dimensions`, `measures`, `metrics` sections |
| **Tables / Entities** | `datasets[]` (flat array) | `dataObjects{}` (named dictionary) |
| **Column identifiers** | `fields[].name`, with the SQL in `fields[].expression` | Column name as dict key, with the SQL in `columns{}.code` |
| **Expressions** | `expression.sql` (portable `OSSIE_SQL_2026`) and/or `expression.nonportable_dialects[]` per field (multi-dialect; `dialects[]` before apache/ossie#817) | Single SQL expression via `code` (single dialect) |
| **Joins / Relationships** | `relationships[]` (global, separate section) | `joins[]` (inline on each data object) |
| **Dimensions** | Every field can group; `field.dimension.is_time` marks a time dimension | `dimensions{}` (separate top-level section) |
| **Measures** | N/A (merged into metrics) | `measures{}` (explicit aggregation definitions) |
| **Metrics** | `metrics[]` with full SQL expressions | `metrics{}` with `{[Measure]}` references |
| **AI Context** | `ai_context` on every entity | `customExtensions` with `vendor: "OSI"` |
| **Extensibility** | `custom_extensions[]` per entity | `customExtensions[]` per entity |
| **Keys** | `primary_key`, `unique_keys` on datasets | N/A |
| **Secondary joins** | N/A | `secondary: true`, `pathName` |
| **Fan-out protection** | N/A | `allowFanOut`, `reduceToRelationDimensionality` |

## 2. Key Differences

### 2.1 Naming Convention

- **OSI** uses snake_case codes everywhere (`name: "store_sales"`)
- **OBML** supports dual naming — a display name as the dictionary key and a `code` for the physical SQL reference

During OSI → OBML conversion, the field name becomes the column name and the field's SQL expression its `code`, which for a calculated field is an expression such as `amount * 1.1`. During OBML → OSI conversion, the column name becomes the OSI field `name` and the `code` its expression, so a calculated field keeps its name both ways; `primary_key` and relationship columns list field names too. Exports before osi-orionbelt 0.5.0 named the field by its `code` and kept the column name in `custom_extensions` (`obml_column_name`); the import still reads that. Metric expressions reference columns as `<dataset>.<field>`: the OBML data object and column names, following the Ossie expression language's identifier rules, which are ANSI SQL's: a regular (bare) identifier is normalized to upper case, a quoted one is taken as written, so a quoted `"amount"` would not match a field declared `amount`, while `"AMOUNT"` would. A name is bare where it can be a regular identifier. A name that cannot (a space, a leading digit, a SQL:2023 reserved word such as `Order` or `value`) is double-quoted as written. A regular name DuckDB or sqlglot will not read bare, such as `Qualify`, is quoted in its normalized form, `"QUALIFY"`. Names that differ only by case, such as `Amount` beside `amount`, are one identifier to the language; they are quoted as written, which the import tells apart, and the export warns. The import resolves a reference by the same rules (a bare one regardless of case, a quoted one exactly, else by its normalized form) and keeps a metric whose reference matches no field, or more than one, verbatim. Cumulative and window metrics order and partition by each dimension exactly as the query groups it: truncated to its `timeGrain` (`DATE_TRUNC`) and cast back to a temporal `resultType`, as the compiler renders it. A reference cycle among metrics is left out with a warning.

### 2.2 Relationship Placement

- **OSI** defines relationships globally, referencing dataset names by string
- **OBML** defines joins inline on the "from" side data object

The converter restructures between these two representations automatically, preserving column mappings and generating descriptive relationship names. A relationship's `cardinality` (apache/ossie#794) says which side is the one side: `ManyToOne` (the default when absent) the `to` side, `OneToMany` the `from` side, `OneToOne` both. An OBML join goes from a many side to a one side, so `ManyToOne` is a `many-to-one` join from `from` to `to`, `OneToMany` a `many-to-one` join from `to` back to `from` (OBML has no `one-to-many`), and `OneToOne` a `one-to-one` join. The datasets' declared keys can only take a one side back: join columns that cover none of the `primary_key`/`unique_keys` a dataset declares can match many of its rows, so that side is not taken as unique, with a warning; with neither side unique the join is `many-to-many`. On export, `many-to-one` is written as `ManyToOne` and `one-to-one` as `OneToOne`; Ossie has no many-to-many, so such a join is written without a cardinality (which reads as `ManyToOne`) and with a warning, its join type kept in the `ORIONBELT` extension for the import.

### 2.3 Measures vs. Metrics

This is the most fundamental structural difference between the two formats.

- **OSI** has a single "metrics" concept with full SQL expressions (e.g., `SUM(store_sales.ss_ext_sales_price)`)
- **OBML** explicitly separates:
  - **Measures**: Simple aggregations on columns (e.g., `SUM` of `ss_ext_sales_price`)
  - **Metrics**: Derived calculations referencing measures via `{[Name]}` syntax (e.g., `{[total_sales]} / {[customer_count]}`)

The converter handles this decomposition automatically:

| OSI metric type | OBML mapping |
|---|---|
| `AGG(dataset.column)` | Direct measure |
| `AGG(DISTINCT dataset.column)` | Measure with `distinct: true` |
| `AGG(expr)` (e.g., `SUM(a.x * a.y)`) | Expression-based measure |
| `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY a.x)` / `PERCENTILE_DISC(...)`, `PERCENTILE_CONT(a.x, p)`, Spark's exact `percentile(a.x, p)` | Measure with `aggregation: percentile_cont` / `percentile_disc` and `percentile: p` (a descending `percentile_cont` imports at `1 - p`; a fraction cast to `DOUBLE`, to a decimal whose scale holds it, or to `FLOAT` / `REAL` when single precision holds it exactly is read through the cast; a descending `percentile_disc`, a multi-key order, a fraction that is not a literal in (0, 1) with at most 9 places or is cast to a type that may round it, a weighted `percentile(x, p, frequency)`, and `DISTINCT` are preserved verbatim) |
| Snowflake `APPROX_PERCENTILE(a.x, p)` / Databricks `approx_percentile(a.x, p[, accuracy])`, `percentile_approx(...)` | The exact percentile it estimates, with an `APPROXIMATE` warning: `percentile_cont` from Snowflake (an interpolating t-digest), `percentile_disc` from Databricks (a value of the column). A list of fractions or a weighted form is preserved verbatim |
| Multi-aggregation expression | Auto-generated measures + metric formula |
| Aggregate nested in a larger expression (`ROUND(SUM(a.x), 2)`, `CASE WHEN SUM(a.x) > 0 THEN SUM(a.y) END`) | Auto-generated measures + metric formula |
| Aggregate with `FILTER (WHERE p)` (`SUM(a.x) FILTER (WHERE a.s = 'done')`) | The measure of `CASE WHEN p THEN x END`, the rewrite Apache Ossie's expression language gives (`COUNT(*)` counts `CASE WHEN p THEN 1 END`); a FILTER over an aggregate not relied on to skip NULLs (`ANY_VALUE`, `MODE`, `LISTAGG`) or with several arguments is preserved verbatim |
| Aggregated expression OBML's parser does not read: an operator it lacks (bitwise, `LIKE ... ESCAPE`, `ILIKE` against a column or with a backslash in its pattern; `%`, `\|\|`, `ILIKE 'p'` and `IS [NOT] DISTINCT FROM` import), SQL syntax inside a call (`EXTRACT(DAYOFWEEK FROM d)`, `TRIM(BOTH 'x' FROM s)`), a clock read with an argument (`CURRENT_TIMESTAMP(3)`), or a catalog function with an argument count or unit OBML refuses | Preserved verbatim: as a measure it would stop the model loading (`INVALID_MEASURE_EXPRESSION`, `WRONG_FUNCTION_ARITY`, `UNKNOWN_TIME_UNIT`) |
| `EXTRACT(<part> FROM x)` for YEAR, QUARTER, MONTH, DAY, HOUR, MINUTE, SECOND; `CURRENT_DATE`, `CURRENT_TIMESTAMP`, `CURRENT_TIME` | OBML's `extract('<part>', x)`; `current_date()`, `current_timestamp()`, `current_time()` |
| Aggregate with `OVER (...)` | Preserved verbatim: the window is not part of the measure the aggregate would become |
| Expression containing a query (`(SELECT ...)`, `UNION`) | Preserved verbatim: a metric formula is over measures, and the query's own tables and aliases are not datasets |

The decomposition is driven by **sqlglot**: the resolved SQL is parsed under its source dialect grammar, the aggregate nodes are located in the AST, and each is lifted into an auto-measure with the surrounding expression becoming the metric formula. This is why an aggregate nested inside `ROUND(...)`, a `CASE` expression, or any other function decomposes rather than falling back to preserve-verbatim, and why a numeric or string literal containing a dot (`1.23`, `'north.1'`) is never mistaken for a `dataset.column` reference.

**Example** — OSI metric `customer_lifetime_value`:
```yaml
# OSI
expression: SUM(store_sales.ss_ext_sales_price) / COUNT(DISTINCT customer.c_customer_sk)
```

is decomposed into OBML:
```yaml
# OBML measures (auto-generated)
measures:
  total_sales:
    columns:
      - dataObject: store_sales
        column: ss_ext_sales_price
    resultType: float
    aggregation: sum

  _customer_c_customer_sk_count_distinct:
    columns:
      - dataObject: customer
        column: c_customer_sk
    resultType: float
    aggregation: count
    distinct: true

# OBML metric (references the measures)
metrics:
  customer_lifetime_value:
    expression: "{[total_sales]} / {[_customer_c_customer_sk_count_distinct]}"
```

When a simple OSI metric (e.g., `SUM(store_sales.ss_ext_sales_price)`) is equivalent to an existing named measure, the converter deduplicates and reuses the named measure rather than creating a redundant auto-measure.

### 2.4 AI Context Preservation

OSI's `ai_context` (instructions, synonyms, examples) is preserved losslessly during conversion via OBML's `customExtensions` mechanism:

```yaml
# OSI input
ai_context:
  synonyms:
    - "sales transactions"
    - "store purchases"

# OBML output (via customExtensions)
customExtensions:
  - vendor: OSI
    data: '{"synonyms": ["sales transactions", "store purchases"]}'
```

This applies at all levels: datasets → data objects, fields → columns, metrics → measures and metrics, and the model. A metric's synonyms become the OBML synonyms, and the rest of its `ai_context` is kept under the `obml_ai_context` key; the model's whole `ai_context` is kept on the OBML model the same way. A plain-string `ai_context` is read as its `instructions`.

During OBML → OSI conversion, the `customExtensions` with `vendor: "OSI"` are read back and restored as native `ai_context` on the OSI side.

### 2.5 OBML-Specific Features (Not Representable in OSI)

These OBML features have no direct OSI equivalent. Where possible, metadata is preserved in OSI `ai_context` or `custom_extensions` (with `vendor_name: "COMMON"` and `obml_`-prefixed keys) for lossless roundtrip:

- Secondary joins with `pathName` (preserved in relationship `ai_context`)
- `allowFanOut` — preserved in metric `custom_extensions` (`obml_allow_fan_out`)
- Dynamic date filters (`dynamicDate`, `dynamicDateRange`) — not yet preserved
- `timeGrain` on dimensions — preserved in field `custom_extensions` (`obml_time_grain`)
- Dimension `format` — preserved in field `custom_extensions` (`obml_dimension_format`)
- Dimension `via` / `pathName` (roles): preserved in field `custom_extensions` (`obml_dimension_via`, `obml_dimension_path_name`; inside `obml_extra_dimensions` for further dimensions over the same column)
- Measure filters — written into the expression as `AGG(CASE WHEN <condition> THEN <arg> END)`, and preserved in metric `custom_extensions` (`obml_filters`)
- Measure `total` — written into the expression as the grand-total window the compiler emits (`SUM(SUM(x)) OVER ()`; exact `SUM/COUNT` ratio for `AVG`), and preserved in metric `custom_extensions` (`obml_total`)
- Measure `grain`, `filterContext` and `anchor`, period-over-period metrics, and cumulative or window metrics over a window (a `total` measure or another cumulative or window metric; window calls cannot nest) — depend on the query, so they have no faithful single expression. They are left out of the OSI metrics with a warning and kept whole in the model-level `custom_extensions` (`obml_unexported`); the reverse trip restores them
- Measure `format` — preserved in metric `custom_extensions` (`obml_format`)
- Measure `delimiter` — preserved in metric `custom_extensions` (`obml_delimiter`)
- Measure `withinGroup` — preserved in metric `custom_extensions` (`obml_within_group`)
- Metric `format` — preserved in metric `custom_extensions` (`obml_format`)
- Locale settings — not yet preserved
- `abstractType` (OBML type system) — preserved in field `custom_extensions` (`obml_abstract_type`)

### 2.6 OSI-Specific Features and How They Map to OBML

- **`primary_key`** — natively represented: OSI's dataset-level `primary_key` array maps to per-column `primaryKey: true` on OBML columns (`DataObjectColumn.primaryKey`), and back to the dataset array on export.
- **`unique_keys`**: no native OBML equivalent; round-trips via an `OSI`-vendor `customExtension` (`obml_unique_keys`). Together with `primary_key`, it is checked against each relationship's declared cardinality (see Section 2.2).
- **Multi-dialect expressions**: on import the converter reads the first available SQL dialect in the order `ANSI_SQL`, `OSSIE_SQL_2026`, `SNOWFLAKE`, `DATABRICKS`, and parses it with sqlglot under that dialect's grammar (ANSI grammar for `OSSIE_SQL_2026`). `sql` is the `OSSIE_SQL_2026` form; an `OSSIE_SQL_2026` entry of `nonportable_dialects` is opaque since apache/ossie#868, so `sql` wins over it, it is read only where nothing comes before it, and a metric kept as written writes it back there, never as `sql`. Non-SQL dialects (`MDX`, `TABLEAU`, `MAQL`, `SIGMA`, `THOUGHTSPOT`, `DAX`, `HOLISTICS_AQL`) are not parsed. Column references are resolved on the parsed AST (so a dotted string literal like `'north.us'` is never mistaken for a `dataset.column` reference; T-SQL-style `[bracket]` identifiers are also accepted), and every single-column aggregate OBML models is decomposed - `SUM`, `COUNT`, `AVG`, `MIN`, `MAX`, `ANY_VALUE`, `MEDIAN`, `MODE`, `STDDEV`, `STDDEV_POP`, `VARIANCE`, `VAR_POP` (normalised from sqlglot's `VARIANCE_POP`), and `LISTAGG` (which sqlglot models as a generic function). A metric with no SQL-parseable dialect, no aggregate, a nested aggregate, a multi-column aggregate that needs a two-column measure (`CORR`, `COVAR_POP`, `REGR_SLOPE`, ...) or `LISTAGG` with a delimiter, an unresolvable reference, or one sqlglot cannot parse, is preserved verbatim (`obml_unconverted_metrics`) with a `LOSSY:` warning rather than dropped. A **field's** physical column `code` is likewise taken only from a SQL dialect (`ANSI_SQL` preferred, then any other SQL dialect); a field whose only expressions are non-SQL falls back to the field name with a warning, so non-SQL text is never emitted as a SQL column reference. On export, OBML measures/metrics emit `ANSI_SQL`, except `aggregation: measure`: a measure that names its column, the metric view's measure column, is `AGG(source.<column>)` in `OSSIE_SQL_2026` on its dataset, whose fields leave that column out (a field must not read a measure column), and one without a column is a `MEASURE("<name>")` call tagged `DATABRICKS`. On import, a dataset metric that is `AGG(source.<measure>)` alone becomes such a measure, the column added to the data object; inside a larger expression it is preserved verbatim with a `LOSSY:` warning. Each exported measure or metric carries its expression in `ANSI_SQL`, under `nonportable_dialects`, and, where it has a form in Apache Ossie's own expression language, also as `sql`, the `OSSIE_SQL_2026` form. That form uses the language's functions where they differ from ANSI: `CONTAINS`, `STARTSWITH` and `ENDSWITH` instead of `LIKE ... ESCAPE`, native `ILIKE`, and a `CAST` for a timestamp literal. A formula imported in sqlglot's spelling, which OBML keeps because OrionBelt executes it (`STARTS_WITH`, `VARIANCE_POP`, `STR_POSITION`, `CAST(x AS TEXT(2))`), is written in the spec's (`STARTSWITH`, `VAR_POP`, `CHARINDEX`, `CAST(x AS STRING(2))`). It is checked against `core-spec/expression_language.md` both as written (every function called is one the spec defines at the REQUIRED or RECOMMENDED level, every `CAST` type and typed literal is a listed one, no foreign operator such as `::`) and as parsed (no subquery or other construct the spec does not list); a measure using `MODE`, `ANY_VALUE` or `LISTAGG`, a pattern that needs `ESCAPE`, or an authored expression outside the subset keeps `ANSI_SQL` only. A data object with `nestedIn` and no `code` has no table: its rows are the elements of an array column on its parent. Its dataset `source` is therefore the unnest as a query, which the Ossie schema allows, selecting each column's `code` from the element: `SELECT "Charge Labels"."Key" AS "Key", ... FROM WH.PUBLIC.charges AS "Charges", UNNEST("Charges"."Labels") AS "Charge Labels"`. A struct path is reached as composite field access (`("Charges"."Project")."Ancestors"`), and a nested parent's subquery also selects the field its children unnest from. It runs as written on Postgres; DuckDB, Snowflake, MySQL and engines that quote with backticks spell the unnest differently. The import restores `nestedIn` from the ORIONBELT extension rather than from this text. Export writes the current Apache Ossie document, one model at the root; import also reads the earlier `semantic_model` array (written before osi-orionbelt 0.5.0), converting its first model with a warning.
- **`datatype`** (Apache Ossie v0.2+) — the first-class `Field`/`Metric` `datatype` (capitalised `DataType` enum: `String`/`Integer`/`Decimal`/`Float`/`Boolean`/`Date`/`Time`/`DateTime`/`DateTimeTz`/`Opaque`) maps to OBML column `abstractType` on import, taking precedence over the name heuristic. `Decimal` narrows to `float` (OBML models exact decimal at the physical/result layer, not as a coarse `abstractType`); `Opaque` falls back to the heuristic (it signals "unknown / non-portable"). On export OBML emits `datatype` from `abstractType`, and the exact `abstractType` is stashed in `custom_extensions` (`obml_abstract_type`) so OBML → OSI → OBML restores it verbatim, lossless through the narrowing. Metric/measure `datatype` maps to the exact OBML `dataType` (its physical/result-layer home), so `Decimal` → `decimal(18, 2)` rather than narrowing to `float`; export re-emits a first-class `datatype` from an explicit `dataType` only (plain measures stay untouched, keeping round trips idempotent).
- **`ai_context`** — preserved losslessly via `customExtensions` (see Section 2.4).
- **`nonportable_extensions`** (0.3.0.dev0; data a JSON object) and **`custom_extensions`** (0.2.0.dev0; data a JSON string): mapped to OBML `customExtensions`; the export writes `nonportable_extensions`.
- **Dataset-scoped metrics** (0.3.0.dev0): imported as measures with qualified references (`SUM(amount)` on `orders` is `SUM(orders.amount)`, `COUNT(*)` counts the single-column primary key; without one it is not imported). A name another metric takes becomes `"<dataset> <metric>"`. `AGG(dataset.metric)` in a model-level metric reads that measure. The export writes model-level metrics.
- **A relationship from a dataset to itself**: OBML refuses a join cycle, so it is not converted: preserved verbatim in the model-level `OSI`-vendor extension (`obml_unconverted_relationships`) with a `LOSSY:` warning, and written back on export.

## 3. Conversion Strategies

### 3.1 OSI → OBML

1. Read `database`, `schema` and `table` from `source`: a string split at its dots, or a table source's `identifier` parts as stored (one part is the table, two add the schema, three the database; more, or another `kind`, is refused)
2. Convert fields to columns, mapping the Ossie `datatype` to `abstractType` when present, else inferring it from the name heuristic; a field computed by an expression becomes a computed column over sibling columns (`{amount_cents} / 100.0`), adding a column for a source column no field computes as is
3. Restructure global relationships into inline joins on data objects
4. Decompose metric SQL expressions into OBML measures + metrics
5. Make every field a dimension in the top-level `dimensions` section, join keys included: marked fields first, a name already taken (another dataset's field, a measure, a metric, a count) qualified by the dataset; a field OBML cannot read only when marked, and a field an OBML export wrote only where the OBML model had a dimension
6. Preserve `ai_context` losslessly via `customExtensions` (vendor: `"OSI"`)

### 3.2 OBML → OSI

1. Write `database`, `schema` and `code` as a table source, `{kind: table, identifier: [...]}`, leaving out empty leading parts; a data object with a database and no schema keeps the string `database..code`, and one without a table its unnest query
2. Convert columns to fields with `ANSI_SQL` dialect expressions (plus `OSSIE_SQL_2026` where the code is in that language) and a first-class `datatype` (from `abstractType`)
3. Extract inline joins into global relationships with generated names
4. Convert measures to OSI metrics with SQL expressions that compute what OrionBelt computes (filters, totals, defaults spelled out)
5. Expand metric templates by substituting measure, synthesized-count and metric SQL into `{[Name]}` references
6. Leave out what has no faithful expression, with a warning; each exported measure or metric also carries its full OBML definition (`obml_definition`), which the reverse trip restores instead of re-parsing the SQL
7. Map OBML dimension metadata into `field.dimension.is_time` flags; a field that had no marker gets none
8. Preserve secondary join info in relationship `ai_context`
9. Store OBML-specific type info in `nonportable_extensions` with `vendor_name: "ORIONBELT"`

## 4. Validation

The converter includes dual-layer validation for both formats, ensuring that converted output is structurally and semantically correct.

### 4.1 OBML Validation

1. **JSON Schema** — validates against `schema/obml-schema.json` (Draft 7)
2. **Semantic** — runs OrionBelt's `ReferenceResolver` + `SemanticValidator` (reference integrity, cycle detection, multipath detection, duplicate identifiers)

### 4.2 OSI Validation

1. **JSON Schema** — validates against `osi-schema.json` (Draft 2020-12)
2. **Unique names** — checks uniqueness of dataset, field, metric, and relationship names
3. **References** — verifies that relationship `from`/`to` reference existing datasets

Validation runs automatically after each conversion. Use `--no-validate` to skip.

## 5. Converter Usage

### CLI

A single `osi-orionbelt` command with two subcommands is installed with the package:

```bash
# OSI → OBML
osi-orionbelt osi-to-obml -i tpcds_osi.yaml -o tpcds_as_obml.yaml

# OBML → OSI
osi-orionbelt obml-to-osi -i tpcds_as_obml.yaml -o tpcds_obml_as_osi.yaml \
  --model-name tpcds_retail_model \
  --description "TPC-DS retail semantic model"

# Skip validation
osi-orionbelt osi-to-obml -i input.yaml -o output.yaml --no-validate
```

### CLI Options

| Subcommand / Option | Description |
|---|---|
| `osi-to-obml` | Convert OSI → OBML |
| `obml-to-osi` | Convert OBML → OSI |
| `-i`, `--input` | Input file (required) |
| `-o`, `--output` | Output file (required) |
| `--model-name` | Model name for OBML → OSI |
| `--description` | Model description for OBML → OSI |
| `--ai-instructions` | AI instructions for OBML → OSI |
| `--database` | Default database for OSI → OBML (default: `ANALYTICS`) |
| `--schema` | Default schema for OSI → OBML (default: `PUBLIC`) |
| `--no-validate` | Skip post-conversion validation |

### Python API

```python
from osi_orionbelt import OSItoOBML, OBMLtoOSI, validate_obml, validate_osi

# OSI → OBML
converter = OSItoOBML(osi_dict)
obml = converter.convert()
result = validate_obml(obml)
assert result.valid

# OBML → OSI
converter = OBMLtoOSI(obml_dict, model_name="my_model")
osi = converter.convert()
result = validate_osi(osi)
assert result.valid
```

## 6. Example: TPC-DS Roundtrip

The converter is validated against the official [TPC-DS example](https://github.com/apache/ossie/blob/main/examples/tpcds_semantic_model.yaml) from the OSI repository. That file is vendored at `tests/fixtures/tpcds_semantic_model.yaml` and exercised by `tests/test_osi_tpcds_baseline.py`, which runs the OSI converters guide's [conceptual conversion flow](https://github.com/apache/ossie/blob/main/converters/index.md#example-conceptual-conversion-flow) end to end: OSI to OBML to OSI, asserting validity at each step and that the example's `SALESFORCE` and `DBT` custom extensions survive the round-trip (step 7).

### OSI → OBML

The TPC-DS OSI model with 5 datasets, 4 relationships, and 5 metrics converts cleanly to OBML:

- 5 data objects with inline joins
- 31 dimensions, one per field
- 5 measures (3 direct + 2 auto-generated for metric decomposition)
- 2 metrics (composite expressions referencing measures)
- All `ai_context` synonyms preserved via `customExtensions`

### OBML → OSI (Roundtrip)

Converting the OBML output back to OSI produces a valid OSI model where:

- All `ai_context` synonyms are restored from `customExtensions`
- Measures are re-expanded into SQL metric expressions
- Inline joins are extracted back into global relationships
- OBML type information is preserved in `custom_extensions`

### Files

| File | Description |
|---|---|
| `tests/fixtures/tpcds_osi.yaml` | Official TPC-DS OSI example (from OSI repo) |
| `tests/fixtures/tpcds_as_obml.yaml` | Converted OBML output |
| `src/osi_orionbelt/schemas/osi-schema.json` | OSI JSON Schema (Draft 2020-12, from OSI repo) |
| `src/osi_orionbelt/converter.py` | Bidirectional converter with validation |

## 7. Future Considerations

- **MCP/API integration** — Expose OSI import/export as OrionBelt MCP tools or REST API endpoints
- **Multi-dialect support** — Preserve non-ANSI dialect expressions during roundtrip
- **Primary keys in OBML** — Add optional `primary_key` to data objects for richer metadata
- **Vendor enum** — Register `"ORIONBELT"` as an OSI vendor for OBML-specific extensions
