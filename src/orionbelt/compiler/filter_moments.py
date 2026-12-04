# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter on a timestamp read in the query's zone, compared with the column as stored.

The query reads a ``timestamp_tz`` column in its zone, so ``Ordered At >=
'2024-04-01'`` means midnight there. Written on the converted column,
``CONVERT_TIMEZONE('Europe/Berlin', at) >= '2024-04-01'``, the engine converts
every row before comparing and cannot skip a partition or use an index. The
moment the clock time is in that zone is written instead, computed here:
``at >= '2024-03-31 22:00:00+00:00'``. A period is the moments it spans: April 1
in Berlin is ``at >= '2024-03-31 22:00:00+00:00' AND at < '2024-04-01
22:00:00+00:00'``. The rows are the same; the engine reads fewer of them.

A clock time maps to one moment, except around a clock change:

- one the clocks skip (02:30 on the night they go forward) is none, and the
  times after it start at the moment they jump;
- one they show twice (02:30 on the night they go back) is two. ``=`` finds
  both; ``>=`` and ``<`` of the first time they show twice is the first of them.
  Any other comparison with such a time keeps the clock form: no one range of
  moments is the times after 02:30, which come back to 02:00 once.

A relative filter (``last 7 days``) is compared with moments too, but its dates
are today's, which only the engine knows when it runs: the SQL computes the
moment each starts at in the zone, the first one that shows the date's midnight
or later (``Dialect.compile_relative_date_range``). On a period, each date is
first moved to the start of the first period on or after it.

The clock form stays, too:

- for a column stored without a zone, in a zone whose clocks change (a naive
  column with ``defaultTimezone: Europe/Berlin``): its stored clock times do
  not follow the moments in order, so no range of them is a range of moments;
