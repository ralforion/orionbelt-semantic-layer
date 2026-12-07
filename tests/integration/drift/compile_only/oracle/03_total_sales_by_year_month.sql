SELECT CAST(TRUNC("Sales"."salesdate", 'YYYY') AS DATE) AS "Sales Year", CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) AS "Sales Month", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
GROUP BY CAST(TRUNC("Sales"."salesdate", 'YYYY') AS DATE), CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE)
