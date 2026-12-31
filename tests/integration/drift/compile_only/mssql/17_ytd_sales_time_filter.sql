WITH [cumulative_base] AS (
SELECT CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) AS [Sales Month], CAST(SUM([Sales].[salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
FROM [orionbelt_1].[sales] AS [Sales]
WHERE CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) >= CAST('2021-03-01' AS DATE) AND CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) < CAST('2021-05-01' AS DATE)
GROUP BY CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE)
),
[cumulative_lookback] AS (
SELECT CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE) AS [Sales Month], CAST(SUM([Sales].[salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
FROM [orionbelt_1].[sales] AS [Sales]
GROUP BY CAST(DATETRUNC(month, [Sales].[salesdate]) AS DATE)
),
[cumulative_window] AS (
SELECT [Sales Month] AS [Sales Month], SUM([Total Sales]) OVER (PARTITION BY DATETRUNC(year, [Sales Month]) ORDER BY CASE WHEN [Sales Month] IS NULL THEN 1 ELSE 0 END, [Sales Month] ASC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS [YTD Sales]
FROM [cumulative_lookback] AS [cumulative_lookback]
),
[cumulative_joined] AS (
SELECT [cumulative_base].[Sales Month] AS [Sales Month], [cumulative_base].[Total Sales] AS [Total Sales], [cumulative_window].[YTD Sales] AS [YTD Sales]
FROM [cumulative_base] AS [cumulative_base]
LEFT JOIN [cumulative_window] AS [cumulative_window] ON [cumulative_base].[Sales Month] IS NOT DISTINCT FROM [cumulative_window].[Sales Month]
)
SELECT [Sales Month] AS [Sales Month], [Total Sales] AS [Total Sales], CAST([YTD Sales] AS DECIMAL(18, 2)) AS [YTD Sales]
FROM [cumulative_joined] AS [cumulative_joined]
