-- mssql · string functions

-- substring(x, start, len?)
--   substring('abcdef', 2, 3) = 'bcd'
SUBSTRING('abcdef', 2, 3);
--   substring('abcdef', 2) = 'bcdef'
SUBSTRING('abcdef', 2, 2147483647);
--   substring('abcdef', -2) = 'ef'
RIGHT('abcdef', 2);
--   substring('abcdef', -3, 2) = 'de'
LEFT(RIGHT('abcdef', 3), 2);
--   substring('abcdef', -7, 2) = 'ab'
LEFT(RIGHT('abcdef', 7), 2);
--   substring('abcdef', -10) = 'abcdef'
RIGHT('abcdef', 10);

-- concat(a, b, ...)
--   concat('a', 'b', 'c') = 'abc'
CASE WHEN 'a' IS NULL OR 'b' IS NULL OR 'c' IS NULL THEN NULL ELSE CONCAT(CAST('a' AS NVARCHAR(MAX)), 'b', 'c') END;
--   concat('a', NULL, 'c') = None
CASE WHEN 'a' IS NULL OR NULL IS NULL OR 'c' IS NULL THEN NULL ELSE CONCAT(CAST('a' AS NVARCHAR(MAX)), NULL, 'c') END;

-- upper(x)
--   upper('aBc') = 'ABC'
UPPER('aBc');

-- lower(x)
--   lower('AbC') = 'abc'
LOWER('AbC');

-- trim(x)
--   trim('  ab  ') = 'ab'
TRIM('  ab  ');

-- ltrim(x)
--   ltrim('  ab') = 'ab'
LTRIM('  ab');

-- rtrim(x)
--   rtrim('ab  ') = 'ab'
RTRIM('ab  ');

-- length(x)
--   length('äbcd') = 4
(LEN(CAST(N'äbcd' AS NVARCHAR(MAX)) + 'x') - 1);

-- replace(x, from, to)
--   replace('abcab', 'ab', 'X') = 'XcX'
(REPLACE(CAST('abcab' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2, 'ab', 'X') COLLATE DATABASE_DEFAULT);

-- position(needle, haystack)
--   position('cd', 'abcd') = 3
CHARINDEX(N'cd' COLLATE Latin1_General_100_BIN2, 'abcd');
--   position('zz', 'abcd') = 0
CHARINDEX(N'zz' COLLATE Latin1_General_100_BIN2, 'abcd');

-- split_part(x, delim, n)
--   split_part('a,b,c', ',', 2) = 'b'
(SUBSTRING(CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2, CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 2), 1) + 1, GREATEST(LEAST(CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 2), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 2), 1) + 1), LEN(CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'x')) - (CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 2), 1) + 1), 0)) COLLATE DATABASE_DEFAULT);
--   split_part('a,b,c', ',', 9) = ''
(SUBSTRING(CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2, CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1, GREATEST(LEAST(CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1), LEN(CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'x')) - (CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), CHARINDEX(N',' COLLATE Latin1_General_100_BIN2, CAST('a,b,c' AS NVARCHAR(MAX)) COLLATE Latin1_General_100_BIN2 + N'!' + REPLICATE(CAST(N',' AS NVARCHAR(MAX)), 9), 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1) + 1), 0)) COLLATE DATABASE_DEFAULT);

-- lpad(x, len, fill)
--   lpad('7', 3, '0') = '007'
CASE WHEN (LEN(CAST('7' AS NVARCHAR(MAX)) + 'x') - 1) >= 3 THEN LEFT(CAST('7' AS NVARCHAR(MAX)), 3) ELSE LEFT(REPLICATE(CAST('0' AS NVARCHAR(MAX)), 3), 3 - (LEN(CAST('7' AS NVARCHAR(MAX)) + 'x') - 1)) + CAST('7' AS NVARCHAR(MAX)) END;

-- rpad(x, len, fill)
--   rpad('7', 3, '0') = '700'
CASE WHEN (LEN(CAST('7' AS NVARCHAR(MAX)) + 'x') - 1) >= 3 THEN LEFT(CAST('7' AS NVARCHAR(MAX)), 3) ELSE CAST('7' AS NVARCHAR(MAX)) + LEFT(REPLICATE(CAST('0' AS NVARCHAR(MAX)), 3), 3 - (LEN(CAST('7' AS NVARCHAR(MAX)) + 'x') - 1)) END;

-- starts_with(x, prefix)
--   starts_with('abcd', 'ab') = True
CASE WHEN (CHARINDEX(N'ab' COLLATE Latin1_General_100_BIN2, 'abcd') = 1) THEN 1 WHEN NOT (CHARINDEX(N'ab' COLLATE Latin1_General_100_BIN2, 'abcd') = 1) THEN 0 END;
--   starts_with('abcd', 'bc') = False
CASE WHEN (CHARINDEX(N'bc' COLLATE Latin1_General_100_BIN2, 'abcd') = 1) THEN 1 WHEN NOT (CHARINDEX(N'bc' COLLATE Latin1_General_100_BIN2, 'abcd') = 1) THEN 0 END;

-- ends_with(x, suffix)
--   ends_with('abcd', 'cd') = True
CASE WHEN (CHARINDEX(REVERSE(N'cd' COLLATE Latin1_General_100_BIN2), REVERSE('abcd')) = 1) THEN 1 WHEN NOT (CHARINDEX(REVERSE(N'cd' COLLATE Latin1_General_100_BIN2), REVERSE('abcd')) = 1) THEN 0 END;
--   ends_with('abcd', 'bc') = False
CASE WHEN (CHARINDEX(REVERSE(N'bc' COLLATE Latin1_General_100_BIN2), REVERSE('abcd')) = 1) THEN 1 WHEN NOT (CHARINDEX(REVERSE(N'bc' COLLATE Latin1_General_100_BIN2), REVERSE('abcd')) = 1) THEN 0 END;
