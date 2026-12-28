# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Placeholder scanning for computed-column and measure expressions.

A computed column's ``expression`` refers to sibling columns of the same data
object with single-brace ``{Column}`` placeholders, and to a column of another
data object with the qualified ``{[Data Object].[Column]}`` form measure
expressions use. Three call sites need to agree on exactly which braces count
as a placeholder:

* ``parser/validator.py`` reports a placeholder that names no sibling column.
* ``compiler/resolution.py`` rewrites placeholders to the qualified
  ``{[Object].[Column]}`` form before tokenizing.
* ``compiler/expr_parser.py`` does the same when inlining a nested computed
  column.

They used to carry three private copies of the pattern, kept in sync by
comment. The rule now lives here once, so the validator cannot accept a
placeholder the compiler would resolve differently.

``models`` is the shared layer: ``parser`` must not import from ``compiler``,
and both already depend on ``models``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field


class ReferencePattern:
    """A reference regex whose scans take time proportional to the text.

    A plain regex reads from each opening to where the name ends. Where the
    reference then fails, every further opening inside that stretch is read to
    the same end and fails the same way, so repeated unclosed openings take
    quadratic time. *failed* matches that stretch, and the scan steps over it.
    It finds exactly what *pattern* alone finds.
    """

    def __init__(self, pattern: str, failed: str) -> None:
        self._pattern = re.compile(pattern)
        # The last group is set only where *pattern* did not match.
        self._scan = re.compile(f"{pattern}|({failed})")

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        return (m for m in self._scan.finditer(text) if m[m.re.groups] is None)

    def sub(self, repl: Callable[[re.Match[str]], str], text: str) -> str:
        return self._scan.sub(lambda m: repl(m) if m[m.re.groups] is None else m[0], text)

    def match(self, text: str, pos: int = 0) -> re.Match[str] | None:
        return self._pattern.match(text, pos)

    def fullmatch(self, text: str) -> re.Match[str] | None:
        return self._pattern.fullmatch(text)


COMPUTED_PLACEHOLDER = ReferencePattern(r"\{(\w[^}]*)\}", failed=r"\{\w[^}]*+")
"""``{ColumnName}`` placeholder inside a computed-column expression body.

Requires a word character after the brace, so the qualified
:data:`QUALIFIED_COLUMN_REF` form passes through untouched.
"""

QUALIFIED_COLUMN_REF = ReferencePattern(r"\{\[([^\]]+)\]\.\[([^\]]+)\]\}", failed=r"\{\[[^\]]*+")
"""``{[Data Object].[Column]}`` — a column named together with its object."""

_MEASURE_REF = ReferencePattern(r"\{\[([^\]]+)\]\}", failed=r"\{\[[^\]]*+")
"""``{[Measure]}`` - a measure or metric named in a metric formula."""


def find_measure_refs(formula: str) -> list[str]:
    """The measures and metrics *formula* names, in order of appearance."""
    return [match[1] for match in _MEASURE_REF.finditer(formula)]


SQL_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
"""A single-quoted SQL string literal, ``''`` being the escaped quote."""

_REGEX_QUANTIFIER = re.compile(r"^\d+(?:,\d*)?$")
"""``{4}``, ``{2,}``, ``{2,4}`` - a regex quantifier, never a column name."""


def _segments(expression: str) -> Iterator[tuple[str, bool]]:
    """Split *expression* into ``(text, is_string_literal)`` pairs, in order."""
    pos = 0
    for match in SQL_STRING_LITERAL.finditer(expression):
        if match.start() > pos:
            yield expression[pos : match.start()], False
        yield match.group(0), True
        pos = match.end()
    if pos < len(expression):
        yield expression[pos:], False


def substitute_placeholders(expression: str, repl: Callable[[re.Match[str]], str]) -> str:
    """Apply *repl* to every placeholder outside a string literal.

    Braces inside a literal are data, not references: an expression such as
    ``regexp_extract({Zip}, '[0-9]{5}')`` must keep its quantifier, and
    ``'{Amount}'`` must stay the four characters the author typed rather than
    becoming a column reference embedded in a quoted string.
    """
    return "".join(
        text if is_literal else COMPUTED_PLACEHOLDER.sub(repl, text)
        for text, is_literal in _segments(expression)
    )


