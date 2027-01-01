---
description: "Period-over-Period metrics compare a measure against a prior time period, covering year-over-year, month-over-month and custom offsets, compiled into the query itself."
---

# Period-over-Period (PoP) Metrics

Period-over-Period metrics compare a measure against a prior time period. Common use cases include Year-over-Year (YoY) revenue growth, Month-over-Month (MoM) changes, and same-period-last-year comparisons.

OrionBelt implements PoP using a **synthetical date pattern** -- a 4-CTE architecture that:

- Auto-discovers the date range from actual data (no hardcoded date range in OBML)
- Generates a date spine with previous-period lookup
- Aggregates the facts onto the periods of the spine that have rows
- Self-joins for period comparison, reading a prior period without rows as empty

This approach works across all ten supported dialects with no additional configuration beyond the metric definition itself.

## OBML Syntax

Period-over-Period metrics are declared with `type: period_over_period` and a `periodOverPeriod` configuration block:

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
```

### Properties

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `timeDimension` | string | -- | Name of time dimension used for period comparison (must be in SELECT) |
| `grain` | timeGrain | -- | The length of a period: `second` to `year`, or a fiscal grain. See [Hours, minutes and seconds](#hours-minutes-and-seconds) |
| `offset` | integer | `-1` | Number of periods to look back (negative = past). Must be a whole number of `grain` periods: see [The offset is a whole number of periods](#the-offset-is-a-whole-number-of-periods) |
| `offsetGrain` | timeGrain | -- | Unit for the offset (e.g. `year` for YoY, `month` for MoM) |
| `comparison` | enum | `percentChange` | How to compare: `ratio`, `difference`, `previousValue`, `percentChange` |

### Comparison Types

| Type | Formula | Example |
|------|---------|---------|
| `percentChange` | `current / NULLIF(prev, 0) - 1` | Revenue grew 15% -- result is `0.15` |
| `ratio` | `current / NULLIF(prev, 0)` | Revenue is 1.15x previous |
| `difference` | `current - prev` | Revenue increased by $50k |
| `previousValue` | `prev` | Last year's revenue was $300k |

!!! note
    The `NULLIF(prev, 0)` guard prevents division-by-zero errors when the previous period has no data. The result is `NULL` in that case.

## Examples

### Year-over-Year (YoY) Growth

Compare each month's revenue against the same month one year earlier:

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
```

### Month-over-Month (MoM) Difference

Compute the absolute change in revenue from one month to the next:

```yaml
metrics:
  Revenue MoM Change:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Date
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
```

### Previous Year Value

Retrieve last year's revenue alongside the current period (no calculation, just the prior value):

```yaml
metrics:
  Revenue Last Year:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Date
      grain: month
      offset: -1
      offsetGrain: year
      comparison: previousValue
```

### Quarter-over-Quarter Ratio

Compare quarterly revenue as a ratio:

```yaml
metrics:
  Revenue QoQ Ratio:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Date
      grain: quarter
      offset: -1
      offsetGrain: quarter
      comparison: ratio
```

### The offset is a whole number of periods

The offset moves the start of each period. It has to land on the start of another period of the same `grain`. Otherwise there is no prior period to read, and the prior value would be empty. Such a metric is refused with `INVALID_METRIC`. The hint names the offsets that work.

| `grain` | Whole offsets | Refused, for example | Use instead |
|---------|---------------|----------------------|-------------|
| `day` | Any number of days, weeks, months, quarters or years | `offset: -36`, `offsetGrain: hour` | `offset: -1`, `offsetGrain: day` |
| `week` | Any number of weeks, or days in multiples of 7 | `offset: -3`, `offsetGrain: day`. Also `offset: -1`, `offsetGrain: month` or `year` | `offset: -1`, `offsetGrain: week`. For about a year back, `offset: -52`, `offsetGrain: week` |
| `month` | Any number of months, quarters or years | `offset: -30`, `offsetGrain: day` | `offset: -1`, `offsetGrain: month` |
| `quarter`, `fiscal_quarter` | Any number of quarters or years, or months in multiples of 3 | `offset: -1`, `offsetGrain: month` | `offset: -3`, `offsetGrain: month`, or `offset: -1`, `offsetGrain: quarter` |
| `year`, `fiscal_year` | Any number of years, quarters in multiples of 4, or months in multiples of 12 | `offset: -6`, `offsetGrain: month` | `offset: -12`, `offsetGrain: month`, or `offset: -1`, `offsetGrain: year` |

Two rules are behind the table:

