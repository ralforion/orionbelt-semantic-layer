# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filter value that names an offset (``2024-03-31T22:00:00Z``), on every engine.

On the column it is a moment, and on a period, a computed column, a measure or
what ``having`` compares the clock time that moment has in Berlin. The rows lie
around Berlin's midnights and the two hours its clocks change. One table of
expected values, computed from the rows and never from SQL, holds for all eight
engines.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from orionbelt.compiler.federation import FederatedLeg
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.validator import format_sql
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import datasource_selection
from orionbelt.service.federated_executor import combine, injected_fact_leg, normalize_leg
from orionbelt.service.model_store import ModelStore

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_pop_timestamp_exec import FISCAL_START, GRAINS, _floor
from .test_reaggregate_exec import SCHEMAS, _create
from .test_zoned_period_exec import MOMENT, UNZONED, _whole

pytestmark = pytest.mark.docker

BERLIN = ZoneInfo("Europe/Berlin")
TABLE = "filter_offset"

#: (id, shop, moment in UTC, amount). Each amount is a bit of its own.
ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("f01", "north", "2023-12-31 22:59:59", 1),
    ("f02", "north", "2023-12-31 23:00:00", 2),
    ("f03", "south", "2024-03-31 00:59:59", 4),
    ("f04", "south", "2024-03-31 01:00:00", 8),
    ("f05", "north", "2024-03-31 21:59:59", 16),
    ("f06", "south", "2024-03-31 22:00:00", 32),
    ("f07", "north", "2024-10-27 00:30:00", 64),
    ("f08", "north", "2024-10-27 01:30:00", 128),
    ("f09", "south", "2024-10-27 02:30:00", 256),
    ("f10", None, None, 512),
]
SHOPS = [("north", "2024-03-31 21:00:00"), ("south", "2024-03-31 22:30:00")]
#: The latest event of each shop, as a measure of each kind.
LATEST = ["Latest", "Latest Read", "Latest Text"]
#: A text that names an offset, which a measure that only reads a time returns.
TEXT = "2024-03-31T22:00:00Z"

#: Filters, and the same on a measure: every operator, each value a moment.
APRIL, NEW_YEAR = "2024-04-01T00:00:00+02:00", "2023-12-31T23:00:00Z"
FIRST, SECOND = "2024-10-27T00:30:00Z", "2024-10-27T02:30:00+01:00"
FILTERS: list[tuple[str, str, list[str]]] = [
    ("=", "equals", [APRIL]),
    ("=", "equals", ["2024-03-31T15:00-07:00"]),
    ("=", "equals", [FIRST]),
    ("=", "equals", [SECOND]),
    ("!=", "notequals", [SECOND]),
    (">", "gt", [FIRST]),
    (">=", "gte", [NEW_YEAR]),
    (">=", "gte", ["2024-04-01 03:30:00+0530"]),
    ("<", "lt", [SECOND]),
    ("<=", "lte", ["2024-03-31T22:00:00.000Z"]),
    ("in", "inlist", [FIRST, SECOND]),
    ("in", "inlist", [APRIL]),
    ("not_in", "notinlist", [SECOND, APRIL]),
    ("between", "between", [APRIL, FIRST]),
    ("notbetween", "notbetween", [APRIL, FIRST]),
    ("in", "inlist", [APRIL, "2024-03-31 03:00:00"]),
    ("not_in", "notinlist", [APRIL, "2024-03-31 03:00:00"]),
    ("between", "between", [APRIL, "2024-12-31"]),
    ("between", "between", ["2024-01-01", APRIL]),
    ("notbetween", "notbetween", ["2024-01-01", FIRST]),
]
#: As a period's values: those of each grain, and one that starts none.
PERIOD_FILTERS: list[tuple[str, list[str]]] = [
    ("=", [APRIL]),
    ("=", ["2024-03-31T22:00Z"]),
    ("=", ["2024-03-30T23:00:00.000Z"]),
    ("=", [NEW_YEAR]),
    ("=", ["2024-04-01T12:00:00Z"]),
    ("!=", [APRIL]),
    (">=", [APRIL]),
    (">=", ["2024-03-31T22:00:01Z"]),
    (">", ["2024-03-31T15:00:00-07:00"]),
    ("<", [APRIL]),
    ("<=", ["2024-04-01 00:00:00+0200"]),
    ("in", [APRIL, NEW_YEAR]),
    ("in", [APRIL, "2024-10-01"]),
    ("not_in", [APRIL, NEW_YEAR]),
    ("between", [NEW_YEAR, APRIL]),
    ("between", ["2024-01-01", APRIL]),
    ("notbetween", [NEW_YEAR, APRIL]),
]


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _clock(moment: datetime) -> datetime:
    """Berlin's date and time of a moment; of a clock time, itself."""
    return moment.astimezone(BERLIN).replace(tzinfo=None) if moment.tzinfo else moment


