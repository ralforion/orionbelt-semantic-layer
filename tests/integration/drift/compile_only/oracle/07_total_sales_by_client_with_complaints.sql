WITH "composite_01" AS (
SELECT "Clients"."clientname" AS "Sales Client Name", CAST(NULL AS VARCHAR2(4000)) AS "Complaint Client Name", "Sales"."salesamount" AS "Total Sales", CAST(NULL AS NUMBER(10)) AS "Client Complaints Count"
FROM "orionbelt_1"."sales" "Sales"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Sales"."salesclient" = "Clients"."clientid"
UNION ALL
SELECT CAST(NULL AS VARCHAR2(4000)) AS "Sales Client Name", "Clients"."clientname" AS "Complaint Client Name", CAST(NULL AS DECIMAL(38, 20)) AS "Total Sales", CAST(1 AS NUMBER(10)) AS "Client Complaints Count"
FROM "orionbelt_1"."clientcomplaints" "Client Complaints"
LEFT JOIN "orionbelt_1"."clients" "Clients" ON "Client Complaints"."complclientid" = "Clients"."clientid"
)
SELECT COALESCE("Sales Client Name", "Complaint Client Name") AS "Client", CAST(SUM("composite_01"."Total Sales") AS DECIMAL(18, 2)) AS "Total Sales", CAST(COUNT("composite_01"."Client Complaints Count") AS NUMBER(10)) AS "Client Complaints Count"
FROM "composite_01" "composite_01"
GROUP BY COALESCE("Sales Client Name", "Complaint Client Name")
HAVING CAST(COUNT("composite_01"."Client Complaints Count") AS NUMBER(10)) > 0
