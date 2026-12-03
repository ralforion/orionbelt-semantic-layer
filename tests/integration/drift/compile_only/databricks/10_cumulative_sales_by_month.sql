WITH `cumulative_base` AS (
SELECT CAST(CAST(DATE_TRUNC('month', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) AS `Sales Month`, CAST(SUM(`Sales`.`salesamount`) AS DECIMAL(18, 2)) AS `Total Sales`
FROM `orionbelt_1`.`sales` AS `Sales`
GROUP BY ALL
)
SELECT `Sales Month` AS `Sales Month`, CAST(SUM(`Total Sales`) OVER (ORDER BY `Sales Month` ASC NULLS LAST ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS DECIMAL(18, 2)) AS `Cumulative Sales`
FROM `cumulative_base` AS `cumulative_base`