def rename_object_references(expression: str, old: str, new: str) -> str:
    """Point every ``{[old].[Column]}`` reference outside a string literal at *new*.

    Literals are skipped for the same reason as in :func:`substitute_placeholders`:
    ``'{[Employees].[Name]}'`` is text the author typed, not a reference.
    """

    def repl(match: re.Match[str]) -> str:
        if match.group(1).strip() != old:
            return match.group(0)
        return f"{{[{new}].[{match.group(2)}]}}"

    return _substitute_qualified_refs(expression, repl)


def repoint_references(expression: str, targets: Mapping[tuple[str, str], tuple[str, str]]) -> str:
    """Point each ``{[Object].[Column]}`` reference outside a string literal at its target.

    *targets* maps an ``(object, column)`` pair, as :func:`find_qualified_refs`
    reads it, to the pair read instead; any other reference stays as written.
    """

    def repl(match: re.Match[str]) -> str:
        target = targets.get((match.group(1).strip(), match.group(2).strip()))
        return match.group(0) if target is None else f"{{[{target[0]}].[{target[1]}]}}"

    return _substitute_qualified_refs(expression, repl)


def _substitute_qualified_refs(expression: str, repl: Callable[[re.Match[str]], str]) -> str:
    return "".join(
        text if is_literal else QUALIFIED_COLUMN_REF.sub(repl, text)
        for text, is_literal in _segments(expression)
    )


def find_placeholders(expression: str) -> list[str]:
    """The column names *expression* references, in order of appearance.

    Skips string literals for the reason above, and skips a bare regex
    quantifier even outside one - a dialect that quotes patterns with double
    quotes puts ``{5}`` beyond the reach of :data:`SQL_STRING_LITERAL`, and
    reporting a missing column named ``5`` would be worse than staying quiet.
    """
    names: list[str] = []
    for text, is_literal in _segments(expression):
        if is_literal:
            continue
        for match in COMPUTED_PLACEHOLDER.finditer(text):
            name = match[1].strip()
            if not _REGEX_QUANTIFIER.match(name):
                names.append(name)
    return names


@dataclass(frozen=True)
class FunctionCallRef:
    """A ``name(...)`` call found in an expression body, with its arguments.

    ``arguments`` holds each argument's source text, stripped: the validator
    needs it for the date/time entries, whose first argument must be a literal
    time unit the renderers can switch on. Everything else only reads the
    count.
    """

    name: str
    arguments: tuple[str, ...] = ()

    @property
    def arg_count(self) -> int:
        return len(self.arguments)


BOOLEAN_KEYWORDS: frozenset[str] = frozenset({"AND", "OR", "NOT"})
"""Logical operators, spelled as words."""

SQL_KEYWORDS: frozenset[str] = frozenset(
    {"CASE", "WHEN", "THEN", "ELSE", "END", "IS", "IN", "BETWEEN", "LIKE", "ILIKE"}
    | {"DISTINCT", "FROM"}
)
"""Predicate and control-flow keywords the expression grammar recognises.

Kept here rather than in ``compiler/expr_parser.py`` for the reason the whole
module exists: the tokenizer and the function-call scanner have to agree on
what a keyword is. While the scanner held its own shorter copy,
``CASE WHEN {A} > 1 THEN (2 + 3) ELSE (4) END`` was read as calls to ``THEN``
and ``ELSE`` — invisible while only catalog names are checked, and a rejected
model as soon as a mode rejects names the catalog does not carry.
"""

_KEYWORDS_BEFORE_PAREN: frozenset[str] = BOOLEAN_KEYWORDS | SQL_KEYWORDS
"""Words that can precede ``(`` without being a function call.

``x IN (1, 2)`` would otherwise read as a two-argument call to ``IN``, and the
catalog check would answer for a function nobody wrote.
"""

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


@dataclass
class _OpenParen:
    """An open parenthesis during the scan — a call when it carries a name."""

    name: str | None
    start: int
    commas: list[int] = field(default_factory=list)
    has_content: bool = False


