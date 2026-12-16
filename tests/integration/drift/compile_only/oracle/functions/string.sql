-- oracle · string functions

-- substring(x, start, len?)
--   substring('abcdef', 2, 3) = 'bcd'
SUBSTR('abcdef', 2, 3);
--   substring('abcdef', 2) = 'bcdef'
SUBSTR('abcdef', 2);
--   substring('abcdef', -2) = 'ef'
SUBSTR('abcdef', GREATEST(-2, -LENGTH('abcdef')));
--   substring('abcdef', -3, 2) = 'de'
SUBSTR('abcdef', GREATEST(-3, -LENGTH('abcdef')), (2) + LEAST((-3) + LENGTH('abcdef'), 0));
--   substring('abcdef', -7, 2) = 'a'
SUBSTR('abcdef', GREATEST(-7, -LENGTH('abcdef')), (2) + LEAST((-7) + LENGTH('abcdef'), 0));
--   substring('abcdef', -10) = 'abcdef'
SUBSTR('abcdef', GREATEST(-10, -LENGTH('abcdef')));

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
