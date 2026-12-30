WITH [cumulative_base] AS (
SELECT CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) AS [Sales Month], CAST(SUM([Sales].[salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
FROM [orionbelt_1].[sales] AS [Sales]
GROUP BY CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE)
)
SELECT [Sales Month] AS [Sales Month], CAST(SUM([Total Sales]) OVER (ORDER BY CASE WHEN [Sales Month] IS NULL THEN 1 ELSE 0 END, [Sales Month] ASC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS DECIMAL(18, 2)) AS [Cumulative Sales]
FROM [cumulative_base] AS [cumulative_base]
