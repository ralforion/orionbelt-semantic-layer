# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``repeatedDSTHour: separate``: the hour Berlin's clocks go back over is two hours.

In the night of 2024-10-27 the clocks show 02:30 at 00:30 and at 01:30 UTC. With
the setting, each is a row of its own on every engine, and so is each hour and
minute of them, at their own offsets. A filter value that names its offset names
one of the two; one without names the clock time, both. A period a day or a
week back is the same clock time at the same offset where that has one: the
second 02:00 a week later compares with the second 02:00. An hour back is the
hour before, the first 02:00 for the second.

The values are compared as the moments they are: MySQL, Dremio and BigQuery
return the UTC time of each, the others a timestamp that holds its moment.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from orionbelt.compiler.federation import FederatedLeg
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service import datasource_selection
from orionbelt.service.federated_executor import combine, injected_fact_leg, normalize_leg
from orionbelt.service.model_store import ModelStore

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_reaggregate_exec import SCHEMAS, _create
from .test_zoned_period_exec import MOMENT, UNZONED

pytestmark = pytest.mark.docker

BERLIN = ZoneInfo("Europe/Berlin")
TABLE = "repeated_apart"
#: (id, region, moment in UTC, amount): each amount a bit of its own.
ROWS = [
    ("r1", "north", "2024-10-26 23:30:00", 1),  # 01:30+02:00
    ("r2", "north", "2024-10-27 00:30:00", 2),  # 02:30+02:00
    ("r3", "south", "2024-10-27 01:30:00", 4),  # 02:30+01:00
    ("r4", "north", "2024-10-27 02:30:00", 8),  # 03:30+01:00
    ("r5", "north", "2024-10-20 00:30:00", 16),  # a week before the first 02:30
    ("r6", "north", "2024-10-26 00:30:00", 32),  # a day before it
    ("r7", "north", "2024-11-03 01:30:00", 64),  # a week after the second
    ("r8", "south", "2024-10-27 01:45:00", 128),  # 02:45+01:00
]
#: Three times in the hour Berlin's clocks go back over, whose clock times sort
#: otherwise than their moments: 02:45+02:00, 02:15+01:00 and 02:30+01:00.
RAW_ORDER = [
    ("o1", "2024-10-27 00:45:00"),
    ("o2", "2024-10-27 01:15:00"),
    ("o3", "2024-10-27 01:30:00"),
]
RETURNS = [
    ("q1", "north", "2024-10-27 00:30:00", 1),
    ("q2", "south", "2024-10-27 01:30:00", 2),
]
#: Lord Howe Island's clocks go back from 02:00+11:00 to 01:30+10:30 at 15:00 UTC.
LORD_HOWE_ROWS = [
    ("l1", "north", "2024-04-06 14:15:00", 1),  # 01:15+11:00
    ("l2", "north", "2024-04-06 14:45:00", 2),  # 01:45+11:00
    ("l3", "north", "2024-04-06 15:15:00", 4),  # 01:45+10:30
    ("l4", "north", "2024-04-06 15:45:00", 8),  # 02:15+10:30
]
LORD_HOWE = ZoneInfo("Australia/Lord_Howe")
GRAINS = {"At": None, "Hour": "hour", "Minute": "minute"}
STEPS = {"Prior Hour": ("hour", 1), "Prior Day": ("day", 1), "Prior Week": ("week", 1)}