- Months differ in length. So an offset in days or weeks is never a whole number of months, quarters or years. 30 days before 1 March 2025 is 30 January.
- A week always starts on the same weekday. A month or a year earlier is usually another weekday. So a `week` grain takes no offset in months, quarters or years.

A fiscal quarter or year is as long as a calendar one. `offsetGrain: quarter` and `offsetGrain: fiscal_quarter` are the same offset. For `hour`, `minute` and `second`, see the next section.

### Hours, minutes and seconds

`grain` and `offsetGrain` can be `hour`, `minute` or `second` on every dialect. Compare each hour with the one before it:

```yaml
metrics:
  Revenue vs Previous Hour:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Time
      grain: hour
      offset: -1
      offsetGrain: hour
      comparison: difference
```

The same hour a day, a week or a year earlier is `offsetGrain: day`, `week` or `year`.

| Rule | Refused with | Example and what to do |
|------|--------------|------------------------|
| An offset in hours, minutes or seconds is a whole number of periods | `INVALID_METRIC` | `grain: hour` with `offset: -90`, `offsetGrain: minute`: no hour starts there. Use `-60` or `-120` |
| The same, between days and weeks | `INVALID_METRIC` | `grain: day` with `offset: -36`, `offsetGrain: hour`. Use `-24` or `-48` |
| A month, quarter or year takes no offset in hours, minutes or seconds | `INVALID_METRIC` | `grain: month` with `offset: -720`, `offsetGrain: hour`: months differ in length. Use `offset: -1`, `offsetGrain: month` |
| The time dimension's column is not a `date` | `INVALID_METRIC` | A date has no time of day. Use a timestamp column, or `grain: day` |
| The time dimension's `resultType` can hold a time of day | `RESULT_TYPE_LOSES_GRAIN` | `resultType: date` with `grain: hour`. Declare `resultType: timestamp` |

## How It Works (CTE Architecture)

OrionBelt compiles PoP metrics into a 4-CTE structure. Each CTE builds on the previous one to produce the final period comparison.

| CTE | Purpose |
|-----|---------|
| `date_range` | Discover `MIN`/`MAX` date from fact tables with ALL query filters pushed down |
| `date_spine` | Generate date series with `spine_date` and `spine_date_prev` columns |
| `pop_base` | Aggregate measures onto the spine's periods that have rows (the facts joined to the spine) |
| `date_range_lookback`, `date_spine_lookback`, `pop_lookback` | Only when the query filters its time dimension: the three CTEs above without the time filter, so the prior periods (empty ones included) are there to compare with |
| `pop_compare` | Join `pop_base` to the prior period via `spine_date_prev` (NULL-safe on the other dimensions), from `pop_lookback` when there is one |

### Rows returned and empty prior periods

A PoP query returns the periods that have rows, as the same query without the
PoP metric does: a month without orders is no row. The spine is only how each
period finds its prior one.

A prior period without rows, inside the date range, reads as the measure does
over no rows: a count is 0, a measure with a `defaultValue` reads it, and any
other measure is `NULL`. The same holds per group: a region without orders in
February reads a count of 0 there. A prior period before the date range is
unknown and stays `NULL`. A `NULL` group (a sale without a region) is a group of
its own and compares with its own prior period.

