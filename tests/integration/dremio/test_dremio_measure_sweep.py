# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Execute every measure and metric of the commerce model against live Dremio.

For each measure and metric, run a query through the OBSL pgwire surface
directly (``localhost:15432``), which compiles to Dremio SQL and executes it
back against Dremio over Arrow Flight. This is the layer that a compile-only
or DuckDB test cannot cover: only real Dremio execution catches dialect SQL
that parses but the engine rejects.

This suite was added after two such bugs shipped undetected -- quarter-grain
period-over-period emitting an invalid ``INTERVAL '-1' QUARTER``, and a
``previousValue`` projection that Dremio miscompiled -- because nothing ever
executed the compiled Dremio SQL for the metric surface.

Opt-in via the ``dremio`` marker and run through the dedicated test stack::

    tests/integration/dremio/run.sh

which builds the stack, exports ``OBSL_MODEL_NAME=orionbelt_1_commerce`` (the
model parametrised here), runs ``pytest -m dremio``, and tears down. Skips
cleanly if psycopg is missing, pgwire is unreachable, or the served model
does not expose the commerce measures.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from tests.integration._measure_dimensions import required_dimensions
from tests.integration.dremio.conftest import OBSL_MODEL_NAME

pytestmark = pytest.mark.dremio

OBSL_PGWIRE_HOST_LOCAL = os.environ.get("OBSL_PGWIRE_HOST_LOCAL", "localhost")
OBSL_PGWIRE_PORT_LOCAL = int(os.environ.get("OBSL_PGWIRE_PORT_LOCAL", "15432"))

# The stack serves the commerce model; its measure/metric surface matches the
# committed source model, which we resolve to parametrise the sweep.
REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_MODEL_YAML = REPO_ROOT / "examples" / "orionbelt_1_commerce.yaml"

# Substrings that mean "this stack does not serve the commerce model" (wrong
# stack) — the only case the probe skips on. Anything else (a real compile or
# Dremio execution error) must surface as a failure, not a silent skip.
_MODEL_NOT_SERVED = ("not found", "does not exist", "no such", "unknown model", "no model")


def _load() -> tuple[list[tuple[str, list[str]]], dict[str, Any]]:
    """Resolve the model and return its full queryable measure namespace.

    Uses ``SemanticModel.effective_measures`` so *synthesised* row-count
    measures (``Sales Count`` etc.) are swept too, not just declared measures.
    Each measure carries the dimensions it cannot be queried without, which for
    a grain-fixed measure is its own grain. Falls back to the declared list if
    resolution is unavailable at collection.
    """
    if not SOURCE_MODEL_YAML.exists():
        return [], {}
    raw_dict = yaml.safe_load(SOURCE_MODEL_YAML.read_text()) or {}
    metrics = raw_dict.get("metrics") or {}
    try:
        raw, source_map = TrackedLoader().load(SOURCE_MODEL_YAML)
        model, result = ReferenceResolver().resolve(raw, source_map)
        if result.valid:
            return [
                (name, required_dimensions(measure))
                for name, measure in model.effective_measures.items()
            ], metrics
    except Exception:  # noqa: BLE001 -- fall back to declared measures at collection time
        pass
    return [(name, []) for name in (raw_dict.get("measures") or {})], metrics


_MEASURES, _METRICS = _load()


def _time_dimension(spec: dict[str, Any]) -> str | None:
    """The dimension a cumulative / period-over-period metric requires in SELECT."""
    return spec.get("timeDimension") or (spec.get("periodOverPeriod") or {}).get("timeDimension")


def _sql(item: str, dims: list[str]) -> str:
    cols = ", ".join(f'"{c}"' for c in [*dims, item])
    order = f" ORDER BY {', '.join(chr(34) + d + chr(34) for d in dims)}" if dims else ""
    return f"SELECT {cols} FROM model{order} LIMIT 50"


@pytest.fixture(scope="module")
def pgwire_cursor():  # type: ignore[no-untyped-def]
    """A cursor on a direct OBSL pgwire connection, or skip if unavailable."""
    psycopg = pytest.importorskip("psycopg", reason="psycopg required for the pgwire sweep")
    if not _MEASURES:
        pytest.skip(f"source model not found at {SOURCE_MODEL_YAML}")
    try:
        conn = psycopg.connect(
            host=OBSL_PGWIRE_HOST_LOCAL,
            port=OBSL_PGWIRE_PORT_LOCAL,
            user="obsl",
            password="trust",
            dbname=OBSL_MODEL_NAME,
            sslmode="disable",
            connect_timeout=10,
        )
    except Exception:  # noqa: BLE001 -- no stack up -> skip, don't fail
        endpoint = f"{OBSL_PGWIRE_HOST_LOCAL}:{OBSL_PGWIRE_PORT_LOCAL}"
        pytest.skip(f"OBSL pgwire not reachable at {endpoint}")
    with conn:
        cur = conn.cursor()
        # Probe the served model before parametrised cases run. Skip only when
        # the model is not served here (wrong stack); a real compile/execution
        # error must fail loudly rather than masquerade as a skip (that is the
        # regression coverage this suite exists to provide).
        try:
            cur.execute(_sql(_MEASURES[0][0], _MEASURES[0][1]))
            cur.fetchall()
        except Exception as exc:
            conn.rollback()
            if any(s in str(exc).lower() for s in _MODEL_NOT_SERVED):
                pytest.skip(
                    f"stack on pgwire does not serve the commerce model "
                    f"as {OBSL_MODEL_NAME!r}: {exc}"
                )
            raise
        yield cur


