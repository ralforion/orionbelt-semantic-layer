# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Filter expression builder — converts QueryFilter and MeasureFilter to AST expressions."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, TypedDict

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    Cast,
    ColumnRef,
    Exists,
    Expr,
    From,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    Join,
    JoinType,
    LikeMatch,
    Literal,
    Moment,
    MomentClock,
    RegexMatch,
    RelativeDateRange,
    Select,
    UnaryOp,
    Unnest,
    WallClock,
)
from orionbelt.compiler.expr_rewrite import map_column_refs, map_nodes
from orionbelt.compiler.filter_moments import as_moments
from orionbelt.compiler.period_literals import (
    build_period_filter_expr,
    column_is_date_bearing,
    dimension_is_date_bearing,
    has_period_literal,
)
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import FilterOperator, QueryFilter, Subquery, UsePathName
from orionbelt.models.semantic import (
    NUMBER_TYPES,
    DataObject,
    DataType,
    Dimension,
    FilterEnforcement,
    FilterLogic,
    FilterValue,
    Measure,
    MeasureFilter,
    MeasureFilterGroup,
    MeasureFilterItem,
    ModelFilter,
    SemanticModel,
    WeekStart,
)

if TYPE_CHECKING:
    from orionbelt.compiler.graph import JoinGraph, JoinStep, Waypoint


#: Operators a measure filter accepts, in the order ``_build_single_measure_filter`` matches them.
MEASURE_FILTER_OPERATORS = (
    "equals",
    "notequals",
    "gt",
    "gte",
    "lt",
    "lte",
    "inlist",
    "notinlist",
    "set",
    "notset",
    "contains",
    "notcontains",
    "starts_with",
    "ends_with",
    "like",
    "notlike",
    "ilike",
    "notilike",
    "between",
    "notbetween",
)


def _escape_like(val: str) -> str:
    """Escape SQL LIKE wildcard characters (% and _) with backslash."""
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: An ISO 8601 timestamp that names an offset: ``Z``, ``+02``, ``+0200``, ``+02:00``.
_NAMED_OFFSET = re.compile(
    r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)(:\d\d)?(?:[.,](\d+))?\s?(?:(Z)|([+-]\d\d)(?::?(\d\d))?)",
    re.IGNORECASE,
)


def _moment_of(value: Expr, stored_in: str | None = None) -> Moment | None:
    """The moment a filter's *value* names, if it names its offset."""
    if not isinstance(value, Literal) or not isinstance(value.value, str):
        return None
    match = _NAMED_OFFSET.fullmatch(value.value.strip())
    if match is None:
        return None
    day, minute, second, fraction, utc, hours, minutes = match.groups()
    clock = f"{day} {minute}{second or ':00'}"
    offset = "+00:00" if utc else f"{hours}:{minutes or '00'}"
    try:
        datetime.fromisoformat(f"{clock}{offset}")
    except ValueError:
        return None  # no such day, time or offset: the engine's to refuse
    return Moment(
        clock=f"{clock}.{fraction}" if fraction else clock, offset=offset, stored_in=stored_in
    )


@dataclass(frozen=True)
class ShownIn:
    """What a query reads that is a clock time in *zone* already: its columns of one
    of these *types*, and those so *named*."""

    zone: str
    types: frozenset[str]
    names: frozenset[str]


_shown_in: ContextVar[Callable[[], ShownIn | None] | None] = ContextVar("shown_in", default=None)


@contextmanager
def clock_times_shown(shown: Callable[[], ShownIn | None]) -> Iterator[None]:
    """Compare a value that names an offset with what is *shown* in a zone, by its
    clock time there, while the block runs.

    A federation's legs return timestamps read in its zone, and nothing in the
    combine step's columns says so. Asked for only where a value names an offset:
    it may look up the zone of a data source.
    """
    token = _shown_in.set(shown)
    try:
        yield
    finally:
        _shown_in.reset(token)


def _zone_shown(col: Expr) -> str | None:
    """The zone the clock times of *col* are in, where the query reads them so."""
    asked = _shown_in.get()
    shown = asked() if asked is not None else None
    if shown is None:
        return None
    found: list[ColumnRef] = []

    def collect(node: Expr) -> Expr | None:
        if isinstance(node, ColumnRef):
            found.append(node)
        return None

    map_nodes(col, collect)
    read = any(ref.abstract_type in shown.types or ref.name in shown.names for ref in found)
    return shown.zone if read else None


def _offsets_read(
    predicate: Expr | None,
    col: Expr,
    *,
    temporal: bool,
    grouped: bool,
    shown_in: str | None = None,
    dates: bool = False,
    utc: Expr | None = None,
) -> Expr | None:
    """*predicate* on *col*, with each value that names an offset read as its moment.

    The column itself is compared with the moment, as it is stored. A period, a
    computed column, or what a ``having`` filter compares, *grouped*, is a clock
    time in the zone it is read in, and compared with the moment's there:
    ``2024-03-31T22:00:00Z`` finds midnight in Berlin.

    Of a *temporal* subject: a value of any other column is the text it is. One
    that is *shown_in* a zone, a measure over such a column, is a clock time there.
    Its values are compared as they are where they are *dates*, which have no
    offset to drop. Of a clock time read from the *utc* time a query groups by,
    such a value is compared with that UTC time: it names one of the two times
    the clocks show twice.
    """
    zoned: list[InTimeZone] = []
    clocks: list[WallClock] = []

    def collect(node: Expr) -> Expr | None:
        if isinstance(node, InTimeZone):
            zoned.append(node)
        elif isinstance(node, WallClock):
            clocks.append(node)
        return None

    map_nodes(col, collect)
    if predicate is None or not _names_an_offset(predicate, col):
        return predicate
    shown_in = shown_in or _zone_shown(col)
    subject = col.expr if isinstance(col, WallClock) else col
    read: Callable[[Expr], Expr | None]
    if utc is not None:
        read = partial(_clock_of, zone="UTC", naive=False)
        subject = utc
    elif shown_in is not None:
        read = partial(_clock_of, zone=shown_in, naive=False)
        subject = col if dates else WallClock(expr=col, zone=shown_in)
    elif isinstance(subject, InTimeZone) and not grouped:
        read = partial(_moment_of, stored_in=subject.from_zone)
        subject = subject.expr
    elif zoned and (temporal or clocks):
        zone = zoned[0].zone
        naive = isinstance(col, Cast) and col.type_name == DataType.TIMESTAMP
        read = partial(_clock_of, zone=zone, naive=naive)
        # A time read in a zone may keep an offset of its own, which a clock time has not.
        subject = col if clocks or isinstance(col, Cast) else WallClock(expr=col, zone=zone)
    elif clocks:
        read, subject = _sessions_clock_of, col
    else:
        return predicate
    return map_nodes(predicate, lambda node: _compared_apart(node, col, subject, read))


def _names_an_offset(predicate: Expr, col: Expr) -> bool:
    """Whether a value of *predicate* names an offset, its subject *col* apart."""
    found: list[Expr] = []

    def collect(node: Expr) -> Expr | None:
        if node == col:
            return node
        if _moment_of(node) is not None:
            found.append(node)
        return None

    map_nodes(predicate, collect)
    return bool(found)


def _clock_of(value: Expr, *, zone: str, naive: bool) -> Expr | None:
    moment = _moment_of(value)
    return None if moment is None else MomentClock(moment=moment, zone=zone, naive=naive)


def _sessions_clock_of(value: Expr) -> Expr | None:
    return None if _moment_of(value) is None else WallClock(expr=value)