def _yaml(target: VendorTarget, *, federated: bool = False) -> str:
    """The model; *federated*, its regions on a data source of their own."""
    schema = SCHEMAS.get(target.dialect, "")
    facts, regions = ("dataSource: facts", "dataSource: regions") if federated else ("", "")
    dims = "\n".join(
        f"  {name}: {{dataObject: Events, column: At, resultType: timestamp_tz"
        + (f", timeGrain: {grain}" if grain else "")
        + "}"
        for name, grain in GRAINS.items()
    )
    prior = "\n".join(
        f"""  {name}:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod: {{timeDimension: Hour, grain: hour, offset: -{count},
      offsetGrain: {unit}, comparison: previousValue}}"""
        for name, (unit, count) in STEPS.items()
    )
    return f"""
version: "1.0"
name: apart
settings:
  queryTimezone: Europe/Berlin
  repeatedDSTHour: separate
dataObjects:
  Regions:
    code: {TABLE}_regions
    schema: '{schema}'
    {regions}
    columns:
      Region: {{code: region, abstractType: string, primaryKey: true}}
  Events:
    code: {TABLE}
    schema: '{schema}'
    {facts}
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Event Region: {{code: region, abstractType: string}}
      At: {{code: event_time, abstractType: timestamp_tz}}
      Early: {{expression: "CASE WHEN extract('hour', {{At}}) < 2 THEN {{At}} END",
        abstractType: timestamp_tz}}
      Amount: {{code: amount, abstractType: float}}
    joins:
      - {{joinType: many-to-one, joinTo: Regions, columnsFrom: [Event Region], columnsTo: [Region]}}
  Returns:
    code: {TABLE}_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Return Region: {{code: region, abstractType: string}}
      Back: {{code: event_time, abstractType: timestamp_tz}}
      Back Clock: {{expression: "date_trunc('minute', {{Back}})", abstractType: timestamp_tz}}
      Quantity: {{code: amount, abstractType: float}}
    joins:
      - joinType: many-to-one
        joinTo: Regions
        columnsFrom: [Return Region]
        columnsTo: [Region]
dimensions:
  Region: {{dataObject: Regions, column: Region, resultType: string}}
{dims}
  Back Hour: {{dataObject: Returns, column: Back, resultType: timestamp_tz, timeGrain: hour}}
  Early Hour: {{dataObject: Events, column: Early, resultType: timestamp_tz, timeGrain: hour}}
  Back Clock Hour:
    {{dataObject: Returns, column: Back Clock, resultType: timestamp_tz, timeGrain: hour}}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
  Quantity:
    {{columns: [{{dataObject: Returns, column: Quantity}}], aggregation: sum, resultType: float}}
metrics:
{prior}
  Running: {{type: cumulative, measure: Revenue, timeDimension: Hour}}
  Week To Date: {{type: cumulative, measure: Revenue, timeDimension: Hour, grainToDate: week}}
"""


def _lord_howe_yaml(target: VendorTarget) -> str:
    """A model in Lord Howe Island's zone, which goes back by half an hour."""
    dims = "\n".join(
        f"  {name}: {{dataObject: Events, column: At, resultType: timestamp_tz"
        + (f", timeGrain: {grain}" if grain else "")
        + "}"
        for name, grain in GRAINS.items()
    )
    return f"""
version: "1.0"
name: lord_howe
settings:
  queryTimezone: Australia/Lord_Howe
  repeatedDSTHour: separate
dataObjects:
  Events:
    code: {TABLE}_lord_howe
    schema: '{SCHEMAS.get(target.dialect, "")}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: event_time, abstractType: timestamp_tz}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
{dims}
measures:
  Revenue:
    {{columns: [{{dataObject: Events, column: Amount}}], aggregation: sum, resultType: float}}
"""


def _model(target: VendorTarget, yaml: str | None = None) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml or _yaml(target))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


