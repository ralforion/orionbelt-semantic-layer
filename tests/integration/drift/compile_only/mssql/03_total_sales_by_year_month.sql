SELECT CAST(DATETRUNC(year, [Sales].[salesdate]) AS DATE) AS [Sales Year], CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) AS [Sales Month], CAST(SUM([Sales].[salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
FROM [orionbelt_1].[sales] AS [Sales]
GROUP BY CAST(DATETRUNC(year, [Sales].[salesdate]) AS DATE), CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE)