def _compared_apart(
    node: Expr, col: Expr, subject: Expr, read: Callable[[Expr], Expr | None]
) -> Expr | None:
    """A comparison of *col*, with *subject* and the value as *read* in its place
    where it names an offset. One that holds values of both kinds is two: an
    engine may give a list's values one type.
    """
    match node:
        case BinaryOp(left=left, right=value) if left == col:
            moment = read(value)
            return node if moment is None else replace(node, left=subject, right=moment)
        case Between(expr=expr, low=low, high=high) if expr == col:
            first, last = read(low), read(high)
            if first is None and last is None:
                return node
            if first is not None and last is not None:
                return replace(node, expr=subject, low=first, high=last)
            inside = BinaryOp(
                left=BinaryOp(left=subject if first else col, op=">=", right=first or low),
                op="AND",
                right=BinaryOp(left=subject if last else col, op="<=", right=last or high),
            )
            return UnaryOp(op="NOT", operand=inside) if node.negated else inside
        case InList(expr=expr, values=values) if expr == col:
            moments = [moment for value in values if (moment := read(value)) is not None]
            times = [value for value in values if read(value) is None]
            if not moments:
                return node
            compared = replace(node, expr=subject, values=moments)
            if not times:
                return compared
            return BinaryOp(
                left=replace(node, values=times), op="AND" if node.negated else "OR", right=compared
            )
    return None


class RelativeFilterParsed(TypedDict):
    unit: str
    count: int
    direction: str
    include_current: bool
    calendar: bool
    to_date: bool


def build_filter_expr(
    col: Expr,
    qf: QueryFilter,
    errors: list[SemanticError],
    *,
    date_bearing: bool = False,
    fiscal_start: int = 1,
    week_start: WeekStart = WeekStart.MONDAY,
    grouped: bool = False,
    shown_in: str | None = None,
    dates: bool = False,
    utc: Expr | None = None,
    apart: bool = False,
    temporal: bool = False,
    numeric: bool = False,
) -> Expr | None:
    """Build a filter expression from operator and value.

    On a *date_bearing* field a period literal (``'2025-Q1'``, ``'FY2027'``) is
    read as its bounds (``period_literals``), a fiscal one from *fiscal_start*,
    the month the model's fiscal year starts in. *grouped* where the filter
    compares what the rows are grouped by, as ``having`` does, *shown_in* the
    zone the clock times of a measure are in (:func:`measure_zone`), and *dates*
    where its values are dates. Where the model keeps the two times the clocks
    show twice apart, *utc* is the UTC time a ``having`` filter's subject, its
    clock time, is of (:class:`~orionbelt.ast.nodes.UtcPeriod`), and *apart*
    says so of a ``where`` filter's period. *temporal* where the field's values
    are dates or times, which a date-bearing field's and a date measure's are
    anyway: its text values are marked so (:attr:`Literal.temporal`). *numeric*
    where the field's values are numbers: a text value that spells one is that
    number (:func:`_value`).

    A filter on a timestamp column read in the query's zone, or on a period of
    one, compares the column as stored with the moments its values are there
    (:mod:`~orionbelt.compiler.filter_moments`), from *week_start* and
    *fiscal_start* for a period: so the engine can skip partitions. Not what
    the rows are grouped by, which no partition holds.
    """
    predicate = _build_filter_expr(
        col,
        qf,
        errors,
        date_bearing=date_bearing,
        fiscal_start=fiscal_start,
        temporal=temporal or date_bearing or dates,
        numeric=numeric,
    )
    return _values_read(
        predicate,
        col,
        temporal=date_bearing,
        grouped=grouped,
        shown_in=shown_in,
        dates=dates,
        week_start=week_start,
        fiscal_start=fiscal_start,
        utc=utc,
        apart=apart,
    )


def _values_read(
    predicate: Expr | None,
    col: Expr,
    *,
    temporal: bool,
    grouped: bool,
    week_start: WeekStart,
    fiscal_start: int,
    shown_in: str | None = None,
    dates: bool = False,
    utc: Expr | None = None,
    apart: bool = False,
) -> Expr | None:
    """*predicate* on *col*, compared as moments where the column is read in a
    zone and not grouped (:func:`as_moments`), the values that name an offset
    read as theirs elsewhere (:func:`_offsets_read`)."""
    if not grouped and shown_in is None:
        predicate = as_moments(
            predicate,
            col,
            offset_moment=_moment_of,
            week_start=week_start,
            fiscal_start=fiscal_start,
            apart=apart,
        )
    return _offsets_read(
        predicate,
        col,
        temporal=temporal,
        grouped=grouped,
        shown_in=shown_in,
        dates=dates,
        utc=utc,
    )


def _build_filter_expr(
    col: Expr,
    qf: QueryFilter,
    errors: list[SemanticError],
    *,
    date_bearing: bool,
    fiscal_start: int,
    temporal: bool = False,
    numeric: bool = False,
) -> Expr | None:
    op = qf.op
    val = qf.value
    if date_bearing and has_period_literal(val):
        return build_period_filter_expr(col, qf, errors, fiscal_start)

    match op:
        case FilterOperator.EQUALS | FilterOperator.EQ:
            return BinaryOp(left=col, op="=", right=_value(val, temporal, numeric))
        case FilterOperator.NOT_EQUALS | FilterOperator.NEQ:
            return BinaryOp(left=col, op="<>", right=_value(val, temporal, numeric))
        case FilterOperator.GT | FilterOperator.GREATER:
            return BinaryOp(left=col, op=">", right=_value(val, temporal, numeric))
        case FilterOperator.GTE | FilterOperator.GREATER_EQ:
            return BinaryOp(left=col, op=">=", right=_value(val, temporal, numeric))
        case FilterOperator.LT | FilterOperator.LESS:
            return BinaryOp(left=col, op="<", right=_value(val, temporal, numeric))
        case FilterOperator.LTE | FilterOperator.LESS_EQ:
            return BinaryOp(left=col, op="<=", right=_value(val, temporal, numeric))
        case FilterOperator.IN_LIST | FilterOperator.IN:
            vals: list[Expr] = (
                [_value(v, temporal, numeric) for v in val]
                if isinstance(val, list)
                else [_value(val, temporal, numeric)]
            )
            return InList(expr=col, values=vals)
        case FilterOperator.NOT_IN_LIST | FilterOperator.NOT_IN:
            not_vals: list[Expr] = (
                [_value(v, temporal, numeric) for v in val]
                if isinstance(val, list)
                else [_value(val, temporal, numeric)]
            )
            return InList(expr=col, values=not_vals, negated=True)
        case FilterOperator.SET | FilterOperator.IS_NOT_NULL:
            return IsNull(expr=col, negated=True)
        case FilterOperator.NOT_SET | FilterOperator.IS_NULL:
            return IsNull(expr=col, negated=False)
        case FilterOperator.CONTAINS | FilterOperator.NOT_CONTAINS:
            return LikeMatch(
                column=col,
                pattern=f"%{_escape_like(str(val))}%",
                negated=op == FilterOperator.NOT_CONTAINS,
            )
        case FilterOperator.STARTS_WITH:
            return LikeMatch(column=col, pattern=f"{_escape_like(str(val))}%")
        case FilterOperator.ENDS_WITH:
            return LikeMatch(column=col, pattern=f"%{_escape_like(str(val))}")
        case FilterOperator.ICONTAINS:
            return LikeMatch(
                column=col, pattern=f"%{_escape_like(str(val))}%", case_insensitive=True
            )
        case FilterOperator.ISTARTS_WITH:
            return LikeMatch(
                column=col, pattern=f"{_escape_like(str(val))}%", case_insensitive=True
            )
        case FilterOperator.IENDS_WITH:
            return LikeMatch(
                column=col, pattern=f"%{_escape_like(str(val))}", case_insensitive=True
            )
        case FilterOperator.LIKE | FilterOperator.NOT_LIKE:
            return LikeMatch(column=col, pattern=str(val), negated=op == FilterOperator.NOT_LIKE)
        case FilterOperator.ILIKE | FilterOperator.NOT_ILIKE:
            return LikeMatch(
                column=col,
                pattern=str(val),
                negated=op == FilterOperator.NOT_ILIKE,
                case_insensitive=True,
            )
        case FilterOperator.BETWEEN:
            if isinstance(val, list) and len(val) >= 2:
                return Between(
                    expr=col,
                    low=_value(val[0], temporal, numeric),
                    high=_value(val[1], temporal, numeric),
                )
            return BinaryOp(left=col, op="=", right=_value(val, temporal, numeric))
        case FilterOperator.NOT_BETWEEN:
            if isinstance(val, list) and len(val) >= 2:
                return Between(
                    expr=col,
                    low=_value(val[0], temporal, numeric),
                    high=_value(val[1], temporal, numeric),
                    negated=True,
                )
            return BinaryOp(left=col, op="<>", right=_value(val, temporal, numeric))
        case FilterOperator.REGEX | FilterOperator.NOT_REGEX:
            if not isinstance(val, str):
                errors.append(
                    SemanticError(
                        code="INVALID_FILTER_VALUE",
                        message=f"'{op}' requires a string pattern, got {type(val).__name__}",
                        path="filters",
                    )
                )
                return None
            if not val:
                # The engines disagree on an empty pattern: most match every
                # value, Oracle (which reads '' as NULL) none, MySQL raises and
                # Snowflake's REGEXP_INSTR finds nothing. So it is refused alike
                # on every engine.
                errors.append(
                    SemanticError(
                        code="INVALID_FILTER_VALUE",
                        message=(
                            f"'{op}' needs a pattern that is not empty: an empty "
                            "pattern is not supported"
                        ),
                        path="filters",
                    )
                )
                return None
            return RegexMatch(column=col, pattern=val, negated=(op == FilterOperator.NOT_REGEX))
        case FilterOperator.BLANK:
            # NULL OR TRIM(col) = ''
            return BinaryOp(
                left=IsNull(expr=col),
                op="OR",
                right=BinaryOp(
                    left=FunctionCall(name="TRIM", args=[col]),
                    op="=",
                    right=Literal.string(""),
                ),
            )
        case FilterOperator.NOT_BLANK:
            return BinaryOp(
                left=IsNull(expr=col, negated=True),
                op="AND",
                right=BinaryOp(
                    left=FunctionCall(name="TRIM", args=[col]),
                    op="<>",
                    right=Literal.string(""),
                ),
            )
        case FilterOperator.LENGTH_EQ | FilterOperator.LENGTH_GT | FilterOperator.LENGTH_LT:
            if not isinstance(val, int) or isinstance(val, bool):
                errors.append(
                    SemanticError(
                        code="INVALID_FILTER_VALUE",
                        message=f"'{op}' requires an integer length, got {type(val).__name__}",
                        path="filters",
                    )
                )
                return None
            cmp = {
                FilterOperator.LENGTH_EQ: "=",
                FilterOperator.LENGTH_GT: ">",
                FilterOperator.LENGTH_LT: "<",
            }[op]
            return BinaryOp(
                left=FunctionCall(name="LENGTH", args=[col]),
                op=cmp,
                right=Literal.number(val),
            )
        case FilterOperator.RELATIVE:
            relative = parse_relative_filter(val, errors, field=qf.field)
            if relative is None:
                return None
            return RelativeDateRange(
                column=col,
                unit=relative["unit"],
                count=relative["count"],
                direction=relative["direction"],
                include_current=relative["include_current"],
                calendar=relative["calendar"],
                to_date=relative["to_date"],
            )
        case FilterOperator.EXISTS | FilterOperator.NONEXISTS:
            # exists/nonexists need model + subject_object + qualify_table to
            # build the correlated subquery — call build_exists_filter_expr()
            # directly instead. This branch only fires when a caller routes
            # an exists filter through build_filter_expr() by mistake.
            errors.append(
                SemanticError(
                    code="INVALID_FILTER_OPERATOR",
                    message=(
                        f"'{op}' must be dispatched via build_exists_filter_expr "
                        "with the model and subject object — not build_filter_expr."
                    ),
                    path="filters",
                )
            )
            return None
        case _:
            errors.append(
                SemanticError(
                    code="INVALID_FILTER_OPERATOR",
                    message=f"Unsupported filter operator '{op}'",
                    path="filters",
                )
            )
            return None


