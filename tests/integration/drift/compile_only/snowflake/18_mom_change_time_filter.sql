WITH "date_range" AS (
SELECT MIN("__ob_pop_src"."__ob_bucket") AS min_date,
       MAX("__ob_pop_src"."__ob_bucket") AS max_date
  FROM (
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket"
      FROM "orionbelt_1"."sales" AS "Sales"
      WHERE (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) < '2021-05-01') AND (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) >= '2021-03-01')
  ) AS "__ob_pop_src"
),
"date_spine" AS (
SELECT DATEADD('month', n, (SELECT min_date FROM "date_range"))::date AS spine_date,
       CASE WHEN DATEADD('month', -1, DATEADD('month', n, (SELECT min_date FROM "date_range"))::date)::date >= (SELECT min_date FROM "date_range")
            THEN DATEADD('month', -1, DATEADD('month', n, (SELECT min_date FROM "date_range"))::date)::date END AS spine_date_prev
FROM (
  SELECT high.n * 1000 + low.n AS n
  FROM (
    SELECT n
    FROM (
      SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
      FROM TABLE(GENERATOR(ROWCOUNT => 10000))
    ) AS thousands
    WHERE n * 1000 <= DATEDIFF('month', (SELECT min_date FROM "date_range"), (SELECT max_date FROM "date_range"))
  ) AS high
  CROSS JOIN (
    SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
    FROM TABLE(GENERATOR(ROWCOUNT => 1000))
  ) AS low
  WHERE high.n * 1000 + low.n <= DATEDIFF('month', (SELECT min_date FROM "date_range"), (SELECT max_date FROM "date_range"))
) AS nums
WHERE (SELECT min_date FROM "date_range") <= (SELECT max_date FROM "date_range")
),
"pop_base" AS (
SELECT "date_spine".spine_date AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS NUMBER(18, 2)) AS "Total Sales"
  FROM (
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
      WHERE (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) < '2021-05-01') AND (CAST(DATE_TRUNC('month', "Sales"."salesdate") AS DATE) >= '2021-03-01')
  ) AS "__ob_pop_src"
  JOIN "date_spine"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine".spine_date
  GROUP BY 1
UNION ALL
SELECT (SELECT spine_date FROM "date_spine" WHERE 1 = 0) AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS NUMBER(18, 2)) AS "Total Sales"
  FROM (
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket",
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
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket"
      FROM "orionbelt_1"."sales" AS "Sales"
  ) AS "__ob_pop_src"
),
"date_spine_lookback" AS (
SELECT DATEADD('month', n, (SELECT min_date FROM "date_range_lookback"))::date AS spine_date,
       CASE WHEN DATEADD('month', -1, DATEADD('month', n, (SELECT min_date FROM "date_range_lookback"))::date)::date >= (SELECT min_date FROM "date_range_lookback")
            THEN DATEADD('month', -1, DATEADD('month', n, (SELECT min_date FROM "date_range_lookback"))::date)::date END AS spine_date_prev
FROM (
  SELECT high.n * 1000 + low.n AS n
  FROM (
    SELECT n
    FROM (
      SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
      FROM TABLE(GENERATOR(ROWCOUNT => 10000))
    ) AS thousands
    WHERE n * 1000 <= DATEDIFF('month', (SELECT min_date FROM "date_range_lookback"), (SELECT max_date FROM "date_range_lookback"))
  ) AS high
  CROSS JOIN (
    SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n
    FROM TABLE(GENERATOR(ROWCOUNT => 1000))
  ) AS low
  WHERE high.n * 1000 + low.n <= DATEDIFF('month', (SELECT min_date FROM "date_range_lookback"), (SELECT max_date FROM "date_range_lookback"))
) AS nums
WHERE (SELECT min_date FROM "date_range_lookback") <= (SELECT max_date FROM "date_range_lookback")
),
"pop_lookback" AS (
SELECT "date_spine_lookback".spine_date AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS NUMBER(18, 2)) AS "Total Sales"
  FROM (
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" AS "Sales"
  ) AS "__ob_pop_src"
  JOIN "date_spine_lookback"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine_lookback".spine_date
  GROUP BY 1
UNION ALL
SELECT (SELECT spine_date FROM "date_spine_lookback" WHERE 1 = 0) AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS NUMBER(18, 2)) AS "Total Sales"
  FROM (
    SELECT DATE_TRUNC('month', CAST("Sales"."salesdate" AS DATE)) AS "__ob_bucket",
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
SELECT "Sales Month" AS "Sales Month", "Total Sales" AS "Total Sales", CAST("Sales MoM Change" AS NUMBER(18, 2)) AS "Sales MoM Change"
FROM "pop_compare" AS "pop_compare"
