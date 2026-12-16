-- oracle · string functions

-- substring(x, start, len?)
--   substring('abcdef', 2, 3) = 'bcd'
SUBSTR('abcdef', 2, 3);
--   substring('abcdef', 2) = 'bcdef'
SUBSTR('abcdef', 2);
--   substring('abcdef', -2) = 'ef'
SUBSTR('abcdef', CASE WHEN LENGTH('abcdef') - 1 < 1 THEN 1 ELSE LENGTH('abcdef') - 1 END);
--   substring('abcdef', -3, 2) = 'de'
SUBSTR('abcdef', CASE WHEN LENGTH('abcdef') - 2 < 1 THEN 1 ELSE LENGTH('abcdef') - 2 END, CASE WHEN LENGTH('abcdef') - 2 >= 1 THEN 2 WHEN LENGTH('abcdef') - 2 + 2 - 1 > 0 THEN LENGTH('abcdef') - 2 + 2 - 1 WHEN LENGTH('abcdef') - 2 + 2 - 1 <= 0 THEN 0 END);
--   substring('abcdef', -7, 2) = 'a'
SUBSTR('abcdef', CASE WHEN LENGTH('abcdef') - 6 < 1 THEN 1 ELSE LENGTH('abcdef') - 6 END, CASE WHEN LENGTH('abcdef') - 6 >= 1 THEN 2 WHEN LENGTH('abcdef') - 6 + 2 - 1 > 0 THEN LENGTH('abcdef') - 6 + 2 - 1 WHEN LENGTH('abcdef') - 6 + 2 - 1 <= 0 THEN 0 END);
--   substring('abcdef', -10) = 'abcdef'
SUBSTR('abcdef', CASE WHEN LENGTH('abcdef') - 9 < 1 THEN 1 ELSE LENGTH('abcdef') - 9 END);

-- concat(a, b, ...)
--   concat('a', 'b', 'c') = 'abc'
CASE WHEN 'a' IS NULL OR 'b' IS NULL OR 'c' IS NULL THEN NULL ELSE ('a' || 'b' || 'c') END;
--   concat('a', NULL, 'c') = None
CASE WHEN 'a' IS NULL OR NULL IS NULL OR 'c' IS NULL THEN NULL ELSE ('a' || NULL || 'c') END;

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
LENGTH('äbcd');

-- replace(x, from, to)
--   replace('abcab', 'ab', 'X') = 'XcX'
REPLACE('abcab', 'ab', 'X');

-- position(needle, haystack)
--   position('cd', 'abcd') = 3
INSTR('abcd', 'cd');
--   position('zz', 'abcd') = 0
INSTR('abcd', 'zz');

-- split_part(x, delim, n)
--   split_part('a,b,c', ',', 2) = 'b'
REGEXP_SUBSTR('a,b,c', '(.*?)(' || REGEXP_REPLACE(',', '([][\.^$*+?(){}|/-])', '\\\1') || '|$)', 1, 2, 'n', 1);
--   split_part('a,b,c', ',', 9) = ''
REGEXP_SUBSTR('a,b,c', '(.*?)(' || REGEXP_REPLACE(',', '([][\.^$*+?(){}|/-])', '\\\1') || '|$)', 1, 9, 'n', 1);

-- lpad(x, len, fill)
--   lpad('7', 3, '0') = '007'
LPAD('7', 3, '0');

-- rpad(x, len, fill)
--   rpad('7', 3, '0') = '700'
RPAD('7', 3, '0');

-- starts_with(x, prefix)
--   starts_with('abcd', 'ab') = True
(SUBSTR('abcd', 1, LENGTH('ab')) = 'ab');
--   starts_with('abcd', 'bc') = False
(SUBSTR('abcd', 1, LENGTH('bc')) = 'bc');

-- ends_with(x, suffix)
--   ends_with('abcd', 'cd') = True
(SUBSTR('abcd', GREATEST(LENGTH('abcd') - LENGTH('cd') + 1, 1)) = 'cd');
--   ends_with('abcd', 'bc') = False
(SUBSTR('abcd', GREATEST(LENGTH('abcd') - LENGTH('bc') + 1, 1)) = 'bc');
