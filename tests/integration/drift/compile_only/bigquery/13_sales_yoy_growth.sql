WITH `date_range` AS (
SELECT MIN(`__ob_pop_src`.`__ob_bucket`) AS min_date,
       MAX(`__ob_pop_src`.`__ob_bucket`) AS max_date
  FROM (
    SELECT CAST(DATE_TRUNC(CAST(`Sales`.`salesdate` AS DATE), MONTH) AS DATE) AS `__ob_bucket`
      FROM `orionbelt_1`.`sales` AS `Sales`
  ) AS `__ob_pop_src`
),
`date_spine` AS (
SELECT d AS spine_date,
       CASE WHEN DATE_ADD(d, INTERVAL -1 YEAR) >= (SELECT min_date FROM `date_range`)
            THEN DATE_ADD(d, INTERVAL -1 YEAR) END AS spine_date_prev
FROM (
  SELECT DATE_ADD(first_date, INTERVAL n MONTH) AS d
  FROM (SELECT (SELECT min_date FROM `date_range`) AS first_date, (SELECT max_date FROM `date_range`) AS last_date) AS bounds
  CROSS JOIN UNNEST(GENERATE_ARRAY(0, DIV(DATE_DIFF(last_date, first_date, MONTH), 1000))) AS thousand
  CROSS JOIN UNNEST(GENERATE_ARRAY(
    thousand * 1000, LEAST(thousand * 1000 + 999, DATE_DIFF(last_date, first_date, MONTH)))) AS n
  WHERE first_date <= last_date
) AS spine
),
`pop_base` AS (
SELECT `date_spine`.spine_date AS `Sales Month`,
       ROUND(CAST(SUM(`__ob_pop_src`.`Sales__salesamount`) AS NUMERIC), 2) AS `Total Sales`
  FROM (
    SELECT CAST(DATE_TRUNC(CAST(`Sales`.`salesdate` AS DATE), MONTH) AS DATE) AS `__ob_bucket`,
           `Sales`.`salesamount` AS `Sales__salesamount`
      FROM `orionbelt_1`.`sales` AS `Sales`
  ) AS `__ob_pop_src`
  JOIN `date_spine`
    ON `__ob_pop_src`.`__ob_bucket` = `date_spine`.spine_date
  GROUP BY 1
UNION ALL
SELECT (SELECT spine_date FROM `date_spine` WHERE 1 = 0) AS `Sales Month`,
       ROUND(CAST(SUM(`__ob_pop_src`.`Sales__salesamount`) AS NUMERIC), 2) AS `Total Sales`
  FROM (
    SELECT CAST(DATE_TRUNC(CAST(`Sales`.`salesdate` AS DATE), MONTH) AS DATE) AS `__ob_bucket`,
           `Sales`.`salesamount` AS `Sales__salesamount`
      FROM `orionbelt_1`.`sales` AS `Sales`
  ) AS `__ob_pop_src`
  WHERE `__ob_pop_src`.`__ob_bucket` IS NULL
  HAVING COUNT(*) > 0
),
`pop_compare` AS (
SELECT `pop_base`.`Sales Month` AS `Sales Month`,
       `pop_base`.`Total Sales` / NULLIF(pop_prev.`Total Sales`, 0) - 1 AS `Sales YoY Growth`
  FROM (SELECT * FROM `pop_base` WHERE `Sales Month` IS NOT NULL) AS `pop_base`
  LEFT JOIN `date_spine` ON `pop_base`.`Sales Month` = `date_spine`.spine_date
  LEFT JOIN (SELECT * FROM `pop_base` WHERE `Sales Month` IS NOT NULL) AS pop_prev
    ON `date_spine`.spine_date_prev = pop_prev.`Sales Month`
UNION ALL
SELECT `pop_base`.`Sales Month` AS `Sales Month`,
       `pop_base`.`Total Sales` / NULLIF(pop_prev.`Total Sales`, 0) - 1 AS `Sales YoY Growth`
  FROM (SELECT * FROM `pop_base` WHERE `Sales Month` IS NULL) AS `pop_base`
  LEFT JOIN (SELECT * FROM `date_spine` WHERE 1 = 0) AS `date_spine` ON 1 = 0
  LEFT JOIN (SELECT * FROM `pop_base` WHERE 1 = 0) AS pop_prev ON 1 = 0
)
SELECT `Sales Month` AS `Sales Month`, ROUND(CAST(`Sales YoY Growth` AS NUMERIC), 4) AS `Sales YoY Growth`
FROM `pop_compare` AS `pop_compare`
