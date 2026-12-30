# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Oracle dialect implementation, Oracle Database 23ai and later.

Probed on Oracle AI Database 26ai Free 23.26 (``design/PLAN_Oracle_Dialect.md``,
section 3). What sets it apart from the other engines:

* no ``AS`` before a table or subquery alias (ORA-03048) and no ``LIMIT``
  (ORA-03049): :meth:`OracleDialect.alias_relation` and
  :meth:`OracleDialect.limit_clauses`;
* no ``BIGINT``, ``TEXT``, bare ``VARCHAR`` or ``TIME``: the type maps;
* a ``DATE`` carries a time of day, which a cast to it keeps: a column
  declared a ``date`` is read as ``TRUNC(col)``, and compared with a day
  through bounds on the column itself (:meth:`OracleDialect.compile_expr`);
* no ``DATE_TRUNC``: ``TRUNC(x, 'MM')`` and its kin;
* a text value becomes a date through the session's ``NLS_DATE_FORMAT``,
  so a literal is written as the ANSI ``DATE '...'`` / ``TIMESTAMP '...'``,
  which does not depend on it;
* the session time zone is the client machine's (python-oracledb sets it), so
  nothing here reads it: today and now are the database server's
  (``SYSDATE``, ``SYSTIMESTAMP``) or the query zone's.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import replace
from decimal import Decimal

