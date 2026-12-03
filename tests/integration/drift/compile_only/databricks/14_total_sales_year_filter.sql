SELECT CAST(SUM(`Sales`.`salesamount`) AS DECIMAL(18, 2)) AS `Total Sales`
FROM `orionbelt_1`.`sales` AS `Sales`
WHERE CAST(CAST(DATE_TRUNC('year', `Sales`.`salesdate`) AS TIMESTAMP_NTZ) AS DATE) = '2025-01-01'
