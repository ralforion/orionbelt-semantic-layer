WITH "date_range" AS (
SELECT MIN("__ob_pop_src"."__ob_bucket") AS min_date,
       MAX("__ob_pop_src"."__ob_bucket") AS max_date
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket"
      FROM "orionbelt_1"."sales" AS "Sales"
      WHERE (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) < '2021-05-01') AND (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) >= '2021-03-01')
  ) AS "__ob_pop_src"
),
"date_spine" AS (
SELECT d AS spine_date,
       CASE WHEN CAST(TIMESTAMPADD(MONTH, -1, d) AS DATE) >= (SELECT min_date FROM "date_range")
            THEN CAST(TIMESTAMPADD(MONTH, -1, d) AS DATE) END AS spine_date_prev
FROM (
  SELECT CAST(TIMESTAMPADD(MONTH, n, (SELECT min_date FROM "date_range")) AS DATE) AS d
  FROM (
    SELECT high.n * 1000 + low.n AS n
    FROM (
      SELECT n
      FROM (
        SELECT a.n * 1 + b.n * 10 + c.n * 100 + d.n * 1000 AS n
        FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS a(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS b(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS c(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS d(n)
      ) AS thousands
      WHERE n * 1000 <= TIMESTAMPDIFF(MONTH, (SELECT min_date FROM "date_range"), (SELECT max_date FROM "date_range"))
    ) AS high
    CROSS JOIN (
      SELECT a.n * 1 + b.n * 10 + c.n * 100 AS n
      FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS a(n)
      CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS b(n)
      CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS c(n)
    ) AS low
    WHERE high.n * 1000 + low.n <= TIMESTAMPDIFF(MONTH, (SELECT min_date FROM "date_range"), (SELECT max_date FROM "date_range"))
  ) AS nums
  WHERE (SELECT min_date FROM "date_range") <= (SELECT max_date FROM "date_range")
) AS spine
),
"pop_base" AS (
SELECT "date_spine".spine_date AS "Sales Month",
       CASE WHEN CAST(CASE WHEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) = 0 AND ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE) OR ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(38, 2))) >= 10000000000000000 THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 THEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) END AS "Total Sales"
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
      WHERE (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) < '2021-05-01') AND (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) >= '2021-03-01')
  ) AS "__ob_pop_src"
  JOIN "date_spine"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine".spine_date
  GROUP BY 1
UNION ALL
SELECT (SELECT spine_date FROM "date_spine" WHERE 1 = 0) AS "Sales Month",
       CASE WHEN CAST(CASE WHEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) = 0 AND ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE) OR ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(38, 2))) >= 10000000000000000 THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 THEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) END AS "Total Sales"
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
      WHERE (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) < '2021-05-01') AND (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) >= '2021-03-01')
  ) AS "__ob_pop_src"
  WHERE "__ob_pop_src"."__ob_bucket" IS NULL
  HAVING COUNT(*) > 0
),
"date_range_lookback" AS (
SELECT MIN("__ob_pop_src"."__ob_bucket") AS min_date,
       MAX("__ob_pop_src"."__ob_bucket") AS max_date
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket"
      FROM "orionbelt_1"."sales" AS "Sales"
  ) AS "__ob_pop_src"
),
"date_spine_lookback" AS (
SELECT d AS spine_date,
       CASE WHEN CAST(TIMESTAMPADD(MONTH, -1, d) AS DATE) >= (SELECT min_date FROM "date_range_lookback")
            THEN CAST(TIMESTAMPADD(MONTH, -1, d) AS DATE) END AS spine_date_prev
FROM (
  SELECT CAST(TIMESTAMPADD(MONTH, n, (SELECT min_date FROM "date_range_lookback")) AS DATE) AS d
  FROM (
    SELECT high.n * 1000 + low.n AS n
    FROM (
      SELECT n
      FROM (
        SELECT a.n * 1 + b.n * 10 + c.n * 100 + d.n * 1000 AS n
        FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS a(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS b(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS c(n)
        CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS d(n)
      ) AS thousands
      WHERE n * 1000 <= TIMESTAMPDIFF(MONTH, (SELECT min_date FROM "date_range_lookback"), (SELECT max_date FROM "date_range_lookback"))
    ) AS high
    CROSS JOIN (
      SELECT a.n * 1 + b.n * 10 + c.n * 100 AS n
      FROM (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS a(n)
      CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS b(n)
      CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) AS c(n)
    ) AS low
    WHERE high.n * 1000 + low.n <= TIMESTAMPDIFF(MONTH, (SELECT min_date FROM "date_range_lookback"), (SELECT max_date FROM "date_range_lookback"))
  ) AS nums
  WHERE (SELECT min_date FROM "date_range_lookback") <= (SELECT max_date FROM "date_range_lookback")
) AS spine
),
"pop_lookback" AS (
SELECT "date_spine_lookback".spine_date AS "Sales Month",
       CASE WHEN CAST(CASE WHEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) = 0 AND ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE) OR ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(38, 2))) >= 10000000000000000 THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 THEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) END AS "Total Sales"
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
  ) AS "__ob_pop_src"
  JOIN "date_spine_lookback"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine_lookback".spine_date
  GROUP BY 1
