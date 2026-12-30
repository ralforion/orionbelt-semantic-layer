# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OBML reference text — served via the REST API reference endpoint."""

from __future__ import annotations

from orionbelt.models.functions import FUNCTION_CATALOG, FunctionSpec, markdown_prose


def _function_catalog_section() -> str:
    """Render the portable function catalog as markdown, from the catalog.

    Generated rather than written out, because this text is the discovery
    surface LLM and MCP clients read: a hand-maintained list went stale the
    moment a group was added to ``models/functions.py``, which is exactly what
    happened between the string group and the numeric one.
    """
    lines = [
        "## Functions in expressions — the portable catalog",
        "",
        "A function call inside any `expression` (computed column, measure, metric)",
        "is either **in the catalog**, in which case OBSL owns what it means and",
        "renders it per dialect, or **outside it**, in which case the call is emitted",
        "verbatim and the model only runs on engines that spell it that way. Names",
        "are case-insensitive, and `?` marks an optional argument.",
        "",
        "Semantics are pinned by the catalog, not by the warehouse: where the engines",
        "disagreed on the answer, the renderer bends the engine to the rule below.",
        "The same catalog is served as JSON, with worked examples, at",
        "`GET /v1/reference/functions`.",
        "",
    ]
    for group in dict.fromkeys(spec.group for spec in FUNCTION_CATALOG.values()):
        lines.append(f"### {group}")
        lines.append("")
        for spec in _group_entries(group):
            lines.append(f"- `{spec.signature}` — {markdown_prose(spec.summary)}")
            if spec.semantics:
                lines.append(f"  {markdown_prose(spec.semantics)}")
        lines.append("")
    lines.extend(
        [
            "Calling a catalog function with the wrong number of arguments is a",
            "validation error, `WRONG_FUNCTION_ARITY`. A name outside the catalog is",
            "emitted as written, since its arity and meaning belong to the engine,",
            "and reported as a `NON_PORTABLE_FUNCTION` warning so the dependency is",
            "visible. A model that has to run anywhere sets",
            "`settings.expressionMode: portable`, which turns that warning into an",
            "error.",
        ]
    )
    return "\n".join(lines)


def _group_entries(group: str) -> list[FunctionSpec]:
    return [spec for spec in FUNCTION_CATALOG.values() if spec.group == group]


