WITH "cumulative_base" AS (
SELECT CAST(TRUNC("Sales"."salesdate", 'DD') AS DATE) AS "Sales Date", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
GROUP BY CAST(TRUNC("Sales"."salesdate", 'DD') AS DATE)
),
"cumulative_rolling" AS (
SELECT "cumulative_current"."Sales Date" AS "Sales Date", AVG("cumulative_prior"."Total Sales") AS "Rolling 30 Day Sales"
FROM "cumulative_base" "cumulative_current"
INNER JOIN "cumulative_base" "cumulative_prior" ON CAST(ROUND((TRUNC("cumulative_current"."Sales Date", 'DD') - TRUNC("cumulative_prior"."Sales Date", 'DD')) * 1) AS NUMBER(10)) >= 0 AND CAST(ROUND((TRUNC("cumulative_current"."Sales Date", 'DD') - TRUNC("cumulative_prior"."Sales Date", 'DD')) * 1) AS NUMBER(10)) <= 29 OR "cumulative_current"."Sales Date" IS NULL AND "cumulative_prior"."Sales Date" IS NULL
GROUP BY "cumulative_current"."Sales Date"
),
"cumulative_joined" AS (
SELECT "cumulative_base"."Sales Date" AS "Sales Date", "cumulative_rolling"."Rolling 30 Day Sales" AS "Rolling 30 Day Sales"
FROM "cumulative_base" "cumulative_base"
LEFT JOIN "cumulative_rolling" "cumulative_rolling" ON NVL("cumulative_base"."Sales Date", DATE '0001-01-01') = NVL("cumulative_rolling"."Sales Date", DATE '0001-01-01') AND NVL2("cumulative_base"."Sales Date", 1, 0) = NVL2("cumulative_rolling"."Sales Date", 1, 0)
)
SELECT "Sales Date" AS "Sales Date", CAST("Rolling 30 Day Sales" AS DECIMAL(18, 0)) AS "Rolling 30 Day Sales"
FROM "cumulative_joined" "cumulative_joined"