def parse_relative_filter(
    value: object, errors: list[SemanticError], field: str
) -> RelativeFilterParsed | None:
    """Parse and validate a relative date filter value."""
    if not isinstance(value, dict):
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=(
                    f"Relative filter for '{field}' must be an object "
                    "with keys {unit, count, direction?, include_current?, calendar?, toDate?}"
                ),
                path="filters",
            )
        )
        return None

    unit = value.get("unit")
    count = value.get("count")
    direction = value.get("direction", "past")
    include_current = value.get("include_current", value.get("includeCurrent", True))
    calendar = value.get("calendar", False)
    to_date = value.get("toDate", value.get("to_date", False))

    if not isinstance(unit, str):
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' requires string 'unit'",
                path="filters",
            )
        )
        return None
    unit = unit.lower()
    if unit not in {"day", "week", "month", "quarter", "year", "fiscal_quarter", "fiscal_year"}:
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' has unsupported unit '{unit}'",
                path="filters",
            )
        )
        return None
    if not isinstance(count, int) or count <= 0:
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' requires positive integer 'count'",
                path="filters",
            )
        )
        return None
    if direction not in {"past", "future"}:
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' has invalid direction '{direction}'",
                path="filters",
            )
        )
        return None
    if not isinstance(include_current, bool):
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' has non-boolean include_current",
                path="filters",
            )
        )
        return None

    if not isinstance(calendar, bool) or not isinstance(to_date, bool):
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=f"Relative filter for '{field}' has non-boolean calendar or toDate",
                path="filters",
            )
        )
        return None
    # To date is the current calendar period cut at today: without the
    # calendar there is no period start, and without the current period, or
    # looking ahead, there is no today inside it to cut at.
    if to_date and not (calendar and include_current and direction == "past"):
        errors.append(
            SemanticError(
                code="INVALID_RELATIVE_FILTER",
                message=(
                    f"Relative filter for '{field}': toDate needs calendar: true, "
                    "include_current: true and direction: past"
                ),
                path="filters",
            )
        )
        return None

    return {
        "unit": unit,
        "count": count,
        "direction": direction,
        "include_current": include_current,
        "calendar": calendar,
        "to_date": to_date,
    }


# ---------------------------------------------------------------------------
# Measure-level filter compilation (MeasureFilter → CASE WHEN condition)
# ---------------------------------------------------------------------------


def _extract_filter_value(fv: FilterValue) -> str | int | float | Decimal | bool | None:
    """Pick the concrete value from a typed FilterValue."""
    if fv.is_null:
        return None
    match fv.data_type:
        case DataType.STRING | DataType.JSON:
            return fv.value_string
        case DataType.INT:
            return fv.value_int
        case DataType.FLOAT:
            return fv.value_float
        case DataType.DECIMAL:
            return fv.decimal_value
        case DataType.DATE | DataType.TIMESTAMP:
            return fv.value_date
        case DataType.BOOLEAN:
            return fv.value_boolean
    return fv.value_string  # fallback


def _value(
    value: str | int | float | Decimal | bool | None, temporal: bool, numeric: bool = False
) -> Literal:
    """*value* as a literal, text marked as compared with a date or a time where
    *temporal* (:attr:`~orionbelt.ast.nodes.Literal.temporal`).

    Where *numeric*, text that spells a number is that number
    (:func:`_number_of`), as the value written as a number is. BigQuery compares
    no number with text ('No matching signature for operator < for argument
    types: FLOAT64, STRING'); every other engine read the text as the number.
    Other text is left as it is.
    """
    if numeric and isinstance(value, str):
        number = _number_of(value)
        if number is not None:
            return Literal(value=number)
    return Literal(value=value, temporal=temporal and isinstance(value, str))


#: A number in plain notation, of at most the 1000 digits a dialect writes as a
#: literal: an integer, or a decimal with a point.
_PLAIN_NUMBER = re.compile(r"[+-]?(?:\d{1,500}(?:\.\d{0,500})?|\.\d{1,500})")


def _number_of(text: str) -> int | Decimal | None:
    """The number *text* spells in plain notation, ``None`` where it spells none:
    an integer as one, a decimal exactly (``'0.1'`` is not the double nearest it)."""
    spelled = text.strip()
    if _PLAIN_NUMBER.fullmatch(spelled) is None:
        return None
    return Decimal(spelled) if "." in spelled else int(spelled)


