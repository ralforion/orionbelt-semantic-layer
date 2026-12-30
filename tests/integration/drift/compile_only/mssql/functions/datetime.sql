-- mssql · datetime functions

-- date_trunc(unit, x)
--   date_trunc('month', DATE '2026-08-15') = '2026-08-01'
DATETRUNC(month, CAST('2026-08-15' AS DATE));
--   date_trunc('quarter', DATE '2026-08-15') = '2026-07-01'
DATETRUNC(quarter, CAST('2026-08-15' AS DATE));
--   date_trunc('week', DATE '2026-08-15') = '2026-08-10'
DATETRUNC(iso_week, CAST('2026-08-15' AS DATE));
--   date_trunc('year', DATE '2026-08-15') = '2026-01-01'
DATETRUNC(year, CAST('2026-08-15' AS DATE));

-- date_add(unit, n, x)
--   date_add('day', 5, DATE '2026-08-01') = '2026-08-06'
DATEADD(day, 5, CAST('2026-08-01' AS DATE));
--   date_add('day', -5, DATE '2026-08-01') = '2026-07-27'
DATEADD(day, -5, CAST('2026-08-01' AS DATE));
--   date_add('month', 1, DATE '2026-01-31') = '2026-02-28'
DATEADD(month, 1, CAST('2026-01-31' AS DATE));
--   date_add('year', 1, DATE '2026-08-01') = '2027-08-01'
DATEADD(year, 1, CAST('2026-08-01' AS DATE));
--   date_add('quarter', 1 + 1, DATE '2026-01-01') = '2026-07-01'
DATEADD(quarter, 1 + 1, CAST('2026-01-01' AS DATE));
--   date_add('week', 2, DATE '2026-08-01') = '2026-08-15'
DATEADD(week, 2, CAST('2026-08-01' AS DATE));
--   date_add('day', div(7, 2), DATE '2026-08-01') = '2026-08-04'
DATEADD(day, ROUND((7 / NULLIF(2, 0)), 0, 1), CAST('2026-08-01' AS DATE));

-- date_diff(unit, start, end)
--   date_diff('day', DATE '2026-08-01', DATE '2026-08-15') = 14
DATEDIFF_BIG(day, CAST('2026-08-01' AS DATE), CAST('2026-08-15' AS DATE));
--   date_diff('week', DATE '2026-08-09', DATE '2026-08-15') = 1
ROUND((DATEDIFF_BIG(day, DATETRUNC(iso_week, CAST('2026-08-09' AS DATE)), DATETRUNC(iso_week, CAST('2026-08-15' AS DATE))) / 7), 0, 1);
--   date_diff('day', DATE '2026-08-15', DATE '2026-08-01') = -14
DATEDIFF_BIG(day, CAST('2026-08-15' AS DATE), CAST('2026-08-01' AS DATE));
--   date_diff('month', DATE '2026-01-31', DATE '2026-03-01') = 2
DATEDIFF_BIG(month, CAST('2026-01-31' AS DATE), CAST('2026-03-01' AS DATE));
--   date_diff('year', DATE '2026-12-31', DATE '2027-01-01') = 1
DATEDIFF_BIG(year, CAST('2026-12-31' AS DATE), CAST('2027-01-01' AS DATE));
--   date_diff('quarter', DATE '2026-03-31', DATE '2026-04-01') = 1
DATEDIFF_BIG(quarter, CAST('2026-03-31' AS DATE), CAST('2026-04-01' AS DATE));
--   date_diff('day', TIMESTAMP '2026-01-31 23:00:00', TIMESTAMP '2026-02-01 01:00:00') = 1
DATEDIFF_BIG(day, CAST('2026-01-31 23:00:00' AS DATETIME2), CAST('2026-02-01 01:00:00' AS DATETIME2));
--   date_diff('hour', TIMESTAMP '2026-01-31 12:30:00', TIMESTAMP '2026-01-31 13:10:00') = 1
DATEDIFF_BIG(hour, CAST('2026-01-31 12:30:00' AS DATETIME2), CAST('2026-01-31 13:10:00' AS DATETIME2));
--   date_diff('second', TIMESTAMP '2026-01-01 00:00:00.9', TIMESTAMP '2026-01-01 00:00:01.1') = 1
DATEDIFF_BIG(second, CAST('2026-01-01 00:00:00.9' AS DATETIME2), CAST('2026-01-01 00:00:01.1' AS DATETIME2));

-- extract(unit, x)
--   extract('year', DATE '2026-08-15') = 2026
DATEPART(year, CAST('2026-08-15' AS DATE));
--   extract('month', DATE '2026-08-15') = 8
DATEPART(month, CAST('2026-08-15' AS DATE));
--   extract('quarter', DATE '2026-08-15') = 3
DATEPART(quarter, CAST('2026-08-15' AS DATE));
--   extract('week', DATE '2026-08-15') = 33
DATEPART(iso_week, CAST('2026-08-15' AS DATE));
--   extract('day', DATE '2026-08-15') = 15
DATEPART(day, CAST('2026-08-15' AS DATE));
--   extract('day_of_week', DATE '2026-08-15') = 6
((DATEPART(weekday, CAST('2026-08-15' AS DATE)) + @@DATEFIRST + 5) % 7 + 1);
--   extract('day_of_week', DATE '2026-08-16') = 7
((DATEPART(weekday, CAST('2026-08-16' AS DATE)) + @@DATEFIRST + 5) % 7 + 1);
--   extract('day_of_week', DATE '2026-08-10') = 1
((DATEPART(weekday, CAST('2026-08-10' AS DATE)) + @@DATEFIRST + 5) % 7 + 1);

-- last_day(x)
--   last_day(DATE '2026-08-15') = '2026-08-31'
EOMONTH(CAST('2026-08-15' AS DATE));
--   last_day(DATE '2026-02-01') = '2026-02-28'
EOMONTH(CAST('2026-02-01' AS DATE));

-- current_date()
--   date_diff('day', current_date(), current_date()) = 0
DATEDIFF_BIG(day, CAST(SYSDATETIME() AS DATE), CAST(SYSDATETIME() AS DATE));

-- current_timestamp()
--   date_diff('day', current_timestamp(), current_timestamp()) = 0
DATEDIFF_BIG(day, SYSDATETIME(), SYSDATETIME());

-- current_time()
--   CASE WHEN current_time() IS NULL THEN 0 ELSE 1 END = 1
CASE WHEN CAST(SYSDATETIME() AS TIME) IS NULL THEN 0 ELSE 1 END;