- for a computed column, other than a period of the column itself;
- for a value that is not a date or a time, one finer than a microsecond (what
  Python's ``datetime`` holds), or one whose period reaches past the year 9999;
- for a list of more than :data:`_MOST_PERIODS` periods;
- where the filter compares what the rows are grouped by (``having``);
- for a relative filter that reaches a date the zone's clocks once went back
  from into the date before (St. John's, from 00:01 to 23:01, until 2010): the
  times that show the date or later were two ranges of moments, not one
  (:func:`_back_over_midnight`).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    InTimeZone,
    Literal,
    Moment,
    RelativeDateRange,
    UnaryOp,
    WallClock,
)
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.models.semantic import (
    GRAIN_MONTHS,
    DataType,
    TimeGrain,
    WeekStart,
    calendar_grain,
    calendar_unit,
    fiscal_shift,
    is_fixed_offset,
)

#: The periods a date cast turns into the day they are in.
_SHORTER_THAN_A_DAY = frozenset({TimeGrain.HOUR, TimeGrain.MINUTE, TimeGrain.SECOND})

#: The length of an hour, a minute and a second, which no clock change alters.
_STEPS = {
    TimeGrain.HOUR: timedelta(hours=1),
    TimeGrain.MINUTE: timedelta(minutes=1),
    TimeGrain.SECOND: timedelta(seconds=1),
}

#: ``=`` and its negations, as a filter spells them.
_EQUALITY = frozenset({"=", "!=", "<>"})

#: A date, or a date and time, without an offset: ``2024-04-01``, ``2024-04-01T00:30``.
_CLOCK = re.compile(r"(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d(?::\d\d)?(?:\.\d+)?))?", re.IGNORECASE)

#: The most periods a list is written as ranges of moments for: each is a range,
#: and an engine has its limits on how many it reads in one condition (DuckDB
#: 2.0 stops at 2,000 negated ones). A longer list is compared as written.
_MOST_PERIODS = 100

#: A fraction of a second past the microseconds a ``datetime`` holds.
_FINER = re.compile(r"\.\d{6}\d*[1-9]")

#: The most days a step of a relative filter's unit spans.
_LONGEST_STEP = {"day": 1, "week": 7, "month": 31, "quarter": 92, "year": 366}

#: The zone history searched for a clock going back over midnight, and how often
#: its offset is read: closer than that, no two changes of a zone have been.
_HISTORY = (datetime(1800, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
_SAMPLED = timedelta(hours=6)


def as_moments(
    predicate: Expr | None,
    col: Expr,
    *,
    offset_moment: Callable[[Expr], Moment | None],
    week_start: WeekStart,
    fiscal_start: int,
    apart: bool = False,
) -> Expr | None:
    """*predicate* on *col*, each comparison it can be written as moments so written.

    *col* is a timestamp column read in the query's zone, or a period of one;
    any other subject is left as it is. *offset_moment* reads a value that names
    its offset (``2024-03-31T22:00:00Z``) as its moment. *apart* where the period
    keeps the two times the clocks show twice apart (``repeatedDSTHour:
    separate``): a value naming its offset is the start of one period then.
    """
    if predicate is None:
        return None
    period = _period_of(col)
    read = _stored_column(col) if period is None else period[1]
    if read is None:
        return predicate
    stored, zone = read
    if zone.from_zone is not None and not is_fixed_offset(zone.from_zone):
        return predicate  # stored clock times that skip and repeat with the zone's
    subject = _Subject(
        col=col,
        stored=stored,
        zone=ZoneInfo(zone.zone),
        stored_in=zone.from_zone,
        offset_moment=offset_moment,
        grain=period[0] if period else None,
        dates=period is not None and period[2],
        week_start=week_start,
        fiscal_start=fiscal_start,
        apart=apart,
    )
    return map_nodes(predicate, subject.compared)


def _stored_column(col: Expr) -> tuple[ColumnRef, InTimeZone] | None:
    """The stored column *col* reads in a zone, and how, where it is one as it is."""
    inner = col.expr if isinstance(col, WallClock) else col
    if not isinstance(inner, InTimeZone) or not isinstance(inner.expr, ColumnRef):
        return None
    if inner.from_zone == inner.zone:
        return None  # compared as stored already
    return inner.expr, inner


def _period_of(col: Expr) -> tuple[TimeGrain, tuple[ColumnRef, InTimeZone], bool] | None:
    """The grain of the period *col* is, the stored column it truncates, and
    whether it is cast to a date."""
    dates = isinstance(col, Cast) and col.type_name == DataType.DATE
    inner = col.expr if isinstance(col, Cast) else col
    if not (isinstance(inner, FunctionCall) and inner.name == "date_trunc"):
        return None
    unit, truncated = inner.args
    if not isinstance(unit, Literal) or not isinstance(unit.value, str):
        return None
    stored = _stored_column(truncated)
    grain = next((g for g in TimeGrain if g.value == unit.value.lower()), None)
    if stored is None or grain is None:
        return None
    if dates and grain in _SHORTER_THAN_A_DAY:
        grain = TimeGrain.DAY  # its date is the day it is in
    return grain, stored, dates


class _Subject:
    """What a comparison of a column read in a zone, or a period of one, compares."""

    def __init__(
        self,
        *,
        col: Expr,
        stored: ColumnRef,
        zone: ZoneInfo,
        stored_in: str | None,
        offset_moment: Callable[[Expr], Moment | None],
        grain: TimeGrain | None,
        dates: bool,
        week_start: WeekStart,
        fiscal_start: int,
        apart: bool = False,
    ) -> None:
        self.col = col
        self.apart = apart
        self.stored = stored
        self.zone = zone
        self.stored_in = stored_in
        self.offset_moment = offset_moment
        self.grain = grain
        self.dates = dates
        self.week_start = week_start
        self.fiscal_start = fiscal_start

    # -- comparisons --------------------------------------------------------

    def compared(self, node: Expr) -> Expr | None:
        """*node* as moments, or ``None`` where it keeps the clock form."""
        try:
            return self._compared(node)
        except (OverflowError, ValueError):
            return None  # a period or moment past the year 1 or 9999

    def _compared(self, node: Expr) -> Expr | None:
        match node:
            case BinaryOp(left=left, op=op, right=value) if left == self.col:
                return self._compare(op, value)
            case Between(expr=expr, low=low, high=high, negated=negated) if expr == self.col:
                first, last = self._compare(">=", low), self._compare("<=", high)
                if first is None and last is None:
                    return None
                if _bound(first, ">=", self.stored) and _bound(last, "<=", self.stored):
                    assert isinstance(first, BinaryOp) and isinstance(last, BinaryOp)
                    return Between(
                        expr=self.stored, low=first.right, high=last.right, negated=negated
                    )
                inside = BinaryOp(
                    left=first or BinaryOp(left=self.col, op=">=", right=low),
                    op="AND",
                    right=last or BinaryOp(left=self.col, op="<=", right=high),
                )
                return UnaryOp(op="NOT", operand=inside) if negated else inside
            case InList(expr=expr, values=values, negated=negated) if expr == self.col:
                return self._any_of(values, negated)
            case RelativeDateRange(column=column) if column == self.col:
                gone_back = _back_over_midnight(self.zone.key)
                if gone_back is not None and gone_back >= _earliest_date(node):
                    return None
                return replace(
                    node,
                    column=self.stored,
                    zone=self.zone.key,
                    stored_in=self.stored_in,
                    grain=None if self.grain is None else self.grain.value,
                )
        return None

    def _compare(self, op: str, value: Expr) -> Expr | None:
        """``col op value`` as moments, or ``None`` where it keeps the clock form.

        A value that names its offset is the moment it names, as written; on a
        period, its clock time in the zone is what the period holds.
        """
        exact = self._exact(value)
        if self.grain is None and exact is not None:
            return BinaryOp(left=self.stored, op=op, right=exact)
        if self.apart and exact is not None:
            return self._compare_apart(op, exact)
        clock = self._clock(value)
        if clock is None:
            return None
        if self.grain is None:
            return self._compare_time(op, clock)
        return self._compare_period(op, clock)

    def _compare_time(self, op: str, clock: datetime) -> Expr | None:
        if op in (">=", "<"):
            start = self._from(clock)
            return None if start is None else self._cmp(op, start)
        moments = _moments(clock, self.zone)
        if op in _EQUALITY and moments:
            if len(moments) == 1:
                return self._cmp(op, moments[0])
            values: list[Expr] = [self._moment(m) for m in moments]
            return InList(expr=self.stored, values=values, negated=op != "=")
        if op in (">", "<=") and len(moments) <= 1:
            # Past a time the clocks skip is from the moment they jump.
            moment = moments[0] if moments else self._from(clock)
            if moment is None:
                return None
            if not moments:
                op = ">=" if op == ">" else "<"
            return self._cmp(op, moment)
        return None

    def _compare_period(self, op: str, clock: datetime) -> Expr | None:
        """``period op value``: the period starts are the bounds, so the column's
        times are compared with the moments they start at."""
        assert self.grain is not None
        start = self._period_start(clock)
        following = self._next(start)
        ceiling = clock if start == clock else following
        bounds = {
            ">=": (ceiling, None),
            ">": (following, None),
            "<": (None, ceiling),
            "<=": (None, following),
        }
        if op in bounds:
            low, high = bounds[op]
            return self._between(low, high)
        if op in _EQUALITY and start == clock:
            inside = self._between(clock, following)
            if inside is None or op == "=":
                return inside
            return UnaryOp(op="NOT", operand=inside)
        return None

    def _compare_apart(self, op: str, exact: Moment) -> Expr | None:
        """``period op value`` of a period that keeps the repeated hour apart and a
        value that names its offset: the period that moment is in, started in the
        offset it has, is one of the two the clocks show at that time.
        ``02:00+01:00`` is the second hour of the night they go back, not both."""
        if _FINER.search(exact.clock):
            return None
        named = datetime.fromisoformat(f"{exact.clock}{exact.offset}")
        clock = named.astimezone(self.zone).replace(tzinfo=None)
        start = named - (clock - self._period_start(clock))
        assert self.grain in _STEPS, "kept apart only by the hour, minute or second"
        following = start + _STEPS[self.grain]
        ceiling = named if start == named else following
        bounds = {
            ">=": (ceiling, None),
            ">": (following, None),
            "<": (None, ceiling),
            "<=": (None, following),
        }
        if op in bounds:
            low, high = bounds[op]
            return self._within(low, high)
        if op in _EQUALITY and start == named:
            inside = self._within(start, following)
            return inside if op == "=" else UnaryOp(op="NOT", operand=inside)
        return None

    def _within(self, low: datetime | None, high: datetime | None) -> Expr:
        """The column's times from the moment *low* until *high*."""
        parts = [self._cmp(op, m) for m, op in ((low, ">="), (high, "<")) if m is not None]
        return parts[0] if len(parts) == 1 else BinaryOp(left=parts[0], op="AND", right=parts[1])

    def _any_of(self, values: list[Expr], negated: bool) -> Expr | None:
        """``IN`` as moments, the values that cannot be beside them as they were.

        Of the column itself one list of the moments; of a period, its ranges.
        """
        if self.grain is None:
            found: list[Expr] = []
            left: list[Expr] = []
            for value in values:
                moments = self._equal_moments(value)
                if moments is None:
                    left.append(value)
                else:
                    found += [m for m in moments if m not in found]
            if not found:
                return None
            compared = InList(expr=self.stored, values=found, negated=negated)
            if not left:
                return compared
            joiner = "AND" if negated else "OR"
            rest = InList(expr=self.col, values=left, negated=negated)
            return BinaryOp(left=compared, op=joiner, right=rest)
        if len(values) > _MOST_PERIODS:
            return None
        op = "!=" if negated else "="
        each = [(value, self._compare(op, value)) for value in values]
        moments = [compared for _, compared in each if compared is not None]
        if not moments:
            return None
        kept = [value for value, compared in each if compared is None]
        joined = moments + ([InList(expr=self.col, values=kept, negated=negated)] if kept else [])
        return _balanced(joined, "AND" if negated else "OR")

    def _equal_moments(self, value: Expr) -> list[Expr] | None:
        """The moments the column equals *value* at, or ``None`` to keep it."""
        exact = self._exact(value)
        if exact is not None:
            return [exact]
        clock = self._clock(value)
        moments = _moments(clock, self.zone) if clock is not None else ()
        return [self._moment(m) for m in moments] if moments else None

    def _exact(self, value: Expr) -> Moment | None:
        """The moment *value* names, as written, where it names its offset."""
        moment = self.offset_moment(value)
        return None if moment is None else replace(moment, stored_in=self.stored_in)

    def _between(self, low: datetime | None, high: datetime | None) -> Expr | None:
        """The column's times from the clock time *low* until *high*, as moments."""
        parts: list[Expr] = []
        for clock, op in ((low, ">="), (high, "<")):
            if clock is None:
                continue
            moment = self._from(clock)
            if moment is None:
                return None
            parts.append(self._cmp(op, moment))
        return parts[0] if len(parts) == 1 else BinaryOp(left=parts[0], op="AND", right=parts[1])

    def _cmp(self, op: str, moment: datetime) -> Expr:
        return BinaryOp(left=self.stored, op=op, right=self._moment(moment))

    def _moment(self, moment: datetime) -> Moment:
        clock = moment.astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")
        return Moment(clock=clock, offset="+00:00", stored_in=self.stored_in)

    # -- clock times --------------------------------------------------------

    def _clock(self, value: Expr) -> datetime | None:
        """The clock time *value* is in the query's zone: as written, or the one
        the moment it names shows there."""
        moment = self.offset_moment(value)
        if moment is not None:
            if _FINER.search(moment.clock):
                return None
            named = datetime.fromisoformat(f"{moment.clock}{moment.offset}")
            return named.astimezone(self.zone).replace(tzinfo=None, fold=0)
        if not isinstance(value, Literal) or not isinstance(value.value, str):
            return None
        match = _CLOCK.fullmatch(value.value.strip())
        if match is None:
            return None
        day, time = match.groups()
        if self.dates and time is not None:
            return None  # a time compared with a date: as the engine reads it
        if time is not None and _FINER.search(time):
            return None  # finer than a datetime holds: as the engine reads it
        try:
            return datetime.fromisoformat(f"{day} {time or '00:00'}")
        except ValueError:
            return None  # no such day or time: the engine's to refuse

    def _from(self, clock: datetime) -> datetime | None:
        """The first moment showing *clock* or later in the zone, where the
        moments that do are one range from it."""
        moments = _moments(clock, self.zone)
        if len(moments) == 1:
            return moments[0]
        if not moments:
            return _jump(clock, self.zone)
        first, second = moments
        # Shown twice: from the first only where the clocks went back to it.
        return first if _is_transition(second, self.zone) else None

    def _period_start(self, clock: datetime) -> datetime:
        grain = self.grain
        assert grain is not None
        if grain is TimeGrain.HOUR:
            return clock.replace(minute=0, second=0, microsecond=0)
        if grain is TimeGrain.MINUTE:
            return clock.replace(second=0, microsecond=0)
        if grain is TimeGrain.SECOND:
            return clock.replace(microsecond=0)
        day = clock.date()
        if grain is TimeGrain.WEEK:
            first = 6 if self.week_start is WeekStart.SUNDAY else 0
            day -= timedelta(days=(day.weekday() - first) % 7)
        elif grain is not TimeGrain.DAY:
            length = GRAIN_MONTHS[calendar_grain(grain)]
            shift = (
                fiscal_shift(grain, self.fiscal_start) if grain is not calendar_grain(grain) else 0
            )
            months = (day.year * 12 + day.month - 1 - shift) // length * length + shift
            day = date(months // 12, months % 12 + 1, 1)
        return datetime(day.year, day.month, day.day)

    def _next(self, start: datetime) -> datetime:
        grain = self.grain
        assert grain is not None
        steps = {
            TimeGrain.SECOND: timedelta(seconds=1),
            TimeGrain.MINUTE: timedelta(minutes=1),
            TimeGrain.HOUR: timedelta(hours=1),
            TimeGrain.DAY: timedelta(days=1),
            TimeGrain.WEEK: timedelta(days=7),
        }
        if grain in steps:
            return start + steps[grain]
        months = start.year * 12 + start.month - 1 + GRAIN_MONTHS[calendar_grain(grain)]
        return datetime(months // 12, months % 12 + 1, 1)


def _earliest_date(node: RelativeDateRange) -> date:
    """A date before any *node* takes, whenever the query runs: its dates count
    from today, which is today or later then."""
    step = _LONGEST_STEP[calendar_unit(node.unit)]
    return datetime.now(UTC).date() - timedelta(days=(node.count + 1) * step + 2)


@cache
def _back_over_midnight(zone_name: str) -> date | None:
    """The last date the clocks in *zone_name* went back from into the date
    before it, or ``None``.

    After such a change the clock shows that date, then the one before again:
    the times that show the date or later are two ranges of moments, not one.
    St. John's went from 00:01 back to 23:01 until 2010; Phoenix once, in 1944.
    A change back onto midnight itself (Havana's, from 01:00 to 00:00) is not
    one: the clock stays on the date.
    """
    zone = ZoneInfo(zone_name)
    last = None
    at, end = _HISTORY
    offset = at.astimezone(zone).utcoffset()
    while at < end:
        later = at + _SAMPLED
        later_offset = later.astimezone(zone).utcoffset()
        if later_offset is not None and offset is not None and later_offset < offset:
            change = _change_after(at, later, zone)
            left = (change - timedelta(microseconds=1)).astimezone(zone).date()
            if change.astimezone(zone).date() < left:
                last = left
        at, offset = later, later_offset
    return last


def _change_after(start: datetime, end: datetime, zone: ZoneInfo) -> datetime:
    """The second the offset of *zone* changes, between *start* and *end*: zones
    change on whole seconds."""
    offset = start.astimezone(zone).utcoffset()
    low, high = int(start.timestamp()), int(end.timestamp())
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, zone).utcoffset() == offset:
            low = middle
        else:
            high = middle
    return datetime.fromtimestamp(high, UTC)


def _balanced(parts: list[Expr], op: str) -> Expr:
    """*parts* joined by *op* as a balanced tree: a list of hundreds of periods is
    as many comparisons, and a chain of them would be as deep."""
    if len(parts) == 1:
        return parts[0]
    middle = len(parts) // 2
    return BinaryOp(left=_balanced(parts[:middle], op), op=op, right=_balanced(parts[middle:], op))


def _bound(compared: Expr | None, op: str, stored: ColumnRef) -> bool:
    """Whether *compared* is the stored column *op* a moment, as ``BETWEEN`` writes it."""
    return isinstance(compared, BinaryOp) and compared.left == stored and compared.op == op


def _moments(clock: datetime, zone: ZoneInfo) -> tuple[datetime, ...]:
    """The moments *clock* is in *zone*: none where the clocks skip it, two where
    they show it twice, first one first."""
    found = []
    for fold in (0, 1):
        moment = clock.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if moment.astimezone(zone).replace(tzinfo=None) == clock and moment not in found:
            found.append(moment)
    return tuple(sorted(found))


def _is_transition(moment: datetime, zone: ZoneInfo) -> bool:
    """Whether the clocks in *zone* change their offset at *moment*."""
    before = (moment - timedelta(microseconds=1)).astimezone(zone).utcoffset()
    return before != moment.astimezone(zone).utcoffset()


def _jump(clock: datetime, zone: ZoneInfo) -> datetime:
    """The moment the clocks of *zone* jump over *clock*, a time they skip: the
    first second whose clock time is later. Between the two readings of *clock*,
    with the offset before and after, the clocks show earlier times, then later."""
    readings = [int(clock.replace(tzinfo=zone, fold=f).timestamp()) for f in (0, 1)]
    low, high = min(readings), max(readings) + 1
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, zone).replace(tzinfo=None) < clock:
            low = middle
        else:
            high = middle
    return datetime.fromtimestamp(high, UTC)
