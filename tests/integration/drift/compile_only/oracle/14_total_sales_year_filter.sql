SELECT CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
WHERE CAST(TRUNC("Sales"."salesdate", 'YYYY') AS DATE) = DATE '2025-01-01'
