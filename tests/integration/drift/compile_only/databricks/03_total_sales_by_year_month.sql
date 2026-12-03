SELECT CAST(CAST(DATE_TRUNC('year', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) AS `Sales Year`, CAST(CAST(DATE_TRUNC('month', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) AS `Sales Month`, CAST(SUM(`Sales`.`salesamount`) AS DECIMAL(18, 2)) AS `Total Sales`
FROM `orionbelt_1`.`sales` AS `Sales`
GROUP BY ALL
