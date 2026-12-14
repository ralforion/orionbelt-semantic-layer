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
LEFT JOIN "cumulative_rolling" "cumulative_rolling" ON CASE WHEN "cumulative_base"."Sales Date" = "cumulative_rolling"."Sales Date" OR "cumulative_base"."Sales Date" IS NULL AND "cumulative_rolling"."Sales Date" IS NULL THEN 0 ELSE 1 END = 0
)
SELECT "Sales Date" AS "Sales Date", CAST("Rolling 30 Day Sales" AS DECIMAL(18, 0)) AS "Rolling 30 Day Sales"
FROM "cumulative_joined" "cumulative_joined"