def find_function_calls(expression: str) -> list[FunctionCallRef]:
    """Every function call *expression* makes, with the number of arguments.

    Ordered by closing parenthesis, so a nested call is reported before the one
    that contains it. A scan rather than a parse: ``parser/validator.py`` must
    not import from ``compiler``, where the real expression parser lives, and
    the check this feeds — name and arity against the portable function catalog
    — needs no parse tree, only the call shapes. What the two must agree on is
    :data:`SQL_KEYWORDS`, which they now share.

    Braces and string literals are skipped whole, so a delimiter inside a
    literal (``split_part({Path}, ',', 2)``) is not counted as an argument
    separator and a column name containing a comma is not counted at all.
    """
    calls: list[FunctionCallRef] = []
    stack: list[_OpenParen] = []
    pos = 0
    length = len(expression)

    def mark_content() -> None:
        if stack:
            stack[-1].has_content = True

    def split_arguments(frame: _OpenParen, close: int) -> tuple[str, ...]:
        """The source text of each argument, from the recorded comma offsets."""
        if not frame.has_content:
            return ()
        bounds = [frame.start, *frame.commas, close]
        return tuple(
            expression[bounds[i] + 1 : bounds[i + 1]].strip() for i in range(len(bounds) - 1)
        )

    while pos < length:
        char = expression[pos]
        if char.isspace():
            pos += 1
            continue
        if char == "'":
            literal = SQL_STRING_LITERAL.match(expression, pos)
            mark_content()
            # An unterminated literal swallows the rest — the parser reports it.
            pos = literal.end() if literal else length
            continue
        if char == "{":
            end = expression.find("}", pos)
            mark_content()
            pos = length if end == -1 else end + 1
            continue
        identifier = _IDENTIFIER.match(expression, pos)
        if identifier:
            after = pos + len(identifier.group(0))
            while after < length and expression[after].isspace():
                after += 1
            mark_content()
            if after < length and expression[after] == "(":
                name = identifier.group(0)
                is_call = name.upper() not in _KEYWORDS_BEFORE_PAREN
                stack.append(_OpenParen(name=name if is_call else None, start=after))
                pos = after + 1
                continue
            pos = after
            continue
        if char == "(":
            mark_content()
            stack.append(_OpenParen(name=None, start=pos))
            pos += 1
            continue
        if char == ")":
            if stack:
                frame = stack.pop()
                if frame.name is not None:
                    calls.append(
                        FunctionCallRef(name=frame.name, arguments=split_arguments(frame, pos))
                    )
            mark_content()
            pos += 1
            continue
        if char == ",":
            if stack:
                stack[-1].commas.append(pos)
                stack[-1].has_content = True
            pos += 1
            continue
        mark_content()
        pos += 1
    return calls


def find_qualified_refs(expression: str) -> list[tuple[str, str]]:
    """The ``(data object, column)`` pairs *expression* names, in order.

    The qualified counterpart of :func:`find_placeholders`: a computed column
    reads a *sibling* through ``{Column}`` and a column of another data object
    through ``{[Data Object].[Column]}``. Skips string literals for the same
    reason.
    """
    refs: list[tuple[str, str]] = []
    for text, is_literal in _segments(expression):
        if is_literal:
            continue
        refs.extend((m[1].strip(), m[2].strip()) for m in QUALIFIED_COLUMN_REF.finditer(text))
    return refs


VALID_MEASURE_REF = re.compile(r"\{\[[^\]{}\[]+\]\.\[[^\]{}\[]+\]\}")
"""A well-formed ``{[Data Object].[Column]}`` reference, brackets and all.

Stricter than :data:`QUALIFIED_COLUMN_REF`, which is what the tokenizer reads:
this one refuses a nested brace or bracket, so stripping every match leaves a
remainder in which a botched reference still shows its shape.
"""