def column_holds_numbers(model: SemanticModel, obj_name: str, col_name: str) -> bool:
    """Whether the column *obj_name*.*col_name* holds numbers: its
    ``abstractType`` is ``int``, ``float`` or ``decimal``."""
    obj = model.data_objects.get(obj_name)
    column = obj.columns.get(col_name) if obj else None
    return column is not None and column.abstract_type in NUMBER_TYPES


def dimension_holds_numbers(model: SemanticModel, dim: Dimension) -> bool:
    """Whether a filter on *dim* compares numbers: one without a grain, over a
    column of numbers. Not its ``resultType``, which defaults to ``string``."""
    return dim.time_grain is None and column_holds_numbers(model, dim.view, dim.column)


def _build_single_measure_filter(
    mf: MeasureFilter,
    model: SemanticModel,
    errors: list[SemanticError],
) -> Expr | None:
    """Convert a single MeasureFilter leaf to an AST condition expression."""
    if not mf.column or not mf.column.view or not mf.column.column:
        errors.append(
            SemanticError(
                code="INVALID_MEASURE_FILTER",
                message="Measure filter must specify column.dataObject and column.column",
                path="measures",
            )
        )
        return None

    obj = model.data_objects.get(mf.column.view)
    if not obj:
        errors.append(
            SemanticError(
                code="UNKNOWN_FILTER_DATA_OBJECT",
                message=f"Measure filter references unknown data object '{mf.column.view}'",
                path="measures",
            )
        )
        return None

    obj_col = obj.columns.get(mf.column.column)
    if not obj_col:
        errors.append(
            SemanticError(
                code="UNKNOWN_FILTER_COLUMN",
                message=(
                    f"Measure filter references unknown column "
                    f"'{mf.column.column}' in '{mf.column.view}'"
                ),
                path="measures",
            )
        )
        return None

    # Route through ``make_filter_column_expr`` so a measure-level filter on a
    # computed (``expression:``) column inlines the template body.
    # Without this, a filter like ``WHERE "Has Financial Row" = false``
    # where ``Has Financial Row`` is computed compiled to ``(1 = FALSE)``
    # (operator-does-not-exist at the DB).
    from orionbelt.compiler.resolution import make_filter_column_expr

    col: Expr = make_filter_column_expr(model, mf.column.view, mf.column.column)

    if any(fv.is_inexact_decimal for fv in mf.values):
        errors.append(
            SemanticError(
                code="INEXACT_DECIMAL_VALUE",
                message=(
                    f"Measure filter on '{mf.column.view}.{mf.column.column}' has a decimal "
                    f"value that is not an exact number"
                ),
                path="measures",
            )
        )
        return None

    temporal = column_is_date_bearing(model, mf.column.view, mf.column.column)
    return _values_read(
        _measure_filter_predicate(mf, col, errors, temporal=temporal),
        col,
        temporal=temporal,
        grouped=False,
        week_start=model.week_start,
        fiscal_start=model.fiscal_start_month,
    )


def _measure_filter_predicate(
    mf: MeasureFilter, col: Expr, errors: list[SemanticError], *, temporal: bool = False
) -> Expr | None:
    """The comparison of *col* that a measure filter's operator and values ask for."""
    op_str = mf.operator.lower()
    values = [_extract_filter_value(fv) for fv in mf.values]

    match op_str:
        case "equals":
            return BinaryOp(left=col, op="=", right=_value(values[0] if values else None, temporal))
        case "notequals":
            return BinaryOp(
                left=col, op="<>", right=_value(values[0] if values else None, temporal)
            )
        case "gt":
            return BinaryOp(left=col, op=">", right=_value(values[0] if values else None, temporal))
        case "gte":
            return BinaryOp(
                left=col, op=">=", right=_value(values[0] if values else None, temporal)
            )
        case "lt":
            return BinaryOp(left=col, op="<", right=_value(values[0] if values else None, temporal))
        case "lte":
            return BinaryOp(
                left=col, op="<=", right=_value(values[0] if values else None, temporal)
            )
        case "inlist":
            return InList(expr=col, values=[_value(v, temporal) for v in values])
        case "notinlist":
            return InList(expr=col, values=[_value(v, temporal) for v in values], negated=True)
        case "set":
            return IsNull(expr=col, negated=True)
        case "notset":
            return IsNull(expr=col, negated=False)
        case "contains" | "notcontains":
            v = values[0] if values else ""
            return LikeMatch(
                column=col,
                pattern=f"%{_escape_like(str(v))}%",
                negated=op_str == "notcontains",
            )
        case "starts_with":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=f"{_escape_like(str(v))}%")
        case "ends_with":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=f"%{_escape_like(str(v))}")
        case "icontains":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=f"%{_escape_like(str(v))}%", case_insensitive=True)
        case "istarts_with":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=f"{_escape_like(str(v))}%", case_insensitive=True)
        case "iends_with":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=f"%{_escape_like(str(v))}", case_insensitive=True)
        case "like" | "notlike":
            v = values[0] if values else ""
            return LikeMatch(column=col, pattern=str(v), negated=op_str == "notlike")
        case "ilike" | "notilike":
            v = values[0] if values else ""
            return LikeMatch(
                column=col,
                pattern=str(v),
                negated=op_str == "notilike",
                case_insensitive=True,
            )
        case "between":
            if len(values) >= 2:
                return Between(
                    expr=col,
                    low=_value(values[0], temporal),
                    high=_value(values[1], temporal),
                )
            return BinaryOp(left=col, op="=", right=_value(values[0] if values else None, temporal))
        case "notbetween":
            if len(values) >= 2:
                return Between(
                    expr=col,
                    low=_value(values[0], temporal),
                    high=_value(values[1], temporal),
                    negated=True,
                )
            return BinaryOp(
                left=col, op="<>", right=_value(values[0] if values else None, temporal)
            )
        case _:
            errors.append(
                SemanticError(
                    code="INVALID_MEASURE_FILTER_OPERATOR",
                    message=f"Unsupported measure filter operator '{mf.operator}'",
                    path="measures",
                    hint=f"Use one of: {', '.join(MEASURE_FILTER_OPERATORS)}.",
                )
            )
            return None


def _build_measure_filter_item(
    item: MeasureFilterItem,
    model: SemanticModel,
    errors: list[SemanticError],
) -> Expr | None:
    """Recursively build an AST condition from a MeasureFilter or MeasureFilterGroup."""
    if isinstance(item, MeasureFilter):
        return _build_single_measure_filter(item, model, errors)

    # MeasureFilterGroup — recurse children, combine with logic
    child_exprs: list[Expr] = []
    for child in item.filters:
        expr = _build_measure_filter_item(child, model, errors)
        if expr is not None:
            child_exprs.append(expr)

    if not child_exprs:
        return None

    op = "AND" if item.logic == FilterLogic.AND else "OR"
    combined: Expr = child_exprs[0]
    for expr in child_exprs[1:]:
        combined = BinaryOp(left=combined, op=op, right=expr)

    if item.negated:
        combined = UnaryOp(op="NOT", operand=combined)

    return combined


def build_measure_filter_condition(
    filters: list[MeasureFilterItem],
    model: SemanticModel,
    errors: list[SemanticError],
) -> Expr | None:
    """Build a combined AST condition from a measure's filter list.

    Top-level filters are combined with AND. Returns ``None`` if no valid
    conditions could be built.
    """
    parts: list[Expr] = []
    for item in filters:
        expr = _build_measure_filter_item(item, model, errors)
        if expr is not None:
            parts.append(expr)

    if not parts:
        return None

    combined: Expr = parts[0]
    for expr in parts[1:]:
        combined = BinaryOp(left=combined, op="AND", right=expr)
    return combined


def collect_measure_filter_objects(item: MeasureFilterItem, objects: set[str]) -> None:
    """Recursively collect data object names referenced by measure filters."""
    if isinstance(item, MeasureFilter):
        if item.column and item.column.view:
            objects.add(item.column.view)
    elif isinstance(item, MeasureFilterGroup):
        for child in item.filters:
            collect_measure_filter_objects(child, objects)