@pytest.fixture(scope="module", params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    vendor: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    suffix = "" if vendor.dialect in UNZONED else "+00:00"
    columns = [("id", 0), ("region", 0), ("event_time", MOMENT[vendor.dialect]), ("amount", 1)]
    for name, rows in ((TABLE, ROWS), (f"{TABLE}_returns", RETURNS)):
        _create(vendor, name, columns, [(i, r, f"{t}{suffix}", a) for i, r, t, a in rows])
    _create(vendor, f"{TABLE}_regions", [("region", 0)], [("north",), ("south",)])
    _create(
        vendor,
        f"{TABLE}_raw_order",
        [("id", 0), ("event_time", MOMENT[vendor.dialect])],
        [(i, f"{t}{suffix}") for i, t in RAW_ORDER],
    )
    lord_howe = [(i, t, a) for i, _, t, a in LORD_HOWE_ROWS]
    _create(
        vendor,
        f"{TABLE}_lord_howe",
        [("id", 0), ("event_time", MOMENT[vendor.dialect]), ("amount", 1)],
        [(i, f"{t}{suffix}", a) for i, t, a in lord_howe],
    )
    return vendor


def _run(target: VendorTarget, yaml: str | None = None, **body: Any) -> list[dict[str, Any]]:
    query = QueryObject.model_validate(body)
    sql = CompilationPipeline().compile(query, _model(target, yaml), target.dialect).sql
    return [{str(k).lower(): v for k, v in row.items()} for row in target.execute(sql)]


def _moment(value: Any) -> datetime:
    """A value as the moment it is: one without a zone is a UTC time."""
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _clock(value: Any, zone: ZoneInfo = BERLIN) -> datetime:
    """A value as the clock time it shows in *zone*: one without a zone is one."""
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    return value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value


def _number(value: Any) -> float | None:
    return None if value is None else float(value)


def _start(moment: datetime, grain: str | None) -> datetime:
    """The start of *moment*'s period, in the offset *moment* has."""
    clock = moment.astimezone(BERLIN)
    fields = {"hour": ("minute", "second"), "minute": ("second",)}.get(grain or "", ())
    start = clock.replace(**dict.fromkeys(fields, 0))
    return start.astimezone(UTC)


def _sums(grain: str | None, rows: list[tuple[str, str, str, int]] = ROWS) -> dict[datetime, int]:
    sums: dict[datetime, int] = defaultdict(int)
    for _, _, at, amount in rows:
        sums[_start(datetime.fromisoformat(at).replace(tzinfo=UTC), grain)] += amount
    return dict(sums)


def _same_clock(moment: datetime, back: timedelta) -> datetime | None:
    """The moment showing the clock time *back* earlier, at *moment*'s offset
    where it has that one, else at the other; none where the clocks skip it."""
    shown = moment.astimezone(BERLIN)
    target = shown.replace(tzinfo=None) - back
    found = []
    for fold in (0, 1):
        candidate = target.replace(tzinfo=BERLIN, fold=fold)
        if candidate.astimezone(UTC).astimezone(BERLIN).replace(tzinfo=None) == target:
            found.append(candidate)
    same = [c for c in found if c.utcoffset() == shown.utcoffset()]
    chosen = (same or found or [None])[0]
    return None if chosen is None else chosen.astimezone(UTC)


@pytest.mark.parametrize("dimension", list(GRAINS))
def test_each_time_is_its_own_row(target: VendorTarget, dimension: str) -> None:
    rows = _run(target, select={"dimensions": [dimension], "measures": ["Revenue"]})
    got = {_moment(r[dimension.lower()]): _number(r["revenue"]) for r in rows}
    assert len(got) == len(rows)
    assert got == {moment: float(total) for moment, total in _sums(GRAINS[dimension]).items()}


#: (field, op, value, the amounts it keeps).
FILTERS = [
    ("Hour", "=", "2024-10-27T02:00:00+01:00", 4 + 128),
    ("Hour", "=", "2024-10-27 02:00:00", 2 + 4 + 128),
    ("Hour", ">=", "2024-10-27T02:00:00+01:00", 4 + 128 + 8 + 64),
    ("Hour", ">=", "2024-10-27 02:00:00", 2 + 4 + 128 + 8 + 64),
    ("Hour", "<", "2024-10-27T02:00:00+01:00", 1 + 2 + 16 + 32),
    ("At", "=", "2024-10-27T02:30:00+02:00", 2),
    ("At", "=", "2024-10-27 02:30:00", 2 + 4),
]


@pytest.mark.parametrize(("field", "op", "value", "kept"), FILTERS)
def test_a_value_with_its_offset_names_one_time(
    target: VendorTarget, field: str, op: str, value: str, kept: int
) -> None:
    """In ``where`` and in ``having``, on the time and on its hour."""
    where = _run(
        target,
        select={"measures": ["Revenue"]},
        where=[{"field": field, "op": op, "value": value}],
    )
    assert _number(where[0]["revenue"]) == kept
    having = _run(
        target,
        select={"dimensions": [field], "measures": ["Revenue"]},
        having=[{"field": field, "op": op, "value": value}],
    )
    assert sum(_number(r["revenue"]) or 0 for r in having) == kept


def test_the_prior_hour_day_and_week(target: VendorTarget) -> None:
    rows = _run(target, select={"dimensions": ["Hour"], "measures": ["Revenue", *STEPS]})
    hours = _sums("hour")
    for row in rows:
        hour = _moment(row["hour"])
        for name, (unit, count) in STEPS.items():
            step = timedelta(**{f"{unit}s": count})
            prior = hour - step if unit == "hour" else _same_clock(hour, step)
            want = hours.get(prior) if prior is not None else None
            got = _number(row[name.lower()])
            assert got == (None if want is None else float(want)), (hour, name, row)


def test_a_running_total_and_a_week_to_date(target: VendorTarget) -> None:
    """A week to date by the hour counts the weeks of Berlin's calendar."""
    rows = _run(
        target, select={"dimensions": ["Hour"], "measures": ["Revenue", "Running", "Week To Date"]}
    )
    hours = sorted(_sums("hour").items())
    for row in rows:
        hour = _moment(row["hour"])
        week = hour.astimezone(BERLIN).isocalendar()[:2]
        running = sum(total for moment, total in hours if moment <= hour)
        to_date = sum(
            total
            for moment, total in hours
            if moment <= hour and moment.astimezone(BERLIN).isocalendar()[:2] == week
        )
        assert _number(row["running"]) == running, (hour, row)
        assert _number(row["week to date"]) == to_date, (hour, row)


def test_two_facts(target: VendorTarget) -> None:
    """Each fact's rows in each of the two hours, by the region they share."""
    rows = _run(target, select={"dimensions": ["Region", "Hour"], "measures": ["Revenue"]})
    got = {(r["region"], _moment(r["hour"])): _number(r["revenue"]) for r in rows}
    want: dict[tuple[str, datetime], float] = defaultdict(float)
    for _, region, at, amount in ROWS:
        want[(region, _start(datetime.fromisoformat(at).replace(tzinfo=UTC), "hour"))] += amount
    assert got == dict(want)
    rows = _run(target, select={"dimensions": ["Back Hour"], "measures": ["Quantity", "Revenue"]})
    got_back = {_moment(r["back hour"]): _number(r["quantity"]) for r in rows if r["back hour"]}
    assert got_back == {m: float(q) for m, q in _sums("hour", RETURNS).items()}


def test_a_federated_leg(target: VendorTarget, monkeypatch: pytest.MonkeyPatch) -> None:
    """The regions on a data source of their own, the engine itself both times:
    each leg groups by the UTC time, and so does the step combining them."""
    monkeypatch.setattr(datasource_selection, "source_timezone", lambda name, dialect: "UTC")
    store = ModelStore()
    model_id = store.load_model(_yaml(target, federated=True)).model_id
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Hour", "Region"], "measures": ["Revenue"]}}
    )
    plan = store.compile_query(model_id, query, target.dialect).federation
    assert plan is not None

    def run(leg: FederatedLeg) -> pa.Table:
        return normalize_leg(leg, pa.Table.from_pylist(target.execute(leg.sql)))

    tables = {leg.name: run(leg) for leg in plan.legs[1:]}
    fact, maps = injected_fact_leg(plan, tables, 100)
    tables.update(maps)
    tables["leg_0"] = run(fact)
    rows = combine(plan, tables, None).arrow_table.to_pylist()
    got = {(r["Region"], _moment(r["Hour"])): _number(r["Revenue"]) for r in rows}
    want: dict[tuple[str, datetime], float] = defaultdict(float)
    for _, region, at, amount in ROWS:
        want[(region, _start(datetime.fromisoformat(at).replace(tzinfo=UTC), "hour"))] += amount
    assert got == dict(want)


