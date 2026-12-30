---
description: "How a semantic query becomes SQL: resolution, planning, optional wrapping for reaggregate, period-over-period, totals and cumulative metrics, then dialect-specific code generation."
---

# Compilation Pipeline

OrionBelt compiles semantic queries into SQL through a multi-phase pipeline: **Resolution**, **Planning**, optional **wrapping** (reaggregate, PoP, totals, cumulative), and **Code Generation**. Each phase transforms the query into a progressively more concrete representation.

```
QueryObject + SemanticModel
        |
        v
+-----------------+
|  Phase 1:       |
|  Resolution     |  -> ResolvedQuery
+--------+--------+
         |
         v
+-----------------+
|  Phase 2:       |
|  Planning       |  -> QueryPlan (SQL AST)
|  (Star or CFL)  |
+--------+--------+
         |
         v
+-----------------+
|  Phase 2.4:     |
|  PoP Wrap       |  -> 4-CTE date spine + period comparison
+--------+--------+
         |
         v
+-----------------+
|  Phase 2.5-2.6: |
|  Total Wrap     |  -> CTE + AGG(x) OVER (), or a CTE per grain, for totals
|  Cumulative Wrap|  -> CTE + window functions for cumulative metrics
+--------+--------+
         |
         v
+-----------------+
|  Phase 2.8:     |
|  Reaggregate    |  -> two-stage CTEs joined back on the dimensions
+--------+--------+
         |
         v
+-----------------+
|  Phase 3:       |
|  Code Generation|  -> SQL string
|  (Dialect)      |
+-----------------+
```

## Phase 1: Resolution

**Module:** `orionbelt.compiler.resolution`

The resolver transforms a high-level `QueryObject` (business names) into a `ResolvedQuery` (concrete column references and expressions).

### What Resolution Does

1. **Resolve dimensions** — Look up each dimension name in the model, find the source data object and column, apply time grain if requested
2. **Resolve measures** — Expand expression placeholders (`{[DataObject].[Column]}`) into column references, wrap in aggregation functions
3. **Resolve metrics** — Expand measure references (`{[Measure Name]}`), compose expressions
4. **Select base object** — Choose the primary fact table (prefers data objects with joins defined), re-anchoring on a common root when the measure's own source cannot reach the rest of the query
5. **Find join paths** — Use the join graph to find the minimal set of joins connecting all required objects
6. **Apply measure filters** — Measures with `filters` are wrapped in `CASE WHEN` inside the aggregate function
7. **Classify query filters** — Dimension filters -> WHERE, measure filters -> HAVING
8. **Resolve ORDER BY** — Map field names to dimension or measure expressions

### ResolvedQuery

The output of resolution contains everything the planner needs:

| Field | Type | Description |
|-------|------|-------------|
| `dimensions` | `list[ResolvedDimension]` | Resolved column refs with data object/field/source |
| `measures` | `list[ResolvedMeasure]` | AST expressions with aggregation |
| `base_object` | `str` | Selected fact table name |
| `required_objects` | `set[str]` | All data objects needed by the query |
| `join_steps` | `list[JoinStep]` | Ordered join sequence |
| `where_filters` | `list[ResolvedFilter]` | Dimension filter expressions |
| `having_filters` | `list[ResolvedFilter]` | Measure filter expressions |
| `order_by_exprs` | `list[tuple[Expr, bool]]` | (expression, is_descending) pairs |
| `limit` | `int | None` | Row limit |
| `requires_cfl` | `bool` | Whether multi-fact CFL planning is needed |
| `use_path_names` | `list[UsePathName]` | Secondary join overrides from the query |
| `dimensions_exclude` | `bool` | Whether to generate anti-join EXCEPT query |

### Base Object Selection

The base object is the query's `FROM` table, and every join path hangs off it.
It is normally the measure's own source object, which is right whenever that
object is the fact table. With several measure sources it is the one with the
most joins; between sources with as many joins, the one that reaches more of
the query's objects (its dimensions, measures and filters) without a
many-to-many join, so that one join tree is not planned as independent facts.
A source counts only if it reaches every other measure source that way: one
that reaches a measure source only through a many-to-many join would multiply
that measure's rows. Under `ROLLUP` / `CUBE` that preference applies only where at most one other
measure source is left: the star cannot add back the rows without children of
several of them, and a union of independent facts keeps them.

It is wrong when the measure lives on a *dimension* table. `Avg Customer Age`
grouped by `Category` would anchor on `Customers`, and because joins are
declared many-to-one and traversed forward-only, `Customers` reaches nothing —
so the query failed with `UNREACHABLE_REQUIRED_OBJECT` even though `Sales`
joins to both `Customers` and `Products`.