def measure_row_objects(measure: Measure) -> set[str]:
    """The data objects whose rows *measure* aggregates: those its value
    reads, or, for a value that reads no column (``expression: "1"``, a count
    of the rows its own filter keeps), those its filters read."""
    objects = set(measure.source_objects)
    if not objects:
        for item in measure.filters:
            collect_measure_filter_objects(item, objects)
    return objects


# ---------------------------------------------------------------------------
# exists / nonexists — correlated subquery filter
# ---------------------------------------------------------------------------


def _nested_subquery_error(name: str, obj: DataObject) -> SemanticError:
    """A correlated subquery cannot reach a nested data object.

    There is no table for its FROM clause and no key for its correlation
    predicate: the rows exist only inside their parent's, which is exactly what
    makes the ordinary join to it work without either. Returned as a structured
    error because ``qualify_table`` would otherwise raise
    ``UnrenderableDataObjectError`` from inside the builder, which routers hand
    back as a 500 rather than the 422 every other subquery mistake gets.
    """
    source = obj.nested_in
    where = (
        f"unnesting '{source.data_object}.{source.column}'" if source else "unnesting its parent"
    )
    return SemanticError(
        code="NESTED_OBJECT_IN_SUBQUERY",
        message=(
            f"EXISTS cannot select from '{name}': it takes its rows by {where}, so it has "
            f"no table of its own and no key to correlate on."
        ),
        path="filters",
        hint=(
            "Filter on the nested object's columns directly - the query joins it through "
            "its parent - or read it through a flattening view by declaring 'code' "
            "alongside 'nestedIn'."
        ),
    )


#: Alias prefix of the subject's own row, re-read inside an ``EXISTS`` body to
#: unnest its array (see ``build_exists_filter_expr``).
_SELF_ALIAS = "__ob_self_"


def _realiased(expr: Expr, alias: str) -> Expr:
    """*expr* reading its table's columns under *alias* instead."""
    return map_column_refs(
        expr, lambda ref: replace(ref, table=alias) if ref.table is not None else ref
    )


def _body_hop(
    step: JoinStep,
    joined_object: str,
    model: SemanticModel,
    graph: JoinGraph,
    qualify_table: Callable[[DataObject], str],
    parent_alias: str | None = None,
) -> Join | Unnest | None:
    """The clause that brings *joined_object* into an ``EXISTS`` body.

    A table is an INNER JOIN. A nested object is an unnest of its parent's
    array column - the parent is in the body already, since the step walks
    from it - and an inner one: an element that is not there is no row to
    find. ``None`` for a hop out of a nested object back to its parent,
    which has no key to join on.
    """
    obj = model.data_objects.get(joined_object)
    if obj is None:
        return None
    if obj.is_nested:
        if not step.nested or joined_object != step.to_object:
            return None
        from orionbelt.compiler.nested import build_unnest

        unnest = build_unnest(step, obj)
        return replace(unnest, parent_alias=parent_alias or step.from_object, outer=False)
    return Join(
        join_type=JoinType.INNER,
        source=qualify_table(obj),
        alias=joined_object,
        on=graph.build_join_condition(step),
    )


def _subquery_filter_dimension(
    field: str, model: SemanticModel, target_object: str
) -> Dimension | None:
    """The dimension a subquery filter's *field* resolves through, if any.

    The same precedence as :func:`_resolve_subquery_filter_field`: a column of
    the target shadows a dimension of the same name. A dimension found here is
    filtered as ``where`` filters it, so a grained one compares its period.
    """
    target_obj = model.data_objects.get(target_object)
    if target_obj is not None and field in target_obj.columns:
        return None
    dim = model.dimensions.get(field)
    dim_obj = model.data_objects.get(dim.view) if dim is not None else None
    if dim is None or dim_obj is None or dim.column not in dim_obj.columns:
        return None
    return dim


def _resolve_subquery_filter_field(
    field: str,
    model: SemanticModel,
    target_object: str,
    errors: list[SemanticError],
) -> tuple[str, str] | None:
    """Resolve a subquery filter's ``field`` to a ``(data object, column)`` pair.

    Accepts, in precedence order, a column of the subquery's own data object,
    a dimension name, or a qualified ``DataObject.Column`` — the same
    vocabulary the outer ``where`` understands, minus measure names: a
    correlated subquery filters rows, not aggregates.

    Column-of-the-target wins over a same-named dimension so a model that
    grew a dimension shadowing a column keeps compiling to the same SQL.
    """
    target_obj = model.data_objects.get(target_object)
    if target_obj is not None and field in target_obj.columns:
        return target_object, field

    dim = model.dimensions.get(field)
    if dim is not None and dim.view:
        dim_obj = model.data_objects.get(dim.view)
        if dim_obj is not None and dim.column in dim_obj.columns:
            return dim.view, dim.column

    if "." in field:
        obj_name, _, col_name = field.partition(".")
        obj_name, col_name = obj_name.strip(), col_name.strip()
        obj = model.data_objects.get(obj_name)
        if obj is not None and col_name in obj.columns:
            return obj_name, col_name

    errors.append(
        SemanticError(
            code="UNKNOWN_SUBQUERY_FILTER_COLUMN",
            message=(
                f"Subquery filter references unknown column '{field}' on "
                f"'{target_object}' — use a column of that data object, a "
                f"dimension name, or a qualified 'DataObject.Column'"
            ),
            path="filters",
        )
    )
    return None


def subquery_filter_reads(
    sub: Subquery, model: SemanticModel, scope: set[str]
) -> tuple[set[str], dict[str, dict[str, list[str]]]]:
    """What an ``EXISTS`` body already reading *scope* joins for its own
    filters: each field's object, and what a computed column reads (of an
    inner ``EXISTS`` the object its field is on alone, which it correlates
    to). And the roles they are read in: object → ``via`` → the fields, the
    ``via`` joined too. An object of *scope* is read as the body reads it."""
    reads: set[str] = set()
    roles: dict[str, dict[str, list[str]]] = {}
    for item in sub.filter:
        ref = _resolve_subquery_filter_field(item.field, model, sub.data_object, [])
        if ref is None:
            continue
        reads.add(ref[0])
        if item.op not in (FilterOperator.EXISTS, FilterOperator.NONEXISTS):
            reads |= model.column_reference_objects(*ref)
        dim = _subquery_filter_dimension(item.field, model, sub.data_object)
        if dim is not None and dim.via and dim.view not in scope:
            reads.add(dim.via)
            roles.setdefault(dim.view, {}).setdefault(dim.via, []).append(item.field)
    return reads, roles


def subquery_ways(
    sub: Subquery,
    roles: dict[str, dict[str, list[str]]],
    use_path_names: list[UsePathName] | None,
) -> dict[str, Waypoint]:
    """How an ``EXISTS`` body enters each object: in its filters' *roles*, else
    by the paths the query names, unless the subquery names its own."""
    from orionbelt.compiler.graph import path_waypoints

    ways = path_waypoints(use_path_names if sub.path_name is None else None)
    return {**ways, **{obj: min(vias) for obj, vias in roles.items()}}


def enforced_filter_reads(model: SemanticModel, subject_object: str | None) -> set[str]:
    """The objects an ``EXISTS`` body joins for the enforced static filters,
    but for those on its subject, whose rows the outer query has filtered."""
    reads: set[str] = set()
    for mf in model.filters:
        needed = {mf.data_object} | model.column_reference_objects(mf.data_object, mf.column)
        if mf.enforce == FilterEnforcement.ALWAYS and not needed <= {subject_object}:
            reads |= needed
    return reads


