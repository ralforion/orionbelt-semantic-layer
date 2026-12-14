WITH "date_range" AS (
SELECT MIN("__ob_pop_src"."__ob_bucket") AS min_date,
       MAX("__ob_pop_src"."__ob_bucket") AS max_date
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket"
      FROM "orionbelt_1"."sales" "Sales"
      WHERE (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2021-05-01') AND (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2021-03-01')
  ) "__ob_pop_src"
),
"date_spine" AS (
SELECT spine_date,
       CASE WHEN (TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + LEAST(EXTRACT(DAY FROM CAST(spine_date AS TIMESTAMP(9))) - 1, (30 - MOD(EXTRACT(DAY FROM TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + 30), 31))) + (spine_date - TRUNC(spine_date))) >= (SELECT min_date FROM "date_range")
            THEN (TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + LEAST(EXTRACT(DAY FROM CAST(spine_date AS TIMESTAMP(9))) - 1, (30 - MOD(EXTRACT(DAY FROM TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + 30), 31))) + (spine_date - TRUNC(spine_date))) END AS spine_date_prev
FROM (
  SELECT CAST((SELECT min_date FROM "date_range") + NUMTOYMINTERVAL((spine_block * 1000 + spine_place), 'MONTH') AS DATE) AS spine_date
  FROM (
    SELECT LEVEL - 1 AS spine_block
    FROM dual
    WHERE (SELECT min_date FROM "date_range") <= (SELECT max_date FROM "date_range")
    CONNECT BY LEVEL <= FLOOR(((EXTRACT(YEAR FROM (SELECT max_date FROM "date_range")) * 12 + EXTRACT(MONTH FROM (SELECT max_date FROM "date_range"))) - (EXTRACT(YEAR FROM (SELECT min_date FROM "date_range")) * 12 + EXTRACT(MONTH FROM (SELECT min_date FROM "date_range")))) / 1000) + 1
  ), (
    SELECT LEVEL - 1 AS spine_place
    FROM dual
    CONNECT BY LEVEL <= 1000
  )
  WHERE (spine_block * 1000 + spine_place) <= ((EXTRACT(YEAR FROM (SELECT max_date FROM "date_range")) * 12 + EXTRACT(MONTH FROM (SELECT max_date FROM "date_range"))) - (EXTRACT(YEAR FROM (SELECT min_date FROM "date_range")) * 12 + EXTRACT(MONTH FROM (SELECT min_date FROM "date_range"))))
) spine
),
"pop_base" AS (
SELECT "date_spine".spine_date AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" "Sales"
      WHERE (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2021-05-01') AND (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2021-03-01')
  ) "__ob_pop_src"
  JOIN "date_spine"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine".spine_date
  GROUP BY "date_spine".spine_date
