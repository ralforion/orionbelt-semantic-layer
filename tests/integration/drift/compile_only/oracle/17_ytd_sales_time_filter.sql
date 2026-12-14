WITH "cumulative_base" AS (
SELECT CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
WHERE CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2021-03-01' AND CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2021-05-01'
GROUP BY CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
),
"cumulative_lookback" AS (
SELECT CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
GROUP BY CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
),
"cumulative_window" AS (
SELECT "Sales Month" AS "Sales Month", SUM("Total Sales") OVER (PARTITION BY TRUNC("Sales Month", 'YYYY') ORDER BY "Sales Month" ASC NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS "YTD Sales"
FROM "cumulative_lookback" "cumulative_lookback"
),
"cumulative_joined" AS (
SELECT "cumulative_base"."Sales Month" AS "Sales Month", "cumulative_base"."Total Sales" AS "Total Sales", "cumulative_window"."YTD Sales" AS "YTD Sales"
FROM "cumulative_base" "cumulative_base"
LEFT JOIN "cumulative_window" "cumulative_window" ON NVL("cumulative_base"."Sales Month", DATE '0001-01-01') = NVL("cumulative_window"."Sales Month", DATE '0001-01-01') AND NVL2("cumulative_base"."Sales Month", 1, 0) = NVL2("cumulative_window"."Sales Month", 1, 0)
)
SELECT "Sales Month" AS "Sales Month", "Total Sales" AS "Total Sales", CAST("YTD Sales" AS DECIMAL(18, 2)) AS "YTD Sales"
FROM "cumulative_joined" "cumulative_joined"
