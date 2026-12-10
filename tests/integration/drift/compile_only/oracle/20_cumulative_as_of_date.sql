WITH "cumulative_base" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
GROUP BY "Regions"."regionname"
),
"cumulative_as_of_periods" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
GROUP BY "Regions"."regionname", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
),
"cumulative_as_of" AS (
SELECT "cumulative_as_of_periods"."Sales Region Name" AS "Sales Region Name", SUM(CASE WHEN CAST(((EXTRACT(YEAR FROM TRUNC(CAST(TRUNC(DATE '2022-03-18', 'MM') AS DATE), 'YYYY')) * 12 + EXTRACT(MONTH FROM TRUNC(CAST(TRUNC(DATE '2022-03-18', 'MM') AS DATE), 'YYYY'))) - (EXTRACT(YEAR FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'YYYY')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'YYYY')))) / 12 AS NUMBER(10)) = 0 THEN "cumulative_as_of_periods"."Total Sales" END) AS "YTD Sales", SUM("cumulative_as_of_periods"."Total Sales") AS "Cumulative Sales"
FROM "cumulative_as_of_periods" "cumulative_as_of_periods"
WHERE CAST(((EXTRACT(YEAR FROM TRUNC(CAST(TRUNC(DATE '2022-03-18', 'MM') AS DATE), 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC(CAST(TRUNC(DATE '2022-03-18', 'MM') AS DATE), 'MM'))) - (EXTRACT(YEAR FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'MM')))) AS NUMBER(10)) >= 0
GROUP BY "cumulative_as_of_periods"."Sales Region Name"
),
"cumulative_as_of_periods_2" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(TRUNC("Sales"."salesdate", 'DD') AS DATE) AS "Sales Date", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
GROUP BY "Regions"."regionname", CAST(TRUNC("Sales"."salesdate", 'DD') AS DATE)
),
"cumulative_as_of_2" AS (
SELECT "cumulative_as_of_periods_2"."Sales Region Name" AS "Sales Region Name", SUM(CASE WHEN CAST(((EXTRACT(YEAR FROM TRUNC(DATE '2022-03-18', 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC(DATE '2022-03-18', 'MM'))) - (EXTRACT(YEAR FROM TRUNC("cumulative_as_of_periods_2"."Sales Date", 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_periods_2"."Sales Date", 'MM')))) AS NUMBER(10)) = 0 THEN "cumulative_as_of_periods_2"."Total Sales" END) AS "MTD Sales", AVG(CASE WHEN CAST(ROUND((TRUNC(DATE '2022-03-18', 'DD') - TRUNC("cumulative_as_of_periods_2"."Sales Date", 'DD')) * 1) AS NUMBER(10)) <= 29 THEN "cumulative_as_of_periods_2"."Total Sales" END) AS "Rolling 30 Day Sales", MAX(CASE WHEN CAST(ROUND((TRUNC(DATE '2022-03-18', 'DD') - TRUNC("cumulative_as_of_periods_2"."Sales Date", 'DD')) * 1) AS NUMBER(10)) <= 29 THEN "cumulative_as_of_periods_2"."Total Sales" END) AS "Peak Daily Sales 30D"
FROM "cumulative_as_of_periods_2" "cumulative_as_of_periods_2"
WHERE CAST(ROUND((TRUNC(DATE '2022-03-18', 'DD') - TRUNC("cumulative_as_of_periods_2"."Sales Date", 'DD')) * 1) AS NUMBER(10)) >= 0
GROUP BY "cumulative_as_of_periods_2"."Sales Region Name"
),
"cumulative_joined" AS (
SELECT "cumulative_base"."Sales Region Name" AS "Sales Region Name", "cumulative_base"."Total Sales" AS "Total Sales", "cumulative_as_of"."YTD Sales" AS "YTD Sales", "cumulative_as_of"."Cumulative Sales" AS "Cumulative Sales", "cumulative_as_of_2"."MTD Sales" AS "MTD Sales", "cumulative_as_of_2"."Rolling 30 Day Sales" AS "Rolling 30 Day Sales", "cumulative_as_of_2"."Peak Daily Sales 30D" AS "Peak Daily Sales 30D"
FROM "cumulative_base" "cumulative_base"
LEFT JOIN "cumulative_as_of" "cumulative_as_of" ON CASE WHEN "cumulative_base"."Sales Region Name" = "cumulative_as_of"."Sales Region Name" OR "cumulative_base"."Sales Region Name" IS NULL AND "cumulative_as_of"."Sales Region Name" IS NULL THEN 0 ELSE 1 END = 0
LEFT JOIN "cumulative_as_of_2" "cumulative_as_of_2" ON CASE WHEN "cumulative_base"."Sales Region Name" = "cumulative_as_of_2"."Sales Region Name" OR "cumulative_base"."Sales Region Name" IS NULL AND "cumulative_as_of_2"."Sales Region Name" IS NULL THEN 0 ELSE 1 END = 0
)
SELECT "Sales Region Name" AS "Sales Region Name", "Total Sales" AS "Total Sales", CAST("YTD Sales" AS DECIMAL(18, 2)) AS "YTD Sales", CAST("Cumulative Sales" AS DECIMAL(18, 2)) AS "Cumulative Sales", CAST("MTD Sales" AS DECIMAL(18, 2)) AS "MTD Sales", CAST("Rolling 30 Day Sales" AS DECIMAL(18, 0)) AS "Rolling 30 Day Sales", CAST("Peak Daily Sales 30D" AS DECIMAL(18, 2)) AS "Peak Daily Sales 30D"
FROM "cumulative_joined" "cumulative_joined"