UNION ALL
SELECT MAX((SELECT spine_date FROM "date_spine" WHERE 1 = 0)) AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" "Sales"
      WHERE (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) < DATE '2021-05-01') AND (CAST(TRUNC("Sales"."salesdate", 'MM') AS DATE) >= DATE '2021-03-01')
  ) "__ob_pop_src"
  WHERE "__ob_pop_src"."__ob_bucket" IS NULL
  HAVING COUNT(*) > 0
),
"date_range_lookback" AS (
SELECT MIN("__ob_pop_src"."__ob_bucket") AS min_date,
       MAX("__ob_pop_src"."__ob_bucket") AS max_date
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket"
      FROM "orionbelt_1"."sales" "Sales"
  ) "__ob_pop_src"
),
"date_spine_lookback" AS (
SELECT spine_date,
       CASE WHEN (TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + LEAST(EXTRACT(DAY FROM CAST(spine_date AS TIMESTAMP(9))) - 1, (30 - MOD(EXTRACT(DAY FROM TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + 30), 31))) + (spine_date - TRUNC(spine_date))) >= (SELECT min_date FROM "date_range_lookback")
            THEN (TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + LEAST(EXTRACT(DAY FROM CAST(spine_date AS TIMESTAMP(9))) - 1, (30 - MOD(EXTRACT(DAY FROM TRUNC(spine_date, 'MM') + NUMTOYMINTERVAL(-1, 'MONTH') + 30), 31))) + (spine_date - TRUNC(spine_date))) END AS spine_date_prev
FROM (
  SELECT CAST((SELECT min_date FROM "date_range_lookback") + NUMTOYMINTERVAL((spine_block * 1000 + spine_place), 'MONTH') AS DATE) AS spine_date
  FROM (
    SELECT LEVEL - 1 AS spine_block
    FROM dual
    WHERE (SELECT min_date FROM "date_range_lookback") <= (SELECT max_date FROM "date_range_lookback")
    CONNECT BY LEVEL <= FLOOR(((EXTRACT(YEAR FROM (SELECT max_date FROM "date_range_lookback")) * 12 + EXTRACT(MONTH FROM (SELECT max_date FROM "date_range_lookback"))) - (EXTRACT(YEAR FROM (SELECT min_date FROM "date_range_lookback")) * 12 + EXTRACT(MONTH FROM (SELECT min_date FROM "date_range_lookback")))) / 1000) + 1
  ), (
    SELECT LEVEL - 1 AS spine_place
    FROM dual
    CONNECT BY LEVEL <= 1000
  )
  WHERE (spine_block * 1000 + spine_place) <= ((EXTRACT(YEAR FROM (SELECT max_date FROM "date_range_lookback")) * 12 + EXTRACT(MONTH FROM (SELECT max_date FROM "date_range_lookback"))) - (EXTRACT(YEAR FROM (SELECT min_date FROM "date_range_lookback")) * 12 + EXTRACT(MONTH FROM (SELECT min_date FROM "date_range_lookback"))))
) spine
),
"pop_lookback" AS (
SELECT "date_spine_lookback".spine_date AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" "Sales"
  ) "__ob_pop_src"
  JOIN "date_spine_lookback"
    ON "__ob_pop_src"."__ob_bucket" = "date_spine_lookback".spine_date
  GROUP BY "date_spine_lookback".spine_date
UNION ALL
SELECT MAX((SELECT spine_date FROM "date_spine_lookback" WHERE 1 = 0)) AS "Sales Month",
       CAST(SUM("__ob_pop_src"."Sales__salesamount") AS DECIMAL(18, 2)) AS "Total Sales"
  FROM (
    SELECT TRUNC(TRUNC("Sales"."salesdate"), 'MM') AS "__ob_bucket",
           "Sales"."salesamount" AS "Sales__salesamount"
      FROM "orionbelt_1"."sales" "Sales"
  ) "__ob_pop_src"
  WHERE "__ob_pop_src"."__ob_bucket" IS NULL
  HAVING COUNT(*) > 0
),
"pop_compare" AS (
SELECT "pop_base"."Sales Month" AS "Sales Month",
       "pop_base"."Total Sales" AS "Total Sales",
       "pop_base"."Total Sales" - pop_prev."Total Sales" AS "Sales MoM Change"
  FROM (SELECT * FROM "pop_base" WHERE "Sales Month" IS NOT NULL) "pop_base"
  LEFT JOIN "date_spine_lookback" ON "pop_base"."Sales Month" = "date_spine_lookback".spine_date
  LEFT JOIN (SELECT * FROM "pop_lookback" WHERE "Sales Month" IS NOT NULL) pop_prev
    ON "date_spine_lookback".spine_date_prev = pop_prev."Sales Month"
UNION ALL
SELECT "pop_base"."Sales Month" AS "Sales Month",
       "pop_base"."Total Sales" AS "Total Sales",
       "pop_base"."Total Sales" - pop_prev."Total Sales" AS "Sales MoM Change"
  FROM (SELECT * FROM "pop_base" WHERE "Sales Month" IS NULL) "pop_base"
  LEFT JOIN (SELECT * FROM "date_spine_lookback" WHERE 1 = 0) "date_spine_lookback" ON 1 = 0
  LEFT JOIN (SELECT * FROM "pop_lookback" WHERE 1 = 0) pop_prev ON 1 = 0
)
SELECT "Sales Month" AS "Sales Month", "Total Sales" AS "Total Sales", CAST("Sales MoM Change" AS DECIMAL(18, 2)) AS "Sales MoM Change"
FROM "pop_compare" "pop_compare"
