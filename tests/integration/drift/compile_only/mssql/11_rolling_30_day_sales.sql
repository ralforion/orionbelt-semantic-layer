WITH [cumulative_base] AS (
SELECT CAST(DATETRUNC(day, [Sales].[salesdate]) AS DATE) AS [Sales Date], CAST(SUM([Sales].[salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
FROM [orionbelt_1].[sales] AS [Sales]
GROUP BY CAST(DATETRUNC(day, [Sales].[salesdate]) AS DATE)
),
[cumulative_rolling] AS (
SELECT [cumulative_current].[Sales Date] AS [Sales Date], AVG([cumulative_prior].[Total Sales] + 0.0) AS [Rolling 30 Day Sales]
FROM [cumulative_base] AS [cumulative_current]
INNER JOIN [cumulative_base] AS [cumulative_prior] ON DATEDIFF_BIG(day, [cumulative_prior].[Sales Date], [cumulative_current].[Sales Date]) >= 0 AND DATEDIFF_BIG(day, [cumulative_prior].[Sales Date], [cumulative_current].[Sales Date]) <= 29 OR [cumulative_current].[Sales Date] IS NULL AND [cumulative_prior].[Sales Date] IS NULL
GROUP BY [cumulative_current].[Sales Date]
),
[cumulative_joined] AS (
SELECT [cumulative_base].[Sales Date] AS [Sales Date], [cumulative_rolling].[Rolling 30 Day Sales] AS [Rolling 30 Day Sales]
FROM [cumulative_base] AS [cumulative_base]
LEFT JOIN [cumulative_rolling] AS [cumulative_rolling] ON [cumulative_base].[Sales Date] IS NOT DISTINCT FROM [cumulative_rolling].[Sales Date]
)
SELECT [Sales Date] AS [Sales Date], CAST([Rolling 30 Day Sales] AS DECIMAL(18, 0)) AS [Rolling 30 Day Sales]
FROM [cumulative_joined] AS [cumulative_joined]
