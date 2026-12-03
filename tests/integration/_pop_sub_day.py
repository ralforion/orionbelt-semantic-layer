# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Sub-day period-over-period: the rows, the model and the answer, in Python.

The expected values are computed here from the raw rows, bucketed and shifted
with ``datetime``, never from generated SQL. Shared by the DuckDB correctness
test and the vendor one.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

#: (id, region, time, amount). More than a year of seconds, hours without rows,
#: a month end with no such day a month before, a time before midnight, a NULL
#: region and a row without a time. Each amount is a bit of its own, so a sum
#: names the rows it adds up.
ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("e01", "north", "2025-01-30 10:00:00", 1),
    ("e02", "north", "2025-02-28 10:00:00", 2),
    ("e03", "south", "2025-03-30 23:59:59", 4),
    ("e04", "north", "2025-03-31 00:00:00", 8),
    ("e05", "north", "2025-03-31 10:00:00", 16),
    ("e06", None, "2025-03-31 10:00:01", 32),
    ("e07", "north", "2025-03-31 10:01:01", 64),
    ("e08", "south", "2025-03-31 11:00:30", 128),
    ("e09", "north", "2025-03-31 11:01:01", 256),
    ("e10", None, "2025-03-31 13:59:59", 512),
    ("e11", "north", "2025-04-01 10:00:00", 1024),
    ("e12", None, "2025-04-07 10:00:01", 2048),
    ("e13", "north", "2025-06-30 10:00:00", 4096),
    ("e14", "north", "2026-03-31 10:00:00", 8192),
    ("e15", "south", None, 16384),
    ("e16", "north", "2025-03-30 10:00:00", 32768),
]

#: For a timestamp with a time zone. All in one standard time of any zone a
#: session is likely to be in, where a month is the same shift of the wall
#: clock and of the instant.
ZONED_ROWS: list[tuple[str, str | None, str | None, int]] = [
    ("z1", "north", "2024-01-06 10:00:00", 1),
    ("z2", "north", "2024-11-06 10:00:00", 2),
    ("z3", "north", "2025-01-06 10:00:00", 4),
    ("z4", "north", "2025-01-06 11:00:00", 8),
    ("z5", "north", "2025-01-07 10:00:00", 16),
    ("z6", "north", "2025-01-13 10:00:00", 32),
    ("z7", "north", "2025-02-06 10:00:00", 64),
    ("z8", "north", "2025-02-06 10:01:00", 128),
    ("z9", "north", "2025-02-06 10:01:01", 256),
]


@dataclass(frozen=True)
class Offset:
    """One comparison: *count* *unit*s away, and the name its metrics carry."""

    count: int
    unit: str

    @property
    def name(self) -> str:
        return f"{'Plus' if self.count > 0 else 'Minus'} {abs(self.count)} {self.unit}"


_CALENDAR = [Offset(-1, unit) for unit in ("day", "week", "month", "quarter", "year")]

#: The offsets compared at each grain; the first reads the spine's own prior.
OFFSETS: dict[str, list[Offset]] = {
    "hour": [Offset(-1, "hour"), Offset(1, "hour"), Offset(-60, "minute"), *_CALENDAR],
    "minute": [Offset(-1, "minute"), Offset(-1, "hour"), Offset(-60, "second"), *_CALENDAR],
    "second": [Offset(-1, "second"), Offset(-1, "minute"), Offset(-1, "hour"), *_CALENDAR],
}

#: Offsets in hours and finer that are whole days, between days.
DAY_OFFSETS = [Offset(-24, "hour"), Offset(-1440, "minute"), Offset(604800, "second")]
OFFSETS["day"] = DAY_OFFSETS
SUB_DAY = ["hour", "minute", "second"]

_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
_MONTHS = {"month": 1, "quarter": 3, "year": 12}


def floor(value: datetime, grain: str) -> datetime:
    fields = {
        "day": ("hour", "minute", "second"),
        "hour": ("minute", "second"),
        "minute": ("second",),
        "second": (),
    }[grain]
    return value.replace(**dict.fromkeys(fields, 0))


