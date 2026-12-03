WITH `cumulative_base` AS (
SELECT CAST(CAST(DATE_TRUNC('day', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) AS `Sales Date`, CAST(SUM(`Sales`.`salesamount`) AS DECIMAL(18, 2)) AS `Total Sales`
FROM `orionbelt_1`.`sales` AS `Sales`
WHERE CAST(CAST(DATE_TRUNC('day', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) >= '2021-02-01' AND CAST(CAST(DATE_TRUNC('day', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) < '2021-03-01'
GROUP BY ALL
),
`cumulative_lookback` AS (
SELECT CAST(CAST(DATE_TRUNC('day', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) AS `Sales Date`, CAST(SUM(`Sales`.`salesamount`) AS DECIMAL(18, 2)) AS `Total Sales`
FROM `orionbelt_1`.`sales` AS `Sales`
GROUP BY ALL
),
`cumulative_rolling` AS (
SELECT `cumulative_current`.`Sales Date` AS `Sales Date`, AVG(`cumulative_prior`.`Total Sales`) AS `Rolling 30 Day Sales`, MAX(`cumulative_prior`.`Total Sales`) AS `Peak Daily Sales 30D`
FROM `cumulative_lookback` AS `cumulative_current`
INNER JOIN `cumulative_lookback` AS `cumulative_prior` ON date_diff(DAY, CAST(DATE_TRUNC('day', `cumulative_prior`.`Sales Date`) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', `cumulative_current`.`Sales Date`) AS TIMESTAMP_NTZ)) >= 0 AND date_diff(DAY, CAST(DATE_TRUNC('day', `cumulative_prior`.`Sales Date`) AS TIMESTAMP_NTZ), CAST(DATE_TRUNC('day', `cumulative_current`.`Sales Date`) AS TIMESTAMP_NTZ)) <= 29 OR `cumulative_current`.`Sales Date` IS NULL AND `cumulative_prior`.`Sales Date` IS NULL
GROUP BY ALL
),
`cumulative_joined` AS (
SELECT `cumulative_base`.`Sales Date` AS `Sales Date`, `cumulative_base`.`Total Sales` AS `Total Sales`, `cumulative_rolling`.`Rolling 30 Day Sales` AS `Rolling 30 Day Sales`, `cumulative_rolling`.`Peak Daily Sales 30D` AS `Peak Daily Sales 30D`
FROM `cumulative_base` AS `cumulative_base`
LEFT JOIN `cumulative_rolling` AS `cumulative_rolling` ON `cumulative_base`.`Sales Date` = `cumulative_rolling`.`Sales Date` OR `cumulative_base`.`Sales Date` IS NULL AND `cumulative_rolling`.`Sales Date` IS NULL
)
SELECT `Sales Date` AS `Sales Date`, `Total Sales` AS `Total Sales`, CAST(`Rolling 30 Day Sales` AS DECIMAL(18, 0)) AS `Rolling 30 Day Sales`, CAST(`Peak Daily Sales 30D` AS DECIMAL(18, 2)) AS `Peak Daily Sales 30D`
FROM `cumulative_joined` AS `cumulative_joined`
