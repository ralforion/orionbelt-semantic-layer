WITH "composite_01" AS (
SELECT "Returns"."returnamount" AS "Total Returns", CAST(NULL AS DECIMAL(38, 20)) AS "Total Sales"
FROM "orionbelt_1"."returns" "Returns"
UNION ALL
SELECT CAST(NULL AS DECIMAL(38, 20)) AS "Total Returns", "Sales"."salesamount" AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
)
SELECT CAST(SUM("composite_01"."Total Returns") / CASE WHEN CASE WHEN SUM("composite_01"."Total Sales") = 0 THEN NULL ELSE SUM("composite_01"."Total Sales") END = 0 THEN NULL ELSE CASE WHEN SUM("composite_01"."Total Sales") = 0 THEN NULL ELSE SUM("composite_01"."Total Sales") END END AS DECIMAL(18, 4)) AS "Return Rate"
FROM "composite_01" "composite_01"