def _join_reads_into_subquery(
    reads: set[str],
    ways: dict[str, Waypoint],
    errors: list[SemanticError],
    *,
    graph: JoinGraph,
    model: SemanticModel,
    subject_object: str,
    scope: set[str],
    joins: list[Join | Unnest],
    qualify_table: Callable[[DataObject], str],
) -> set[str]:
    """Join *reads* into the ``EXISTS`` body, all in one plan, each entered as
    *ways* say. Two routes as near are refused, as in the outer query.

    Joined one filter at a time, the same filters in another order read an
    object by another route. What this plan cannot join is left to
    :func:`_join_filter_object_into_subquery`, which refuses it by its filter.
    Returns the reads whose nearest way passes the correlation subject, which
    the body cannot join: the caller refuses their filters, as another way in,
    which that function would find from what was joined first, reads them in
    another role. The subject itself is refused there, in its own words.
    """
    from orionbelt.compiler.filter_resolution import ambiguous_filter_object

    ties: dict[str, list[list[str]]] = {}
    steps = graph.find_join_path(
        set(scope), reads | scope, via_constraints=ways or None, ambiguous=ties
    )
    errors += [
        ambiguous_filter_object([name], name, routes, "filters")
        for name, routes in sorted(ties.items())
    ]
    # The body joins an object by the first step reaching it.
    origin: dict[str, str] = {}
    for step in steps:
        origin.setdefault(step.reached, step.to_object if step.reversed else step.from_object)
    _refuse_roles_not_followed(origin, ways, errors)
    behind = {
        name
        for name in origin
        if name == subject_object or subject_object in _way_into(origin, name)
    }
    for step in steps:
        obj = step.reached
        if obj in scope or obj in behind or obj not in model.data_objects:
            continue
        hop = _body_hop(step, obj, model, graph, qualify_table)
        if hop is None:
            break
        joins.append(hop)
        scope.add(obj)
    return reads & behind - {subject_object}


def _way_into(origin: dict[str, str], name: str) -> list[str]:
    """The objects the plan passes on its way into *name*, nearest first,
    each step's origin as *origin* records it."""
    way: list[str] = []
    here = name
    while here in origin and origin[here] not in way and origin[here] != name:
        here = origin[here]
        way.append(here)
    return way


def _refuse_roles_not_followed(
    origin: dict[str, str], ways: dict[str, Waypoint], errors: list[SemanticError]
) -> None:
    """Refuse a role the ``EXISTS`` plan could not follow, as the outer query
    does: its ``via`` is not on the way into its object (``D2 by D1``, where
    ``D1`` hangs off ``D2``), so the body entered the object another way."""
    from orionbelt.compiler.graph import Named

    for name, way in sorted(ways.items()):
        if not isinstance(way, str) or isinstance(way, Named) or name not in origin:
            continue
        if way in _way_into(origin, name):
            continue
        error = SemanticError(
            code="UNREACHABLE_REQUIRED_OBJECT",
            message=(
                f"A subquery filter reads '{name}' through '{way}', which the subquery "
                f"reaches only through '{name}' itself, so it cannot enter '{name}' from there."
            ),
            path="filters",
            hint=f"Filter '{name}' in a role the subquery's data object reaches on its own.",
        )
        if error not in errors:
            errors.append(error)


def _join_filter_object_into_subquery(
    ref_object: str,
    field: str,
    *,
    graph: JoinGraph,
    model: SemanticModel,
    subject_object: str,
    target_object: str,
    scope: set[str],
    joins: list[Join | Unnest],
    qualify_table: Callable[[DataObject], str],
    errors: list[SemanticError],
    read_through_expression: bool = False,
) -> bool:
    """Make *ref_object* addressable inside the ``EXISTS`` body.

    Objects already in *scope* — the subquery's own target and the hops the
    correlation path walked through — need nothing. Anything else is reached
    with the same walker the outer query uses (forward along many-to-one,
    either way along the row-preserving cardinalities), and the resulting
    INNER JOINs are appended to *joins* (and *scope*) in place.

    *read_through_expression* says *ref_object* is not where the field lives but
    something its computed column reads, which only changes how the failures are
    worded — the object has to be joined either way.

    Returns ``False`` (with a :class:`SemanticError` appended) when the object
    cannot be reached, or when reaching it would re-enter the correlation
    subject: an inner ``FROM``/``JOIN`` alias shadows the outer one, which
    would silently rebind the correlation predicate to the subquery's own rows.
    """
    if ref_object in scope:
        return True

    reaches = (
        f"reads '{ref_object}' through a computed column"
        if read_through_expression
        else f"is on '{ref_object}'"
    )

    if ref_object == subject_object:
        resolves = (
            f"reads '{ref_object}' through a computed column"
            if read_through_expression
            else f"resolves to '{ref_object}'"
        )
        errors.append(
            SemanticError(
                code="SUBQUERY_FILTER_OBJECT_NOT_JOINABLE",
                message=(
                    f"Subquery filter field '{field}' {resolves}, the subject "
                    f"of the correlation — filter it in the outer 'where' instead"
                ),
                path="filters",
            )
        )
        return False

    # Ask the walker itself rather than a separate reachability test: it is
    # what decides which hops are legal, so a second rule would only diverge.
    steps = graph.find_join_path(set(scope), {ref_object})
    if not steps:
        errors.append(
            SemanticError(
                code="UNREACHABLE_SUBQUERY_FILTER_OBJECT",
                message=(
                    f"Subquery filter field '{field}' {reaches}, which is not "
                    f"reachable from '{target_object}' — declare a 'joins:' block"
                ),
                path="filters",
            )
        )
        return False

    # ``JoinStep`` keeps from/to in the declared join direction, so the object
    # a step actually brings into the body is the far end of its *traversal*.
    joined_objects = [step.from_object if step.reversed else step.to_object for step in steps]

    if subject_object in joined_objects:
        errors.append(
            SemanticError(
                code="SUBQUERY_FILTER_OBJECT_NOT_JOINABLE",
                message=(
                    f"Subquery filter field '{field}' {reaches}, reachable only "
                    f"through '{subject_object}' — the subject of the "
                    f"correlation cannot be joined inside the subquery"
                ),
                path="filters",
            )
        )
        return False

    hops: list[Join | Unnest] = []
    for step, joined_object in zip(steps, joined_objects, strict=True):
        if joined_object in scope or joined_object not in model.data_objects:
            continue
        # A nested object, or one behind it, is unnested from its parent.
        hop = _body_hop(step, joined_object, model, graph, qualify_table)
        if hop is None:
            errors.append(_nested_subquery_error(joined_object, model.data_objects[joined_object]))
            return False
        hops.append(hop)
        scope.add(joined_object)
    joins.extend(hops)
    return True


def _enforced_filters_in_subquery(
    model: SemanticModel,
    *,
    subject_object: str,
    target_object: str,
    graph: JoinGraph,
    scope: set[str],
    joins: list[Join | Unnest],
    qualify_table: Callable[[DataObject], str],
    errors: list[SemanticError],
    ways: dict[str, Waypoint],
) -> list[Expr]:
    """The ``enforce: always`` static filters an ``EXISTS`` body must apply.

    The body is a scan of its own: its rows decide the predicate's outcome, so a
    row the filter excludes would still answer "is there one". Each enforced
    filter is joined into the body and applied there. One on the correlation
    subject needs nothing - the body's rows belong to an outer row the outer
    query has already filtered - and one the body cannot reach refuses the
    query (``STATIC_FILTER_UNREACHABLE``).
    """
    behind = _join_reads_into_subquery(
        enforced_filter_reads(model, subject_object),
        ways,
        errors,
        graph=graph,
        model=model,
        subject_object=subject_object,
        scope=scope,
        joins=joins,
        qualify_table=qualify_table,
    )
    predicates: list[Expr] = []
    for mf in model.filters:
        if mf.enforce != FilterEnforcement.ALWAYS:
            continue
        needed = [
            mf.data_object,
            *sorted(model.column_reference_objects(mf.data_object, mf.column)),
        ]
        if set(needed) <= {subject_object}:
            continue
        label = f"static filter on '{mf.data_object}.{mf.column}'"
        if reached := sorted(set(needed) & behind):
            errors.append(
                static_filter_unreachable_error(
                    label,
                    reached[0],
                    f"the subquery, other than through '{subject_object}', the subject of "
                    f"its correlation,",
                )
            )
            continue
        unreachable: list[SemanticError] = []
        if not all(
            _join_filter_object_into_subquery(
                obj,
                f"{mf.data_object}.{mf.column}",
                graph=graph,
                model=model,
                subject_object=subject_object,
                target_object=target_object,
                scope=scope,
                joins=joins,
                qualify_table=qualify_table,
                errors=unreachable,
            )
            for obj in needed
        ):
            errors.append(
                static_filter_unreachable_error(
                    f"static filter on '{mf.data_object}.{mf.column}'",
                    mf.data_object,
                    f"the subquery on '{target_object}'",
                )
            )
            continue
        predicate = static_filter_predicate(model, mf, errors)
        if predicate is not None:
            predicates.append(predicate)
    return predicates


