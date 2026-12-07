SELECT "Clients"."clientname" AS "Sales Client Name", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
GROUP BY "Clients"."clientname"
