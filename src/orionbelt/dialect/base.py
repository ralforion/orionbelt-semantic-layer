# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Abstract base dialect with capability flags and default SQL compilation."""

from __future__ import annotations

import dataclasses
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import combinations

from orionbelt.ast.nodes import (
    AliasedExpr,
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Except,
    Exists,
    Expr,
    From,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    Join,
    LikeMatch,
    Literal,
    Moment,
    MomentClock,
    NestedField,
    OffsetShift,
    OrderByItem,
    PeriodOffset,
    RandomFraction,
    RawSQL,
    RegexMatch,
    RelativeDateRange,
    Select,
    Star,
    SubqueryExpr,
    UnaryOp,
    UnionAll,
    Unnest,
    UtcMoment,
    UtcPeriod,
    WallClock,
    WindowFunction,
)
from orionbelt.models.functions import (
    CAST_TARGETS,
    JSON_PATH_RE,
    TEXT_ALL,
    TIME_UNITS,
    FunctionSpec,
    lookup_function,
)
from orionbelt.models.semantic import (
    FISCAL_GRAINS,
    FISCAL_UNITS,
    TimeGrain,
    WeekStart,
    calendar_grain,
    calendar_unit,
    fiscal_shift,
)
from orionbelt.models.types import DecimalType, OBMLType, SimpleType, parse_data_type

#: The periods every date starts one of, at its midnight.
_DAY_OR_SHORTER = frozenset(
    {TimeGrain.DAY.value, TimeGrain.HOUR.value, TimeGrain.MINUTE.value, TimeGrain.SECOND.value}
)

#: The ordered-set percentile aggregates, rendered by :meth:`Dialect._compile_percentile`.
_PERCENTILES = frozenset({"PERCENTILE_CONT", "PERCENTILE_DISC"})

#: The aggregates of the value at the least / greatest key, rendered by
#: :meth:`Dialect._compile_ordered_value`.
#: The most conditions, each the value another compares, written as values
#: (:meth:`Dialect._condition_as_value`): each doubles what is inside it.
_MAX_NESTED_CONDITIONS = 5

_ORDERED_VALUES = frozenset({"FIRST", "LAST"})

#: The nodes written as a condition whatever they hold; an operator or a
#: function call is one by its name (:meth:`Dialect._is_condition`).
_CONDITIONS = (IsNull, InList, Between, Exists, RegexMatch, LikeMatch, RelativeDateRange)

#: The statistical aggregates of spread, association and regression, rendered
#: by :meth:`Dialect._compile_statistic`.
_STATISTICS = frozenset(
    {
        "STDDEV",
        "STDDEV_SAMP",
        "STDDEV_POP",
        "VARIANCE",
        "VAR_SAMP",
        "VAR_POP",
        "COVAR_SAMP",
        "COVAR_POP",
        "CORR",
        "REGR_SLOPE",
        "REGR_INTERCEPT",
    }
)


def _unit_of(arg: Expr) -> str:
    """The canonical time unit a literal argument names.

    Only called for a call ``compile_expr`` already checked with
    :func:`_is_unit_literal`, so the cast is safe.
    """
    assert isinstance(arg, Literal) and isinstance(arg.value, str)
    return arg.value.lower()


def _fiscal_grain_of(name: str, args: list[Expr]) -> TimeGrain | None:
    """The fiscal grain of a ``date_trunc('fiscal_...', x)`` call, else ``None``.

    Only the compiler writes one, for a filter on a fiscal-grained dimension
    (``make_period_expr``): the expression validator accepts the catalog's units
    only, so an author's expression never reaches the renderer with it.
    """
    if name.lower() != "date_trunc" or len(args) != 2:
        return None
    unit = args[0]
    if not (isinstance(unit, Literal) and isinstance(unit.value, str)):
        return None
    grain = unit.value.lower()
    return TimeGrain(grain) if grain in FISCAL_UNITS else None


def _is_unit_literal(arg: Expr, units: tuple[str, ...] = TIME_UNITS) -> bool:
    """Whether *arg* is a literal naming one of *units*, the catalog's time units by default."""
    return isinstance(arg, Literal) and isinstance(arg.value, str) and arg.value.lower() in units


def _cast_target_of(arg: Expr) -> OBMLType | None:
    """The OBML type a literal argument names, or ``None`` if it names none.

    ``None`` covers three cases that are one case to the caller: the argument
    is not a literal, the text is not an OBML type, or it is a type ``cast``
    does not take yet. Each is reported by the model validator with its own
    message; here they share an answer, which is to leave the call alone.
    """
    if not isinstance(arg, Literal) or not isinstance(arg.value, str):
        return None
    try:
        obml_type = parse_data_type(arg.value)
    except ValueError:
        return None
    if isinstance(obml_type, DecimalType) or obml_type.name in CAST_TARGETS:
        return obml_type
    return None


_JSON_SEGMENT_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[([0-9]+)\]")
# A time of day with a fraction of a second: ``00:00:00.9``.
_FRACTIONAL_SECONDS_RE = re.compile(r"\d:\d\d\.\d")


def _is_json_path_literal(arg: Expr) -> bool:
    """Whether *arg* is a literal holding a JSONPath the catalog accepts.

    The accepted subset is object member access and array subscripts rooted at
    ``$``. Filters and wildcards are excluded deliberately: the engines diverge
    on them, and a catalog entry has to pin one meaning.
    """
    return (
        isinstance(arg, Literal)
        and isinstance(arg.value, str)
        and JSON_PATH_RE.match(arg.value) is not None
    )


def _json_path_of(arg: Expr) -> str:
    """The JSONPath text a literal argument holds.

    Only called once :func:`_is_json_path_literal` holds, so the cast is safe.
    """
    assert isinstance(arg, Literal) and isinstance(arg.value, str)
    return arg.value


def _json_path_segments(path: str) -> list[tuple[str, bool]]:
    """``$.a.b[0]`` -> ``[("a", False), ("b", False), ("0", True)]``.

    Each segment carries whether it was an array subscript, because the engines
    that take a path apart also spell the two kinds differently. Snowflake wants
    ``a[0]`` and rejects ``a.0`` outright with "Invalid extraction path", so
    flattening the distinction away is a hard error there, not a wrong value.
    """
    return [
        (index, True) if index else (name, False) for name, index in _JSON_SEGMENT_RE.findall(path)
    ]


def _dremio_row_type(path: str, quote: Callable[[str], str]) -> str:
    """``$.a[0].b`` -> ``ROW("a" LIST(ROW("b" VARCHAR)))``.

    Dremio needs the shape declared up front rather than discovered, and the
    catalog's literal-path rule is what makes that possible: the type is built
    from the segments at compile time. Innermost is always VARCHAR, which is
    what turns a non-scalar into NULL under ``TRY_CONVERT_FROM``.

    Member names are **quoted**. Dremio puts them in identifier position, unlike
    every other dialect where the path rides inside a string literal, so a
    member named ``select`` or ``date`` is a parse error unquoted. Measured on a
    live container: ``ROW(select VARCHAR)`` fails with ``Encountered "select"
    ... Was expecting <IDENTIFIER>``, while the quoted form returns the value.
    Quoting a name that is not reserved is harmless.
    """
    rendered = "VARCHAR"
    for value, is_index in reversed(_json_path_segments(path)):
        rendered = f"LIST({rendered})" if is_index else f"ROW({quote(value)} {rendered})"
    return rendered


def _dremio_access(path: str, quote: Callable[[str], str]) -> str:
    """``$.a[0].b`` -> ``."a"[0]."b"``, the field walk over the converted row.

    Quoted for the same reason as the row type: these are identifiers.
    """
    return "".join(
        f"[{value}]" if is_index else f".{quote(value)}"
        for value, is_index in _json_path_segments(path)
    )


def _snowflake_path(path: str) -> str:
    """``$.a[0].b`` -> ``a[0].b``, Snowflake's extraction-path spelling."""
    out = ""
    for value, is_index in _json_path_segments(path):
        if is_index:
            out += f"[{value}]"
        else:
            out += value if not out else f".{value}"
    return out


#: Widest numeric literal rendered, in digit positions either side of the point.
_MAX_LITERAL_DIGITS = 1000


class UnsupportedAggregationError(Exception):
    """Raised when a dialect does not support a specific aggregation function."""

    def __init__(self, dialect: str, aggregation: str) -> None:
        self.dialect = dialect
        self.aggregation = aggregation
        super().__init__(f"Dialect '{dialect}' does not support {aggregation.upper()} aggregation")


class CrossColumnOrderNotSupportedError(UnsupportedAggregationError):
    """Raised when a dialect can only order a LISTAGG by the column it aggregates.

    ClickHouse (``arraySort``) and Databricks (``sort_array``) sort the array of
    aggregated values, so ``ORDER BY`` on any other column cannot be expressed.
    A domain error rather than a bare ``ValueError`` so routers surface the same
    422 as every other unsupported-aggregation case instead of a 500.
    """

    def __init__(self, dialect: str, aggregated: str, order_by: str) -> None:
        self.dialect = dialect
        self.aggregation = "listagg"
        Exception.__init__(
            self,
            f"Dialect '{dialect}' can only order LISTAGG by the column it "
            f"aggregates (aggregated: {aggregated}, order by: {order_by}). "
            f"Order the measure by its own column, or query it on a dialect "
            f"that supports WITHIN GROUP ordering.",
        )


class IncompatibleListaggOrdersError(UnsupportedAggregationError):
    """Raised when one query lists values in orders the engine cannot give at once."""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.aggregation = "listagg"
        Exception.__init__(
            self,
            f"Dialect '{dialect}' cannot order two LISTAGG measures of one query "
            f"differently. Give them the same order, or ask for them in separate queries.",
        )


class UnsupportedNestedAccessError(Exception):
    """A dialect cannot unnest an array column in its FROM clause."""

    def __init__(self, dialect: str, alias: str, detail: str | None = None) -> None:
        super().__init__(
            f"Dialect '{dialect}' has no FROM-clause unnest, so data object "
            f"'{alias}' cannot take its rows from a parent's array column here. "
            + (
                detail
                or "Declare 'code' alongside 'nestedIn' to read a flattening view on this dialect."
            )
        )
        self.dialect = dialect
        self.alias = alias
        self.detail = detail


class UnsupportedFunctionError(Exception):
    """Raised when a dialect cannot render a catalog scalar function.

    The counterpart of :class:`UnsupportedAggregationError` for the portable
    function catalog (``models/functions.py``): a function the catalog admits
    but this engine has no equivalent for, listed in
    ``capabilities.unsupported_functions``. A domain error rather than a bare
    ``ValueError`` so routers surface a 422 like every other
    unsupported-feature case instead of a 500.
    """

    def __init__(self, dialect: str, function: str) -> None:
        self.dialect = dialect
        self.function = function
        super().__init__(
            f"Dialect '{dialect}' does not support the '{function}' function. "
            f"Rewrite the expression, or query it on a dialect that has it."
        )


class UnsupportedArgumentError(UnsupportedFunctionError):
    """Raised when an engine has a function, and not for the argument given."""

    def __init__(self, dialect: str, function: str, reason: str) -> None:
        self.dialect = dialect
        self.function = function
        Exception.__init__(self, f"Dialect '{dialect}': '{function}' {reason}")


class NestedConditionError(UnsupportedFunctionError):
    """Conditions compared as values too deep in each other, on an engine
    without a boolean type. Surfaced as the other unsupported cases are."""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.function = "boolean comparison"
        Exception.__init__(
            self,
            f"Dialect '{dialect}' has no boolean type, and an expression compares the result of "
            f"a condition with another more than {_MAX_NESTED_CONDITIONS} levels deep. Write it "
            f"with AND, OR and NOT.",
        )


class UnsupportedTimeZoneError(UnsupportedFunctionError):
    """A time zone the engine has no name for. Surfaced as the other unsupported
    cases are."""

    def __init__(self, dialect: str, zone: str) -> None:
        self.dialect = dialect
        self.function = "time zone"
        Exception.__init__(self, f"Dialect '{dialect}' does not know the time zone '{zone}'.")


class UnsupportedGroupingError(Exception):
    """Raised when a dialect does not support a specific grouping modifier
    (``CUBE`` / ``ROLLUP`` / ``GROUPING SETS``). Routers translate this to
    a 422 with the dialect + grouping in the response body; without this
    domain error the underlying ``NotImplementedError`` would surface as a
    500.
    """

    def __init__(self, dialect: str, grouping: str) -> None:
        self.dialect = dialect
        self.grouping = grouping
        super().__init__(f"Dialect '{dialect}' does not support GROUP BY {grouping.upper()}")


class AmbiguousTableReferenceError(Exception):
    """Raised when a table reference cannot be qualified unambiguously.

    On a three-part dialect a data object with a ``database`` but no ``schema``
    has no correct rendering. Emitting two parts would be read as
    ``schema.table`` (Snowflake, Databricks) or ``dataset.table`` (BigQuery),
    silently pointing at a different namespace than the model names; emitting
    three with an empty middle is not valid syntax. Only Snowflake offers
    ``db..table`` for "the default schema", and that is not portable.

    A domain error rather than a bare ``ValueError`` so routers surface a 422,
    matching every other unsupported-model case, instead of a 500.
    """

    def __init__(self, dialect: str, database: str, code: str) -> None:
        self.dialect = dialect
        self.database = database
        self.code = code
        super().__init__(
            f"Data object '{code}' sets database '{database}' but no schema, which "
            f"dialect '{dialect}' cannot qualify: a two-part name would be read as "
            f"schema.table, not database.table. Set 'schema' on the data object, or "
            f"drop 'database' and let the connection's current database apply."
        )


@dataclass
class DialectCapabilities:
    """Flags indicating what SQL features a dialect supports."""

    supports_cte: bool = True
    supports_qualify: bool = False
    supports_arrays: bool = False
    supports_window_filters: bool = False
    supports_ilike: bool = False
    supports_time_travel: bool = False
    supports_semi_structured: bool = False
    supports_union_all_by_name: bool = False
    # ``GROUP BY ALL`` (Snowflake 2022+, Databricks/Spark 3.4+, DuckDB 0.7+,
    # BigQuery, ClickHouse 22.6+) auto-derives the grouping list from the
    # SELECT clause. Functionally equivalent to the explicit list but much
    # shorter on queries with computed dimensions, where the explicit form
    # repeats the full expression. Postgres, MySQL, Dremio do not support it.
    supports_group_by_all: bool = False
    # A FROM-clause unnest of an array column. True everywhere but Dremio,
    # whose ``FLATTEN`` is a projection function and needs a derived table
    # rather than an extension of the FROM clause. The planner reads this to
    # decide between the unnest and a nested object's ``code`` fallback,
    # because that choice has to be made while the plan is built rather than
    # when it is rendered.
    supports_from_unnest: bool = True
    # An outer join whose ON holds only inequalities. ClickHouse 26.7 refuses
    # one over an aggregated input ("Cannot determine join keys"), so a range
    # join there gets an always-true equality to key on. Elsewhere that key
    # would turn a range join (DuckDB's IEJoin) into a filtered product.
    supports_range_only_outer_join: bool = True
    unsupported_aggregations: list[str] = field(default_factory=list)
    # Canonical names from the portable function catalog
    # (``models/functions.py``) this engine has no equivalent for. Empty for
    # every dialect today — the string group renders on all eight — but the
    # catalog admits a function on the strength of the majority, so a later
    # group can leave one engine behind without dropping the entry.
    unsupported_functions: list[str] = field(default_factory=list)


#: The widest decimal precision every supported engine accepts. Where a dialect
#: has to choose a width of its own - widening a wrapping accumulator (#338), or
#: a cast that would otherwise saturate (#336) - this is the ceiling, so that
#: a value one engine now returns is one a portable model could have carried.
PORTABLE_DECIMAL_PRECISION = 38


def spelled_null_safe_equal(left: Expr, right: Expr) -> Expr:
    """``left = right OR (left IS NULL AND right IS NULL)``."""
    return BinaryOp(
        left=BinaryOp(left, "=", right),
        op="OR",
        right=BinaryOp(IsNull(expr=left), "AND", IsNull(expr=right)),
    )