from orionbelt.ast.nodes import (
    Between,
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
    NestedField,
    OffsetShift,
    PeriodOffset,
    UnaryOp,
    Unnest,
    UtcMoment,
    UtcPeriod,
    WallClock,
    WindowFunction,
)
from orionbelt.dialect.base import (
    Dialect,
    DialectCapabilities,
    UnsupportedNestedAccessError,
    _cast_target_of,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.functions import lookup_function
from orionbelt.models.semantic import TimeGrain, calendar_grain, fiscal_shift
from orionbelt.models.types import DecimalType, SimpleType

#: ``TRUNC`` format per grain. ``IW`` is the ISO week, Monday first; ``D`` and
#: ``DAY`` would follow ``NLS_TERRITORY``, so they are never used.
_TRUNC_FORMATS: dict[str, str] = {
    "year": "YYYY",
    "quarter": "Q",
    "month": "MM",
    "week": "IW",
    "day": "DD",
    "hour": "HH24",
    "minute": "MI",
}

#: Months per calendar unit.
_MONTHS: dict[str, int] = {"year": 12, "quarter": 3, "month": 1}

#: The periods of a date spine one ``CONNECT BY`` makes, a block of them; a
#: spine is as many blocks as it takes (:meth:`OracleDialect.render_date_spine_cte_sql`).
_SPINE_BLOCK = 1000

#: Day-to-second units, for ``NUMTODSINTERVAL``; a week is seven days.
_DAY_UNITS: dict[str, tuple[int, str]] = {
    "week": (7, "DAY"),
    "day": (1, "DAY"),
    "hour": (1, "HOUR"),
    "minute": (1, "MINUTE"),
    "second": (1, "SECOND"),
}

#: A unit in days, for a difference of two ``DATE`` values.
_PER_DAY: dict[str, int] = {"day": 1, "hour": 24, "minute": 1440, "second": 86400}

#: A character a regular expression reads as an operator, and what it becomes
#: there to stand for itself: a backslash before it.
_REGEX_SPECIAL = r"([][\.^$*+?(){}|/-])"
_ESCAPED_MATCH = r"\\\1"

#: The statistics of one column's spread.
_SPREADS = frozenset({"STDDEV", "STDDEV_SAMP", "STDDEV_POP", "VARIANCE", "VAR_SAMP", "VAR_POP"})

#: The abstract column types and the SQL types that are numbers.
_NUMERIC_TYPES = frozenset({"int", "float", "decimal"})
_NUMERIC_SQL_TYPES = ("NUMBER", "DECIMAL", "BINARY_DOUBLE", "INTEGER", "FLOAT")

#: Aggregates that always return a number, the catalog's result types that are
#: numbers, and OBML's numeric type names.
_NUMERIC_AGGREGATES = frozenset(
    {
        "SUM",
        "AVG",
        "COUNT",
        "STDDEV",
        "STDDEV_SAMP",
        "STDDEV_POP",
        "VARIANCE",
        "VAR_SAMP",
        "VAR_POP",
        "CORR",
        "COVAR_SAMP",
        "COVAR_POP",
        "REGR_SLOPE",
        "REGR_INTERCEPT",
    }
)
_NUMERIC_RESULTS = frozenset({"int", "float", "numeric"})
_NUMERIC_OBML_TYPES = frozenset({"double", "integer", "bigint"})

#: ``TO_CHAR``'s language argument for a point as the decimal character.
_POINT_AS_DECIMAL = "'NLS_NUMERIC_CHARACTERS = ''.,'''"

#: A time in a key: every field of a ``TIMESTAMP``, the year signed.
_KEY_TIME_FORMAT = "'SYYYY-MM-DD HH24:MI:SS.FF9'"

#: ``TO_CHAR``'s language argument for a time's fields as Gregorian ones. The
#: session's ``NLS_CALENDAR`` gives others: an era's year under Japanese
#: Imperial, which writes 1989-05-01 and 2019-05-01 alike.
_GREGORIAN = "'NLS_CALENDAR = GREGORIAN'"


#: The largest power of ten a ``NUMBER`` holds (it ends below 1e126), and a
#: ``BINARY_DOUBLE`` (1.8e308).
_NUMBER_EXPONENTS = 125
_DOUBLE_EXPONENTS = 308

#: Zones whose clock time is the UTC time.
_UTC_ZONES = frozenset({"UTC", "Etc/UTC"})

#: ISO dates and times, which become typed literals.
_DATE_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIMESTAMP_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?$")
#: The operators a text value is compared to a date with.
_COMPARISONS = frozenset({"=", "<>", "!=", "<", "<=", ">", ">="})
#: The NULL-safe comparisons Oracle has no syntax for.
_DISTINCT_FROM = frozenset({"IS DISTINCT FROM", "IS NOT DISTINCT FROM"})
#: The abstract column types that are a date or a time.
_TEMPORAL_TYPES = frozenset({"date", "timestamp", "timestamp_tz"})
#: Catalog functions that return a date or a time, and the functions and
#: aggregates that return one of their arguments' values, a date over dates.
_TEMPORAL_FUNCTIONS = frozenset(
    {"date_trunc", "date_add", "last_day", "current_date", "current_timestamp"}
)
_PASSING_FUNCTIONS = frozenset(
    {
        "coalesce",
        "greatest",
        "least",
        "nullif",
        "min",
        "max",
        "any_value",
        "first",
        "last",
        "mode",
        "median",
        "percentile_cont",
        "percentile_disc",
        "lag",
        "lead",
        "first_value",
        "last_value",
    }
)

#: Of those, the ones whose every argument is a value; the others' first is, and
#: the rest are an offset (``LAG(x, 1)``), a default or a value to compare with.
_ALL_VALUE_FUNCTIONS = frozenset({"coalesce", "greatest", "least"})


def _value_arguments(name: str, args: list[Expr]) -> list[Expr]:
    """The arguments of a call of *name* whose type the call returns."""
    return args if name.lower() in _ALL_VALUE_FUNCTIONS else args[:1]


def _months(n: int) -> FunctionCall:
    """An interval of *n* months. Interval arithmetic and ``TRUNC`` count
    Gregorian months in every session; ``ADD_MONTHS``, ``LAST_DAY`` and
    ``MONTHS_BETWEEN`` count the months of the session's ``NLS_CALENDAR``
    (Persian, Hijrah, Ethiopian), so the dialect writes none of them. Added to
    the first of a month, the interval lands on a day every month has."""
    return FunctionCall(name="NUMTOYMINTERVAL", args=[Literal.number(n), Literal.string("MONTH")])


def _month_interval(n_sql: str) -> str:
    """:func:`_months` for a count that is SQL already."""
    return f"NUMTOYMINTERVAL({n_sql}, 'MONTH')"


def _days_to_month_end(start_sql: str) -> str:
    """The days from *start_sql*, the first of a month, to the month's last day,
    with *start_sql* written once. Thirty days on is the month's 31st, or a day
    or three into the next month, which ``MOD(day, 31)`` takes back. Never the
    next month's first, which December 9999 has none of (ORA-01841)."""
    return f"(30 - MOD(EXTRACT(DAY FROM {start_sql} + 30), 31))"


def _as_timestamp(value_sql: str) -> str:
    """*value_sql* as a ``TIMESTAMP(9)``, with every digit of its second. A plain
    ``TIMESTAMP`` keeps six and rounds the rest, which takes 2026-01-31
    23:59:59.999999999 into February (probed)."""
    return f"CAST({value_sql} AS TIMESTAMP(9))"


def _month_number(date_sql: str) -> str:
    """The months from year 0 to the month of *date_sql*, Gregorian."""
    return f"(EXTRACT(YEAR FROM {date_sql}) * 12 + EXTRACT(MONTH FROM {date_sql}))"


def _is_date_column(expr: Expr) -> bool:
    """Whether *expr* names a column the model declares a ``date``."""
    return isinstance(expr, ColumnRef) and expr.abstract_type == "date"


def _day_of(value: Expr) -> datetime.date | None:
    """The day an ISO date literal (``'2024-03-01'``) names, else ``None``."""
    if not (isinstance(value, Literal) and isinstance(value.value, str)):
        return None
    text = value.value.strip()
    if not _DATE_LITERAL_RE.match(text):
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


#: The value standing in for NULL in the compiler's NULL-safe joins
#: (:meth:`OracleDialect.null_safe_equal`), by the OBML type of the values: one
#: Oracle converts to whatever the column is stored as. ``'0'`` converts to a
#: number, a ``BINARY_DOUBLE`` and a ``BOOLEAN`` and is text; a date or
#: timestamp literal converts to every time type and to text, and neither
#: converts to the other's. A time of day is text on Oracle, but a schema of its
#: own may keep one in a ``DATE``, which only the literal suits. A JSON value is
#: not compared with ``=`` at all.
_NULL_STAND_IN: dict[str, Expr] = {
    **{kind: Literal.string("0") for kind in ("string", "int", "float", "decimal", "boolean")},
    "date": Cast(expr=Literal.string("0001-01-01"), type_name="date"),
    **{
        kind: Cast(expr=Literal.string("0001-01-01 00:00:00"), type_name="timestamp")
        for kind in ("timestamp", "timestamp_tz", "time", "time_tz")
    },
}


def _is_whole_date(expr: Expr) -> bool:
    """Whether *expr* is a midnight already: a truncation to a day or longer,
    or a column declared a date, which is read as its day."""
    if _is_date_column(expr):
        return True
    if not isinstance(expr, FunctionCall) or expr.name.lower() != "date_trunc" or not expr.args:
        return False
    unit = expr.args[0]
    return (
        isinstance(unit, Literal)
        and isinstance(unit.value, str)
        and unit.value.lower() not in ("hour", "minute", "second")
    )


@DialectRegistry.register
class OracleDialect(Dialect):
    """Oracle 23ai+: ``OFFSET ... FETCH``, ``TRUNC`` grains, aliases without ``AS``."""

    dates_as_timestamps = True

    #: ``MAX``, ``KEEP`` and ``STATS_MODE`` of a ``NUMBER(p, s)`` are described
    #: as a ``NUMBER`` without a precision (probed), read as a double.
    aggregates_lose_number_width = True

    #: Measured with 5 million orders over 1 million keys, the fact leg alone
    #: through OBSL's executor: every key 2.1 to 3.1 s, 10,000 keys 0.19 s
    #: (0.22 s indexed), 10 keys 0.14 s (0.001 s indexed), 65,535 keys 1.1 s.
    key_injection_max_keys = 10_000
    max_in_list_values = 65_535
    #: No key maps (``pushes_key_maps``): Oracle parses rows of ``VALUES`` in a
    #: time growing faster than their number, 0.06 s for 100 keys and 2 s for
    #: 1,000; a map of 10,000 took 330 s, or failed with ORA-00600
    #: [KGL-heap-size-exceeded], where grouping 5 million rows by key took 7.8 s.

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        # 19 digits hold every 64-bit integer; 10 every 32-bit one.
        "bigint": "NUMBER(19)",
        "integer": "NUMBER(10)",
        # ``FLOAT`` and ``DOUBLE PRECISION`` are decimal NUMBERs here; the IEEE
        # double the other engines mean is ``BINARY_DOUBLE``.
        "double": "BINARY_DOUBLE",
        "date": "DATE",
        "timestamp": "TIMESTAMP",
        # No TIME type: a time of day is text, as on Databricks and ClickHouse.
        "time": "VARCHAR2(4000)",
        # 4,000 bytes is the longest VARCHAR2 under ``MAX_STRING_SIZE =
        # STANDARD``, the default; a CLOB could not be grouped or compared.
        "string": "VARCHAR2(4000)",
        "boolean": "BOOLEAN",
    }

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "VARCHAR2(4000)",
        "json": "VARCHAR2(4000)",
        "int": "NUMBER(10)",
        "float": "BINARY_DOUBLE",
        "decimal": "DECIMAL(38, 10)",
        "date": "DATE",
        "time": "VARCHAR2(4000)",
        "time_tz": "VARCHAR2(4000)",
        "timestamp": "TIMESTAMP",
        "timestamp_tz": "TIMESTAMP",
        "boolean": "BOOLEAN",
    }

    #: A ``timestamp_tz`` column is a ``TIMESTAMP WITH TIME ZONE``.
    _STORED_TYPE_MAP = {"timestamp_tz": "TIMESTAMP WITH TIME ZONE"}

    #: ``AVG`` over integers is a ``NUMBER`` of 38 digits (probed: 1, 1 and 2
    #: average to 1.33... with 38 of them), which the measure's cast rounds once.
    avg_over_integers_is_exact = True

    #: No default escape character: ``a\\_b`` matched ``axb`` without the clause.
    like_needs_escape_clause = True

    _SCALAR_FUNCTION_NAMES: dict[str, str] = {"substring": "SUBSTR"}

    def _render_right(self, text_sql: str, count: int) -> str:
        """Oracle has no ``RIGHT``, and ``SUBSTR(x, -k)`` is NULL when *k* is
        longer than the text. Up to *k* characters before the end are the same
        answer every other engine's ``RIGHT`` gives (measured). ``'n'`` lets
        ``.`` match a line break too, and ``\\z`` is the very end: ``$`` also
        matches before a final line break, which dropped it from
        ``substring('abcd' || CHR(10), -2)``."""
        return f"REGEXP_SUBSTR({text_sql}, '.{{0,{count}}}\\z', 1, 1, 'n')"

    def _render_left(self, text_sql: str, count_sql: str) -> str:
        """Oracle has no ``LEFT``: ``SUBSTR`` from the first character."""
        return f"SUBSTR({text_sql}, 1, {count_sql})"

    @property
    def name(self) -> str:
        return "oracle"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=False,
            supports_window_filters=False,
            supports_ilike=False,
            # No ``UNNEST``: a nested object is read through its ``code``.
            supports_from_unnest=False,
            # ``aggregation: measure`` is Databricks Metric View specific.
            unsupported_aggregations=["measure"],
        )

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """``schema.code``: a schema is a user, and a database is not part of a name."""
        if not schema:
            return self.quote_identifier(code)
        return f"{self.quote_identifier(schema)}.{self.quote_identifier(code)}"

    def group_by_keys(self, keys: list[tuple[int, str]]) -> str:
        """The keys' SQL: a position is a constant here (ORA-03162)."""
        return ", ".join(sql for _, sql in keys)

    def ungrouped_value(self, sql: str) -> str:
        """``MAX(sql)``: a scalar subquery beside aggregates without a ``GROUP BY``
        is ORA-00937, the aggregate of it is not."""
        return f"MAX({sql})"

    def alias_relation(self, relation: str, alias: str) -> str:
        """``relation alias``: ``AS`` before a table or subquery alias is ORA-03048."""
        return f"{relation} {alias}"

    def limit_clauses(self, limit: int | None, offset: int | None) -> list[str]:
        """``OFFSET m ROWS`` then ``FETCH NEXT n ROWS ONLY``: ``LIMIT`` is ORA-03049.

        Neither needs an ``ORDER BY``, and both work in a subquery, a CTE and
        over a union (probed).
        """
        clauses = []
        if offset is not None:
            clauses.append(f"OFFSET {offset} ROWS")
        if limit is not None:
            clauses.append(f"FETCH NEXT {limit} ROWS ONLY")
        return clauses

    def random_fraction_sql(self) -> str:
        """``DBMS_RANDOM.VALUE``, drawn for each row by asking for ``ROWNUM``.

        A filter that reads no column is evaluated once per query: ``WHERE
        DBMS_RANDOM.VALUE < 0.5`` kept all of a table's 10,000 rows or none,
        on a table, an inline view and a ``CONNECT BY`` row source alike.
        ``ROWNUM`` is there in every query block, and with it the draw is the
        row's: about 100 rows of the 10,000 at 1 percent, on those and on a
        join (probed).
        """
        return "CASE WHEN ROWNUM > 0 THEN DBMS_RANDOM.VALUE END"

    def render_unnest(self, node: Unnest) -> str:
        """Oracle has no ``UNNEST``; a nested object is read through its ``code``."""
        raise UnsupportedNestedAccessError(self.name, node.alias)

    # -- types and casts ---------------------------------------------------

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def _compile_cast(self, inner: Expr, type_name: str, *, source_exact: bool = False) -> str:
        """``CAST``, with a date's time of day cut and a literal written as one.

        A cast to ``DATE`` keeps the time (probed), so it is truncated. A text
        literal cast to a date or a timestamp is the ANSI typed literal: a cast
        of text reads it through the session's ``NLS_DATE_FORMAT``, which
        rejects ``'2026-08-15'`` by default (ORA-01861).
        """
        resolved = self._resolve_type_name(type_name)
        typed = self._typed_literal(inner, resolved)
        if typed is not None:
            return typed
        if resolved.upper() == "DATE" and _is_date_column(inner):
            return self.compile_expr(inner)  # its day, a DATE already
        cast = f"CAST({self.compile_expr(inner)} AS {resolved})"
        if resolved.upper() == "DATE" and not _is_whole_date(inner):
            return f"TRUNC({cast})"
        return cast

    def _typed_literal(self, inner: Expr, resolved: str) -> str | None:
        """``DATE '...'`` or ``TIMESTAMP '...'`` for an ISO text literal, else ``None``."""
        if not isinstance(inner, Literal) or not isinstance(inner.value, str):
            return None
        text = inner.value.strip()
        kind = resolved.upper()
        if kind == "DATE":
            if _DATE_LITERAL_RE.match(text):
                return f"DATE {self.quote_string_literal(text)}"
            if _TIMESTAMP_LITERAL_RE.match(text):
                return f"DATE {self.quote_string_literal(text[:10])}"
            return None
        if kind == "TIMESTAMP":
            if _DATE_LITERAL_RE.match(text):
                return f"TIMESTAMP {self.quote_string_literal(text + ' 00:00:00')}"
            if _TIMESTAMP_LITERAL_RE.match(text):
                clock = text.replace("T", " ")
                if clock.count(":") == 1:
                    clock += ":00"
                return f"TIMESTAMP {self.quote_string_literal(clock)}"
        return None

    # -- text compared with a date ------------------------------------------

    def compile_expr(self, expr: Expr, _parent_prec: int = 0, *, _written: bool = False) -> str:
        """A column declared a ``date`` is its day: ``TRUNC(col)``.

        Oracle's ``DATE`` has a time of day, and an OBML date has none. Read as
        stored, two times of one day were two groups, ``COUNT(DISTINCT)``
        counted times, and ``= DATE '2024-03-01'`` missed 13:05; the other
        engines' ``DATE`` holds no time to keep apart. Compared with a day, the
        column is bounded instead (:meth:`_day_bounds`), so an index on it
        still serves the filter.
        """
        if _is_date_column(expr):
            return f"TRUNC({super().compile_expr(expr)})"
        if isinstance(expr, Between):
            if (bounded := self._between_days(expr)) is not None:
                return self._wrap_if_lower(bounded, self._PREC_CMP, _parent_prec)
            expr = replace(
                expr,
                low=self._as_compared(expr.low, expr.expr),
                high=self._as_compared(expr.high, expr.expr),
            )
        return super().compile_expr(expr, _parent_prec, _written=_written)

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        if op.strip().upper() in _DISTINCT_FROM:
            return self._compile_distinct_from(left, op.strip().upper(), right)
        if op.strip() in _COMPARISONS:
            day = _day_of(right) if _is_date_column(left) else None
            if day is not None and (bounded := self._day_bounds(left, op.strip(), day)):
                return bounded
            left, right = self._as_compared(left, right), self._as_compared(right, left)
        return super()._compile_binary_op(left, op, right)

    def null_safe_equal(self, left: Expr, right: Expr, value_type: str | None = None) -> Expr:
        """The compiler's join on two values that may be NULL, as equalities
        Oracle joins by hash: ``NVL(a, s) = NVL(b, s) AND NVL2(a, 1, 0) =
        NVL2(b, 1, 0)``, *s* a stand-in of *value_type* (:data:`_NULL_STAND_IN`).

        The spelled-out ``OR``, or a ``CASE`` around it, is no equality: Oracle
        compared every row of one side with every row of the other, 86 s and
        51 s for 20,000 groups, where these took 0.01 s. The flag tells a NULL
        from a value equal to the stand-in, so any value of the type will do.
        The type must be the value's own (:func:`join_key_type`), not one the
        model declares for it: ``'0'`` next to a ``DATE`` raises ORA-01847, a
        date literal next to a number ORA-00932. Of no known type,
        the ``CASE`` that ``IS NOT DISTINCT FROM`` is (:meth:`_compile_distinct_from`):
        the spelled-out ``OR`` also lost rows as a join's condition, two grouped
        CTEs keyed by a ``CAST(... AS TIMESTAMP)``, left-joined on it, with a
        ``WHERE`` on the right side's value, returning only the NULL key's row.
        Built here, for the compiler's conditions alone: a model's own
        ``a = b OR (...)`` is NULL where ``a`` or ``b`` alone is, and stays so.
        """
        stand_in = _NULL_STAND_IN.get(value_type or "")
        if stand_in is None:
            same = super().null_safe_equal(left, right)
            distinct = CaseExpr(
                when_clauses=[(same, Literal.number(0))], else_clause=Literal.number(1)
            )
            return BinaryOp(left=distinct, op="=", right=Literal.number(0))

        def value(side: Expr) -> Expr:
            return FunctionCall(name="NVL", args=[side, stand_in])

        def present(side: Expr) -> Expr:
            return FunctionCall(name="NVL2", args=[side, Literal.number(1), Literal.number(0)])

        return BinaryOp(
            left=BinaryOp(left=value(left), op="=", right=value(right)),
            op="AND",
            right=BinaryOp(left=present(left), op="=", right=present(right)),
        )

    def union_integer_type(self, precision: int | None) -> str | None:
        """``NUMBER(p)``, *p* the column's ``sqlPrecision`` or 19.

        Oracle keeps a ``NUMBER``'s precision through a ``UNION ALL`` only
        where every leg is the same ``NUMBER(p, s)``; beside a NULL of another
        type, or an untyped one, the column is a ``NUMBER`` without a
        precision, which python-oracledb reads as a double: 9007199254740993
        arrived as 9007199254740992.0. Both sides cast to one ``NUMBER(p)`` keep
        it an integer, exact; a value of more than *p* digits raises ORA-01438
        rather than arriving rounded.
        """
        return f"NUMBER({min(max(precision or 19, 1), 38)})"

    def null_safe_equal_sql(
        self, left_sql: str, right_sql: str, value_type: str | None = None
    ) -> str:
        """:meth:`null_safe_equal` of two operands written already."""
        stand_in = _NULL_STAND_IN.get(value_type or "")
        if stand_in is None:
            same = f"{left_sql} = {right_sql} OR {left_sql} IS NULL AND {right_sql} IS NULL"
            return f"(CASE WHEN {same} THEN 0 ELSE 1 END = 0)"
        s = self.compile_expr(stand_in)
        return (
            f"(NVL({left_sql}, {s}) = NVL({right_sql}, {s})"
            f" AND NVL2({left_sql}, 1, 0) = NVL2({right_sql}, 1, 0))"
        )

    def _compile_distinct_from(self, left: Expr, op: str, right: Expr) -> str:
        """``IS [NOT] DISTINCT FROM``, which Oracle does not have (ORA-00908).

        ``CASE WHEN a = b OR (a IS NULL AND b IS NULL) THEN 0 ELSE 1 END`` is 1
        exactly where *a* and *b* are distinct, and never NULL: a NULL against 1
        is distinct, where ``NOT (a = b OR ...)`` would be unknown. Its ``=`` is
        the comparison every other filter writes, so a day is still compared as
        a date. ``DECODE`` would also hold two NULLs equal, but converts *b* to
        the type of *a*, so it disagrees with ``=`` on a time against a date,
        ``1`` against ``'01'`` and a ``CHAR`` against a literal, and the answer
        changes with the order of the two.

        """
        equal = self._compile_binary_op(left, "=", right)
        both_null = super()._compile_binary_op(IsNull(expr=left), "AND", IsNull(expr=right))
        answer = 1 if op == "IS DISTINCT FROM" else 0
        return f"CASE WHEN {equal} OR {both_null} THEN 0 ELSE 1 END = {answer}"

    def _day_bounds(self, column: Expr, op: str, day: datetime.date) -> str | None:
        """*column* compared with *day* as its day would be, through bounds on
        the column as stored: ``= day`` is ``>= day AND < next day``, ``<= day``
        is ``< next day``. ``None`` where the next day would be past
        9999-12-31, which Oracle refuses to build (ORA-01841)."""
        raw = super().compile_expr(column)
        if op in ("<", ">="):
            return f"{raw} {op} {self._day_literal(day)}"
        if day == datetime.date.max:
            return None
        if op == "=":
            return self._days_range(raw, day, day)
        if op in ("<>", "!="):
            return f"(NOT {self._days_range(raw, day, day)})"
        end = self._day_literal(day + datetime.timedelta(days=1))
        return f"{raw} < {end}" if op == "<=" else f"{raw} >= {end}"

    def _between_days(self, node: Between) -> str | None:
        """A date column between two days, as bounds on the column as stored."""
        low, high = _day_of(node.low), _day_of(node.high)
        if not _is_date_column(node.expr) or low is None or high is None:
            return None
        if high == datetime.date.max:
            return None
        ranged = self._days_range(super().compile_expr(node.expr), low, high)
        return f"(NOT {ranged})" if node.negated else ranged

    def _days_in(self, node: InList) -> str | None:
        """A date column in a list of days, as one range on the column as
        stored for each day, so an index on it still serves the filter."""
        days = [_day_of(value) for value in node.values]
        if not _is_date_column(node.expr) or not days:
            return None
        whole = [day for day in days if day is not None and day != datetime.date.max]
        if len(whole) != len(days):
            return None
        raw = super().compile_expr(node.expr)
        ranges = f"({' OR '.join(self._days_range(raw, day, day) for day in whole)})"
        return f"(NOT {ranges})" if node.negated else ranges

    def _days_range(self, raw: str, first: datetime.date, last: datetime.date) -> str:
        """*raw*, a date column as stored, on a day from *first* to *last*;
        *last* is before 9999-12-31, whose next day Oracle cannot build."""
        start = self._day_literal(first)
        end = self._day_literal(last + datetime.timedelta(days=1))
        return f"({raw} >= {start} AND {raw} < {end})"

    def _day_literal(self, day: datetime.date) -> str:
        return f"DATE {self.quote_string_literal(day.isoformat())}"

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
        """The range's days start at midnight, so a date column is bounded as
        stored, where an index on it still serves the filter."""
        if zone is None and _is_date_column(column):
            raw = super().compile_expr(column)
            start, end = self._relative_dates(
                unit, count, direction, include_current, calendar, to_date
            )
            return f"({raw} >= {start} AND {raw} < {end})"
        return super().compile_relative_date_range(
            column,
            unit,
            count,
            direction,
            include_current,
            calendar,
            to_date,
            zone,
            stored_in,
            grain,
        )

    def _compile_in_list(self, node: InList, _parent_prec: int) -> str:
        if (ranges := self._days_in(node)) is not None:
            return ranges
        node = replace(node, values=[self._as_compared(v, node.expr) for v in node.values])
        return super()._compile_in_list(node, _parent_prec)

    def _as_compared(self, value: Expr, other: Expr) -> Expr:
        """*value*, a text literal compared with *other*, a date or a time, as a
        typed literal; anything else as it is.

        A filter's value arrives as text (``'2026-01-01'``), which every other
        engine converts to the column's type. Oracle converts it through the
        session's ``NLS_DATE_FORMAT``, ``DD-MON-RR`` by default, and refuses
        an ISO date (ORA-01861). Typed here, it does not depend on the session.
        The filter marks its value where it knows the field is a date or a time
        (``Literal.temporal``), which still holds once a wrapper compares it
        with a CTE's column, whose type the SQL no longer shows.
        """
        if not (isinstance(value, Literal) and isinstance(value.value, str)):
            return value
        if not (value.temporal or self._is_temporal(other)):
            return value
        text = value.value.strip()
        if _DATE_LITERAL_RE.match(text):
            return Cast(expr=value, type_name="date")
        if _TIMESTAMP_LITERAL_RE.match(text):
            return Cast(expr=value, type_name="timestamp")
        return value

    def _is_temporal(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a date or a time: a column declared one,
        a cast to one, a time read in a zone, or a function that returns one."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind in _TEMPORAL_TYPES
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper().startswith(("DATE", "TIMESTAMP"))
            case InTimeZone() | WallClock() | Moment() | MomentClock() | UtcMoment():
                return True
            case PeriodOffset() | UtcPeriod() | OffsetShift():
                return True
            case CaseExpr(when_clauses=whens, else_clause=otherwise):
                results = [then for _, then in whens]
                return any(map(self._is_temporal, [*results, *([otherwise] if otherwise else [])]))
            case FunctionCall(name=name, args=args) | WindowFunction(func_name=name, args=args):
                if name.lower() in _TEMPORAL_FUNCTIONS:
                    return True
                return name.lower() in _PASSING_FUNCTIONS and any(
                    map(self._is_temporal, _value_arguments(name, args))
                )
        return False

    # -- dates and times -----------------------------------------------------

    def render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        """The period as the catalog's ``date_trunc``, a week's and a fiscal
        one's too, as a filter on the period writes it (``make_period_expr``).

        It compiles to the calendar's week and the fiscal floor, the SQL the
        base class writes for them, but stays a node :func:`_is_whole_date`
        knows for a midnight. A period cast to a date is then truncated nowhere
        or everywhere: a ``SELECT`` and ``GROUP BY`` of ``TRUNC(CAST(...))``
        with a ``HAVING`` of the ``CAST`` alone is ORA-00979.
        """
        return self._render_time_grain(column, grain)

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """``TRUNC(x, 'MM')`` and its kin; there is no ``DATE_TRUNC`` (ORA-00904).

        A date column's day or a longer period is truncated from the column as
        stored: ``TRUNC(TRUNC(d), 'MM')`` is ``TRUNC(d, 'MM')``.
        """
        if _is_date_column(value) and unit not in ("hour", "minute", "second"):
            return self._render_date_trunc_sql(super().compile_expr(value), unit)
        return self._render_date_trunc_sql(self.compile_expr(value), unit)

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        """``TRUNC`` to *grain*, a ``DATE``. A second is the ``DATE`` itself,
        whose cast drops the fraction (probed: ``12.999`` gives ``12``)."""
        if grain == "second":
            return f"CAST({column_sql} AS DATE)"
        return f"TRUNC({column_sql}, '{_TRUNC_FORMATS[grain]}')"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """The ISO week of the next day, a day back: Sunday's own date on a Sunday."""
        return f"(TRUNC({self.compile_expr(value, _parent_prec=self._PREC_ADD)} + 1, 'IW') - 1)"

    def current_date_sql(self) -> str:
        """The database server's date: ``CURRENT_DATE`` is the session's, and the
        session's zone is the client machine's."""
        return "TRUNC(SYSDATE)"

    def _render_current_date(self) -> str:
        return self.current_date_sql()

    def _render_session_timestamp(self) -> str:
        """The database server's clock, as :meth:`current_date_sql`."""
        return "CAST(SYSTIMESTAMP AS TIMESTAMP)"

    def _render_today_in_zone(self, zone: str) -> str:
        """``SYSTIMESTAMP`` is an instant; read in *zone*, its date."""
        return f"TRUNC(SYSTIMESTAMP AT TIME ZONE {self._quote_zone(zone)})"

    def _render_now_in_zone(self, zone: str) -> str:
        """The instant read in *zone*, as a ``TIMESTAMP`` without the zone."""
        return self._render_clock_in("SYSTIMESTAMP", zone)

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """``FROM_TZ`` declares a naive value's zone, and the clock time in *zone*
        is read from the instant (:meth:`_render_clock_in`)."""
        rendered = self.compile_expr(value)
        if from_zone is not None:
            rendered = f"FROM_TZ({_as_timestamp(rendered)}, {self._quote_zone(from_zone)})"
        return self._render_clock_in(rendered, zone)

    def _render_moment_value(self, moment: Moment) -> str:
        """The ANSI literal with its offset, which keeps the instant."""
        time = self._moment_time(moment)
        return f"TIMESTAMP {self.quote_string_literal(f'{time} {moment.offset}')}"

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """The clock time *value_sql*, an instant, shows in *zone*, as a ``TIMESTAMP``.

        The UTC time plus the zone's offset then, not ``CAST(v AT TIME ZONE z AS
        TIMESTAMP)``. Two of those casts with one clock time compare equal, but
        ``GROUP BY`` and ``DISTINCT`` still tell their instants apart: the two
        02:30 of 2024-10-27 in Berlin stayed two groups (probed), where a
        dimension groups the hour the clocks show twice as one.
        """
        if zone in _UTC_ZONES:
            return f"SYS_EXTRACT_UTC({value_sql})"
        read = f"({value_sql} AT TIME ZONE {self._quote_zone(zone)})"
        minutes = f"EXTRACT(TIMEZONE_HOUR FROM {read}) * 60 + EXTRACT(TIMEZONE_MINUTE FROM {read})"
        return f"(SYS_EXTRACT_UTC({read}) + NUMTODSINTERVAL({minutes}, 'MINUTE'))"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """A UTC time as the instant it is, at the offset ``+00:00``: the region
        ``'UTC'`` is the same instant, but python-oracledb's thin mode cannot
        fetch a value with a named zone (DPY-3022)."""
        return f"FROM_TZ({_as_timestamp(self.compile_expr(node.expr))}, '+00:00')"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """The first moment *zone*'s clock shows the date *day_sql* or later.

        Never ``FROM_TZ`` of the date's midnight in *zone*: where the clocks skip
        that midnight (Santiago, Beirut) it raises ORA-01878. Two candidates
        instead: the midnight at the zone's offset a day before, and at its
        offset a day after, each read with ``TO_CHAR(..., 'TZH:TZM')`` and given
        to ``FROM_TZ``. The earlier one that shows the date wins: the moment the
        clocks jump past a midnight they skip, the first of two where they show
        it twice. Probed against a search over the zone's clock on 14 dates in 7
        zones. Its clock times are cast, which compares right; only grouping
        does not (:meth:`_render_clock_in`).

        Each candidate writes the date twice and each check three times, 14 in
        all: this is applied to every bound of a relative range, whose date
        may be long already.
        """
        quoted = self._quote_zone(zone)
        midnight = f"CAST({day_sql} AS TIMESTAMP)"

        def candidate(sign: str) -> str:
            then = f"FROM_TZ({midnight} {sign} INTERVAL '1' DAY, 'UTC') AT TIME ZONE {quoted}"
            return f"(FROM_TZ({midnight}, TO_CHAR({then}, 'TZH:TZM')) AT TIME ZONE 'UTC')"

        def shows(moment: str) -> str:
            return f"CAST({moment} AT TIME ZONE {quoted} AS TIMESTAMP) >= {midnight}"

        before, after = candidate("-"), candidate("+")
        return (
            f"CASE WHEN {shows(before)} AND (NOT {shows(after)} OR {before} <= {after}) "
            f"THEN {before} ELSE {after} END"
        )

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        """*count* units after *date_sql*, a ``DATE``; a month (quarter, year)
        as :meth:`_months_moved` moves it."""
        if unit in _MONTHS:
            return self._months_moved(date_sql, str(count * _MONTHS[unit]), keep_fraction=False)
        per, interval = _DAY_UNITS[unit]
        return f"({date_sql} + NUMTODSINTERVAL({count * per}, '{interval}'))"

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        if unit not in _MONTHS:
            return self.date_add_sql(timestamp_sql, unit, count)
        return self._added(timestamp_sql, unit, str(count))

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """The catalog's ``date_add``, a ``TIMESTAMP`` as it documents."""
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        return self._added(self.compile_expr(value), unit, n)

    def _added(self, value_sql: str, unit: str, n_sql: str) -> str:
        """*n_sql* units after *value_sql*, a ``TIMESTAMP`` with its fraction of a
        second; a month (quarter, year) as :meth:`_months_moved` moves it."""
        if unit not in _MONTHS:
            return self._days_added(value_sql, unit, n_sql)
        months = n_sql if _MONTHS[unit] == 1 else f"{n_sql} * {_MONTHS[unit]}"
        return self._months_moved(value_sql, months, keep_fraction=True)

    def _months_moved(self, value_sql: str, months_sql: str, *, keep_fraction: bool) -> str:
        """*months_sql* Gregorian months after *value_sql*, at its time of day:
        the same day of the month, or the last day where that does not exist,
        as on every other engine (2026-01-31 plus a month is 2026-02-28, and
        2026-02-28 plus a month 2026-03-28).

        The first of the value's month moves by an interval (:func:`_months`),
        never onto a missing day; the value's day of the month comes back, or
        the target month's last (:func:`_days_to_month_end`) where it is
        earlier, then its time of day. The value is written five times.
        *keep_fraction* adds the time as a ``TIMESTAMP``: a ``DATE`` plus an
        interval drops the fraction of a second.
        """
        target = f"TRUNC({value_sql}, 'MM') + {_month_interval(months_sql)}"
        day = f"EXTRACT(DAY FROM {_as_timestamp(value_sql)}) - 1"
        moved = f"{target} + LEAST({day}, {_days_to_month_end(target)})"
        if keep_fraction:
            day_time = f"({value_sql} - CAST(TRUNC({value_sql}) AS TIMESTAMP))"
            return f"(CAST({moved} AS TIMESTAMP) + {day_time})"
        return f"({moved} + ({value_sql} - TRUNC({value_sql})))"

    def period_start_add_sql(self, start_sql: str, unit: str, count: int) -> str:
        """A month interval alone (:func:`_months`): *start_sql* is the first of a
        month, which every month has, at midnight, so :meth:`date_add_sql`'s
        guard for a day the month lacks (which writes it five times) changes
        nothing. A ``DATE``, as :meth:`date_add_sql` gives, from a fiscal floor's
        ``TIMESTAMP`` too: compared with a ``DATE`` column, a ``TIMESTAMP`` bound
        converts the column, which no index on it serves."""
        if unit not in _MONTHS:
            return self.date_add_sql(start_sql, unit, count)
        months = _month_interval(str(count * _MONTHS[unit]))
        return f"CAST({start_sql} + {months} AS DATE)"

    def _fiscal_floor(self, value: Expr, grain: TimeGrain) -> Expr:
        """The base's floor with a month interval alone for both of its moves.

        The catalog's ``date_add`` writes its operand five times (:meth:`_added`),
        and the floor nests two: 25 copies of the value, which a relative range
        nests again, into tens of megabytes of SQL. The floor reads the value's
        month alone, so the value is truncated to its month first, written once:
        the first of a month at midnight, which every month has, moved back and
        on by :func:`_months`. The cast gives the ``TIMESTAMP(9)`` the catalog's
        ``date_add`` does (its interval arithmetic carries nine digits of a
        second).
        """
        shift = fiscal_shift(grain, self.fiscal_year_start_month)
        if shift == 0:
            return super()._fiscal_floor(value, grain)
        month = FunctionCall(name="date_trunc", args=[Literal.string("month"), value])
        back = BinaryOp(left=month, op="-", right=_months(shift))
        calendar = Literal.string(calendar_grain(grain).value)
        floor = FunctionCall(name="date_trunc", args=[calendar, back])
        moved = BinaryOp(left=floor, op="+", right=_months(shift))
        return Cast(expr=moved, type_name="TIMESTAMP(9)")

    def _days_added(self, value_sql: str, unit: str, n_sql: str) -> str:
        """A day-to-second interval added: a ``DATE`` stays one, a ``TIMESTAMP`` too."""
        per, interval = _DAY_UNITS[unit]
        n = n_sql if per == 1 else f"{n_sql} * {per}"
        return f"({value_sql} + NUMTODSINTERVAL({n}, '{interval}'))"

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """Boundaries crossed, as the catalog counts them: both ends truncated to
        *unit*, then the Gregorian months between them (:func:`_month_number`),
        or the days (``DATE`` minus ``DATE`` is a number of days) in the unit,
        rounded off the last digit of a third or a seventh."""
        left = self._render_date_trunc_sql(self.compile_expr(start), unit)
        right = self._render_date_trunc_sql(self.compile_expr(end), unit)
        if unit in _MONTHS:
            count = f"({_month_number(right)} - {_month_number(left)})"
            if _MONTHS[unit] != 1:
                count = f"{count} / {_MONTHS[unit]}"
        else:
            count = f"ROUND(({right} - {left}) * {_PER_DAY[unit]})"
        return f"CAST({count} AS {self._resolve_type_name('int')})"

    def guard_zero_divisor(self, right: Expr | None, right_sql: str) -> str:
        """``CASE WHEN d = 0 THEN NULL ELSE d END`` rather than ``NULLIF(d, 0)``.

        ``NULLIF`` refuses a first argument that is the literal NULL (ORA-00932),
        and the optimizer makes one of a column read from a join ``ON 1 = 0``,
        as the comparison of a period without a date is (probed).
        """
        guarded = super().guard_zero_divisor(right, right_sql)
        if guarded == right_sql:
            return guarded
        return f"CASE WHEN {right_sql} = 0 THEN NULL ELSE {right_sql} END"

    def _render_function(self, name: str, args: list[Expr]) -> str:
        """``nullif`` as a ``CASE``, for the reason :meth:`guard_zero_divisor` gives."""
        if name == "nullif":
            value = self.compile_expr(args[0])
            other = self.compile_expr(args[1])
            return f"CASE WHEN {value} = {other} THEN NULL ELSE {value} END"
        return super()._render_function(name, args)

    def _render_div(self, args: list[Expr]) -> str:
        """No ``DIV``: ``/`` is exact here, and ``TRUNC`` goes toward zero."""
        return self._render_div_by_truncation(args)

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        """One row per period by ``CONNECT BY LEVEL``: a recursive ``WITH`` cannot
        nest in a CTE's body here, not even in a subquery of it (ORA-32034), and
        ``CONNECT BY`` takes the scalar subqueries the bounds are. A plain
        ``WITH`` nests in a CTE's body. No rows where the bounds are NULL or the
        range ends before it starts.

        *min_date* starts a period, so a month (quarter, year) is an interval
        (:func:`_months`) from it, a ``DATE`` as every other period is. The rows
        are counted before they are made, from the Gregorian months between the
        bounds (:func:`_month_number`) or the days: a condition on the next
        period would make it, and the one after December 9999 is past the last
        date Oracle has (ORA-01841).

        The periods are blocks of :data:`_SPINE_BLOCK` by the places in a block,
        two row sources of a few thousand rows at most: one ``CONNECT BY`` of
        the 2.9 million days from 2023 to a placeholder 9999-12-31 ran out of
        memory (ORA-30009).
        """
        per = _MONTHS[grain] if grain in _MONTHS else _DAY_UNITS[grain][0]
        index = f"(spine_block * {_SPINE_BLOCK} + spine_place)"
        n = index if per == 1 else f"{index} * {per}"
        if grain in _MONTHS:
            step = f"CAST({min_date} + {_month_interval(n)} AS DATE)"
            between = f"({_month_number(max_date)} - {_month_number(min_date)})"
        else:
            step = f"({min_date} + {n})"
            between = f"({max_date} - {min_date})"
        last = between if per == 1 else f"{between} / {per}"
        prev = self.date_add_sql("spine_date", offset_grain, offset)
        source = self.alias_relation(
            f"(\n"
            f"  SELECT {step} AS spine_date\n"
            f"  FROM (\n"
            f"    SELECT LEVEL - 1 AS spine_block\n"
            f"    FROM dual\n"
            f"    WHERE {min_date} <= {max_date}\n"
            f"    CONNECT BY LEVEL <= FLOOR({last} / {_SPINE_BLOCK}) + 1\n"
            f"  ), (\n"
            f"    SELECT LEVEL - 1 AS spine_place\n"
            f"    FROM dual\n"
            f"    CONNECT BY LEVEL <= {_SPINE_BLOCK}\n"
            f"  )\n"
            f"  WHERE {index} <= {last}\n"
            f")",
            "spine",
        )
        return (
            f"SELECT spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM {source}"
        )

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Oracle has no ``ILIKE``: ``LOWER`` of both sides."""
        return self._compile_lower_like(column, pattern, negated=negated)

    # -- the function catalog ------------------------------------------------

    def _render_concat(self, args: list[Expr]) -> str:
        """``||`` reads NULL as the empty string (``'a' || NULL`` is ``'a'``), and so
        does ``CONCAT``: guarded, so a NULL argument makes the result NULL."""
        return self._render_null_guard(self._render_concat_operator_chain(args), args)

    def _render_position(self, args: list[Expr]) -> str:
        """``INSTR(haystack, needle)``: no ``POSITION``."""
        return f"INSTR({self.compile_expr(args[1])}, {self.compile_expr(args[0])})"

    def _render_split_part(self, args: list[Expr]) -> str:
        """The *n*-th match of a field followed by the delimiter or the text's end.

        Not ``INSTR(x, d, 1, n)``, which counts overlapping occurrences: the fourth
        field of ``'a::b::::c'`` came back NULL. Nor a delimiter added to the end,
        which can pair with the text's last characters: the second field of
        ``'a::b:'`` came back ``'b'``. The delimiter is escaped for the pattern,
        and ``'n'`` lets a field span a newline. A field past the last is NULL
        here, not ``''``: Oracle has no empty string.
        """
        text = self.compile_expr(args[0])
        delimiter = self.compile_expr(args[1])
        n = self.compile_expr(args[2])
        escaped = (
            f"REGEXP_REPLACE({delimiter}, {self._quote_text(_REGEX_SPECIAL)}, "
            f"{self._quote_text(_ESCAPED_MATCH)})"
        )
        pattern = f"{self._quote_text('(.*?)(')} || {escaped} || {self._quote_text('|$)')}"
        return f"REGEXP_SUBSTR({text}, {pattern}, 1, {n}, 'n', 1)"

    def _render_starts_with(self, args: list[Expr]) -> str:
        """The text's first characters, as many as the prefix has."""
        text = self.compile_expr(args[0])
        prefix = self.compile_expr(args[1])
        return f"(SUBSTR({text}, 1, LENGTH({prefix})) = {prefix})"

    def _render_ends_with(self, args: list[Expr]) -> str:
        """The text's last characters, as many as the suffix has: all of it where
        the suffix is longer, so the answer is false rather than NULL."""
        text = self.compile_expr(args[0])
        suffix = self.compile_expr(args[1])
        start = f"GREATEST(LENGTH({text}) - LENGTH({suffix}) + 1, 1)"
        return f"(SUBSTR({text}, {start}) = {suffix})"

    def _render_to_number(self, args: list[Expr]) -> str:
        """A number as its text with a point, whatever the session's decimal
        character, then as any text: cast to text, ``4.6`` was ``'4,6'`` under
        ``NLS_NUMERIC_CHARACTERS = ',.'``, which no numeral matches.

        Only where the SQL shows it is a number (:meth:`_is_numeric`). A metric
        read back from a CTE's column says no type, so it is cast to text in
        the session's format, as on every engine; under ``',.'`` its numeral
        does not match and the answer is NULL.
        """
        if not self._is_numeric(args[0]):
            return super()._render_to_number(args)
        text = f"TO_CHAR({self.compile_expr(args[0])}, 'TM9', {_POINT_AS_DECIMAL})"
        test = f"REGEXP_LIKE({text}, {self._quote_text(self._NUMERIC_TEXT_RE)})"
        return f"CASE WHEN {test} THEN {self._render_safe_number_cast(text)} END"

    def _is_numeric(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a number: a numeric literal, a column
        declared one, a cast to one, arithmetic (``value + 0``, not a date's), a
        function or aggregate that returns one (``abs``, ``SUM``), or one of its
        arguments that is (``coalesce``, ``MAX``, a ``CASE``)."""
        match expr:
            case Literal(value=v):
                return isinstance(v, int | float | Decimal) and not isinstance(v, bool)
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind in _NUMERIC_TYPES
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper().startswith(_NUMERIC_SQL_TYPES)
            case BinaryOp(left=left, op=op, right=right):
                if op.strip() in ("*", "/"):
                    return True
                operands = (left, right)
                return (
                    op.strip() in ("+", "-")
                    and not any(map(self._is_temporal, operands))
                    and any(map(self._is_numeric, operands))
                )
            case UnaryOp(op=op, operand=operand):
                return op.strip() == "-" and self._is_numeric(operand)
            case CaseExpr(when_clauses=whens, else_clause=otherwise):
                results = [then for _, then in whens]
                return any(map(self._is_numeric, [*results, *([otherwise] if otherwise else [])]))
            case FunctionCall(name=name, args=args) | WindowFunction(func_name=name, args=args):
                return self._returns_number(name, args)
        return False

    def _returns_number(self, name: str, args: list[Expr]) -> bool:
        """Whether a call of *name* on *args* returns a number."""
        if name.upper() in _NUMERIC_AGGREGATES:
            return True
        if name.lower() in _PASSING_FUNCTIONS:
            return any(map(self._is_numeric, _value_arguments(name, args)))
        spec = lookup_function(name)
        if spec is None:
            return False
        if spec.name == "cast":
            target = _cast_target_of(args[1]) if len(args) > 1 else None
            return isinstance(target, DecimalType) or (
                isinstance(target, SimpleType) and target.name in _NUMERIC_OBML_TYPES
            )
        if spec.result_type == "argument":
            return any(map(self._is_numeric, args))
        return spec.result_type in _NUMERIC_RESULTS

    def _render_safe_number_cast(self, trimmed: str) -> str:
        """``CAST ... DEFAULT NULL ON CONVERSION ERROR``, Oracle's safe cast, of the
        numeral with its point as the session's decimal character.

        The cast reads text through ``NLS_NUMERIC_CHARACTERS``: under ``',.'``
        it read ``'4.6'`` as no number at all (probed). The numeral has passed
        the catalog's pattern, so its one point is the decimal point.
        """
        double = self.render_obml_type(SimpleType(name="double"))
        decimal_character = "SUBSTR(TO_CHAR(0.5, 'FMD9'), 1, 1)"
        numeral = f"REPLACE({trimmed}, '.', {decimal_character})"
        return f"CAST({numeral} AS {double} DEFAULT NULL ON CONVERSION ERROR)"

    def _render_extract(self, unit: str, value: Expr) -> str:
        """An integer, from the value's own clock fields.

        ``EXTRACT`` reads a zoned value in UTC and takes no hour from a
        ``DATE`` (ORA-30076), so it reads the value as a ``TIMESTAMP``
        (:func:`_as_timestamp`).
        There is no ``QUARTER`` or ISO week field. A quarter is the month's:
        ``TO_CHAR(x, 'Q')`` counts the session's ``NLS_CALENDAR`` (Arabic
        Hijrah puts 2026-03-31 in the fourth). An ISO week is ``'IW'``, which
        is Gregorian in every session, never the ``NLS_TERRITORY``-dependent
        ``'D'``.
        """
        rendered = self.compile_expr(value)
        match unit:
            case "quarter":
                number = f"CEIL(EXTRACT(MONTH FROM {_as_timestamp(rendered)}) / 3)"
            case "week":
                number = f"TO_NUMBER(TO_CHAR({rendered}, 'IW'))"
            case "day_of_week":
                number = self._render_iso_day_of_week(value)
            case "second":
                number = f"TRUNC(EXTRACT(SECOND FROM {_as_timestamp(rendered)}))"
            case _:
                number = f"EXTRACT({self._SQL_UNITS[unit]} FROM {_as_timestamp(rendered)})"
        return f"CAST({number} AS {self._resolve_type_name('int')})"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """Days since the ISO week's Monday, plus one."""
        rendered = self.compile_expr(value, _parent_prec=self._PREC_ADD)
        return f"(TRUNC({rendered}) - TRUNC({rendered}, 'IW') + 1)"

    def _render_last_day(self, value: Expr) -> str:
        """The first of the month and the days to its end
        (:func:`_days_to_month_end`): a ``DATE``, the day alone. ``LAST_DAY``
        counts the session's ``NLS_CALENDAR`` (:func:`_months`)."""
        start = f"TRUNC({self.compile_expr(value)}, 'MM')"
        return f"({start} + {_days_to_month_end(start)})"

    def _render_current_time(self) -> str:
        """No ``TIME`` type: ``'HH24:MI:SS'`` text, as on Databricks and ClickHouse."""
        return f"TO_CHAR({self._render_current_timestamp()}, 'HH24:MI:SS')"

    def _render_round(self, args: list[Expr]) -> str:
        """``ROUND(x, n)``, the places always written, below 1e126.

        With its places, ``ROUND`` takes ties away from zero for a
        ``BINARY_DOUBLE`` as for a ``NUMBER`` (2.5 is 3, 0.25 at one place 0.3);
        without them, a double's ties go to even (2.5 is 2). It converts a
        double to ``NUMBER``, exact at any place a ``NUMBER`` has (1.75e-130 at
        130 places is 2e-130), so a double of 1e126 or more, an infinity or NaN
        (which compares as the largest value) raises there (ORA-01426,
        ORA-03087): it is returned as it is, whole at every place but the
        coarsest, and a ``NUMBER``'s rounding keeps its type. A place coarser
        than any ``NUMBER`` (more than 125 left of the point) is rounded in
        doubles, where a ``NUMBER`` is 0 anyway: 5e200 to 1e201 is 1e201.

        Outside ``NUMBER``'s range a double is not rounded as the others round
        it: one of 1e126 or more at a computed place, or at one between 1e110
        and 1e125, is returned as it is (1.25e200 at a computed -200 stays
        1.25e200), and one below 1e-130 converts to 0 (1.25e-200 at 200 places
        is 0, not 1e-200). Rounding those in doubles would take a branch whose
        type, ``BINARY_DOUBLE``, Oracle gives the whole expression, and every
        ``NUMBER`` result would lose its digits past the 17th.
        """
        value = self.compile_expr(args[0])
        digits = self._round_digits(args)
        if digits is not None and -digits > _NUMBER_EXPONENTS:
            return self._round_in_doubles(value, -digits)
        places = self.compile_expr(args[1]) if len(args) > 1 else "0"
        # A computed count of places may be NULL, which ROUND answers with NULL.
        unknown = f"WHEN {places} IS NULL THEN NULL " if digits is None else ""
        return (
            f"CASE {unknown}WHEN ABS({value}) >= 1E126D THEN {value} "
            f"ELSE ROUND({value}, {places}) END"
        )

    def _round_in_doubles(self, value: str, exponent: int) -> str:
        """*value* rounded half away from zero to a multiple of 10^*exponent*, in
        ``BINARY_DOUBLE``: 0 past the largest double."""
        if exponent > _DOUBLE_EXPONENTS:
            return self._render_infix(f"SIGN({value}) * 0")
        place = f"1E{exponent}D"
        quotient = f"ABS({value}) / {place}"
        rounded = f"SIGN({value}) * FLOOR({quotient} + 0.5) * {place}"
        return f"CASE WHEN {quotient} >= 1E38D THEN {value} ELSE {rounded} END"

    #: ``STDDEV`` and ``VARIANCE`` are 0 for one value here, where the sample
    #: statistics the catalog means are NULL.
    _STATISTIC_NAMES: dict[str, str] = {"STDDEV": "STDDEV_SAMP", "VARIANCE": "VAR_SAMP"}

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """A standard deviation or variance over the values as ``NUMBER``.

        Over ``BINARY_DOUBLE`` the sums of squares cancel far from zero: 10^9 +
        0.25..9.25 had a variance of 0 (probed). ``NUMBER`` keeps 38 digits,
        which held integers and decimals near 10^9 but not near 10^17; there
        :meth:`exact_statistic` computes them. A double past 1e126 raises
        (ORA-01426) rather than answer 0.
        """
        if name in _SPREADS and len(args) == 1:
            args = [Cast(expr=args[0], type_name="NUMBER")]
        return super()._compile_statistic(name, args, distinct=distinct)

    #: :meth:`_statistic_from_moments` in Oracle's types: ``DOUBLE PRECISION``
    #: is a decimal ``NUMBER`` here, the double ``BINARY_DOUBLE``.
    _MOMENTS_INTEGER = "NUMBER(38)"
    _MOMENTS_COUNT = "NUMBER(19)"
    _MOMENTS_DOUBLE = "BINARY_DOUBLE"
    _MOMENTS_DECIMAL = "NUMBER(38, {scale})"
    #: Oracle computes the aggregates' arguments for every row, whichever branch
    #: the ``CASE`` around them takes, and a value past ``NUMBER(38)`` raises
    #: there (ORA-01438): an integer expression of 1e39 did. A value of 19
    #: digits or more in units is left out of the sums, and its group keeps
    #: Oracle's own; one of 19 digits squared already passes the 10^37 limit.
    _MOMENTS_ROW_DIGITS = 19
    #: A federated fact leg's squares (:meth:`Dialect.exact_square`). Their sum
    #: is cast to ``NUMBER(38, 2 * places)`` (``type_resolver._partial_sum_type``),
    #: so a square or a sum past 38 digits is refused (ORA-01438), not rounded
    #: as Oracle's own ``NUMBER`` arithmetic would.
    _EXACT_SQUARE = ("NUMBER(38, {scale})", 19)

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """Every statistic from exact moments (:meth:`Dialect._statistic_from_moments`).

        Oracle's own variances, deviations, covariances, correlation and
        regressions of integers and decimals round in a ``NUMBER`` of 38
        digits, and subtract sums of squares far from zero: over values out to
        10^17, a variance of 7.5708502e-13 was 7.5708421e-13, and correlations
        and regression slopes were wrong from their 6th digit too. Past 10^37
        units squared, which ``NUMBER(38)`` cannot hold exactly, the group
        keeps Oracle's own, as does a group with a value of 19 digits or more
        in units (:attr:`_MOMENTS_ROW_DIGITS`) and a decimal of more than 19
        places.
        """
        return self._statistic_from_moments(aggregate, scales)

    def _compile_mode(self, args: list[Expr]) -> str:
        """``STATS_MODE``, whose tie was the smallest value in 200 of 200 tied
        groups, numbers and text (probed); ``MODE()`` is ORA-00936."""
        return f"STATS_MODE({self.compile_expr(args[0]) if args else 'NULL'})"

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """``MIN(v) KEEP (DENSE_RANK FIRST ...)`` / ``MAX(v) KEEP (... LAST ...)``.

        A row whose value or key is NULL takes part in neither: its key is NULL,
        sorted to the far end, and its value is NULL, so a group with no other
        row answers NULL rather than the value of a row without a key. A tie on
        the key goes to the least (first) or greatest (last) value.
        """
        v = self.compile_expr(value, _parent_prec=self._PREC_CMP + 1)
        k = self.compile_expr(key, _parent_prec=self._PREC_CMP + 1)
        kept = f"CASE WHEN {k} IS NOT NULL THEN {v} END"
        ranked = f"CASE WHEN {v} IS NOT NULL THEN {k} END"
        if last:
            return f"MAX({kept}) KEEP (DENSE_RANK LAST ORDER BY {ranked} NULLS FIRST)"
        return f"MIN({kept}) KEEP (DENSE_RANK FIRST ORDER BY {ranked} NULLS LAST)"

    def _compile_multi_field_count(self, args: list[Expr], distinct: bool) -> str:
        """The fields joined as text, counted where none is NULL.

        ``||`` skips a NULL here, so the guard is written out.
        """
        present = " AND ".join(
            f"{self.compile_expr(a, _parent_prec=self._PREC_CMP + 1)} IS NOT NULL" for a in args
        )
        # Each field's length before it, so no two tuples share a key: joined by
        # a separator alone, ('a|b', 'c') and ('a', 'b|c') did.
        joined = " || ".join(
            f"LENGTH({text}) || ':' || {text}" for text in map(self._as_key_text, args)
        )
        if distinct:
            return f"COUNT(DISTINCT CASE WHEN {present} THEN {joined} END)"
        return f"COUNT(CASE WHEN {present} THEN 1 END)"

    def _as_key_text(self, value: Expr) -> str:
        """*value* as text that tells every value apart.

        A date or a time in a fixed format that keeps all of it, where the
        session's (``DD-MON-RR``) drops the century and the time of day: a
        zoned value as its UTC time, any other through a ``TIMESTAMP``, which a
        ``DATE`` and a time read in a zone both become.
        """
        rendered = self.compile_expr(value)
        if self._is_zoned(value):
            return f"TO_CHAR(SYS_EXTRACT_UTC({rendered}), {_KEY_TIME_FORMAT}, {_GREGORIAN})"
        if self._is_temporal(value):
            return f"TO_CHAR({_as_timestamp(rendered)}, {_KEY_TIME_FORMAT}, {_GREGORIAN})"
        return f"TO_CHAR({rendered})"

    def _is_zoned(self, expr: Expr) -> bool:
        """Whether *expr* is a ``TIMESTAMP WITH TIME ZONE``: a zoned column, a cast
        to one, a moment with its offset, a UTC time as an instant."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind == "timestamp_tz"
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper().endswith("WITH TIME ZONE")
            case Moment(stored_in=stored_in):
                return stored_in is None
            case UtcMoment():
                return True
        return False