def test_a_case_chooses_by_the_clock_time(target: VendorTarget) -> None:
    """``CASE WHEN extract('hour', {At}) < 2 THEN {At} END`` reads the hour of
    ``{At}`` in Berlin as written: only 01:30+02:00 is before 02:00 there, though
    02:30+02:00 is at 00:30 UTC. The time it chooses is kept apart."""
    rows = _run(target, select={"dimensions": ["Early Hour"], "measures": ["Revenue"]})
    got = {
        None if r["early hour"] is None else _moment(r["early hour"]): _number(r["revenue"])
        for r in rows
    }
    early = datetime(2024, 10, 26, 23, tzinfo=UTC)  # 01:00+02:00
    assert got == {early: 1.0, None: float(sum(amount for *_, amount in ROWS) - 1)}


def test_a_coalesced_hour_grouped_by_its_clock_time(target: VendorTarget) -> None:
    """Coalesced with an hour that is grouped by its clock time, ``Hour`` is too:
    each fact's rows in Berlin's 02:00 are one row, not 02:00 and 00:00 UTC."""
    when = {"coalesce": ["Hour", "Back Clock Hour"], "as": "When"}
    rows = _run(target, select={"dimensions": [when], "measures": ["Revenue", "Quantity"]})
    got = {_clock(r["when"]): (_number(r["revenue"]), _number(r["quantity"])) for r in rows}

    def by_hour(facts: list[tuple[str, str, str, int]]) -> dict[datetime, float]:
        sums: dict[datetime, float] = defaultdict(float)
        for _, _, at, amount in facts:
            moment = datetime.fromisoformat(at).replace(tzinfo=UTC)
            sums[_clock(moment).replace(minute=0)] += amount
        return sums

    revenue, quantity = by_hour(ROWS), by_hour(RETURNS)
    assert got == {h: (revenue.get(h), quantity.get(h)) for h in {*revenue, *quantity}}


