---
description: "One semantic model and one query compiled to all ten supported SQL dialects side by side, showing how quoting, function names and syntax differ."
---

# Multi-Dialect Output

This example shows how the same semantic model and query produce different SQL for each of the ten supported dialects.

## The Model

Using the [Sales Model](sales-model.md) with Customers, Products, and Orders data objects.

## The Query

Revenue by customer country, filtered to SMB/MidMarket segments, ordered by revenue descending, limited to 1000 rows.

```python
from orionbelt.models.query import *

query = QueryObject(
    select=QuerySelect(
        dimensions=["Customer Country"],
        measures=["Revenue"],
    ),
    where=[
        QueryFilter(field="Customer Segment", op=FilterOperator.IN, value=["SMB", "MidMarket"]),
    ],
    order_by=[QueryOrderBy(field="Revenue", direction=SortDirection.DESC)],
    limit=1000,
)
```

## Generated SQL by Dialect

=== "BigQuery"

    ```sql
    SELECT
      `Customers`.`COUNTRY` AS `Customer Country`,
      ROUND(CAST(SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) AS NUMERIC), 2) AS `Revenue`
    FROM `WAREHOUSE`.`PUBLIC`.`ORDERS` AS `Orders`
    LEFT JOIN `WAREHOUSE`.`PUBLIC`.`CUSTOMERS` AS `Customers`
      ON `Orders`.`CUSTOMER_ID` = `Customers`.`CUSTOMER_ID`
    WHERE `Customers`.`SEGMENT` IN ('SMB', 'MidMarket')
    GROUP BY ALL
    ORDER BY SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) DESC
    LIMIT 1000
    ```

    **Key traits:** Backtick-quoted identifiers, `NUMERIC` for decimal types, `DATE_TRUNC()` with column-first argument, `LOWER()` + `LIKE` for string matching, supports `QUALIFY` and semi-structured types.

=== "ClickHouse"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CAST(round(toDecimal256(toString(SUM("Orders"."PRICE" * "Orders"."QUANTITY")), 3), 2) AS Nullable(Decimal(18, 2))) AS "Revenue"
    FROM "PUBLIC"."ORDERS" AS "Orders"
    LEFT JOIN "PUBLIC"."CUSTOMERS" AS "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY ALL
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    LIMIT 1000
    SETTINGS join_use_nulls = 1
    ```

    **Key traits:** Double-quoted identifiers, `Decimal(p, s)` type syntax, time grains over `dateTrunc()` and `toDate32()`, which hold dates before 1970, native type conversion (`toInt64()`, `toFloat64()`).

=== "Databricks"

    ```sql
    SELECT
      `Customers`.`COUNTRY` AS `Customer Country`,
      CAST(SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) AS DECIMAL(18, 2)) AS `Revenue`
    FROM `WAREHOUSE`.`PUBLIC`.`ORDERS` AS `Orders`
    LEFT JOIN `WAREHOUSE`.`PUBLIC`.`CUSTOMERS` AS `Customers`
      ON `Orders`.`CUSTOMER_ID` = `Customers`.`CUSTOMER_ID`
    WHERE `Customers`.`SEGMENT` IN ('SMB', 'MidMarket')
    GROUP BY ALL
    ORDER BY SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) DESC
    LIMIT 1000
    ```

    **Key traits:** Backtick-quoted identifiers (Spark SQL), `DECIMAL` type, `date_trunc()` for time grains, `ILIKE` for case-insensitive matching.

=== "Dremio"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CASE
        WHEN CAST(CASE WHEN CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(18, 2)) = 0 AND ABS(CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE)
          OR ABS(CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(38, 2))) >= 10000000000000000
          THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0
        THEN CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(18, 2)) END AS "Revenue"
    FROM "WAREHOUSE"."PUBLIC"."ORDERS" AS "Orders"
    LEFT JOIN "WAREHOUSE"."PUBLIC"."CUSTOMERS" AS "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY "Customers"."COUNTRY"
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    LIMIT 1000
    ```

    **Key traits:** Double-quoted identifiers, `DECIMAL` type, `DATE_TRUNC()`, `ILIKE(value, pattern, escape)` for case-insensitive matching. The `CASE` fails the query where a value does not fit its type, for which Dremio's own cast returns 0.