UNION ALL
SELECT (SELECT spine_date FROM "date_spine_lookback" WHERE 1 = 0) AS "Sales Month",
       CASE WHEN CAST(CASE WHEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) = 0 AND ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DOUBLE)) >= CAST('1E-2' AS DOUBLE) OR ABS(CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(38, 2))) >= 10000000000000000 THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 THEN CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) END AS "Total Sales"
  FROM (
    SELECT CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
  ) AS "__ob_pop_src"
  WHERE "__ob_pop_src"."__ob_bucket" IS NULL
  HAVING COUNT(*) > 0
),
"pop_compare" AS (
SELECT "pop_base"."Sales Month" AS "Sales Month",
       "pop_base"."Total Sales" AS "Total Sales",
       "pop_base"."Total Sales" - pop_prev."Total Sales" AS "Sales MoM Change"
  FROM (SELECT * FROM "pop_base" WHERE "Sales Month" IS NOT NULL) AS "pop_base"
  LEFT JOIN "date_spine_lookback" ON "pop_base"."Sales Month" = "date_spine_lookback".spine_date
  LEFT JOIN (SELECT * FROM "pop_lookback" WHERE "Sales Month" IS NOT NULL) AS pop_prev
    ON "date_spine_lookback".spine_date_prev = pop_prev."Sales Month"
UNION ALL
SELECT "pop_base"."Sales Month" AS "Sales Month",
       "pop_base"."Total Sales" AS "Total Sales",
       "pop_base"."Total Sales" - pop_prev."Total Sales" AS "Sales MoM Change"
  FROM (SELECT * FROM "pop_base" WHERE "Sales Month" IS NULL) AS "pop_base"
  LEFT JOIN (SELECT * FROM "date_spine_lookback" WHERE 1 = 0) AS "date_spine_lookback" ON 1 = 0
  LEFT JOIN (SELECT * FROM "pop_lookback" WHERE 1 = 0) AS pop_prev ON 1 = 0
)
SELECT "Sales Month" AS "Sales Month", "Total Sales" AS "Total Sales", CASE WHEN CAST(CASE WHEN CAST("Sales MoM Change" AS DECIMAL(18, 2)) = 0 AND ABS(CAST("Sales MoM Change" AS DOUBLE)) >= CAST('1E-2' AS DOUBLE) OR ABS(CAST("Sales MoM Change" AS DECIMAL(38, 2))) >= 10000000000000000 THEN 'OBSL: a value past DECIMAL(18, 2)' ELSE '0' END AS INT) = 0 THEN CAST("Sales MoM Change" AS DECIMAL(18, 2)) END AS "Sales MoM Change"
FROM "pop_compare" AS "pop_compare"
