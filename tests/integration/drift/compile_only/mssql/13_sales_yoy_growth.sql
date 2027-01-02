WITH [date_range] AS (
SELECT MIN([__ob_pop_src].[__ob_bucket]) AS min_date,
       MAX([__ob_pop_src].[__ob_bucket]) AS max_date
  FROM (
    SELECT DATETRUNC(month, [Sales].[salesdate]) AS [__ob_bucket]
      FROM [orionbelt_1].[sales] AS [Sales]
  ) AS [__ob_pop_src]
),
[date_spine] AS (
SELECT DATEADD(month, value, (SELECT min_date FROM [date_range])) AS spine_date,
       CASE WHEN DATEADD(year, -1, DATEADD(month, value, (SELECT min_date FROM [date_range]))) >= (SELECT min_date FROM [date_range])
            THEN DATEADD(year, -1, DATEADD(month, value, (SELECT min_date FROM [date_range]))) END AS spine_date_prev
FROM (SELECT TOP (CASE WHEN (SELECT min_date FROM [date_range]) <= (SELECT max_date FROM [date_range]) THEN DATEDIFF(month, (SELECT min_date FROM [date_range]), (SELECT max_date FROM [date_range])) + 1 ELSE 0 END)
             value
      FROM GENERATE_SERIES(0, 2147483646, 1)
      ORDER BY value) AS [series]
),
[pop_base] AS (
SELECT [date_spine].spine_date AS [Sales Month],
       CAST(SUM([__ob_pop_src].[Sales__salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
  FROM (
    SELECT DATETRUNC(month, [Sales].[salesdate]) AS [__ob_bucket],
           [Sales].[salesamount] AS [Sales__salesamount]
      FROM [orionbelt_1].[sales] AS [Sales]
  ) AS [__ob_pop_src]
  JOIN [date_spine]
    ON [__ob_pop_src].[__ob_bucket] = [date_spine].spine_date
  GROUP BY [date_spine].spine_date
UNION ALL
SELECT (SELECT spine_date FROM [date_spine] WHERE 1 = 0) AS [Sales Month],
       CAST(SUM([__ob_pop_src].[Sales__salesamount]) AS DECIMAL(18, 2)) AS [Total Sales]
  FROM (
    SELECT DATETRUNC(month, [Sales].[salesdate]) AS [__ob_bucket],
           [Sales].[salesamount] AS [Sales__salesamount]
      FROM [orionbelt_1].[sales] AS [Sales]
  ) AS [__ob_pop_src]
  WHERE [__ob_pop_src].[__ob_bucket] IS NULL
  HAVING COUNT(*) > 0
),
[pop_compare] AS (
SELECT [pop_base].[Sales Month] AS [Sales Month],
       CAST([pop_base].[Total Sales] AS FLOAT) / NULLIF(pop_prev.[Total Sales], 0) - 1 AS [Sales YoY Growth]
  FROM (SELECT * FROM [pop_base] WHERE [Sales Month] IS NOT NULL) AS [pop_base]
  LEFT JOIN [date_spine] ON [pop_base].[Sales Month] = [date_spine].spine_date
  LEFT JOIN (SELECT * FROM [pop_base] WHERE [Sales Month] IS NOT NULL) AS pop_prev
    ON [date_spine].spine_date_prev = pop_prev.[Sales Month]
UNION ALL
SELECT [pop_base].[Sales Month] AS [Sales Month],
       CAST([pop_base].[Total Sales] AS FLOAT) / NULLIF(pop_prev.[Total Sales], 0) - 1 AS [Sales YoY Growth]
  FROM (SELECT * FROM [pop_base] WHERE [Sales Month] IS NULL) AS [pop_base]
  LEFT JOIN (SELECT * FROM [date_spine] WHERE 1 = 0) AS [date_spine] ON 1 = 0
  LEFT JOIN (SELECT * FROM [pop_base] WHERE 1 = 0) AS pop_prev ON 1 = 0
)
SELECT [Sales Month] AS [Sales Month], CAST([Sales YoY Growth] AS DECIMAL(18, 4)) AS [Sales YoY Growth]
FROM [pop_compare] AS [pop_compare]