Such a query is not multi-fact, only single-fact viewed from the wrong end. When
the chosen base cannot reach every required object, resolution re-anchors on
`JoinGraph.find_common_root()` — here `Sales` — and the query plans as an
ordinary star, with the measure deduplicated on the replicated side (see
[Grain Deduplication Wrap](#phase-22-grain-deduplication-wrap)).

The fallback is narrow by design, so it can only turn an error into a result and
never re-plan a query that already works:

- Only when there is exactly **one** measure source object, or several that the
  chosen base reaches: `Total Credit` on `Customers` and `Total Population` on
  the `Regions` it joins are one fact, and grouped by `Order Month` they
  re-anchor on `Orders` as a single source would. Reaching them through a
  many-to-many join does not count, and neither does it under `ROLLUP` / `CUBE`,
  where the star would lose their rows without children. Independent facts
  keep their original base, so CFL detection — which runs on the base object
  immediately afterwards — is untouched.
- Only when that base genuinely cannot reach the rest, the case that errors today.
- Only when a common root exists. With no connecting object the original base
  stands and the unreachable error still fires, rather than a silent cross join.

### Join Graph

**Module:** `orionbelt.compiler.graph`

The `JoinGraph` uses [networkx](https://networkx.org/) to model data object relationships:

- **Undirected graph** for finding shortest paths between data objects
- **Directed graph** for cycle detection, reachability checks, and common root computation
- `find_join_path(from_objects, to_objects)` returns the minimal `JoinStep` sequence
- `descendants(node)` returns all nodes reachable via directed join paths from the given node
- `find_common_root(required_objects)` finds the deepest directed ancestor that can reach all required objects — used by the CFL planner to select the FROM base for each UNION ALL leg
- `build_join_condition(step)` generates equality conditions from field mappings
- Accepts optional `use_path_names` to activate secondary joins — when a secondary override is active for a `(source, target)` pair, the primary join is replaced by the matching secondary join

**Dimension roles.** Before resolution, `expand_role_objects` (`orionbelt.models.roles`) turns every dimension with `via` + `pathName` into a *role object*: a leaf copy of its data object named `<dataObject>__<via>__<pathName>` (numeric suffix if taken), joined from `via` by that named join's columns. Role dimensions point at the copy, so the join graph, planners and wrappers treat each role as an ordinary data object and join the table once per role under its own alias. Role objects exist only for the compile and are never persisted.

```python
# Example: Orders -> Customers join
JoinStep(
    from_object="Orders",
    to_object="Customers",
    from_columns=["Customer ID"],
    to_columns=["Customer ID"],
    join_type=JoinType.LEFT,
    cardinality=Cardinality.MANY_TO_ONE,
)
```

## Phase 2: Planning

The planner converts a `ResolvedQuery` into a `QueryPlan` containing an SQL AST (`Select` node).

### Star Schema Planner

**Module:** `orionbelt.compiler.star`

Used for single-fact queries (most common case). Builds a straightforward SELECT with joins:

```
SELECT  dimension_columns, aggregate_expressions
FROM    base_fact_table
JOIN    dimension_table ON condition
WHERE   dimension_filters
GROUP BY dimension_columns
HAVING  measure_filters
ORDER BY ...
LIMIT   ...
```

The planner uses the `QueryBuilder` fluent API to construct the AST:

```python
builder = QueryBuilder()
builder.select(...)           # dimensions + measures
builder.from_(fact_table)     # base fact
builder.join(dim_table, on=condition)  # each join step
builder.where(filter_expr)    # WHERE conditions
builder.group_by(dim_cols)    # GROUP BY
builder.having(having_expr)   # HAVING conditions
builder.order_by(expr, desc=True)
builder.limit(1000)
plan = QueryPlan(ast=builder.build())
```

### CFL Planner (Composite Fact Layer)

**Module:** `orionbelt.compiler.cfl`

Used for multi-fact queries — when measures come from truly independent fact tables that are not reachable from each other via directed join paths. The CFL planner uses a **UNION ALL** strategy:

1. **Groups measures by source data object** — Identifies which measures belong to which fact table
2. **Finds common root per leg** — Each leg uses `JoinGraph.find_common_root()` to find the deepest directed ancestor covering all required objects (dimension objects + measure source) for that leg
3. **Validates fanout** — Ensures dimensions are compatible across facts
4. **Builds UNION ALL legs** — Each fact leg starts FROM the common root, JOINs to reach all required objects, SELECTs conformed dimensions + its own measures (with NULL for the other facts' measures)
5. **Combines into a CTE** — The legs are combined with `UNION ALL` into a single `composite_01` CTE
6. **Outer aggregation** — The outer query aggregates over the union, grouping by conformed dimensions

!!! note "CFL trigger"
    CFL is only activated when measure source objects are truly unreachable from the base object via directed join paths. If all measure sources are reachable from a single fact table, the star schema planner is used instead — even when measures reference columns from different data objects.

```sql
WITH composite_01 AS (
  SELECT country, price * quantity AS revenue, NULL AS return_count
  FROM orders JOIN customers ON ...
  UNION ALL
  SELECT country, NULL AS revenue, 1 AS return_count
  FROM returns JOIN customers ON ...
)
SELECT
  country,
  SUM(revenue) AS revenue,
  COUNT(return_count) AS return_count
FROM composite_01
GROUP BY country
```

On Snowflake, `UNION ALL BY NAME` is used instead, so each leg only selects its own measures (no NULL padding needed).

If there is only one fact table, the CFL planner delegates to the Star Schema planner.

### Dimension-Only Queries

Queries with only dimensions (no measures) are supported. When dimensions come from multiple data objects, the resolver looks for the data objects that join all of them (`JoinGraph.minimal_roots()`), leaving out one that reaches them only through another:

- **One such data object**: it is the base of a star query, joining the dimensions' tables.
- **Several**: each holds its own combinations. With Orders and Returns both joining Customers and Products, region by category is the pairs ordered *or* returned. The CFL planner builds a leg on each and combines them with `UNION ALL`, and the outer query groups by the dimensions. No data object is preferred over another, so the answer does not depend on their names.

A WHERE filter counts as one of the objects a data object has to reach: a filter on an Orders column leaves Orders alone. To read the combinations of one fact, select one of its measures. If dimensions span independent branches that no data object joins, the CFL planner builds separate legs, each joining through its own fact table, and combines them the same way.

### Dimension Exclusion (EXCEPT Pattern)

When `dimensionsExclude: true` is set on a dimension-only query, the CFL planner generates an anti-join using SQL `EXCEPT`:

```sql
WITH dim_group_0 AS (
  SELECT DISTINCT "Directors"."NAME" AS "Director"
  FROM directors AS "Directors"
),
dim_group_1 AS (
  SELECT DISTINCT "Producers"."NAME" AS "Producer"
  FROM producers AS "Producers"
),
all_pairs AS (
  SELECT "dim_group_0"."Director", "dim_group_1"."Producer"
  FROM dim_group_0, dim_group_1
),
existing_pairs AS (
  SELECT "Directors"."NAME" AS "Director", "Producers"."NAME" AS "Producer"
  FROM movie_directors AS "Movie Directors"
  JOIN movies AS "Movies" ON ...
  JOIN movie_producers AS "Movie Producers" ON ...
  JOIN directors AS "Directors" ON ...
  JOIN producers AS "Producers" ON ...
  GROUP BY "Directors"."NAME", "Producers"."NAME"
),
non_combinations AS (
  SELECT ... FROM all_pairs
  EXCEPT
  SELECT ... FROM existing_pairs
)
SELECT "non_combinations"."Director", "non_combinations"."Producer"
FROM non_combinations
```

The dimensions are partitioned into independent groups based on the join graph. Each group gets a CTE with distinct values, and the `all_pairs` CTE uses an implicit cross join (comma-separated FROM) to produce all possible combinations. The `EXCEPT` clause removes existing combinations found through the fact/bridge tables.

## Phase 2.2: Grain Deduplication Wrap

**Module:** `orionbelt.compiler.grain_dedup`

Joins are declared from the *many* side (`joinType: many-to-one`), and the join
graph only traverses them forward — reverse traversal is rejected outright,
because it would multiply the base table's rows. A forward many-to-one is safe
for a measure sourced from the many side, which is the side that sets the query
grain.

It is **not** safe for a measure sourced from the *one* side. Joining `Sales` to
`Products` repeats each product row once per sale, so `SUM(Products.Stock On Hand)`
grouped by `Sales.Region` would count each product once per sale it appeared in.

When that happens, the affected measures are lifted into their own CTE and
aggregated over rows deduplicated on the source object's `primaryKey` (falling
back to the join's `columnsTo`), then joined back onto the query grain:

```sql
WITH __ob_main AS (                       -- measures at the base (sale) grain
  SELECT region, SUM(s.quantity) AS "Sold Quantity"
  FROM sales s LEFT JOIN products p ON s.product_id = p.id
  GROUP BY region
), __ob_dedup_0 AS (                      -- one row per (region, product)
  SELECT "Region", SUM(__ob_c0) AS "Total Stock On Hand"
  FROM (
    SELECT DISTINCT s.region AS "Region",
           p.id AS __ob_k0, p.stock_on_hand AS __ob_c0
    FROM sales s LEFT JOIN products p ON s.product_id = p.id
  ) __ob_dedup_src_0
  WHERE __ob_k0 IS NOT NULL
  GROUP BY "Region"
)
SELECT __ob_main."Region", __ob_main."Sold Quantity",
       __ob_dedup_0."Total Stock On Hand"
FROM __ob_main LEFT JOIN __ob_dedup_0 ON ...
```

A measure is only rewritten when **every** column it reads comes from one
replicated object. A measure that mixes grains — `{[Sales].[Quantity]} *
{[Products].[List Price]}` — is evaluated per sale and is already correct, so it
is left alone. `min`, `max`, `count_distinct`, and `any_value` return the same
answer over duplicated rows and are also left alone, as is any measure with
`distinct: true` — `AGG(DISTINCT x)` cannot see replication, and a `count` +
`distinct` over the parent key is the most common one-side measure there is —
unless the products without a sale are added (below), which join deduplicated
rows only.

A one-side measure queried *on its own* is handled too. Anchoring the base on
that measure's own source would reach nothing, so resolution re-anchors on the
common root that reaches every required object (see *Base object selection*
below) and the query plans as an ordinary star.

!!! warning "Deduplicated groups overlap"
    Per-group values are correct, but a product sold in two regions is counted
    in both, so the column does **not** add up to the product catalogue's grand
    total. Queries that trigger this rewrite carry a `FAN_TRAP_RISK` warning
    saying so. Query the measure at its own grain for a total that adds up.

#### Parents without children

Read from the sales, a product never sold is in no row. Left there, a product
measure would depend on what else is selected: `Product Count` would count
every product alone and only the sold ones beside `Sold Quantity`. So the
products without a sale are added as rows of their own, read from `products`
without joining `sales` (`NOT EXISTS` a sale), beside the deduplicated sale
rows. The two sets do not overlap, and neither multiplies the other. Grouped
by a sales column, those products are its `NULL` group, and a sale with no
product stays a row too: every measure adds up to what it reads alone.

The products' CTE then reads every row `main` does plus those products, so it
has every group of the query and drives it. Its groups come from every row, a
sale with no product included; its values come from the rows that have a
product only, exactly as before, so no expression over a missing product's
columns adds anything (`COALESCE(stock, 0) + 1` would add 1), and ClickHouse's
default for an unmatched non-Nullable column is never read. A group without
products reads `NULL`, a count 0, a measure with a `defaultValue` that default:

```sql
WITH __ob_main AS ( ...as above... ),
__ob_dedup_src_0_rows AS (
  SELECT DISTINCT s.region AS "Region", p.id AS __ob_k0, p.stock_on_hand AS __ob_c0
  FROM sales s LEFT JOIN products p ON s.product_id = p.id
  UNION ALL
  SELECT DISTINCT NULL, p.id, p.stock_on_hand
  FROM products p
  WHERE NOT EXISTS (SELECT 1 FROM sales s WHERE p.id = s.product_id)
),
__ob_dedup_0 AS (                         -- groups from every row,
  SELECT g."Region", v."Total Stock On Hand", v."Products Count"
  FROM (SELECT DISTINCT "Region" FROM __ob_dedup_src_0_rows) g
  LEFT JOIN (                               -- values from the product rows only
    SELECT "Region", SUM(__ob_c0) AS "Total Stock On Hand", COUNT(1) AS "Products Count"
    FROM __ob_dedup_src_0_rows WHERE __ob_k0 IS NOT NULL GROUP BY "Region"
  ) v ON g."Region" IS NOT DISTINCT FROM v."Region"
)
SELECT d."Region", m."Sold Quantity", d."Total Stock On Hand", d."Products Count"
FROM __ob_dedup_0 d LEFT JOIN __ob_main m ON d."Region" IS NOT DISTINCT FROM m."Region"
```

A `WHERE` the added rows cannot pass (`Region = 'north'`, which their `NULL`
region fails) adds nothing, and the query plans as before. The rows are added
for each object whose measures are read through the base, a set of their own
(customers without orders and products never ordered, beside the order rows);
with several, the query's groups are listed from every CTE. An object whose
measures are all totals (`total: true`) or at a coarser `grain` has no CTE at the query's grain to
carry their group, so those rows are listed among the groups directly: the
`NULL` group is there whichever of the object's measures are selected. A
period-over-period query adds them to its own rows (see
[Period-over-Period](period-over-period.md)). A nested object, a measure with
`allowFanOut: true`, or several such objects under `ROLLUP` / `CUBE` keep the
plan as it was. Under `ROLLUP` / `CUBE` every
grouping set is deduplicated on its own rows (below), and those rows include the
products without a sale too, so the subtotals and the grand total count them. A measure `filters:`
clause that only such rows can pass (`notset` on a sale column) is refused
there instead (`FILTER_ADMITS_ROWS_WITHOUT`). A reaggregate over a sales
dimension (`per: [Sale]`) sees those products as its `NULL` group; filter it
out (`Sale` `set`) to average over the sales alone.

!!! note "In a multi-fact plan"
    A multi-fact query is a `UNION ALL` whose legs *project* the values to
    aggregate rather than aggregating them, and the join that replicates a
    one-side object lives inside one leg. That leg flags the first row of each
    object row per group, `ROW_NUMBER() OVER (PARTITION BY <dimensions>,
    <object key>) = 1` where the key is present, the other legs pad the flag,
    and the outer aggregate reads its whole input only on flagged rows:
    `SUM(CASE WHEN "Stock__first" = 1 THEN "Stock" END)`. Each object row counts
    once per group, as in a single-fact plan; a coalesced dimension partitions
    by the `COALESCE` the outer query groups by. Refused instead: a measure
    aggregating several columns (a multi-column `count_distinct`, a two-column
    statistic), whose columns the union carries apart, and a coarser grain over
    the groups (`total: true`, a `grain` override, `ROLLUP` / `CUBE`), which
    would add up groups sharing an object row.

A `total: true` measure is deduplicated at **no** grain: one row per source
object row across the whole query, in its own `dedup_total_N` CTE that is
`CROSS JOIN`ed in. It cannot be a window over this pass's output, because those
per-group values belong to overlapping groups — a product sold in two regions is
legitimately in both — so `SUM(...) OVER ()` would double count. With stock
100/110/300 and the first product sold in both regions, the grand total is 510;
summing the per-group values (210 + 400) gives 610.

A `grain` override is deduplicated the same way at its own grain: the columns
the override keeps, in a `dedup_grain_N` CTE grouped by them and joined back on
them alone. By region and category, a stock measure with `keepOnly: [Region]`
counts each product once per region (north 210, south 400) and shows that on
every category row of the region; a window partitioned by region over the
per-category values would count a product once per category instead. The same
holds for a deduplicated component of a split metric with `total` or `grain`,
so a share of the grand total or of the region's stock is computed from
deduplicated values on both sides.

A split metric's other components are read from the pass's CTEs too, where no
later wrapper can reach the fact tables. So a fact-side component with `total`
or `grain` (stock per *grand total* of units sold) is computed by the dedup pass
as well, at its own grain: the query's own FROM, joins and WHERE, aggregated in
an `at_total_N` CTE with no `GROUP BY`, or an `at_grain_N` CTE grouped by the
override's columns. A fact-side measure is not replicated by the query's joins,
so it needs no `DISTINCT`. Any other metric in the query that reads the same
component is rebuilt from that column as well, rather than from an aggregate at
the query's grain.

With **`ROLLUP` / `CUBE`** a subtotal row is a group of its own, and adding
up the groups below it would count again an object row they share: a product
sold in two regions is in both regions' stock. So each dedup CTE is built once
per grouping set, deduplicated at that set's grain, the dimensions it rolls
up `NULL` and their `GROUPING()` flags constant, and the sets are stacked with
`UNION ALL`. It joins back on the dimensions and the flags, which tell a
subtotal's `NULL` from a `NULL` value. The grand total then counts each product
once (510), not the regions' sum (610). With products without a sale added
(above), each set's rows include them, so this CTE has every group of every set
and drives the query, `main` matched on the flags as well.

A **period-over-period** query is rebuilt from its source rows onto a date
spine (see below), so it deduplicates them itself rather than through these
CTEs. Each replicated object gets a first-row flag in the source,
`ROW_NUMBER() OVER (PARTITION BY <period>, <dimensions>, <object key>) = 1`, and
a deduplicated measure reads that object's columns only on the flagged row,
`SUM(CASE WHEN flag = 1 THEN stock END)`: each row of the object counts once per
period and group, the rows a `DISTINCT` would keep, inside `pop_base`'s single
`GROUP BY`. The look-back for a time-filtered query does the same. A PoP query
with a deduplicated measure still refuses the other wrappers (totals,
filterContext, cumulative, window), whatever they apply to.

A deduplicated `count` reads `0`, not `NULL`, when a group has no matching
rows on the joined object: that group contributes no row to the dedup CTE, so
the join back would otherwise yield `NULL`. Other aggregations keep `NULL`,
which is what SQL returns for an empty input, unless they declare a
`defaultValue`, which is applied at that join.

### Metrics over a deduplicated component

The planner inlines a metric's components into one expression, which over a
replicating join would read the inflated value. When any component needs
deduplication the pass splits that expression back apart: each component is
computed on its own — the deduplicated ones in a dedup CTE, the rest in
`__ob_main` — and the metric's formula is rebuilt over those columns in the
outer projection, with its declared `dataType` cast reapplied.

```sql
SELECT __ob_main."Region",
       CAST(__ob_dedup_0."Total Stock On Hand"
            / __ob_main."Sold Quantity" AS DECIMAL(18, 6)) AS "Price per Unit"
FROM __ob_main LEFT JOIN __ob_dedup_0 ON ...
```

A metric over a **window** metric (`{[Stock Rank]} * 2`) is not rebuilt here:
the window pass computes it, in its outer SELECT over this pass's output, where
the fact tables are gone. So this pass projects every input it reads under its
own name instead: each window's base measure, deduplicated if it is one, and
the formula's other components, aggregated in `__ob_main` otherwise. The window
pass reads them by name rather than rebuilding their aggregates.

A component that is also selected in its own right is computed once and read
twice. A metric that also has a `filterContext` component is split again by that
pass, which reads each deduplicated component by name from this query's
output. A cumulative or window metric works the same way: its base measure is
split out, and the wrapper windows over that column by alias.

### `HAVING` on a deduplicated measure

`HAVING` is applied inside `__ob_main`, where a deduplicated measure does not
exist yet. Predicates that reference one move to the outer query's `WHERE`
instead — that query is already one row per query grain, so the filter means
the same thing. Predicates on base-grain measures stay where the planner put
them, so a query can mix the two:

```sql
WITH __ob_main AS (
  ... GROUP BY region HAVING SUM(s.quantity) > 5
), __ob_dedup_0 AS ( ... )
SELECT ...
FROM __ob_main LEFT JOIN __ob_dedup_0 ON ...
WHERE __ob_dedup_0."Total Stock On Hand" > 250
```

A predicate that constrains a deduplicated measure *and* a dimension in one
group is refused: only the measures survive as columns out there, so the
dimension's physical column reference would have nothing to bind to.

### Refused combinations

Set `allowFanOut: true` on a measure to opt out and aggregate the duplicated
rows as-is. Combinations the rewrite cannot express raise a fanout error rather
than return an inflated number:

| Combination | Why |
|---|---|
| Period-over-period together with totals, filterContext, cumulative or window | PoP deduplicates its own source rows, and the dedup CTEs those wrappers read are not built |
| `ROLLUP` / `CUBE` with a `total` or `grain` override on a deduplicated measure, or with any other wrapper | Each grouping set is deduplicated at its own grain (see above); an override's grain, or a wrapper reading the rows, would combine those again |
| A deduplicated measure reached through a **cumulative** or **period-over-period** metric inside a derived one | Those wrappers rebuild their base measure from the fact tables, which a dedup CTE cannot serve (nesting them is refused at model load anyway). Window metrics, and nested *derived* metrics, are followed |
| `total: true` or a `grain` override on a **filterContext** component of a split metric | That component comes from a scan of its own, which has not been composed with an override over a split metric. On a deduplicated or a fact-side component the dedup pass computes it instead (see above) |
| A measure `withinGroup:` column reaching outside the dedup object | See below |

Anything an aggregate reads beyond its own value columns has to be projected
into the deduplicating inner `SELECT` so the rendered aggregate can reference it:
a `withinGroup:` column becomes the aggregate's `ORDER BY`. Whatever is projected
joins the `DISTINCT`.

A reference to the deduplicated object itself is harmless, because its columns
are fixed by the key being deduplicated on. One that reaches any other object is
not: the rows collapse to one per *(grain, product, referenced value)* instead of
one per *(grain, product)*, and a product with two sales on different dates would
be listed twice by a `LISTAGG` ordered by the sale date. Reference the
deduplicated object instead, or query the measure at its own grain.

A `filters:` predicate is different, because it only decides which rows
contribute: rendered as `CASE WHEN <filter> THEN value END`, it gives `NULL` to
the others, and every aggregate skips `NULL`. A predicate on the deduplicated
object stays inside the aggregate. One that reaches another object is applied to
the rows *before* they are deduplicated, as the `WHERE` of that measure's
deduplicating `SELECT`, so its columns never reach the `DISTINCT`:

```sql
-- Stock of the products with a sale of more than one unit, each product once
SELECT SUM(stock_on_hand)
FROM (SELECT DISTINCT products.id, products.stock_on_hand
      FROM sales LEFT JOIN products ON sales.product_id = products.id
      WHERE sales.quantity > 1)
```

Measures with the same filter share one deduplicating `SELECT`; a measure without
it, or with another, gets its own, so a filter never narrows a measure that does
not declare it. A group the filter empties has no row there, and reads the
measure's `defaultValue` (a count reads 0).

A product with no sale is in none of the sale rows. That is right for
`quantity > 1`, which no such product satisfies, and wrong for a filter that
holds with every sale column `NULL` (`notset`, a `NOT`, an `OR` with a product
condition). For such a filter the products without sales are added as rows of
their own, read without joining the sales, with the filter evaluated for them
over `NULL` sale columns: the same leg as a `WHERE` that admits them (see
[Query Language](query-language.md)). Where that leg cannot be built
(a nested object, several such objects under `ROLLUP` /
`CUBE`, or under `ROLLUP` / `CUBE` every measure on that object filtered so) the query is refused with `FILTER_ADMITS_ROWS_WITHOUT` rather than answered without
them.

A join through a bridge table works the same way. Grouped by what the bridge's rows name
(a movie's director, the director's country), a movie with two directors is on two rows,
and two directors can share a group. Its measures are aggregated over rows deduplicated on
the movie's key, so each group counts each movie once: a movie whose two directors share a
country counts once for that country. Without a `primaryKey` on the movie, the query is
refused rather than guessed at. An anchored measure is deduplicated the same way, on
its anchor's key (the movie, or the customer for a key two facts share): its other
facts are joined per key, so it counts each movie once per group too, at every subtotal
of a rollup or cube as well, its own `filters:` included, also on a column computed
from another data object. Filtered by the directors without grouping by them, no
group tells a movie's copies apart, and the query is refused (`FANOUT`).

## Cross-fact measure expressions

**Module:** `orionbelt.compiler.anchored`

A measure whose `expression` reads columns from two facts has to say which rows
it runs over. `SUM({[Sales].[Qty]} * {[Returns].[Qty]})` is not a quantity until
something decides whether it is summed per sale, per return, or per shared key:
the three give different answers on the same data.

Three rules settle it, checked in order.

### 1. A declared join path wins

If the model already joins the two objects, that join is used and nothing is
conformed. The query bases at the object that can reach the others, which is not
necessarily the one with the most joins:

```sql
-- Returns -> Sales is declared many-to-one, so Returns is the base
FROM "returns" AS "Returns"
LEFT JOIN "sales" AS "Sales" ON "Returns"."returnsalesid" = "Sales"."salesid"
```

Only a measure that *by itself* reads several objects constrains the base. Two
independent measures in one query stay on their own plans, so an ordinary
multi-fact query is unaffected.

### 2. Otherwise `anchor:` names the grain

```yaml
measures:
  Return Rate:
    aggregation: avg
    resultType: float
    anchor: Returns                                     # evaluate per Returns row
    expression: '{[Returns].[Qty]} / {[Sales].[Qty]}'
```

Each fact the anchor cannot reach is aggregated to the key it shares with the
anchor, then joined many-to-one, so the anchor keeps its own grain and nothing
fans out:

```sql
SELECT AVG("Returns"."qty" / COALESCE("__ob_conf_0"."__ob_av0", 0)) AS "Return Rate"
FROM "returns" AS "Returns"
LEFT JOIN (
  SELECT "Sales"."datekey" AS "__ob_ak0", SUM("Sales"."qty") AS "__ob_av0"
  FROM "sales" AS "Sales" GROUP BY "Sales"."datekey"
) AS "__ob_conf_0" ON "Returns"."datekey" = "__ob_conf_0"."__ob_ak0"
```

The conformed side is one row per key, which is what makes the join safe. The
foreign column is conformed with `SUM`, the aggregate that makes its value
independent of how many rows the foreign fact happens to have per key.

`anchor:` may name one of the facts the expression reads, or a data object all
of them join to. Anchoring on a fact evaluates per row of that fact; anchoring
on a shared dimension conforms every fact to it.

### 3. Otherwise the shared key, with a warning

With no `anchor:`, both facts are conformed to the one data object they both
join to, and `CONFORMED_GRAIN_ASSUMED` records the choice.

That reading is the default because it is the only symmetric one. `a * b` and
`b * a` are the same product, so they must return the same number; anchoring on
whichever operand is written first does not (`AVG` 22 against 29.33 on the same
rows). A `SUM` of a product is the same under every reading, so such an
example cannot tell you which rule is in effect; a `SUM` with a term reading one
fact alone is not (see below).

Facts sharing *several* dimensions raise `ANCHOR_REQUIRED_AMBIGUOUS_KEY` rather
than picking one, because conforming at each gives a different answer.

### Several anchors in one query

Each anchored measure runs on its anchor's own rows. Two measures with different
anchors are two grains, so the query computes each in a union leg of its own,
the same way it combines independent facts:

| Measure | Anchor | Evaluated |
|---|---|---|
| `SUM({[Orders].[Amount]} - {[Returns].[Amount]})`, no `anchor:` | `Customers` | Once per customer |
| The same expression with `anchor: Orders` | `Orders` | Once per order |

Asked together, by region, each column is what that measure returns alone.
Measures with the same anchor, and ordinary measures on the anchor's own fact,
share one plan.

### A fact with no rows for an anchor row

A conformed value is the `SUM` of a fact's rows for one key. When the fact has
no rows for an anchor row, that sum is 0, so the expression still counts what
the other facts hold:

| Customer | Orders | Returns | `SUM(orders.amount - returns.amount)` adds |
|---|---|---|---|
| C1 | 300 | 25 | 275 |
| C2 | 50 | none | 50 |
| C4 | none | 10 | -10 |

The total is what the facts hold, ordered minus returned. Read as SQL's `NULL`,
the missing sum took the whole term with it, and C2 and C4 dropped out of the
total.

When the expression reads only conformed facts, an anchor row with rows in
**none** of them stays `NULL`: a customer with no orders and no returns adds
nothing, and a group of such customers is `NULL`, as any `SUM` over no rows is,
so a `defaultValue` applies to it. A measure filter on the anchor (`Region` is
not `NOWHERE`) chooses which customers count and does not change this.
A fact whose rows hold only `NULL` in the column summed counts like a fact with
no rows.

A ratio whose conformed denominator is missing divides by 0 and returns
`NULL`. `AVG`, `MIN` and `MAX` count every anchor row with at least one fact:
the C2 row above enters an `AVG` with 50.

### Filters on a conformed fact

A filter on a fact the anchor conforms chooses that fact's rows, so it is
applied inside the conformed subquery, before they are aggregated to the shared
key. This holds for a query `where`, a static model filter and the measure's own
`filters:`. An object reached only through the conformed fact is joined inside
the subquery, by the route the query names (`via`, `usePathNames`). A filter on a
dimension whose `via` only the conformed fact reaches is applied there too, even
where the anchor reaches the same data object in another role. So is a filter on a
data object a `usePathNames` entry leads to from there. Where the query joins
the filtered data object itself, to show it, the filter restricts those rows too,
as well as the conformed fact's rows in the subquery; a static model filter always
restricts the anchor's rows, whatever role or path the query names. A dimension whose
`via` only the conformed fact reaches, selected by the query, is shown in that role,
and a filter on it is applied in the subquery too. A static model filter also holds
inside the subquery wherever its fact reaches the filtered data object without repeating
rows (the returns' date, through C), and wherever the subquery joins that data object for
another filter, a static one too, by a one-to-one join walked backwards too. It is joined
after the subquery's other filters, also when the query repeats it, alone or in an AND
group, and for a `notblank` too, which is two conditions. Where the model has the same
filter twice, once applied where relevant and once enforced, a query repeating it repeats
the enforced one. An unnested array repeats rows (one per element), so a static filter
whose data object the subquery reaches through an unnest is left to the anchor's rows,
also where a longer route without one exists: the route the subquery takes decides. Such
a filter is left out alone. Another static filter whose own route keeps the rows one each
still holds, even where the first one's route would have led it through the unnest too,
or where filters added together led its route through one: it is tried again against the
filters that stay. With two anchored measures in one query, each subquery applies the
static filters its own anchor applies, whatever the other measure's subquery does. A
static filter takes no role from the query: each conformed fact and each anchor reaching
its data object applies it to its own rows, whatever role of that object the query
filters (the returns' date or the orders' date). A subquery joins only what its fact
reaches on its own: by joins forwards, its one-to-one extensions and what they join. A route
that walks another join backwards, from a table the fact shares with another fact (a
profile), ends at that other fact, its lookups and its extensions, so the subquery takes
no role, named path or nearer way through them. A role or path counts as the fact's only
through what it reaches one row each, not through an unnested array, and through a
many-to-many bridge only to what no other fact reaches. A filter is placed in a subquery
only where that subquery's plan joins what it reads, in the role it names; a measure's own
filter that plan cannot join is refused (`UNREACHABLE_FILTER_OBJECT`). Paths named to one
object from several objects are read per fact, by the routes each subquery and the base
take: each applies the filter through its own path, in a union of facts each part too, and
two of one fact's are a tie (`AMBIGUOUS_JOIN_PATH`), whatever the objects are called. A path
from a data object the anchor shares with the conformed fact (their profile's date) is the
anchor's, as a filter on that data object is: it restricts the anchor's rows, not the fact's.
Beside a path of the fact's own, the two are the fact's tie. The anchor shares only what its own
plan joins: a data object it reaches only by a path that plan drops (a secondary join back into
the anchor) is not shared. Each part of a union reads a filter only through what its own plan
joins: not through a path that plan drops, nor through a fact an anchored measure in that part
conforms, even one joined to the anchor one to one. One part holds every measure on its fact and
filters their rows alike. Where an anchored measure in it reads a filter only inside its subquery,
the part does not apply it, and its other measures (a count of the anchor) are computed without it
and named in a `FILTER_NOT_APPLIED` warning. A part whose measures conform no fact applies a
filter wherever its own plan joins what the filter reads, as the measure alone does: the
shipments' own date, beside paths named for the orders and the returns. Each part decides by its
own plan, not by the object the query is based on, so renaming a data object changes no total.
A filter that no subquery and no part can apply is refused (`FILTER_ON_CONFORMED_OBJECT`),
whatever measures are added beside it. A part that cannot apply an enforced filter refuses the
query (`STATIC_FILTER_UNREACHABLE`), also where the query repeats that filter. A measure with a
`filterContext` of its own is computed apart: in a `FIXED` context it neither applies the query's
filters nor is named for them, and in a `RELATIVE` context it applies them in its own scan. The
groups the query shows still follow the filters, as when the measure is asked alone: an anchored
measure's groups are its anchor's rows, which a filter on a fact it conforms does not restrict.
Where every measure but one fact's is computed apart, that fact's rows are counted on their own,
whatever the query's other facts. Each part also reaches what a one-to-one join walked backwards
leads to (the return of each shipment, the record of each profile), joined from its own fact's
rows, as a query on that fact alone does: a filter, a dimension or a measure's condition there
applies to the fact's rows, none lost and none repeated. A query on one fact is rooted at that
fact the same way, also where a filter or a measure's own condition reads its extension, so a
part of a query over several data sources returns what it returns on one. Measures of a fact
and of its one-to-one extension (the shipments' and the returns') are each counted on their
own rows, as two parts of a union, also a metric that reaggregates one of them and a measure
computed apart in a filter context of its own, whose groups its fact's part shows. A listing of rows over several facts (`select.fields`)
follows declared join directions only.
Adding a measure to a query changes no other measure's filtered total, except that a measure
sharing a part with such an anchored measure loses the filter, and is named. Filters and
static filters through the fact's extension are applied in its subquery, and through the
anchor's, to the anchor; a fact joined to the anchor one to one stays a fact.
A filter whose
joins would repeat the fact's rows is refused (`FANOUT`), as in a query on the
fact itself. So is one the subquery reaches by unnesting an array (a row per
element), a static filter the anchor does not apply too, since the subquery
cannot count each of its rows once there:

```sql
-- Anchored Cross by year, WHERE Reason Category = 'damage'
FROM "sales" AS "Sales"
LEFT JOIN (
  SELECT "Returns"."datekey" AS "__ob_ak0", SUM("Returns"."qty") AS "__ob_av0"
  FROM "returns" AS "Returns"
  LEFT JOIN "reasons" AS "Reasons" ON "Returns"."reason_id" = "Reasons"."id"
  WHERE "Reasons"."category" = 'damage'
  GROUP BY "Returns"."datekey"
) AS "__ob_conf_0" ON "Sales"."datekey" = "__ob_conf_0"."__ob_ak0"
```

The anchor's rows are not restricted by it: a sale on a date without a damaged
return reads 0 for the conformed value. A filter on the anchor's own side
restricts the anchor's rows in the ordinary `WHERE`.

Every measure in the query has to apply the filter. In a union of facts, a leg
whose own fact reaches it applies it in its `WHERE`; a measure that can do
neither, such as one on the anchor's rows, is computed without it and named in
a `FILTER_NOT_APPLIED` warning (a static filter: `STATIC_FILTER_NOT_APPLIED`). A predicate reading both sides, an `OR` across a
conformed fact and the anchor's side, has no place to be applied and is refused
(`FILTER_ON_CONFORMED_OBJECT`; for a measure filter, an anchored-filter error).

### Which aggregates the choice affects

| Aggregate | Sensitive to the anchor? |
|---|---|
| `SUM` of a product, such as `{[Returns].[Qty]} * {[Sales].[Qty]}` | No. Every reading totals to the same value |
| `SUM` with a term reading a conformed fact alone, such as `{[Returns].[Qty]} - {[Sales].[Qty]}` | Yes, see below |
| `AVG`, `MIN`, `MAX` | Yes. They depend on the row population, which the anchor sets |

Anchored on a fact, a conformed value is its key's total, read once per row of
the anchor. Multiplied by an anchor column, it is summed once per key:
`SUM(r * S)` is `R * S` for each date. A term without an anchor column is added
once per anchor row instead: anchored on `Returns`, `SUM(r - S)` is
`R - n * S` for a date with `n` returns, and a date without returns loses its
sales. The query carries a `FAN_TRAP_RISK` warning naming the measure. Without
`anchor:` both facts are conformed to the date, one row per key, and the
difference is `R - S` for each date with sales or returns (a fact with no rows
on a date reads 0, see [A fact with no rows for an anchor row](#a-fact-with-no-rows-for-an-anchor-row)).

```sql
-- Anchored on Returns: 3 returns (1 + 2 + 3) and 10 sales on d1 give -24, not -4
SELECT SUM("Returns"."qty" - "__ob_conf_0"."__ob_av0") AS "Net"
FROM "returns" AS "Returns"
LEFT JOIN (
  SELECT "Sales"."date_id" AS "__ob_ak0", SUM("Sales"."qty") AS "__ob_av0"
  FROM "sales" AS "Sales" GROUP BY "Sales"."date_id"
) AS "__ob_conf_0" ON "Returns"."date_id" = "__ob_conf_0"."__ob_ak0"
```

## Fan-out warning for mixed-grain measures

A measure reading both a base-grain column and one from an object the joins
replicate is evaluated once per base row. That is right for a per-unit rate:

```yaml
Sales Value:
  aggregation: sum
  expression: '{[Sales].[Quantity]} * {[Products].[List Price]}'   # extended price
```

and wrong when the replicated column carries the replicated row's own magnitude,
where it contributes once per duplicate. Nothing in the declarations separates
the two, so such a measure compiles with a `FAN_TRAP_RISK` warning rather than
being refused; refusing would forbid extended price.

Only multiplicity-sensitive aggregations are flagged. `MIN`, `MAX` and
`COUNT DISTINCT` read the same answer off duplicated rows and stay silent. `AVG`
does not: an average over replicated rows is weighted by the replication, so it
is flagged alongside `SUM`.

Set `allowFanOut: true` to record that the duplication is intended, on the
measure or on the query:

```json
{
  "select": { "dimensions": ["Region"], "measures": ["Sales Value"] },
  "allowFanOut": true
}
```

The query-level flag only suppresses the warning. There is no rewrite to opt out
of here, so the generated SQL is identical either way, unlike `allowFanOut` on a
measure in the [grain deduplication](#phase-22-grain-deduplication-wrap) pass,
which skips a real transformation.

## Phase 2.4: Period-over-Period Wrap

**Module:** `orionbelt.compiler.pop_wrap`

When a query includes period-over-period metrics (`type: period_over_period`), the PoP wrapper restructures the planner output into a 4-CTE date spine architecture:

1. **`date_range`** -- Discovers `MIN`/`MAX` date from fact tables with ALL query `WHERE` filters pushed down (time and dimension filters alike). For multi-fact (CFL) queries, each fact table leg is scanned independently via `UNION ALL`.
2. **`date_spine`** -- Generates a date series from `min_date` to `max_date` at the configured grain. Each row includes a `spine_date_prev` column pointing to the comparison period. The generation technique is dialect-specific (e.g. `generate_series` in Postgres, `TABLE(GENERATOR(...))` in Snowflake).
3. **`pop_base`** -- Aggregates measures using the spine as `FROM`, with fact and dimension tables LEFT JOINed via the truncated date column. Non-time dimensions are included in the `GROUP BY`.
4. **`pop_compare`** -- Self-joins `pop_base` onto itself via `spine_date_prev`, matching on all non-time dimensions, and computes the comparison expression (percent change, ratio, difference, or previous value).

The outer `SELECT` projects all dimensions, non-PoP measures, and PoP metric columns from `pop_compare`.

PoP wrapping runs before total and cumulative wraps so those layers can operate on the already-aggregated comparison output. For details, see the [Period-over-Period Metrics](period-over-period.md) guide.

## Phase 2.8: Reaggregate Wrap

**Module:** `orionbelt.compiler.reaggregate_wrap`

A [reaggregate metric](model-format.md#reaggregate-metrics) is computed in two stages, each its own CTE:

1. `reagg_<n>_inner` — the inner measure, planned by the ordinary star or CFL planner at the query's dimensions plus the metric's `per` dimensions, under the query's `WHERE` and with the metric's own `having` as its `HAVING`, and wrapped by the aggregate passes as a query of its own: a `total`, `grain`, `filterContext` or deduplication on the measure is computed here, never in the outer query. The CTEs this scan builds are named under `reagg_<n>_inner_` with a number unique within it (`reagg_1_inner_1_base`), apart from the outer query's. Metrics that share a measure, `per` list and `having` share this scan. When the measure is itself a reaggregate metric, this scan is that metric's own two-stage query, its CTEs named like any other (`reagg_1_inner_2_reagg_1_inner`, `reagg_1_inner_3_reagg_1`), so each further stage adds its own. A name that is already a stage-1 name loses that prefix before it is numbered again, so names do not grow with depth.
2. `reagg_<n>` — the metric's `aggregation` over those values, grouped by the query's dimensions.

The pass runs after every other wrapper. Until then the metric's column holds a typed `NULL` placeholder (its measure is not a component of the outer query, so no outer wrapper computes it; the CFL planner places the metric on its measure's leg), which the filterContext, period-over-period, totals, cumulative and window wrappers carry like any measure. The finished query then becomes `reagg_base` without that column, and the outer query joins each `reagg_<n>` to it with a NULL-safe match on every dimension (a `CROSS JOIN` when there are none), so a NULL dimension value finds its row. A group whose stage-1 rows the metric's `having` all removed finds none; a `count` metric reads `COALESCE(..., 0)` there, the others stay NULL. Running first instead would leave those wrappers a FROM of CTEs, which the ones that re-derive aggregates from the fact tables cannot read.

A derived metric over a reaggregate metric is rebuilt in the outer query. Its other components are read from `reagg_components`, a CTE an earlier pass (`reaggregate_components`, before grain dedup) takes from the plan while it still reaches the fact tables. A formula whose other component is itself computed by a wrapper (a total, grain override, filterContext, cumulative, period-over-period or window metric, or a deduplicated measure) would read it before that wrapper runs, so it is refused with `REAGGREGATE_COMBINATION_NOT_SUPPORTED`; selecting the metrics side by side compiles. `HAVING` on a reaggregate value runs in the `having_over_window` pass, after every wrapper.

```sql
WITH reagg_base AS (SELECT country, SUM(amount) AS "Revenue" FROM orders GROUP BY country),
reagg_1_inner AS (
  SELECT country, customer_id, SUM(amount) AS "Revenue"
  FROM orders GROUP BY country, customer_id
),
reagg_1 AS (
  SELECT country, AVG("Revenue") AS "Avg Revenue per Customer"
  FROM reagg_1_inner GROUP BY country
)
SELECT reagg_base.country, reagg_base."Revenue", reagg_1."Avg Revenue per Customer"
FROM reagg_base
LEFT JOIN reagg_1
  ON reagg_base.country = reagg_1.country
  OR (reagg_base.country IS NULL AND reagg_1.country IS NULL)
```

ClickHouse spells the NULL-safe match `isNotDistinctFrom(a, b)`: from the second `LEFT JOIN` of a chain it finds no join key in the `OR` form when the column is Nullable.

## Phase 2.9: One `WITH`

**Module:** `orionbelt.compiler.flat_ctes`

A wrapper that plans a query of its own (a reaggregate metric's first stage, a filter context's scan, the sort keys of measures the query does not select) brings that query's CTEs along. They all move to the one `WITH` at the top of the statement, each before the CTE that reads it. A nested CTE keeps its name unless the statement uses it, for a CTE or a table, and then takes a number (`base_2`). A statement that nests none is unchanged. MySQL's date spine, which its dialect writes as text, keeps its own `WITH RECURSIVE`.

## Phase 3: Code Generation

**Module:** `orionbelt.compiler.codegen`

The code generator walks the SQL AST and produces a dialect-specific SQL string. It delegates entirely to the dialect's `compile()` method.

```python
class CodeGenerator:
    def __init__(self, dialect: Dialect) -> None:
        self._dialect = dialect

    def generate(self, ast: Select) -> str:
        return self._dialect.compile(ast)
```

The dialect's `compile()` method recursively visits each AST node:

- `Select` -> `SELECT ... FROM ... JOIN ... WHERE ... GROUP BY ... HAVING ... ORDER BY ... LIMIT ...`
- `ColumnRef` -> `"table"."column"` (or `` `table`.`column` `` for Databricks)
- `FunctionCall` -> `SUM("col")`, `COUNT(DISTINCT "col")`, etc.
- `BinaryOp` -> `(left op right)`
- `Literal` -> `'string'`, `42`, `NULL`, `TRUE`
- `CTE` -> `WITH name AS (SELECT ...)`

## SQL AST

**Module:** `orionbelt.ast.nodes`

All SQL is generated from an immutable AST — never by string concatenation. The AST nodes are frozen dataclasses:

### Expression Nodes

| Node | Description | Example |
|------|-------------|---------|
| `Literal` | Constant value | `'hello'`, `42`, `NULL` |
| `ColumnRef` | Column reference | `"table"."col"` |
| `Star` | Wildcard | `*`, `"table".*` |
| `AliasedExpr` | Aliased expression | `expr AS "alias"` |
| `FunctionCall` | Function call | `SUM("col")` |
| `BinaryOp` | Binary operator | `(a + b)`, `(x AND y)` |
| `UnaryOp` | Unary operator | `NOT x` |
| `IsNull` | NULL check | `x IS NULL`, `x IS NOT NULL` |
| `InList` | IN list | `x IN (1, 2, 3)` |
| `Between` | Range check | `x BETWEEN 1 AND 10` |
| `CaseExpr` | CASE expression | `CASE WHEN ... THEN ... END` |
| `Cast` | Type cast | `CAST(x AS INTEGER)` |
| `SubqueryExpr` | Subquery | `(SELECT ...)` |
| `WindowFunction` | Window function | `SUM(x) OVER (ORDER BY y ROWS ...)` |
| `WindowFrame` | Window frame | `ROWS BETWEEN ... AND ...` |
| `RawSQL` | Escape hatch | Raw SQL string |

### Statement Nodes

| Node | Description |
|------|-------------|
| `Select` | Full SELECT statement with columns, from, joins, where, group_by, having, order_by, limit, ctes |
| `From` | FROM clause (table or subquery with alias) |
| `Join` | JOIN clause (type, source, alias, on condition) |
| `OrderByItem` | ORDER BY item (expression, direction, nulls handling) |
| `CTE` | Common Table Expression (name + SELECT or UNION ALL query) |
| `UnionAll` | UNION ALL of multiple SELECT statements |
| `Except` | EXCEPT of two SELECT statements (anti-join) |

### QueryBuilder

**Module:** `orionbelt.ast.builder`

Fluent API for constructing AST nodes:

```python
from orionbelt.ast.builder import QueryBuilder, col, func, lit, alias, eq, and_

query = (
    QueryBuilder()
    .select(alias(col("COUNTRY", "Customers"), "Country"))
    .select(alias(func("SUM", col("PRICE", "Orders")), "Revenue"))
    .from_("WAREHOUSE.PUBLIC.ORDERS", alias="Orders")
    .join("WAREHOUSE.PUBLIC.CUSTOMERS", on=eq(col("CUSTOMER_ID", "Orders"), col("CUSTOMER_ID", "Customers")), alias="Customers")
    .where(col("SEGMENT", "Customers"))
    .group_by(col("COUNTRY", "Customers"))
    .order_by(col("Revenue"), desc=True)
    .limit(100)
    .build()
)
```

## Pipeline Orchestration

**Module:** `orionbelt.compiler.pipeline`

The `CompilationPipeline` ties all phases together:

```python
class CompilationPipeline:
    def compile(self, query: QueryObject, model: SemanticModel, dialect_name: str) -> CompilationResult:
        # Phase 1: Resolution
        resolved = QueryResolver().resolve(query, model)

        # Phase 2: Planning
        if resolved.requires_cfl:
            plan = CFLPlanner.plan(resolved, model)
        else:
            plan = StarSchemaPlanner.plan(resolved, model)

        # Phase 2.3: Filter context wrap (measures with filterContext)
        wrapped_ast = wrap_with_filter_context(plan.ast, resolved, model, dialect, qualify_table)

        # Phase 2.4: PoP wrap (period-over-period metrics)
        wrapped_ast = wrap_with_pop(wrapped_ast, resolved, model, dialect, qualify_table)

        # Phase 2.5: Total/grain wrap (grain overrides + grand total measures)
        wrapped_ast = wrap_with_totals(wrapped_ast, resolved)

        # Phase 2.6: Cumulative wrap (running/rolling/grain-to-date metrics)
        wrapped_ast = wrap_with_cumulative(wrapped_ast, resolved)

        # Phase 2.8: Reaggregate wrap (two-stage metrics), after every wrapper
        wrapped_ast = wrap_with_reaggregate(wrapped_ast, resolved, model, dialect, ...)

        # Phase 3: Code Generation
        dialect = DialectRegistry.get(dialect_name)
        sql = CodeGenerator(dialect).generate(wrapped_ast)

        return CompilationResult(sql=sql, dialect=dialect_name, resolved=..., warnings=...)
```

The `CompilationResult` includes:

| Field | Type | Description |
|-------|------|-------------|
| `sql` | `str` | Generated SQL string |
| `dialect` | `str` | Dialect name used |
| `resolved` | `ResolvedInfo` | Fact tables, dimensions, measures used |
| `warnings` | `list[str]` | Non-fatal warnings |