A row without a period is the `NULL` period, as in the same query without the
PoP metric: an order without a date, and, beside a measure on the customers, a
customer without orders (added as in a plain query, see
[Parents without children](compilation.md#parents-without-children)). It has
no prior period, so its comparisons are `NULL`. `pop_base` and `pop_compare` each
read it in a part of their own, beside the dated periods.

### Filter Push-Down

!!! important
    ALL query `WHERE` filters -- both time filters and dimension filters -- are pushed into the `date_range` CTE. This means that dimension filters like `Country = 'Germany'` correctly narrow the date range. If sales in Germany only started in 2024, the spine will not extend further back than that.

This design ensures the date spine is scoped to the actual data range relevant to the query, avoiding unnecessary NULL rows for periods with no matching data.

### Time filters pick the periods shown

A filter on the time dimension says which periods to *show*, not which periods
the comparison may *read*. Filtered to March-April, March still compares with
February:

| Query | March `Sales MoM Change` |
|---|---|
| unfiltered | -136,811.32 |
| `Sales Month >= 2021-03-01 AND < 2021-05-01` | -136,811.32 (NULL before this was fixed: the filter removed February) |

A filter counts as a time filter when it is on the time dimension or on another
dimension (or qualified column) over the same date column, such as `Sales Year`
next to `Sales Month`. The shown periods and the plain measures still respect it:
a filter on a grained dimension admits whole periods
([Filtering a time-grained dimension](query-language.md#filtering-a-time-grained-dimension)),
one on the date itself can end inside a period. A filter group counts when every filter
in it is on that column, such as a date range written as one `and` group. Every
other filter - another dimension, a group mixing columns, a model's static
filters - still limits the prior period too.

A prior period with no rows keeps its value under a time filter, as it does
without one: a count of 0 compares as 0.

### Generated SQL Example

The following shows the compiled Postgres SQL for a YoY growth query selecting `Order Date` (monthly) and `Revenue YoY Growth`:

=== "Postgres"

    ```sql
    WITH date_range AS (
      SELECT date_trunc('month', MIN("Orders"."ORDER_DATE")) AS min_date,
             date_trunc('month', MAX("Orders"."ORDER_DATE")) AS max_date
      FROM PUBLIC.ORDERS AS "Orders"
    ),
    date_spine AS (
      SELECT d::date AS spine_date,
             CASE WHEN (d + INTERVAL '-1 year')::date >= date_range.min_date
                  THEN (d + INTERVAL '-1 year')::date END AS spine_date_prev
      FROM date_range,
           generate_series(date_range.min_date::timestamp,
                           date_range.max_date::timestamp,
                           INTERVAL '1 month') AS t(d)
    ),
    pop_base AS (
      SELECT date_spine.spine_date AS "Order Date",
             SUM("Orders"."AMOUNT") AS "Revenue"
      FROM date_spine
      JOIN PUBLIC.ORDERS AS "Orders"
        ON date_trunc('month', "Orders"."ORDER_DATE") = date_spine.spine_date
      GROUP BY 1
    ),
    pop_compare AS (
      SELECT pop_base."Order Date",
             pop_base."Revenue",
             pop_base."Revenue" / NULLIF(prev."Revenue", 0) - 1
               AS "Revenue YoY Growth"
      FROM pop_base
      LEFT JOIN date_spine ON pop_base."Order Date" = date_spine.spine_date
      LEFT JOIN pop_base AS prev
        ON date_spine.spine_date_prev = prev."Order Date"
    )
    SELECT "Order Date", "Revenue", "Revenue YoY Growth"
    FROM pop_compare
    ORDER BY 1
    ```

=== "Snowflake"

    ```sql
    WITH date_range AS (
      SELECT DATE_TRUNC('month', MIN("Orders"."ORDER_DATE")) AS min_date,
             DATE_TRUNC('month', MAX("Orders"."ORDER_DATE")) AS max_date
      FROM WAREHOUSE.PUBLIC.ORDERS AS "Orders"
    ),
    date_spine AS (
      SELECT DATEADD('month', n, (SELECT min_date FROM date_range))::DATE
               AS spine_date,
             CASE WHEN DATEADD('year', -1,
                     DATEADD('month', n, (SELECT min_date FROM date_range))::DATE
                  )::DATE >= (SELECT min_date FROM date_range)
                  THEN DATEADD('year', -1,
                     DATEADD('month', n, (SELECT min_date FROM date_range))::DATE
                  )::DATE END AS spine_date_prev
      FROM (
        SELECT high.n * 1000 + low.n AS n
        FROM (
          SELECT n
          FROM (SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
                FROM TABLE(GENERATOR(ROWCOUNT => 10000))) AS thousands
          WHERE n * 1000 <= DATEDIFF('month', (SELECT min_date FROM date_range),
                                              (SELECT max_date FROM date_range))
        ) AS high
        CROSS JOIN (
          SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
          FROM TABLE(GENERATOR(ROWCOUNT => 1000))
        ) AS low
        WHERE high.n * 1000 + low.n <= DATEDIFF('month',
                (SELECT min_date FROM date_range), (SELECT max_date FROM date_range))
      ) AS nums
    ),
    pop_base AS (
      SELECT date_spine.spine_date AS "Order Date",
             SUM("Orders"."AMOUNT") AS "Revenue"
      FROM date_spine
      JOIN WAREHOUSE.PUBLIC.ORDERS AS "Orders"
        ON DATE_TRUNC('month', "Orders"."ORDER_DATE") = date_spine.spine_date
      GROUP BY 1
    ),
    pop_compare AS (
      SELECT pop_base."Order Date",
             pop_base."Revenue",
             pop_base."Revenue" / NULLIF(prev."Revenue", 0) - 1
               AS "Revenue YoY Growth"
      FROM pop_base
      LEFT JOIN date_spine ON pop_base."Order Date" = date_spine.spine_date
      LEFT JOIN pop_base AS prev
        ON date_spine.spine_date_prev = prev."Order Date"
    )
    SELECT "Order Date", "Revenue", "Revenue YoY Growth"
    FROM pop_compare
    ORDER BY 1
    ```

=== "BigQuery"

    ```sql
    WITH date_range AS (
      SELECT MIN(CAST(DATE_TRUNC(CAST(`Orders`.`ORDER_DATE` AS DATE), MONTH)
                      AS DATE)) AS min_date,
             MAX(CAST(DATE_TRUNC(CAST(`Orders`.`ORDER_DATE` AS DATE), MONTH)
                      AS DATE)) AS max_date
      FROM `PROJECT.DATASET.ORDERS` AS `Orders`
    ),
    date_spine AS (
      SELECT d AS spine_date,
             CASE WHEN DATE_ADD(d, INTERVAL -1 YEAR) >=
                       (SELECT min_date FROM date_range)
                  THEN DATE_ADD(d, INTERVAL -1 YEAR) END AS spine_date_prev
      FROM (
        SELECT DATE_ADD((SELECT min_date FROM date_range), INTERVAL n MONTH) AS d
        FROM (...)  -- n: the numbers from 0 to the last period
      ) AS spine
    ),
    pop_base AS (
      SELECT date_spine.spine_date AS `Order Date`,
             SUM(`Orders`.`AMOUNT`) AS `Revenue`
      FROM date_spine
      JOIN `PROJECT.DATASET.ORDERS` AS `Orders`
        ON CAST(DATE_TRUNC(CAST(`Orders`.`ORDER_DATE` AS DATE), MONTH)
                AS DATE) = date_spine.spine_date
      GROUP BY 1
    ),
    pop_compare AS (
      SELECT pop_base.`Order Date`,
             pop_base.`Revenue`,
             pop_base.`Revenue` / NULLIF(prev.`Revenue`, 0) - 1
               AS `Revenue YoY Growth`
      FROM pop_base
      LEFT JOIN date_spine ON pop_base.`Order Date` = date_spine.spine_date
      LEFT JOIN pop_base AS prev
        ON date_spine.spine_date_prev = prev.`Order Date`
    )
    SELECT `Order Date`, `Revenue`, `Revenue YoY Growth`
    FROM pop_compare
    ORDER BY 1
    ```

## Dialect Support

By the hour, minute or second the spine is not generated: it holds the distinct periods of the query's rows, and there is no `date_range` CTE. A year has 31 million seconds, too many to generate. The result is the same, as a period without rows is no row of it.

From a day up, each dialect uses a different technique to generate the date spine:

| Dialect | Date Spine Technique |
|---------|---------------------|
| Postgres | `generate_series(min, max, INTERVAL)` |
| DuckDB | `generate_series(min, max, INTERVAL)` |
| Snowflake | Numbers from two `TABLE(GENERATOR(ROWCOUNT => ...))` + `DATEADD` |
| BigQuery | Numbers from `UNNEST(GENERATE_ARRAY(...))`, in arrays of a thousand, + `DATE_ADD` |
| Databricks | `EXPLODE(SEQUENCE(min, max, INTERVAL))` |
| MySQL | Numbers from a recursive CTE, `WITH RECURSIVE numbers AS (...)`, + `DATE_ADD` |
| ClickHouse | `arrayJoin(range(...))` + date arithmetic |
| Dremio | Numbers from a cross join of ten-row value sets + `TIMESTAMPADD` |
| Oracle | Numbers from two `CONNECT BY LEVEL` row sources, blocks of a thousand by the places in a block, + month intervals or days |
| SQL Server | `GENERATE_SERIES(0, n)` + `DATEADD` |

!!! note "Without a series function"
    MySQL and Dremio have no built-in function that generates a series, Snowflake's takes a constant length, and BigQuery's holds at most 1,048,575 dates. These four number the periods from 0 to the last one and add each number to `min_date`. MySQL makes the numbers with a recursive CTE, Snowflake and Dremio by multiplying out thousands and units, and BigQuery from arrays of a thousand.

!!! note "How long the date range may be"
    The spine runs from the first period to the last, however far apart they are. A placeholder date such as `9999-12-31` in the column makes a daily spine of 2.9 million periods. The result is correct, but generating them takes time: as measured, 1 second on Snowflake and BigQuery, 3 on MySQL and about 25 on Databricks.

## Constraints

!!! warning "Current limitations"
    - All PoP metrics in a single query must share the same `timeDimension` and `grain`.
    - The `timeDimension` must be included in the query's selected dimensions.
    - PoP metrics require an `expression` referencing at least one measure.