def _kept(op: str, values: list[str], shown: Callable[[datetime], datetime] | None) -> int:
    """The amounts of the rows a filter keeps: of the column's moments, or, with
    *shown*, of the clock time each row is shown at."""

    def compared(row: datetime, value: datetime) -> int:
        if shown is not None:
            left, right = shown(_clock(row)), _clock(value)
        else:
            left, right = (row, value) if value.tzinfo else (_clock(row), value)
        return (left > right) - (left < right)

    def keeps(row: datetime) -> bool:
        signs = [compared(row, _moment(value)) for value in values]
        if op in ("in", "not_in"):
            return (0 in signs) is (op == "in")
        if op in ("between", "notbetween"):
            return (signs[0] >= 0 >= signs[1]) is (op == "between")
        return {
            "=": signs[0] == 0,
            "!=": signs[0] != 0,
            ">": signs[0] > 0,
            ">=": signs[0] >= 0,
            "<": signs[0] < 0,
            "<=": signs[0] <= 0,
        }[op]

    return sum(a for _, _, t, a in ROWS if t and keeps(datetime.fromisoformat(f"{t}+00:00")))


def _midnight(grain: str) -> Callable[[datetime], datetime]:
    return lambda clock: datetime.combine(_floor(clock.date(), grain), datetime.min.time())


def _hour(clock: datetime) -> datetime:
    return clock.replace(minute=0, second=0)


def _yaml(
    target: VendorTarget,
    grain: str = "month",
    *,
    result_type: str = "timestamp_tz",
    column: str = "timestamp_tz",
    settings: str = "queryTimezone: Europe/Berlin",
    since: tuple[str, list[str]] = ("gte", [APRIL]),
    static: bool = False,
    federated: bool = False,
    table: str = TABLE,
) -> str:
    schema = SCHEMAS.get(target.dialect, "")
    facts, shops = ("dataSource: facts", "dataSource: shops") if federated else ("", "")
    listed = ", ".join(f"{{dataType: string, valueString: '{v}'}}" for v in since[1])
    static_filter = (
        f"filters: [{{dataObject: Events, column: At, operator: '>=', value: '{APRIL}'}}]"
    )
    computed = "date" if result_type == "date" else column
    return f"""
version: "1.0"
name: filter_offset
settings: {{fiscalYearStartMonth: {FISCAL_START}, {settings}}}
dataObjects:
  Shops:
    code: {table}_shops
    schema: '{schema}'
    {shops}
    columns:
      Shop: {{code: id, abstractType: string, primaryKey: true}}
      Opened: {{code: event_time, abstractType: {column}}}
  Events:
    code: {table}
    schema: '{schema}'
    {facts}
    columns:
      Event: {{code: id, abstractType: string, primaryKey: true}}
      Event Shop: {{code: shop, abstractType: string}}
      At: {{code: event_time, abstractType: {column}}}
      Later: {{expression: 'COALESCE({{At}}, {{At}})', abstractType: {column}}}
      Day: {{expression: "date_trunc('day', {{At}})", abstractType: date}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Shops, columnsFrom: [Event Shop], columnsTo: [Shop]}}
dimensions:
  Shop: {{dataObject: Shops, column: Shop, resultType: string}}
  Opened: {{dataObject: Shops, column: Opened, resultType: {column}}}
  At: {{dataObject: Events, column: At, resultType: {column}}}
  Hour: {{dataObject: Events, column: At, resultType: {column}, timeGrain: hour}}
  Period: {{dataObject: Events, column: At, resultType: {result_type}, timeGrain: {grain}}}
  Later: {{dataObject: Events, column: Later, resultType: {computed}, timeGrain: {grain}}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
  All Time:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    total: true
  Latest:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, resultType: {column}}}
  Latest Read: {{expression: '{{[Events].[At]}}', aggregation: max, resultType: {column}}}
  Latest Text:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, resultType: string}}
  Latest Day:
    {{columns: [{{dataObject: Events, column: Day}}], aggregation: max, resultType: date}}
  Latest Day Text:
    {{columns: [{{dataObject: Events, column: Day}}], aggregation: max, resultType: string}}
  Latest Date:
    {{columns: [{{dataObject: Events, column: At}}], aggregation: max, dataType: date}}
  Kind:
    expression: "CASE WHEN {{[Events].[At]}} IS NULL THEN '{TEXT}' ELSE 'other' END"
    aggregation: max
    resultType: string
  Since:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filters:
      - column: {{dataObject: Events, column: At}}
        operator: {since[0]}
        values: [{listed}]
  Scoped:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
    filterContext: {{include: [{{field: Opened, op: '>=', value: '2024-03-31T22:00:00Z'}}]}}
{static_filter if static else ""}
"""