_OBML_REFERENCE_TEMPLATE = """\
# OBML (OrionBelt ML) Reference

OBML is a YAML-based semantic model format. A model has four top-level sections:

## 1. dataObjects — physical tables/views

```yaml
dataObjects:
  Orders:                         # data object name
    code: ORDERS                  # physical table/view name
    database: EDW                 # database
    schema: SALES_MART            # schema
    columns:
      Order ID:                   # column name — must be unique within this data object
        code: ID                  # physical column name
        abstractType: string      # see abstractType values below
      Amount:
        code: AMOUNT
        abstractType: float
        numClass: additive        # categorical | additive | non-additive
      Order Month:
        expression: "date_trunc('month', {Order Date})"  # holds month starts: grain inferred
        abstractType: date
      Month Key:
        code: MONTH_START
        abstractType: date
        grain: month              # optional: the grain the values already hold. A finer
                                  # grain asked of the column ("Month Key:day", a dimension
                                  # timeGrain: week) is refused (GRAIN_FINER_THAN_DECLARED);
                                  # quarter and year derive. A computed column that is one
                                  # date_trunc('<grain>', ...) call is read without it.
    joins:                        # optional — defined on fact tables
      - joinType: many-to-one     # many-to-one | one-to-one
        joinTo: Customers         # target data object name
        columnsFrom:              # at least one column (EMPTY_JOIN_COLUMNS)
          - Customer ID           # local column name
        columnsTo:                # as many, paired in order (JOIN_COLUMN_COUNT_MISMATCH)
          - Customer ID           # target column name
        pathName: buyer           # optional on a primary join: names this path
      - joinType: many-to-one     # a second join to the same target
        joinTo: Customers
        secondary: true           # inactive unless selected; requires pathName
        pathName: payer           # unique per (source, target) pair
        columnsFrom:
          - Payer ID
        columnsTo:
          - Customer ID
```

Each `(source, target)` pair has one primary join; further joins to the same
target are `secondary: true` and must carry a `pathName`
(`SECONDARY_JOIN_MISSING_PATH_NAME`; a repeated name is `DUPLICATE_JOIN_PATH_NAME`).
A secondary join is used only when a dimension pins it with `pathName` (below)
or a query swaps it in for the whole pair with
`usePathNames: [{source: Orders, target: Customers, pathName: payer}]`.

## 2. dimensions — named analytical dimensions

```yaml
dimensions:
  Customer Country:
    dataObject: Customers         # which data object owns this dimension
    column: Country               # column within that data object
    resultType: string            # data type of the result (informative only)
    timeGrain: month              # optional: year | quarter | month | week | day | hour
                                  # | fiscal_quarter | fiscal_year (settings.fiscalYearStartMonth,
                                  # see section 11)
                                  # REQUIRES the underlying column's abstractType to be
                                  # date, timestamp, or timestamp_tz. Setting timeGrain on
                                  # a string/int column is rejected at validation time
                                  # (error code TIME_GRAIN_ON_NON_TEMPORAL). The dimension's
                                  # resultType must also be wide enough to hold the bucket:
                                  # hour/minute/second need timestamp, and neither time nor
                                  # time_tz ever holds a grain, since a grain carries a date
                                  # (error code RESULT_TYPE_LOSES_GRAIN, raised at load and for
                                  # a query-time "dimension:grain" override). For text columns
                                  # encoding dates (e.g. '2024-03'), define a computed column
                                  # with to_date() and point the dimension at that.
    via: Orders                   # optional: force join path through this data object

  # Role-playing dimensions — same target, different join paths
  SalesEmployee:
    dataObject: Employees
    column: Name
    resultType: string
    via: Sales                    # reach Employees through Sales

  ReturnEmployee:
    dataObject: Employees
    column: Name
    resultType: string
    via: Returns                  # reach Employees through Returns

  # Role dimensions — same target joined twice from one data object
  Buyer Country:
    dataObject: Customers
    column: Country
    resultType: string
    via: Orders
    pathName: buyer               # read through Orders' join named 'buyer'

  Payer Country:
    dataObject: Customers
    column: Country
    resultType: string
    via: Orders
    pathName: payer               # read through the secondary join 'payer'
```

`via` alone reads through the primary join from `via` to `dataObject`. When
`via` joins that data object more than once, `pathName` pins the dimension to
one named join, primary or secondary. Each role compiles to its own aliased
join, so `Buyer Country` and `Payer Country` can appear in **one** query —
which `usePathNames` cannot do, since it swaps the pair's join for every
dimension at once. Role dimensions are pinned: `usePathNames` does not change
them. A role reaches only its own data object's columns, not objects joined
beyond it.

- `pathName` requires `via`, and must name a join declared directly on `via`
  that targets `dataObject` (`INVALID_DIMENSION_PATH`).
- `via` without `pathName` on a data object that `via` joins more than once
  warns `AMBIGUOUS_VIA`: it silently reads through the primary join.

## 3. measures — aggregations

```yaml
measures:
  Total Revenue:                  # measure name
    columns:                      # column references (for simple aggregations)
      - dataObject: Orders
        column: Amount
    resultType: decimal           # optional: inferred when omitted (count -> int,
                                  # sum/min/max -> the column's type, avg -> decimal
                                  # over int/decimal, float if a float column is read).
                                  # decimal is exact; a float sum/avg returns a double
    aggregation: sum              # see aggregation values below
    total: false                  # optional: grand total shorthand (= grain: { mode: FIXED })

  Profit:                         # expression-based measure
    resultType: decimal
    aggregation: sum
    expression: '{[Orders].[Amount]} - {[Orders].[Cost]}'  # {[DataObject].[Column]} syntax

  Revenue by Region:              # grain override — aggregate at region level
    resultType: decimal
    aggregation: sum
    expression: '{[Orders].[Amount]}'
    grain:
      mode: FIXED                 # FIXED or RELATIVE (default)
      include: [Region]           # aggregate at region level only

  Unfiltered Revenue:             # filter context — ignore query filters
    resultType: decimal
    aggregation: sum
    expression: '{[Orders].[Amount]}'
    filterContext:
      mode: FIXED                 # FIXED: ignore all query filters
                                  # RELATIVE: inherit and modify

  Filtered Measure:               # measure with a filter
    columns:
      - dataObject: Orders
        column: Amount
    resultType: decimal
    aggregation: sum
    filter:
      column:
        dataObject: Orders
        column: Status
      operator: equals            # equals | gt | gte | lt | lte | in | not_in | ...
      values:
        - dataType: string
          valueString: completed
```

## 4. metrics — composite calculations from measures

```yaml
metrics:
  Profit Margin:
    expression: '{[Profit]} / {[Total Revenue]}'  # {[Measure Name]} syntax
```

## abstractType Values

string, int, float, decimal, date, time, time_tz, timestamp,
timestamp_tz, boolean, json

## numClass Values (optional — classification of numeric columns to control aggregation behavior)

categorical, additive, non-additive

## Aggregation Values

Core: sum, count, count_distinct, avg, min, max,
any_value, median, percentile_cont, percentile_disc, first, last, mode, listagg

Percentiles take `percentile:` (0 < p < 1, at most 9 decimal places; 0.9 for
the 90th) and one column or an expression. `percentile_cont` interpolates
between the values around position p * (n - 1); `percentile_disc` is the first
value whose cumulative share reaches p, a value from the data:

```yaml
  P90 Order Value:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: percentile_cont
    percentile: 0.9
```

`first` / `last` take the value at the least / greatest key named in
`withinGroup` (required, no `order`): rows without a value or key are
skipped, a tie on the key goes to the least / greatest value. One row's
value; reaggregated with `sum` per account it is the semi-additive closing
balance (`population: dimension` + `carryForward: true` carries it into periods
without a row). Not on MySQL or Dremio:

```yaml
  Closing Price:
    columns: [{dataObject: Trades, column: Price}]
    aggregation: last
    withinGroup: {column: {dataObject: Trades, column: Traded At}}
```

Statistical (v2.6+): stddev, stddev_pop, variance, var_pop,
corr, covar_pop, covar_samp, regr_slope, regr_intercept

Vendor delegation (v2.7.7+): measure (aliases: agg, aggregate). Emits
`MEASURE(...)` and lets the engine resolve the aggregation via its
metric-view machinery. Only Databricks Metric Views accept this; every
other dialect raises `UNSUPPORTED_AGGREGATION_FOR_DIALECT`. `columns:`
may name one stored column, the metric view's measure column: the
measure compiles to `MEASURE(<column>)` and the query reads from that
data object (a query that would read from another one, or span facts
that cannot be joined, is refused with `INCOMPATIBLE_COMBINATION`).
Without `columns:` it compiles to `MEASURE("<measure_label>")`. A
measure with `aggregation: measure` must NOT specify `expression:`,
`filters:`, `total: true` or `defaultValue` — the engine owns
resolution. A period-over-period metric over it or beside it in a query,
and a cumulative `windowSpan` over it, are refused. Snowflake
Semantic Views use a separate `SEMANTIC_VIEW(...)` construct and are
out of scope.

```yaml
  Total Revenue:
    columns: [{dataObject: Sales, column: Total Revenue}]
    aggregation: measure
```

Single-column statistical aggregates (stddev, stddev_pop, variance, var_pop)
require exactly one column. Two-column aggregates (corr, covar_pop,
covar_samp, regr_slope, regr_intercept) require exactly two columns:

```yaml
measures:
  Revenue Spend Correlation:
    aggregation: corr
    columns:
      - dataObject: Orders
        column: Revenue
      - dataObject: Marketing
        column: Spend
```

Dialect coverage:

| Aggregation | Postgres | Snowflake | BigQuery | Databricks | DuckDB | ClickHouse | MySQL | Dremio |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| stddev, stddev_pop, variance, var_pop | yes | yes | yes | yes | yes | yes | yes | yes |
| covar_pop, covar_samp | yes | yes | yes | yes | yes | yes | no | yes |
| corr | yes | yes | yes | yes | yes | yes | no | no |
| regr_slope, regr_intercept | yes | yes | no | yes | yes | no | no | no |
| measure (Databricks Metric View) | no | no | no | yes | no | no | no | no |

Unsupported combinations raise `UNSUPPORTED_AGGREGATION_FOR_DIALECT` at
compile time — express via a derived metric (e.g.
`{[Covariance]} / {[Variance X]}`) if you need the gap covered.

## Metric Types

OBML supports five metric types — pick by setting `type:`:

- `derived` (default) — expression composing existing measures
- `cumulative` — windowed aggregation (running, rolling, grain-to-date)
- `period_over_period` — current vs. prior-period comparison
- `window` — single-row window functions (rank, lag, lead, ntile,
  first_value, last_value)
- `reaggregate` — a measure aggregated at a finer grain, then aggregated
  again (average revenue per customer, by country)

### Cumulative — partitioning by dimension (v2.6+)

The optional `partitionBy:` list adds `PARTITION BY` keys alongside the
implicit `ORDER BY <timeDimension>`. Useful for per-entity moving
averages, per-region running totals, etc.

```yaml
metrics:
  Revenue MA12 by Country:
    type: cumulative
    measure: Revenue
    timeDimension: order_month
    cumulativeType: avg
    window: 12
    partitionBy: [Country]
```

Every entry must be a dimension defined in the model and present in the
query's SELECT. `window: N` counts N periods of the time dimension's grain,
not N rows: a month without data still counts as one, and `avg` averages
the periods in the window that have data. A cumulative metric is always partitioned by the query's
other selected dimensions too (`Country, order_month, Revenue YTD` gives
each country its own year-to-date); dimensions over the same date column at
another grain do not partition. `partitionBy` adds keys on top.

A filter on the time dimension (or on another dimension over the same date
column) picks the periods shown; it does not cut what a cumulative or
period-over-period metric reads. Filtered to March-April, YTD for March still
includes January and February, and March's month-over-month change still
compares with February. A filter group counts when every filter in it is on
that column. Other filters limit the history as usual.

A query that does not select a cumulative metric's timeDimension evaluates it
as of one period, per group of its other dimensions: the value that period's
row would show with the time dimension selected. The period holds the query's
`asOf` date (QueryObject field, e.g. `asOf: 2025-12-17`), or else is the
latest period with data under the query's filters. Not under
`grouping: rollup/cube`, nor beside another dimension over the same date
column.

`cumulativeType` aggregates the measure's value per period. A `sum` over a
measure that does not add up across periods (any aggregation but sum or
count, or a distinct one) loads with a `NON_ADDITIVE_CUMULATIVE_SUM` warning: summed monthly distinct customers
count a customer once per month.

### Window — rank, lag, lead, ntile, first/last value (v2.6+)

```yaml
metrics:
  Revenue Rank by Quarter:
    type: window
    windowFunction: dense_rank
    measure: Revenue
    orderDirection: desc
    partitionBy: [Quarter]

  Revenue Prior Month:
    type: window
    windowFunction: lag
    measure: Revenue
    offset: 1
    timeDimension: order_month
    partitionBy: [Country]

  Revenue Quartile:
    type: window
    windowFunction: ntile
    measure: Revenue
    buckets: 4
    partitionBy: [Year]

  Revenue Moving Avg 3:
    type: window
    windowFunction: avg
    measure: Revenue
    timeDimension: Order Date
    frame: {preceding: 2}
```

- `windowFunction:` one of `rank | dense_rank | row_number | ntile |
  lag | lead | first_value | last_value | sum | avg | min | max | count`
  (required)
- `frame: {preceding: N}`: required for `sum | avg | min | max | count`
  (refused otherwise): a moving aggregate over the current row and the N
  rows before it, per group of the query's other dimensions, ordered by
  `timeDimension` (required, selected) ascending. It counts the rows the
  query returns, not calendar periods, and reads only rows the query's
  filters keep; for calendar windows use a cumulative metric
  (`window: N`, `windowSpan`). No `offset`, `buckets`, `defaultValue` or
  `orderDirection`; refused with ROLLUP / CUBE and with `fill`.
- `measure:` base measure (required except for ROW_NUMBER / NTILE that
  rank over time alone)
- `partitionBy:` dimensions to partition by (optional, default `[]`)
- `orderDirection:` `asc` or `desc` (default `desc`)
- `offset:` integer >= 1 (LAG/LEAD only)
- `buckets:` integer >= 2 (NTILE only)
- `timeDimension:` required for LAG/LEAD

Window metrics compose freely with derived metrics — e.g.
`'{[Revenue]} - {[Revenue Prior Month]}'`.

### Reaggregate — two-stage aggregation (v2.35+)

```yaml
metrics:
  Avg Revenue per Customer:
    type: reaggregate
    measure: Revenue        # stage 1: a measure (not a metric), unchanged
    per: [Customer]         # dimensions added to the query grain for stage 1
    aggregation: avg        # stage 2: sum | avg | min | max | count | median |
                            #   percentile_cont | percentile_disc (+ percentile:) |
                            #   first | last (by the one time dimension in per)

  Avg Orders per Customer:
    type: reaggregate
    measure: Orders Count   # synthesized counts work
    per: [Customer]
    aggregation: avg

  Avg Revenue per Repeat Customer:
    type: reaggregate
    measure: Revenue
    per: [Customer]
    aggregation: avg
    having:                 # optional: stage-1 groups to keep (all must hold)
      - {field: Orders Count, op: ">", value: 5}

  Avg Revenue per Customer (all):
    type: reaggregate
    measure: Revenue        # with defaultValue: 0, a non-buyer counts as 0
    per: [Customer]
    aggregation: avg
    population: dimension   # every customer, not only those with rows
```

Stage 1 computes the measure grouped by the query's dimensions plus `per`;
stage 2 applies `aggregation` to those values, grouped by the query's
dimensions. With `Country` selected: SUM(revenue) per Country, Customer, then
AVG per Country, so each customer counts once (unweighted). Stage 1 sees the
query's `where`, so only customers with rows count; a query's `having` filters
the final rows. Select it beside other measures (other facts too), in `having` and
`orderBy`, and inside derived metrics (`'{[Avg Revenue per Customer]} /
{[Revenue]}'`).

- `measure:` a measure; its `total`, `grain`, `filterContext` and dedup apply
  in stage 1, at the query's dimensions plus `per`. Or another reaggregate
  metric, which then is stage 1 with its own two stages (a cycle is refused).
  Or a cumulative metric, whose `timeDimension` `per` must name
  (`REAGGREGATE_CUMULATIVE_TIME_DIMENSION`): the average or last month-end
  YTD per year
- `having:` optional conditions on stage-1 groups (`field`/`op`/`value`, as a
  query filter); `field` is a measure computed in stage 1, not a metric
  (`REAGGREGATE_HAVING_MEASURE_ONLY`). No group left: NULL, or 0 for `count`
- `population:` `facts` (default) or `dimension`: stage 1 lists every member
  of the `per` dimensions from their own data object; one without rows takes
  the measure's `defaultValue` (0 for a count, else NULL). `per` entries are
  plain dimensions, no grain (written or declared)/`via`, no cumulative `measure`
  (`REAGGREGATE_POPULATION_PER`), no `having`
  (`REAGGREGATE_POPULATION_HAVING`); a query dimension describes the members
  or reads none of their objects (an order month: every member in every month
  the facts have), not both (`REAGGREGATE_POPULATION_GROUPING`); only filters
  on the members' objects limit them. Every member group is a row of the
  query; other measures report there their defaultValue, 0 for a count, else
  NULL
- `carryForward: true` (needs `population: dimension`,
  `REAGGREGATE_CARRY_FORWARD_POPULATION`): a member with no row in a period
  takes its latest earlier value (a balance between snapshots), read past a
  date filter; the periods are the query's dimensions on one date
  (`REAGGREGATE_CARRY_FORWARD_AXIS` for two dates)
- `per:` model dimensions, optionally at a time grain (`'Order Date:day'`); by
  `Order Date:month` that averages daily totals within each month (only days
  with rows count)
- `aggregation:` required; `avg` is exact over integers, `count` is bigint,
  `sum`/`min`/`max` keep the measure's type, `median`, `percentile_cont`
  and `percentile_disc` are typed as those measure aggregations are; the
  percentiles take `percentile:`; `first` / `last` take the value of the
  earliest / latest group by the one time dimension in `per` (a grain like
  `'Order Date:month'` or a date dimension; else `REAGGREGATE_ORDER_KEY`)
- `avg` over an average is refused (`REAGGREGATE_AVG_OF_AVG`): an `avg`
  measure, an `avg` reaggregate metric, or a `min`/`max`/`median`/percentile
  one over either
- Every `per` dimension already in the query (at its grain or finer):
  `REAGGREGATE_NO_OP` warning, except with `population: dimension`, which
  lists every member and so is no no-op
- Selects beside any measure or metric, including total/grain, filterContext,
  cumulative, period-over-period and window ones
- A window metric may name it as its `measure`: the window runs over its
  finished values (lag / rank of the average customer), and a formula reading
  that window is computed over the finished rows too. So may a cumulative
  metric (running / YTD / rolling of the average customer), reading past a
  time filter as usual; its time dimension must be selected
- Refused: `grouping: rollup/cube`, and a derived formula combining it with a
  total/grain, filterContext, cumulative or PoP component, or a window over
  anything else (`REAGGREGATE_COMBINATION_NOT_SUPPORTED`; select them side by
  side)

## 5. synonyms — alternative names (optional, LLM hints)

All five element levels (dataObject, column, dimension, measure, metric) support
an optional `synonyms` list — alternative names or terms that help LLMs
map natural-language questions to the correct model element:

```yaml
dataObjects:
  Customers:
    code: CUSTOMERS
    database: EDW
    schema: SALES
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

## 6. customExtensions — vendor-keyed metadata (optional)

All six levels (model, dataObject, column, dimension, measure, metric) support
an optional `customExtensions` array for vendor-specific metadata:

```yaml
customExtensions:
  - vendor: OSI
    data: '{"instructions": "Use for retail analytics", "synonyms": ["sales"]}'
  - vendor: GOVERNANCE
    data: '{"owner": "data-team", "classification": "internal"}'
```

Each entry has `vendor` (identifier string) and `data` (opaque JSON string).
OrionBelt preserves these during parsing but does not interpret them.

## 7. externalConceptMappings — links to governed business concepts (optional)

The model, a dataObject, a dimension, a measure or a metric may link to
concepts in an external ontology (a corporate glossary, FIBO, schema.org).
Descriptive metadata only: mappings never change compiled SQL, planning or execution.

```yaml
ontology:
  prefixes:
    corp: "https://ontology.example.com/business/"

measures:
  Revenue:
    aggregation: sum
    expression: "{[Orders].[Amount]}"
    externalConceptMappings:
      - concept: "corp:NetRevenue"          # compact IRI, or a full https://... IRI
        relation: exact                     # required: exact | close | broader | narrower | related
        justification: curated              # optional: curated | imported | generated | inferred | lexical
        source: "enterprise-finance-ontology"
        ontologyVersion: "2026.1"
        confidence: 1.0
        comment: "Approved by Finance Data Governance"
```

- `concept` is a compact IRI (`prefix:LocalName`, expanded with `ontology.prefixes`; \
`rdf`, `rdfs`, `owl`, `skos`, `xsd` are built in) or a full IRI (`https://...`, `urn:...`). \
An undeclared prefix is `UNKNOWN_ONTOLOGY_PREFIX`; a blank node, relative reference or \
malformed value is `INVALID_CONCEPT_IRI`.
- `relation` reads artifact-first in the SKOS direction: `broader` means the external \
concept is the *broader* one (the artifact is a narrower notion of it); `narrower` \
means the external concept is the narrower one. There is no implicit `exact`.
- One IRI carries one relation per object: the same expanded IRI twice is \
`DUPLICATE_CONCEPT_MAPPING`; twice with different relations is `CONFLICTING_CONCEPT_MAPPING`.
- Not on columns or joins: `customer_id` *identifies* a Customer rather than *being* one, \
which needs a more precise relation than this vocabulary offers.

## 8. rules — declarative business rules (optional)

A rule is a Boolean condition over dimensions, measures and metrics. No SQL.
Dimensions only: **row-level** (compiles to a WHERE predicate). Any measure or
metric: **aggregate**, evaluated at a declared `grain` (compiles to a query with
the condition as HAVING). `classification` / `eligibility` rules describe members
(evaluation returns the rows or groups the condition holds for); `validation` /
`constraint` rules state an invariant (evaluation returns the violations).

```yaml
rules:
  Electronics Sale:                     # row-level: dimensions only
    type: classification                # classification | validation | constraint | eligibility
    condition: {field: Product Category, op: "=", value: Electronics}
  High Return Rate:                     # aggregate: reads a metric, needs a grain
    type: classification
    grain: [Product Category]
    condition: {field: Return Rate, op: ">", value: 0.1}
  Healthy Category:
    type: validation
    severity: error                     # info | warning | error (validation / constraint only)
    grain: [Product Category]
    condition:
      all:                              # all | any | not, nestable
        - {field: Total Sales, op: ">", value: 0}
        - {not: {rule: High Return Rate}}   # references inline the other rule
```

- `condition` nodes are exactly one of: a comparison (`field` + `op` + `value`, the \
query filter operators; `exists` is not allowed), `all`, `any`, `not`, or `rule`.
- A referenced rule must have the same level and, for aggregate rules, the same \
`grain` (`RULE_REFERENCE_MISMATCH`); references form a DAG (`CYCLIC_RULE_REFERENCE`).
- An aggregate rule may compare only its grain dimensions, measures and metrics \
(`RULE_DIMENSION_OUTSIDE_GRAIN`).
- Errors: `UNKNOWN_RULE_FIELD`, `UNKNOWN_RULE`, `UNKNOWN_RULE_GRAIN`, `RULE_GRAIN_REQUIRED`, \
`RULE_GRAIN_NOT_ALLOWED`, `INVALID_RULE_CONDITION`, `INVALID_RULE_SEVERITY`, `RULE_PARSE_ERROR`.

## 9. Extending a model: inherits and extends

A model can build on another one instead of repeating it.

- `inherits`: load a child with `inherits: <model_id>` of a parent in the same \
session. The child declares no `dataObjects`; its dimensions, measures and metrics \
are added to the parent's, and one with a parent's name replaces it (with a \
warning). Static filters only accumulate (AND).
- `extends`: inline fragments merged, in order, into the model being loaded. A \
fragment declares no `dataObjects` and no `name`.

### On a curated model

When `GET /v1/settings` says `model_extensions: measures_metrics`, a curated model \
(`MODEL_FILES`) takes measures and metrics on top, for your session only:

- Load a fragment with `inherits: <model_id>` (the curated copy your session \
started with) or `inherits_curated: <name>` (a name from `GET /v1/models`). A \
one-shot batch takes `model_yaml` with `inherits_curated`.
- The fragment is a mapping that adds at least one measure or metric, and holds \
only `measures` and `metrics`, under names the curated model does not have (no \
dimension, measure, synthesized count or metric of it; compared without case).
- No `datasource` and no `extends`. The parent is always the curated model itself, \
never a model extended from one: to fix a fragment, load the corrected one over \
the curated model.
- Measures read the curated model's data object columns; metrics read its measures \
and the fragment's own. Refusals are 403 with a code: `CURATED_FRAGMENT_SHAPE`, \
`CURATED_FRAGMENT_KEYS`, \
`CURATED_NAME_TAKEN`, `CURATED_DATASOURCE`, `CURATED_BASE_REQUIRED`, \
`CURATED_SESSION`, `CURATED_FRAGMENT_REQUIRED`, `CURATED_EXTENSIONS_DISABLED`.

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

With `model_extensions: none`, curated models take no additions; with `full` \
(no `MODEL_FILES`), any model loads, `inherits` included. The measures and \
metrics a fragment adds are in every perspective of the curated model.

## 10. perspectives — named subsets of the model (optional)

```yaml
perspectives:
  finance:
    description: Sales here are net of returns.
    dimensions: [Region Name, Country Name]
    measures: [Total Sales, Sales Count]
    metrics: [Gross Margin]
    rules: [High Value Client]
```

- A name is lower case (a letter, then letters, digits, `_`), not reserved, not \
the model's own: it is also the perspective's table in OBSQL and the BI wires.
- A query with `"perspective": "finance"` names only its dimensions, measures and \
metrics; anything else, or a column, is `NOT_IN_PERSPECTIVE`. Its metrics still \
read the measures they are built on. The SQL is the same as without it.
- Listings take `?perspective=finance`; `GET .../perspectives` lists them. A \
session's perspective (`PATCH /v1/sessions/{id}` `{"perspective": "finance"}`) \
applies to every query and listing that names none.
- OBSQL: `SELECT "Country Name", "Total Sales" FROM finance`.
- Not a security boundary. Errors: `NOT_IN_PERSPECTIVE`, `UNKNOWN_PERSPECTIVE`, \
`UNKNOWN_PERSPECTIVE_MEMBER`, `INVALID_PERSPECTIVE_NAME`, `EMPTY_PERSPECTIVE`, \
`PERSPECTIVE_PARSE_ERROR`.

## 11. settings — model-wide options (optional)

```yaml
settings:
  defaultDialect: snowflake       # when a request names none
  defaultDataSource: warehouse    # configured data source the queries run on
  defaultTimezone: Europe/Berlin  # zone the timestamp columns without one were written in
  queryTimezone: Europe/Berlin    # zone queries read and report timestamps in
                                  # (default: defaultTimezone, else UTC)
  repeatedDSTHour: merge          # merge | separate (below)
  weekStart: monday               # monday | sunday
  fiscalYearStartMonth: 7         # 1-12, default 1 (below)
  expressionMode: permissive      # permissive | portable
```

`defaultNumericDataType` and `defaultLocale` are the other settings; \
`overrideDatabaseTimezone` is deprecated and has no effect.

### Time zones

A query reads and reports the model's timestamps in one zone, written into its \
SQL: the request's (`?timezone=`, `SET TIME ZONE` on the Postgres wire), else \
`queryTimezone`, else `defaultTimezone`, else UTC. A `timestamp_tz` is converted \
to it, a period is cut at its midnight, "today" is its date, and the results are \
labeled with it. The database session's zone never decides a result.

### repeatedDSTHour — the hour the clocks go back over

In the night Berlin's clocks go back, they show 02:30 twice, at 00:30 and at \
01:30 UTC. `repeatedDSTHour` says how a `timestamp_tz` is grouped then, without \
a grain or by the hour, minute or second:

- `merge` (default): one row per clock time, with the first of its two offsets \
(`02:30+02:00`; by the hour one row, `02:00+02:00`).
- `separate`: one row per moment (`02:30+02:00` and `02:30+01:00`; by the hour \
two rows). A filter value with an offset names one of the two, in `where` and \
`having` (`Order Hour = '2024-10-27T02:00:00+01:00'` is the second 02:00 hour); \
one without an offset matches both.

A day and longer is one period either way, and a `timestamp` (without a zone) \
holds no offset to tell its two times apart.

### fiscalYearStartMonth — fiscal years

The month (1 to 12, default 1) the model's fiscal year starts in. A fiscal year \
is named after the year it ends in: with `fiscalYearStartMonth: 7`, FY2027 runs \
from 1 July 2026 to 30 June 2027, and its first quarter is July to September \
2026. With the default January start, `fiscal_quarter` is `quarter` and \
`fiscal_year` is `year`.

- Grains `fiscal_quarter` and `fiscal_year`: a dimension's `timeGrain`, a \
query's `"Order Date:fiscal_quarter"`, a cumulative metric's `grainToDate` \
(fiscal year or quarter to date), and a period-over-period metric \
(`grain: fiscal_quarter`, `offset: -1`, `offsetGrain: fiscal_year`: the same \
fiscal quarter a year before). A bucket is the period's first day.
- A `relative` filter's `unit`: `{unit: fiscal_year, count: 1, calendar: true}` \
is this fiscal year.
- Period literals in a filter on a date: `'FY2027'`, `'FY2027-Q1'`.
- A fiscal quarter is read from a column of months for any start month, but \
from a column of calendar quarters (`grain: quarter`) only when the fiscal year \
starts in January, April, July or October (`GRAIN_FINER_THAN_DECLARED`).
- `date_trunc` in an expression takes no fiscal unit; a dimension's grain does.

{FUNCTION_CATALOG_SECTION}

## Key Rules

1. **Column names are unique within each data object**.
   Dimensions, measures, and metrics must be unique across the model.
2. Measure expressions use `{[DataObject].[Column]}` to reference columns.
3. Metric expressions use `{[Measure Name]}` to reference measures by name.
4. Joins are defined on fact tables pointing to dimension tables \
(many-to-one or one-to-one).
5. A dimension references exactly one `dataObject` + `column` pair.
6. A dimension may set `via` to force the join path through a specific \
intermediate data object (role-playing dimensions). The dimension's \
`dataObject` must be reachable from `via` in the directed join graph. When `via` joins `dataObject` more than once, add `pathName` to pick the join (role) the dimension reads through.
7. **Strict parsing (v2.7.2+)**: unknown keys on any OBML object are \
rejected with error code `UNKNOWN_PROPERTY`. A typo like `filtter:` or \
`columsFrom:` fails validation instead of being silently dropped — there \
is no flag to bypass this.

## Complete Minimal Example

```yaml
version: 1.0

dataObjects:
  Orders:
    code: ORDERS
    database: EDW
    schema: SALES
    columns:
      Order ID:
        code: ID
        abstractType: string
      Customer ID:
        code: CUST_ID
        abstractType: string
      Amount:
        code: AMOUNT
        abstractType: float
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom:
          - Customer ID
        columnsTo:
          - Cust ID

  Customers:
    code: CUSTOMERS
    database: EDW
    schema: SALES
    columns:
      Cust ID:
        code: ID
        abstractType: string
      Country:
        code: COUNTRY
        abstractType: string

dimensions:
  Customer Country:
    dataObject: Customers
    column: Country
    resultType: string

measures:
  Total Revenue:
    columns:
      - dataObject: Orders
        column: Amount
    resultType: decimal
    aggregation: sum

metrics:
  Revenue Per Order:
    expression: '{[Total Revenue]} / {[Order Count]}'
```

## Supported SQL Dialects

bigquery, clickhouse, databricks, dremio, duckdb, mssql, mysql, oracle, postgres, snowflake

## Workflow

1. `load_model(model_yaml)` — parse, validate, store → returns `model_id`
2. `describe_model(model_id)` — inspect data objects, dimensions, measures, metrics
3. `compile_query(model_id, dimensions=[...], measures=[...])` — generate SQL
"""


OBML_REFERENCE = _OBML_REFERENCE_TEMPLATE.replace(
    "{FUNCTION_CATALOG_SECTION}", _function_catalog_section()
)