def test_an_hour_the_clocks_go_back_half_an_hour_over(target: VendorTarget) -> None:
    """Lord Howe Island's second 01:00 hour starts at 01:30, at a time the clocks
    show at the first; its hours are grouped by their clock time, so ``where`` and
    ``having`` keep the same rows. Its minutes are kept apart."""
    yaml = _lord_howe_yaml(target)
    rows = _run(target, yaml, select={"dimensions": ["Hour"], "measures": ["Revenue"]})
    got = {_clock(r["hour"], LORD_HOWE): _number(r["revenue"]) for r in rows}
    assert got == {datetime(2024, 4, 7, 1): 7.0, datetime(2024, 4, 7, 2): 8.0}
    rows = _run(target, yaml, select={"dimensions": ["Minute"], "measures": ["Revenue"]})
    got_minutes = {_moment(r["minute"]): _number(r["revenue"]) for r in rows}
    assert got_minutes == {
        datetime.fromisoformat(at).replace(second=0, tzinfo=UTC): float(amount)
        for _, _, at, amount in LORD_HOWE_ROWS
    }
    for field, value, kept in (
        ("Hour", "2024-04-07 01:00:00", 7),
        ("Minute", "2024-04-07T01:45:00+10:30", 4),
        ("Minute", "2024-04-07 01:45:00", 6),
    ):
        condition = [{"field": field, "op": "=", "value": value}]
        where = _run(target, yaml, select={"measures": ["Revenue"]}, where=condition)
        assert _number(where[0]["revenue"]) == kept, (field, value)
        having = _run(
            target, yaml, select={"dimensions": [field], "measures": ["Revenue"]}, having=condition
        )
        assert sum(_number(r["revenue"]) or 0 for r in having) == kept, (field, value)


def test_raw_rows_sort_by_their_moments(target: VendorTarget) -> None:
    """Raw rows of the column, ordered by it: by each row's moment, which the
    model keeps apart, so 02:45+02:00 comes before 02:15+01:00. Read as its
    clock time, the column put 02:15 first, a limit of one keeping the later
    moment. Distinct too, whose ordering PostgreSQL requires to be a column it
    returns ('ORDER BY expressions must appear in select list')."""
    schema = SCHEMAS.get(target.dialect, "")
    yaml = f"""
version: "1.0"
name: raw_order
settings:
  queryTimezone: Europe/Berlin
  repeatedDSTHour: separate
dataObjects:
  Events:
    code: {TABLE}_raw_order
    schema: '{schema}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: event_time, abstractType: timestamp_tz}}
"""
    moments = sorted(datetime.fromisoformat(t).replace(tzinfo=UTC) for _, t in RAW_ORDER)
    for direction, want in (("asc", moments), ("desc", moments[::-1])):
        for distinct in (False, True):
            rows = _run(
                target,
                yaml,
                select={"fields": ["Events.At"], "distinct": distinct},
                orderBy=[{"field": "Events.At", "direction": direction}],
            )
            got = [_moment(next(iter(row.values()))) for row in rows]
            assert got == want, (direction, distinct)
    first = _run(
        target,
        yaml,
        select={"fields": ["Events.At"]},
        orderBy=[{"field": "Events.At", "direction": "asc"}],
        limit=1,
    )
    assert [_moment(next(iter(row.values()))) for row in first] == moments[:1]
