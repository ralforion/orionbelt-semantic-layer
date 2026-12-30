-- mssql · numeric functions

-- abs(x)
--   abs(-3) = 3
ABS(-3);

-- sign(x)
--   sign(-3) = -1
SIGN(-3);

-- floor(x)
--   floor(-1.2) = -2
FLOOR(-1.2);

-- ceil(x)
--   ceil(1.2) = 2
CEILING(1.2);

-- sqrt(x)
--   sqrt(4) = 2
SQRT(4);

-- ln(x)
--   ln(1) = 0
LOG(1);

-- exp(x)
--   exp(0) = 1
EXP(0);

-- power(base, exponent)
--   power(2, 10) = 1024
POWER(CAST(2 AS FLOAT), 10);

-- to_number(x)
--   to_number('4.6') = 4.6
CASE WHEN TRIM(CAST('4.6' AS NVARCHAR(MAX))) LIKE N'%[0-9]%' COLLATE Latin1_General_100_BIN2 AND TRIM(CAST('4.6' AS NVARCHAR(MAX))) NOT LIKE N'%[^0-9eE.+-]%' COLLATE Latin1_General_100_BIN2 THEN TRY_CAST(TRIM(CAST('4.6' AS NVARCHAR(MAX))) AS FLOAT) END;
--   to_number('abc') = None
CASE WHEN TRIM(CAST('abc' AS NVARCHAR(MAX))) LIKE N'%[0-9]%' COLLATE Latin1_General_100_BIN2 AND TRIM(CAST('abc' AS NVARCHAR(MAX))) NOT LIKE N'%[^0-9eE.+-]%' COLLATE Latin1_General_100_BIN2 THEN TRY_CAST(TRIM(CAST('abc' AS NVARCHAR(MAX))) AS FLOAT) END;

-- cast(x, 'type')
--   cast('4.60', 'double') = 4.6
CAST('4.60' AS FLOAT);
--   cast(2.555, 'decimal(18, 2)') = 2.56
CAST(2.555 AS DECIMAL(18, 2));

-- round(x, n?)
--   round(2.5) = 3
ROUND(2.5 + 0.0, 0);
--   round(-2.5) = -3
ROUND(-2.5 + 0.0, 0);
--   round(0.5) = 1
ROUND(0.5 + 0.0, 0);
--   round(2.345, 2) = 2.35
ROUND(2.345 + 0.0, 2);

-- trunc(x, n?)
--   trunc(1.9) = 1
ROUND(1.9, 0, 1);
--   trunc(-1.9) = -1
ROUND(-1.9, 0, 1);
--   trunc(2.345, 2) = 2.34
ROUND(2.345, 2, 1);

-- mod(a, b)
--   mod(7, 3) = 1
(7 % 3);
--   mod(-7, 3) = -1
(-7 % 3);

-- div(a, b)
--   div(7, 2) = 3
ROUND((7 / NULLIF(2, 0)), 0, 1);
--   div(-7, 2) = -3
ROUND((-7 / NULLIF(2, 0)), 0, 1);
--   div(7, 0) = None
ROUND((7 / NULLIF(0, 0)), 0, 1);

-- log(base, x)
--   log(10, 100) = 2
(CASE WHEN 10 <= 0 OR 10 = 1 OR 100 <= 0 THEN NULL ELSE LOG(100, 10) END);
--   log(2, 8) = 3
(CASE WHEN 2 <= 0 OR 2 = 1 OR 8 <= 0 THEN NULL ELSE LOG(8, 2) END);
--   log(1, 8) = None
(CASE WHEN 1 <= 0 OR 1 = 1 OR 8 <= 0 THEN NULL ELSE LOG(8, 1) END);
--   log(0, 8) = None
(CASE WHEN 0 <= 0 OR 0 = 1 OR 8 <= 0 THEN NULL ELSE LOG(8, 0) END);
--   log(2, 0) = None
(CASE WHEN 2 <= 0 OR 2 = 1 OR 0 <= 0 THEN NULL ELSE LOG(0, 2) END);
--   log(2, -8) = None
(CASE WHEN 2 <= 0 OR 2 = 1 OR -8 <= 0 THEN NULL ELSE LOG(-8, 2) END);