=== "DuckDB"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(18, 2)) AS "Revenue"
    FROM "PUBLIC"."ORDERS" AS "Orders"
    LEFT JOIN "PUBLIC"."CUSTOMERS" AS "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY ALL
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    LIMIT 1000
    ```

    **Key traits:** Double-quoted identifiers (PostgreSQL-compatible), `DECIMAL` type, two-part table refs, `date_trunc()`, `ILIKE`, `UNION ALL BY NAME`.

=== "MySQL"

    ```sql
    SELECT
      `Customers`.`COUNTRY` AS `Customer Country`,
      CAST(SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) AS DECIMAL(38, 2)) AS `Revenue`
    FROM `PUBLIC`.`ORDERS` AS `Orders`
    LEFT JOIN `PUBLIC`.`CUSTOMERS` AS `Customers`
      ON `Orders`.`CUSTOMER_ID` = `Customers`.`CUSTOMER_ID`
    WHERE `Customers`.`SEGMENT` IN ('SMB', 'MidMarket')
    GROUP BY `Customers`.`COUNTRY`
    ORDER BY SUM(`Orders`.`PRICE` * `Orders`.`QUANTITY`) DESC
    LIMIT 1000
    ```

    **Key traits:** Backtick-quoted identifiers, `DATE_FORMAT()` for the month grain, `DECIMAL(38, 2)` in the cast because MySQL returns the largest value of a narrower type rather than an error, text compared by the column's collation, which ignores case by default.

=== "Oracle"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(18, 2)) AS "Revenue"
    FROM "PUBLIC"."ORDERS" "Orders"
    LEFT JOIN "PUBLIC"."CUSTOMERS" "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY "Customers"."COUNTRY"
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    FETCH NEXT 1000 ROWS ONLY
    ```

    **Key traits:** Double-quoted identifiers, no `AS` before a table alias, `FETCH NEXT ... ROWS ONLY` for a limit, `TRUNC(x, 'MM')` for time grains, `LIKE` for string matching; the empty string is NULL.

