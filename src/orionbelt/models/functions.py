# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Portable scalar-function catalog for OBML expressions.

An expression body — a computed column, a measure expression, a metric formula —
used to be pass-through: ``expr_parser`` turned any ``IDENT(`` into a
``FunctionCall`` and every dialect rendered ``name(args)`` verbatim. A model
written against one vendor therefore could not move to another, a misspelled
function validated clean and failed at the database, and Ossie/OSI interchange
carried expressions as opaque vendor SQL.

This module is the fix: a catalog of canonical, snake_case function names whose
*meaning* is pinned here rather than left to whichever engine runs the query.
The dialects render each canonical call into the engine's own spelling and
shape (``dialect/base.py::_render_function``), the validator checks names and
arity against the catalog (``parser/validator.py``), and anything outside the
catalog is still emitted verbatim — the escape hatch that keeps existing models
working.

Design decisions (``design/PLAN_portable_functions.md``):

* **The canonical form is DuckDB's, cross-checked against Postgres.** DuckDB
  accepted more probed candidates than any other engine and is the project's
  local reference engine, so "canonical" means something executable: every
  :class:`FunctionExample` below runs unchanged on DuckDB and returns the
  documented value, and every other dialect is asserted to produce that same
  value for the same canonical call.
* **Semantics are part of the spec, not the engine's business.** Where engines
  disagree on the *answer* rather than the spelling, the catalog states the rule
  and the renderer bends the engine to it — ``concat`` propagates NULL even on
  the engines that skip it, ``length`` counts characters even on the engines
  that count bytes.
* **Rewriting arguments is expected.** A catalog entry is not a rename table:
  ``position(needle, haystack)`` becomes ``POSITION(needle IN haystack)`` on
  most engines and ``STRPOS(haystack, needle)`` on BigQuery.

Argument *types* are deliberately not modelled. The compiler does no type
inference over expression bodies, so a declared argument type could only be
checked against a literal — arity and semantics are what the validator and the
renderers actually need. ``result_type`` is carried because it documents the
catalog for readers and for the reference surface.

Groups ship in phases; this module holds the string, numeric, conditional,
date/time and json groups.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

# Function groups, in the order they are presented to readers.
#: Sentinel for ``text_arguments``: every argument of a variadic is text.
TEXT_ALL = -1


class NumberRule(StrEnum):
    """What a number argument may be when it is written out in a model.

    Every rule refuses a decimal point: written so (``2.0`` too) the argument
    is an error on DuckDB, Postgres and BigQuery, and a fraction is truncated,
    rounded or refused depending on the engine. The rest is what each kind of
    count needs, where the engines answered a value outside it differently.
    """

    WHOLE = "whole"
    """Any whole number: ``round``'s places, ``date_add``'s amount."""

    FIELD = "field"
    """A whole number from 1: a field 0 was ``''`` on four engines and an
    error on four."""

    POSITION = "position"
    """A whole number but 0: -1 is the last character, and a start of 0
    answered three ways."""

    LENGTH = "length"
    """A whole number from 0: a negative length answered up to five ways."""


GROUP_STRING = "string"
GROUP_NUMERIC = "numeric"

#: OBML types :func:`cast` accepts today. Deliberately short, and each absence
#: is measured rather than assumed - see the ``cast`` entry's semantics. A
#: ``decimal(p, s)`` target is accepted by shape rather than by name, so the
#: set holds the simple names only.
CAST_TARGETS: frozenset[str] = frozenset({"double"})
GROUP_CONDITIONAL = "conditional"
GROUP_DATETIME = "datetime"
GROUP_JSON = "json"

JSON_PATH_RE = re.compile(r"^\$(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[0-9]+\])+$")
"""The JSONPath subset ``json_value`` accepts: object member access and array
subscripts rooted at ``$``, at least one of them. Filters and wildcards are
excluded because the engines diverge on them and a catalog entry has to pin one
meaning.

The bare root ``$`` is excluded too, for a different reason. It is not a path to
a scalar: the root of a document is an object or an array, which the entry
already answers NULL for, so supporting it would buy a guaranteed NULL in
exchange for per-dialect root handling. Postgres has no zero-argument
``json_extract_path_text`` and rejects the call outright, and Snowflake would be
handed an empty extraction path.

It lives here rather than in a dialect because both the model validator and
codegen have to agree on it, exactly as they do on :data:`TIME_UNITS`."""

TIME_UNITS: tuple[str, ...] = (
    "year",
    "quarter",
    "month",
    "week",
    "day",
    "hour",
    "minute",
    "second",
)
"""The closed unit vocabulary of the date/time entries, matching OBML's
``TimeGrain``.

A unit is a *literal* rather than an expression, and it has to be: no engine
takes the same shape, so every dialect switches on the unit to render the call
at all — a keyword on BigQuery and ClickHouse, a quoted string on Snowflake, an
interval qualifier on MySQL, a whole per-unit rewrite on Postgres. An
expression there could not be compiled, so the validator rejects it rather than
the renderer discovering it too late."""


@dataclass(frozen=True)
class FunctionExample:
    """A canonical call and the value the catalog guarantees it returns.

    ``call`` is an OBSL expression with literal arguments only, so it can be
    parsed by the expression parser, rendered by any dialect, and executed as
    ``SELECT <rendered>`` against every engine — which is exactly what the
    execution matrix in ``tests/integration/drift/vendor_exec`` does. An
    example is therefore a test case, not documentation that can drift.
    """

    call: str
    expect: str | int | float | bool | None


@dataclass(frozen=True)
class FunctionSpec:
    """One catalog entry: a canonical name, its arity, and its pinned meaning."""

    name: str
    signature: str
    group: str
    min_args: int
    max_args: int | None
    result_type: str
    """OBML abstract type of the result, or one of two words for the entries
    whose result type is not fixed: ``numeric`` (int or float, following the
    argument) and ``argument`` (whatever the arguments are, including strings
    and dates). The *value* is what the catalog pins; the SQL type an engine
    delivers it in is its own business, and ``sign`` alone comes back as an
    integer on DuckDB, a numeric on Postgres and a float on BigQuery."""

    summary: str
    semantics: str | None = None
    examples: tuple[FunctionExample, ...] = field(default_factory=tuple)
    #: Argument positions holding text, so a dialect can make them safe before
    #: the call is rendered. ``(TEXT_ALL,)`` for a variadic whose every argument
    #: is text. Only ClickHouse uses it today, to strip the NUL padding a
    #: ``FixedString`` carries; everywhere else it is the identity.
    text_arguments: tuple[int, ...] = ()
    unit_argument: int | None = None
    """Index of an argument that must be a literal from :attr:`units`."""

    units: tuple[str, ...] = TIME_UNITS
    """The units :attr:`unit_argument` takes. Every entry with one takes the time
    units; ``extract`` also takes ``day_of_week``, which is a number of a date
    but not a span to truncate, add or count by."""

    type_argument: int | None = None
    """Index of an argument that must be a literal OBML type name.

    Same contract as :attr:`unit_argument`, and for a sharper version of the
    same reason: the engines do not merely spell a cast target differently,
    they *disagree about the value it produces*, so the target is pinned to a
    literal drawn from :data:`CAST_TARGETS` and rendered through the dialect's
    own ``cast_to_obml_type``. A SQL type name is deliberately not accepted -
    naming ``NUMERIC`` or ``Decimal64`` is the vendor leak the abstract type
    map exists to prevent."""

    path_argument: int | None = None
    """Index of an argument that must be a literal JSONPath.

    Same contract as :attr:`unit_argument` and for the same reason: the engines
    do not merely spell the call differently, they take the path apart
    differently. Postgres wants the segments as separate arguments, Snowflake
    wants them dotted without the ``$``, the rest want the JSONPath verbatim.
    None of that is derivable from a runtime value, so the path is pinned to a
    literal and a non-literal falls through to the pass-through path."""

    nonempty_arguments: tuple[int, ...] = ()
    """Argument positions that may not be the empty text literal ``''``.

    The engines disagree on an empty delimiter or fill, four or five ways, so a
    literal one is refused at validation time (``INVALID_FUNCTION_ARGUMENT``).
    A value computed from data cannot be checked there and is left to the
    engine."""

    number_arguments: tuple[tuple[int, NumberRule], ...] = ()
    """Argument positions holding a count, each with the :class:`NumberRule`
    a number written out there must keep.

    One outside its rule is refused at validation time
    (``INVALID_FUNCTION_ARGUMENT``); a value computed from data is left to the
    engine, as for :attr:`nonempty_arguments`."""

    def accepts(self, arg_count: int) -> bool:
        """Whether *arg_count* satisfies this entry's arity."""
        if arg_count < self.min_args:
            return False
        return self.max_args is None or arg_count <= self.max_args

    @property
    def arity_text(self) -> str:
        """Human-readable arity, for error messages ("2 or 3 arguments")."""
        if self.max_args is None:
            return f"at least {self.min_args} arguments"
        if self.max_args == self.min_args:
            plural = "" if self.min_args == 1 else "s"
            return f"exactly {self.min_args} argument{plural}"
        return f"{self.min_args} or {self.max_args} arguments"


_STRING_FUNCTIONS: tuple[FunctionSpec, ...] = (
    FunctionSpec(
        name="substring",
        text_arguments=(0,),
        number_arguments=((1, NumberRule.POSITION), (2, NumberRule.LENGTH)),
        signature="substring(x, start, len?)",
        group=GROUP_STRING,
        min_args=2,
        max_args=3,
        result_type="string",
        summary="Substring of *x* starting at *start*, at most *len* characters.",
        semantics=(
            "1-based; omitting *len* runs to the end of the string. A negative "
            "*start* written out counts from the end: ``substring(x, -k)`` is the "
            "last *k* characters, all of them when *k* is longer than the text, and "
            "``substring(x, -k, n)`` the first *n* of those. A *start* computed "
            "from data is passed to the engine as it is, and the engines differ on "
            "one below 1. A literal *start* of 0, a literal negative *len* and a "
            "number with a decimal point are refused."
        ),
        examples=(
            FunctionExample("substring('abcdef', 2, 3)", "bcd"),
            FunctionExample("substring('abcdef', 2)", "bcdef"),
            FunctionExample("substring('abcdef', -2)", "ef"),
            FunctionExample("substring('abcdef', -3, 2)", "de"),
            FunctionExample("substring('abcdef', -7, 2)", "ab"),
            FunctionExample("substring('abcdef', -10)", "abcdef"),
        ),
    ),
    FunctionSpec(
        name="concat",
        text_arguments=(TEXT_ALL,),
        signature="concat(a, b, ...)",
        group=GROUP_STRING,
        min_args=2,
        max_args=None,
        result_type="string",
        summary="Concatenate all arguments.",
        semantics=(
            "NULL propagates: if any argument is NULL the result is NULL, per the "
            "SQL standard. DuckDB, Postgres and Dremio skip NULL arguments instead, "
            "so their renderers rewrite the call."
        ),
        examples=(
            FunctionExample("concat('a', 'b', 'c')", "abc"),
            FunctionExample("concat('a', NULL, 'c')", None),
        ),
    ),
    FunctionSpec(
        name="upper",
        text_arguments=(0,),
        signature="upper(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="string",
        summary="Upper-case *x*.",
        semantics="Case mapping of non-ASCII characters follows the engine's collation.",
        examples=(FunctionExample("upper('aBc')", "ABC"),),
    ),
    FunctionSpec(
        name="lower",
        text_arguments=(0,),
        signature="lower(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="string",
        summary="Lower-case *x*.",
        semantics="Case mapping of non-ASCII characters follows the engine's collation.",
        examples=(FunctionExample("lower('AbC')", "abc"),),
    ),
    FunctionSpec(
        name="trim",
        text_arguments=(0,),
        signature="trim(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="string",
        summary="Strip leading and trailing whitespace.",
        semantics="Whitespace only — trimming a custom character set is not in v1.",
        examples=(FunctionExample("trim('  ab  ')", "ab"),),
    ),
    FunctionSpec(
        name="ltrim",
        text_arguments=(0,),
        signature="ltrim(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="string",
        summary="Strip leading whitespace.",
        semantics="Whitespace only — trimming a custom character set is not in v1.",
        examples=(FunctionExample("ltrim('  ab')", "ab"),),
    ),
    FunctionSpec(
        name="rtrim",
        text_arguments=(0,),
        signature="rtrim(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="string",
        summary="Strip trailing whitespace.",
        semantics="Whitespace only — trimming a custom character set is not in v1.",
        examples=(FunctionExample("rtrim('ab  ')", "ab"),),
    ),
    FunctionSpec(
        name="length",
        text_arguments=(0,),
        signature="length(x)",
        group=GROUP_STRING,
        min_args=1,
        max_args=1,
        result_type="int",
        summary="Number of characters in *x*.",
        semantics=(
            "Characters, not bytes. ClickHouse and MySQL count bytes in their "
            "``length``, so their renderers use the character-counting function."
        ),
        examples=(FunctionExample("length('äbcd')", 4),),
    ),
    FunctionSpec(
        name="replace",
        text_arguments=(0, 1, 2),
        signature="replace(x, from, to)",
        group=GROUP_STRING,
        min_args=3,
        max_args=3,
        result_type="string",
        summary="Replace every occurrence of *from* in *x* with *to*.",
        semantics="All occurrences, not just the first.",
        examples=(FunctionExample("replace('abcab', 'ab', 'X')", "XcX"),),
    ),
    FunctionSpec(
        name="position",
        text_arguments=(0, 1),
        signature="position(needle, haystack)",
        group=GROUP_STRING,
        min_args=2,
        max_args=2,
        result_type="int",
        summary="1-based position of *needle* within *haystack*, 0 when absent.",
        semantics=(
            "Needle first — the argument order is fixed here rather than following "
            "the ANSI ``POSITION(needle IN haystack)`` form, which several engines "
            "do not parse. An empty *needle* is at 1, except on Oracle, which has "
            "no empty string and yields NULL."
        ),
        examples=(
            FunctionExample("position('cd', 'abcd')", 3),
            FunctionExample("position('zz', 'abcd')", 0),
        ),
    ),
    FunctionSpec(
        name="split_part",
        text_arguments=(0, 1),
        nonempty_arguments=(1,),
        number_arguments=((2, NumberRule.FIELD),),
        signature="split_part(x, delim, n)",
        group=GROUP_STRING,
        min_args=3,
        max_args=3,
        result_type="string",
        summary="The *n*-th field of *x* split on *delim*.",
        semantics=(
            "1-based; an *n* past the last field yields an empty string, not NULL, "
            "except on Oracle, which has no empty string and yields NULL. A literal "
            "*n* below 1 or with a decimal point and an empty literal *delim* are "
            "refused; computed from data, they are left to the engine and not part "
            "of the catalog."
        ),
        examples=(
            FunctionExample("split_part('a,b,c', ',', 2)", "b"),
            FunctionExample("split_part('a,b,c', ',', 9)", ""),
        ),
    ),
    FunctionSpec(
        name="lpad",
        text_arguments=(0, 2),
        nonempty_arguments=(2,),
        number_arguments=((1, NumberRule.LENGTH),),
        signature="lpad(x, len, fill)",
        group=GROUP_STRING,
        min_args=3,
        max_args=3,
        result_type="string",
        summary="Pad *x* on the left with *fill* until it is *len* characters long.",
        semantics=(
            "*x* longer than *len* is truncated to *len*. An empty literal *fill* "
            "is refused; computed from data, it is left to the engine."
        ),
        examples=(FunctionExample("lpad('7', 3, '0')", "007"),),
    ),
    FunctionSpec(
        name="rpad",
        text_arguments=(0, 2),
        nonempty_arguments=(2,),
        number_arguments=((1, NumberRule.LENGTH),),
        signature="rpad(x, len, fill)",
        group=GROUP_STRING,
        min_args=3,
        max_args=3,
        result_type="string",
        summary="Pad *x* on the right with *fill* until it is *len* characters long.",
        semantics=(
            "*x* longer than *len* is truncated to *len*. An empty literal *fill* "
            "is refused; computed from data, it is left to the engine."
        ),
        examples=(FunctionExample("rpad('7', 3, '0')", "700"),),
    ),
    FunctionSpec(
        name="starts_with",
        text_arguments=(0, 1),
        signature="starts_with(x, prefix)",
        group=GROUP_STRING,
        min_args=2,
        max_args=2,
        result_type="boolean",
        summary="Whether *x* begins with *prefix*.",
        semantics="Case-sensitive comparison.",
        examples=(
            FunctionExample("starts_with('abcd', 'ab')", True),
            FunctionExample("starts_with('abcd', 'bc')", False),
        ),
    ),
    FunctionSpec(
        name="ends_with",
        text_arguments=(0, 1),
        signature="ends_with(x, suffix)",
        group=GROUP_STRING,
        min_args=2,
        max_args=2,
        result_type="boolean",
        summary="Whether *x* ends with *suffix*.",
        semantics="Case-sensitive comparison.",
        examples=(
            FunctionExample("ends_with('abcd', 'cd')", True),
            FunctionExample("ends_with('abcd', 'bc')", False),
        ),
    ),
)


def _simple_numeric(
    name: str, summary: str, example: FunctionExample, *, result_type: str = "float"
) -> FunctionSpec:
    """A single-argument numeric entry every engine spells the same way.

    Seven of the numeric entries differ in nothing but their name, and writing
    each out in full buried the four that carry real per-dialect behaviour.
    """
    return FunctionSpec(
        name=name,
        signature=f"{name}(x)",
        group=GROUP_NUMERIC,
        min_args=1,
        max_args=1,
        result_type=result_type,
        summary=summary,
        examples=(example,),
    )


_NUMERIC_FUNCTIONS: tuple[FunctionSpec, ...] = (
    _simple_numeric(
        "abs",
        "Absolute value of *x*.",
        FunctionExample("abs(-3)", 3),
        result_type="numeric",
    ),
    _simple_numeric(
        "sign",
        "-1, 0 or 1 as *x* is negative, zero or positive.",
        FunctionExample("sign(-3)", -1),
        result_type="int",
    ),
    _simple_numeric(
        "floor", "Largest integer not greater than *x*.", FunctionExample("floor(-1.2)", -2)
    ),
    _simple_numeric("ceil", "Smallest integer not less than *x*.", FunctionExample("ceil(1.2)", 2)),
    _simple_numeric("sqrt", "Square root of *x*.", FunctionExample("sqrt(4)", 2)),
    _simple_numeric("ln", "Natural logarithm of *x*.", FunctionExample("ln(1)", 0)),
    _simple_numeric("exp", "*e* raised to the power of *x*.", FunctionExample("exp(0)", 1)),
    FunctionSpec(
        name="power",
        signature="power(base, exponent)",
        group=GROUP_NUMERIC,
        min_args=2,
        max_args=2,
        result_type="float",
        summary="*base* raised to the power of *exponent*.",
        examples=(FunctionExample("power(2, 10)", 1024),),
    ),
    FunctionSpec(
        name="to_number",
        signature="to_number(x)",
        group=GROUP_NUMERIC,
        min_args=1,
        max_args=1,
        result_type="float",
        summary="The number *x* names, or NULL when it does not name one.",
        semantics=(
            "The other half of ``cast`` (#375), and the half a value read out "
            "of JSON wants: ``json_value`` is specified to return a string, "
            "and a cast over text is answered differently by every engine - "
            "``cast('abc', 'double')`` raises on five, is NULL on ClickHouse "
            "and is **0** on MySQL, which is the plausible wrong number rather "
            "than a failure.\n\n"
            "**Text that does not name a number is NULL, on all eight.** The "
            "text is tested against a pattern for a decimal numeral first, on "
            "every dialect, and that is what makes the claim true rather than "
            "nearly true. Five engines have a safe cast - ``TRY_CAST`` on "
            "DuckDB, Snowflake and Databricks, ``SAFE_CAST`` on BigQuery, "
            "``toFloat64OrNull`` on ClickHouse - and it stays *inside* the "
            "test, because a pattern says whether the text is a numeral and "
            "not whether the numeral fits. PostgreSQL, MySQL and Dremio have "
            "no safe cast at any version, and on MySQL the test is the only "
            "thing standing between the query and a wrong number: "
            "``CAST('abc' AS DOUBLE)`` is **0.0** there, which nothing "
            "downstream can tell from a genuine zero.\n\n"
            "Testing everywhere is also what settles the special float "
            "tokens. ``TRY_CAST('NaN' AS DOUBLE)`` is nan on DuckDB and "
            "ClickHouse where a numeral pattern does not match ``NaN`` or "
            "``Infinity`` at all, so the five with a safe cast would have "
            "answered one thing and the three without another. They are NULL "
            "on all eight: they do not name a number in decimal notation, "
            "which is what this entry converts.\n\n"
            "The argument is read through the dialect's string type, since it "
            "is not always text - ``to_number(4.6)`` is an accepted call, and "
            "DuckDB has no ``trim(DECIMAL)``. The round trip is exact, "
            "measured: a double through an engine's own text form and back is "
            "the same double, including 1e308 and a 17-digit mantissa.\n\n"
            "**Surrounding whitespace is ignored**, because the engines split "
            "on it: ``' 42 '`` is 42 to DuckDB's ``TRY_CAST`` and NULL to "
            "ClickHouse's ``toFloat64OrNull``. The argument is trimmed, so it "
            "is 42 everywhere.\n\n"
            "**What is not pinned is magnitude**, and it splits four ways. "
            "``'1e999'`` is infinity on DuckDB, ClickHouse, BigQuery and "
            "Databricks, the largest double on MySQL, NULL on Snowflake, and "
            "an exact unbounded ``numeric`` on PostgreSQL - which is this "
            "entry's result type there, the same consequence ``round`` has on "
            "that engine, and the reason a pattern test is enough for it where "
            "it would not be over a float. Pinning that would mean deciding "
            "1e999 is not a number, which it is.\n\n"
            "Measured over a text column on all eight, since a literal is not "
            "the same question: PostgreSQL folds a constant cast at plan time, "
            "so a guard tested against one answers about the planner rather "
            "than about the query. Dremio was measured last and is why this "
            "reads three rather than two - ``TRY_CAST`` does not parse there "
            "at all, which no amount of reading its documentation had said."
        ),
        examples=(
            FunctionExample("to_number('4.6')", 4.6),
            FunctionExample("to_number('abc')", None),
        ),
    ),
    FunctionSpec(
        name="cast",
        signature="cast(x, 'type')",
        group=GROUP_NUMERIC,
        min_args=2,
        max_args=2,
        result_type="argument",
        type_argument=1,
        summary="Convert *x* to an OBML type named as a quoted literal.",
        semantics=(
            "``cast(x, 'decimal(18, 2)')`` and ``cast(x, 'double')``, and "
            "nothing else yet. The type is OBML's own name for a type, never "
            "the engine's: it is parsed with ``parse_data_type`` and rendered "
            "through the dialect's ``cast_to_obml_type``, which is where "
            "BigQuery's ROUND wrap for a parameterized decimal and MySQL's "
            "widening to 38 digits (#336) already live.\n\n"
            "**A decimal target rounds to its scale, ties away from zero**, "
            "the same rule ``round`` pins, through the same rewrite. Measured "
            "across eight engines, seven agreed and ClickHouse did not: its "
            "``round`` takes a *float's* ties to even, so 2.5 cast to "
            "``decimal(18, 0)`` came back 2 and -2.5 came back -2 where every "
            "other engine said 3 and -3. It rounds a *Decimal's* ties away "
            "from zero, so the call converts to an exact decimal first - the "
            "same move ``round`` makes on PostgreSQL, handing the engine the "
            "type it already rounds correctly.\n\n"
            "**One exception, on ClickHouse alone: the rounding reads one "
            "digit more than the value it rounds, and Decimal256 holds 76 of "
            "them.** Where the value and that digit do not both fit, the "
            "conversion truncates. Two shapes reach it: the "
            "``decimal(76, s)`` ceiling, whose own width spends every digit - "
            "measured, 2.555 answers 2.56 at ``decimal(75, 2)`` and 2.55 at "
            "``decimal(76, 2)`` - and a value wide enough to reach the same "
            "limit under a narrower target, where at ``decimal(75, 2)`` 73 "
            "integer digits and .555 round to .56 and 74 truncate to .55. "
            "Neither is reachable from a number this engine holds: 77 "
            "significant digits arrive as text. A model that wants the "
            "rounding at the ceiling declares one digit less, and that costs "
            "no range - both widths are stored in the same 256-bit integer, "
            "and a value in the digit the engine carries beyond what a "
            "decimal declares is truncated rather than refused.\n\n"
            "The conversion is also what lets this engine take a *text* "
            "argument at all: ``round('4.6', 2)`` raises there, so a cast over "
            "anything string-shaped - a ``json_value``, which is specified to "
            "return a string - did not compile to something it would run.\n\n"
            "**What this does not pin is failure.** A value the target cannot "
            "hold is answered differently by design of each engine, and the "
            "difference is not a spelling: casting the text ``'abc'`` to a "
            "number raises on DuckDB, PostgreSQL, BigQuery, Snowflake and "
            "Databricks, returns NULL on ClickHouse, and returns **0** on "
            "MySQL. Overflow splits again: seven raise and BigQuery does not, "
            "its NUMERIC being wider than the declared precision. A cast over "
            "a *number* is portable; a cast over text is only as portable as "
            "the text is clean. ``to_number`` (#375) is the entry that pins "
            "NULL on every engine, and is what a value read out of JSON "
            "wants.\n\n"
            "**Targets left out, each for a measured reason.** ``integer`` "
            "and ``bigint``: a float to an integer rounds on DuckDB, "
            "PostgreSQL, MySQL, BigQuery and Snowflake and truncates on "
            "ClickHouse and Databricks, so 2.5 is 3 or 2 depending on where "
            "the query runs. ``string``: 2.50 renders '2.50' on DuckDB, "
            "PostgreSQL, MySQL and Databricks and '2.5' on BigQuery, "
            "ClickHouse and Snowflake. ``date``: '08/15/2026' is accepted on "
            "PostgreSQL - and only because its ``DateStyle`` says MDY, which "
            "OBSL does not control - accepted on Snowflake, NULL on MySQL and "
            "ClickHouse, and an error on the rest. ``timestamp``: the value "
            "agrees but the type does not, coming back zoned on PostgreSQL, "
            "Snowflake, BigQuery and Databricks. ``boolean``: MySQL has no "
            "cast target for it at all (#357)."
        ),
        examples=(
            FunctionExample("cast('4.60', 'double')", 4.6),
            FunctionExample("cast(2.555, 'decimal(18, 2)')", 2.56),
        ),
    ),
    FunctionSpec(
        name="round",
        signature="round(x, n?)",
        number_arguments=((1, NumberRule.WHOLE),),
        group=GROUP_NUMERIC,
        min_args=1,
        max_args=2,
        result_type="float",
        summary="Round *x* to *n* decimal places, or to a whole number.",
        semantics=(
            "Ties round away from zero: 2.5 is 3 and -2.5 is -3.\n\n"
            "Measured, three engines split this by argument type. ClickHouse, "
            "PostgreSQL and MySQL all round ties to even for their float type "
            "and away from zero for their decimal type, so ``round(2.5)`` is 2 "
            "on a double and 3 on a numeric, on one engine, and all three "
            "document it. On those three the call is rendered over an "
            "exact-decimal cast on PostgreSQL, whose unbounded ``numeric`` "
            "can take any value unharmed, so its own ROUND then sees the type "
            "it already rounds correctly. MySQL and ClickHouse have no such "
            "type - a cast must name a width, and MySQL's DECIMAL saturates "
            "while ClickHouse's Float64 conversion moves the value - so they "
            "add half of the last kept place and truncate, which needs no "
            "conversion. Only the half is typed, which is what keeps a decimal "
            "operand exact and leaves a float a float. DuckDB, BigQuery, "
            "Snowflake, Databricks and Dremio need no rewrite.\n\n"
            "The cast also supplies a missing function on PostgreSQL, which "
            "has no ``round(double precision, integer)`` at all; a "
            "two-argument round over a float column raised there before.\n\n"
            "One consequence is deliberate: on PostgreSQL ``round`` returns "
            "``numeric`` rather than a float.\n\n"
            "One limit is known and has no expression that avoids it. On "
            "ClickHouse the half promotes a ``Decimal256`` to "
            "``Decimal(76, n+1)``, so a value carrying more than ``76-(n+1)`` "
            "integer digits wraps. It is bounded by arithmetic rather than by "
            "luck: 76 digits in total means that many integer digits force the "
            "scale to ``n`` or less, and a value already at that scale is "
            "unchanged by rounding to ``n`` places, so every value it can "
            "spoil is one it had no work to do on."
        ),
        examples=(
            FunctionExample("round(2.5)", 3),
            FunctionExample("round(-2.5)", -3),
            FunctionExample("round(0.5)", 1),
            FunctionExample("round(2.345, 2)", 2.35),
        ),
    ),
    FunctionSpec(
        name="trunc",
        signature="trunc(x, n?)",
        number_arguments=((1, NumberRule.WHOLE),),
        group=GROUP_NUMERIC,
        min_args=1,
        max_args=2,
        result_type="float",
        summary="Truncate *x* to *n* decimal places, or to a whole number.",
        semantics=(
            "Toward zero, so -1.9 truncates to -1 where floor would give -2. "
            "MySQL and Dremio spell it TRUNCATE and require the digit count; "
            "Databricks has no numeric truncation at all and gets a rewrite."
        ),
        examples=(
            FunctionExample("trunc(1.9)", 1),
            FunctionExample("trunc(-1.9)", -1),
            FunctionExample("trunc(2.345, 2)", 2.34),
        ),
    ),
    FunctionSpec(
        name="mod",
        signature="mod(a, b)",
        group=GROUP_NUMERIC,
        min_args=2,
        max_args=2,
        result_type="numeric",
        summary="Remainder of *a* divided by *b*.",
        semantics="The result takes the sign of the dividend: mod(-7, 3) is -1.",
        examples=(
            FunctionExample("mod(7, 3)", 1),
            FunctionExample("mod(-7, 3)", -1),
        ),
    ),
    FunctionSpec(
        name="div",
        signature="div(a, b)",
        group=GROUP_NUMERIC,
        min_args=2,
        max_args=2,
        result_type="int",
        summary="Integer division of *a* by *b*.",
        semantics=(
            "Truncates toward zero, so div(-7, 2) is -3 rather than -4. This is "
            "the only way to ask for integer division: ``/`` is left to the "
            "engine, and Postgres alone reads 7 / 2 as 3. No engine spells this "
            "``div(a, b)`` and DuckDB has no such function at all, so the name is "
            "an OBSL one that every dialect renders: ``a // b`` on DuckDB, "
            "``intDiv`` on ClickHouse, the ``DIV`` operator on MySQL and "
            "Databricks, ``TRUNC(a / b)`` on Snowflake.\n\n"
            "A divisor of zero yields NULL, matching the ``/`` operator. The "
            "engines do not agree on their own: measured, div(7, 0) returns "
            "NULL on DuckDB and MySQL and raises on Postgres, BigQuery, "
            "Snowflake and ClickHouse, so the divisor is wrapped in nullif."
        ),
        examples=(
            FunctionExample("div(7, 2)", 3),
            FunctionExample("div(-7, 2)", -3),
            FunctionExample("div(7, 0)", None),
        ),
    ),
    FunctionSpec(
        name="log",
        signature="log(base, x)",
        group=GROUP_NUMERIC,
        min_args=2,
        max_args=2,
        result_type="float",
        summary="Logarithm of *x* in the given *base*.",
        semantics=(
            "Base first. BigQuery's own LOG takes them the other way round and "
            "ClickHouse has no two-argument form, so both are rewritten. The "
            "single-argument ``log`` is deliberately not in the catalog: it is "
            "base 10 on DuckDB and Postgres and natural on ClickHouse, MySQL and "
            "BigQuery, which is a silent factor of 2.3. Use ``ln(x)`` for the "
            "natural logarithm.\n\n"
            "Outside its domain the result is NULL: a base of 0 or 1, or a "
            "value of 0 or less. The engines had four different answers here "
            "and one of them was silent - measured, Postgres, DuckDB, BigQuery "
            "and Snowflake raise, MySQL returns NULL, and ClickHouse returns a "
            "number: inf for a base of 1, -0.0 for a base of 0, -inf for a "
            "value of 0 and nan for a negative one."
        ),
        examples=(
            FunctionExample("log(10, 100)", 2),
            FunctionExample("log(2, 8)", 3),
            # All four undefined cases, not two: the ClickHouse answers differ
            # per case (inf, -0.0, -inf, nan), so pinning half would leave the
            # other half free to drift.
            FunctionExample("log(1, 8)", None),
            FunctionExample("log(0, 8)", None),
            FunctionExample("log(2, 0)", None),
            FunctionExample("log(2, -8)", None),
        ),
    ),
)


_CONDITIONAL_FUNCTIONS: tuple[FunctionSpec, ...] = (
    FunctionSpec(
        name="coalesce",
        signature="coalesce(a, b, ...)",
        group=GROUP_CONDITIONAL,
        min_args=2,
        max_args=None,
        result_type="argument",
        summary="The first argument that is not NULL, or NULL if none is.",
        examples=(
            FunctionExample("coalesce(NULL, 'x')", "x"),
            FunctionExample("coalesce(NULL, NULL)", None),
        ),
    ),
    FunctionSpec(
        name="nullif",
        signature="nullif(a, b)",
        group=GROUP_CONDITIONAL,
        min_args=2,
        max_args=2,
        result_type="argument",
        summary="NULL when *a* equals *b*, otherwise *a*.",
        examples=(
            FunctionExample("nullif('a', 'a')", None),
            FunctionExample("nullif('a', 'b')", "a"),
        ),
    ),
    FunctionSpec(
        name="greatest",
        signature="greatest(a, b, ...)",
        group=GROUP_CONDITIONAL,
        min_args=2,
        max_args=None,
        result_type="argument",
        summary="The largest argument.",
        semantics=(
            "NULL propagates, as it does for ``concat``: a NULL argument makes "
            "the result NULL rather than being skipped. The engines split four "
            "to three on this, with DuckDB, Postgres, ClickHouse and Databricks "
            "skipping NULLs, so those four are rewritten with a guard. To take "
            "the largest of the values that are present, say so: "
            "``greatest(coalesce(a, 0), coalesce(b, 0))``."
        ),
        examples=(
            FunctionExample("greatest(1, 2, 3)", 3),
            FunctionExample("greatest(1, NULL, 3)", None),
        ),
    ),
    FunctionSpec(
        name="least",
        signature="least(a, b, ...)",
        group=GROUP_CONDITIONAL,
        min_args=2,
        max_args=None,
        result_type="argument",
        summary="The smallest argument.",
        semantics="NULL propagates, exactly as for ``greatest``.",
        examples=(
            FunctionExample("least(3, 2, 1)", 1),
            FunctionExample("least(3, NULL, 1)", None),
        ),
    ),
)


_DATETIME_FUNCTIONS: tuple[FunctionSpec, ...] = (
    FunctionSpec(
        name="date_trunc",
        signature="date_trunc(unit, x)",
        group=GROUP_DATETIME,
        min_args=2,
        max_args=2,
        result_type="timestamp",
        summary="Truncate *x* down to the start of the given unit.",
        semantics=(
            "Unit first, and a literal from the unit vocabulary. A week starts "
            "on Monday (ISO 8601), which is what DuckDB, Postgres, ClickHouse, "
            "Snowflake and BigQuery's ISOWEEK already do; MySQL has no truncation "
            "at all and is rewritten per unit. Whether the result comes back typed "
            "as a date or a timestamp follows the engine: the instant is the same."
        ),
        examples=(
            FunctionExample("date_trunc('month', DATE '2026-08-15')", "2026-08-01"),
            FunctionExample("date_trunc('quarter', DATE '2026-08-15')", "2026-07-01"),
            FunctionExample("date_trunc('week', DATE '2026-08-15')", "2026-08-10"),
            FunctionExample("date_trunc('year', DATE '2026-08-15')", "2026-01-01"),
        ),
        unit_argument=0,
    ),
    FunctionSpec(
        name="date_add",
        signature="date_add(unit, n, x)",
        number_arguments=((1, NumberRule.WHOLE),),
        group=GROUP_DATETIME,
        min_args=3,
        max_args=3,
        result_type="timestamp",
        summary="Add *n* units to *x*.",
        semantics=(
            "A negative *n* subtracts, so there is no separate date_sub. No engine "
            "accepts this shape: DuckDB's two-argument date_add adds days, "
            "ClickHouse takes a keyword unit, Snowflake a quoted one, MySQL and "
            "BigQuery an interval qualifier. The name is an OBSL one every dialect "
            "renders, and *n* may be an expression, so the renderers avoid interval "
            "literals where an engine only accepts a constant."
        ),
        examples=(
            FunctionExample("date_add('day', 5, DATE '2026-08-01')", "2026-08-06"),
            FunctionExample("date_add('day', -5, DATE '2026-08-01')", "2026-07-27"),
            FunctionExample("date_add('month', 1, DATE '2026-01-31')", "2026-02-28"),
            FunctionExample("date_add('year', 1, DATE '2026-08-01')", "2027-08-01"),
            # An expression count, which the entry promises and every other
            # example quietly avoided: Databricks multiplies it by three for a
            # quarter, and rendered ``1 + 1 * 3`` until this example existed.
            FunctionExample("date_add('quarter', 1 + 1, DATE '2026-01-01')", "2026-07-01"),
            # BigQuery wrote a week as ISOWEEK, which is no interval part there.
            FunctionExample("date_add('week', 2, DATE '2026-08-01')", "2026-08-15"),
            # A computed count: Dremio's div was a DECIMAL, which its
            # TIMESTAMPADD refuses as an amount.
            FunctionExample("date_add('day', div(7, 2), DATE '2026-08-01')", "2026-08-04"),
        ),
        unit_argument=0,
    ),
    FunctionSpec(
        name="date_diff",
        signature="date_diff(unit, start, end)",
        group=GROUP_DATETIME,
        min_args=3,
        max_args=3,
        result_type="int",
        summary="Whole units from *start* to *end*, signed.",
        semantics=(
            "Counts unit boundaries crossed, not complete units elapsed: 23:00 to "
            "01:00 the next morning is 1 day, and 2026-01-31 to 2026-03-01 is 2 "
            "months. DuckDB, ClickHouse, Snowflake and BigQuery agree; MySQL's "
            "TIMESTAMPDIFF counts complete units (0 and 1 for those cases) and is "
            "rewritten by truncating both ends to the unit first, and Postgres has "
            "no such function at all. An *end* before *start* gives a negative.\n\n"
            "The week unit is measured rather than delegated on every engine: from "
            "Sunday 2026-08-09 to Saturday 2026-08-15, one Monday apart, ClickHouse, "
            "Snowflake and BigQuery count the boundary and answer 1 while DuckDB and "
            "MySQL count whole seven-day spans and answer 0. Both ends are truncated "
            "to the model's week start, so the answer follows "
            "``settings.weekStart`` rather than the engine's own calendar."
        ),
        examples=(
            FunctionExample("date_diff('day', DATE '2026-08-01', DATE '2026-08-15')", 14),
            FunctionExample("date_diff('week', DATE '2026-08-09', DATE '2026-08-15')", 1),
            FunctionExample("date_diff('day', DATE '2026-08-15', DATE '2026-08-01')", -14),
            FunctionExample("date_diff('month', DATE '2026-01-31', DATE '2026-03-01')", 2),
            FunctionExample("date_diff('year', DATE '2026-12-31', DATE '2027-01-01')", 1),
            # Quarter had no example while three engines disagreed about the
            # calendar grains, so nothing pinned it (#328).
            FunctionExample("date_diff('quarter', DATE '2026-03-31', DATE '2026-04-01')", 1),
            # On a timestamp: one midnight and one hour mark crossed, though
            # neither a whole day nor a whole hour has passed (Databricks
            # answered 0 for both until its ends were truncated too).
            FunctionExample(
                "date_diff('day', TIMESTAMP '2026-01-31 23:00:00',"
                " TIMESTAMP '2026-02-01 01:00:00')",
                1,
            ),
            FunctionExample(
                "date_diff('hour', TIMESTAMP '2026-01-31 12:30:00',"
                " TIMESTAMP '2026-01-31 13:10:00')",
                1,
            ),
            # Fractions of a second: MySQL and ClickHouse rounded or dropped
            # them in a literal, and answered 0.
            FunctionExample(
                "date_diff('second', TIMESTAMP '2026-01-01 00:00:00.9',"
                " TIMESTAMP '2026-01-01 00:00:01.1')",
                1,
            ),
        ),
        unit_argument=0,
    ),
    FunctionSpec(
        name="extract",
        signature="extract(unit, x)",
        group=GROUP_DATETIME,
        min_args=2,
        max_args=2,
        result_type="int",
        summary="The given unit of *x* as a number.",
        semantics=(
            "An integer, where Postgres returns a numeric. Week numbering is ISO "
            "8601, so 2026-08-15 is week 33: MySQL's WEEK and BigQuery's WEEK are "
            "Sunday-based and answer 32, so both are rewritten. ``day_of_week`` is "
            "ISO too, Monday 1 to Sunday 7: BigQuery and Dremio number Sunday 1, "
            "MySQL Monday 0, and Snowflake and Databricks spell it differently, so "
            "five engines are rewritten. Written as a call rather than the ANSI "
            "``EXTRACT(unit FROM x)`` so it parses like every other entry."
        ),
        examples=(
            FunctionExample("extract('year', DATE '2026-08-15')", 2026),
            FunctionExample("extract('month', DATE '2026-08-15')", 8),
            FunctionExample("extract('quarter', DATE '2026-08-15')", 3),
            FunctionExample("extract('week', DATE '2026-08-15')", 33),
            FunctionExample("extract('day', DATE '2026-08-15')", 15),
            FunctionExample("extract('day_of_week', DATE '2026-08-15')", 6),
            FunctionExample("extract('day_of_week', DATE '2026-08-16')", 7),
            FunctionExample("extract('day_of_week', DATE '2026-08-10')", 1),
        ),
        unit_argument=0,
        units=(*TIME_UNITS, "day_of_week"),
    ),
    FunctionSpec(
        name="last_day",
        signature="last_day(x)",
        group=GROUP_DATETIME,
        min_args=1,
        max_args=1,
        result_type="date",
        summary="The last day of *x*'s month.",
        semantics="Postgres has no such function and is rewritten from date_trunc.",
        examples=(
            FunctionExample("last_day(DATE '2026-08-15')", "2026-08-31"),
            FunctionExample("last_day(DATE '2026-02-01')", "2026-02-28"),
        ),
    ),
    FunctionSpec(
        name="current_date",
        signature="current_date()",
        group=GROUP_DATETIME,
        min_args=0,
        max_args=0,
        result_type="date",
        summary=(
            "Today's date: in the model's ``queryTimezone`` where it sets one, else "
            "per the database session."
        ),
        semantics=(
            "Counted in ``queryTimezone`` as its timestamp columns are read, so a "
            "filter on today compares one zone's dates. Written with parentheses, "
            "which Postgres rejects, so it renders as the bare keyword there."
        ),
        examples=(
            # Today has no constant value, so the example pins it by
            # composition: whatever today is, it is zero days from itself.
            # That still executes the rendering on every engine, which is what
            # an example is for.
            FunctionExample("date_diff('day', current_date(), current_date())", 0),
        ),
    ),
    FunctionSpec(
        name="current_timestamp",
        signature="current_timestamp()",
        group=GROUP_DATETIME,
        min_args=0,
        max_args=0,
        result_type="timestamp",
        summary=(
            "The date and time now, as a wall clock without a time zone: in the "
            "model's ``queryTimezone`` where it sets one, else per the database "
            "session."
        ),
        semantics=(
            "A ``timestamp``, the type timestamp columns are read as in "
            "``queryTimezone``, so ``{[Orders].[Placed At]} <= current_timestamp()`` "
            "compares one zone's clock, as ``current_date()`` compares one zone's "
            "dates. The engines disagree on what their own ``CURRENT_TIMESTAMP`` is: "
            "an instant on Postgres, DuckDB, Snowflake, BigQuery and Databricks, the "
            "session's wall clock on MySQL, UTC's on Dremio. Each renders the wall "
            "clock itself: the current instant read in the zone, or the session's "
            "local clock (``LOCALTIMESTAMP``, BigQuery's ``CURRENT_DATETIME()``, "
            "MySQL's ``NOW(6)``) when the model sets no zone."
        ),
        examples=(
            # No constant value, so pinned by composition, as current_date().
            FunctionExample("date_diff('day', current_timestamp(), current_timestamp())", 0),
        ),
    ),
    FunctionSpec(
        name="current_time",
        signature="current_time()",
        group=GROUP_DATETIME,
        min_args=0,
        max_args=0,
        result_type="time",
        summary=(
            "The time of day now: the clock of ``current_timestamp()``, in the "
            "model's ``queryTimezone`` where it sets one, else per the database "
            "session."
        ),
        semantics=(
            "The time part of ``current_timestamp()``. ClickHouse and Databricks "
            "have no time type, and OBML's ``time`` is text there, so it is "
            "``'HH:MM:SS'`` text, to the second, on those two."
        ),
        examples=(FunctionExample("CASE WHEN current_time() IS NULL THEN 0 ELSE 1 END", 1),),
    ),
)


_JSON_FUNCTIONS: tuple[FunctionSpec, ...] = (
    FunctionSpec(
        name="json_value",
        signature="json_value(x, path)",
        group=GROUP_JSON,
        min_args=2,
        max_args=2,
        result_type="string",
        path_argument=1,
        summary="The scalar at *path* in JSON document *x*, as a string.",
        semantics=(
            "*path* is a literal JSONPath limited to object member access and "
            "array subscripts: ``$.a``, ``$.a.b``, ``$.a[0]``. The result is the "
            "scalar rendered as a string, so ``1`` comes back as ``'1'``; an "
            "absent path is NULL, and so is a path resolving to an object or "
            "array rather than a scalar.\n\n"
            "Measured, not assumed. DuckDB's own ``JSON_VALUE`` returns the "
            "value still quoted (``'\"x\"'``), so it renders as "
            "``json_extract_string`` there. Postgres takes the segments as "
            "separate arguments and Snowflake takes them dotted without the "
            "``$``, which is why the path has to be a literal.\n\n"
            "ClickHouse is the one deviation from the NULL rule: it returns the "
            "empty string for an absent path, so the call is wrapped in "
            "``nullIf(..., '')``. That restores NULL for the common case but "
            "cannot distinguish an absent path from a genuine empty-string "
            "value - both come back NULL there. Databricks needs a guard too, "
            "spelled with ``schema_of_variant``: "
            "`try_variant_get(..., 'string')` was believed to decline a "
            "non-scalar and was measured returning the serialized JSON like "
            "the rest. Dremio alone needs none, taking the rule from "
            "`TRY_CONVERT_FROM(x AS ROW(...))`, whose innermost VARCHAR will "
            "not accept an object or an array. Dremio's row type is built from "
            "the path at compile time, which is another thing the literal-path "
            "rule buys."
        ),
        examples=(
            FunctionExample("""json_value('{"a": "x"}', '$.a')""", "x"),
            FunctionExample("""json_value('{"o": {"b": "y"}}', '$.o.b')""", "y"),
            FunctionExample("""json_value('{"n": 1}', '$.n')""", "1"),
            FunctionExample("""json_value('{"a": "x"}', '$.zz')""", None),
            # The object/array rule is the one the engines disagree on, so it
            # is pinned by example on every one of them rather than asserted.
            FunctionExample("""json_value('{"o": {"b": "y"}}', '$.o')""", None),
            FunctionExample("""json_value('{"arr": ["z"]}', '$.arr')""", None),
            FunctionExample("""json_value('{"arr": ["z"]}', '$.arr[0]')""", "z"),
            # A member named for a reserved word. Dremio is the one dialect
            # that puts path segments in identifier position, where `select`
            # is a parse error unquoted; everywhere else the path rides inside
            # a string literal and this is unremarkable.
            FunctionExample("""json_value('{"select": "x"}', '$.select')""", "x"),
        ),
    ),
)


FUNCTION_CATALOG: dict[str, FunctionSpec] = {
    spec.name: spec
    for spec in (
        *_STRING_FUNCTIONS,
        *_NUMERIC_FUNCTIONS,
        *_CONDITIONAL_FUNCTIONS,
        *_DATETIME_FUNCTIONS,
        *_JSON_FUNCTIONS,
    )
}
"""Every catalog entry, keyed by its canonical (lowercase) name."""


def markdown_prose(text: str) -> str:
    """The catalog's prose reads as a Python docstring, where ``x`` is code.

    Every surface that publishes it — the JSON reference endpoint, the OBML
    markdown reference — is read as markdown, where the doubled backticks are
    literal characters. Converted once here so the two cannot disagree.
    """
    return text.replace("``", "`")


def lookup_function(name: str) -> FunctionSpec | None:
    """The catalog entry *name* refers to, or ``None`` if it is not in the catalog.

    Case-insensitive: OBML expressions are written both ``SUBSTRING(...)`` and
    ``substring(...)``, and SQL treats the two as one function.
    """
    return FUNCTION_CATALOG.get(name.lower())


def catalog_names() -> list[str]:
    """Canonical names, sorted — for error hints and the reference surface."""
    return sorted(FUNCTION_CATALOG)
