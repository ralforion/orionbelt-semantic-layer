WITH "cumulative_base" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
WHERE CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2022-03-01' AND CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2022-07-01'
GROUP BY "Regions"."regionname"
),
"cumulative_as_of_shown" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
WHERE CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2022-03-01' AND CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2022-07-01'
GROUP BY "Regions"."regionname", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
),
"cumulative_as_of_periods" AS (
SELECT "Regions"."regionname" AS "Sales Region Name", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
LEFT JOIN "orionbelt_1"."regions" "Regions" ON "Countries"."region" = "Regions"."regionid"
GROUP BY "Regions"."regionname", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
),
"cumulative_as_of_point" AS (
SELECT MAX("Sales Month") AS "as_of"
FROM "cumulative_as_of_shown" "cumulative_as_of_shown"
),
"cumulative_as_of" AS (
SELECT "cumulative_as_of_periods"."Sales Region Name" AS "Sales Region Name", SUM(CASE WHEN CAST(((EXTRACT(YEAR FROM TRUNC("cumulative_as_of_point"."as_of", 'YYYY')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_point"."as_of", 'YYYY'))) - (EXTRACT(YEAR FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'YYYY')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'YYYY')))) / 12 AS NUMBER(10)) = 0 THEN "cumulative_as_of_periods"."Total Sales" END) AS "YTD Sales", SUM("cumulative_as_of_periods"."Total Sales") AS "Cumulative Sales"
FROM "cumulative_as_of_periods" "cumulative_as_of_periods"
CROSS JOIN "cumulative_as_of_point" "cumulative_as_of_point"
WHERE CAST(((EXTRACT(YEAR FROM TRUNC("cumulative_as_of_point"."as_of", 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_point"."as_of", 'MM'))) - (EXTRACT(YEAR FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'MM')) * 12 + EXTRACT(MONTH FROM TRUNC("cumulative_as_of_periods"."Sales Month", 'MM')))) AS NUMBER(10)) >= 0
GROUP BY "cumulative_as_of_periods"."Sales Region Name"
),
"cumulative_joined" AS (
SELECT "cumulative_base"."Sales Region Name" AS "Sales Region Name", "cumulative_base"."Total Sales" AS "Total Sales", "cumulative_as_of"."YTD Sales" AS "YTD Sales", "cumulative_as_of"."Cumulative Sales" AS "Cumulative Sales"
FROM "cumulative_base" "cumulative_base"
LEFT JOIN "cumulative_as_of" "cumulative_as_of" ON CASE WHEN "cumulative_base"."Sales Region Name" = "cumulative_as_of"."Sales Region Name" OR "cumulative_base"."Sales Region Name" IS NULL AND "cumulative_as_of"."Sales Region Name" IS NULL THEN 0 ELSE 1 END = 0
)
SELECT "Sales Region Name" AS "Sales Region Name", "Total Sales" AS "Total Sales", CAST("YTD Sales" AS DECIMAL(18, 2)) AS "YTD Sales", CAST("Cumulative Sales" AS DECIMAL(18, 2)) AS "Cumulative Sales"
FROM "cumulative_joined" "cumulative_joined"