def _model(target: VendorTarget, *asked: Any, **named: Any) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(_yaml(target, *asked, **named))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _filter(field: str, op: str, values: list[str]) -> list[dict[str, Any]]:
    listed = op in ("in", "not_in", "between", "notbetween")
    return [{"field": field, "op": op, "value": values if listed else values[0]}]


def _compiled(target: VendorTarget, model: SemanticModel, **body: Any) -> str:
    query = QueryObject.model_validate(body)
    return CompilationPipeline().compile(query, model, target.dialect).sql


def _run(target: VendorTarget, model: SemanticModel, **body: Any) -> list[dict[str, Any]]:
    rows = target.execute(_compiled(target, model, **body))
    return [{str(k).lower(): v for k, v in row.items()} for row in rows]


def _revenue(target: VendorTarget, model: SemanticModel, *where: Any) -> int:
    rows = _run(target, model, select={"measures": ["Revenue"]}, where=_filter(*where))
    return _whole(rows[0]["revenue"])


def _having(target: VendorTarget, model: SemanticModel, field: str, *asked: Any) -> int:
    select = {"dimensions": [field], "measures": ["Revenue"]}
    rows = _run(target, model, select=select, having=_filter(field, *asked))
    return sum(_whole(row["revenue"]) for row in rows)


def _load(target: VendorTarget, kind: str, table: str = TABLE, *, offset: bool = True) -> None:
    suffix = "+00:00" if offset and target.dialect not in UNZONED else ""
    columns = [("id", 0), ("shop", 0), ("event_time", kind), ("amount", 1)]
    _create(target, table, columns, [(i, s, t and f"{t}{suffix}", a) for i, s, t, a in ROWS])
    shops = [(shop, f"{opened}{suffix}") for shop, opened in SHOPS]
    _create(target, f"{table}_shops", [("id", 0), ("event_time", kind)], shops)


