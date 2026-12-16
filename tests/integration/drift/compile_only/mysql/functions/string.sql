-- mysql · string functions

-- substring(x, start, len?)
--   substring('abcdef', 2, 3) = 'bcd'
SUBSTRING('abcdef', 2, 3);
--   substring('abcdef', 2) = 'bcdef'
SUBSTRING('abcdef', 2);
--   substring('abcdef', -2) = 'ef'
SUBSTRING('abcdef', CASE WHEN CHAR_LENGTH('abcdef') - 1 < 1 THEN 1 ELSE CHAR_LENGTH('abcdef') - 1 END);
--   substring('abcdef', -3, 2) = 'de'
SUBSTRING('abcdef', CASE WHEN CHAR_LENGTH('abcdef') - 2 < 1 THEN 1 ELSE CHAR_LENGTH('abcdef') - 2 END, CASE WHEN CHAR_LENGTH('abcdef') - 2 >= 1 THEN 2 WHEN CHAR_LENGTH('abcdef') - 2 + 2 - 1 > 0 THEN CHAR_LENGTH('abcdef') - 2 + 2 - 1 WHEN CHAR_LENGTH('abcdef') - 2 + 2 - 1 <= 0 THEN 0 END);
--   substring('abcdef', -7, 2) = 'a'
SUBSTRING('abcdef', CASE WHEN CHAR_LENGTH('abcdef') - 6 < 1 THEN 1 ELSE CHAR_LENGTH('abcdef') - 6 END, CASE WHEN CHAR_LENGTH('abcdef') - 6 >= 1 THEN 2 WHEN CHAR_LENGTH('abcdef') - 6 + 2 - 1 > 0 THEN CHAR_LENGTH('abcdef') - 6 + 2 - 1 WHEN CHAR_LENGTH('abcdef') - 6 + 2 - 1 <= 0 THEN 0 END);
--   substring('abcdef', -10) = 'abcdef'
SUBSTRING('abcdef', CASE WHEN CHAR_LENGTH('abcdef') - 9 < 1 THEN 1 ELSE CHAR_LENGTH('abcdef') - 9 END);

-- concat(a, b, ...)
--   concat('a', 'b', 'c') = 'abc'
CONCAT('a', 'b', 'c');
--   concat('a', NULL, 'c') = None
CONCAT('a', NULL, 'c');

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
CHAR_LENGTH('äbcd');

-- replace(x, from, to)
--   replace('abcab', 'ab', 'X') = 'XcX'
REPLACE('abcab', 'ab', 'X');

-- position(needle, haystack)
--   position('cd', 'abcd') = 3
(CASE WHEN 'abcd' IS NULL THEN NULL WHEN CHAR_LENGTH('cd') = 0 THEN 1 WHEN CHAR_LENGTH(SUBSTRING_INDEX('abcd', 'cd', 1)) = CHAR_LENGTH('abcd') THEN 0 ELSE CHAR_LENGTH(SUBSTRING_INDEX('abcd', 'cd', 1)) + 1 END);
--   position('zz', 'abcd') = 0
(CASE WHEN 'abcd' IS NULL THEN NULL WHEN CHAR_LENGTH('zz') = 0 THEN 1 WHEN CHAR_LENGTH(SUBSTRING_INDEX('abcd', 'zz', 1)) = CHAR_LENGTH('abcd') THEN 0 ELSE CHAR_LENGTH(SUBSTRING_INDEX('abcd', 'zz', 1)) + 1 END);

-- split_part(x, delim, n)
--   split_part('a,b,c', ',', 2) = 'b'
CASE WHEN 2 > (CHAR_LENGTH('a,b,c') - CHAR_LENGTH(REPLACE('a,b,c', ',', ''))) / CHAR_LENGTH(',') + 1 THEN '' ELSE SUBSTRING_INDEX(SUBSTRING_INDEX('a,b,c', ',', 2), ',', -1) END;
--   split_part('a,b,c', ',', 9) = ''
CASE WHEN 9 > (CHAR_LENGTH('a,b,c') - CHAR_LENGTH(REPLACE('a,b,c', ',', ''))) / CHAR_LENGTH(',') + 1 THEN '' ELSE SUBSTRING_INDEX(SUBSTRING_INDEX('a,b,c', ',', 9), ',', -1) END;

-- lpad(x, len, fill)
--   lpad('7', 3, '0') = '007'
LPAD('7', 3, '0');

-- rpad(x, len, fill)
--   rpad('7', 3, '0') = '700'
RPAD('7', 3, '0');

-- starts_with(x, prefix)
--   starts_with('abcd', 'ab') = True
(LEFT('abcd', CHAR_LENGTH('ab')) = CONVERT('ab' USING utf8mb4) COLLATE utf8mb4_0900_bin);
--   starts_with('abcd', 'bc') = False
(LEFT('abcd', CHAR_LENGTH('bc')) = CONVERT('bc' USING utf8mb4) COLLATE utf8mb4_0900_bin);

-- ends_with(x, suffix)
--   ends_with('abcd', 'cd') = True
(RIGHT('abcd', CHAR_LENGTH('cd')) = CONVERT('cd' USING utf8mb4) COLLATE utf8mb4_0900_bin);
--   ends_with('abcd', 'bc') = False
(RIGHT('abcd', CHAR_LENGTH('bc')) = CONVERT('bc' USING utf8mb4) COLLATE utf8mb4_0900_bin);