def shift(value: datetime, offset: Offset) -> datetime:
    if offset.unit in _SECONDS:
        return value + timedelta(seconds=offset.count * _SECONDS[offset.unit])
    month = value.year * 12 + value.month - 1 + offset.count * _MONTHS[offset.unit]
    year, month = month // 12, month % 12 + 1
    return value.replace(
        year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1])
    )


def model_yaml(table: str, schema: str, grain: str, column_type: str = "timestamp") -> str:
    metrics = "".join(
        f"""
  Prior {offset.name}:
    type: period_over_period
    expression: '{{[Revenue]}}'
    periodOverPeriod: {{timeDimension: Event Time, grain: {grain}, offset: {offset.count},
      offsetGrain: {offset.unit}, comparison: previousValue}}
  Change {offset.name}:
    type: period_over_period
    expression: '{{[Events Count]}}'
    periodOverPeriod: {{timeDimension: Event Time, grain: {grain}, offset: {offset.count},
      offsetGrain: {offset.unit}, comparison: difference}}"""
        for offset in OFFSETS[grain]
    )
    return f"""
version: "1.0"
name: pop_sub_day
dataObjects:
  Events:
    code: {table}
    schema: '{schema}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      Region: {{code: region, abstractType: string}}
      Event Time: {{code: event_time, abstractType: {column_type}}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
  Region: {{dataObject: Events, column: Region, resultType: string}}
  Event Time:
    {{dataObject: Events, column: Event Time, resultType: {column_type}, timeGrain: {grain}}}
measures:
  Revenue:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
metrics:{metrics}
"""


def load(yaml_text: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def query(offsets: list[Offset], *, by_region: bool, since: str | None = None) -> QueryObject:
    body: dict[str, Any] = {
        "select": {
            "dimensions": ["Event Time", *(["Region"] if by_region else [])],
            "measures": [
                "Revenue",
                *(f"{kind} {o.name}" for o in offsets for kind in ("Prior", "Change")),
            ],
        }
    }
    if since:
        body["where"] = [{"field": "Event Time", "op": ">=", "value": since}]
    return QueryObject.model_validate(body)


#: revenue of a row -> (prior revenue, change of the count) per offset.
Answer = dict[int, list[tuple[int | None, int | None]]]


def expected(
    grain: str,
    offsets: list[Offset],
    *,
    by_region: bool,
    since: str | None = None,
    rows: list[tuple[str, str | None, str | None, int]] = ROWS,
) -> Answer:
    revenue: dict[tuple[datetime | None, str | None], int] = defaultdict(int)
    count: dict[tuple[datetime | None, str | None], int] = defaultdict(int)
    for _, region, time, amount in rows:
        period = floor(datetime.fromisoformat(time), grain) if time else None
        key = (period, region if by_region else None)
        revenue[key] += amount
        count[key] += 1
    periods = [period for period, _ in revenue if period is not None]
    first, last = min(periods), max(periods)
    answer: Answer = {}
    for (period, region), value in revenue.items():
        if since and (period is None or period < datetime.fromisoformat(since)):
            continue
        row: list[tuple[int | None, int | None]] = []
        for offset in offsets:
            prior = shift(period, offset) if period else None
            if prior is None or not first <= prior <= last:
                row.append((None, None))
                continue
            key = (prior, region)
            row.append((revenue.get(key), count[(period, region)] - count.get(key, 0)))
        answer[value] = row
    return answer


def answered(rows: list[dict[str, Any]], offsets: list[Offset]) -> Answer:
    def whole(value: Any) -> int | None:
        return None if value is None else int(Decimal(str(value)))

    got: Answer = {}
    for raw in rows:
        row = {str(k).lower(): v for k, v in raw.items()}
        key = whole(row["revenue"])
        assert key is not None and key not in got, f"a period appears twice: {row}"
        got[key] = [
            (whole(row[f"prior {o.name}".lower()]), whole(row[f"change {o.name}".lower()]))
            for o in offsets
        ]
    return got
