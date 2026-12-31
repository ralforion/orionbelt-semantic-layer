SELECT CAST(CAST(SUM([Sales].[salesamount]) AS FLOAT) / NULLIF(NULLIF(COUNT_BIG(1), 0), 0) AS DECIMAL(18, 2)) AS [Average Sale]
FROM [orionbelt_1].[sales] AS [Sales]
