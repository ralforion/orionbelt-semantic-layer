"""Period-over-period by the hour, the minute and the second, on every engine.

The rows span more than a year, so at second grain the periods number past what
any engine's generated spine holds. Each grain is compared at every offset,
past a time filter and by a NULL group, and over the engine's other timestamp
type where it has one.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from tests.integration._pop_sub_day import (
    DAY_OFFSETS,
    OFFSETS,
    ROWS,
    SUB_DAY,
    ZONED_ROWS,
    Offset,
    answered,
    expected,
    floor,
    load,
    model_yaml,
    query,
)

from .conftest import VendorTarget
from .test_fill_exec import TIMESTAMP
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

#: The engine's other timestamp: with a time zone, or of another width.
OTHER_TIMESTAMP = {
    "duckdb": "TIMESTAMPTZ",
    "postgres": "TIMESTAMPTZ",
    "clickhouse": "Nullable(DateTime64(3))",
    "snowflake": "TIMESTAMP_TZ",
    "bigquery": "TIMESTAMP",
    "databricks": "TIMESTAMP",
}
VENDORS = [
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "bigquery",
    "snowflake",
    "databricks",
    "dremio",
]


@pytest.fixture(params=VENDORS)
def target(request: pytest.FixtureRequest) -> VendorTarget:
    return request.getfixturevalue(f"vendor_{request.param}")


def _prepare(target: VendorTarget, table: str, timestamp: int | str, rows: list[Any]) -> None:
    _create(
        target, table, [("id", 0), ("region", 0), ("event_time", timestamp), ("amount", 1)], rows
    )


def _run(target: VendorTarget, table: str, grain: str, **asked: Any) -> list[dict[str, Any]]:
    model = load(model_yaml(table, SCHEMAS.get(target.dialect, ""), grain))
    sql = CompilationPipeline().compile(query(**asked), model, target.dialect).sql
    return target.execute(sql)


@pytest.mark.parametrize("grain", SUB_DAY)
@pytest.mark.parametrize("by_region", [False, True], ids=["total", "by_region"])
def test_every_offset(target: VendorTarget, grain: str, by_region: bool) -> None:
    _prepare(target, "pop_sub_day", TIMESTAMP[target.dialect], ROWS)
    offsets = OFFSETS[grain]
    rows = _run(target, "pop_sub_day", grain, offsets=offsets, by_region=by_region)
    assert answered(rows, offsets) == expected(grain, offsets, by_region=by_region)


@pytest.mark.parametrize("grain", SUB_DAY)
def test_a_calendar_offset_read_from_the_spine(target: VendorTarget, grain: str) -> None:
    _prepare(target, "pop_sub_day", TIMESTAMP[target.dialect], ROWS)
    offsets = OFFSETS[grain][::-1]
    rows = _run(target, "pop_sub_day", grain, offsets=offsets, by_region=False)
    assert answered(rows, offsets) == expected(grain, offsets, by_region=False)


@pytest.mark.parametrize("grain", SUB_DAY)
def test_the_prior_period_past_a_time_filter(target: VendorTarget, grain: str) -> None:
    _prepare(target, "pop_sub_day", TIMESTAMP[target.dialect], ROWS)
    asked = {"offsets": OFFSETS[grain], "by_region": True, "since": "2025-03-31 10:00:00"}
    rows = _run(target, "pop_sub_day", grain, **asked)
    assert answered(rows, OFFSETS[grain]) == expected(grain, **asked)


@pytest.mark.parametrize("grain", SUB_DAY)
def test_the_period_shown_keeps_its_time(target: VendorTarget, grain: str) -> None:
    _prepare(target, "pop_sub_day", TIMESTAMP[target.dialect], ROWS)
    rows = _run(target, "pop_sub_day", grain, offsets=OFFSETS[grain][:1], by_region=False)
    shown = [{str(k).lower(): v for k, v in row.items()}["event time"] for row in rows]
    assert {str(value)[:19].replace("T", " ") for value in shown if value is not None} == {
        str(floor(datetime.fromisoformat(time), grain)) for _, _, time, _ in ROWS if time
    }


@pytest.mark.parametrize("grain", SUB_DAY)
def test_the_engine_s_other_timestamp_type(target: VendorTarget, grain: str) -> None:
    timestamp = OTHER_TIMESTAMP.get(target.dialect)
    if timestamp is None:
        pytest.skip(f"{target.dialect} has one timestamp type")
    _prepare(target, "pop_sub_day_tz", timestamp, ZONED_ROWS)
    for offsets in (OFFSETS[grain], OFFSETS[grain][::-1]):
        got = _run(target, "pop_sub_day_tz", grain, offsets=offsets, by_region=False)
        assert answered(got, offsets) == expected(grain, offsets, by_region=False, rows=ZONED_ROWS)


@pytest.mark.parametrize("offset", DAY_OFFSETS, ids=lambda o: o.unit)
@pytest.mark.parametrize("column_type", ["date", "timestamp"])
def test_an_offset_in_hours_between_days(
    target: VendorTarget, column_type: str, offset: Offset, request: pytest.FixtureRequest
) -> None:
    if (target.dialect, column_type) == ("bigquery", "timestamp"):
        # Not the hours: an offset of a day fails there too.
        reason = "BigQuery's date spine takes no timestamp column, at any grain"
        request.applymarker(pytest.mark.xfail(reason=reason, strict=True))
    timestamp = 3 if column_type == "date" else TIMESTAMP[target.dialect]
    if column_type == "date" and target.dialect == "clickhouse":
        timestamp = "Nullable(Date)"
    rows = [(i, r, t[:10] if t and column_type == "date" else t, a) for i, r, t, a in ROWS]
    table = f"pop_sub_day_{column_type}"
    _prepare(target, table, timestamp, rows)
    offsets = [offset, *(o for o in DAY_OFFSETS if o != offset)]
    model = load(model_yaml(table, SCHEMAS.get(target.dialect, ""), "day", column_type))
    asked = query(offsets, by_region=True)
    got = target.execute(CompilationPipeline().compile(asked, model, target.dialect).sql)
    assert answered(got, offsets) == expected("day", offsets, by_region=True)