@pytest.mark.parametrize("measure,dims", _MEASURES, ids=[name for name, _ in _MEASURES])
def test_measure_executes_on_dremio(pgwire_cursor, measure: str, dims: list[str]) -> None:  # type: ignore[no-untyped-def]
    """Every measure must execute against live Dremio.

    As a grand total, except for a measure whose grain is fixed to a dimension
    list: that one is asked at its own grain, since a dimensionless query is a
    question it cannot answer rather than one Dremio gets wrong.
    """
    pgwire_cursor.execute(_sql(measure, dims))
    pgwire_cursor.fetchall()  # raises on a Dremio execution error


@pytest.mark.parametrize("metric", list(_METRICS.keys()))
def test_metric_executes_on_dremio(pgwire_cursor, metric: str) -> None:  # type: ignore[no-untyped-def]
    """Every metric must execute against live Dremio, with its required dimension.

    Cumulative / period-over-period metrics need their time dimension in the
    projection; derived metrics are grouped by a plain dimension.
    """
    time_dim = _time_dimension(_METRICS[metric])
    dims = [time_dim] if time_dim else ["Product Category"]
    pgwire_cursor.execute(_sql(metric, dims))
    pgwire_cursor.fetchall()  # raises on a Dremio execution error


@pytest.mark.parametrize("metric", ["YTD Sales", "Sales MoM Change"])
def test_a_time_filter_does_not_cut_the_look_back_on_dremio(pgwire_cursor, metric: str) -> None:  # type: ignore[no-untyped-def]
    """A time filter picks the months shown; the metric still reads the months
    before them, so the filtered rows equal the unfiltered query's rows for
    those months. Dremio runs the look-back CTEs only a filtered query
    compiles to."""
    select = f'SELECT "Sales Month", "Total Sales", "{metric}" FROM {OBSL_MODEL_NAME}'
    window = "\"Sales Month\" >= '2021-03-01' AND \"Sales Month\" < '2021-05-01'"
    pgwire_cursor.execute(f"{select} WHERE {window}")
    filtered = {str(row[0])[:10]: row for row in pgwire_cursor.fetchall()}
    pgwire_cursor.execute(select)
    unfiltered = {str(row[0])[:10]: row for row in pgwire_cursor.fetchall()}
    assert sorted(filtered) == ["2021-03-01", "2021-04-01"]
    for month, row in filtered.items():
        assert row == unfiltered[month], month


def test_rolling_windows_count_calendar_days_on_dremio(pgwire_cursor) -> None:  # type: ignore[no-untyped-def]
    """A 30-day window reads the 30 calendar days up to each day, not 30 rows.

    February 2021 has a day without sales (the 20th), and its windows read
    January, which the filter excludes. The expected values come from the
    daily totals of the same Dremio source, windowed here. Dremio rejects
    ``RANGE`` frames with an offset, so this runs the self-join every engine
    gets.
    """
    pgwire_cursor.execute(
        f'SELECT "Sales Date", "Total Sales" FROM {OBSL_MODEL_NAME} '
        "WHERE \"Sales Date\" >= '2021-01-01' AND \"Sales Date\" < '2021-03-01'"
    )
    daily = {str(row[0])[:10]: row[1] for row in pgwire_cursor.fetchall()}
    pgwire_cursor.execute(
        f'SELECT "Sales Date", "Peak Daily Sales 30D" FROM {OBSL_MODEL_NAME} '
        "WHERE \"Sales Date\" >= '2021-02-01' AND \"Sales Date\" < '2021-03-01'"
    )
    peaks = {str(row[0])[:10]: row[1] for row in pgwire_cursor.fetchall()}

    assert "2021-02-20" not in peaks
    assert len(peaks) == 27
    for day, peak in peaks.items():
        end = date.fromisoformat(day)
        reach = {str(end - timedelta(back)) for back in range(30)}
        assert peak == max(v for d, v in daily.items() if d in reach), day


def test_cumulative_as_of_on_dremio(pgwire_cursor) -> None:  # type: ignore[no-untyped-def]
    """Without ``Sales Month`` selected, YTD is evaluated as of one month.

    Over OBSQL there is no ``asOf``: the time filter's upper bound picks the
    month, June 2022. Each region's value equals its June row of the same
    query with the month selected, read from January past the filter's start.
    """
    window = "WHERE \"Sales Month\" >= '2022-03-01' AND \"Sales Month\" < '2022-07-01'"
    pgwire_cursor.execute(
        f'SELECT "Sales Region Name", "Sales Month", "YTD Sales" FROM {OBSL_MODEL_NAME} ' + window
    )
    june = {row[0]: row[2] for row in pgwire_cursor.fetchall() if str(row[1])[:10] == "2022-06-01"}
    pgwire_cursor.execute(
        f'SELECT "Sales Region Name", "YTD Sales" FROM {OBSL_MODEL_NAME} ' + window
    )
    tile = {row[0]: row[1] for row in pgwire_cursor.fetchall()}

    assert june
    assert tile == june