=== "PostgreSQL"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS DECIMAL(18, 2)) AS "Revenue"
    FROM "PUBLIC"."ORDERS" AS "Orders"
    LEFT JOIN "PUBLIC"."CUSTOMERS" AS "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY "Customers"."COUNTRY"
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    LIMIT 1000
    ```

    **Key traits:** Double-quoted identifiers, `DECIMAL` type, `DATE_TRUNC()` for time grains, `ILIKE` for case-insensitive matching.

=== "Snowflake"

    ```sql
    SELECT
      "Customers"."COUNTRY" AS "Customer Country",
      CAST(SUM("Orders"."PRICE" * "Orders"."QUANTITY") AS NUMBER(18, 2)) AS "Revenue"
    FROM "WAREHOUSE"."PUBLIC"."ORDERS" AS "Orders"
    LEFT JOIN "WAREHOUSE"."PUBLIC"."CUSTOMERS" AS "Customers"
      ON "Orders"."CUSTOMER_ID" = "Customers"."CUSTOMER_ID"
    WHERE "Customers"."SEGMENT" IN ('SMB', 'MidMarket')
    GROUP BY ALL
    ORDER BY SUM("Orders"."PRICE" * "Orders"."QUANTITY") DESC
    LIMIT 1000
    ```

    **Key traits:** Double-quoted identifiers (case-sensitive), `NUMBER` type, `DATE_TRUNC()` (uppercase), supports `QUALIFY` and window filters.

=== "SQL Server"

    ```sql
    SELECT TOP (1000)
      [Customers].[COUNTRY] AS [Customer Country],
      CAST(SUM([Orders].[PRICE] * [Orders].[QUANTITY]) AS DECIMAL(18, 2)) AS [Revenue]
    FROM [WAREHOUSE].[PUBLIC].[ORDERS] AS [Orders]
    LEFT JOIN [WAREHOUSE].[PUBLIC].[CUSTOMERS] AS [Customers]
      ON [Orders].[CUSTOMER_ID] = [Customers].[CUSTOMER_ID]
    WHERE [Customers].[SEGMENT] IN ('SMB', 'MidMarket')
    GROUP BY [Customers].[COUNTRY]
    ORDER BY SUM([Orders].[PRICE] * [Orders].[QUANTITY]) DESC
    ```

    **Key traits:** Identifiers in brackets, `TOP (n)` for a limit, `DATETRUNC()` for time grains, no boolean values, text compared by the column's collation, which ignores case by default.

## Key Differences

### Identifier Quoting

| Dialect | Style | Example |
|---------|-------|---------|
| ClickHouse, Dremio, DuckDB, Oracle, Postgres, Snowflake | Double quotes | `"column"` |
| BigQuery, Databricks, MySQL | Backticks | `` `column` `` |
| SQL Server | Brackets | `[column]` |

### Time Grain: Monthly Aggregation

If the query included `"Order Date:month"` as a dimension:

=== "BigQuery"

    ```sql
    CAST(DATE_TRUNC(`Orders`.`ORDER_DATE`, MONTH) AS DATE) AS `Order Date`
    ```

=== "ClickHouse"

    ```sql
    CAST(dateTrunc('month', toDate32("Orders"."ORDER_DATE")) AS Nullable(Date32)) AS "Order Date"
    ```

=== "Databricks"

    ```sql
    CAST(CAST(DATE_TRUNC('month', `Orders`.`ORDER_DATE`) AS TIMESTAMP_NTZ) AS DATE) AS `Order Date`
    ```

=== "Dremio"

    ```sql
    CAST(DATE_TRUNC('month', "Orders"."ORDER_DATE") AS DATE) AS "Order Date"
    ```

=== "DuckDB"

    ```sql
    CAST(DATE_TRUNC('month', "Orders"."ORDER_DATE") AS DATE) AS "Order Date"
    ```

=== "MySQL"

    ```sql
    CAST(DATE_FORMAT(`Orders`.`ORDER_DATE`, '%Y-%m-01') AS DATE) AS `Order Date`
    ```

=== "Oracle"

    ```sql
    CAST(TRUNC("Orders"."ORDER_DATE", 'MM') AS DATE) AS "Order Date"
    ```

=== "Postgres"

    ```sql
    CAST(DATE_TRUNC('month', "Orders"."ORDER_DATE") AS DATE) AS "Order Date"
    ```

=== "Snowflake"

    ```sql
    CAST(DATE_TRUNC('month', "Orders"."ORDER_DATE") AS DATE) AS "Order Date"
    ```

=== "SQL Server"

    ```sql
    CAST(DATETRUNC(month, [Orders].[ORDER_DATE]) AS DATE) AS [Order Date]
    ```

### String Contains Filter

If the query filtered with `{ field: "Customer Country", op: "contains", value: "United" }`, the match tells case apart on every engine (use `ilike` to ignore it):

=== "BigQuery"

    ```sql
    `Customers`.`COUNTRY` LIKE '%United%'
    ```

=== "ClickHouse"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%'
    ```

=== "Databricks"

    ```sql
    `Customers`.`COUNTRY` LIKE '%United%'
    ```

=== "Dremio"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%' ESCAPE '\'
    ```

=== "DuckDB"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%' ESCAPE '\'
    ```

=== "MySQL"

    ```sql
    `Customers`.`COUNTRY` LIKE CONVERT('%United%' USING utf8mb4) COLLATE utf8mb4_bin
    ```

=== "Oracle"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%' ESCAPE '\'
    ```

=== "Postgres"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%'
    ```

=== "Snowflake"

    ```sql
    "Customers"."COUNTRY" LIKE '%United%' ESCAPE '\\'
    ```

=== "SQL Server"

    ```sql
    [Customers].[COUNTRY] LIKE N'%United%' COLLATE Latin1_General_100_BIN2 ESCAPE '\'
    ```

## Compiling for All Dialects

```python
from orionbelt.compiler.pipeline import CompilationPipeline

pipeline = CompilationPipeline()

for dialect in ["bigquery", "clickhouse", "databricks", "dremio", "duckdb", "mysql", "mssql", "oracle", "postgres", "snowflake"]:
    result = pipeline.compile(query, model, dialect)
    print(f"--- {dialect} ---")
    print(result.sql)
    print()
```