class Dialect(ABC):
    """Abstract base for all SQL dialects.

    Provides default SQL compilation; dialects override specific methods.
    """

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "VARCHAR",
        "json": "VARCHAR",
        "int": "INTEGER",
        "float": "FLOAT",
        "decimal": "DECIMAL(38, 10)",
        "date": "DATE",
        "time": "TIME",
        "time_tz": "TIME",
        "timestamp": "TIMESTAMP",
        "timestamp_tz": "TIMESTAMP",
        "boolean": "BOOLEAN",
    }

    _MAX_DECIMAL_PRECISION: int = 38

    # The most grouping sets one ``GROUP BY`` takes: Snowflake's 128, BigQuery's
    # and PostgreSQL's 4096 (probed). ``None`` for no limit met.
    _MAX_GROUPING_SETS: int | None = None

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "BIGINT",
        "integer": "INTEGER",
        "double": "DOUBLE",
        "date": "DATE",
        "timestamp": "TIMESTAMP",
        "time": "TIME",
        "string": "VARCHAR",
        "boolean": "BOOLEAN",
    }

    @property
    def max_grouping_sets(self) -> int | None:
        """The most grouping sets one ``GROUP BY`` takes, or ``None`` for no limit met.

        A cube of more is a union of queries over chunks of its grouping sets
        (:meth:`compile_select`).
        """
        return self._MAX_GROUPING_SETS

    @property
    def max_decimal_precision(self) -> int:
        """The widest decimal precision this engine accepts.

        Public because the CFL union alignment has to reason about it from
        outside the dialect layer (#339).
        """
        return self._MAX_DECIMAL_PRECISION

    def render_obml_type(self, obml_type: OBMLType) -> str:
        """Render an OBMLType to a dialect-specific SQL type string.

        Handles precision clamping for decimal types.
        """
        if isinstance(obml_type, DecimalType):
            p = min(obml_type.precision, self._MAX_DECIMAL_PRECISION)
            s = min(obml_type.scale, p)
            return f"DECIMAL({p}, {s})"
        return self._OBML_SIMPLE_TYPE_MAP.get(obml_type.name, obml_type.name.upper())

    def float_partition_key(self, expr: Expr) -> Expr:
        """A float dimension as a window ``PARTITION BY`` key.

        Most engines partition by a float as they group by one. BigQuery
        refuses it ("Partitioning by expressions of type FLOAT64 is not
        allowed") and overrides this.
        """
        return expr

    def cast_to_obml_type(
        self, expr: Expr, obml_type: OBMLType, *, source_exact: bool = False
    ) -> Expr:
        """Build an Expr that coerces ``expr`` to the given OBML type.

        Default form is a plain ``CAST(expr AS <type>)``. Dialects whose
        ``CAST`` doesn't accept a parameterized decimal (notably BigQuery
        — "Parameterized types are not allowed in CAST expressions") can
        override to wrap the cast with a ROUND to honour the user-specified
        scale.

        An expression already cast to the same type is returned as it is. The
        two casts a grained dimension can attract - the one the grain applies to
        keep its own type, and the one the declared ``resultType`` applies on
        top - agree whenever the model declares what the grain already
        produces, and ``CAST(CAST(x AS DATE) AS DATE)`` says it twice.

        *source_exact* is the caller's statement that no float can reach this
        cast, which only a caller holding the model can make. It rides on the
        node - see :class:`~orionbelt.ast.nodes.Cast` - and every dialect but
        ClickHouse ignores it.
        """
        rendered = self.render_obml_type(obml_type)
        if isinstance(expr, Cast) and expr.type_name == rendered:
            return expr
        return Cast(expr=expr, type_name=rendered, source_exact=source_exact)

    # Widest decimal every supported engine accepts, and the integer digits kept
    # free for a running total. A sum is as many digits as its rows make it, so
    # it needs room the average it divides down to does not.
    _MAX_DECIMAL_PRECISION = 38
    _SUM_HEADROOM_DIGITS = 24

    #: The function cutting a nonnegative decimal to a number of places, as
    #: :meth:`_truncated_average` needs it.
    _TRUNCATE_TO_PLACES = "TRUNCATE"

    #: The fewest places Dremio and Databricks give a decimal quotient: from
    #: there on it keeps the dividend's scale and rounds once.
    _MIN_QUOTIENT_SCALE = 6

    #: The integer digits a decimal quotient keeps where the engine types it
    #: ``DECIMAL(38, 6)``: Dremio returned 0 past them, silently, Databricks
    #: raised.
    _QUOTIENT_INTEGER_DIGITS = 32

    #: The most places :meth:`_truncated_average` divides to: a remainder below
    #: a 64-bit count, times 10^18, still fits 38 digits.
    _MAX_QUOTIENT_PLACES = 18

    def _truncated_average(
        self, total: Expr, arg: Expr, obml_type: OBMLType, integer_digits: int
    ) -> Expr | None:
        """*total* / ``COUNT(x)``, exact, truncated past the result's places.

        For Dremio, Databricks and Snowflake, not a division and a cast.
        Dremio and Databricks round every decimal quotient, at ``max(6,
        scale)`` places, Snowflake's ``AVG`` keeps six or eight, and the cast
        rounds again, so the two can disagree: 100 rows of 1 and 19901 of 0
        average 0.0049997, which rounds to 0.00, but rounded at six places it
        is 0.005000, and the cast made that 0.01.

        So the average is long division in integers, as on DuckDB, to ``P``
        places, up to 18 and always past the result's: the absolute total
        ``A``, truncated at ``P``, splits into its integer part ``I`` and its
        fraction ``F`` in units of 10^-P; ``q = (I - MOD(I, N)) / N`` is the
        integer part of the average, and ``R = (X - MOD(X, N)) / N`` with
        ``X = MOD(I, N) * 10^P + F`` its fraction in those units. Each
        division divides a multiple of its divisor, so the engine's rounding
        of a quotient never bites. A value truncated past the result keeps
        every rounding boundary (:meth:`Dialect.exact_decimal_avg`), so the
        measure's cast rounds it once, and a wrapper reading it before the
        cast - a period-over-period change, say - reads 18 places, not a
        rounded average. The sign goes on the two integers before they are
        combined: Dremio's unary minus retypes a decimal, ``-DECIMAL(29, 12)``
        as ``DECIMAL(38, 10)``, two places fewer.

        **Every integer is cast to DECIMAL(38, 0).** Dremio and Databricks
        narrow the scale of an arithmetic result that reaches 38 digits -
        ``DECIMAL(38, 8) * BIGINT`` came back ``DECIMAL(38, 6)``, rounded -
        which costs an integer nothing, and add a digit to a sum's type for
        the carry. The fraction is taken with ``MOD(A, 1)``, exact, where
        ``A - TRUNCATE(A, 0)`` lost places that way on Dremio (0.99999999
        came back 1). :attr:`_TRUNCATE_TO_PLACES` names the function that cuts
        the nonnegative total to its places.

        Limits, past which ``None`` keeps the engine's own ``AVG``: a result
        of more than 17 places; and *integer_digits*, the most the average or
        a declared value can have, past the room its integer part has - the
        quotient's 32 digits, and no more than 36 less the scale, so ``P`` can
        pass the result. A width the route cannot hold goes to the engine,
        whose ``AVG`` of a ``DECIMAL(34, 0)`` returns 10^33 where the route
        would overflow, and not to an error. The total itself has 38 digits,
        as the engine's own ``SUM`` of a ``DECIMAL(38, s)``.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        scale = obml_type.scale
        if scale + 1 > self._MAX_QUOTIENT_PLACES:
            return None
        room = min(self._QUOTIENT_INTEGER_DIGITS, self._MAX_DECIMAL_PRECISION - 2 - scale)
        integer_digits = max(integer_digits, 1)
        if integer_digits > room:
            return None
        places = min(self._MAX_QUOTIENT_PLACES, self._MAX_DECIMAL_PRECISION - 1 - integer_digits)

        def decimal(expr: Expr, precision: int, places: int = 0) -> Expr:
            return Cast(
                expr=expr,
                type_name=self.render_obml_type(DecimalType(precision=precision, scale=places)),
            )

        def integer(expr: Expr) -> Expr:
            return decimal(expr, self._MAX_DECIMAL_PRECISION)

        def constant(value: Decimal, precision: int, places: int = 0) -> Expr:
            return decimal(Literal.string(f"{value:f}"), precision, places)

        def floor_divide(dividend: Expr, divisor: Expr) -> Expr:
            remainder = FunctionCall(name="MOD", args=[dividend, divisor])
            return integer(
                BinaryOp(
                    left=integer(BinaryOp(left=dividend, op="-", right=remainder)),
                    op="/",
                    right=divisor,
                )
            )

        shift = constant(Decimal(10) ** places, places + 1)
        count = decimal(
            FunctionCall(
                name="NULLIF",
                args=[FunctionCall(name="COUNT", args=[arg]), Literal.number(0)],
            ),
            19,
        )
        magnitude = FunctionCall(
            name=self._TRUNCATE_TO_PLACES,
            args=[FunctionCall(name="ABS", args=[total]), Literal.number(places)],
        )
        whole = integer(
            FunctionCall(name=self._TRUNCATE_TO_PLACES, args=[magnitude, Literal.number(0)])
        )
        fraction = integer(
            BinaryOp(
                left=FunctionCall(name="MOD", args=[magnitude, constant(Decimal(1), 1)]),
                op="*",
                right=shift,
            )
        )
        remainder = integer(FunctionCall(name="MOD", args=[whole, count]))
        units = floor_divide(
            integer(
                BinaryOp(
                    left=integer(BinaryOp(left=remainder, op="*", right=shift)),
                    op="+",
                    right=fraction,
                )
            ),
            count,
        )
        sign = CaseExpr(
            when_clauses=[
                (BinaryOp(left=total, op="<", right=Literal.number(0)), constant(Decimal(-1), 1))
            ],
            else_clause=constant(Decimal(1), 1),
        )

        def signed(value: Expr, precision: int) -> Expr:
            return decimal(integer(BinaryOp(left=value, op="*", right=sign)), precision)

        return BinaryOp(
            left=signed(floor_divide(whole, count), integer_digits),
            op="+",
            right=BinaryOp(
                left=signed(units, places),
                op="*",
                right=constant(Decimal(1).scaleb(-places), places, places),
            ),
        )

    def _divided_integer_average(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """An integer average for Dremio and Databricks, rounded once.

        From six places to 14 their own decimal division rounds once, at the
        result's scale (:meth:`_exact_avg_by_sum_over_count`). Below six it
        rounds at six first, and the cast again: the long division of
        :meth:`_truncated_average` instead, its integer part held to the
        quotient's 32 digits, which the division it replaces had too. Past 14
        that division caps its scale and pads zeros, so the long division
        takes over where its room allows, and the capped division stays where
        it does not.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        single_division_scale = self._MAX_DECIMAL_PRECISION - self._SUM_HEADROOM_DIGITS
        if self._MIN_QUOTIENT_SCALE <= obml_type.scale <= single_division_scale:
            return self._exact_avg_by_sum_over_count(arg, obml_type)
        divided = self._truncated_average(
            self._sum_over_widened_argument(arg),
            arg,
            obml_type,
            min(obml_type.precision - obml_type.scale, self._QUOTIENT_INTEGER_DIGITS),
        )
        return divided if divided is not None else self._exact_avg_by_sum_over_count(arg, obml_type)

    def _divided_decimal_average(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None
    ) -> Expr | None:
        """A decimal average by :meth:`_truncated_average`, over the column's own ``SUM``.

        The average's integer digits are the result's, or a declared column's
        where those are fewer; past the room the route has, the engine's own
        ``AVG`` stays.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        integer_digits = obml_type.precision - obml_type.scale
        if source_type is not None:
            integer_digits = min(integer_digits, source_type.precision - source_type.scale)
        return self._truncated_average(
            FunctionCall(name="SUM", args=[arg]), arg, obml_type, integer_digits
        )

    def _exact_avg_by_sum_over_count(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """``SUM(x) / COUNT(x)`` in decimal, divided once at the result's scale.

        Dremio and Databricks type a decimal quotient at ``max(6, scale)``
        places and round it there once, so from six places on this division
        rounds exactly where the measure does, and the cast after it changes
        nothing up to the 14 places it caps the scale at. Below six places it
        rounds first at six, and :meth:`_divided_integer_average` takes the
        long division instead.

        **The cast goes inside the SUM.** ``SUM`` over a 64-bit column
        accumulates in 64 bits, and casting afterwards only widens a number
        that has already wrapped: two rows of 9000000000000000000 summed to
        -446744073709551616 on Dremio, silently, and raise ARITHMETIC_OVERFLOW
        on Databricks. Both are fixed by widening the argument first.

        The running total then needs integer room the average will not, so the
        scale is capped to leave ``_SUM_HEADROOM_DIGITS`` for the integer part:
        38 digits cannot hold both a large total and a long fraction. A result
        asking for more scale gets the extra places as zeros.

        An empty group divides to NULL on both engines, measured.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        scale = min(obml_type.scale, self._MAX_DECIMAL_PRECISION - self._SUM_HEADROOM_DIGITS)
        accumulated = FunctionCall(
            name="SUM",
            args=[
                Cast(
                    expr=arg,
                    type_name=self.render_obml_type(
                        DecimalType(precision=self._MAX_DECIMAL_PRECISION, scale=0)
                    ),
                )
            ],
        )
        return BinaryOp(
            left=Cast(
                expr=accumulated,
                type_name=self.render_obml_type(
                    DecimalType(precision=self._MAX_DECIMAL_PRECISION, scale=scale)
                ),
            ),
            op="/",
            right=FunctionCall(name="COUNT", args=[arg]),
        )

    #: Whether a UNION column whose legs carry different numeric types
    #: resolves to a common type here.
    #:
    #: True everywhere but ClickHouse, and measured rather than assumed: a
    #: ``numeric(38, 20)`` NULL pad beside an uncast ``numeric`` column
    #: resolves to plain ``numeric`` on Postgres and carries a 21-integer-digit
    #: value through intact, and DuckDB widens to accommodate the leg the same
    #: way. ClickHouse instead builds ``Variant(Decimal(38, 20), Float64)`` and
    #: refuses to ``SUM`` it with ILLEGAL_TYPE_OF_ARGUMENT.
    #:
    #: That difference decides whether a CFL leg has to cast the measure it
    #: owns. Where the engine unifies, casting can only lose - it rounded
    #: pre-aggregation rows (#305) and then overflowed a value the source held
    #: legally (#311) - so the leg is left alone. Where it does not, one type
    #: per union column has to be spelled out (#339).
    unions_resolve_leg_types: bool = True

    #: Whether a union column whose first legs are bare ``NULL`` takes the type
    #: of the leg that has a value. Probed with two NULL legs before a key of
    #: each type (timestamps with milliseconds and microseconds, a double of
    #: 2e-25, a DECIMAL(20, 0) of 9007199254740993, a date): DuckDB, Snowflake,
    #: Databricks, Dremio, ClickHouse and BigQuery keep the key's own type and
    #: value, as MySQL, Oracle and SQL Server do; Postgres resolves the NULLs
    #: as text and refuses the union (``UNION types text and date cannot be
    #: matched``), so there the first NULL is typed by the value itself
    #: (:mod:`orionbelt.compiler.union_nulls`). No NULL beside a sort key or a
    #: counted value is typed from the model: it does not know a DateTime64's
    #: precision, or whether a float column is a double or a decimal.
    untyped_union_nulls_resolve: bool = True

    #: Whether ``AVG`` over a 64-bit integer column is exact natively.
    #:
    #: True on Postgres (``numeric``), MySQL (``decimal``) and Snowflake.
    #: Snowflake's is exact but rounded at six places, so it rewrites below
    #: that too (:meth:`exact_integer_avg`), and the flag covers what the
    #: rewrite leaves. They need no rewrite - but still need the **result type** widened, because an
    #: exact average the declared type cannot hold is no better than an
    #: inexact one. Measured on MySQL, ``CAST(AVG(qty) AS DECIMAL(18, 2))``
    #: returns 9999999999999999.99 for a true 1000000000000000003, saturating
    #: silently with no warning at all; Postgres raises instead.
    #:
    #: False where the aggregate itself drifts. Every one of those now has an
    #: exact rewrite (:meth:`exact_integer_avg`), DuckDB included, which is why
    #: this flag says only whether the *engine* is exact on its own and not
    #: whether the answer ends up exact - :meth:`integer_avg_is_exact` answers
    #: that (#316).
    avg_over_integers_is_exact: bool = False

    #: Whether ``AVG`` over an integer or fixed-point column rounds to a fixed
    #: number of places. Snowflake's does: measured, ``AVG`` of 1, 1 and 2 is
    #: ``NUMBER(38, 6)`` 1.333333, and over a ``NUMBER(18, 2)`` column it has 8
    #: places. A cast of the result cannot recover the digits, so a measure
    #: asking for a float averages its argument as a double instead
    #: (:func:`~orionbelt.compiler.type_resolver.apply_float_input`).
    avg_rounds_exact_input: bool = False

    #: Whether a boolean can come back as an integer 0/1. Measured on all eight
    #: engines (#783): MySQL has no boolean type, so every boolean, ``TRUE``
    #: included, is an integer; ClickHouse returns its ``Bool`` for a literal
    #: but ``UInt8`` for a comparison or a predicate such as ``IS NOT NULL``.
    #: There a declared ``boolean`` over an integer is the engine's
    #: representation, not drift - the reading
    #: :func:`~orionbelt.service.result_schema.reconcile_to_declared` gives the
    #: values a query returns.
    booleans_as_integers: bool = False

    #: Whether a date comes back as a timestamp. Oracle has no type for a day
    #: alone and python-oracledb reads every ``DATE`` as a timestamp, so a
    #: declared ``date`` arrives as its midnight: the dialect reads such a
    #: column as its day (``TRUNC``), and a result column whose SQL makes a day
    #: is read back as the date, by the query alone
    #: (:func:`~orionbelt.service.result_schema.day_labels`).
    dates_as_timestamps: bool = False

    #: Whether an aggregate that returns one of its input numbers loses the
    #: column's width. Oracle's does: ``MAX`` of a ``NUMBER(19)`` is a
    #: ``NUMBER`` without a precision, which python-oracledb reads as a double,
    #: so 2^53 + 1 came back as 2^53 and a ``NUMBER(30)`` with its last 11
    #: digits gone. Such a measure is cast back to its column's type
    #: (:func:`~orionbelt.compiler.type_resolver.resolve_measure_cast_type`).
    aggregates_lose_number_width: bool = False

    def integer_avg_is_exact(self) -> bool:
        """Whether an integer ``AVG`` ends up exact here, natively or rewritten.

        Deliberately independent of any expression. The **type** a measure is
        cast to has to be decided the same way wherever the cast happens, and
        by the time a wrapper composes - a window over a period-over-period,
        say - the expression it holds is a CTE alias rather than the aggregate.
        Asking "is this a bare AVG I can rewrite?" answers no there, and the
        cast fell back to the narrow default even though the value inside the
        CTE had already been computed exactly.

        Detected by introspection rather than a second flag, so a dialect that
        overrides :meth:`exact_integer_avg` cannot forget to declare it.
        """
        return self.avg_over_integers_is_exact or (
            type(self).exact_integer_avg is not Dialect.exact_integer_avg
        )

    def equality_key(
        self, column: Expr, abstract_type: str, *, counted: bool
    ) -> tuple[Expr, str] | None:
        """What a federated leg returns for *column* so DuckDB compares as this engine.

        A federated query groups and counts distinct values in the combine
        step, in DuckDB, across rows that came from different groups of a leg.
        Where this engine calls two values equal and DuckDB does not, or the
        other way round, the leg returns *column* rewritten so that DuckDB's
        equality over the result is this engine's. *abstract_type* is the
        column's OBML type; *counted* says it feeds a count of distinct
        values rather than a dimension, whose value is also shown. Returns
        the expression with the OBML type it has, or ``None``, the default,
        where DuckDB already agrees: measured for PostgreSQL, Snowflake,
        BigQuery, Databricks and Dremio.
        """
        return None

    def match_key(self, column: Expr, abstract_type: str) -> Expr | None:
        """What a federated leg returns for join key *column* so DuckDB matches it as this engine.

        The combine step joins two legs on their keys in DuckDB. Where this
        engine calls two keys equal and DuckDB does not, both legs of a join
        on this engine return the key rewritten as a string equal for equal
        keys alone, the same whichever leg computes it, where the value
        :meth:`equality_key` returns is one of a leg's own rows. *abstract_type*
        is the key's OBML type. ``None``, the default, where DuckDB already
        agrees.
        """
        return None

    def wrap_leg(self, sql: str, projection: list[tuple[str, Expr]], alias: str) -> str:
        """``SELECT projection FROM (sql) alias``: a leg with rewritten columns."""
        items = ",\n       ".join(
            f"{self.compile_expr(expr)} AS {self.quote_identifier(name)}"
            for name, expr in projection
        )
        source = self.alias_relation(f"(\n{sql}\n)", self.quote_identifier(alias))
        return f"SELECT {items}\nFROM {source}"

    def maps_key(self, sql_type: str | None) -> bool:
        """Whether a fact leg's key column, declared of *sql_type* (``sqlType``,
        ``None`` where not), joins a key map (:meth:`key_map`). Any here."""
        return True

    def key_map(self, key: str, ordinal: str, pairs: Sequence[tuple[int, int]]) -> str:
        """*pairs* of an integer key and its ordinal as a relation of columns *key* and *ordinal*.

        A parenthesized query, which a ``FROM`` or ``JOIN`` names with an alias
        of its own: ``(VALUES ...)`` takes its column names beside its alias.
        """
        q = self.quote_identifier
        rows = ", ".join(f"({k}, {n})" for k, n in pairs)
        return f"(SELECT * FROM (VALUES {rows}) AS {q('m')}({q(key)}, {q(ordinal)}))"

    def exact_quotient(
        self, total: Expr, count: Expr, input_scale: int, obml_type: OBMLType
    ) -> Expr | None:
        """``total / count`` exactly, unrounded, or ``None`` for no exact route.

        Only the dialect a federated query combines in needs it: its ``avg``
        is the sum of the legs' partial sums over the sum of their counts.
        *total* is an integer, or a decimal at *input_scale*. The quotient is
        truncated at more places than *obml_type* keeps, so the measure's cast
        rounds it once, and HAVING and metrics read it as they read ``AVG``.
        """
        return None

    #: The type :meth:`exact_square` widens a value to, ``{scale}`` standing
    #: for its places, and the most places whose square that type keeps; or
    #: ``None`` where nothing is measured.
    _EXACT_SQUARE: tuple[str, int] | None = None

    def exact_square(self, arg: Expr, scale: int) -> Expr | None:
        """``arg * arg`` in a type that keeps every digit, or ``None`` for none.

        A federated query's ``variance`` and ``stddev`` combine from each
        group's count, sum and sum of squares, all exact. *arg* is an integer
        (*scale* 0) or a decimal of *scale* places; its square has twice the
        places and twice the digits, which the column's own type does not
        hold: a 64-bit square wraps or raises, and engines round a decimal
        product to fewer places. ``None`` where the engine keeps no type wide
        enough at *scale* places, which the planner refuses.
        """
        if self._EXACT_SQUARE is None:
            return None
        wide_type, most_places = self._EXACT_SQUARE
        if scale > most_places:
            return None
        wide = Cast(expr=arg, type_name=wide_type.format(scale=scale))
        return BinaryOp(left=wide, op="*", right=wide)

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """*aggregate*, a variance, standard deviation, covariance, ``CORR`` or
        regression, computed without cancelling, or ``None`` to keep it.

        Each argument is an integer (scale 0) or a decimal of its scale's
        places, *scales* in the arguments' order. ``None`` - the default -
        where the engine's own statistic of integers and decimals is right far
        from zero, as measured over 10^9 + 0..9: Dremio's variance answered 0
        there and its covariance 142.2 for 18.5, Snowflake's covariance 0 and
        its correlation and regression NULL. Those two override this with
        :meth:`_statistic_from_moments`.
        """
        return None

    #: The sum of squares of one argument, in units of its last place, from
    #: which :meth:`_statistic_from_moments` keeps the engine's own statistic.
    #: Past 128 bits Dremio's ``SUM`` wraps silently - three squares of 9e18
    #: summed to -9.7e37 - and a product or a sum past them is 0; Snowflake's
    #: raises past 38 digits. This leaves room for the double the limit is
    #: tested with, and the sums are rounded to.
    _MOMENTS_LIMIT = 37

    #: Whether :attr:`_MOMENTS_LIMIT` is tested on the exact sums of squares,
    #: where :attr:`_MOMENTS_INTEGER` cannot overflow, rather than on the
    #: values' doubles: squared past 1.8e308, a double raised in PostgreSQL
    #: before the ``CASE`` could keep the engine's own (values near 10^200).
    _MOMENTS_EXACT_LIMIT = False

    #: The most places :meth:`_statistic_from_moments` reads a decimal at: it
    #: scales by powers of ten written as doubles, which reach 10^308, up to
    #: twice its places, and PostgreSQL refused ``CAST('1E320' AS DOUBLE
    #: PRECISION)`` for a ``NUMERIC(162, 160)``, in a branch not taken too.
    _MOMENTS_MOST_PLACES = 150

    #: The types :meth:`_statistic_from_moments` sums whole numbers of units
    #: in, divides by the count in, and rounds to at the end, as this engine
    #: spells them in a ``CAST``. An engine with a wider exact type than 38
    #: digits sums in that, with a :attr:`_MOMENTS_LIMIT` to match.
    _MOMENTS_INTEGER = "DECIMAL(38, 0)"
    _MOMENTS_COUNT = "DECIMAL(19, 0)"
    _MOMENTS_DOUBLE = "DOUBLE"
    #: The decimal a value of ``{scale}`` places is read as before it is put
    #: in units.
    _MOMENTS_DECIMAL = "DECIMAL(38, {scale})"

    #: Where every aggregate is computed whichever branch a ``CASE`` takes, and
    #: a ``SUM`` past 128 bits raises rather than wraps, the most digits a value
    #: of :meth:`_statistic_from_moments` has in units: a larger one is left out
    #: of the exact sums, and its group keeps the engine's own statistic. A sum
    #: of values under ``10^13`` units reaches 128 bits in no fewer than about
    #: 10^12 rows. Such an engine raises when the unscaled product a value is
    #: put in units with passes 128 bits too, so a decimal of more than 38 less
    #: these places keeps its own statistic. ``None`` where an overflow only
    #: wraps.
    _MOMENTS_ROW_DIGITS: int | None = None

    def _statistic_from_moments(
        self, aggregate: FunctionCall, scales: tuple[int, ...]
    ) -> Expr | None:
        """*aggregate* from exact moments, shifted by the integer means.

        Each value ``x`` becomes ``u``, a whole number of its last place
        (``x * 10^scale``, exact: the product has no places to round; a value
        of a negative scale is a whole number already). For a
        pair, only the rows where both values are count. Over them, ``N``, the
        sums ``Sa`` and ``Sb`` and the sums of products are exact in
        :attr:`_MOMENTS_INTEGER`, ``DECIMAL(38, 0)`` unless the engine has a
        wider exact type. The co-moment ``Sab - Sa * Sb / N``, whose
        division is where floating point cancels, is taken through ``Sa``'s
        quotient ``qa`` and remainder ``ra`` by ``N``, and ``Sb``'s:
        ``Sab - qa * Sb - ra * qb - ra * rb / N``, the last by its own quotient
        and remainder. No term exceeds the larger sum of squares, and the one
        rounding is to a double at the end. A variance is the co-moment of a
        value with itself, as DuckDB's :meth:`combined_variance` computes it.

        Each quotient divides a multiple of its divisor, as a decimal ``/``
        may round (Dremio's does), and none reaches the 32 integer digits past
        which Dremio's returns 0: ``qa`` is at most the largest ``|u|``,
        ``ra * rb / N`` below ``N``. The correlation and the regression slope
        are ratios of the co-moments, the intercept the mean of the first
        argument less the slope times the second's, in doubles.

        A sum of squares of 10^:attr:`_MOMENTS_LIMIT` units or more, as the
        values' doubles sum them, keeps the engine's own statistic, as does a
        value of :attr:`_MOMENTS_ROW_DIGITS` digits or more where that is set,
        a DISTINCT one and a group too small for it, where it is NULL. So does
        a decimal of 38 places: its multiplier, 10^38, has a digit more than
        the widest decimal, which Dremio read as 0. Snowflake raised on a
        ``DECIMAL(38, 37)`` of 10^-33, whose unscaled product, 10^41, passes
        128 bits, hence :attr:`_MOMENTS_ROW_DIGITS`' limit on the places.
        """
        name = aggregate.name.upper()
        args = aggregate.args
        if aggregate.distinct or len(args) != len(scales) or len(args) not in (1, 2):
            return None
        # A negative scale holds whole numbers - ``NUMBER(10, -3)`` rounds to
        # thousands - which are their own units. Read at it, the multiplier
        # was ``DECIMAL(-2, 0)``, which Oracle refused (ORA-01727).
        scales = tuple(max(scale, 0) for scale in scales)
        most_places = min(
            self._MAX_DECIMAL_PRECISION - (self._MOMENTS_ROW_DIGITS or 1), self._MOMENTS_MOST_PLACES
        )
        if any(scale > most_places for scale in scales):
            return None

        def op(left: Expr, operator: str, right: Expr) -> Expr:
            return BinaryOp(left=left, op=operator, right=right)

        def call(function: str, *operands: Expr) -> Expr:
            return FunctionCall(name=function, args=list(operands))

        def integer(expr: Expr) -> Expr:
            return Cast(expr=expr, type_name=self._MOMENTS_INTEGER)

        def double(expr: Expr) -> Expr:
            return Cast(expr=expr, type_name=self._MOMENTS_DOUBLE)

        def power(exponent: int) -> Expr:
            return double(Literal.string(f"1E{exponent}"))

        def scaled(value: Expr, places: int) -> Expr:
            """*value* over ``10^places``; *places* may be negative."""
            return op(value, "/", power(places)) if places else value

        def quotient(dividend: Expr, divisor: Expr) -> Expr:
            whole = integer(op(dividend, "-", call("MOD", dividend, divisor)))
            return integer(op(whole, "/", divisor))

        def magnitude(value: Expr) -> Expr:
            return call("ABS", double(value))

        def units(value: Expr, scale: int) -> Expr:
            if self._MOMENTS_ROW_DIGITS is not None:
                small = op(magnitude(value), "<", power(self._MOMENTS_ROW_DIGITS - scale))
                value = CaseExpr(when_clauses=[(small, value)])
            if not scale:
                return integer(value)
            shift = Cast(
                expr=Literal.string(f"1{'0' * scale}"), type_name=f"DECIMAL({scale + 1}, 0)"
            )
            decimal = Cast(expr=value, type_name=self._MOMENTS_DECIMAL.format(scale=scale))
            return integer(op(decimal, "*", shift))

        # A pair counts only where both of its values are.
        values = list(args)
        if len(args) == 2:
            values = [
                CaseExpr(when_clauses=[(IsNull(expr=args[1 - i], negated=True), args[i])])
                for i in range(2)
            ]
        us = [units(value, scale) for value, scale in zip(values, scales, strict=True)]
        count = call("COUNT", values[0])
        n = Cast(expr=call("NULLIF", count, Literal.number(0)), type_name=self._MOMENTS_COUNT)
        sums = [call("SUM", u) for u in us]

        def co_moment(i: int, j: int) -> Expr:
            """``S_ij - S_i * S_j / N`` as a double, by the integer means."""
            r_i, r_j = call("MOD", sums[i], n), call("MOD", sums[j], n)
            shifted = integer(
                op(
                    integer(op(quotient(sums[i], n), "*", sums[j])),
                    "+",
                    integer(op(r_i, "*", quotient(sums[j], n))),
                )
            )
            rest = integer(op(r_i, "*", r_j))
            products = call("SUM", op(us[i], "*", us[j]))
            whole = integer(op(integer(op(products, "-", shifted)), "-", quotient(rest, n)))
            return op(double(whole), "-", op(double(call("MOD", rest, n)), "/", double(n)))

        def mean(i: int) -> Expr:
            whole = double(quotient(sums[i], n))
            fraction = op(double(call("MOD", sums[i], n)), "/", double(n))
            return scaled(op(whole, "+", fraction), scales[i])

        sample = name in ("VARIANCE", "VAR_SAMP", "STDDEV", "STDDEV_SAMP", "COVAR_SAMP")
        divisor = call("NULLIF", op(n, "-", Literal.number(1)), Literal.number(0)) if sample else n
        statistic: Expr
        if len(args) == 1:
            statistic = scaled(op(co_moment(0, 0), "/", double(divisor)), 2 * scales[0])
            if name.startswith("STDDEV"):
                statistic = call("SQRT", statistic)
        elif name in ("COVAR_SAMP", "COVAR_POP"):
            statistic = scaled(op(co_moment(0, 1), "/", double(divisor)), sum(scales))
        elif name == "CORR":
            spreads = op(call("SQRT", co_moment(0, 0)), "*", call("SQRT", co_moment(1, 1)))
            statistic = op(co_moment(0, 1), "/", call("NULLIF", spreads, Literal.number(0)))
        elif name in ("REGR_SLOPE", "REGR_INTERCEPT"):
            ratio = op(co_moment(0, 1), "/", call("NULLIF", co_moment(1, 1), Literal.number(0)))
            statistic = slope = scaled(ratio, scales[0] - scales[1])
            if name == "REGR_INTERCEPT":
                statistic = op(mean(0), "-", op(slope, "*", mean(1)))
        else:
            return None
        fits: Expr = op(count, ">=", Literal.number(2 if sample else 1))
        # Of the values the sums read: a value without its pair counts in neither.
        for paired, scale, u in zip(values, scales, us, strict=True):
            if self._MOMENTS_EXACT_LIMIT:
                limit = integer(Literal.string(f"1E{self._MOMENTS_LIMIT}"))
                fits = op(fits, "AND", op(call("SUM", op(u, "*", u)), "<", limit))
            else:
                value = double(paired)
                squares = call("SUM", op(value, "*", value))
                fits = op(fits, "AND", op(squares, "<", power(self._MOMENTS_LIMIT - 2 * scale)))
            if self._MOMENTS_ROW_DIGITS is not None:
                largest = call("MAX", magnitude(paired))
                bound = power(self._MOMENTS_ROW_DIGITS - scale)
                fits = op(fits, "AND", op(largest, "<", bound))
        return CaseExpr(when_clauses=[(fits, statistic)], else_clause=aggregate)

    def combined_variance(
        self, count: Expr, total: Expr, squares: Expr, scale: int, *, sample: bool
    ) -> Expr | None:
        """The variance of values from their count, sum and sum of squares.

        Only the dialect a federated query combines in needs it. *total* and
        *squares* are whole numbers of ``10^-scale`` and ``10^-2*scale`` units.
        ``None`` here: no other engine combines.
        """
        return None

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """An exact ``AVG(arg)`` over a decimal column, or ``None`` to keep ``AVG``.

        ``None`` - the default - where the engine's own ``AVG`` of a decimal is
        exact: PostgreSQL, MySQL, Snowflake, BigQuery and Databricks, measured.
        DuckDB, ClickHouse and Dremio average a decimal as a double, so they
        override this, each its own way, as they do :meth:`exact_integer_avg`.
        ``obml_type`` is the decimal the result is cast to, *source_type* the
        decimal the columns declare (``sqlPrecision``, ``sqlScale``), if they
        do; an engine whose total can outgrow its arithmetic checks it.

        **Narrow the total, never the values, and only by truncating, to a
        place past the result.** Rounding the result half away from zero asks
        only whether the total reaches a boundary that has one place more
        than the result; a total truncated at that place or further keeps every
        such boundary, so it rounds as the exact total does. Rounding it, or
        truncating each value before summing, can cross one. An engine that
        cannot divide exactly at that many places keeps ``AVG``.
        """
        return None

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """An exact ``AVG(arg)`` over an integer column, or ``None`` for none.

        ``AVG`` is a floating-point aggregate on several engines whatever the
        input type, so it drifts once the average passes a ``double`` mantissa,
        around fifteen significant digits. That is not a defect any of them is
        likely to change - duckdb/duckdb#6829 was closed as not planned - and
        no output cast repairs it, because the loss is already inside the
        aggregate.

        Dialects that offer exact arithmetic override this to say how. The
        four that do are all different: BigQuery only needs its **input** cast
        to NUMERIC, Dremio divides decimals exactly so ``SUM``/``COUNT``
        works, ClickHouse needs its own ``divideDecimal``, and DuckDB, which
        has no exact division at all, assembles the average from integer
        arithmetic (#316). Returning ``None`` - the default - keeps the plain
        ``AVG``, which is right for the engines that are already exact:
        Postgres, MySQL and Snowflake.

        ``obml_type`` is the type the result will be cast to, already widened
        to hold a 64-bit integer part, and carries the scale an engine needs
        when it wants one explicitly.
        """
        return None

    def _sum_over_widened_argument(self, arg: Expr) -> Expr:
        """``SUM(CAST(arg AS DECIMAL(38, 0)))``.

        The total :meth:`_divided_integer_average` divides, widened inside the
        ``SUM`` so a 64-bit accumulator cannot wrap. ClickHouse spells the
        widening ``toDecimal128`` and overrides.
        """
        widened = Cast(
            expr=arg,
            type_name=self.render_obml_type(
                DecimalType(precision=PORTABLE_DECIMAL_PRECISION, scale=0)
            ),
        )
        return FunctionCall(name="SUM", args=[widened])

    def integer_sum_is_widened(self) -> bool:
        """Whether an integer ``SUM`` is rewritten to a wider accumulator here.

        Deliberately independent of any expression, for the same reason
        :meth:`integer_avg_is_exact` is. The **type** such a measure is cast to
        has to be decided the same way wherever the cast happens, and by the
        time a wrapper composes - a cumulative over a period-over-period, say -
        what it holds is a CTE alias rather than the aggregate. Asking "is this
        a bare SUM I can rewrite?" answers no there, and the cast fell back to
        the inferred ``bigint``, narrowing an exact 128-bit total straight back
        into the 64 bits the rewrite existed to escape.

        Detected by introspection rather than a second flag, so a dialect that
        overrides :meth:`exact_integer_sum` cannot forget to declare it.
        """
        return type(self).exact_integer_sum is not Dialect.exact_integer_sum

    def exact_integer_sum(self, arg: Expr) -> Expr | None:
        """An exact ``SUM(arg)`` over an integer column, and its type.

        ``None`` - the default - keeps the plain ``SUM``, which is right for
        every engine that either computes the total exactly or refuses it. Most
        do one or the other: measured on two rows of 9000000000000000000,
        DuckDB, Postgres, BigQuery and Databricks raise, and Snowflake returns
        18000000000000000000 intact.

        A dialect overrides this where its accumulator **wraps** instead. That
        is the one outcome no output type can repair, for the same reason
        :meth:`exact_integer_avg` exists: the loss is inside the aggregate, and
        a cast only widens a number that has already gone wrong. Measured on
        ClickHouse, ``SUM`` over Int64 returns -446744073709551616 for that
        pair, and casting the result to ``Decimal(38, 0)`` returns it
        unchanged, while casting the **argument** returns the true total.

        Returns the expression only. An integer ``SUM`` infers ``bigint``
        (#315), which would cast the exact 128-bit total straight back into the
        64 bits the rewrite escaped, so the result type has to move too - but
        it moves through :meth:`integer_sum_is_widened`, which answers without
        looking at an expression and so still answers inside a wrapper.

        Takes no ``obml_type``, unlike its ``AVG`` counterpart: an average
        needs a scale to divide to, and a sum of integers has no fractional
        part to declare one for.
        """
        return None

    #: Whether a backslash escapes the next character inside a string literal.
    #:
    #: False is the SQL standard: a backslash is an ordinary character and a
    #: quote is escaped by doubling it. True on MySQL, ClickHouse, BigQuery,
    #: Snowflake and Databricks, where a backslash starts an escape sequence and
    #: has to be doubled itself.
    #:
    #: Measured on all seven reachable engines, and each convention is *wrong*
    #: on the other side rather than merely unnecessary: doubling a quote breaks
    #: on BigQuery, which reads ``'it''s'`` as two concatenated literals and
    #: raises, and on Databricks, which silently returns ``its``. Backslash
    #: escaping breaks on Postgres and DuckDB, which take the backslash
    #: literally and would double it.
    backslash_escapes_strings: bool = False

    #: Whether ``LIKE`` needs ``ESCAPE '\\'`` for a backslash to escape ``%``
    #: and ``_``. OBML patterns escape with a backslash: Postgres' default, how
    #: OBSQL parses a pattern, and what ``contains`` writes. Measured: Postgres,
    #: MySQL, ClickHouse, BigQuery and Databricks read it so without a clause
    #: (BigQuery rejects one); DuckDB and Dremio take the backslash literally,
    #: so ``a\\_b`` matched neither ``a_b`` nor ``axb``. Snowflake documents
    #: no default escape character.
    like_needs_escape_clause: bool = False

    #: The most keys a federated query writes into a fact leg on this engine,
    #: as ``key IN (...)``, rather than letting it aggregate every key: 0 for
    #: never. Measured with 5 million fact rows over 1 million keys
    #: (``design/PLAN_federation.md`` §4.3.1): through 10,000 keys it wins on
    #: Postgres 16, MySQL 8, ClickHouse and BigQuery; past that MySQL stops
    #: using an index and ClickHouse refuses the query (``max_query_size``).
    #: DuckDB, Snowflake, Databricks and Dremio return every key fast enough
    #: that it wins only to about 1,000, the list costing a round trip after
    #: the dimension leg's. ``DB_<NAME>_KEY_INJECTION_MAX_KEYS`` sets it per
    #: data source.
    key_injection_max_keys: int = 0

    #: Whether a federated fact leg on this engine may join a map of a small
    #: dimension leg's keys, written as rows of literals (:meth:`key_map`),
    #: and group by each key's ordinal there rather than by the key. Within
    #: ``key_injection_max_keys``. Measured with 5 million fact rows in 5
    #: million groups (``design/PLAN_federation.md`` §14.3), it gains on every
    #: engine but where grouping is as fast as the join: ClickHouse 0.28 s by
    #: key and 0.24-0.32 s mapped, DuckDB 0.05 s and 0.13 s; there the leg
    #: still shrinks from 5 million rows to a row per group. Every engine took
    #: a map of 50,000 rows but ClickHouse, whose statements
    #: ``max_statement_bytes`` bounds.
    pushes_key_maps: bool = False

    #: A query of one value, 1 where the database connected to can join a key
    #: map, for an engine on which some databases cannot; ``None``: all can.
    key_map_probe: str | None = None

    #: The longest statement the engine parses by default, in bytes, where it
    #: is short enough for a list of keys to reach: ClickHouse's
    #: ``max_query_size`` (256 KiB) refused 100,000 integer keys with code 62,
    #: BigQuery 150,000 ("The maximum standard SQL query length is 1024.00K
    #: characters"). A fact leg whose list would pass it reads every key
    #: instead.
    max_statement_bytes: int | None = None

    #: The most values an ``IN`` list takes, where the engine caps it: Oracle's
    #: 65,535 (ORA-01795; the 1,000 of releases before 23ai is gone). A fact leg
    #: whose list of keys would pass it reads every value of that key instead.
    max_in_list_values: int | None = None

    #: The most keys a fact leg lists where no setting says how many, where a
    #: longer list is slower than reading every key; ``None``: as many as
    #: ``key_injection_max_keys``, which then counts for maps alone.
    key_list_max_keys: int | None = None

    #: Whether a condition is a value: ``SELECT a > b``, ``TRUE``, and ``WHERE
    #: flag`` for a boolean column. Not on SQL Server, whose ``BIT`` is a number:
    #: there a condition stands only where SQL reads one, and is written as 1, 0
    #: or NULL elsewhere (:meth:`compile_condition`).
    has_boolean_values: bool = True

    #: How many conditions written as values the one being rendered is inside.
    _nested_conditions = 0

    #: Whether the engine sorts NULL last in an ``ORDER BY`` that does not say,
    #: ascending and descending. Probed on each: PostgreSQL, Snowflake and
    #: Dremio sort it as the largest value, last ascending and first
    #: descending; MySQL, BigQuery and Databricks as the smallest; DuckDB and
    #: ClickHouse last either way. One database leaves the place to its
    #: engine; a federated query sorts in DuckDB, and says where.
    nulls_last_ascending: bool = True
    nulls_last_descending: bool = False

    def quoted_text_pattern(self) -> str:
        """A regular expression for the parts of this dialect's SQL that are data
        or names, whatever words they hold: a string, a quoted name, a comment.

        A string ends where the engine ends it: ``'a\\'`` is whole where quotes
        are doubled, and goes on where a backslash escapes them. A scan that
        guesses wrong takes the SQL after it for text.
        """
        string = r"'(?:[^']|'')*'"
        if self.quote_string_literal("\\") != r"'\'":
            string = r"'(?:[^'\\]|(?s:\\.)|'')*'"
        backquoted = r"`(?:[^`]|``)*`"
        if self.quote_identifier("`") == r"`\``":
            backquoted = r"`(?:[^`\\]|(?s:\\.))*`"
        # MySQL reads ``5--3`` as a subtraction.
        line_comment = r"--(?=\s)[^\n]*" if self.name == "mysql" else r"--[^\n]*"
        # Elsewhere a bracket is a subscript, and what it holds is read.
        bracketed = [r"\[(?:[^\]]|\]\])*\]"] if self.quote_identifier("a") == "[a]" else []
        names = [r'"(?:[^"]|"")*"', backquoted, *bracketed]
        return "|".join([string, *names, line_comment, r"/\*(?s:.*?)\*/"])

    def quote_string_literal(self, value: str) -> str:
        """*value* as a quoted string literal for this engine.

        The single place a string becomes SQL text, so a filter value, a
        LISTAGG separator and a time-zone name cannot disagree about escaping.
        They did: every one of them doubled the quote and left the backslash
        alone, which is right on two engines out of seven.

        Measured, with the old rendering: ``a\\b`` came back as ``a\x08`` - a
        backspace - on MySQL, ClickHouse, BigQuery, Snowflake and Databricks,
        and ``C:\\temp\\x`` raised on three of them. A Windows path, a regex or
        an escaped delimiter in a filter was silently wrong on five engines.
        """
        if self.backslash_escapes_strings:
            escaped = (
                value.replace("\\", "\\\\")
                .replace("'", "\\'")
                # A quoted string cannot span lines on BigQuery: a real newline
                # or carriage return closes it, and the query fails with
                # "Unclosed string literal". Measured, it is the only engine of
                # the seven that minds - the other six take a raw newline, tab,
                # form feed or control byte and hand it back unchanged. Written
                # as escapes for all five backslash dialects rather than only
                # BigQuery, because in this convention that is simply how a
                # control character is spelled, and all five read it back.
                .replace("\n", "\\n")
                .replace("\r", "\\r")
            )
        else:
            # Standard SQL has no escape sequences here, so a control character
            # rides through literally. Measured working on Postgres, DuckDB and
            # Dremio, including a newline: a quoted string may span lines.
            escaped = value.replace("'", "''")
        return f"'{escaped}'"

    @staticmethod
    def _is_fractional_timestamp_literal(inner: Expr, type_name: str) -> bool:
        """Whether the cast is a ``TIMESTAMP '...'`` literal with a fraction of a
        second, which a whole-second timestamp type would round away."""
        return (
            type_name.lower() == "timestamp"
            and isinstance(inner, Literal)
            and isinstance(inner.value, str)
            and _FRACTIONAL_SECONDS_RE.search(inner.value) is not None
        )

    def _resolve_type_name(self, type_name: str) -> str:
        """Map an abstract type name to a dialect-specific SQL type.

        Looks up ``_ABSTRACT_TYPE_MAP`` first; if *type_name* is not found
        (e.g. already a concrete SQL type like ``VARCHAR``), returns it as-is.
        """
        return self._ABSTRACT_TYPE_MAP.get(type_name, type_name)

    #: The type a column declared with an abstract type is stored as, where that
    #: is not the type a cast to the abstract type gives (``_ABSTRACT_TYPE_MAP``).
    _STORED_TYPE_MAP: dict[str, str] = {}

    def stored_type(self, abstract_type: str) -> str:
        """The type a NULL standing in for a stored column of *abstract_type* takes.

        Usually the abstract type itself, which a cast renders through
        ``_ABSTRACT_TYPE_MAP``. Not a ``timestamp_tz`` on DuckDB and Postgres:
        a cast to it is the naive ``TIMESTAMP``, as OBML has no zoned cast
        target, but the column is a ``TIMESTAMPTZ``. Reading the query zone
        from it (``AT TIME ZONE``) turns it naive, and the same conversion of
        a naive NULL turns that zoned, so a union of the two is zoned
        throughout and shows every clock time with the session's offset.
        """
        return self._STORED_TYPE_MAP.get(abstract_type, abstract_type)

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """Format a fully-qualified table reference.

        Default: three-part ``database.schema.code`` (Snowflake/Databricks/Dremio).
        Postgres and ClickHouse override to two-part naming.
        All components are quoted to prevent SQL injection.

        An omitted component is dropped rather than emitted as an empty
        identifier. ``database`` is optional in OBML, and quoting it anyway
        produced ``""."schema"."table"``, which Snowflake rejects with
        ``Database '""' does not exist``. Leaving it out lets the reference
        resolve against the connection's current database, which is how a
        single model serves several deployments of the same schema.
        """
        if database and not schema:
            raise AmbiguousTableReferenceError(self.name, database, code)
        parts = [database, schema, code]
        return ".".join(self.quote_identifier(p) for p in parts if p)

    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def capabilities(self) -> DialectCapabilities: ...

    @abstractmethod
    def quote_identifier(self, name: str) -> str:
        """Quote an identifier per dialect rules."""

    def render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        """Wrap a column expression for the given time grain.

        A week is routed through the model's calendar rather than the dialect's
        own weekly truncation, so a ``timeGrain: week`` dimension, a weekly
        period-over-period and an explicit ``date_trunc('week', …)`` all bucket
        the same rows the same way. Left to the dialects, they did not: BigQuery
        hard-coded ISOWEEK, ClickHouse ``toMonday``, MySQL a ``%Y-%u`` label,
        and Snowflake a ``DATE_TRUNC('week')`` that follows its WEEK_START
        session parameter.
        """
        if grain is TimeGrain.WEEK:
            # RawSQL: re-wraps SQL this dialect just rendered, so the weekly
            # floor has one implementation rather than one per entry point.
            return RawSQL(sql=self._render_week_floor(column))
        if grain in FISCAL_GRAINS:
            return self._fiscal_floor(column, grain)
        return self._render_time_grain(column, grain)

    @abstractmethod
    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        """Wrap a column expression for a grain other than a week."""

    def render_unnest(self, node: Unnest) -> str:
        """A FROM-clause fragment that unnests a parent's array column.

        The default is the comma-lateral every engine but four accepts::

            , UNNEST(`c`.`labels`) AS `l`

        with the outer form spelled as a ``LEFT JOIN ... ON TRUE``, which keeps
        a parent row whose array is empty. Measured on BigQuery, DuckDB and
        Postgres; ClickHouse, Databricks, MySQL and Snowflake override.

        Dremio has no FROM-clause form at all - ``FLATTEN`` is a projection
        function, so the unnest goes in the SELECT list of a derived table -
        and refuses here rather than emitting something that will not parse.
        """
        source = self.alias_relation(
            f"UNNEST({self.unnest_path(node)})", self.quote_identifier(node.alias)
        )
        if node.outer:
            return f"LEFT JOIN {source} ON TRUE"
        return f", {source}"

    def nested_field(self, alias: str, field: str, sql_type: str | None = None) -> Expr:
        """How a column of an unnested element is addressed.

        Ordinary column access almost everywhere: measured, ``L."Key"`` reads
        the field on BigQuery, DuckDB, Postgres, MySQL, ClickHouse and
        Databricks, because the alias *is* the element. Snowflake overrides,
        because there the alias is a row whose ``value`` holds the element as a
        VARIANT.

        ``sql_type`` is what the field should be read as. Only the VARIANT
        dialect needs it; the rest carry their own types.
        """
        return ColumnRef(name=field, table=alias)

    def render_nested_field(self, node: NestedField) -> Expr:
        """How a nested object's column is addressed in a plan this dialect built.

        Two different things, depending on which source the planner chose. Where
        the FROM clause carries an unnest, this is a field of the element -
        :meth:`nested_field`. Where it cannot, the planner read the object's
        ``code`` fallback instead and put that table in FROM under the same
        alias, so the column is an ordinary one and reading it as an element
        field would name something that does not exist.
        """
        if not self.capabilities.supports_from_unnest:
            return ColumnRef(name=node.field, table=node.alias)
        return self.nested_field(
            node.alias, node.field, self.nested_column_type(node.abstract_type)
        )

    def nested_column_type(self, abstract_type: str | None) -> str:
        """The SQL type a field of an unnested element is read as.

        Two dialects need one and the other five ignore it: MySQL's
        ``JSON_TABLE`` declares the shape it extracts rather than inferring it,
        and Snowflake's VARIANT path has to be cast or a string field comes back
        with its JSON quotes still on. Both are served by the abstract type map
        every other cast already goes through, so a nested column is typed the
        same way an ordinary one is.
        """
        return self._resolve_type_name(abstract_type or "string")

    def unnest_path(self, node: Unnest) -> str:
        """The parent's array column, quoted segment by segment.

        A dotted ``column`` addresses an array inside a struct, and each segment
        is an identifier in its own right: ``x_Project.Ancestors`` becomes two
        quoted identifiers joined by a dot, rather than one quoted string
        containing a dot, which would name a column that does not exist.

        The dotted chain is the majority form, measured on DuckDB, BigQuery,
        Databricks and ClickHouse. Three engines cannot read it and override:
        Postgres needs the composite parenthesised, Snowflake needs a VARIANT
        ``:`` path, and MySQL has to move the member into the JSON path
        entirely - see :meth:`MySQLDialect.render_unnest`.
        """
        parts = [node.parent_alias, *node.column.split(".")]
        return ".".join(self.quote_identifier(p) for p in parts)

    @abstractmethod
    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        """Render a CAST expression."""

    @abstractmethod
    def current_date_sql(self) -> str:
        """Return SQL for the current date."""

    def random_fraction_sql(self) -> str:
        """SQL for a random number in ``[0, 1)``, drawn again for every row.

        What the online validation's percent sample filters on
        (``WHERE <this> < 0.01``): row by row, so it works on views and on
        tables too small for a block sample, where PostgreSQL and DuckDB
        returned no rows at all. Measured on all eight engines.
        """
        return "random()"

    def table_sample_clause(self, percent: float) -> str | None:
        """A FROM-clause sample of *percent* of a base table, or ``None``.

        ``None`` everywhere but BigQuery, where it is the one form that cuts
        what a sample is billed: ``LIMIT`` and a ``WHERE RAND()`` filter both
        bill every row of the columns read. The clause is refused on a view
        there, so a caller has to be ready to fall back to
        :meth:`random_fraction_sql`, when :meth:`table_sample_refused` says so.
        """
        return None

    def table_sample_refused(self, error: str) -> bool:
        """Whether *error* is this engine refusing :meth:`table_sample_clause` on a view.

        Matched on the engine's own words for that refusal and nothing looser:
        any other failure is the sample's own, and retrying it without the
        clause would read, and bill, every row.
        """
        return False

    @abstractmethod
    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        """Return SQL that adds count units to date_sql."""

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        """Add *count* units to a timestamp, keeping its type and time of day.

        *unit* is any calendar time grain, a second to a year. Apart from
        :meth:`date_add_sql` because an engine's date arithmetic can answer a
        ``DATE``, which loses the time.
        """
        return self.date_add_sql(timestamp_sql, unit, count)

    def period_start_add_sql(self, start_sql: str, unit: str, count: int) -> str:
        """*count* units after *start_sql*, a date that starts a period of *unit*.

        For a month, quarter or year: the first of a month, which every month
        has. An engine whose month arithmetic guards against a day the month
        lacks needs no guard here; one that writes its operand more than once
        for it would otherwise multiply a nested period start. Default:
        :meth:`date_add_sql`.
        """
        return self.date_add_sql(start_sql, unit, count)

    def render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        """Truncate a date/timestamp to the given grain, as a SQL string.

        String-level helper (not AST) for use in raw SQL CTEs like date_range
        and the period-over-period spine. A week goes through the model's
        calendar for the same reason it does in ``render_time_grain``: a weekly
        PoP and a weekly dimension have to agree on where a week starts.
        """
        if grain != TimeGrain.WEEK.value and grain not in FISCAL_UNITS:
            return self._render_date_trunc_sql(column_sql, grain)
        # RawSQL: the caller already has SQL text, and the week's and the fiscal
        # floors are defined over expressions.
        column = RawSQL(sql=column_sql)
        if grain == TimeGrain.WEEK.value:
            return self._render_week_floor(column)
        return self.compile_expr(self._fiscal_floor(column, TimeGrain(grain)))

    def render_spine_period_sql(self, column_sql: str, grain: str) -> str:
        """The period *column_sql* is in, to compare with a date spine's dates.

        *grain* is a day or longer. The truncation as it is, where the engine
        reads a timestamp's midnight as equal to the date, whatever its type.
        """
        return self.render_date_trunc_sql(column_sql, grain)

    @abstractmethod
    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        """Truncate to a grain other than a week, as a SQL string."""

    @abstractmethod
    def render_date_spine_cte_sql(
        self,
        min_date: str,
        max_date: str,
        grain: str,
        offset: int,
        offset_grain: str,
    ) -> str:
        """Return the SQL body for a date spine CTE.

        Must produce two columns: ``spine_date`` and ``spine_date_prev``.
        ``spine_date_prev`` is NULL when the offset date falls before min_date.

        One row per period from *min_date* to *max_date*, however many: the rows
        of a period that is missing are missing from the result. None where the
        dates are NULL (no rows) or *max_date* is before *min_date*.

        Parameters
        ----------
        min_date : str
            SQL expression referencing the minimum date (e.g. ``date_range.min_date``).
        max_date : str
            SQL expression referencing the maximum date.
        grain : str
            Time grain string: ``day``, ``week``, ``month``, ``quarter``, ``year``.
            Never finer: a period-over-period metric by the hour or finer reads
            its periods from the rows (``pop_wrap``), ``fill`` refuses them.
        offset : int
            Signed period offset (e.g. ``-1`` for previous period).
        offset_grain : str
            Grain of the offset (e.g. ``year`` for YoY).
        """

    def _map_function_name(self, name: str) -> str:
        """Map a function name to the dialect-specific equivalent.

        Override in subclasses to remap names (e.g. ANY_VALUE → any in ClickHouse).
        """
        return name

    # Canonical catalog name → this dialect's spelling, for entries whose only
    # difference from the ANSI default is the name (ClickHouse ``lengthUTF8``,
    # Snowflake ``STARTSWITH``). An entry whose *shape* differs — argument
    # order, an operator instead of a call — overrides the matching
    # ``_render_<name>`` method instead.
    _SCALAR_FUNCTION_NAMES: dict[str, str] = {}

    def _check_function_supported(self, name: str) -> None:
        """Raise ``UnsupportedFunctionError`` when this dialect has no
        equivalent for the catalog function *name* (lowercase canonical).
        """
        if name in {f.lower() for f in self.capabilities.unsupported_functions}:
            raise UnsupportedFunctionError(self.name, name)

    def _coerce_text_argument(self, expr: Expr) -> Expr:
        """Make a text argument safe for this engine's string functions.

        The identity everywhere but ClickHouse, which is the one engine with a
        fixed-width string type whose padding leaks into the answer.
        """
        return expr

    def _coerce_text_arguments(self, spec: FunctionSpec, args: list[Expr]) -> list[Expr]:
        """Apply :meth:`_coerce_text_argument` to the positions *spec* marks.

        A literal is never the problem - it is already the engine's ordinary
        string type - so it is left alone and the SQL stays readable.
        """
        if not spec.text_arguments:
            return args
        positions = (
            range(len(args))
            if spec.text_arguments == (TEXT_ALL,)
            else [i for i in spec.text_arguments if i < len(args)]
        )
        coerced = list(args)
        for i in positions:
            if not isinstance(coerced[i], Literal):
                coerced[i] = self._coerce_text_argument(coerced[i])
        return coerced

    def _render_function(self, name: str, args: list[Expr]) -> str:
        """Render a call to a portable-catalog scalar function.

        *name* is the canonical lowercase catalog name (``models/functions.py``)
        and *args* are already in canonical order with an arity the entry
        accepts — ``compile_expr`` only routes a call here once
        :meth:`FunctionSpec.accepts` holds, so each renderer can index its
        arguments directly.

        The signature takes arguments rather than just a name because a
        portable catalog needs more than a rename table: ``position(needle,
        haystack)`` is ``POSITION(needle IN haystack)`` here and
        ``STRPOS(haystack, needle)`` on BigQuery, and ``concat`` has to become
        an operator chain on the engines whose ``CONCAT`` skips NULLs. Renaming
        is the trivial case, handled by ``_SCALAR_FUNCTION_NAMES``.
        """
        self._check_function_supported(name)
        match name:
            case "concat":
                return self._render_concat(args)
            case "substring":
                return self._render_substring(args)
            case "length":
                return self._render_length(args)
            case "position":
                return self._render_position(args)
            case "split_part":
                return self._render_split_part(args)
            case "starts_with":
                return self._render_starts_with(args)
            case "ends_with":
                return self._render_ends_with(args)
            case "round":
                return self._render_round(args)
            case "trunc":
                return self._render_trunc(args)
            case "div":
                return self._render_div(self._with_guarded_divisor(args))
            case "log":
                return self._guard_log_domain(args)
            case "greatest" | "least":
                return self._render_extremum(name, args)
            case "date_trunc":
                unit = _unit_of(args[0])
                if unit == "week":
                    return self._render_week_floor(args[1])
                return self._render_date_trunc(unit, args[1])
            case "date_add":
                return self._render_date_add(_unit_of(args[0]), args[1], args[2])
            case "date_diff":
                unit = _unit_of(args[0])
                if unit == "week":
                    return self._render_week_diff(args[1], args[2])
                return self._render_date_diff(unit, args[1], args[2])
            case "extract":
                return self._render_extract(_unit_of(args[0]), args[1])
            case "last_day":
                return self._render_last_day(args[0])
            case "current_date":
                return self._render_today(self._render_current_date())
            case "current_timestamp":
                return self._render_current_timestamp()
            case "current_time":
                return self._render_current_time()
            case "cast":
                return self._render_cast_call(args)
            case "to_number":
                return self._render_to_number(args)
            case "json_value":
                return self._render_json_value(args)
            case _:
                return self._render_named_function(name, args)

    #: A number, as a POSIX regular expression: an optional sign, digits with an
    #: optional fractional part or a bare fraction, and an optional exponent.
    #: ``to_number`` tests against it on **every** dialect, and *before* the
    #: conversion rather than around it. Before, because MySQL's failure is a
    #: silent 0 that nothing downstream can tell from a genuine zero. Every
    #: dialect, because it is the definition of "names a number" the entry
    #: promises: a safe cast reads ``NaN`` and ``Infinity`` as numbers where
    #: this pattern does not, so testing only the engines without one would
    #: split the answer five against three.
    _NUMERIC_TEXT_RE = r"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$"

    #: The safe cast ``to_number`` converts with, for the engines whose safe
    #: cast is ``TRY_CAST``-shaped: DuckDB, Snowflake and Databricks by this
    #: name, BigQuery as ``SAFE_CAST``. ClickHouse, PostgreSQL, MySQL and Dremio
    #: do not use it at all - they override ``_render_safe_number_cast``, having
    #: a per-type ``OrNull`` conversion or no safe cast whatsoever.
    _TRY_CAST_FN = "TRY_CAST"

    def _render_to_number(self, args: list[Expr]) -> str:
        """``CASE WHEN <trimmed text> names a number THEN <safe cast> END``.

        One shape on all eight, and the pattern is what makes the entry's claim
        true rather than nearly true. The engines with a safe cast also accept
        the special float tokens - ``TRY_CAST('NaN' AS DOUBLE)`` is nan on
        DuckDB and ClickHouse - where the three without one answer NULL,
        because a pattern for a decimal numeral does not match ``NaN`` or
        ``Infinity``. Testing everywhere settles it at NULL, which is the
        answer the entry promises for text that does not name a number, and
        those tokens do not name one in decimal notation.

        The safe cast stays *inside* the test on the engines that have one: a
        pattern says whether the text is a numeral, not whether the numeral
        fits, and a 400-digit one still has to not raise.

        The argument goes through this dialect's string type first. It is not
        always text - ``to_number(4.6)`` is an accepted call - and DuckDB has no
        ``trim(DECIMAL)``, so trimming the argument as it arrives fails to
        compile. The round trip is exact: measured on DuckDB, PostgreSQL and
        ClickHouse, a double through the engine's own text form and back is the
        same double, including 1e308 and a 17-digit mantissa.
        """
        as_text = self._as_text_expr(args[0])
        trimmed = self._render_named_function("trim", [as_text])
        return self._render_numeric_text_guard(as_text, self._render_safe_number_cast(trimmed))

    def _as_text_expr(self, value: Expr) -> Expr:
        """*value* as this dialect's string type, so text functions can read it."""
        return Cast(expr=value, type_name=self.render_obml_type(SimpleType(name="string")))

    def _render_safe_number_cast(self, trimmed: str) -> str:
        """The conversion inside the test: a safe cast where the engine has one.

        ``TRY_CAST`` on DuckDB, Snowflake and Databricks; ``SAFE_CAST`` on
        BigQuery, spelled through ``_TRY_CAST_FN``. ClickHouse has a per-type
        ``OrNull`` conversion instead, and PostgreSQL, MySQL and Dremio have
        none at all - all four override this.
        """
        return (
            f"{self._TRY_CAST_FN}({trimmed} AS {self.render_obml_type(SimpleType(name='double'))})"
        )

    def _render_numeric_text_guard(self, value: Expr, convert: str) -> str:
        """``CASE WHEN <trimmed> matches a number THEN <convert> END``.

        The test goes through :meth:`compile_regex_match`, which already knows
        each engine's spelling - ``~`` on PostgreSQL, ``REGEXP`` on MySQL,
        ``REGEXP_LIKE`` by default, which is Dremio's.
        """
        trimmed = FunctionCall(name="trim", args=[value])
        test = self.compile_regex_match(trimmed, self._NUMERIC_TEXT_RE, negated=False)
        return f"CASE WHEN {test} THEN {convert} END"

    def _render_cast_call(self, args: list[Expr]) -> str:
        """``cast(x, 'decimal(18, 2)')`` through this dialect's own cast.

        No dialect overrides this one. The target is an OBML type, so the whole
        of the per-engine difference is already inside ``cast_to_obml_type``
        and its type map: BigQuery's ROUND wrap for a parameterized decimal,
        MySQL's widening to 38 digits, ClickHouse's ``Nullable`` and its
        rounding to the target scale. An override here would be a second place
        for the same knowledge to live.
        """
        target = _cast_target_of(args[1])
        # ``compile_expr`` only routes here once the target is a literal this
        # catalog takes, so this holds; the assert says so rather than the
        # reader having to go and check.
        assert target is not None
        return self.compile_expr(self.cast_to_obml_type(args[0], target))

    def _render_json_value(self, args: list[Expr]) -> str:
        """Default: ANSI ``JSON_VALUE(x, path)``, taking the path verbatim.

        Correct as measured on BigQuery. ClickHouse accepts the same spelling
        but returns the empty string rather than NULL for an absent path, and
        DuckDB's ``JSON_VALUE`` leaves the result quoted, so both override, as
        do Postgres, Snowflake, Databricks and MySQL, which have no
        ``JSON_VALUE`` at all.
        """
        doc = self.compile_expr(args[0])
        path = _json_path_of(args[1])
        return f"JSON_VALUE({doc}, {self._quote_text(path)})"

    def _quote_text(self, text: str) -> str:
        """A string literal carrying *text*, escaped for this dialect."""
        return self.compile_expr(Literal.string(text))

    def _render_named_function(self, name: str, args: list[Expr]) -> str:
        """Render ``NAME(arg, ...)`` using this dialect's spelling of *name*."""
        sql_name = self._SCALAR_FUNCTION_NAMES.get(name, name.upper())
        rendered = ", ".join(self.compile_expr(a) for a in args)
        return f"{sql_name}({rendered})"

    def _render_substring(self, args: list[Expr]) -> str:
        """``substring(x, start, len?)``; a negative *start* written out counts
        from the end.

        ``substring(x, -k)`` is the last *k* characters, ``RIGHT(x, k)``, and
        ``substring(x, -k, n)`` the first *n* of them, ``LEFT(RIGHT(x, k), n)``.
        Measured, every engine's ``RIGHT`` gives the whole text when *k* is
        longer than it, so ``substring('abcdef', -7, 2)`` is ``'ab'`` on all
        nine, where a negative start passed to ``SUBSTRING`` answered up to five
        ways (Postgres does not count from the end at all). The text appears
        once. A start computed from data reaches the engine's own ``SUBSTRING``
        unchanged, as does a NULL written out: whether it is negative is not
        known before the query runs.
        """
        start = args[1]
        written = start.value if isinstance(start, Literal) else None
        if not isinstance(written, int) or isinstance(written, bool) or written >= 0:
            return self._render_named_function("substring", args)
        if any(isinstance(arg, Literal) and arg.value is None for arg in args[2:]):
            return self._render_named_function("substring", args)
        last = self._render_right(self.compile_expr(args[0]), -written)
        if len(args) == 2:
            return last
        return self._render_left(last, self.compile_expr(args[2]))

    def _render_right(self, text_sql: str, count: int) -> str:
        """The last *count* characters of *text_sql*, all of it when shorter:
        ``RIGHT``, which every engine but Oracle has."""
        return f"RIGHT({text_sql}, {count})"

    def _render_left(self, text_sql: str, count_sql: str) -> str:
        """The first *count_sql* characters of *text_sql*: ``LEFT``."""
        return f"LEFT({text_sql}, {count_sql})"

    def _render_concat(self, args: list[Expr]) -> str:
        """Default: native ``CONCAT``, which propagates NULL on ClickHouse,
        MySQL, Snowflake, BigQuery and Databricks — the catalog's rule.
        DuckDB, Postgres and Dremio skip NULL arguments and override.
        """
        return self._render_named_function("concat", args)

    def _render_infix(self, sql: str) -> str:
        """Parenthesise a rewrite that emits an infix operator.

        ``compile_expr`` hands a ``FunctionCall``'s rendering straight to the
        surrounding expression and treats it as an atom, so a renderer that
        expands a call into ``a * b`` or ``a / b`` has to bracket itself or the
        surrounding operators bind into it: ``10 / trunc(2.5)`` on Databricks
        would compile to ``10 / SIGN(2.5) * FLOOR(ABS(2.5))``, which is 20
        rather than 5, and ``10 / log(2, 8)`` on Dremio to
        ``10 / LOG10(8) / LOG10(2)``.

        A call that stays a call needs nothing; this is only for the rewrites
        that do not.
        """
        return f"({sql})"

    def _render_concat_operator_chain(self, args: list[Expr]) -> str:
        """``(a || b || ...)`` — the NULL-propagating form on engines whose
        ``CONCAT`` skips NULLs but whose ``||`` does not.

        Operands are rendered one level above ``||``'s own precedence so a
        child that binds equally loosely keeps its parens: Postgres reads
        ``'x' || a - b`` as ``('x' || a) - b``. The chain itself is wrapped
        because ``compile_expr`` treats a function call as an atom and gives
        the result no parens of its own.
        """
        chain = " || ".join(self.compile_expr(a, _parent_prec=self._PREC_ADD + 1) for a in args)
        return f"({chain})"

    def _render_null_guard(self, inner_sql: str, args: list[Expr]) -> str:
        """``CASE WHEN a IS NULL OR ... THEN NULL ELSE <inner_sql> END``.

        The portable way to make a NULL-skipping function propagate NULL: used
        by ``concat`` on Dremio and by ``greatest`` / ``least`` on the four
        engines that skip. Verbose, but it does not depend on the engine having
        a NULL-aware alternative, and it is type-agnostic where a sentinel
        value (a negative infinity for a numeric ``greatest``) would not be.
        """
        guards = " OR ".join(
            f"{self.compile_expr(a, _parent_prec=self._PREC_CMP + 1)} IS NULL" for a in args
        )
        return f"CASE WHEN {guards} THEN NULL ELSE {inner_sql} END"

    def _render_concat_null_guard(self, args: list[Expr]) -> str:
        """``concat`` for an engine whose ``CONCAT`` skips NULL arguments and
        whose ``||`` cannot be shown to behave differently.
        """
        return self._render_null_guard(self._render_named_function("concat", args), args)

    def _render_length(self, args: list[Expr]) -> str:
        """Default: ``LENGTH``, which counts characters everywhere except
        ClickHouse and MySQL — both of which override.
        """
        return self._render_named_function("length", args)

    def _render_position(self, args: list[Expr]) -> str:
        """Default: ANSI ``POSITION(needle IN haystack)``.

        Accepted by DuckDB, Postgres, ClickHouse, MySQL, Snowflake, Databricks
        and Dremio; BigQuery has no ``POSITION`` at all and overrides.
        """
        needle = self.compile_expr(args[0])
        haystack = self.compile_expr(args[1])
        return f"POSITION({needle} IN {haystack})"

    def _render_split_part(self, args: list[Expr]) -> str:
        """Default: native ``SPLIT_PART(x, delim, n)``."""
        return self._render_named_function("split_part", args)

    def _render_starts_with(self, args: list[Expr]) -> str:
        """Default: native ``STARTS_WITH(x, prefix)``."""
        return self._render_named_function("starts_with", args)

    def _render_ends_with(self, args: list[Expr]) -> str:
        """Default: native ``ENDS_WITH(x, suffix)``."""
        return self._render_named_function("ends_with", args)

    #: The widest scale this engine's decimal type carries. Rounding to that
    #: many places or more leaves every value it can hold unchanged, so the
    #: call is the identity there and needs no arithmetic at all.
    _MAX_ROUND_DIGITS: int = 0

    #: The largest power of ten a factor can be and still be a finite double.
    #: Not a property of the decimal type: the factor has to out-scale whatever
    #: arrives, and a float column reaches far past any DECIMAL. Past this, no
    #: representable factor is coarse enough and the answer is zero instead.
    _MAX_ROUND_MAGNITUDE: int = 308

    #: Set by an engine that rounds its float type to even and needs the
    #: add-half-and-truncate rewrite. ``None`` means the native ROUND is right.
    _ROUND_TRUNCATE_FN: str | None = None

    def _round_digits(self, args: list[Expr]) -> int | None:
        """The digit count as an integer, or ``None`` when it is computed.

        Read only from an integer literal, which is what a model formula
        writes. Returned unbounded: the two ends are not symmetric and each
        dialect handles them where the meaning is clear, in
        :meth:`_render_round`.
        """
        if len(args) < 2:
            return 0
        digits = args[1]
        # bool is a subclass of int, and `round(x, true)` is not a digit count.
        if (
            isinstance(digits, Literal)
            and isinstance(digits.value, int)
            and not isinstance(digits.value, bool)
        ):
            return digits.value
        return None

    @staticmethod
    def _decimal_half(digits: int) -> str:
        """Half of the last place *digits* keeps, written out exactly.

        ``0.5`` at 0 places, ``0.005`` at 2, ``50`` at -2. Spelled rather than
        computed, so no float is involved in producing it.
        """
        if digits >= 0:
            return "0." + "0" * digits + "5"
        return "5" + "0" * (abs(digits) - 1)

    def _round_half_sql(self, half: str) -> str:
        """Spell *half* so this engine reads it as an exact decimal."""
        return half

    def _round_half_computed(self, digits_sql: str) -> str:
        """The same half when the digit count is only known at run time."""
        return f"0.5 * POW(10, -({digits_sql}))"

    def _round_decimal_cast(self, value_sql: str) -> str | None:
        """An exact-decimal cast to put under the native ``ROUND``.

        ``None`` unless the engine both rounds its float type to even *and* has
        a decimal type wide enough to take any value unharmed, which of the
        eight is true only of PostgreSQL and its unbounded ``numeric``.
        """
        return None

    def _render_round(self, args: list[Expr]) -> str:
        """Ties away from zero, which three engines do not do for floats.

        Measured, not assumed. ClickHouse, PostgreSQL and MySQL all use
        banker's rounding for their *float* type and away from zero for their
        *decimal* type - ``round(2.5)`` is 2 on a double and 3 on a numeric, on
        the same engine, and all three document it. ClickHouse is not the odd
        one out it was once described as. The other five need nothing.

        Two shapes cover the three, and which one an engine gets is decided by
        whether it has a decimal type that can hold anything:

        **PostgreSQL** does. Its ``numeric`` is unbounded, so casting to it
        names no width, loses nothing, and its own ROUND then rounds the way
        the catalog wants.

        **MySQL and ClickHouse** do not, so nothing is cast. Adding half of the
        last kept place and truncating is the same operation and needs no
        conversion: the arithmetic runs in whatever type arrived, and only the
        *half* is written as an exact decimal, which is what keeps a decimal
        operand exact while leaving a float a float.

        Casting either of those two was tried and measured worse. MySQL's
        DECIMAL is 65 digits split between the sides, so ``CAST(1e50 AS
        DECIMAL(65, 18))`` saturates silently to 999...9. ClickHouse's
        conversion from Float64 scales by a power of ten in floating point, so
        ``round(toDecimal256(1e19, 18))`` is 9999999999999999539 where DuckDB
        says 1e19, and an infinity cannot be converted at all.
        """
        cast_sql = self._round_decimal_cast(self.compile_expr(args[0]))
        if cast_sql is not None:
            # RawSQL: re-wraps SQL this dialect just rendered, so the argument
            # goes back through _render_named_function and picks up the
            # engine's own spelling of ROUND.
            return self._render_named_function("round", [RawSQL(sql=cast_sql), *args[1:]])
        if self._ROUND_TRUNCATE_FN is None:
            return self._render_named_function("round", args)

        value = self.compile_expr(args[0], _parent_prec=self._PREC_MUL)
        fn = self._ROUND_TRUNCATE_FN
        digits = self._round_digits(args)

        if digits is None:
            # A computed count cannot be spelled as a literal, and the fallback
            # is a float, so a decimal operand degrades. 2.25.0 did this too.
            n_sql = self.compile_expr(args[1])
            half = self._round_half_computed(n_sql)
            return f"{fn}({value} + SIGN({value}) * {half}, {n_sql})"

        if digits >= self._MAX_ROUND_DIGITS:
            # Rounding to at least as many places as the decimal type carries
            # leaves every value unchanged, so there is nothing to do. Saying
            # so is also the only correct answer at the ceiling: the half would
            # need one place *more* than the count, which is a scale the engine
            # cannot express, and rounding a value to its own scale must not
            # change it.
            return value

        if digits < 0:
            # Rounding to tens or hundreds. Not the same shape: the half would
            # have to be 5, 50, 500..., and truncating at a negative count
            # stops working once it passes the value's own magnitude - measured,
            # ClickHouse leaves 1e40 alone at -41 where the answer is 0. Divide
            # first, round at zero places, and put the scale back, which is
            # exact because the factor is an integer both ways.
            #
            # Bounding the *count* is what a clamp would do, and it is wrong
            # here: measured, round(9e64, -5000) is 0 while a factor of 10**65
            # leaves 9e64 sitting at 1e65, and 9e64 is an ordinary DECIMAL(65).
            # The factor has to out-scale the value, not the type.
            #
            # Past the largest finite double no factor can, so there is nothing
            # to divide by - but there is also nothing left to decide: a
            # granularity coarser than every representable number rounds all of
            # them to zero. SIGN carries a NULL through and reads an infinity as
            # 1, which is what DuckDB answers there too.
            if -digits > self._MAX_ROUND_MAGNITUDE:
                return self._render_infix(f"SIGN({value}) * 0")
            factor = 10**-digits
            half = self._round_half_sql("0.5")
            return self._render_infix(
                f"{fn}({value} / {factor} + SIGN({value}) * {half}, 0) * {factor}"
            )

        half = self._round_half_sql(self._decimal_half(digits))
        return f"{fn}({value} + SIGN({value}) * {half}, {digits})"

    def _render_trunc(self, args: list[Expr]) -> str:
        """Default: native ``TRUNC(x[, n])``, truncating toward zero."""
        return self._render_named_function("trunc", args)

    def _render_trunc_by_floor(self, args: list[Expr]) -> str:
        """``(sign(x) * floor(abs(x) * 10^n) / 10^n)`` — truncation for an
        engine with no numeric truncation of its own.

        Via the absolute value so the result goes toward zero rather than down:
        ``floor(-1.9)`` is -2 where the catalog documents -1. ``sign(0)`` is 0,
        which keeps zero at zero.

        Wrapped, like every rewrite that emits an infix operator: see
        :meth:`_render_infix`.
        """
        value = self.compile_expr(args[0], _parent_prec=self._PREC_MUL)
        if len(args) == 1:
            return self._render_infix(f"SIGN({value}) * FLOOR(ABS({value}))")
        scale = f"POWER(10, {self.compile_expr(args[1])})"
        return self._render_infix(f"SIGN({value}) * FLOOR(ABS({value}) * {scale}) / {scale}")

    def _with_guarded_divisor(self, args: list[Expr]) -> list[Expr]:
        """``div(a, b)`` with its divisor wrapped so a zero yields NULL.

        ``div`` is a named function, so it never reaches the guard the ``/``
        operator gets (#319), and the engines disagree just as widely: measured,
        ``div(7, 0)`` returns NULL on DuckDB and MySQL and raises on PostgreSQL,
        BigQuery, Snowflake and ClickHouse.

        Guarded by rewriting the **argument** rather than the rendering, because
        every dialect spells this function differently - ``a // b``, ``DIV(a,
        b)``, ``intDiv``, ``a DIV b``, ``TRUNC(a / b)`` - and a guard applied to
        the argument is carried by all of them. ``nullif`` is itself a catalog
        entry, so it renders per dialect too.

        Applied at the dispatch site rather than inside ``_render_div``, so a
        dialect that overrides the rendering cannot drop the guard by doing so.
        The internal caller in ``_render_days_to_weeks`` divides by a literal 7
        and goes straight to ``_render_div``, unguarded, which is right.
        """
        if len(args) != 2:
            return args
        return [args[0], FunctionCall(name="nullif", args=[args[1], Literal.number(0)])]

    def _guard_log_domain(self, args: list[Expr]) -> str:
        """``log(base, x)`` outside its domain yields NULL rather than nonsense.

        The catalog exists to pin one meaning per function, and this one had
        four. Measured, for every undefined input - base of 1, base of 0, x of
        0, negative x - PostgreSQL, DuckDB, BigQuery and Snowflake raise, MySQL
        answers NULL, and **ClickHouse returns a number**: ``inf``, ``-0.0``,
        ``-inf`` and ``nan`` respectively. A silent ``inf`` flowing into an
        aggregate is the worst of the three, and the same reason #319 chose NULL
        for a zero divisor.

        Guarding only the base of 1 - the case that is literally a zero divisor,
        since ClickHouse and Dremio rewrite this as ``log10(x) / log10(base)`` -
        would leave its three neighbours silently wrong on the same engine, so
        the whole undefined domain is guarded together.

        A ``CASE`` is used rather than NULLIF-ing the arguments because the
        domain is not just "not zero": a negative ``x`` has no logarithm either.
        Verified that the guard holds for literal arguments too, on PostgreSQL,
        DuckDB and ClickHouse - constant folding does not evaluate the ``ELSE``
        branch and raise before the ``WHEN`` is considered.
        """
        rendered = self._render_log(args)
        if len(args) != 2:
            return rendered
        base = self.compile_expr(args[0])
        value = self.compile_expr(args[1])
        return self._render_infix(
            f"CASE WHEN {base} <= 0 OR {base} = 1 OR {value} <= 0 THEN NULL ELSE {rendered} END"
        )

    def _render_div(self, args: list[Expr]) -> str:
        """Default: native ``DIV(a, b)`` (BigQuery, Postgres)."""
        return self._render_named_function("div", args)

    def _render_div_by_truncation(self, args: list[Expr]) -> str:
        """``TRUNC(a / b)`` — integer division for an engine with no operator
        or function of its own, and whose ``/`` is float division.
        """
        left = self.compile_expr(args[0], _parent_prec=self._PREC_MUL)
        right = self.compile_expr(args[1], _parent_prec=self._PREC_MUL + 1)
        return f"TRUNC({left} / {right})"

    def _render_div_operator(self, args: list[Expr], operator: str) -> str:
        """``(a <op> b)`` for the engines whose integer division is an operator.

        Wrapped because ``compile_expr`` treats a function call as an atom and
        gives the result no parens of its own.
        """
        left = self.compile_expr(args[0], _parent_prec=self._PREC_MUL)
        right = self.compile_expr(args[1], _parent_prec=self._PREC_MUL + 1)
        return f"({left} {operator} {right})"

    def _render_log(self, args: list[Expr]) -> str:
        """Default: native ``LOG(base, x)``."""
        return self._render_named_function("log", args)

    # ---- date/time ---------------------------------------------------------
    #
    # These take the unit already extracted and lower-cased, because every one
    # of them has to switch on it: the unit is a keyword on BigQuery and
    # ClickHouse, a quoted string on Snowflake, an interval qualifier on MySQL,
    # and a different expression per unit on Postgres. A call whose unit is not
    # a literal from the vocabulary never reaches here — ``compile_expr``
    # leaves it to the pass-through path, and the validator reports it.

    _SQL_UNITS: dict[str, str] = {unit: unit.upper() for unit in TIME_UNITS}
    """Canonical unit → the keyword this dialect spells it with."""

    fiscal_year_start_month: int = 1
    """The month (1-12) a fiscal quarter's and year's periods are counted from.

    Set per compile from ``settings.fiscalYearStartMonth`` by the pipeline, like
    :attr:`week_start`.
    """

    week_start: WeekStart = WeekStart.MONDAY
    """Which day ``date_trunc('week', …)`` rounds down to.

    Set per compile from ``settings.weekStart`` by the pipeline, which builds a
    fresh dialect for each query, so one model's calendar cannot leak into
    another's.
    """

    today_zone: str | None = None
    """The zone today's date is counted in, where the model reads its
    timestamps in one: ``settings.queryTimezone``. Unset, today is the
    database session's.

    Set per compile by the pipeline, as :attr:`week_start` is. A filter on
    today compares a column read in the query zone with today's date, so the
    two have to be counted in one zone: on BigQuery, whose ``CURRENT_DATE`` is
    UTC's by default, a model in New York saw no rows for today from 19:00 on.
    """

    def _render_today(self, session_today: str) -> str:
        """Today's date in :attr:`today_zone`, else *session_today*, the session's."""
        if self.today_zone is None:
            return session_today
        return self._render_today_in_zone(self.today_zone)

    def _render_today_in_zone(self, zone: str) -> str:
        """Default: the current instant read in *zone*, as a date.

        Each dialect reads it as :meth:`_render_in_timezone` reads a timestamp
        column that knows its instant, so today and the column are read alike,
        whatever zone the session runs in. ``CURRENT_TIMESTAMP`` is a
        ``timestamptz`` on DuckDB and Postgres, read with ``AT TIME ZONE``.
        """
        return f"CAST((CURRENT_TIMESTAMP AT TIME ZONE {self._quote_zone(zone)}) AS DATE)"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """Default: ANSI ``AT TIME ZONE``, which DuckDB and Postgres share.

        A naive value is first declared to be in *from_zone*, then read in
        *zone*; an aware one already knows its instant and is only read.
        """
        rendered = self.compile_expr(value, _parent_prec=self._PREC_CMP + 1)
        if from_zone is not None:
            rendered = f"{rendered} AT TIME ZONE {self._quote_zone(from_zone)}"
        return self._render_infix(f"{rendered} AT TIME ZONE {self._quote_zone(zone)}")

    offset_is_the_values_own: bool = False
    """Whether a timestamp read in a zone keeps the offset of each value and
    compares as the moment it is, which :meth:`render_wall_clock` then leaves
    out to compare its clock time."""

    def render_wall_clock(self, value: Expr, zone: str | None) -> str:
        """The clock time of *value* (:class:`WallClock`), in SQL."""
        raise NotImplementedError

    def shows_period_offset(self, grain: TimeGrain | None, zone: str | None) -> bool:
        """Whether a period at *grain*, or the time itself without one, is shown as
        the moment its clock time is in *zone*, the query's (:class:`PeriodOffset`),
        where it is a clock time inside the query."""
        return self.offset_is_the_values_own

    def render_period_offset(self, node: PeriodOffset) -> str:
        """The moment of the clock time a period starts at (:class:`PeriodOffset`),
        in SQL."""
        raise NotImplementedError

    def render_utc_period(self, node: UtcPeriod) -> str:
        """The UTC time a time is, or its period starts at (:class:`UtcPeriod`): the
        start of its clock time's period, moved back by its offset."""
        utc = self.compile_expr(node.utc)
        if node.grain is None:
            return utc
        start = self.render_time_grain(node.clock, TimeGrain(node.grain))
        return self.minus_offset(self.compile_expr(start), utc, self.compile_expr(node.clock))

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """*value*, a clock time, moved back by the offset *clock* is ahead of
        *utc*, the same time read in UTC. The two share their fraction of a
        second, so the offset is whole seconds. DuckDB and Postgres subtract the
        interval between them."""
        return f"({value} - ({clock} - {utc}))"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """A UTC time as the moment it is (:class:`UtcMoment`): DuckDB and Postgres
        read it in UTC, a ``timestamptz``."""
        return f"({self.compile_expr(node.expr)} AT TIME ZONE 'UTC')"

    def _compile_in_list(self, node: InList, _parent_prec: int) -> str:
        """``x IN (...)``, or ``NOT IN``."""
        vals = ", ".join(self.compile_expr(v) for v in node.values)
        op = "NOT IN" if node.negated else "IN"
        sql = f"{self.compile_expr(node.expr, _parent_prec=self._PREC_CMP + 1)} {op} ({vals})"
        return self._wrap_if_lower(sql, self._PREC_CMP, _parent_prec)

    _MOMENT_DIGITS: int = 6
    """The digits of a second a timestamp keeps; the rest of a value's are cut."""

    def _moment_time(self, moment: Moment) -> str:
        """The date and time of *moment*, cut to the digits a timestamp keeps."""
        whole, _, fraction = moment.clock.partition(".")
        digits = fraction[: self._MOMENT_DIGITS].rstrip("0")
        return f"{whole}.{digits}" if digits else whole

    def _moment_text(self, moment: Moment) -> str:
        """*moment* with its offset, as a string literal."""
        return self.quote_string_literal(f"{self._moment_time(moment)}{moment.offset}")

    def _render_moment_value(self, moment: Moment) -> str:
        """*moment* as a timestamp that knows its instant.

        Default: ``timestamptz``, which DuckDB and Postgres share.
        """
        return f"CAST({self._moment_text(moment)} AS TIMESTAMPTZ)"

    def _render_moment_in(self, moment: Moment, zone: str) -> str:
        """The clock time of *moment* in *zone*, as a column read there has it."""
        return self._render_clock_in(self._render_moment_value(moment), zone)

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """The clock time *value_sql*, a timestamp as :meth:`_render_moment_value`
        writes one, shows in *zone*: as a column stored without a zone there
        compares it."""
        return self._render_infix(f"{value_sql} AT TIME ZONE {self._quote_zone(zone)}")

    def render_moment(self, moment: Moment) -> str:
        """*moment* as a column is stored (:class:`Moment`), in SQL."""
        if moment.stored_in is not None:
            return self._render_moment_in(moment, moment.stored_in)
        return self._render_moment_value(moment)

    def render_moment_clock(self, node: MomentClock) -> str:
        """The clock time of a moment in a zone (:class:`MomentClock`), in SQL."""
        return self._render_moment_in(node.moment, node.zone)

    def _quote_zone(self, zone: str) -> str:
        """A time zone name as a SQL string literal."""
        return self.quote_string_literal(zone)

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """Default: ``DATE_TRUNC('unit', x)``, unit first and quoted.

        Only ever called for the model's own week start; a Sunday week is
        routed to :meth:`_render_week_start_sunday` by the dispatcher, so a
        dialect overriding this one does not have to remember the calendar.
        """
        return f"DATE_TRUNC('{unit}', {self.compile_expr(value)})"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """Default: step back to the preceding Sunday by the ANSI day-of-week.

        ``EXTRACT(DOW …)`` numbers Sunday as 0 on DuckDB and Postgres, so the
        offset is the number itself. Engines that number differently, or that
        have a week-start argument of their own, override.
        """
        rendered = self.compile_expr(value)
        return self._render_infix(
            f"DATE_TRUNC('day', {rendered}) - EXTRACT(DOW FROM {rendered}) * INTERVAL '1 day'"
        )

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """Default: ``x + n * INTERVAL '1 unit'``.

        Multiplication rather than ``INTERVAL n unit`` because *n* is an
        expression in a real model, and Postgres and DuckDB only accept a
        constant inside an interval literal.
        """
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        return self._render_infix(
            f"{self.compile_expr(value, _parent_prec=self._PREC_ADD)} + {n} * INTERVAL '1 {unit}'"
        )

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """Default: ``DATE_DIFF('unit', start, end)``, counting boundaries."""
        return f"DATE_DIFF('{unit}', {self.compile_expr(start)}, {self.compile_expr(end)})"

    def _fiscal_floor(self, value: Expr, grain: TimeGrain) -> Expr:
        """The first day of *value*'s fiscal quarter or year, per the model's calendar.

        The calendar truncation of the date moved back by the months the fiscal
        periods start late, moved forward again: with a July start, 2026-08-15
        moves back to 2026-02-15, whose year starts 2026-01-01, so its fiscal year
        (FY2027) starts 2026-07-01. Written as the catalog's own ``date_trunc`` and
        ``date_add``, so each engine's handling of those carries over, and plain
        calendar truncation when the periods coincide.
        """
        calendar = Literal.string(calendar_grain(grain).value)
        shift = fiscal_shift(grain, self.fiscal_year_start_month)
        if shift == 0:
            return FunctionCall(name="date_trunc", args=[calendar, value])
        month = Literal.string("month")
        back = FunctionCall(name="date_add", args=[month, Literal.number(-shift), value])
        floor = FunctionCall(name="date_trunc", args=[calendar, back])
        return FunctionCall(name="date_add", args=[month, Literal.number(shift), floor])

    def _render_week_floor(self, value: Expr) -> str:
        """The start of *value*'s week, per the model's calendar."""
        if self.week_start is WeekStart.SUNDAY:
            return self._render_week_start_sunday(value)
        return self._render_date_trunc("week", value)

    def _render_week_diff(self, start: Expr, end: Expr) -> str:
        """Week boundaries crossed, for every dialect and both calendars.

        Not the engine's own week difference, for two reasons. It counts the
        engine's week boundaries, Monday's on all but BigQuery, so it answers
        the wrong number as soon as the model says Sunday. And the engines do
        not even agree on the question: from Sunday 2026-08-09 to Saturday
        2026-08-15, one Monday apart, ClickHouse, Snowflake and BigQuery count
        the boundary and answer 1, while DuckDB and MySQL count whole seven-day
        spans and answer 0, and Postgres has no week difference at all.

        Truncating both ends to the model's week start and dividing the day
        difference by seven gives the boundary count the catalog documents,
        through this dialect's own truncation, day difference and integer
        division rather than an eighth dialect-specific rewrite.
        """
        # RawSQL: re-wraps SQL this dialect just rendered so the composition
        # runs through its own truncation, day difference and integer division
        # rather than an eighth copy of per-engine week arithmetic. Nothing
        # user-authored enters here.
        left = RawSQL(sql=self._render_week_floor(start))
        right = RawSQL(sql=self._render_week_floor(end))
        days = RawSQL(sql=self._render_date_diff("day", left, right))
        return self._render_div([days, Literal.number(7)])

    def _render_extract(self, unit: str, value: Expr) -> str:
        """Default: ANSI ``EXTRACT(UNIT FROM x)``."""
        if unit == "day_of_week":
            return self._render_iso_day_of_week(value)
        return f"EXTRACT({self._SQL_UNITS[unit]} FROM {self.compile_expr(value)})"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """Monday 1 to Sunday 7. Default: ``EXTRACT(ISODOW ...)``, measured on
        DuckDB, Postgres and ClickHouse; the other five override."""
        return f"EXTRACT(ISODOW FROM {self.compile_expr(value)})"

    def _render_sunday_first_as_iso(self, sunday_first_sql: str) -> str:
        """ISO numbering from a Sunday 1 to Saturday 7 one (BigQuery, Dremio)."""
        return f"(MOD({sunday_first_sql} + 5, 7) + 1)"

    def _render_last_day(self, value: Expr) -> str:
        """Default: native ``LAST_DAY(x)``."""
        return f"LAST_DAY({self.compile_expr(value)})"

    def _render_current_date(self) -> str:
        """Default: ``CURRENT_DATE()``. Postgres rejects the parentheses."""
        return "CURRENT_DATE()"

    def _render_current_timestamp(self) -> str:
        """The wall clock now, without a zone: in :attr:`today_zone`, the zone
        today is counted in, else the database session's."""
        if self.today_zone is None:
            return self._render_session_timestamp()
        return self._render_now_in_zone(self.today_zone)

    def _render_session_timestamp(self) -> str:
        """Default: ``LOCALTIMESTAMP``, the session's wall clock (Postgres)."""
        return "LOCALTIMESTAMP"

    def _render_now_in_zone(self, zone: str) -> str:
        """Default: the current instant read in *zone*, a ``timestamp``.

        As :meth:`_render_today_in_zone`, without the cast to a date:
        ``CURRENT_TIMESTAMP`` is a ``timestamptz`` on DuckDB and Postgres, and
        ``AT TIME ZONE`` reads it as the wall clock there.
        """
        return f"(CURRENT_TIMESTAMP AT TIME ZONE {self._quote_zone(zone)})"

    def _render_current_time(self) -> str:
        """Default: the time part of :meth:`_render_current_timestamp`."""
        return f"CAST({self._render_current_timestamp()} AS TIME)"

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """Default: native ``GREATEST`` / ``LEAST``, which propagate NULL on
        MySQL, Snowflake and BigQuery — the catalog's rule. DuckDB, Postgres,
        ClickHouse and Databricks skip NULL arguments and override.
        """
        return self._render_named_function(name, args)

    def _check_aggregation_supported(self, name: str) -> None:
        """Raise ``UnsupportedAggregationError`` when the dialect doesn't support
        the given aggregation. Matches case-insensitively against
        ``capabilities.unsupported_aggregations`` (lowercase OBML names).

        Existing per-function compile overrides (``_compile_mode``,
        ``_compile_median``) still raise directly — this generic gate is a
        catch-all for purely-standard aggregations like ``REGR_SLOPE`` where
        no special compile path exists.
        """
        if name.lower() in {a.lower() for a in self.capabilities.unsupported_aggregations}:
            raise UnsupportedAggregationError(self.name, name.lower())

    def _compile_median(self, args: list[Expr]) -> str:
        """Compile MEDIAN — default uses MEDIAN(col), the exact continuous median.

        Snowflake and Databricks; every other dialect overrides it.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"MEDIAN({col_sql})"

    #: A statistical aggregate's name on this engine, where the standard name
    #: means something else here.
    _STATISTIC_NAMES: dict[str, str] = {}

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """Compile a statistical aggregate: the standard deviations, variances,
        covariances, ``CORR`` and the regression line.

        ``STDDEV`` and ``VARIANCE`` are the sample statistics, ``STDDEV_SAMP``
        and ``VAR_SAMP``, as they are on seven of the eight engines; MySQL
        renames them (:attr:`_STATISTIC_NAMES`). Where the SQL standard leaves
        a statistic undefined - a sample statistic of one value, a correlation
        of a constant column - it is NULL, which a dialect whose engine answers
        ``NaN``, ``inf`` or an error there makes explicit.
        """
        function = self._STATISTIC_NAMES.get(name, name)
        args_sql = ", ".join(self.compile_expr(a) for a in args)
        return f"{function}(DISTINCT {args_sql})" if distinct else f"{function}({args_sql})"

    @staticmethod
    def percentile_ratio(fraction: Decimal) -> tuple[int, int]:
        """A percentile's *fraction* as an integer ratio ``(numerator, 10 **
        places)``: 0.9 is ``(9, 10)``.

        The renderings that find a position themselves (``0.3`` of 10 values
        is the 3rd) compute it in integers: as a double, ``0.3 * 10`` is
        3.0000000000000004, whose ceiling is the 4th.
        """
        exponent = fraction.as_tuple().exponent
        places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
        denominator = 10**places
        return int(fraction * denominator), denominator

    #: Whether ``PERCENTILE_CONT`` orders the values as doubles. Its own result
    #: type cuts digits otherwise: DuckDB keeps a DECIMAL's scale, Dremio loses
    #: small DECIMAL values (as their medians do), and Snowflake truncates to
    #: three places (3.799 for 3.8, 1.000 for 1.00009 over integers).
    _percentile_cont_over_doubles = False

    def _compile_percentile(self, name: str, args: list[Expr], fraction: Decimal) -> str:
        """Compile PERCENTILE_CONT / PERCENTILE_DISC as the ordered-set aggregate.

        ``PERCENTILE_CONT(f)`` interpolates between the two values around the
        position ``f * (n - 1)``; ``PERCENTILE_DISC(f)`` is the first value
        whose cumulative share of the group reaches ``f``. Postgres, DuckDB,
        Snowflake, Databricks and Dremio agree on both (probed at 0.1, 0.25,
        0.3, 0.5, 0.75 and 0.9 of 1..10); the others override it.
        """
        value = args[0]
        if name == "PERCENTILE_CONT" and self._percentile_cont_over_doubles:
            value = Cast(expr=value, type_name="DOUBLE")
        col_sql = self.compile_expr(value)
        literal = self.compile_expr(Literal(value=fraction))
        return f"{name}({literal}) WITHIN GROUP (ORDER BY {col_sql})"

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """Compile LAST / FIRST: the value at the greatest / least key.

        Rows whose value or key is NULL are skipped, and a tie on the key goes
        to the greatest (LAST) or least (FIRST) value, so every engine answers
        the same. The vendors' own ``first`` / ``last`` (DuckDB, Databricks,
        ClickHouse's ``any``) take the first row met, not an ordered one, and
        their ordered ``MAX_BY`` / ``arg_max`` break ties arbitrarily (Snowflake
        answered 5 of the tied 5 and 7), so each override orders by the pair.

        The default is Postgres': the first of the values ordered by key and
        value, which keeps the column's type.
        """
        v = self.compile_expr(value)
        k = self.compile_expr(key)
        direction = "DESC" if last else "ASC"
        return (
            f"(ARRAY_AGG({v} ORDER BY {k} {direction}, {v} {direction})"
            f" FILTER (WHERE {v} IS NOT NULL AND {k} IS NOT NULL))[1]"
        )

    def _compile_mode(self, args: list[Expr]) -> str:
        """Compile MODE — default uses MODE(col).

        Works for Snowflake and Databricks. Postgres, ClickHouse, and Dremio override.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"MODE({col_sql})"

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """Compile LISTAGG — default uses LISTAGG(col, sep) WITHIN GROUP (ORDER BY ...).

        Works for Snowflake and Dremio. Postgres, ClickHouse, and Databricks override.
        """
        sep = separator if separator is not None else ","
        col_sql = self.compile_expr(args[0]) if args else "''"
        distinct_sql = "DISTINCT " if distinct else ""
        result = f"LISTAGG({distinct_sql}{col_sql}, {self.quote_string_literal(sep)})"
        if order_by:
            ob = ", ".join(self.compile_order_by(o) for o in order_by)
            result += f" WITHIN GROUP (ORDER BY {ob})"
        return result

    def _compile_cast(self, inner: Expr, type_name: str, *, source_exact: bool = False) -> str:
        """Render ``CAST(expr AS type)``. Dialects override to handle nullability."""
        resolved_type = self._resolve_type_name(type_name)
        return f"CAST({self.compile_expr(inner)} AS {resolved_type})"

    def _compile_checked_cast(self, inner: Expr, type_name: str) -> str:
        """Render a cast whose value is tested against the type's range first.

        Only a dialect that marks a cast so (``Cast.range_checked``) overrides
        this: Dremio, whose cast past a decimal's width returns 0. Elsewhere
        it is the plain cast.
        """
        return self._compile_cast(inner, type_name)

    # SQL operator precedence (higher = binds tighter). Used by the
    # precedence-aware emitter in ``compile_expr`` to skip wrapping a
    # child whose precedence is higher than its parent's required level.
    # Pre-v2.7.4 the emitter wrapped *every* operator unconditionally,
    # producing deeply-nested unreadable SQL (issue #79).
    _CLAUSE_ROOT_PREC = 0  # no surrounding context → no wrap
    _PREC_OR = 1
    _PREC_AND = 2
    _PREC_NOT = 3
    _PREC_CMP = 4  # =, <>, <, <=, >, >=, IS NULL, IN, BETWEEN, LIKE
    _PREC_ADD = 5  # +, -, ||
    _PREC_MUL = 6  # *, /, %
    _PREC_UNARY = 7  # unary -, +
    _PREC_ATOM = 100  # literals, column refs, function calls, CAST(...), CASE...END

    @staticmethod
    def _wrap_if_lower(sql: str, self_prec: int, parent_prec: int) -> str:
        """Wrap ``sql`` in ``(...)`` only when it would bind weaker than
        its parent — i.e. its precedence is strictly less than the
        parent's required level. ``parent_prec = 0`` (clause root) is
        always satisfied so the outermost expression never gets a
        redundant outer wrap.
        """
        if self_prec < parent_prec:
            return f"({sql})"
        return sql

    @classmethod
    def _binary_op_precedence(cls, op: str) -> int:
        """Return the precedence of a ``BinaryOp.op`` value."""
        up = op.upper().strip()
        if up == "OR":
            return cls._PREC_OR
        if up == "AND":
            return cls._PREC_AND
        if up in cls._NON_ASSOCIATIVE_OPS:
            return cls._PREC_CMP
        if up in ("+", "-", "||"):
            return cls._PREC_ADD
        if up in ("*", "/", "%", "//"):
            return cls._PREC_MUL
        # Unknown operator — wrap defensively. ``_PREC_OR`` and not
        # ``_CLAUSE_ROOT_PREC``: the root level means "no surrounding context",
        # so a child claiming it is never wrapped at all, which is the opposite
        # of defensive. Binding weaker than every operator that *is* known is
        # what makes the wrap happen.
        return cls._PREC_OR

    # Non-associative operators — children at the same precedence must
    # be wrapped on BOTH sides. SQL forbids chained comparisons
    # (``a >= b = c`` is a syntax error in every dialect we support),
    # subtraction and division are left-associative but ``a - (b - c)``
    # differs from ``a - b - c``, so the right operand is wrapped at
    # equal precedence — see the left-associative branch below.
    _NON_ASSOCIATIVE_OPS: frozenset[str] = frozenset(
        {
            "=",
            "<>",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
            "LIKE",
            "NOT LIKE",
            "IS DISTINCT FROM",
            "IS NOT DISTINCT FROM",
        }
    )

    #: The operators whose result is true or false.
    _CONDITION_OPS: frozenset[str] = _NON_ASSOCIATIVE_OPS | {"AND", "OR"}

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        """Render an infix binary expression *without* an outer wrap.

        The dispatcher in ``compile_expr`` decides whether to add an outer
        ``(...)`` wrap based on the parent's precedence. Dialects override
        to widen operand precision (e.g. ClickHouse decimal division) or
        special-case operators that don't translate one-to-one (e.g. MySQL
        string concat).
        """
        self_prec = self._binary_op_precedence(op)
        # Comparison + LIKE forbid chaining — wrap any equal-precedence
        # child on either side. Other ops are left-associative: left at
        # self_prec, right at self_prec + 1 so ``a - (b - c)`` keeps its
        # required parens.
        op_upper = op.upper().strip()
        if op_upper in ("AND", "OR"):
            # A chain is as deep as its length, and a query may have hundreds of
            # filters: rendered in a loop, it takes no more stack than one.
            condition = self._condition
            rights = [f" {op} {condition(right, _parent_prec=self_prec + 1)}"]
            while isinstance(left, BinaryOp) and left.op.upper().strip() == op_upper:
                rights.append(f" {left.op} {condition(left.right, _parent_prec=self_prec + 1)}")
                left = left.left
            return condition(left, _parent_prec=self_prec) + "".join(reversed(rights))
        if op_upper in self._NON_ASSOCIATIVE_OPS:
            left_sql = self.compile_expr(left, _parent_prec=self_prec + 1)
            right_sql = self.compile_expr(right, _parent_prec=self_prec + 1)
        else:
            left_sql = self.compile_expr(left, _parent_prec=self_prec)
            right_sql = self.compile_expr(right, _parent_prec=self_prec + 1)
        if op.strip() == "/":
            # NULLIF is an atom, so the divisor no longer needs its own parens.
            right_sql = self.guard_zero_divisor(right, self.compile_expr(right))
            left_sql = self.promote_dividend(left_sql)
        return f"{left_sql} {op} {right_sql}"

    def _compile_unary_op(self, op: str, operand: Expr, self_prec: int) -> str:
        """Render a prefix operator (``NOT``, ``-``) *without* an outer wrap,
        its operand at *self_prec*. Dialects override where an operand needs
        another spelling (BigQuery refuses a literal NULL one)."""
        if op.upper() == "NOT":
            return f"{op} {self._condition(operand, _parent_prec=self_prec)}"
        return f"{op} {self.compile_expr(operand, _parent_prec=self_prec)}"

    def promote_dividend(self, dividend_sql: str) -> str:
        """Promote a rendered dividend so that ``/`` divides integers exactly.

        On an engine whose ``/`` divides two integers as integers,
        ``COUNT(*) / 4`` is 0, not 0.25, and so is any metric whose formula
        divides integers. An override turns an integer into an exact decimal
        and must leave a double or a decimal at its own type and precision,
        which a cast to a fixed decimal would not (a double of 1e-12 rounds to
        0 in ``DECIMAL(38, 10)``). The dividend arrives rendered at the
        division's own precedence, and is rendered only once.
        """
        return dividend_sql

    def null_safe_equal(self, left: Expr, right: Expr, value_type: str | None = None) -> Expr:
        """``left = right`` that also holds where both are NULL: what the
        compiler joins the parts of a query on, so a NULL group finds its row.

        Spelled out (:func:`spelled_null_safe_equal`), which every engine reads.
        A dialect writes it otherwise where its engine answers this one wrongly
        or slowly. *value_type* is the OBML type of the values, where the
        compiler knows it (a dimension's, :func:`dimension_value_type`). Only
        the compiler's own conditions come here: an expression a model writes
        the same way is compiled as written.
        """
        return spelled_null_safe_equal(left, right)

    def raw_field_names(self, refs: Sequence[str]) -> list[str]:
        """The name each raw-mode field's column has in the result
        (``select.fields``), in the order of *refs*: its reference,
        ``DataObject.Column``, where the engine takes a dot in a column's name."""
        return list(refs)

    def value_in_leg(self, call: FunctionCall, value: Expr) -> Expr:
        """*value*, the argument of the aggregate *call*, as a fact's leg projects it
        for the same aggregate outside the union: as it is, unless the engine has to
        convert it where its own type is still known."""
        return value

    def union_integer_type(self, precision: int | None) -> str | None:
        """The type both sides of a ``UNION ALL`` cast an integer to: the value
        one leg projects and the NULL standing in for it in another
        (:func:`~orionbelt.compiler.resolution.union_integer_type`). *precision*
        is the column's ``sqlPrecision`` where it declares one. ``None`` where
        the engine's union keeps an integer's type without a cast."""
        return None

    def null_safe_equal_sql(
        self, left_sql: str, right_sql: str, value_type: str | None = None
    ) -> str:
        """:meth:`null_safe_equal` of two operands written already, for a
        planner that assembles its SQL as text (period-over-period's join of a
        period to its prior one)."""
        return f"({left_sql} = {right_sql} OR ({left_sql} IS NULL AND {right_sql} IS NULL))"

    def guard_zero_divisor(self, right: Expr | None, right_sql: str) -> str:
        """Wrap a divisor so that dividing by zero yields NULL, not chaos.

        Left alone, the same ratio means five different things across the
        supported engines: measured, ``SUM(a) / SUM(b)`` with a zero divisor
        returns ``inf`` on DuckDB, NULL on MySQL, and raises on PostgreSQL,
        BigQuery and ClickHouse. A semantic layer cannot promise that a measure
        means one thing everywhere and then hand back a number, a null and an
        error depending on the warehouse behind it.

        NULL is the answer chosen (#319). It reads naturally as "no value" in a
        BI tool, it is what MySQL already does, and it removes DuckDB's
        ``inf`` - the only one of the three outcomes that can silently corrupt
        a downstream figure rather than stopping.

        Applied where divisions are *compiled* rather than where they are
        built, so it covers a modeller's expression, the divisions OBSL
        generates itself, and all eight dialects without being remembered at
        each site. ``NULLIF`` renders identically everywhere, verified.

        A literal divisor that is plainly not zero is left unwrapped - there is
        nothing to guard, and the noise would show up in every snapshot.
        """
        if right is not None and isinstance(right, Literal):
            value = right.value
            if (
                isinstance(value, (int, float, Decimal))
                and not isinstance(value, bool)
                and value != 0
            ):
                return right_sql
        return f"NULLIF({right_sql}, 0)"

    def render_decimal_division_sql(self, left_sql: str, right_sql: str) -> str:
        """Render ``left / right`` as a true division, given raw SQL.

        Used by code paths that build division as string SQL (e.g. PoP
        comparison CTEs) rather than as ``BinaryOp`` AST nodes. The operands
        need not be decimals: a ratio of two counts is two bigints.

        **Do not override this** - override :meth:`_render_decimal_division`
        instead. This method exists to apply the zero-divisor guard (#319) in
        one place that a dialect cannot forget. It was overridden directly by
        ClickHouse and MySQL for operand widening, and when the guard moved
        here from ``pop_wrap`` those two overrides silently dropped it: a
        period-over-period ratio against a zero previous value went from NULL
        back to ILLEGAL_DIVISION on ClickHouse. Splitting the two concerns
        makes the guard structural rather than remembered.
        """
        return self._render_decimal_division(left_sql, self.guard_zero_divisor(None, right_sql))

    def _render_decimal_division(self, left_sql: str, right_sql: str) -> str:
        """The division itself, for dialects that need the operands widened.

        Default is SQL division of the promoted dividend, as a formula's ``/``
        has (:meth:`promote_dividend`); ClickHouse overrides it to divide in
        Float64. The divisor arrives already guarded.
        """
        return f"{self.promote_dividend(left_sql)} / {right_sql}"

    def render_pop_previous_value_sql(self, prev_sql: str, current_sql: str) -> str:
        """Render a ``previousValue`` PoP projection (the prior period's measure).

        Default is the prior value verbatim. Dremio overrides this because its
        executor miscompiles a self-joined CTE column projected on its own (see
        ``DremioDialect``); ``current_sql`` (``pop_base``'s measure) is supplied
        so a dialect can reference it in a value-preserving way if needed.
        """
        return prev_sql

    #: Whether ``COUNT(DISTINCT a, b)`` counts the distinct pairs, leaving out a
    #: row where one is NULL.
    counts_distinct_tuples: bool = False

    def _compile_multi_field_count(
        self, args: list[Expr], distinct: bool, kinds: list[str | None]
    ) -> str:
        """``COUNT`` of several columns, of the abstract types *kinds*: the rows
        where every one has a value, or the distinct tuples of them."""
        count = self._map_function_name("COUNT")
        if distinct and self.counts_distinct_tuples:
            return f"{count}(DISTINCT {', '.join(map(self.compile_expr, args))})"
        present = " AND ".join(
            f"{self.compile_expr(a, _parent_prec=self._PREC_CMP + 1)} IS NOT NULL" for a in args
        )
        if not distinct:
            return f"{count}(CASE WHEN {present} THEN 1 END)"
        return f"{count}(DISTINCT CASE WHEN {present} THEN {self._tuple_key(args, kinds)} END)"

    def tuple_field(self, value: Expr, kind: str | None) -> Expr:
        """*value*, of the abstract type *kind*, as a distinct count of tuples can
        compare it: as it is, or as text where the engine compares no value of its
        type. NULL stays NULL. The multi-fact plan carries it so through its
        union."""
        return value

    def _tuple_key(self, args: list[Expr], kinds: list[str | None]) -> str:
        """The tuple of *args*, none of them NULL, as one value that no other tuple
        has. As text: ``|0`` stands between two fields, and a ``|`` in a field
        becomes ``|1``. Joined by ``|`` alone, ``('a|b', 'c')`` and
        ``('a', 'b|c')`` were one."""
        fields = [f"REPLACE({self.compile_expr(self._as_text_expr(a))}, '|', '|1')" for a in args]
        return " || '|0' || ".join(fields)

    def compile(self, ast: Select) -> str:
        """Render a complete SQL AST to a dialect-specific string."""
        return self.compile_select(ast)

    def _compile_with(self, node: Select) -> str:
        """The ``WITH`` clause of *node*, or ``""`` when it has no CTEs."""
        cte_parts = []
        for cte in node.ctes:
            if isinstance(cte.query, RawSQL):
                cte_sql = cte.query.sql
            elif isinstance(cte.query, UnionAll):
                cte_sql = self.compile_union_all(cte.query)
            elif isinstance(cte.query, Except):
                cte_sql = self.compile_except(cte.query)
            else:
                cte_sql = self.compile_select(cte.query)
            cte_parts.append(f"{self.quote_identifier(cte.name)} AS (\n{cte_sql}\n)")
        return "WITH " + ",\n".join(cte_parts) if cte_parts else ""

    def compile_select(self, node: Select) -> str:
        """Compile a SELECT statement.

        A ``CUBE`` of more grouping sets than the engine takes in one query
        (:attr:`max_grouping_sets`: Snowflake's 128, so 7 dimensions) is the union
        of one query per chunk of its grouping sets (:meth:`_compile_in_chunks`).
        """
        limit = self.max_grouping_sets
        if node.grouping == "cube" and limit is not None and 2 ** len(node.group_by) > limit:
            return self._compile_in_chunks(node, limit)
        shown = [c.expr for c in node.columns if isinstance(c, AliasedExpr)]
        if node.grouping is None and any(
            isinstance(expr, (PeriodOffset, UtcMoment)) for expr in shown
        ):
            # Grouped by the clock time of a period that is shown with its
            # offset. ``GROUP BY ALL`` takes a column as it is shown: it would
            # group by the offset's calendar functions, and refuse a ``HAVING``
            # on the clock time. A constant is one group, and a number would
            # name a column.
            groups = [g for g in node.group_by if not isinstance(g, Literal)]
            if groups:
                listed = ", ".join(self.compile_expr(g) for g in groups)
                return self._select_sql(node, f"GROUP BY {listed}")
        group_by = self.compile_group_by(node.group_by, node.grouping) if node.group_by else ""
        return self._select_sql(node, group_by)

    def _compile_in_chunks(self, node: Select, limit: int) -> str:
        """*node*'s ``CUBE`` as a union of queries, each over *limit* of its grouping sets.

        Each query groups by its chunk's ``GROUPING SETS``, where ``GROUPING()``
        flags each row as the cube does; the union is sorted, limited and
        offset as *node* is, and made distinct where it is. A sort key that is
        no column of it, an aggregate or a source column, is a column of each
        query the union returns without, under a name no column has. A window
        over the cube's rows, in a column or a sort key, would read one
        chunk's rows alone, and ``DISTINCT`` could not sort by such a key:
        refused, as is a projection naming no column (``SELECT *``), which
        the union's own could not list.
        """
        named = bool(node.columns) and all(isinstance(c, AliasedExpr) for c in node.columns)
        if not named or any(
            _holds(e, WindowFunction) for e in [*node.columns, *(o.expr for o in node.order_by)]
        ):
            raise UnsupportedGroupingError(dialect=self.name, grouping="cube")
        aliases = [c.alias for c in node.columns if isinstance(c, AliasedExpr)]
        taken = {alias.casefold() for alias in aliases}
        keys: list[AliasedExpr] = []
        order: list[OrderByItem] = []
        for n, item in enumerate(node.order_by):
            key = item.expr
            if isinstance(key, ColumnRef) and key.table is None and key.name in aliases:
                order.append(item)
                continue
            name = f"__cube_sort{n}"
            while name.casefold() in taken:
                name = f"_{name}"
            taken.add(name.casefold())
            keys.append(AliasedExpr(expr=item.expr, alias=name))
            order.append(replace(item, expr=ColumnRef(name=name)))
        if keys and node.distinct:
            raise UnsupportedGroupingError(dialect=self.name, grouping="cube")
        sets = [
            list(kept)
            for n in range(len(node.group_by), -1, -1)
            for kept in combinations(node.group_by, n)
        ]
        body = replace(
            node,
            columns=[*node.columns, *keys],
            ctes=[],
            distinct=False,
            order_by=[],
            limit=None,
            offset=None,
        )
        queries = [
            self._select_sql(body, self.compile_grouping_sets(sets[start : start + limit]))
            for start in range(0, len(sets), limit)
        ]
        q = self.quote_identifier
        parts = [self._compile_with(node)] if node.ctes else []
        keyword = "SELECT DISTINCT" if node.distinct else "SELECT"
        union = self.alias_relation("(\n" + "\nUNION ALL\n".join(queries) + "\n)", q("__cube"))
        parts.append(f"{keyword} {', '.join(map(q, aliases))}\nFROM {union}")
        if order:
            parts.append("ORDER BY " + ", ".join(self.compile_order_by(o) for o in order))
        parts.extend(self.limit_clauses(node.limit, node.offset))
        return "\n".join(parts)

    def compile_grouping_sets(self, sets: list[list[Expr]]) -> str:
        """``GROUP BY GROUPING SETS``, each set its expressions, ``()`` the grand total."""
        rendered = ", ".join(
            "(" + ", ".join(self.compile_expr(e) for e in kept) + ")" for kept in sets
        )
        return f"GROUP BY GROUPING SETS ({rendered})"

    def _select_sql(self, node: Select, group_by: str) -> str:
        """*node* as SQL, grouped by the rendered *group_by* (none where empty)."""
        parts: list[str] = []

        # CTEs
        if node.ctes:
            parts.append(self._compile_with(node))

        # SELECT
        keyword = "SELECT DISTINCT" if node.distinct else "SELECT"
        if node.columns:
            cols = ", ".join(self.compile_expr(c) for c in node.columns)
            parts.append(f"{keyword} {cols}")
        else:
            parts.append(f"{keyword} *")

        # FROM
        if node.from_:
            parts.append(f"FROM {self.compile_from(node.from_)}")

        # JOINs, and the unnests that ride between them
        for join in node.joins:
            if isinstance(join, Unnest):
                parts.append(self.render_unnest(join))
            else:
                parts.append(self.compile_join(join))

        # WHERE
        if node.where:
            parts.append(f"WHERE {self.compile_condition(node.where)}")

        # GROUP BY
        if group_by:
            parts.append(group_by)

        # HAVING
        if node.having:
            parts.append(f"HAVING {self.compile_condition(node.having)}")

        # ORDER BY
        if node.order_by:
            orders = ", ".join(self.compile_order_by(o) for o in node.order_by)
            parts.append(f"ORDER BY {orders}")

        # LIMIT / OFFSET
        parts.extend(self.limit_clauses(node.limit, node.offset))

        return "\n".join(parts)

    def names_grouped_in_having(self, grouped: Expr) -> bool:
        """Whether ``HAVING`` compares *grouped*, the period or column of a
        dimension the query groups by, by the name of the column it is selected
        as. Default: no, the engine sees the expression written again as the one
        it groups by."""
        return False

    def compile_group_by(self, group_by: list[Expr], grouping: str | None) -> str:
        """Render the GROUP BY clause.

        Default ANSI form (Postgres, Snowflake, DuckDB, BigQuery, Databricks,
        Dremio, MySQL): ``GROUP BY ROLLUP(a, b)`` / ``GROUP BY CUBE(a, b)``.
        ClickHouse overrides to the trailing-modifier form
        (``GROUP BY a, b WITH ROLLUP``).

        When ``capabilities.supports_group_by_all`` is set and no grouping
        modifier is requested, emits ``GROUP BY ALL`` — the engine
        auto-derives the grouping list from the SELECT. Equivalent SQL
        with a much shorter and more idiomatic form on modern OLAP
        engines, especially for queries with computed dimensions.
        """
        if grouping == "rollup":
            groups = ", ".join(self.compile_expr(g) for g in group_by)
            return f"GROUP BY ROLLUP({groups})"
        if grouping == "cube":
            groups = ", ".join(self.compile_expr(g) for g in group_by)
            return f"GROUP BY CUBE({groups})"
        if self.capabilities.supports_group_by_all:
            return "GROUP BY ALL"
        groups = ", ".join(self.compile_expr(g) for g in group_by)
        return f"GROUP BY {groups}"

    def alias_relation(self, relation: str, alias: str) -> str:
        """*relation*, a table or a parenthesised query, named *alias* (quoted).

        ``relation AS alias``, as every engine but Oracle writes it; Oracle
        refuses ``AS`` before a table or subquery alias (ORA-03048) and
        overrides with ``relation alias``. A column alias and a ``WITH name
        AS (...)`` keep their ``AS`` on every engine.
        """
        return f"{relation} AS {alias}"

    def group_by_keys(self, keys: list[tuple[int, str]]) -> str:
        """A ``GROUP BY`` list of *keys*, each a select item's position and SQL.

        The positions, which every engine but Oracle groups by; Oracle reads a
        number there as a constant unless the session enables
        ``group_by_position_enabled`` (ORA-03162), and overrides with the SQL.
        """
        return ", ".join(str(position) for position, _ in keys)

    def ungrouped_value(self, sql: str) -> str:
        """*sql*, a scalar subquery with one value for every row, beside aggregates.

        As it is: every engine but Oracle takes it without a ``GROUP BY``.
        Oracle refuses one there (ORA-00937) and overrides with ``MAX(sql)``.
        """
        return sql

    def limit_clauses(self, limit: int | None, offset: int | None) -> list[str]:
        """The clauses after ``ORDER BY`` that keep *limit* rows past the first *offset*.

        ``LIMIT n`` and ``OFFSET m``, each where given. Oracle has neither
        keyword (ORA-03049) and overrides with ``OFFSET m ROWS`` and ``FETCH
        NEXT n ROWS ONLY``.
        """
        clauses = []
        if limit is not None:
            clauses.append(f"LIMIT {limit}")
        if offset is not None:
            clauses.append(f"OFFSET {offset}")
        return clauses

    def compile_from(self, node: From) -> str:
        if isinstance(node.source, Select):
            sub = self.compile_select(node.source)
            result = f"(\n{sub}\n)"
        else:
            result = self._render_source_string(node.source)
        if node.alias:
            result = self.alias_relation(result, self.quote_identifier(node.alias))
        if node.sample_percent is not None:
            clause = self.table_sample_clause(node.sample_percent)
            if clause is None:
                raise ValueError(f"The {self.name} dialect has no table sample clause.")
            result += f" {clause}"
        return result

    def compile_join(self, node: Join) -> str:
        if isinstance(node.source, Select):
            source = f"(\n{self.compile_select(node.source)}\n)"
        else:
            source = self._render_source_string(node.source)
        if node.alias:
            source = self.alias_relation(source, self.quote_identifier(node.alias))

        parts = [f"{node.join_type.value} JOIN {source}"]
        if node.on:
            parts.append(f"ON {self.compile_condition(self.join_condition(node.on))}")
        return " ".join(parts)

    def join_condition(self, on: Expr) -> Expr:
        """*on* as this engine accepts it in a ``JOIN ... ON``. Unchanged here."""
        return on

    def _render_source_string(self, source: str) -> str:
        """Render a ``From``/``Join`` string source.

        Wrap modules emit bare CTE names (e.g. ``base``); the star/CFL
        planners emit pre-quoted qualified table strings (e.g.
        ``"DB"."SCHEMA"."TABLE"``). Quote the former so case-sensitive
        dialects like Snowflake match the CTE declaration; pass the latter
        through unchanged.
        """
        if source.isidentifier():
            return self.quote_identifier(source)
        return source

    def compile_order_by(self, node: OrderByItem) -> str:
        result = self.compile_expr(node.expr)
        if node.desc:
            result += " DESC"
        else:
            result += " ASC"
        if node.nulls_last is True:
            result += " NULLS LAST"
        elif node.nulls_last is False:
            result += " NULLS FIRST"
        return result

    def compile_union_all(self, node: UnionAll) -> str:
        """Compile a UNION ALL of multiple SELECT statements."""
        return "\nUNION ALL\n".join(self.compile_select(q) for q in node.queries)

    def compile_except(self, node: Except) -> str:
        """Compile an EXCEPT of two SELECT statements."""
        return self.compile_select(node.left) + "\nEXCEPT\n" + self.compile_select(node.right)

    def compile_expr(self, expr: Expr, _parent_prec: int = 0, *, _written: bool = False) -> str:
        """Compile an expression node to SQL string.

        ``_parent_prec`` is the precedence of the surrounding operator
        (or ``_CLAUSE_ROOT_PREC = 0`` when called at the root of a SELECT
        projection, ON / WHERE / HAVING clause, GROUP BY / ORDER BY item,
        or function argument). Each operator branch wraps its own SQL in
        ``(...)`` only when its precedence is strictly less than the
        parent's required level; atoms (literals, column refs, function
        calls, CAST, CASE) are at ``_PREC_ATOM`` and never wrap.

        Pre-v2.7.4 every ``BinaryOp`` / ``IsNull`` / ``InList`` /
        ``Between`` / ``UnaryOp`` wrapped itself unconditionally,
        producing deeply-nested unreadable SQL — issue #79.

        A condition here stands where a value does: a column, an argument, one
        side of a comparison. :meth:`compile_condition` renders an expression
        where a condition does, and asks here for one as it is *_written*.
        """
        if not (self.has_boolean_values or _written) and self._is_condition(expr):
            return self._condition_as_value(expr)
        match expr:
            case Literal(value=None):
                return "NULL"
            case Literal(value=bool(value)):
                return self.boolean_value_sql(value)
            case Literal(value=v) if isinstance(v, str):
                return self.quote_string_literal(v)
            case Literal(value=v) if isinstance(v, Decimal):
                # Plain notation: str() would write 1E-10, which some engines
                # read as a double. Bounded first: plain notation of 1e1000000000
                # is a gigabyte (the OBSQL translator already refuses it).
                exponent = v.as_tuple().exponent
                if (
                    not isinstance(exponent, int)
                    or abs(v.adjusted()) > _MAX_LITERAL_DIGITS
                    or exponent < -_MAX_LITERAL_DIGITS
                ):
                    raise ValueError(f"Numeric literal out of range: {v}")
                return format(v, "f")
            case Literal(value=v):
                return str(v)
            case Star(table=None):
                return "*"
            case Star(table=t) if t is not None:
                return f"{self.quote_identifier(t)}.*"
            case ColumnRef(name=name, table=None):
                return self.quote_identifier(name)
            case ColumnRef(name=name, table=table) if table is not None:
                return f"{self.quote_identifier(table)}.{self.quote_identifier(name)}"
            case NestedField():
                # Routed through the dialect rather than rendered here: the
                # element is a column on six engines and a VARIANT path on
                # Snowflake, and the planner cannot know which without one.
                return self.compile_expr(self.render_nested_field(expr))
            case AliasedExpr(expr=inner, alias=alias):
                return f"{self.compile_expr(inner)} AS {self.quote_identifier(alias)}"
            case FunctionCall(
                name=fname,
                args=args,
                distinct=distinct,
                order_by=order_by,
                separator=separator,
                fraction=fraction,
                argument_types=kinds,
            ):
                # Reject aggregations explicitly listed as unsupported by the dialect.
                # Per-function overrides (_compile_mode etc.) still apply for cases
                # that have a special compile path; this catches plain aggregates
                # like REGR_SLOPE that have no override.
                self._check_aggregation_supported(fname)
                # LISTAGG: dialect-specific rendering
                if fname.upper() == "LISTAGG":
                    return self._compile_listagg(args, distinct, order_by, separator)
                # MODE: dialect-specific rendering
                if fname.upper() == "MODE":
                    return self._compile_mode(args)
                # MEDIAN: dialect-specific rendering
                if fname.upper() == "MEDIAN":
                    return self._compile_median(args)
                if fname.upper() in _ORDERED_VALUES:
                    if not order_by or not args:
                        raise ValueError(f"{fname} needs a value and a key to order by")
                    return self._compile_ordered_value(
                        fname.upper() == "LAST", args[0], order_by[0].expr
                    )
                if fname.upper() in _PERCENTILES:
                    if fraction is None:
                        raise ValueError(f"{fname} needs a fraction")
                    return self._compile_percentile(fname.upper(), args, fraction)
                if fname.upper() in _STATISTICS:
                    return self._compile_statistic(fname.upper(), args, distinct=distinct)
                # Multi-field COUNT: concatenate fields for portability
                # (Snowflake overrides to use native multi-arg syntax)
                if fname.upper() == "COUNT" and len(args) > 1:
                    kinds = kinds or [None] * len(args)
                    if distinct:
                        args = [self.tuple_field(a, k) for a, k in zip(args, kinds, strict=True)]
                    return self._compile_multi_field_count(args, distinct, kinds)
                # Portable scalar catalog (``models/functions.py``): a call the
                # catalog defines is rendered per its pinned semantics rather
                # than passed through. A wrong arity falls through to the
                # verbatim path below — the model validator reports it, and
                # emitting the author's own call keeps the database error
                # recognisable instead of raising from codegen.
                fiscal = _fiscal_grain_of(fname, args)
                if fiscal is not None and not distinct:
                    return self.compile_expr(self._fiscal_floor(args[1], fiscal))
                spec = lookup_function(fname)
                if (
                    spec is not None
                    and not distinct
                    and spec.accepts(len(args))
                    and (
                        spec.unit_argument is None
                        or _is_unit_literal(args[spec.unit_argument], spec.units)
                    )
                    and (
                        spec.path_argument is None
                        or _is_json_path_literal(args[spec.path_argument])
                    )
                    and (
                        spec.type_argument is None
                        or _cast_target_of(args[spec.type_argument]) is not None
                    )
                ):
                    return self._render_function(spec.name, self._coerce_text_arguments(spec, args))
                # Everything else stays pass-through: removing the escape
                # hatch would break every model built before the catalog.
                fname = self._map_function_name(fname)
                args_sql = ", ".join(self.compile_expr(a) for a in args)
                if distinct:
                    return f"{fname}(DISTINCT {args_sql})"
                return f"{fname}({args_sql})"
            case BinaryOp(left=left, op=op, right=right):
                self_prec = self._binary_op_precedence(op)
                sql = self._compile_binary_op(left, op, right)
                return self._wrap_if_lower(sql, self_prec, _parent_prec)
            case UnaryOp(op=op, operand=operand):
                self_prec = self._PREC_NOT if op.upper() == "NOT" else self._PREC_UNARY
                sql = self._compile_unary_op(op, operand, self_prec)
                return self._wrap_if_lower(sql, self_prec, _parent_prec)
            case IsNull(expr=inner, negated=False):
                # The operand one level tighter, as a comparison's are: SQL
                # does not chain ``a IS DISTINCT FROM b IS NULL``.
                sql = f"{self.compile_expr(inner, _parent_prec=self._PREC_CMP + 1)} IS NULL"
                return self._wrap_if_lower(sql, self._PREC_CMP, _parent_prec)
            case IsNull(expr=inner, negated=True):
                sql = f"{self.compile_expr(inner, _parent_prec=self._PREC_CMP + 1)} IS NOT NULL"
                return self._wrap_if_lower(sql, self._PREC_CMP, _parent_prec)
            case InList():
                return self._compile_in_list(expr, _parent_prec)
            case CaseExpr(when_clauses=whens, else_clause=else_):
                parts = ["CASE"]
                for when_cond, then_val in whens:
                    when_sql = self._condition(when_cond)
                    parts.append(f"WHEN {when_sql} THEN {self.compile_expr(then_val)}")
                if else_ is not None:
                    parts.append(f"ELSE {self.compile_expr(else_)}")
                parts.append("END")
                return " ".join(parts)
            case Cast(
                expr=inner,
                type_name=type_name,
                source_exact=source_exact,
                obml_type=obml,
                range_checked=checked,
            ):
                if obml:
                    type_name = self.render_obml_type(parse_data_type(type_name))
                if checked:
                    return self._compile_checked_cast(inner, type_name)
                return self._compile_cast(inner, type_name, source_exact=source_exact)
            case SubqueryExpr(query=query):
                return f"(\n{self.compile_select(query)}\n)"
            case Exists(subquery=subq, negated=False):
                return f"EXISTS (\n{self.compile_select(subq)}\n)"
            case Exists(subquery=subq, negated=True):
                return f"NOT EXISTS (\n{self.compile_select(subq)}\n)"
            case RawSQL(sql=sql):
                return sql
            case RandomFraction():
                return self.random_fraction_sql()
            case Between(expr=inner, low=low, high=high, negated=negated):
                op = "NOT BETWEEN" if negated else "BETWEEN"
                # All three one level tighter: a comparison bound would
                # otherwise read as part of the BETWEEN.
                inner_sql = self.compile_expr(inner, _parent_prec=self._PREC_CMP + 1)
                low_sql = self.compile_expr(low, _parent_prec=self._PREC_CMP + 1)
                high_sql = self.compile_expr(high, _parent_prec=self._PREC_CMP + 1)
                sql = f"{inner_sql} {op} {low_sql} AND {high_sql}"
                return self._wrap_if_lower(sql, self._PREC_CMP, _parent_prec)
            case InTimeZone(expr=inner, zone=zone, from_zone=from_zone) if from_zone == zone:
                # A clock time written in the zone it is read in is that clock
                # time already; converting it would move one the clocks skip.
                return self.compile_expr(inner, _parent_prec=_parent_prec)
            case InTimeZone(expr=inner, zone=zone, from_zone=from_zone):
                return self._render_in_timezone(inner, zone, from_zone)
            case WallClock(expr=inner, zone=clock_zone):
                if not self.offset_is_the_values_own:
                    return self.compile_expr(inner, _parent_prec=_parent_prec)
                return self.render_wall_clock(inner, clock_zone)
            case Moment():
                return self.render_moment(expr)
            case MomentClock():
                return self.render_moment_clock(expr)
            case PeriodOffset():
                return self.render_period_offset(expr)
            case UtcPeriod():
                return self.render_utc_period(expr)
            case OffsetShift(value=value, utc=utc, clock=clock):
                return self.minus_offset(
                    self.compile_expr(value), self.compile_expr(utc), self.compile_expr(clock)
                )
            case UtcMoment():
                return self.render_utc_moment(expr)
            case RegexMatch(column=column, pattern=pattern, negated=negated):
                return self.compile_regex_match(column, pattern, negated=negated)
            case LikeMatch(column=column, pattern=pattern, negated=negated, case_insensitive=ci):
                if ci:
                    sql = self.compile_ilike_match(column, pattern, negated=negated)
                else:
                    sql = self.compile_like_match(column, pattern, negated=negated)
                prec = self.like_match_precedence(case_insensitive=ci, negated=negated)
                return self._wrap_if_lower(sql, prec, _parent_prec)
            case RelativeDateRange(
                column=column,
                unit=unit,
                count=count,
                direction=direction,
                include_current=include_current,
                calendar=calendar,
                to_date=to_date,
                zone=zone,
                stored_in=stored_in,
                grain=grain,
            ):
                return self.compile_relative_date_range(
                    column=column,
                    unit=unit,
                    count=count,
                    direction=direction,
                    include_current=include_current,
                    calendar=calendar,
                    to_date=to_date,
                    zone=zone,
                    stored_in=stored_in,
                    grain=grain,
                )
            case WindowFunction(
                func_name=fname,
                args=args,
                partition_by=partition_by,
                order_by=order_by,
                frame=frame,
                distinct=distinct,
            ):
                args_sql = ", ".join(self.compile_expr(a) for a in args)
                func_sql = f"{fname}(DISTINCT {args_sql})" if distinct else f"{fname}({args_sql})"
                over_parts: list[str] = []
                if partition_by:
                    pb = ", ".join(self.compile_expr(p) for p in partition_by)
                    over_parts.append(f"PARTITION BY {pb}")
                if order_by:
                    ob = ", ".join(self.compile_order_by(o) for o in order_by)
                    over_parts.append(f"ORDER BY {ob}")
                if frame is not None:
                    over_parts.append(f"{frame.mode} BETWEEN {frame.start} AND {frame.end}")
                over_clause = " ".join(over_parts)
                return f"{func_sql} OVER ({over_clause})"
            case _:
                raise ValueError(f"Unknown AST node type: {type(expr).__name__}")

    def compile_condition(self, expr: Expr, _parent_prec: int = 0) -> str:
        """*expr* where SQL reads a condition: a ``WHERE``, ``HAVING`` or ``ON``,
        a ``CASE``'s ``WHEN``, an operand of ``AND``, ``OR`` or ``NOT``.

        The same text as :meth:`compile_expr` on an engine with a boolean type,
        where a condition is a value and a boolean column a condition. Where
        :attr:`has_boolean_values` is off, a value is compared with 1, and SQL
        written as text is taken to be a condition.
        """
        if self.has_boolean_values:
            return self.compile_expr(expr, _parent_prec)
        expr = self._without_truth_tests(expr)
        if isinstance(expr, Literal) and isinstance(expr.value, bool):
            sql = "1 = 1" if expr.value else "1 = 0"
        elif self._is_condition(expr) or isinstance(expr, RawSQL):
            return self.compile_expr(expr, _parent_prec, _written=True)
        else:
            sql = f"{self.compile_expr(expr, _parent_prec=self._PREC_CMP + 1)} = 1"
        return self._wrap_if_lower(sql, self._PREC_CMP, _parent_prec)

    @property
    def _condition(self) -> Callable[..., str]:
        """:meth:`compile_condition`, or :meth:`compile_expr` where it is the same:
        a deep expression has no stack to spare for the detour."""
        return self.compile_expr if self.has_boolean_values else self.compile_condition

    def _without_truth_tests(self, expr: Expr) -> Expr:
        """*expr* for ``expr = TRUE`` and its like, however often repeated: true,
        false and unknown exactly where the test is. A test of a value stays."""
        negated = False
        while isinstance(expr, BinaryOp) and expr.op.strip() in ("=", "<>", "!="):
            tested, literal = expr.left, expr.right
            if isinstance(tested, Literal):
                tested, literal = literal, tested
            if not (
                isinstance(literal, Literal)
                and isinstance(literal.value, bool)
                and self._is_condition(tested)
            ):
                break
            negated ^= literal.value is not (expr.op.strip() == "=")
            expr = tested
        return UnaryOp(op="NOT", operand=expr) if negated else expr

    def _is_condition(self, expr: Expr) -> bool:
        """Whether *expr* is written as a condition, which an engine without a
        boolean type takes only where it reads one."""
        match expr:
            case BinaryOp(op=op):
                return op.upper().strip() in self._CONDITION_OPS
            case UnaryOp(op=op):
                return op.upper() == "NOT"
            case FunctionCall(name=name, distinct=False):
                spec = lookup_function(name)
                return spec is not None and spec.result_type == "boolean"
        return isinstance(expr, _CONDITIONS)

    def _condition_as_value(self, expr: Expr) -> str:
        """Condition *expr* as the value of a boolean column: 1, 0, or NULL where
        it is unknown.

        One that may be unknown is written twice, so an operand that answers
        anew each time (a random number) is evaluated twice, and one inside
        another is written four times: past :data:`_MAX_NESTED_CONDITIONS` the
        query is refused.
        """
        expr = self._without_truth_tests(expr)
        false = self.boolean_value_sql(False)
        if isinstance(expr, (IsNull, Exists)) or (
            isinstance(expr, BinaryOp) and expr.op.upper().strip().endswith("DISTINCT FROM")
        ):  # never unknown
            return (
                f"CASE WHEN {self.compile_condition(expr)}"
                f" THEN {self.boolean_value_sql(True)} ELSE {false} END"
            )
        if self._nested_conditions == _MAX_NESTED_CONDITIONS:
            raise NestedConditionError(self.name)
        self._nested_conditions += 1
        try:
            holds = self.compile_condition(expr)
            fails = self.compile_condition(UnaryOp(op="NOT", operand=expr))
        finally:
            self._nested_conditions -= 1
        true = self.boolean_value_sql(True)
        return f"CASE WHEN {holds} THEN {true} WHEN {fails} THEN {false} END"

    def boolean_value_sql(self, value: bool) -> str:
        """The literal true or false: a keyword, or 1 and 0 on an engine without
        a boolean type."""
        if self.has_boolean_values:
            return "TRUE" if value else "FALSE"
        return "1" if value else "0"

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Compile a regex predicate. Default uses ``REGEXP_LIKE`` — overridden
        per dialect that needs a different syntax (Postgres ``~``, MySQL
        ``REGEXP``, ClickHouse ``match`` etc.).

        The pattern is rendered as a SQL string literal; callers pass it
        as ``RegexMatch.pattern`` (already a Python ``str``).
        """
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op_sql = f"REGEXP_LIKE({col_sql}, {pat_sql})"
        return f"NOT {op_sql}" if negated else op_sql

    def _like_escape_sql(self) -> str:
        """The ``ESCAPE`` clause a LIKE pattern needs here, or nothing."""
        if not self.like_needs_escape_clause:
            return ""
        return " ESCAPE " + self.quote_string_literal("\\")

    def compile_like_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Compile ``column [NOT] LIKE pattern``, backslash escaping included."""
        col_sql = self.compile_expr(column, _parent_prec=self._PREC_CMP)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op = "NOT LIKE" if negated else "LIKE"
        return f"{col_sql} {op} {pat_sql}{self._like_escape_sql()}"

    def like_match_precedence(self, *, case_insensitive: bool, negated: bool) -> int:
        """How tightly a rendered ``[NOT] [I]LIKE`` binds: as a comparison,
        unless the dialect writes it as a negated call (Dremio)."""
        return self._PREC_CMP

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Compile a case-insensitive LIKE. Default is the ``ILIKE`` operator.

        Overridden where the engine has no such operator (Dremio: a function;
        BigQuery, MySQL: ``LOWER`` of both sides). ``LOWER`` is not the default
        because ClickHouse's folds ASCII only, while its ``ILIKE`` folds ``Ä``.
        """
        col_sql = self.compile_expr(column, _parent_prec=self._PREC_CMP)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op = "NOT ILIKE" if negated else "ILIKE"
        return f"{col_sql} {op} {pat_sql}{self._like_escape_sql()}"

    def _compile_lower_like(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """``LOWER(column) [NOT] LIKE LOWER(pattern)``, for engines without ILIKE."""
        col_sql = self.compile_expr(FunctionCall(name="LOWER", args=[column]))
        pat_sql = self.compile_expr(FunctionCall(name="LOWER", args=[Literal.string(pattern)]))
        op = "NOT LIKE" if negated else "LIKE"
        return f"{col_sql} {op} {pat_sql}{self._like_escape_sql()}"

    def compile_relative_date_range(
        self,
        column: Expr,
        unit: str,
        count: int,
        direction: str,
        include_current: bool,
        calendar: bool = False,
        to_date: bool = False,
        zone: str | None = None,
        stored_in: str | None = None,
        grain: str | None = None,
    ) -> str:
        """Compile a relative date range predicate to SQL.

        Rolling, ``count`` units back (or ahead) from today; or, with
        *calendar*, whole periods counted from the start of the current one:
        the current quarter, or the last full month without it. *to_date* ends
        the current period at today.

        With *zone*, *column* is a timestamp as stored, compared with the moments
        the dates start at in that zone (:class:`~orionbelt.ast.nodes.RelativeDateRange`);
        with *grain*, each date first moves to the start of that period on or
        after it.
        """
        col_sql = self.compile_expr(column)
        start, end = self._relative_dates(
            unit, count, direction, include_current, calendar, to_date
        )
        if zone is not None:
            start, end = (
                self._date_moment(self._period_on_or_after(day, grain), zone, stored_in)
                for day in (start, end)
            )
        return f"({col_sql} >= {start} AND {col_sql} < {end})"

    def _relative_dates(
        self,
        unit: str,
        count: int,
        direction: str,
        include_current: bool,
        calendar: bool,
        to_date: bool,
    ) -> tuple[str, str]:
        """The first date of a relative range and the date after its last, in SQL."""
        base = self._render_today(self.current_date_sql())
        # A fiscal quarter (year) is as long as a calendar one: periods step by it.
        step = calendar_unit(unit)

        if calendar:
            # The start of the current period, through the same truncation the
            # date spine and a week's model calendar use; the fiscal calendar's
            # for a fiscal unit.
            current = self.render_date_trunc_sql(base, unit)

            def shifted(periods: int) -> str:
                return self.period_start_add_sql(current, step, periods) if periods else current

            # The first period taken, counted from the current one (0).
            first = (0 if include_current else 1) if direction == "future" else -count
            if direction == "past" and include_current:
                first += 1
            start = shifted(first)
            end = self.date_add_sql(base, "day", 1) if to_date else shifted(first + count)
            return start, end

        if direction == "future":
            start = base if include_current else self.date_add_sql(base, "day", 1)
            end = self.date_add_sql(start, step, count)
        else:
            end = self.date_add_sql(base, "day", 1) if include_current else base
            start = self.date_add_sql(end, step, -count)
        return start, end

    def _period_on_or_after(self, day_sql: str, grain: str | None) -> str:
        """The start of the first *grain* period on or after the date *day_sql*.

        A period is on or after a date exactly when it starts on or after it, so
        the column's times from that start are the ones whose period is. One day
        back, truncated, one period on: the date itself where a period starts on
        it, else the next start. Every date starts a day, an hour, a minute and
        a second.
        """
        if grain is None or grain in _DAY_OR_SHORTER:
            return day_sql
        floor = self.render_date_trunc_sql(self.date_add_sql(day_sql, "day", -1), grain)
        return self.period_start_add_sql(floor, calendar_unit(grain), 1)

    def _date_moment(self, day_sql: str, zone: str, stored_in: str | None) -> str:
        """The first moment the clock in *zone* shows the date *day_sql* or later,
        as the column it is compared with is stored: one that knows its moment,
        or one written in *stored_in* without a zone."""
        if stored_in is None:
            return self._render_date_moment(day_sql, zone)
        return self._render_date_moment_in(day_sql, zone, stored_in)

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """The first moment the clock in *zone* shows the date *day_sql* or later,
        as a timestamp that knows its moment (:meth:`_render_moment_value`).

        Where the clocks skip the date's midnight, the moment they jump past it;
        where they show it twice, the first of the two. Default: DuckDB's and
        Postgres's ``AT TIME ZONE``, which takes a time shown twice for the
        second, so the date is read once more with the offset a day earlier,
        and the earlier reading that shows the date taken.
        """
        midnight = f"CAST({day_sql} AS TIMESTAMP)"
        quoted = self._quote_zone(zone)
        read = f"({midnight} AT TIME ZONE {quoted})"
        earlier = f"((({midnight} - INTERVAL '1 day') AT TIME ZONE {quoted}) + INTERVAL '24 hours')"
        return (
            f"CASE WHEN ({earlier} AT TIME ZONE {quoted}) >= {midnight} "
            f"THEN LEAST({read}, {earlier}) ELSE {read} END"
        )

    def _render_date_moment_in(self, day_sql: str, zone: str, stored_in: str) -> str:
        """:meth:`_render_date_moment` as the clock time it is in *stored_in*."""
        return self._render_clock_in(self._render_date_moment(day_sql, zone), stored_in)


def _holds(node: object, kind: type) -> bool:
    """Whether *node*, an AST node, is or holds a node of *kind*, in any field."""
    if isinstance(node, kind):
        return True
    if isinstance(node, (list, tuple)):
        return any(_holds(item, kind) for item in node)
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return any(_holds(getattr(node, f.name), kind) for f in dataclasses.fields(node))
    return False