def build_exists_filter_expr(
    qf: QueryFilter,
    model: SemanticModel,
    subject_object: str,
    qualify_table: Callable[[DataObject], str],
    errors: list[SemanticError],
    touched_objects: set[str] | None = None,
    *,
    use_path_names: list[UsePathName] | None = None,
    route: list[JoinStep] | None = None,
) -> Expr | None:
    """Compile an ``exists`` / ``nonexists`` filter into an ``Exists`` AST node.

    *use_path_names* are the query's secondary-path choices, so a correlation
    the planner builds itself follows the same relationship the query's rows
    do; a ``subquery.pathName`` takes precedence. *route*, oriented from
    ``subject_object`` to the subquery's object as
    :meth:`~orionbelt.compiler.graph.JoinGraph.find_join_path_undirected`
    orients it, is the path to correlate by: the query's own, where the
    planner must match the rows its joins read.

    The join path from ``subject_object`` to ``qf.subquery.dataObject`` is
    resolved by walking the model's existing ``joins:`` — the same machinery
    the query planner uses.  Single-hop is the common case; multi-hop paths
    are supported and emit INNER JOINs inside the subquery.

    Subquery filters resolve against the target's join graph, not only its own
    columns, so a semi-join can be windowed by a dimension one or more hops
    away; the joins that makes necessary are emitted inside the ``EXISTS``
    body.

    Every data object the body reads is added to *touched_objects* when given,
    so the caller can key the freshness cache on tables that never appear in
    the outer FROM/JOIN chain.

    Returns ``None`` and appends ``SemanticError``s on validation failure.
    """
    # Local import: resolution imports filters at module load.
    from orionbelt.compiler.graph import JoinGraph
    from orionbelt.compiler.resolution import (
        make_column_expr,
        make_filter_column_expr,
        make_filter_subject_expr,
    )

    sub = qf.subquery
    if sub is None:
        # Pydantic model_validator normally catches this; defensive guard.
        errors.append(
            SemanticError(
                code="INVALID_FILTER_OPERATOR",
                message=f"'{qf.op}' requires a 'subquery' object",
                path="filters",
            )
        )
        return None

    target_obj = model.data_objects.get(sub.data_object)
    if target_obj is None:
        errors.append(
            SemanticError(
                code="UNKNOWN_SUBQUERY_DATA_OBJECT",
                message=(f"Subquery references unknown data object '{sub.data_object}'"),
                path="filters",
            )
        )
        return None

    subject_obj = model.data_objects.get(subject_object)
    if subject_obj is None:
        errors.append(
            SemanticError(
                code="UNKNOWN_FILTER_DATA_OBJECT",
                message=(f"Subquery subject references unknown data object '{subject_object}'"),
                path="filters",
            )
        )
        return None

    # If pathName is given, locate the secondary join. EXISTS is direction-
    # agnostic, so the join may be declared on either the subject or the
    # target side. ``UsePathName`` overrides are keyed by the side that
    # *declares* the join (matching JoinGraph's edge construction).
    overrides: list[UsePathName] | None = None
    if sub.path_name is not None:
        declaring_obj: str | None = None
        other_obj: str | None = None
        for j in subject_obj.joins:
            if j.join_to == sub.data_object and j.secondary and j.path_name == sub.path_name:
                declaring_obj, other_obj = subject_object, sub.data_object
                break
        if declaring_obj is None:
            for j in target_obj.joins:
                if j.join_to == subject_object and j.secondary and j.path_name == sub.path_name:
                    declaring_obj, other_obj = sub.data_object, subject_object
                    break
        if declaring_obj is None or other_obj is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_PATH_NAME",
                    message=(
                        f"No secondary join with pathName '{sub.path_name}' "
                        f"between '{subject_object}' and '{sub.data_object}'"
                    ),
                    path="filters",
                )
            )
            return None
        overrides = [
            UsePathName(
                source=declaring_obj,
                target=other_obj,
                path_name=sub.path_name,
            )
        ]

    graph = JoinGraph.of(model, use_path_names=overrides or use_path_names)

    # EXISTS correlates without multiplying outer rows, so cardinality
    # direction is irrelevant — use the undirected walker.
    path = route or graph.find_join_path_undirected(subject_object, sub.data_object)
    if not path:
        errors.append(
            SemanticError(
                code="NO_JOIN_PATH_TO_SUBQUERY",
                message=(
                    f"No join path from '{subject_object}' to "
                    f"'{sub.data_object}' — declare a 'joins:' block."
                ),
                path="filters",
            )
        )
        return None

    # First step bridges outer scope -> subquery scope (correlation).
    # Remaining steps live entirely inside the subquery (INNER JOIN chain).
    first_step = path[0]
    joins: list[Join | Unnest] = []
    correlation: list[Expr]
    # Objects the body reads besides the path's own: a nested target's parent.
    body_objects: set[str] = set()
    first_target_obj = model.data_objects.get(first_step.to_object)
    if first_target_obj is None:
        return None  # graph would not yield it otherwise
    if first_step.nested and not first_target_obj.is_nested:
        # From a nested subject up to its parent: no key to correlate on.
        errors.append(_nested_subquery_error(subject_object, subject_obj))
        return None
    if first_step.nested:
        # The subject's own array: the body re-reads the subject's row, under
        # an alias of its own, and unnests it there. The row is matched on the
        # subject's key - an alias equal to the outer one would rebind the
        # correlation to the body's rows.
        keys = [name for name, column in subject_obj.columns.items() if column.primary_key]
        if not keys:
            errors.append(
                SemanticError(
                    code="NESTED_OBJECT_IN_SUBQUERY",
                    message=(
                        f"EXISTS over '{first_step.to_object}' reads the array of each "
                        f"'{subject_object}' row, and matches the row on its primary "
                        f"key; '{subject_object}' declares none."
                    ),
                    path="filters",
                    hint=f"Declare 'primaryKey: true' on the key columns of '{subject_object}'.",
                )
            )
            return None
        self_alias = f"{_SELF_ALIAS}{subject_object}"
        from_node = From(source=qualify_table(subject_obj), alias=self_alias)
        unnest = _body_hop(
            first_step, first_step.to_object, model, graph, qualify_table, self_alias
        )
        assert unnest is not None  # a nested step's far end is the nested object
        joins.append(unnest)
        # The stored values, as a join compares them: read in the query's
        # timezone, two instants an hour apart in a DST fall-back are equal.
        correlation = [
            BinaryOp(
                left=_realiased(
                    make_column_expr(model, subject_object, key, in_query_timezone=False),
                    self_alias,
                ),
                op="=",
                right=make_column_expr(model, subject_object, key, in_query_timezone=False),
            )
            for key in keys
        ]
    elif first_target_obj.is_nested:
        # Reached by an ordinary join walked backwards (owners to the labels
        # naming them): the body reads the labels' parent and unnests it, and
        # the join is the correlation.
        assert first_target_obj.nested_in is not None
        parent = first_target_obj.nested_in.data_object
        parent_obj = model.data_objects.get(parent)
        containment = graph.find_join_path({parent}, {parent, first_step.to_object})
        if parent_obj is None or parent_obj.is_nested or len(containment) != 1:
            errors.append(_nested_subquery_error(first_step.to_object, first_target_obj))
            return None
        from_node = From(source=qualify_table(parent_obj), alias=parent)
        unnest = _body_hop(containment[0], first_step.to_object, model, graph, qualify_table)
        assert unnest is not None  # a containment step's far end is the nested object
        joins.append(unnest)
        correlation = [graph.build_join_condition(first_step)]
        body_objects.add(parent)
    else:
        from_node = From(source=qualify_table(first_target_obj), alias=first_step.to_object)
        correlation = [graph.build_join_condition(first_step)]

    # The undirected walk orients each step along the path: its far end is
    # ``to_object``.
    for step in path[1:]:
        joined_object = step.to_object
        if joined_object in body_objects:
            continue  # the nested target's parent, already in FROM
        hop = _body_hop(step, joined_object, model, graph, qualify_table)
        if hop is None:
            errors.append(_nested_subquery_error(joined_object, model.data_objects[joined_object]))
            return None
        joins.append(hop)

    where_parts: list[Expr] = list(correlation)

    # Aliases the subquery body owns: its target plus every hop the
    # correlation path walked through. The subject stays outside — it is
    # referenced by the correlation predicate, not joined.
    scope = {step.to_object for step in path} | body_objects
    reads, roles = subquery_filter_reads(sub, model, scope)
    on_the_way = {subject_object, *(step.to_object for step in path)}
    for sub_qf in sub.filter:
        # An object between the subject and the target is read as the rows on
        # the way there, so its role has to be on the way too.
        dim = _subquery_filter_dimension(sub_qf.field, model, sub.data_object)
        if (
            dim is not None
            and dim.via
            and dim.view in on_the_way - {subject_object, sub.data_object}
            and dim.via not in on_the_way
        ):
            errors.append(
                SemanticError(
                    code="AMBIGUOUS_JOIN_PATH",
                    message=(
                        f"Subquery filter field '{sub_qf.field}' reads '{dim.view}' through "
                        f"'{dim.via}', and the subquery reads '{dim.view}' on its way from "
                        f"'{subject_object}' to '{sub.data_object}'. It joins '{dim.view}' "
                        f"once, so it can read it in one role only."
                    ),
                    path="filters",
                    hint="Filter the role in the outer 'where', or in a subquery of its own.",
                )
            )
    for name, vias in sorted(roles.items()):
        if len(vias) > 1:
            fields = ", ".join(repr(field) for named in vias.values() for field in named)
            errors.append(
                SemanticError(
                    code="AMBIGUOUS_JOIN_PATH",
                    message=(
                        f"Subquery filter field {fields} reads '{name}' through "
                        f"{' and '.join(repr(via) for via in sorted(vias))}. The subquery "
                        f"joins '{name}' once, so it can read it in one role only."
                    ),
                    path="filters",
                    hint="Filter one role per subquery.",
                )
            )
    ways = subquery_ways(sub, roles, use_path_names)
    behind = _join_reads_into_subquery(
        reads,
        ways,
        errors,
        graph=graph,
        model=model,
        subject_object=subject_object,
        scope=scope,
        joins=joins,
        qualify_table=qualify_table,
    )

    for sub_qf in sub.filter:
        ref = _resolve_subquery_filter_field(sub_qf.field, model, sub.data_object, errors)
        if ref is None:
            continue
        ref_object, ref_column = ref
        # The field's own object, then whatever its expression reads: a computed
        # column is inlined into the body, so a cross-object reference names an
        # alias the subquery has to join for itself.
        needed = [(ref_object, False)] + [
            (dep, True) for dep in sorted(model.column_reference_objects(ref_object, ref_column))
        ]
        if sub_qf.op in (FilterOperator.EXISTS, FilterOperator.NONEXISTS):
            # An EXISTS inside the body correlates to the object its field is
            # on, which the body joins: only the object is the subject.
            needed = needed[:1]
        # Its role's waypoint first: one the body cannot join refuses the
        # filter, rather than reading the object by another route.
        needed = [(via, False) for via in roles.get(ref_object, {})] + needed
        if reached := sorted({obj for obj, _ in needed} & behind):
            errors.append(
                SemanticError(
                    code="SUBQUERY_FILTER_OBJECT_NOT_JOINABLE",
                    message=(
                        f"Subquery filter field '{sub_qf.field}' reads '{reached[0]}', which "
                        f"the subquery reaches nearest through '{subject_object}', the subject "
                        f"of the correlation, which cannot be joined inside the subquery. "
                        f"Another way in would read '{reached[0]}' in another role than the "
                        f"outer query does."
                    ),
                    path="filters",
                    hint=(
                        f"Filter '{reached[0]}' in the outer 'where', or name the role you "
                        f"mean with a dimension's 'via'."
                    ),
                )
            )
            continue
        if not all(
            _join_filter_object_into_subquery(
                obj,
                sub_qf.field,
                graph=graph,
                model=model,
                subject_object=subject_object,
                target_object=sub.data_object,
                scope=scope,
                joins=joins,
                qualify_table=qualify_table,
                errors=errors,
                read_through_expression=through_expression,
            )
            for obj, through_expression in needed
        ):
            continue
        if sub_qf.op in (FilterOperator.EXISTS, FilterOperator.NONEXISTS):
            sub_expr = build_exists_filter_expr(
                sub_qf,
                model,
                ref_object,
                qualify_table,
                errors,
                touched_objects,
                use_path_names=use_path_names,
            )
        else:
            dim = _subquery_filter_dimension(sub_qf.field, model, sub.data_object)
            col_expr = (
                make_filter_column_expr(model, ref_object, ref_column)
                if dim is None
                else make_filter_subject_expr(model, dim)
            )
            date_bearing = (
                column_is_date_bearing(model, ref_object, ref_column)
                if dim is None
                else dimension_is_date_bearing(dim)
            )
            sub_expr = build_filter_expr(
                col_expr,
                sub_qf,
                errors,
                date_bearing=date_bearing,
                fiscal_start=model.fiscal_start_month,
                week_start=model.week_start,
                numeric=(
                    column_holds_numbers(model, ref_object, ref_column)
                    if dim is None
                    else dimension_holds_numbers(model, dim)
                ),
            )
        if sub_expr is not None:
            where_parts.append(sub_expr)

    where_parts.extend(
        _enforced_filters_in_subquery(
            model,
            subject_object=subject_object,
            target_object=sub.data_object,
            graph=graph,
            scope=scope,
            joins=joins,
            qualify_table=qualify_table,
            errors=errors,
            ways=ways,
        )
    )

    if touched_objects is not None:
        touched_objects.update(scope)

    where_expr: Expr = where_parts[0]
    for part in where_parts[1:]:
        where_expr = BinaryOp(left=where_expr, op="AND", right=part)

    select = Select(
        columns=[Literal(value=1)],
        from_=from_node,
        joins=joins,
        where=where_expr,
    )

    return Exists(subquery=select, negated=(qf.op == FilterOperator.NONEXISTS))


