# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A call's ``x-obsl-timezone`` header is the zone its query is compiled in.

Over the model's own zone, as REST's ``?timezone=`` is; without the header, the
model's ``queryTimezone``, else its ``defaultTimezone``, else UTC.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from orionbelt.service.session_manager import SessionManager
from pyarrow import flight

from ob_flight import server_execution
from ob_flight.server import OBFlightServer
from ob_flight.server_routing import _SessionRoutingFactory, timezone_from_context

_MODEL_YAML = """\
version: 1.0
name: zoned
settings: {queryTimezone: Asia/Tokyo}
dataObjects:
  Events:
    code: events
    columns:
      Event: {code: id, abstractType: string, primaryKey: true}
      At: {code: at, abstractType: timestamp_tz}
dimensions:
  Day: {dataObject: Events, column: At, resultType: timestamp_tz, timeGrain: day}
measures:
  Events: {columns: [{dataObject: Events, column: Event}], aggregation: count}
"""


class _Context:
    """A call context whose routing middleware holds what the headers said."""

    def __init__(self, model: str, timezone: str | None = None) -> None:
        self._middleware = SimpleNamespace(selected_model=model, timezone=timezone)

    def get_middleware(self, key: str) -> Any:
        return self._middleware


@pytest.fixture
def server() -> OBFlightServer:
    """A server over a SessionManager holding ``zoned``, no socket bound."""
    mgr = SessionManager()
    mgr.get_or_create_named("zoned").load_model(_MODEL_YAML)
    srv = OBFlightServer.__new__(OBFlightServer)
    srv._session_manager = mgr
    srv._default_dialect = "duckdb"
    srv._lock = threading.Lock()
    srv._cache = None
    srv._cache_config = None
    return srv


@pytest.mark.parametrize(
    ("headers", "zone"),
    [
        ({"x-obsl-timezone": ["Europe/Berlin"]}, "Europe/Berlin"),
        ({"x-obsl-timezone": [" "]}, None),
        ({}, None),
    ],
)
def test_the_header_is_read_per_call(headers: dict[str, list[str]], zone: str | None) -> None:
    middleware = _SessionRoutingFactory().start_call(MagicMock(), headers)
    assert middleware.timezone == zone
    assert timezone_from_context(SimpleNamespace(get_middleware=lambda key: middleware)) == zone


def test_without_a_context_there_is_no_header() -> None:
    assert timezone_from_context(None) is None


@pytest.mark.parametrize(
    ("header", "zone"), [(None, "Asia/Tokyo"), ("america/chicago", "America/Chicago")]
)
def test_a_query_is_compiled_in_the_header_s_zone(
    server: OBFlightServer, header: str | None, zone: str
) -> None:
    sql, *_ = server_execution.prepare_sql(
        server, 'SELECT "Day", "Events" FROM zoned', _Context("zoned", header)
    )
    assert f"""("Events"."at" AT TIME ZONE '{zone}')""" in sql


def test_an_obml_query_is_compiled_in_it_too(server: OBFlightServer) -> None:
    sql, *_ = server_execution.prepare_sql(
        server, "select:\n  dimensions: [Day]\n  measures: [Events]\n", _Context("zoned", "UTC")
    )
    assert """("Events"."at" AT TIME ZONE 'UTC')""" in sql


def test_a_zone_it_does_not_know_is_refused(server: OBFlightServer) -> None:
    with pytest.raises(flight.FlightServerError, match=r"\[INVALID_TIMEZONE\].*IANA time zone"):
        server_execution.prepare_sql(
            server, 'SELECT "Day", "Events" FROM zoned', _Context("zoned", "Mars/Base")
        )