#: ``(pattern, shape, what is wrong)`` for each way a measure reference is
#: misspelled. The two that look for a dot check first that the reference closes:
#: trying each dot of one that does not takes quadratic time. ``shape`` renders the
#: offending text back the way the author typed it, from the pattern's groups.
_MALFORMED_MEASURE_REFS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"\{\[([^\]{}\[]+)\]\[([^\]{}\[]+)\]\}"),
        "{{[{0}][{1}]}}",
        "missing '.' separator",
    ),
    (
        re.compile(r"\{\[(?=[^\]{}\[]*+\]\})([^\]{}\[]+\.[^\]{}\[]+)\]\}"),
        "{{[{0}]}}",
        "use '{[Obj].[Col]}' syntax",
    ),
    (
        re.compile(r"\{(?=[^\[{}\]]*+\})([A-Za-z][^\[{}\]]*\.[A-Za-z][^\[{}\]]*)\}"),
        "{{{0}}}",
        "missing '[' and ']', use '{[Obj].[Col]}' syntax",
    ),
    (
        re.compile(r"\{\[([^\]{}\[]+)\]\.\[([^\]{}\[]+)\](?!\})"),
        "{{[{0}].[{1}]",
        "missing closing '}'",
    ),
    (
        re.compile(r"(?<!\{)\[([^\]{}\[]+)\]\.\[([^\]{}\[]+)\]\}"),
        "[{0}].[{1}]}}",
        "missing opening '{'",
    ),
    (
        re.compile(r"\{\[([^\]{}\[]+)\]\.\[([^\]{}\[]*)\}(?!\])"),
        "{{[{0}].[{1}}}",
        "missing closing ']' on column",
    ),
    (
        re.compile(r"\{\[([^\]{}\[]*)\.?\[([^\]{}\[]+)\]\}"),
        "{{[{0}.[{1}]}}",
        "missing closing ']' on data object",
    ),
    (
        re.compile(r"\{([^\[{}\]]+)\]\.\[([^\]{}\[]+)\]\}"),
        "{{{0}].[{1}]}}",
        "missing opening '[' on data object",
    ),
    (
        re.compile(r"\{\[([^\]{}\[]+)\]\.([^\[{}\]]+)\]\}"),
        "{{[{0}].{1}]}}",
        "missing opening '[' on column",
    ),
)


def find_malformed_measure_refs(expression: str) -> list[tuple[str, str]]:
    """The botched ``{[Data Object].[Column]}`` references *expression* carries.

    Each pair is the offending text as the author typed it and what is wrong
    with it. Well-formed references are stripped first, so only the attempts
    are scanned.

    Read by the two places that have to agree on what a malformed reference is:
    the resolver reports each one, and the measure-expression parse check stays
    quiet on a body that carries any - a reference the scanner cannot read does
    not parse either, and naming the bracket is the useful half of that pair.
    """
    remainder = VALID_MEASURE_REF.sub("", expression)
    found: list[tuple[str, str]] = []
    for pattern, shape, reason in _MALFORMED_MEASURE_REFS:
        for match in pattern.finditer(remainder):
            found.append((shape.format(*match.groups()), reason))
    return found


#: What a botched reference stands for while an expression is judged on its own
#: syntax: a bare literal, which the parser takes anywhere a column reference
#: goes. Never compiled - only ever parsed, to answer whether the rest reads.
_NEUTRAL_FACTOR = "0"

_REFERENCE_SHAPES = re.compile(
    "|".join(
        [
            f"(?P<valid>{VALID_MEASURE_REF.pattern})",
            *(pattern.pattern for pattern, _, _ in _MALFORMED_MEASURE_REFS),
        ]
    )
)


def expression_without_malformed_refs(expression: str) -> str:
    """*expression* with every botched reference replaced by a plain factor.

    What a reference is meant to be, grammatically, is one factor - so a body
    whose brackets are wrong can still be asked whether the rest of it reads.
    Without this, a measure had to be skipped whole once its reference check
    fired, and an unrelated syntax error in the same body stayed hidden until
    the author fixed the brackets and reloaded.

    Well-formed references are left as they are, so what the parser complains
    about still names the author's own columns.
    """

    def _replace(match: re.Match[str]) -> str:
        return match.group(0) if match.group("valid") is not None else _NEUTRAL_FACTOR

    return _REFERENCE_SHAPES.sub(_replace, expression)
