SELECT REGEXP_SUBSTR("Clients"."clientemail", '(.*?)(' || REGEXP_REPLACE('@', '([][\.^$*+?(){}|/-])', '\\\1') || '|$)', 1, 2, 'n', 1) AS "Sales Client Email Domain", CAST(SUM("Sales"."salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
GROUP BY REGEXP_SUBSTR("Clients"."clientemail", '(.*?)(' || REGEXP_REPLACE('@', '([][\.^$*+?(){}|/-])', '\\\1') || '|$)', 1, 2, 'n', 1)
