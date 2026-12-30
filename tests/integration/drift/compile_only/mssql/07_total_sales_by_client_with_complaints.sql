WITH [composite_01] AS (
SELECT [Clients].[clientname] AS [Sales Client Name], CAST(NULL AS NVARCHAR(MAX)) AS [Complaint Client Name], [Sales].[salesamount] AS [Total Sales], CAST(NULL AS INT) AS [Client Complaints Count]
FROM [orionbelt_1].[sales] AS [Sales]
LEFT JOIN [orionbelt_1].[clients] AS [Clients] ON [Sales].[salesclient] = [Clients].[clientid]
UNION ALL
SELECT CAST(NULL AS NVARCHAR(MAX)) AS [Sales Client Name], [Clients].[clientname] AS [Complaint Client Name], CAST(NULL AS DECIMAL(38, 20)) AS [Total Sales], CAST(1 AS INT) AS [Client Complaints Count]
FROM [orionbelt_1].[clientcomplaints] AS [Client Complaints]
LEFT JOIN [orionbelt_1].[clients] AS [Clients] ON [Client Complaints].[complclientid] = [Clients].[clientid]
)
SELECT COALESCE([Sales Client Name], [Complaint Client Name]) AS [Client], CAST(SUM([composite_01].[Total Sales]) AS DECIMAL(18, 2)) AS [Total Sales], CAST(COUNT_BIG([composite_01].[Client Complaints Count]) AS INT) AS [Client Complaints Count]
FROM [composite_01] AS [composite_01]
GROUP BY COALESCE([Sales Client Name], [Complaint Client Name])
HAVING CAST(COUNT_BIG([composite_01].[Client Complaints Count]) AS INT) > 0