@pytest.fixture(scope="module", params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    vendor: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    _load(vendor, MOMENT[vendor.dialect])
    return vendor


@pytest.mark.parametrize(("op", "operator", "values"), FILTERS)
def test_the_column_is_a_moment(
    target: VendorTarget, op: str, operator: str, values: list[str]
) -> None:
    model = _model(target, since=(operator, values))
    want = _kept(op, values, None)
    for field in ("At", "Events.At"):
        assert _revenue(target, model, field, op, values) == want, field
    assert _whole(_run(target, model, select={"measures": ["Since"]})[0]["since"]) == want


@pytest.mark.parametrize("result_type", ["timestamp_tz", "timestamp", "date", "string"])
@pytest.mark.parametrize("grain", GRAINS)
def test_a_period_is_a_clock_time(target: VendorTarget, grain: str, result_type: str) -> None:
    model = _model(target, grain, result_type=result_type)
    for op, values in PERIOD_FILTERS:
        want = _kept(op, values, _midnight(grain))
        assert _revenue(target, model, "Period", op, values) == want, (op, values)


@pytest.mark.parametrize("grain", ["fiscal_quarter", "fiscal_year"])
def test_not_in_leaves_out_a_row_without_a_time(target: VendorTarget, grain: str) -> None:
    """No fiscal period starts at a value: Dremio's planner made ``NOT IN`` of
    them true, for the row without a time too."""
    model = _model(target, grain, result_type="timestamp")
    for values in ([APRIL, NEW_YEAR], ["2024-04-01", "2024-01-01"]):
        want = _kept("not_in", values, _midnight(grain))
        assert _revenue(target, model, "Period", "not_in", values) == want, values


@pytest.mark.parametrize("grain", ["fiscal_quarter", "fiscal_year"])
def test_having_not_in_leaves_out_the_period_without_a_time(
    target: VendorTarget, grain: str, request: pytest.FixtureRequest
) -> None:
    """The same in ``having``, where the ``CASE`` that keeps a row without a time
    out of ``where`` on Dremio does not: no SQL form found leaves its group out.
    The fix would be to drop, when compiling, the values no period starts at."""
    if target.dialect == "dremio":
        reason = "Dremio keeps the period without a time under HAVING NOT IN of such dates"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    model = _model(target, grain, result_type="timestamp")
    values = ["2024-04-01", "2024-01-01"]
    want = _kept("not_in", values, _midnight(grain))
    assert _having(target, model, "Period", "not_in", values) == want


@pytest.mark.parametrize("grain", ["day", "month"])
def test_a_computed_column_is_a_clock_time(target: VendorTarget, grain: str) -> None:
    model = _model(target, grain)
    for op, values in PERIOD_FILTERS:
        want = _kept(op, values, _midnight(grain))
        assert _revenue(target, model, "Later", op, values) == want, (op, values)
        want = _kept(op, values, lambda clock: clock)
        assert _revenue(target, model, "Events.Later", op, values) == want, (op, values)


def test_an_hour_is_a_clock_time(target: VendorTarget) -> None:
    """The hour the clocks go back over is one, whichever of the two is named."""
    model = _model(target)
    for op, values in (
        ("=", ["2024-10-27T00:00:00Z"]),
        ("=", ["2024-10-27T02:00:00+01:00"]),
        (">=", ["2024-10-27T01:00:00Z"]),
        ("<", ["2024-10-27T01:00:00Z"]),
        ("in", ["2024-10-27T00:00:00Z", "2024-03-31T01:00:00Z"]),
        ("between", ["2024-03-31T01:00:00Z", "2024-10-27T01:00:00Z"]),
    ):
        want = _kept(op, values, _hour)
        assert _revenue(target, model, "Hour", op, values) == want, (op, values)


#: Values without an offset: Berlin's 02:30, twice in the night the clocks go back,
#: and never in the night they go forward.
CLOCK_FILTERS: list[tuple[str, list[str]]] = [
    ("=", ["2024-10-27 02:30:00"]),
    ("!=", ["2024-10-27 02:30:00"]),
    ("<", ["2024-03-31 02:30:00"]),
    (">=", ["2024-03-31 02:30:00"]),
    ("in", ["2024-10-27 02:30:00", "2024-03-31 03:00:00"]),
    ("between", ["2024-03-31 02:00:00", "2024-10-27 02:30:00"]),
]


def _on_the_hour(values: list[str]) -> list[str]:
    return [f"{value[:13]}:00:00" for value in values]


@pytest.mark.parametrize(("op", "values"), CLOCK_FILTERS)
def test_a_value_without_an_offset_is_a_clock_time(
    target: VendorTarget, op: str, values: list[str]
) -> None:
    """Of the column and of the hour, whichever of the two 02:30s a row is at."""
    model = _model(target)
    for field in ("At", "Events.At"):
        assert _revenue(target, model, field, op, values) == _kept(op, values, None), field
    hours = _on_the_hour(values)
    assert _revenue(target, model, "Hour", op, hours) == _kept(op, hours, _hour)


@pytest.mark.parametrize("extra", [(), ("All Time",)])
@pytest.mark.parametrize(("op", "values"), CLOCK_FILTERS)
def test_having_on_the_hour(
    target: VendorTarget, op: str, values: list[str], extra: tuple[str, ...]
) -> None:
    """In the grouped query, and moved past a window."""
    hours = _on_the_hour(values)
    rows = _run(
        target,
        _model(target),
        select={"dimensions": ["Hour"], "measures": ["Revenue", *extra]},
        having=_filter("Hour", op, hours),
    )
    assert sum(_whole(row["revenue"]) for row in rows) == _kept(op, hours, _hour)


def _shown(value: Any) -> str | None:
    """A time as its clock shows it: ``2024-10-27 02:00:00``."""
    return None if value is None else str(value).replace("T", " ")[:19]


@pytest.mark.parametrize("grain", ["hour", "minute", "second"])
def test_a_time_of_day_is_one_row(target: VendorTarget, grain: str) -> None:
    """The hour the clocks go back over is one row, as midnight is one. Where it is
    shown with an offset, the first of its two. Databricks' period is the clock
    time as a ``TIMESTAMP_NTZ``, which its ``DATE_TRUNC`` had made a UTC time."""
    floor = {
        "hour": lambda clock: clock.replace(minute=0, second=0),
        "minute": lambda clock: clock.replace(second=0),
        "second": lambda clock: clock,
    }[grain]
    want: dict[str | None, int] = {}
    for _, _, t, amount in ROWS:
        period = t and _shown(floor(_clock(datetime.fromisoformat(f"{t}+00:00"))))
        want[period] = want.get(period, 0) + amount
    rows = _run(
        target, _model(target, grain), select={"dimensions": ["Period"], "measures": ["Revenue"]}
    )
    got = {_shown(row["period"]): _whole(row["revenue"]) for row in rows}
    assert [len(rows), got] == [len(want), want]
    for row in rows:
        shown = row["period"]
        if isinstance(shown, datetime) and shown.tzinfo is not None:
            first = shown.replace(fold=0, tzinfo=BERLIN)
            assert shown.utcoffset() == first.utcoffset(), shown


@pytest.mark.parametrize("grain", ["day", "month", "quarter"])
def test_a_value_copied_from_a_result_finds_its_period(target: VendorTarget, grain: str) -> None:
    """Spelled with Berlin's offset, as the API returns it, or in another zone."""
    model = _model(target, grain)
    select = {"dimensions": ["Period"], "measures": ["Revenue"]}
    for row in _run(target, model, select=select):
        if row["period"] is None:
            continue
        day = date.fromisoformat(str(row["period"])[:10])
        start = datetime(day.year, day.month, day.day, tzinfo=BERLIN)
        for zone in (BERLIN, UTC, ZoneInfo("Asia/Kolkata")):
            value = start.astimezone(zone).isoformat()
            got = _revenue(target, model, "Period", "=", [value])
            assert got == _whole(row["revenue"]), value


def test_a_static_filter(target: VendorTarget) -> None:
    model = _model(target, static=True)
    rows = _run(target, model, select={"measures": ["Revenue"]})
    assert _whole(rows[0]["revenue"]) == _kept(">=", [APRIL], None)


def test_a_filter_context_and_exists(target: VendorTarget) -> None:
    south = sum(a for _, shop, _, a in ROWS if shop == "south")
    model = _model(target)
    assert _whole(_run(target, model, select={"measures": ["Scoped"]})[0]["scoped"]) == south
    subquery = {"dataObject": "Events", "filter": _filter("Events.At", "=", [SECOND])}
    rows = _run(
        target,
        model,
        select={"dimensions": ["Shop"], "measures": ["Revenue"]},
        where=[{"field": "Shop", "op": "exists", "subquery": subquery}],
    )
    assert {row["shop"] for row in rows} == {"north"}


@pytest.mark.parametrize("field", ["At", "Period"])
def test_raw_rows(target: VendorTarget, field: str, request: pytest.FixtureRequest) -> None:
    if target.dialect == "bigquery":
        reason = "BigQuery takes no dot in a column's name, 'Events.Event'"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    shown = None if field == "At" else _midnight("day")
    for op, values in (("=", [APRIL]), (">=", [APRIL])):
        rows = _run(
            target,
            _model(target, "day"),
            select={"fields": ["Events.Amount"]},
            where=_filter(field, op, values),
        )
        assert sum(_whole(v) for row in rows for v in row.values()) == _kept(op, values, shown)


@pytest.mark.parametrize("extra", [(), ("All Time",)])
@pytest.mark.parametrize("field", ["At", "Period"])
def test_having_compares_the_time_shown(
    target: VendorTarget, field: str, extra: tuple[str, ...]
) -> None:
    """In the grouped query, and moved past a window."""
    model = _model(target, "month")
    shown = _midnight("month") if field == "Period" else (lambda clock: clock)
    for op, values in (("=", [APRIL]), (">=", [APRIL]), ("<", [APRIL]), ("in", [APRIL])):
        rows = _run(
            target,
            model,
            select={"dimensions": [field], "measures": ["Revenue", *extra]},
            having=_filter(field, op, values),
        )
        assert sum(_whole(row["revenue"]) for row in rows) == _kept(op, values, shown), op


@pytest.mark.parametrize("field", ["At", "Period"])
def test_having_beside_a_total_compares_the_time_shown(target: VendorTarget, field: str) -> None:
    """Tested together with the total, the filter is moved past the window with it."""
    model = _model(target, "month")
    shown = _midnight("month") if field == "Period" else (lambda clock: clock)
    for op, values in (("=", [APRIL]), (">=", [APRIL]), ("<", [APRIL])):
        either = [*_filter(field, op, values), *_filter("All Time", "<", ["0"])]
        rows = _run(
            target,
            model,
            select={"dimensions": [field], "measures": ["Revenue", "All Time"]},
            having=[{"logic": "or", "filters": either}],
        )
        assert sum(_whole(row["revenue"]) for row in rows) == _kept(op, values, shown), op


def test_having_on_the_period_beside_the_time_and_a_total(target: VendorTarget) -> None:
    """Moved past the total's window, the month is truncated from the time's
    column, the finest the query has, which holds its clock time already."""
    model = _model(target, "month")
    for op, values in (("=", [APRIL]), (">=", [APRIL]), ("<", [APRIL])):
        rows = _run(
            target,
            model,
            select={"dimensions": ["Period", "At"], "measures": ["Revenue", "All Time"]},
            having=_filter("Period", op, values),
        )
        assert sum(_whole(row["revenue"]) for row in rows) == _kept(
            op, values, _midnight("month")
        ), op


@pytest.mark.parametrize("measure", LATEST)
def test_having_compares_a_measures_clock_time(target: VendorTarget, measure: str) -> None:
    """Each shop's latest event, whatever type the measure declares."""
    model, latest = _model(target), {"north": 128, "south": 256}
    for op, value, shops in (
        (">=", "2024-10-27T02:00:00Z", {"south"}),
        ("<", "2024-10-27T02:00:00Z", {"north"}),
        ("=", "2024-10-27T03:30:00+01:00", {"south"}),
        (">", "2024-10-27T02:31:00Z", set()),
    ):
        rows = _run(
            target,
            model,
            select={"dimensions": ["Shop"], "measures": [measure, "Revenue"]},
            where=_filter("Shop", "in", list(latest)),
            having=_filter(measure, op, [value]),
        )
        assert {row["shop"] for row in rows} == shops, (op, value)


@pytest.mark.parametrize("measure", ["Latest Day", "Latest Day Text", "Latest Date"])
def test_having_compares_a_measure_of_dates(target: VendorTarget, measure: str) -> None:
    """Each shop's latest day in Berlin before April, a date, or its latest time
    there cast to one by its ``dataType``: compared with the value's clock time
    there, as a period is. North's is March 31, south's April 1.
    """
    for op, value, shops in (
        (">=", APRIL, {"south"}),
        ("<", APRIL, {"north"}),
        ("=", "2024-03-31T22:00:00Z", {"south"}),
        ("=", "2024-03-30T23:00:00Z", {"north"}),
        (">", "2024-03-31T21:59:59Z", {"south"}),
    ):
        rows = _run(
            target,
            _model(target),
            select={"dimensions": ["Shop"], "measures": [measure, "Revenue"]},
            where=_filter("At", "<", ["2024-04-01T00:00:00Z"]),
            having=_filter(measure, op, [value]),
        )
        assert {row["shop"] for row in rows} == shops, (op, value)


def test_having_on_a_measure_that_only_reads_a_time(target: VendorTarget) -> None:
    """Its values are text, compared as written: the shop of the event without a time."""
    for value, shops in ((TEXT, {None}), ("other", {"north", "south"})):
        rows = _run(
            target,
            _model(target),
            select={"dimensions": ["Shop"], "measures": ["Kind"]},
            having=_filter("Kind", "=", [value]),
        )
        assert {row["shop"] for row in rows} == shops, value


def test_a_column_declared_without_a_zone(target: VendorTarget) -> None:
    """Written in UTC, as the model says, and read in Berlin."""
    naive = {"databricks": "TIMESTAMP_NTZ", "bigquery": "DATETIME", "snowflake": "TIMESTAMP_NTZ"}
    kinds = {"duckdb": "TIMESTAMP", "postgres": "TIMESTAMP", **naive}
    table = f"{TABLE}_naive"
    _load(target, kinds.get(target.dialect, MOMENT[target.dialect]), table, offset=False)
    model = _model(
        target,
        "month",
        table=table,
        column="timestamp",
        result_type="timestamp",
        settings="queryTimezone: Europe/Berlin, defaultTimezone: UTC",
    )
    for op, _, values in FILTERS:
        want = _kept(op, values, None)
        assert _revenue(target, model, "At", op, values) == want, (op, values)
    for op, values in PERIOD_FILTERS:
        want = _kept(op, values, _midnight("month"))
        assert _revenue(target, model, "Period", op, values) == want, (op, values)
    rows = _run(
        target,
        model,
        select={"dimensions": ["Period"], "measures": ["Revenue"]},
        where=_filter("At", "between", ["2024-06-30T22:00:00Z", "2024-11-30T22:30:00Z"]),
        fill=True,
    )
    months = {date.fromisoformat(str(row["period"])[:10]).month for row in rows}
    assert months == {7, 8, 9, 10, 11}


#: Moments in 1970's first hours in UTC: in New York, the first is in 1969.
EPOCH = [("e1", "north", "1970-01-01 01:00:00", 1), ("e2", "north", "1970-01-01 06:00:00", 2)]


@pytest.mark.parametrize(
    ("grain", "shown"),
    [
        ("hour", {"1969-12-31 20:00:00": 1, "1970-01-01 01:00:00": 2}),
        ("day", {"1969-12-31": 1, "1970-01-01": 2}),
        ("month", {"1969-12-01": 1, "1970-01-01": 2}),
    ],
)
def test_the_first_hours_of_1970_west_of_utc(
    target: VendorTarget, grain: str, shown: dict[str, int]
) -> None:
    """ClickHouse's ``DateTime`` starts in 1970: a clock time before it wrapped to 2106,
    and Dremio's ``DATE_TRUNC('day', ...)`` put New York's 1969-12-31 on 1970-01-01."""
    kind = "Nullable(DateTime)" if target.dialect == "clickhouse" else MOMENT[target.dialect]
    suffix = "" if target.dialect in UNZONED else "+00:00"
    table = f"{TABLE}_1970"
    columns = [("id", 0), ("shop", 0), ("event_time", kind), ("amount", 1)]
    _create(target, table, columns, [(i, s, f"{t}{suffix}", a) for i, s, t, a in EPOCH])
    model = _model(target, grain, table=table, settings="queryTimezone: America/New_York")
    rows = _run(target, model, select={"dimensions": ["Period"], "measures": ["Revenue"]})
    width = len(next(iter(shown)))
    got = {str(row["period"]).replace("T", " ")[:width]: _whole(row["revenue"]) for row in rows}
    assert got == shown


SESSIONS = ["UTC", "America/Los_Angeles", "Asia/Kolkata", "Europe/Berlin"]
#: How a session's zone is set, on the engines whose reading of a moment has one.
SET_ZONE = {
    "duckdb": "SET TimeZone = '{}'",
    "postgres": "SET TIME ZONE '{}'",
    "mysql": "SET time_zone = '{}'",
    "snowflake": "ALTER SESSION SET TIMEZONE = '{}'",
    "databricks": "SET TIME ZONE '{}'",
}


def _set(target: VendorTarget, statement: str) -> None:
    """Run a statement that returns no rows."""
    try:
        target.execute(statement)
    except Exception as error:  # the driver's, for a result without columns
        if not any(text in str(error) for text in ("NoneType", "no results", "iterable")):
            raise


@pytest.fixture
def session(request: pytest.FixtureRequest, target: VendorTarget) -> Iterator[str]:
    if target.dialect not in SET_ZONE:
        pytest.skip("no session zone to set")
    before = {"duckdb": "Europe/Berlin", "mysql": "+00:00"}.get(target.dialect, "UTC")
    if target.dialect == "duckdb":
        before = str(target.execute("SELECT current_setting('TimeZone') AS z")[0]["z"])
    if target.dialect == "snowflake":
        before = target.execute("SHOW PARAMETERS LIKE 'TIMEZONE'")[0]["value"]
    _set(target, SET_ZONE[target.dialect].format(request.param))
    yield request.param
    _set(target, SET_ZONE[target.dialect].format(before))


@pytest.mark.parametrize("session", SESSIONS, indirect=True)
def test_the_sessions_zone_moves_nothing(target: VendorTarget, session: str) -> None:
    table = TABLE
    if target.dialect == "mysql":
        # A DATETIME is read in the session's zone, a TIMESTAMP holds its moment.
        table = f"{TABLE}_moment"
        _set(target, "SET time_zone = '+00:00'")
        for name, columns in (
            (table, "id VARCHAR(9), shop VARCHAR(9), event_time TIMESTAMP NULL, amount DOUBLE"),
            (f"{table}_shops", "id VARCHAR(9), event_time TIMESTAMP NULL"),
        ):
            source = name.replace(table, TABLE)
            _set(target, f"DROP TABLE IF EXISTS `{name}`")
            _set(target, f"CREATE TABLE `{name}` ({columns})")
            _set(target, f"INSERT INTO `{name}` SELECT * FROM `{source}`")
        _set(target, f"SET time_zone = '{session}'")
    model = _model(target, "month", table=table, result_type="timestamp")
    declared = _model(target, "month", table=table)
    for op, values in PERIOD_FILTERS:
        want = _kept(op, values, _midnight("month"))
        assert _revenue(target, model, "Period", op, values) == want, (op, values)
        assert _revenue(target, declared, "Period", op, values) == want, (op, values)
    for op, _, values in FILTERS:
        # In Berlin a MySQL session has the two hours of that night as one.
        if target.dialect == "mysql" and session == "Europe/Berlin" and {FIRST, SECOND} & {*values}:
            continue
        assert _revenue(target, model, "At", op, values) == _kept(op, values, None), (op, values)


def test_the_sql_shown_is_the_sql_run(target: VendorTarget) -> None:
    for result_type in ("timestamp_tz", "timestamp"):
        model = _model(target, result_type=result_type)
        where = [*_filter("At", ">=", [NEW_YEAR]), *_filter("Period", "in", [APRIL])]
        sql = _compiled(target, model, select={"measures": ["Revenue"]}, where=where)
        shown = format_sql(sql, target.dialect)
        (run,), (again,) = target.execute(sql), target.execute(shown)
        assert list(run.values()) == list(again.values())
        assert _whole(next(iter(run.values()))) == _kept("=", [APRIL], _midnight("month"))


@pytest.mark.parametrize("result_type", ["timestamp_tz", "date"])
def test_across_data_sources(
    target: VendorTarget, result_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shops on a data source of their own, the engine itself both times, with
    filters that the legs and that the combine step compare."""
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    store = ModelStore()
    yaml_text = _yaml(target, federated=True, result_type=result_type)
    model_id = store.load_model(yaml_text).model_id

    def rows(measure: str = "Revenue", **asked: Any) -> list[dict[str, Any]]:
        body = {"select": {"dimensions": ["Shop"], "measures": [measure]}, **asked}
        query = QueryObject.model_validate(body)
        plan = store.compile_query(model_id, query, target.dialect).federation
        assert plan is not None

        def run(leg: FederatedLeg) -> pa.Table:
            return normalize_leg(leg, pa.Table.from_pylist(target.execute(leg.sql)))

        tables = {leg.name: run(leg) for leg in plan.legs[1:]}
        fact, maps = injected_fact_leg(plan, tables, 100)
        tables.update(maps)
        tables["leg_0"] = run(fact)
        return combine(plan, tables, None).arrow_table.to_pylist()

    def total(measure: str = "Revenue", **asked: Any) -> int:
        return sum(_whole(row[measure]) for row in rows(measure, **asked))

    south = sum(a for _, shop, _, a in ROWS if shop == "south")
    opened = _filter("Opened", ">=", ["2024-03-31T22:00:00Z"])
    assert total(where=_filter("At", ">=", [APRIL])) == _kept(">=", [APRIL], None)
    assert total(where=_filter("Period", "=", [APRIL])) == _kept("=", [APRIL], _midnight("month"))
    assert total(where=opened) == south
    assert total("Scoped") == south
    for field, shown in (("At", lambda clock: clock), ("Period", _midnight("month"))):
        north = sum(
            a
            for _, shop, t, a in ROWS
            if shop == "north"
            and t
            and shown(_clock(datetime.fromisoformat(f"{t}+00:00"))) >= _clock(_moment(APRIL))
        )
        either = [{"logic": "or", "filters": [*_filter(field, ">=", [APRIL]), *opened]}]
        assert total(where=either) == south + north, field
    for measure in LATEST:
        having = _filter(measure, ">=", ["2024-10-27T02:00:00Z"])
        assert [row["Shop"] for row in rows(measure, having=having)] == ["south"], measure
    for value, shops in ((TEXT, {None}), ("other", {"north", "south"})):
        kinds = rows("Kind", having=_filter("Kind", "=", [value]))
        assert {row["Shop"] for row in kinds} == shops, value


def test_a_moment_before_and_after_the_years_a_clock_knows(target: VendorTarget) -> None:
    """Far from the rows: all of them, or none."""
    model, every = _model(target, "day"), sum(a for _, _, t, a in ROWS if t)
    for field in ("At", "Period"):
        assert _revenue(target, model, field, ">=", ["1975-01-01T00:00:00Z"]) == every
        assert _revenue(target, model, field, "<", ["1975-01-01T00:00:00+02:00"]) == 0
        assert _revenue(target, model, field, "<", ["2037-12-31T00:00:00-11:00"]) == every


def test_a_day_is_not_the_moments_own(target: VendorTarget) -> None:
    """22:00 UTC is the next day in Berlin."""
    model, day = _model(target, "day"), timedelta(days=1)
    for _, _, time, _ in ROWS:
        if time is None:
            continue
        clock = _midnight("day")(_clock(datetime.fromisoformat(f"{time}+00:00")))
        value = clock.replace(tzinfo=BERLIN).astimezone(UTC).isoformat()
        assert _moment(value).date() == (clock - day).date()
        assert _revenue(target, model, "Period", "=", [value]) == _kept(
            "=", [value], _midnight("day")
        )