def static_filter_predicate(
    model: SemanticModel, mf: ModelFilter, errors: list[SemanticError]
) -> Expr | None:
    """A static model filter as a predicate over its column.

    Through ``make_filter_column_expr``, so a filter on a computed column inlines the
    expression; without it a filter on a boolean ``expression:`` column emitted
    ``(1 = FALSE)`` because the empty ``code:`` was collapsed by the CAST.
    """
    from orionbelt.compiler.resolution import make_filter_column_expr

    col_expr = make_filter_column_expr(model, mf.data_object, mf.column)
    # ``value`` when given, so 0, false and '' are compared rather than taken
    # for no value: ``amount > 0`` became ``amount > NULL``, true for no row.
    value = mf.value if mf.value is not None else (mf.values or None)
    qf = QueryFilter(field=mf.column, op=mf.operator, value=value)
    date_bearing = column_is_date_bearing(model, mf.data_object, mf.column)
    return build_filter_expr(
        col_expr,
        qf,
        errors,
        date_bearing=date_bearing,
        fiscal_start=model.fiscal_start_month,
        week_start=model.week_start,
        numeric=column_holds_numbers(model, mf.data_object, mf.column),
    )


def static_filter_unreachable_error(label: str, unreachable: str, where: str) -> SemanticError:
    """The refusal for an ``enforce: always`` static filter that cannot be applied."""
    return SemanticError(
        code="STATIC_FILTER_UNREACHABLE",
        message=(
            f"The {label} is declared 'enforce: always', and {where} cannot reach "
            f"'{unreachable}'. The query would return rows the filter excludes."
        ),
        path="filters",
        hint="Query measures and dimensions whose data objects reach the filtered one.",
    )
