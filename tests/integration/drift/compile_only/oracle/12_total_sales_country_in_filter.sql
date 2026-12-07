SELECT CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
LEFT JOIN "orionbelt_1"."countries" "Countries" ON "Clients"."clientcountryid" = "Countries"."countryid"
WHERE "Countries"."countryname" IN ('Croatia', 'Austria')
