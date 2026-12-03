-- databricks · datetime functions

-- date_trunc(unit, x)
--   date_trunc('month', DATE '2026-08-15') = '2026-08-01'
CAST(DATE_TRUNC('month', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ);
--   date_trunc('quarter', DATE '2026-08-15') = '2026-07-01'
CAST(DATE_TRUNC('quarter', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ);
--   date_trunc('week', DATE '2026-08-15') = '2026-08-10'
CAST(DATE_TRUNC('week', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ);
--   date_trunc('year', DATE '2026-08-15') = '2026-01-01'
CAST(DATE_TRUNC('year', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ);

-- date_add(unit, n, x)
--   date_add('day', 5, DATE '2026-08-01') = '2026-08-06'
(CAST('2026-08-01' AS DATE) + make_interval(0, 0, 0, 5, 0, 0, 0));
--   date_add('day', -5, DATE '2026-08-01') = '2026-07-27'
(CAST('2026-08-01' AS DATE) + make_interval(0, 0, 0, -5, 0, 0, 0));
--   date_add('month', 1, DATE '2026-01-31') = '2026-02-28'
(CAST('2026-01-31' AS DATE) + make_interval(0, 1, 0, 0, 0, 0, 0));
--   date_add('year', 1, DATE '2026-08-01') = '2027-08-01'
(CAST('2026-08-01' AS DATE) + make_interval(1, 0, 0, 0, 0, 0, 0));
--   date_add('quarter', 1 + 1, DATE '2026-01-01') = '2026-07-01'
(CAST('2026-01-01' AS DATE) + make_interval(0, (1 + 1) * 3, 0, 0, 0, 0, 0));
--   date_add('week', 2, DATE '2026-08-01') = '2026-08-15'
(CAST('2026-08-01' AS DATE) + make_interval(0, 0, 2, 0, 0, 0, 0));
--   date_add('day', div(7, 2), DATE '2026-08-01') = '2026-08-04'
(CAST('2026-08-01' AS DATE) + make_interval(0, 0, 0, (7 div NULLIF(2, 0)), 0, 0, 0));

-- date_diff(unit, start, end)
--   date_diff('day', DATE '2026-08-01', DATE '2026-08-15') = 14
date_diff(DAY, CAST(DATE_TRUNC('day', CAST('2026-08-01' AS DATE)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ));
--   date_diff('week', DATE '2026-08-09', DATE '2026-08-15') = 1
(date_diff(DAY, CAST(DATE_TRUNC('day', CAST(DATE_TRUNC('week', CAST('2026-08-09' AS DATE)) AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CAST(DATE_TRUNC('week', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ)) div 7);
--   date_diff('day', DATE '2026-08-15', DATE '2026-08-01') = -14
date_diff(DAY, CAST(DATE_TRUNC('day', CAST('2026-08-15' AS DATE)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CAST('2026-08-01' AS DATE)) AS TIMESTAMP_NTZ));
--   date_diff('month', DATE '2026-01-31', DATE '2026-03-01') = 2
date_diff(MONTH, CAST(DATE_TRUNC('month', CAST('2026-01-31' AS DATE)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('month', CAST('2026-03-01' AS DATE)) AS TIMESTAMP_NTZ));
--   date_diff('year', DATE '2026-12-31', DATE '2027-01-01') = 1
date_diff(YEAR, CAST(DATE_TRUNC('year', CAST('2026-12-31' AS DATE)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('year', CAST('2027-01-01' AS DATE)) AS TIMESTAMP_NTZ));
--   date_diff('quarter', DATE '2026-03-31', DATE '2026-04-01') = 1
date_diff(QUARTER, CAST(DATE_TRUNC('quarter', CAST('2026-03-31' AS DATE)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('quarter', CAST('2026-04-01' AS DATE)) AS TIMESTAMP_NTZ));
--   date_diff('day', TIMESTAMP '2026-01-31 23:00:00', TIMESTAMP '2026-02-01 01:00:00') = 1
date_diff(DAY, CAST(DATE_TRUNC('day', CAST('2026-01-31 23:00:00' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CAST('2026-02-01 01:00:00' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ));
--   date_diff('hour', TIMESTAMP '2026-01-31 12:30:00', TIMESTAMP '2026-01-31 13:10:00') = 1
date_diff(HOUR, CAST(DATE_TRUNC('hour', CAST('2026-01-31 12:30:00' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('hour', CAST('2026-01-31 13:10:00' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ));
--   date_diff('second', TIMESTAMP '2026-01-01 00:00:00.9', TIMESTAMP '2026-01-01 00:00:01.1') = 1
date_diff(SECOND, CAST(DATE_TRUNC('second', CAST('2026-01-01 00:00:00.9' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('second', CAST('2026-01-01 00:00:01.1' AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ));

-- extract(unit, x)
--   extract('year', DATE '2026-08-15') = 2026
EXTRACT(YEAR FROM CAST('2026-08-15' AS DATE));
--   extract('month', DATE '2026-08-15') = 8
EXTRACT(MONTH FROM CAST('2026-08-15' AS DATE));
--   extract('quarter', DATE '2026-08-15') = 3
EXTRACT(QUARTER FROM CAST('2026-08-15' AS DATE));
--   extract('week', DATE '2026-08-15') = 33
EXTRACT(WEEK FROM CAST('2026-08-15' AS DATE));
--   extract('day', DATE '2026-08-15') = 15
EXTRACT(DAY FROM CAST('2026-08-15' AS DATE));
--   extract('day_of_week', DATE '2026-08-15') = 6
EXTRACT(DAYOFWEEK_ISO FROM CAST('2026-08-15' AS DATE));
--   extract('day_of_week', DATE '2026-08-16') = 7
EXTRACT(DAYOFWEEK_ISO FROM CAST('2026-08-16' AS DATE));
--   extract('day_of_week', DATE '2026-08-10') = 1
EXTRACT(DAYOFWEEK_ISO FROM CAST('2026-08-10' AS DATE));

-- last_day(x)
--   last_day(DATE '2026-08-15') = '2026-08-31'
LAST_DAY(CAST('2026-08-15' AS DATE));
--   last_day(DATE '2026-02-01') = '2026-02-28'
LAST_DAY(CAST('2026-02-01' AS DATE));

-- current_date()
--   date_diff('day', current_date(), current_date()) = 0
date_diff(DAY, CAST(DATE_TRUNC('day', CURRENT_DATE()) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CURRENT_DATE()) AS TIMESTAMP_NTZ));

-- current_timestamp()
--   date_diff('day', current_timestamp(), current_timestamp()) = 0
date_diff(DAY, CAST(DATE_TRUNC('day', CAST(current_timestamp() AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', CAST(current_timestamp() AS TIMESTAMP_NTZ)) AS TIMESTAMP_NTZ));

-- current_time()
--   CASE WHEN current_time() IS NULL THEN 0 ELSE 1 END = 1
CASE WHEN date_format(CAST(current_timestamp() AS TIMESTAMP_NTZ), 'HH:mm:ss') IS NULL THEN 0 ELSE 1 END;
