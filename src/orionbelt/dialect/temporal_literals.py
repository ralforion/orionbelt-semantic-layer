# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Date and time literals that do not depend on the session, for the engines
whose own conversion of a text does: Oracle and SQL Server."""

from __future__ import annotations

import re

from orionbelt.ast.nodes import (
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InTimeZone,
    Literal,
    Moment,
    MomentClock,
    NestedField,
    OffsetShift,
    PeriodOffset,
    UtcMoment,
    UtcPeriod,
    WallClock,
    WindowFunction,
)
from orionbelt.dialect.base import Dialect

#: ISO dates and times, which become typed literals.
DATE_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIMESTAMP_LITERAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?$")
#: The operators a text value is compared to a date with.
COMPARISONS = frozenset({"=", "<>", "!=", "<", "<=", ">", ">="})
#: The abstract column types that are a date or a time.
_TEMPORAL_TYPES = frozenset({"date", "timestamp", "timestamp_tz"})
#: Catalog functions that return a date or a time, and the functions and
#: aggregates that return one of their arguments' values, a date over dates.
_TEMPORAL_FUNCTIONS = frozenset(
    {"date_trunc", "date_add", "last_day", "current_date", "current_timestamp"}
)
PASSING_FUNCTIONS = frozenset(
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


#: How the type of a time with its offset ends, on each of these engines.
_ZONED_TYPES = ("WITH TIME ZONE", "DATETIMEOFFSET")


def value_arguments(name: str, args: list[Expr]) -> list[Expr]:
    """The arguments of a call of *name* whose type the call returns."""
    return args if name.lower() in _ALL_VALUE_FUNCTIONS else args[:1]


class TypedTemporalLiterals(Dialect):
    """A dialect that writes a text compared with a date or a time as one."""

    def _as_compared(self, value: Expr, other: Expr) -> Expr:
        """*value*, a text literal compared with *other*, a date or a time, as a
        typed literal; anything else as it is.

        A filter's value arrives as text (``'2026-01-01'``), which most engines
        convert to the column's type. Oracle converts it through the session's
        ``NLS_DATE_FORMAT``, ``DD-MON-RR`` by default, and refuses an ISO date
        (ORA-01861). SQL Server reads it for a ``datetime`` column by the
        login's language: ``'2026-03-04'`` is April 3rd in German. Typed here,
        it does not depend on the session.
        The filter marks its value where it knows the field is a date or a time
        (``Literal.temporal``), which still holds once a wrapper compares it
        with a CTE's column, whose type the SQL no longer shows.
        """
        if not (isinstance(value, Literal) and isinstance(value.value, str)):
            return value
        if not (value.temporal or self._is_temporal(other)):
            return value
        text = value.value.strip()
        if DATE_LITERAL_RE.match(text):
            return Cast(expr=value, type_name="date")
        if TIMESTAMP_LITERAL_RE.match(text):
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
                return name.lower() in PASSING_FUNCTIONS and any(
                    map(self._is_temporal, value_arguments(name, args))
                )
        return False

    def _is_zoned(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a time with its offset: a zoned column, a
        cast to one, a moment with its offset, a UTC time as an instant."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind == "timestamp_tz"
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper().endswith(_ZONED_TYPES)
            case Moment(stored_in=stored_in):
                return stored_in is None
            case UtcMoment():
                return True
        return False
