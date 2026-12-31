# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ClickHouse dialect implementation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal

from orionbelt.ast.nodes import (
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    Literal,
    Moment,
    MomentClock,
    OrderByItem,
    PeriodOffset,
    RawSQL,
    Select,
    UnaryOp,
    Unnest,
    UtcMoment,
    WindowFunction,
)
from orionbelt.dialect.base import (
    CrossColumnOrderNotSupportedError,
    Dialect,
    DialectCapabilities,
    _cast_target_of,
    _json_path_of,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import SUB_DAY_GRAINS, TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

#: Ends a statement with an outer join: an unmatched row reads NULL, as on
#: every engine.
STATEMENT_SETTINGS = "SETTINGS join_use_nulls = 1"

# A 128- or 256-bit integer type, also inside ``Nullable(...)`` or
# ``LowCardinality(...)``: a key map's key has no common type with it.
_WIDE_INTEGER = re.compile(r"\bU?Int(128|256)\b", re.IGNORECASE)

# Every outer join the compiler writes, through the AST or as raw SQL. A
# ``LEFT ARRAY JOIN`` (an outer unnest) is not one: the setting leaves it be.
_OUTER_JOIN = re.compile(r"\b(?:LEFT|RIGHT|FULL)\s+(?:OUTER\s+)?JOIN\b", re.IGNORECASE)

# What the join words may appear in without being a join: a string (quotes
# doubled or backslash-escaped), a quoted name, a comment. Matched left to
# right, so a quote inside one of them does not start another.
_NOT_SQL = re.compile(
    r"'(?:[^'\\]|\\.|'')*'"
    r'|"(?:[^"]|"")*"'
    r"|`(?:[^`]|``)*`"
    r"|--[^\n]*"
    r"|/\*.*?\*/",
    re.DOTALL,
)


def _floor_second(value: Expr) -> Expr:
    """*value*, a timestamp, as a ``DateTime64`` floored to its whole second.

    ``toStartOfSecond`` floors a timestamp before 1970 exactly but takes only a
    ``DateTime64``. Adding zero microseconds makes a ``DateTime`` one and
    leaves a finer ``DateTime64`` at its own scale; ``toDateTime64(x, 6)``
    would round a nanosecond one up. A date is refused here, as
    ``date_trunc('hour', <date>)`` always was: widening it with zero seconds
    made a ``Date`` a ``DateTime``, which ends in 2106, and 2140-01-01 read
    2003-11-24.
    """
    widened = BinaryOp(
        left=value,
        op="+",
        right=FunctionCall(name="toIntervalMicrosecond", args=[Literal.number(0)]),
    )
    return FunctionCall(name="toStartOfSecond", args=[widened])


def _midnight(value: Expr) -> Expr:
    """The start of *value*'s day as a ``DateTime64``, for a date or a timestamp.

    The day is ``toDate32``'s, which is exact whatever the type. Converting a
    ``Date`` to a timestamp directly is not: through ``DateTime`` it wraps
    after 2106 (2140-01-01 read 2003-11-24), and ``toDateTime64`` read
    1970-01-01, a non-nullable ``Date``'s default, as 1970-01-02 on a server
    east of UTC. Midnight is in *value*'s own zone, which ``timeZoneOf`` reads
    from a type and not a value, so that conversion's value does not matter:
    it gives a date the server's zone, as a ``DateTime`` has, and drops a
    ``LowCardinality`` wrapper, which ``timeZoneOf`` refuses. ``ifNull`` gives
    a bare ``NULL`` (``Nullable(Nothing)``, also refused) the server's zone, so
    ``date_trunc('day', NULL)`` is ``NULL``.
    """
    typed = FunctionCall(name="toDateTime64", args=[value, Literal.number(0)])
    zone = FunctionCall(
        name="timeZoneOf",
        args=[
            FunctionCall(
                name="ifNull",
                args=[
                    typed,
                    FunctionCall(name="toDateTime64", args=[Literal.number(0), Literal.number(0)]),
                ],
            )
        ],
    )
    return FunctionCall(
        name="toDateTime64",
        args=[FunctionCall(name="toDate32", args=[value]), Literal.number(0), zone],
    )


def _truncate(value: Expr, unit: str) -> Expr:
    """*value* floored to the start of *unit*, before 1970 as after.

    The ``toStartOf*`` family answers ``Date`` / ``DateTime`` unless a setting
    says otherwise, and both start in 1970: ``toStartOfMonth`` read 1960-02-15
    as 1970-01-01, ``toDate`` as 2139-07-22 and ``toStartOfHour`` a 1960
    timestamp as 2096. ``dateTrunc`` keeps ``Date32`` / ``DateTime64``, but
    over a timestamp before 1970 with a fraction of a second it rounds up, so
    1959-12-31 23:59:59.987 was in 1960. So a date grain truncates the
    ``Date32`` day, which ``toDate32`` floors exactly, and a time grain the
    whole second (:func:`_floor_second`). Measured on ClickHouse 26.7.
    """
    if unit in ("hour", "minute", "second"):
        second = _floor_second(value)
        if unit == "second":
            return second
        return FunctionCall(name="dateTrunc", args=[Literal.string(unit), second])
    day = FunctionCall(name="toDate32", args=[value])
    if unit == "day":
        return day
    return FunctionCall(name="dateTrunc", args=[Literal.string(unit), day])


#: Aggregates whose result is numeric however their argument is typed, named as
#: the compiler builds them - the canonical ``AggregationType`` spelling, not
#: this dialect's rendering of it, which is applied further down.
_NUMERIC_AGGREGATES: frozenset[str] = frozenset(
    {
        "SUM",
        "COUNT",
        "AVG",
        "STDDEV",
        "STDDEV_POP",
        "VARIANCE",
        "VAR_POP",
        "CORR",
        "COVAR_POP",
        "COVAR_SAMP",
    }
)

#: Window functions that count rather than carry a value, so their result is an
#: integer whatever they are ordered over. ClickHouse types all four as UInt64,
#: and ``CAST(toUInt64(4000000000) AS Nullable(Int32))`` is -294967296 there, so
#: they are the same overflow class as an aggregate and need the same guard.
_NUMERIC_WINDOW_FUNCTIONS: frozenset[str] = frozenset(
    {"RANK", "DENSE_RANK", "ROW_NUMBER", "NTILE", "PERCENT_RANK", "CUME_DIST"}
)

#: Functions that are numeric when the arguments they can return are. COALESCE
#: is the one that matters: ``measure.defaultValue`` wraps the aggregate in it,
#: which is how a guarded SUM stopped being guarded (#356 review).
_NUMERIC_IF_ARGS_ARE: frozenset[str] = frozenset(
    {
        "COALESCE",
        "IFNULL",
        "NULLIF",
        "GREATEST",
        "LEAST",
        "ROUND",
        "ABS",
        "TRUNCATE",
        "FLOOR",
        "CEIL",
    }
)

#: Arithmetic on numbers is a number. Comparison and logic are not, and a
#: string concatenation shares ``+`` on no dialect this project targets.
_ARITHMETIC_OPS: frozenset[str] = frozenset({"+", "-", "*", "/", "%"})


def _is_numeric_expr(expr: Expr) -> bool:
    """``True`` only when *expr* can be shown to produce a number.

    The compiler models no types over expression bodies, so this reads what the
    AST already says and refuses to guess. Unknown is ``False``, which leaves
    the plain ``CAST`` and the behaviour this dialect has always had.

    Recursive because the planner wraps a measure before it is cast, and each
    wrapper hid the aggregate from an earlier version of this check: a
    ``defaultValue`` puts ``COALESCE(SUM(x), 0)`` there, ``total: true`` puts a
    window around it, and a derived metric puts it inside arithmetic. Matching
    only the outermost node meant each of those silently fell back to the
    unguarded cast.
    """
    match expr:
        case Literal(value=value):
            # bool is an int in Python and is not a number to ClickHouse.
            return isinstance(value, int | float | Decimal) and not isinstance(value, bool)
        case ColumnRef(abstract_type=abstract_type):
            # Recorded where the name was resolved against the model, in either
            # declaration form. A ref invented for a CTE alias has none, and
            # unknown keeps the plain CAST.
            return abstract_type in _NUMERIC_ABSTRACT_TYPES
        case UnaryOp(op="-", operand=operand):
            return _is_numeric_expr(operand)
        case BinaryOp(op=op, left=left, right=right) if op in _ARITHMETIC_OPS:
            return _is_numeric_expr(left) and _is_numeric_expr(right)
        case Cast(type_name=type_name):
            resolved = type_name.upper()
            return bool(_INT_TYPE_RE.match(type_name)) or resolved.startswith(
                ("DECIMAL", "FLOAT", "NULLABLE(DECIMAL", "NULLABLE(FLOAT", "NULLABLE(INT")
            )
        case WindowFunction(func_name=func_name, args=args):
            return _is_numeric_call(func_name, args)
        case CaseExpr(when_clauses=when_clauses, else_clause=else_clause):
            results = [result for _, result in when_clauses]
            if else_clause is not None:
                results.append(else_clause)
            return bool(results) and all(_is_numeric_expr(r) for r in results)
        case FunctionCall(name=name, args=args):
            return _is_numeric_call(name, args)
    return False


def _is_numeric_call(name: str, args: list[Expr]) -> bool:
    """``True`` when a call by this name and these arguments produces a number."""
    upper = name.upper()
    if upper in _NUMERIC_AGGREGATES or upper in _NUMERIC_WINDOW_FUNCTIONS:
        return True
    if upper in _TYPE_PRESERVING_CALLS:
        # The value comes from the first argument, so it is numeric exactly when
        # that is. Knowable only where the column carried its declared type into
        # the AST, which is ``ColumnRef.abstract_type``, in either declaration
        # form. Only the first argument
        # is read: ``LAG(x, 1, 0)`` carries an offset and a default after it,
        # and neither says anything about the type of the result.
        return bool(args) and _is_numeric_expr(args[0])
    if upper in _NUMERIC_IF_ARGS_ARE:
        return bool(args) and all(_is_numeric_expr(a) for a in args)
    return False


#: Calls that hand back one of their argument's values, so their result is
#: numeric exactly when the argument is. The offsetting window functions belong
#: here for the same reason the selecting aggregates do: ``LAG`` returns a value
#: of the column it reads, where ``RANK`` counts rows and is an integer whatever
#: it is ordered over.
_TYPE_PRESERVING_CALLS: frozenset[str] = frozenset(
    {
        "MIN",
        "MAX",
        "ANY_VALUE",
        "MEDIAN",
        "PERCENTILE_CONT",
        "PERCENTILE_DISC",
        "FIRST",
        "LAST",
        "MODE",
        "LAG",
        "LEAD",
        "FIRST_VALUE",
        "LAST_VALUE",
    }
)

#: OBML abstract types that are numbers. ``trunc`` takes these and none of the
#: other types a column can declare.
_NUMERIC_ABSTRACT_TYPES: frozenset[str] = frozenset({"int", "float", "decimal"})


#: Integer cast targets this dialect renders. ``accurateCast`` is used for these
#: rather than ``CAST`` because ``CAST`` saturates on overflow (#356).
_INT_TYPE_RE = re.compile(r"^\s*U?Int(?:8|16|32|64|128|256)\s*$", re.IGNORECASE)

#: A decimal cast target's width. Case-insensitive, and both spellings the
#: engine takes: ``Decimal(P, S)`` names its own precision, while the fixed
#: ``Decimal32/64/128/256(S)`` carry theirs in the name.
_DECIMAL_TYPE_RE = re.compile(
    r"Decimal(32|64|128|256)?\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", re.IGNORECASE
)

#: The precision each fixed-width decimal alias stands for.
_DECIMAL_ALIAS_PRECISION: dict[str, int] = {"32": 9, "64": 18, "128": 38, "256": 76}


def _decimal_width(sql_type: str) -> tuple[int, int] | None:
    """The ``(precision, scale)`` *sql_type* declares, or ``None``.

    ``None`` for anything this cannot read - including a decimal spelled some
    way not listed above - because the pre-round below has to know the target's
    own width, and a guess would round to a scale the cast does not have.
    """
    match = _DECIMAL_TYPE_RE.search(sql_type)
    if match is None:
        return None
    alias, first, second = match.group(1), int(match.group(2)), match.group(3)
    if alias is not None:
        # ``Decimal256(20)`` names the scale; the precision is the alias width.
        return _DECIMAL_ALIAS_PRECISION[alias], first
    if second is None:
        return None
    return first, int(second)


@DialectRegistry.register
class ClickHouseDialect(Dialect):
    """ClickHouse dialect — custom date functions, aggregation differences."""

    _MAX_DECIMAL_PRECISION: int = 76

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "Int64",
        "integer": "Int32",
        "double": "Float64",
        # Date32, not Date: Date holds 1970 to 2149 and a cast of an older
        # Date32 into it wraps silently (1960-01-01 read 2139-06-07).
        "date": "Date32",
        "timestamp": "DateTime64(3)",
        "time": "String",
        "string": "String",
        "boolean": "Bool",
    }

    unions_resolve_leg_types = False
    booleans_as_integers = True
    key_injection_max_keys = 10_000
    #: 5 million groups by key in 0.28 s, joining a map in 0.24-0.32 s: the
    #: leg shrinks to a row per group.
    pushes_key_maps = True
    max_statement_bytes = 256 * 1024
    nulls_last_descending = True

    def render_unnest(self, node: Unnest) -> str:
        """``ARRAY JOIN``, which is its own clause rather than a join.

        No ``ON``, and the keyword order is ``LEFT ARRAY JOIN`` rather than
        ``ARRAY LEFT JOIN``. Measured: the outer form keeps a parent whose array
        is empty but fills the child with the type's **default** rather than
        NULL - `''` for a String - which is the same behaviour
        ``DataObjectJoin.required`` already documents for an unmatched row here.
        """
        prefix = "LEFT ARRAY JOIN" if node.outer else "ARRAY JOIN"
        return f"{prefix} {self.unnest_path(node)} AS {self.quote_identifier(node.alias)}"

    def join_condition(self, on: Expr) -> Expr:
        """Each NULL-safe match in an ``AND`` chain as ``isNotDistinctFrom``.

        The wrappers that join a CTE back to the query grain spell a NULL-safe
        match ``a = b OR (a IS NULL AND b IS NULL)``, which every engine reads.
        ClickHouse reads it on the first join, but from the second ``LEFT JOIN``
        of a chain it answers "Cannot determine join keys in JOIN ON expression
        and(isNull(..), isNull(..))" (measured on 26.7). ``isNotDistinctFrom``
        is the same match, and a join key on every join of the chain.
        """
        match on:
            case BinaryOp(left=left, op="AND", right=right):
                return BinaryOp(self.join_condition(left), "AND", self.join_condition(right))
            case BinaryOp(
                left=BinaryOp(left=a, op="=", right=b),
                op="OR",
                right=BinaryOp(
                    left=IsNull(expr=a_null, negated=False),
                    op="AND",
                    right=IsNull(expr=b_null, negated=False),
                ),
            ) if a == a_null and b == b_null:
                return FunctionCall(name="isNotDistinctFrom", args=[a, b])
        return on

    def exact_integer_sum(self, arg: Expr) -> Expr | None:
        """``SUM`` over Int64 accumulates in Int64 here, and wraps.

        The same overflow ``exact_integer_avg`` below already dodges inside its
        own rewrite, reached by the plainer road: measured, two rows of
        9000000000000000000 summed to -446744073709551616, a negative total
        from two positive rows, and ``sumWithOverflow`` returns the same. So
        does an outer ``CAST(SUM(x) AS Decimal(38, 0))``, because by then the
        accumulator has already wrapped. Casting the **argument** returns
        18000000000000000000.

        Every other engine either answers exactly or refuses; this is the only
        one that hands back a plausible wrong number, which is why it is the
        only override (#338).

        The result type moves with it, to ``PORTABLE_DECIMAL_PRECISION`` rather
        than this engine's own 76: a total the rewrite lets through should be
        one every supported engine could carry. That is decided by
        ``integer_sum_is_widened`` rather than returned here, so it holds
        inside a wrapper too, where no aggregate is visible to key on.
        """
        return FunctionCall(
            name="SUM", args=[FunctionCall(name="toDecimal128", args=[arg, Literal.number(0)])]
        )

    def exact_square(self, arg: Expr, scale: int) -> Expr | None:
        """``toDecimal256``: 76 digits, and a product keeps both operands' places.

        ``toDecimal256`` rather than ``CAST``, which refuses NULL on a column
        that is not Nullable; an Int64 or a Decimal of *scale* places converts
        exactly.
        """
        if scale > 38:
            return None
        wide = FunctionCall(name="toDecimal256", args=[arg, Literal.number(scale)])
        return BinaryOp(left=wide, op="*", right=wide)

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """ClickHouse needs its own function, and two guards around it.

        ``avg`` returns Float64, and ordinary ``/`` on Decimals is no help
        either - it preserves the operand scale and pre-scales the numerator,
        which is the overflow ``render_decimal_division_sql`` below exists to
        dodge. ``divideDecimal(a, b, scale)`` is exact, measured, and handles
        negatives correctly.

        The two guards are both cases where a plain ``AVG`` answers and a naive
        rewrite does not:

        **The cast goes inside the SUM.** ``SUM`` over Int64 accumulates in
        Int64 and wraps: two rows of 9000000000000000000 summed to
        -446744073709551616, so ``toDecimal128(SUM(x), 0)`` was widening a
        number that had already overflowed. ``SUM(toDecimal128(x, 0))``
        accumulates in 128 bits and returns 18000000000000000000.

        **An empty group is not a division.** ``divideDecimal`` by a count of
        zero raises ILLEGAL_DIVISION where ``AVG`` returns NULL, which a
        multi-fact plan hits routinely: a group carrying only another fact's
        rows has no values for this measure at all.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        widened = FunctionCall(name="toDecimal128", args=[arg, Literal.number(0)])
        return self._divided_average(FunctionCall(name="SUM", args=[widened]), arg, obml_type)

    def equality_key(
        self, column: Expr, abstract_type: str, *, counted: bool
    ) -> tuple[Expr, str] | None:
        """A counted float as its text, which keeps ``-0`` apart from ``0``.

        ClickHouse groups and counts a float by its bits: ``0.0`` and ``-0.0``
        are two values to its ``GROUP BY`` and ``COUNT(DISTINCT)``, and so are
        ``nan`` and ``-nan``; DuckDB makes one of each. ``toString`` tells
        them apart exactly as ``COUNT(DISTINCT)`` does, measured, so a count
        of distinct values counts the leg's text. A dimension keeps its value:
        it is shown, and DuckDB groups ``0.0`` and ``-0.0`` together whatever
        a leg returns, so there the combine step still makes one group.
        """
        if not counted or abstract_type != "float":
            return None
        return FunctionCall(name="toString", args=[column]), "string"

    def wrap_leg(self, sql: str, projection: list[tuple[str, Expr]], alias: str) -> str:
        """The leg wrapped, with its ``SETTINGS`` clause kept on the whole statement."""
        settings = f"\n{STATEMENT_SETTINGS}"
        inner = sql.removesuffix(settings)
        wrapped = super().wrap_leg(inner, projection, alias)
        return f"{wrapped}{settings}" if inner != sql else wrapped

    def key_map(self, key: str, ordinal: str, pairs: Sequence[tuple[int, int]]) -> str:
        """The ``values`` table function, its columns named and typed by its structure.

        The key is a ``Decimal(38, 0)``, which a join compares with a key of
        any integer type up to 64 bits, unsigned or not, ``Nullable`` or
        ``LowCardinality``, and of any decimal type: ClickHouse refuses a join
        of two types without a common one, and ``Int64`` has none with
        ``UInt64``, ``Int128`` none with a decimal. Measured over 5 million
        rows, as fast as ``Int64``. Only a 128- or 256-bit integer has none
        with it (:meth:`maps_key`).
        """
        rows = ", ".join(f"({k}, {n})" for k, n in pairs)
        return f"(SELECT * FROM values('{key} Decimal(38, 0), {ordinal} UInt32', {rows}))"

    def maps_key(self, sql_type: str | None) -> bool:
        """Not a key declared a 128- or 256-bit integer (``UInt128``, ``Int256``, ...)."""
        return sql_type is None or _WIDE_INTEGER.search(sql_type) is None

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """The integer route over a ``Decimal256`` sum at the column's own scale.

        ``avg`` of a decimal is Float64 here: 12345678901234.565 came back .56,
        and 9999999999999999.99 as 1E+16. Summed as ``Decimal256`` and divided
        with ``divideDecimal``, both are exact, measured.

        Each value is multiplied by a ``Decimal256`` one at scale 0, which
        widens it at its own scale whatever that is: converting to a fixed
        scale truncated every value with more places (two values of 40 places
        summing to 0.005 averaged to 0.002), and left a wide integer part too
        little room (10^40 from a ``Decimal(50, 2)`` wrapped). The total then
        has 76 digits less its scale: 38 integer digits to spare over any
        ``Decimal`` of up to 38. A wider column fills them as ClickHouse's own
        ``sum`` and ``avg`` do, which wrap at the same point (200 rows of 4
        in a ``Decimal(76, 74)`` average -1.79 either way), so one whose
        declared precision leaves fewer than 18 digits of room - 10^18 rows -
        keeps ``AVG``; an undeclared one is summed as ClickHouse sums it.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        if source_type is not None and (
            source_type.precision + self._ROW_DIGITS > self._DECIMAL256_MAX_PRECISION
        ):
            return None
        widened = BinaryOp(
            left=arg,
            op="*",
            right=FunctionCall(name="toDecimal256", args=[Literal.number(1), Literal.number(0)]),
        )
        return self._divided_average(FunctionCall(name="SUM", args=[widened]), arg, obml_type)

    #: The most digits a ClickHouse decimal holds, ``Decimal256``'s.
    _DECIMAL256_MAX_PRECISION = 76

    #: The digits a total is given past its values': room for 10^18 rows.
    _ROW_DIGITS = 18

    #: How many places past the result ``divideDecimal`` divides to.
    _EXTRA_PLACES = 2

    def _divided_average(self, total: Expr, arg: Expr, obml_type: DecimalType) -> Expr | None:
        """``divideDecimal(total, COUNT(x))``, two places past the result.

        ``divideDecimal`` truncates, so 1, 2 and 2 averaged at two places to
        1.66. Dividing further and letting the cast round it - the cast rounds
        a decimal half away from zero - gives 1.67: a quotient truncated past
        the result rounds as the exact one does.

        Two places, not one, because ``divideDecimal`` (ClickHouse 26.7)
        returns 0 when the dividend is below ten units of the result scale:
        3 / 1 at scale 0 and 0.000009 / 1 at scale 6 both gave 0, 0.00002 / 1
        at scale 6 gave 0.00002. One place past the result, a single row of
        0.005 averaged to 0.00; two places past it, a total that small
        averages below 0.1 of a unit, which rounds to 0 in any case.

        The quotient is ``Decimal(76, scale + 2)``, so a result precision
        past 74 leaves its integer digits no room and keeps ``AVG``.
        """
        if obml_type.precision + self._EXTRA_PLACES > self._DECIMAL256_MAX_PRECISION:
            return None
        zero = Literal.number(0)
        count: Expr = FunctionCall(name="COUNT", args=[arg])
        quotient: Expr = FunctionCall(
            name="divideDecimal",
            args=[
                total,
                FunctionCall(name="toDecimal256", args=[count, zero]),
                Literal.number(obml_type.scale + self._EXTRA_PLACES),
            ],
        )
        return FunctionCall(
            name="if",
            args=[BinaryOp(left=count, op="=", right=zero), Literal.null(), quotient],
        )

    def render_obml_type(self, obml_type: OBMLType) -> str:
        if isinstance(obml_type, DecimalType):
            p = min(obml_type.precision, self._MAX_DECIMAL_PRECISION)
            s = min(obml_type.scale, p)
            return f"Decimal({p}, {s})"
        return self._OBML_SIMPLE_TYPE_MAP.get(obml_type.name, obml_type.name.upper())

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "String",
        "json": "String",
        "int": "Int64",
        "float": "Float64",
        "decimal": "Decimal(38, 10)",
        "date": "Date",
        "time": "String",
        "time_tz": "String",
        "timestamp": "DateTime",
        "timestamp_tz": "DateTime",
        "boolean": "Bool",
    }

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """ClickHouse: two-part ``schema.code`` (OBML schema maps to CH database).

        An omitted schema collapses to the bare table rather than an empty
        quoted component, so the reference resolves against the connection's
        search path. ``database`` is not part of the name on this dialect, so
        setting it without a schema is not ambiguous here.
        """
        if not schema:
            return self.quote_identifier(code)
        return f"{self.quote_identifier(schema)}.{self.quote_identifier(code)}"

    backslash_escapes_strings = True

    counts_distinct_tuples = True

    @property
    def name(self) -> str:
        return "clickhouse"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=True,
            supports_window_filters=False,
            supports_ilike=True,
            supports_group_by_all=True,
            supports_range_only_outer_join=False,
            # ClickHouse offers ``simpleLinearRegression(x, y)`` returning a
            # ``(k, b)`` tuple. Composing transparent ``REGR_SLOPE`` /
            # ``REGR_INTERCEPT`` would mean silently tuple-indexing — better
            # to reject and let the user opt in via a DERIVED metric.
            # ``measure`` is Databricks Metric View specific.
            unsupported_aggregations=["regr_slope", "regr_intercept", "measure"],
        )

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def compile(self, ast: Select) -> str:
        """The statement, reading NULL where a LEFT JOIN finds no row.

        ClickHouse's default (``join_use_nulls = 0``) fills an unmatched
        right-side column with its type's default instead: an order without a
        customer was in a region ``''`` with a credit of 0, and ``Region is
        null`` dropped it. The setting is on the statement, so it holds for
        every join in it, CTEs included, and travels with the SQL.

        A ``readonly = 1`` user may not change a setting, so a statement
        without an outer join, which the setting does not affect, goes without
        it. With one, such a user needs ``join_use_nulls = 1`` in the profile
        (then the clause changes nothing and is accepted) or ``readonly = 2``;
        refusing is right there, as the join would read defaults otherwise.
        """
        sql = super().compile(ast)
        if not _OUTER_JOIN.search(_NOT_SQL.sub(" ", sql)):
            return sql
        return f"{sql}\n{STATEMENT_SETTINGS}"

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return _truncate(column, grain.value)

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """The catalog's ``date_trunc``, which ``DATE_TRUNC`` rounded up before 1970.

        A day stays a timestamp at midnight, as ``DATE_TRUNC('day', x)`` was,
        rather than the grain's ``Date32``: an expression may go on to treat it
        as one, and ``date_trunc('hour', date_trunc('day', x))`` failed over a
        ``Date32``.
        """
        if unit == "day":
            return self.compile_expr(_midnight(value))
        return self.compile_expr(_truncate(value, unit))

    def compile_group_by(self, group_by: list[Expr], grouping: str | None) -> str:
        """ClickHouse uses trailing-modifier form for ROLLUP / CUBE, not the
        ANSI ``GROUP BY ROLLUP(...)`` function form. Plain ``GROUP BY``
        (no modifier) delegates to the base implementation so the
        ``GROUP BY ALL`` capability flag applies uniformly.
        """
        if grouping == "rollup":
            groups = ", ".join(self.compile_expr(g) for g in group_by)
            return f"GROUP BY {groups} WITH ROLLUP"
        if grouping == "cube":
            groups = ", ".join(self.compile_expr(g) for g in group_by)
            return f"GROUP BY {groups} WITH CUBE"
        return super().compile_group_by(group_by, grouping)

    def names_grouped_in_having(self, grouped: Expr) -> bool:
        """A period cast to the type its dimension declares: grouped by the
        engine's own truncation, ``toDate32(x)`` for a day, and compared as the
        portable ``date_trunc``, ``toDateTime64(toDate32(x), ...)``, it is written
        in two ways, and ClickHouse finds ``x`` in neither grouping key. The
        column is cast to the same type, so it compares the same."""
        return isinstance(grouped, Cast)

    def _float_dividend(self, dividend_sql: str) -> str:
        """Divide in Float64: the one division ClickHouse can do for every
        operand without a silent wrong number.

        ClickHouse divides decimals at the dividend's scale (``Decimal(18, 2)
        / 3`` is 0.08), refuses a divisor with more places than its dividend,
        and computes ``a * 10^s / b`` (``s`` the divisor's scale) in the
        dividend's type without an overflow check. No fixed decimal type
        holds 38 places, large values and a quotient over a quotient within
        76 digits: ``Decimal(38, 14)`` on both sides gave -694,903,358.76 for
        100,000,000,000 / 3, and keeping 38 places wrapped
        ``(0.9 / 0.1) / 0.1``. ``divideDecimal`` is exact and checked, but
        measured some 2,000 times slower than ``/``.

        A Float64 quotient is right to about 16 significant digits for any
        magnitude and any scale, and the metric's declared type rounds it
        (DuckDB divides decimals in DOUBLE too). An integer over an integer
        is already a Float64 division on ClickHouse.
        """
        return f"toFloat64({dividend_sql})"

    def _render_decimal_division(self, left_sql: str, right_sql: str) -> str:
        """Divide in Float64, as the BinaryOp override does, where SQL is built
        as text (e.g. the PoP comparison CTE).
        """
        return f"{self._float_dividend(left_sql)} / {right_sql}"

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        """Divide in Float64; see :meth:`_float_dividend`.

        Returns the SQL fragment *without* an outer ``(...)`` wrap -
        the dispatcher in ``compile_expr`` adds one only when the
        surrounding precedence requires it (v2.7.4 #79).
        """
        if op == "/":
            # toFloat64(...) is an atom, and the divisor goes through NULLIF,
            # so neither needs a parent precedence. A zero divisor is NULL,
            # not inf (#319).
            l_sql = self._float_dividend(self.compile_expr(left))
            r_sql = self.compile_expr(right)
            return f"{l_sql} / {self.guard_zero_divisor(right, r_sql)}"
        return super()._compile_binary_op(left, op, right)

    def _compile_cast(self, inner: Expr, type_name: str, *, source_exact: bool = False) -> str:
        """ClickHouse: wrap target type in ``Nullable(...)`` and round to
        the target Decimal scale before casting.

        Two ClickHouse-specific quirks the wrapping handles:

        * Base types are non-nullable by default; CFL UNION-ALL legs and
          outer aggregations over empty groups need ``Nullable(...)`` to
          accept ``NULL`` without raising.
        * ``CAST(x AS Decimal(P, S))`` *truncates* the input (e.g.
          ``CAST(4323.99 AS Decimal(18, 0)) → 4323``), which diverges
          from DuckDB / Postgres / MySQL whose decimal CAST rounds. To
          align cross-vendor rounding (and stay consistent with the
          metric's declared precision), pre-round the inner expression
          to the target scale before casting.
        """
        if self._is_fractional_timestamp_literal(inner, type_name):
            # DateTime holds whole seconds and drops the fraction of
            # '00:00:00.9'; DateTime64(6) keeps the microseconds.
            return f"CAST({self.compile_expr(inner)} AS Nullable(DateTime64(6)))"
        resolved_type = self._resolve_type_name(type_name)
        nullable = resolved_type
        if not nullable.startswith("Nullable("):
            nullable = f"Nullable({resolved_type})"
        inner_sql = self.compile_expr(inner)
        # Detect a decimal target and round to its scale first. A NULL literal
        # is exempt: rounding it is a no-op - measured, ``round(NULL, 20)`` is
        # NULL typed ``Nullable(Nothing)`` and casts cleanly - and every CFL
        # NULL pad carries a decimal type, so the rule as written put
        # ``round(NULL, 20)`` in every union leg for nothing. A decimal spelled
        # some way :func:`_decimal_width` cannot read is cast as it stands: the
        # pre-round needs the target's own scale, and no other branch below
        # claims a decimal.
        is_null_literal = isinstance(inner, Literal) and inner.value is None
        width = None if is_null_literal else _decimal_width(resolved_type)
        if width is not None and source_exact:
            # No float can reach this cast, so the text route has nothing to
            # recover and the plain round is already exact. This is most of the
            # length of a generated statement on this engine: measured over the
            # TPC-DS set, 20 of 39 conversions are a SUM over a column the model
            # declares with an exact width.
            inner_sql = f"round({inner_sql}, {width[1]})"
        elif width is not None:
            inner_sql = self._exact_decimal_round(inner_sql, *width, or_null=False)
        elif (
            not isinstance(inner, Literal)
            and _is_numeric_expr(inner)
            and _INT_TYPE_RE.match(resolved_type)
        ):
            # An integer CAST here neither raises nor holds the value (#356): a
            # true 4000000000 wraps to -294967296 from an integer source and
            # saturates to 2147483647 from a Float64 one. ``accurateCast``
            # raises. It will not take a fraction, so the value is truncated
            # first, which is what the plain CAST already did to it.
            #
            # Scoped to aggregates that are numeric whatever they are given,
            # and that is the whole of what makes it safe. ``trunc`` refuses a
            # String, and ``toString`` - the other intermediate tried here -
            # turns a Bool into 'true' and a Date into '2026-08-15', so both
            # reshape a cast this dialect answers today. Neither can be
            # distinguished from a numeric one at compile time, because the
            # compiler models no types over expression bodies. What *can* be
            # read off the AST is the aggregate: SUM, COUNT and AVG are
            # numeric however their argument is typed, as are the statistical
            # ones, while MIN, MAX, ``any``, MEDIAN and the LISTAGG rewrite
            # carry their input's type through and are left alone.
            #
            # A bare literal is exempt: it cannot overflow at run time, and
            # every CFL count pad is one, so guarding it wrapped ``1`` in two
            # calls for nothing. It still counts as numeric *inside* the
            # predicate, which is what lets ``COALESCE(SUM(x), 0)`` qualify.
            #
            # The residue is deliberate and narrow: MIN or MAX over a column
            # wider than the declared target still wraps. Closing it needs the
            # source type threaded into ``cast_to_obml_type``, which is a
            # change to eight call sites and a separate piece of work.
            return f"accurateCast(trunc({inner_sql}), '{nullable}')"
        return f"CAST({inner_sql} AS {nullable})"

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        # ClickHouse uses toType functions for common casts
        type_map: dict[str, str] = {
            "INT": "toInt64",
            "INTEGER": "toInt64",
            "FLOAT": "toFloat64",
            "STRING": "toString",
            "DATE": "toDate",
        }
        func_name = type_map.get(target_type.upper())
        if func_name:
            return FunctionCall(name=func_name, args=[expr])
        return Cast(expr=expr, type_name=target_type)

    _FUNCTION_NAME_MAP: dict[str, str] = {"ANY_VALUE": "any"}

    def _map_function_name(self, name: str) -> str:
        return self._FUNCTION_NAME_MAP.get(name.upper(), name)

    #: Each statistical aggregate as ClickHouse's numerically stable function,
    #: and the fewest values it is defined over. The plain ``varSamp`` family
    #: subtracts sums of squares, which cancel: measured over 10^9 + 0..9,
    #: ``varSamp`` and ``stddevPop`` answered 0 where ``varSampStable`` and
    #: ``stddevPopStable`` answer 9.17 and 2.87, and ``covarSamp`` and ``corr``
    #: of two such columns 0 and nan where the stable ones answer 18.5 and 0.99.
    _STATISTICS: dict[str, tuple[str, int]] = {
        "STDDEV": ("stddevSampStable", 2),
        "STDDEV_SAMP": ("stddevSampStable", 2),
        "STDDEV_POP": ("stddevPopStable", 1),
        "VARIANCE": ("varSampStable", 2),
        "VAR_SAMP": ("varSampStable", 2),
        "VAR_POP": ("varPopStable", 1),
        "COVAR_SAMP": ("covarSampStable", 2),
        "COVAR_POP": ("covarPopStable", 1),
        "CORR": ("corrStable", 2),
    }

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """ClickHouse: the stable function, NULL where the statistic is undefined.

        Over fewer values than it needs the stable functions answer ``inf``
        (the plain ones ``nan``), where the SQL standard and the other engines
        answer NULL: a sample statistic over one value, a population one over
        none. A correlation is also undefined for a constant column, where
        ``corrStable`` answers ``nan``: it is NULL whenever it is not finite.
        """
        if name not in self._STATISTICS:
            return super()._compile_statistic(name, args, distinct=distinct)
        function, fewest = self._STATISTICS[name]
        values = [self.compile_expr(a) for a in args]
        joined = ", ".join(values)
        call = f"{function}(DISTINCT {joined})" if distinct else f"{function}({joined})"
        if name == "CORR":
            return f"if(isFinite({call}), {call}, NULL)"
        if distinct:
            count = f"count(DISTINCT {joined})"
        elif len(values) == 1:
            count = f"count({joined})"
        else:
            # A pair counts where both values are present, as the function
            # reads it: a row with either NULL is skipped.
            count = f"countIf({' AND '.join(f'isNotNull({v})' for v in values)})"
        return f"if({count} < {fewest}, NULL, {call})"

    # ``length`` counts bytes on ClickHouse (``length('äbcd')`` is 5), and
    # ``startsWith`` / ``endsWith`` are the camelCase-only spellings — unlike
    # ``substring`` or ``upper``, which have case-insensitive ANSI aliases.
    def _render_safe_number_cast(self, trimmed: str) -> str:
        """``toFloat64OrNull``: no ``TRY_CAST`` here, and the ``OrNull`` family
        is per target type. It reads a String, which is what the shared shape
        hands it, including the scientific notation a large float prints as.
        """
        return f"toFloat64OrNull({trimmed})"

    def _render_json_value(self, args: list[Expr]) -> str:
        """ClickHouse returns the empty string for an absent path, not NULL.

        Measured, not assumed. ``nullIf(..., '')`` restores the catalog's NULL
        rule for the common case, at the cost of not distinguishing an absent
        path from a genuine empty-string value: both come back NULL here.
        """
        doc = self.compile_expr(args[0])
        path = _json_path_of(args[1])
        return f"nullIf(JSON_VALUE({doc}, {self._quote_text(path)}), '')"

    #: The ``UTF8`` forms count characters; the plain ones count bytes, so
    #: ``substring('café', -1)`` was half of ``é`` and ``lpad('é', 3, '*')`` was
    #: ``'*é'`` (measured).
    _SCALAR_FUNCTION_NAMES: dict[str, str] = {
        "length": "lengthUTF8",
        "substring": "substringUTF8",
        "lpad": "leftPadUTF8",
        "rpad": "rightPadUTF8",
        "starts_with": "startsWith",
        "ends_with": "endsWith",
    }

    #: ClickHouse rounds ties to even for Float* and away from zero for
    #: Decimal*, so it takes the add-half-and-truncate shape too.
    _ROUND_TRUNCATE_FN = "truncate"

    #: Decimal256 carries 76 digits, wherever the point sits. At 76 places
    #: rounding is the identity and no half is needed, which is just as well:
    #: the half wants one place more than the count and 77 is out of range.
    _MAX_ROUND_DIGITS: int = 76

    #: Where a decimal target starts being stored in Int256, which is also
    #: where it starts to reach as wide as :meth:`_exact_decimal_round`'s own
    #: intermediate. Below it the target is an Int32, Int64 or Int128 and
    #: cannot hold a value that intermediate would refuse.
    _DECIMAL256_MIN_PRECISION: int = 39

    def _exact_decimal_round(
        self, inner_sql: str, precision: int, scale: int, *, or_null: bool
    ) -> str:
        """Round *inner_sql* to *scale* places without a float ever holding it.

        Rounding before the cast is what aligns this engine with the four whose
        decimal CAST rounds, but ``round`` answers a Float64 for a Float64 and
        ``CAST(Float64 AS Decimal)`` *truncates*. Rounding to the target scale
        and then truncating at that same scale is a no-op on the way down and a
        lost place on the way up: measured, ``CAST(round(2.55, 2) AS
        Decimal(18, 2))`` returned 2.54, because the Float64 nearest 2.55 sits
        just below it and the truncation kept the shortfall the round had
        already conceded.

        Converting through the value's own text is what fixes it. ClickHouse
        prints a Float64 as the shortest string that reads back as the same
        float, so ``toString`` recovers the decimal the value was written as,
        and the round then runs in Decimal256 where it is exact. Casting to a
        wide decimal instead was measured and rejected: ``CAST(Float64 AS
        Decimal(76, 3))`` carries the engine's own float drift into the digits
        it invents, turning 12345678901234567.89 into ...67.17 and 1e19 into
        10000000000000000000.48, where the text route answers
        12345678901234568.00 and 10000000000000000000.00 -- the value the
        Float64 actually holds.

        One place more than the target scale, because that is what rounding to
        the target scale needs to see, and no more than Decimal256 carries.

        That place is taken from the integer side, because Decimal256 is 76
        digits wherever the point sits, so the intermediate cannot be asked for
        it unless the target leaves a digit spare. Two cases follow, and between
        them no value the target can hold is refused on the way in:

        * ``decimal(76, s)`` has nothing spare, so the intermediate is the
          target's own scale, the round is the identity and the conversion
          truncates. That is the residual, and it is forced rather than chosen:
          at precision 76 the extra place and the target's full integer width
          cannot both exist, and no ClickHouse text conversion rounds -
          measured, ``toDecimal256``, ``toDecimal256OrNull``, ``CAST`` and
          ``accurateCast`` all truncate text at the target scale.
        * Below it the place exists, but only within the *declared* width. This
          engine's CAST holds one digit more than it declares - a 74-digit
          integer casts to ``Decimal(75, 2)``, which promises 73 - and that
          digit does not fit an intermediate at scale 3. So the rounded
          conversion falls back to one at the target's own scale, which reaches
          as wide as the target itself. The value is truncated rather than
          refused, which is the answer this engine gave before any of this
          wrapping existed.

        Both are the same arithmetic: the rounding reads one digit more than
        the value carries, and there are 76. A value that spends them all is
        truncated wherever it appears, so ``...000.555`` answers ``.56`` at 73
        integer digits and ``.55`` at 74. It reaches this only as text - no
        ClickHouse numeric type holds 77 significant digits, and a Float64 that
        large carries no third decimal to round.

        *or_null* picks the failure mode, which is the one thing the two cast
        paths do not share: OBML's ``cast()`` is specified to answer NULL for
        input it cannot read (#355), while an implicit cast over a declared
        type raises, as it did before this wrapping existed.
        """
        # Clamped the way ``render_obml_type`` clamps, and for the same reason:
        # the final cast is to the clamped type, so computing the intermediate
        # from the raw request describes a type that is never emitted. A
        # ``decimal(77, 2)`` asked for an intermediate at scale 1 and lost a
        # cent against a ``Decimal(76, 2)`` target; ``decimal(100, 2)`` asked
        # for scale -22, which ClickHouse rejects outright.
        precision = min(precision, self._MAX_DECIMAL_PRECISION)
        scale = min(scale, precision)
        integer_digits = precision - scale
        exact_scale = min(scale + 1, self._MAX_ROUND_DIGITS - integer_digits)
        to_decimal = "toDecimal256OrNull" if or_null else "toDecimal256"
        rounded = f"round({to_decimal}(toString({inner_sql}), {exact_scale}), {scale})"
        if exact_scale == scale or precision < self._DECIMAL256_MIN_PRECISION:
            # Nothing was borrowed from the integer side, so nothing can
            # overflow that the target would have held: at precision 76 the
            # intermediate is already the target's width, and below Int256 the
            # target is the narrower of the pair. Either way the fallback below
            # would be unreachable weight - and it lands on the CFL alignment
            # width, Decimal(76, 20), which every multi-fact query carries.
            return rounded
        # Both branches are Decimal256(scale), which is what makes the fallback
        # safe. Left at their own scales, ClickHouse resolves the pair to the
        # wider one and converting the fallback's value into it wraps to a
        # negative number - measured, and the reason an earlier ``coalesce``
        # shape was rejected. Casting the rounded branch back down is exact: it
        # already carries zero in the place it rounded away.
        rounded = f"round(toDecimal256OrNull(toString({inner_sql}), {exact_scale}), {scale})"
        return (
            f"ifNull(CAST({rounded} AS Nullable(Decimal256({scale}))), "
            f"{to_decimal}(toString({inner_sql}), {scale}))"
        )

    def _render_right(self, text_sql: str, count: int) -> str:
        """``rightUTF8``: ``right`` counts bytes."""
        return f"rightUTF8({text_sql}, {count})"

    def _render_left(self, text_sql: str, count_sql: str) -> str:
        """``leftUTF8``: ``left`` counts bytes."""
        return f"leftUTF8({text_sql}, {count_sql})"

    def _render_position(self, args: list[Expr]) -> str:
        """``positionUTF8(haystack, needle)``: the position in characters, as on
        every other engine. ``POSITION(needle IN haystack)`` is ClickHouse's
        ``position``, which counts bytes: ``position('Ä', 'äbcÄ')`` was 5 here
        and 4 elsewhere. Both match case; an empty needle is at 1."""
        needle = self.compile_expr(args[0])
        haystack = self.compile_expr(args[1])
        return f"positionUTF8({haystack}, {needle})"

    def _coerce_text_argument(self, expr: Expr) -> Expr:
        """Read a ``FixedString`` by value rather than by storage.

        ClickHouse is the one engine here with a fixed-width string type, and
        it pads to that width with NUL bytes that then count as content. A
        ``FixedString(50)`` holding 'Books' answers 50 to ``lengthUTF8``, comes
        back from ``upper`` still carrying 45 NULs, makes ``endsWith(x, 'ks')``
        **false**, and raises outright from ``replaceAll`` and
        ``splitByString``. Measured, 13 of the catalog's 15 string functions
        disagree with the same value held as a ``String``.

        That matters because it is how a real schema arrives: TPC-DS types its
        CHAR columns as ``FixedString``, following ClickHouse's own published
        DDL, so a model over one gets the padded answers.

        ``toString`` is exact and cheap: it strips the padding, is the identity
        on a ``String``, and carries ``Nullable`` and NULL through unchanged.
        """
        # RawSQL: re-wraps SQL this dialect just rendered, so the coercion sits
        # outside whatever spelling the argument itself compiled to.
        return RawSQL(sql=f"toString({self.compile_expr(expr)})")

    def _render_cast_call(self, args: list[Expr]) -> str:
        """``cast(x, 'decimal(p, s)')`` over an exact decimal, so the round is right.

        Two things this engine does differently, settled by one rewrite.

        Its ``round`` takes a **float's** ties to even, so 2.5 at scale 0 came
        back 2 and -2.5 came back -2 where the other seven engines said 3 and
        -3 - but it rounds a *Decimal's* ties away from zero, which is the rule
        the catalog pins (#355). Converting first is therefore the whole fix,
        and it is the same move the ``round`` entry makes on PostgreSQL: give
        the engine the type it already rounds correctly.

        And its pre-round refuses text outright. ``round('4.6', 2)`` raises
        ILLEGAL_TYPE_OF_ARGUMENT, so a cast over anything string-shaped - a
        ``json_value``, which is specified to return a string, most of all -
        did not compile to something the engine would run. ``toString`` is the
        identity on a String and exact on a number, and
        ``toDecimal256OrNull`` reads both, including the scientific notation a
        large float prints as. Measured: '4.605' rounds to 4.61 as it does
        everywhere else, 'abc' and '' come back NULL as they already did for
        this engine's own text conversions, and a value too large for the
        target still raises.

        One place more than the target scale, because that is what rounding to
        the target scale needs to see - and no more than Decimal256 carries,
        which is 76. At the ceiling the extra place cannot exist, and it is not
        wanted either: a value already at scale 76 is unchanged by rounding to
        76 places, so the intermediate is the target's own scale and the round
        is the identity. Asking for 77 is what ``decimal(76, 76)`` did, and
        ClickHouse answers it with ARGUMENT_OUT_OF_BOUND before the cast runs.
        """
        target = _cast_target_of(args[1])
        assert target is not None
        if not isinstance(target, DecimalType):
            return super()._render_cast_call(args)
        rounded = self._exact_decimal_round(
            self.compile_expr(args[0]), target.precision, target.scale, or_null=True
        )
        return f"CAST({rounded} AS Nullable({self.render_obml_type(target)}))"

    def _round_half_sql(self, half: str) -> str:
        """A bare ``0.005`` is a Float64 here, unlike MySQL, and adding one to a
        Decimal turns it into a Float64 - which is exactly how 2.25.0 lost
        12345678901234567.885 to 1.2345678901234568e16. Typing the half instead
        makes ClickHouse's own promotion do the work: ``Decimal + Decimal`` is
        a Decimal and ``Float64 + Decimal`` is a Float64, so one expression
        preserves whichever type it is handed.

        Known limit, and there is no expression that avoids it. Adding a half
        of scale n+1 promotes a Decimal256 to Decimal(76, n+1), so a value with
        more than 76-(n+1) integer digits wraps - silently, returning a
        sign-flipped number rather than raising. Guarding it is not possible
        either: ClickHouse resolves the result type and converts before it
        evaluates any condition, so an ``if`` overflows in the branch it was
        meant to avoid, and ``toDecimal256`` wraps rather than raising while
        also drifting floats (measured, 1e19 converts to
        10000000000000000000.10 at scale 2).

        What bounds it is that the two conditions cannot both be interesting.
        Decimal256 holds 76 digits, so needing that many integer digits forces
        the scale to n or less, and a value whose scale is already n or less is
        unchanged by rounding to n places. Every value this corrupts is one it
        did not need to touch, which is pinned by
        ``test_clickhouse_round_agrees_with_native_wherever_rounding_matters``.
        """
        scale = len(half.split(".", 1)[1]) if "." in half else 0
        # toDecimal256, not toDecimal64: the latter caps at 18 fractional
        # digits and raises ARGUMENT_OUT_OF_BOUND past it. Quoted, so the
        # engine parses the decimal rather than reading a Float64 literal.
        return f"toDecimal256('{half}', {scale})"

    def _render_div(self, args: list[Expr]) -> str:
        """ClickHouse: ``intDiv`` truncates toward zero. Not ``a // b``, which
        ClickHouse reads as a line comment (``-7 // 2`` returns -7).
        """
        left = self.compile_expr(args[0])
        right = self.compile_expr(args[1])
        return f"intDiv({left}, {right})"

    def _render_log(self, args: list[Expr]) -> str:
        """ClickHouse has no two-argument ``log`` (its one-argument form is the
        natural logarithm), so the base change is written out.

        Via ``log10`` rather than ``ln``: ClickHouse's ``ln`` is a fast
        approximation, and ``ln(100) / ln(10)`` returns 1.9999999996784485
        where ``log10(100) / log10(10)`` returns exactly 2.
        """
        base = self.compile_expr(args[0])
        value = self.compile_expr(args[1])
        return self._render_infix(f"log10({value}) / log10({base})")

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """ClickHouse's ``greatest`` / ``least`` skip NULL arguments; the
        catalog propagates NULL.
        """
        return self._render_null_guard(self._render_named_function(name, args), args)

    def _render_today_in_zone(self, zone: str) -> str:
        """ClickHouse: ``now()`` is a ``DateTime``, an instant shown in the
        session's zone, which ``toTimeZone`` shows in *zone* instead."""
        return f"CAST(toTimeZone(now(), {self._quote_zone(zone)}) AS DATE)"

    def _render_session_timestamp(self) -> str:
        """ClickHouse: ``now64(6)``, a ``DateTime64`` shown in the session's zone."""
        return "now64(6)"

    def _render_now_in_zone(self, zone: str) -> str:
        """ClickHouse: ``now64(6)`` shown in *zone*, as a timestamp column is read."""
        return f"toTimeZone(now64(6), {self._quote_zone(zone)})"

    def _render_current_time(self) -> str:
        """ClickHouse has no time type; OBML's ``time`` is text here: ``HH:MM:SS``."""
        return f"formatDateTime({self._render_current_timestamp()}, '%H:%i:%S')"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """ClickHouse: ``toTimeZone``, which keeps the value's type.

        A ``DateTime`` holds an instant, shown in the server's zone (its
        session's, ``timezone()``), so *from_zone* changes nothing: probed,
        ``toDateTime(x, 'America/New_York')`` keeps the instant, as from UTC.
        It is not declared with ``toDateTime``, which also truncates a
        ``DateTime64`` (OBML's ``timestamp``) to whole seconds, as a
        ``DateTime``, which Arrow carries as ``uint32`` seconds.
        """
        return f"toTimeZone({self.compile_expr(value)}, {self._quote_zone(zone)})"

    #: A time read in a zone (``toTimeZone``) is compared, grouped and truncated
    #: as the moment it is: the hour the clocks go back over was two hours.
    offset_is_the_values_own = True

    @staticmethod
    def _clock_in_utc(instant: str, zoned: str) -> str:
        """The date and time *zoned*, the moment *instant* read in a zone, shows
        there, labelled UTC, which has no clock change: the moment plus its offset,
        which keeps a fraction of a second. A value without an offset is read in
        UTC to compare with it.
        """
        return f"addSeconds(toTimeZone({instant}, 'UTC'), timeZoneOffset({zoned}))"

    def render_wall_clock(self, value: Expr, zone: str | None) -> str:
        """The clock time of *value* in the zone it is read in (:meth:`_clock_in_utc`).

        Built from the time read in the zone, as the rows may be grouped by it.
        Without a zone, as it is: in the zone of its type, which may change its
        clocks. The moment is a ``DateTime64`` first (:func:`_floor_second`): a
        ``DateTime`` starts in 1970, and west of UTC its first hours are clock
        times of 1969, which wrapped to 2106.
        """
        rendered = self.compile_expr(value)
        widened = f"{rendered} + toIntervalMicrosecond(0)"
        if isinstance(value, InTimeZone):
            return self._clock_in_utc(widened, rendered)
        if zone is None:
            return rendered
        return self._clock_in_utc(widened, f"toTimeZone({rendered}, {self._quote_zone(zone)})")

    def shows_period_offset(self, grain: TimeGrain | None, zone: str | None) -> bool:
        """An hour, a minute, a second or the time itself in a zone: a longer period
        is a ``Date32``, and without a zone a time is the moment it is
        (:meth:`render_wall_clock`)."""
        return zone is not None and (grain is None or grain in SUB_DAY_GRAINS)

    def render_period_offset(self, node: PeriodOffset) -> str:
        """The clock time a period starts at, or the time itself, as the moment it
        is in the zone: where the clocks go back over it, the first of the two.

        The time itself keeps every digit of its second, as many as its type has
        (a ``DateTime64(9)``'s nanoseconds): its clock time, labelled UTC, moved
        back by the offset of that time's first moment, which is found to the
        second. Built from its parts to the microsecond, two times a tenth of a
        microsecond apart were two rows shown alike.
        """
        assert node.zone is not None, "only in a zone (shows_period_offset)"
        period = self.compile_expr(node.expr)
        zone = self._quote_zone(node.zone)
        parts = ("toYear", "toMonth", "toDayOfMonth", "toHour", "toMinute", "toSecond")
        time = ", ".join(f"{part}({period})" for part in parts)
        if not node.fraction:
            return f"makeDateTime64({time}, 0, 6, {zone})"
        first = f"makeDateTime64({time}, 0, 0, {zone})"
        return f"toTimeZone(addSeconds({period}, -timeZoneOffset({first})), {zone})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """ClickHouse: ``dateDiff`` counts the offset's seconds."""
        return f"addSeconds({value}, -dateDiff('second', {utc}, {clock}))"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """The UTC time, labelled UTC, read in the zone: the moment it is."""
        return f"toTimeZone({self.compile_expr(node.expr)}, {self._quote_zone(node.zone)})"

    def _compile_in_list(self, node: InList, _parent_prec: int) -> str:
        """Each value compared on its own where one is a moment's clock time: a
        period is a ``Date32`` by the week and longer, which ``=`` compares with a
        ``DateTime64`` and ``IN`` refuses ("Cannot convert ...").
        """
        if not any(isinstance(v, MomentClock) for v in node.values):
            return super()._compile_in_list(node, _parent_prec)
        op, joined = ("<>", "AND") if node.negated else ("=", "OR")
        compared: Expr = BinaryOp(left=node.expr, op=op, right=node.values[0])
        for value in node.values[1:]:
            compared = BinaryOp(
                left=compared, op=joined, right=BinaryOp(left=node.expr, op=op, right=value)
            )
        return self.compile_expr(compared, _parent_prec=_parent_prec)

    def _render_moment_value(self, moment: Moment) -> str:
        """Parsed with its offset: a string compares as a list's value only without one."""
        return f"parseDateTime64BestEffort({self._moment_text(moment)}, 6, 'UTC')"

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """As a time read in *zone* is compared (:meth:`_clock_in_utc`)."""
        return self._clock_in_utc(value_sql, f"toTimeZone({value_sql}, {self._quote_zone(zone)})")

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """The date's midnight in *zone*: the moment the clocks jump past it where
        they skip it, the first of two where they show it twice."""
        return f"toDateTime64({day_sql}, 6, {self._quote_zone(zone)})"

    def _render_date_moment_in(self, day_sql: str, zone: str, stored_in: str) -> str:
        """The moment, whatever zone the column was written in, as
        :meth:`render_moment` compares one: it holds an instant too."""
        return self._render_date_moment(day_sql, zone)

    def render_moment(self, moment: Moment) -> str:
        """The instant, whatever zone the column was written in: it holds one too
        (:meth:`_render_in_timezone`)."""
        return self._render_moment_value(moment)

    def render_moment_clock(self, node: MomentClock) -> str:
        """With a timestamp declared without a zone, the text of the clock time:
        it is read in the zone that timestamp is in, as a value written out is.
        """
        clock = self._render_moment_in(node.moment, node.zone)
        if not node.naive:
            return clock
        fraction = ".%f" if "." in self._moment_time(node.moment) else ""
        return f"formatDateTime({clock}, '%Y-%m-%d %H:%i:%S{fraction}')"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """The day minus its weekday, where mode 2 numbers Sunday 0.

        Not ``toStartOfWeek(x, 0)``, which answers a ``Date`` and read every
        week before 1970 as 1970-01-01.
        """
        rendered = self.compile_expr(value)
        return self._render_infix(f"toDate32({rendered}) - toDayOfWeek({rendered}, 2)")

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """ClickHouse takes the unit as a keyword, not a string: ``date_add('day',
        …)`` is a type error where ``date_add(DAY, …)`` works.
        """
        return f"date_add({unit.upper()}, {self.compile_expr(count)}, {self.compile_expr(value)})"

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """ClickHouse: ``date_diff('unit', start, end)``, counting boundaries."""
        return f"date_diff('{unit}', {self.compile_expr(start)}, {self.compile_expr(end)})"

    def _render_split_part(self, args: list[Expr]) -> str:
        """ClickHouse has no ``split_part``; ``splitByString`` plus an array
        index is the equivalent, and its argument order is delimiter-first.

        Indexing past the end of a ``Array(String)`` yields ``''`` on
        ClickHouse, which is what the catalog documents for an out-of-range
        part.
        """
        haystack = self.compile_expr(args[0])
        delimiter = self.compile_expr(args[1])
        index = self.compile_expr(args[2])
        return f"splitByString({delimiter}, {haystack})[{index}]"

    def _compile_median(self, args: list[Expr]) -> str:
        """ClickHouse: the exact, interpolated median over the values as doubles.

        ``median`` is ``quantile``, a reservoir sample, and the upper-case
        ``MEDIAN`` does not exist (``Unknown aggregate function``).
        ``quantileExactInclusive`` interpolates, which at 0.5 is the mean of
        the two middle values, but refuses a Decimal; and halving a Decimal
        keeps its scale (6.42 for 6.425). As a double it is the continuous
        median every engine answers, the type Postgres' ``PERCENTILE_CONT``
        returns. Over no values it is ``NaN`` for a non-nullable column, so
        an empty group is NULL explicitly.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        median = f"quantileExactInclusive(0.5)(toFloat64({col_sql}))"
        return f"if(count({col_sql}) = 0, NULL, {median})"

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """ClickHouse: ``argMaxIf`` / ``argMinIf`` by the (key, value) tuple,
        which breaks a tie on the key by the value. ``any`` / ``anyLast`` take
        rows in arrival order. Over no rows with both, ``argMax`` answers the
        type's default, so an empty group is NULL explicitly."""
        v = self.compile_expr(value)
        k = self.compile_expr(key)
        both = f"isNotNull({k}) AND isNotNull({v})"
        function = "argMaxIf" if last else "argMinIf"
        return f"if(countIf({both}) = 0, NULL, {function}({v}, ({k}, {v}), {both}))"

    def _compile_percentile(self, name: str, args: list[Expr], fraction: Decimal) -> str:
        """ClickHouse: the continuous percentile as the median is, the discrete
        one read from the sorted values.

        ``quantileExactInclusive`` is ``PERCENTILE_CONT`` (probed at 0.1 to 0.9
        of 1..10), over doubles for the reasons :meth:`_compile_median` gives.
        No quantile function is ``PERCENTILE_DISC``: ``quantileExact`` and
        ``quantileExactLow`` answer 2, 4 and 10 at 0.1, 0.3 and 0.9 of 1..10,
        where the first value whose cumulative share reaches the fraction is
        1, 3 and 9. That value is the ``ceil(f * n)``-th of the sorted values
        (``groupArray`` skips NULLs), in the column's own type. Over no values
        both are NULL explicitly.
        """
        col_sql = self.compile_expr(args[0])
        empty = f"count({col_sql}) = 0"
        if name == "PERCENTILE_CONT":
            literal = self.compile_expr(Literal(value=fraction))
            return f"if({empty}, NULL, quantileExactInclusive({literal})(toFloat64({col_sql})))"
        numerator, denominator = self.percentile_ratio(fraction)
        position = f"intDiv({numerator} * count({col_sql}) + {denominator - 1}, {denominator})"
        return f"if({empty}, NULL, arraySort(groupArray({col_sql}))[{position}])"

    def _compile_mode(self, args: list[Expr]) -> str:
        """ClickHouse: the smallest of the most frequent values, counted exactly.

        ``topK(1)`` is an approximate count whose tie went either way from
        one run to the next, and it answered 0, not NULL, for a group of
        NULLs only. ``sumMap`` counts each value exactly, keyed in ascending
        order, so the first key with the highest count is the smallest: one
        answer, every time.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        counts = f"sumMapIf([{col_sql}], [toUInt64(1)], {col_sql} IS NOT NULL)"
        first_most = f"arrayElement({counts}.1, indexOf({counts}.2, arrayMax({counts}.2)))"
        return f"if(count({col_sql}) = 0, NULL, {first_most})"

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """ClickHouse: arrayStringConcat([arraySort](groupArray/groupUniqArray(col)), sep).

        ClickHouse does not support ORDER BY inside aggregate functions.
        Only self-ordering (sorting the aggregated column) is supported via arraySort.
        Cross-column ordering raises an error.
        """
        sep = separator if separator is not None else ","
        col_sql = self.compile_expr(args[0]) if args else "''"
        escaped_sep = self.quote_string_literal(sep)[1:-1]
        group_fn = "groupUniqArray" if distinct else "groupArray"
        inner = f"{group_fn}({col_sql})"
        if order_by:
            ob_expr = order_by[0]
            ob_sql = self.compile_expr(ob_expr.expr)
            if ob_sql != col_sql:
                raise CrossColumnOrderNotSupportedError("clickhouse", col_sql, ob_sql)
            sort_fn = "arrayReverseSort" if ob_expr.desc else "arraySort"
            inner = f"{sort_fn}({inner})"
        return f"arrayStringConcat({inner}, '{escaped_sep}')"

    def current_date_sql(self) -> str:
        return "today()"

    def random_fraction_sql(self) -> str:
        return "randCanonical()"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        funcs: dict[str, str] = {
            "day": "addDays",
            "week": "addWeeks",
            "month": "addMonths",
            "quarter": "addQuarters",
            "year": "addYears",
        }
        func = funcs.get(unit)
        if func is None:
            raise ValueError(f"Unsupported unit '{unit}' for ClickHouse")
        return f"{func}({date_sql}, {count})"

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        return f"add{unit.capitalize()}s({timestamp_sql}, {count})"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        # RawSQL: the caller already has SQL text; the truncation is the grain's.
        return self.compile_expr(_truncate(RawSQL(sql=column_sql), grain))

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        diff_map: dict[str, str] = {
            "day": "day",
            "week": "week",
            "month": "month",
            "quarter": "quarter",
            "year": "year",
        }
        diff_grain = diff_map.get(grain, "day")
        add_grain_fn = {
            "day": "addDays",
            "week": "addWeeks",
            "month": "addMonths",
            "quarter": "addMonths",
            "year": "addYears",
        }
        add_fn = add_grain_fn.get(grain, "addDays")
        add_mul = ", n * 3)" if grain == "quarter" else ", n)"

        offset_fn = {
            "day": "addDays",
            "week": "addWeeks",
            "month": "addMonths",
            "quarter": "addMonths",
            "year": "addYears",
        }
        off_fn = offset_fn.get(offset_grain, "addDays")
        off_mul = f", {offset} * 3)" if offset_grain == "quarter" else f", {offset})"

        last = f"dateDiff('{diff_grain}', {min_date}, {max_date})"
        if grain == "quarter":
            last = f"intDiv(dateDiff('month', {min_date}, {max_date}), 3)"
        elif grain == "week":
            # Its own week difference is one short from before 1970 to after.
            last = f"intDiv(dateDiff('day', {min_date}, {max_date}), 7)"
        # 0 where the dates are NULL (no rows) or the range ends before it starts.
        count = f"if({min_date} <= {max_date}, toUInt32({last}) + 1, 0)"

        spine_date = f"{add_fn}({min_date}{add_mul}"
        prev_date = f"{off_fn}({spine_date}{off_mul}"

        return (
            f"SELECT {spine_date} AS spine_date,\n"
            f"       CASE WHEN {prev_date} >= {min_date}\n"
            f"            THEN {prev_date} END AS spine_date_prev\n"
            f"FROM (SELECT arrayJoin(range(0, {count})) AS n)"
        )

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """ClickHouse uses ``match(col, pattern)``."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        result = f"match({col_sql}, {pat_sql})"
        return f"NOT {result}" if negated else result
