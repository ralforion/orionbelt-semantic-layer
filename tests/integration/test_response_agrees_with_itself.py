# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A query response's data agrees with its own metadata, or says it does not.

From 2.27.0 to 3.3.0, ``format=arrow`` on Postgres sent every NUMERIC as text
while the same response's column metadata called it ``decimal(18, 2)``. Every
test passed: the JSON rows were right, the values were exact, and nothing
compared the type the data has with the type the metadata names.

This compares them, on every REST delivery (JSON and Arrow, a miss and the hit
it fills), for a driver table shaped like each engine's known quirk and for one
shaped like a bug nobody has found yet. A column whose data is not the kind its
metadata names must be named by a ``DECLARED_TYPE_NOT_APPLIED`` warning. CI has
no Postgres, so the tables are built here, the way each driver builds them.
"""

from __future__ import annotations

import datetime
import time
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pyarrow as pa
import pytest
from httpx import ASGITransport, AsyncClient

from orionbelt.api.app import create_app
from orionbelt.api.deps import CacheRuntimeConfig, init_session_manager, reset_session_manager
from orionbelt.cache.file import FileCache
from orionbelt.service.db_executor import ExecutionResult, _arrow_result
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings
from tests.integration.test_cache_endpoints import _decode_frame

MODEL_YAML = """\
version: 1.0

dataObjects:
  Sales:
    code: SALES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Sale ID: {code: SALE_ID, abstractType: string, primaryKey: true}
      Country: {code: COUNTRY, abstractType: string}
      Day: {code: SALE_DAY, abstractType: date}
      Flag: {code: FLAG, abstractType: boolean}
      Amount: {code: AMOUNT, abstractType: decimal, numClass: additive}
      Qty: {code: QTY, abstractType: int, numClass: additive}

dimensions:
  Sale Country: {dataObject: Sales, column: Country, resultType: string}
  Sale Day: {dataObject: Sales, column: Day, resultType: date}
  Sale Flag: {dataObject: Sales, column: Flag, resultType: boolean}

measures:
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: decimal
    aggregation: sum
  Units:
    columns: [{dataObject: Sales, column: Qty}]
    resultType: int
    aggregation: sum
"""

QUERY = {
    "select": {
        "dimensions": ["Sale Country", "Sale Day", "Sale Flag"],
        "measures": ["Revenue", "Units"],
    }
}

DAYS = [datetime.date(2026, 12, 1), datetime.date(2026, 12, 2)]


def _driver_table(**columns: pa.Array) -> pa.Table:
    """Two rows in the query's column order, typed as declared unless overridden."""
    typed = {
        "Sale Country": pa.array(["DE", "FR"]),
        "Sale Day": pa.array(DAYS, pa.date32()),
        "Sale Flag": pa.array([True, False]),
        "Revenue": pa.array([Decimal("93680675.29"), Decimal("0.10")], pa.decimal128(18, 2)),
        "Units": pa.array([3, 4], pa.int64()),
    }
    typed.update(columns)
    return pa.table(typed)


#: A driver table per engine quirk, and whether the response must warn.
DRIVER_TABLES: dict[str, tuple[Callable[[], pa.Table], set[str]]] = {
    "typed as declared": (_driver_table, set()),
    # A NUMERIC with no width: the one ob_postgres leaves as ADBC's text.
    "postgres numeric without a width": (
        lambda: _driver_table(
            Revenue=pa.array(["93680675.29", "0.10"]).cast(
                pa.opaque(pa.string(), "numeric", "PostgreSQL")
            )
        ),
        set(),
    ),
    "mysql boolean as an integer": (
        lambda: _driver_table(**{"Sale Flag": pa.array([1, 0], pa.int64())}),
        set(),
    ),
    "dremio date64": (
        lambda: _driver_table(**{"Sale Day": pa.array(DAYS, pa.date64())}),
        set(),
    ),
    # The next bug: a declared number that some driver hands over as text.
    "a number that arrives as text": (
        lambda: _driver_table(Units=pa.array(["3", "4"])),
        {"Units"},
    ),
}


def _arrow_kind(arrow_type: pa.DataType) -> str:
    storage = getattr(arrow_type, "storage_type", arrow_type)
    if pa.types.is_boolean(storage):
        return "boolean"
    if pa.types.is_integer(storage) or pa.types.is_floating(storage):
        return "number"
    if pa.types.is_decimal(storage):
        return "number"
    if pa.types.is_date(storage) or pa.types.is_timestamp(storage):
        return "time"
    if pa.types.is_string(storage) or pa.types.is_large_string(storage):
        return "text"
    raise AssertionError(f"no kind for {arrow_type}: extend this test")


def _metadata_kind(type_name: str) -> str:
    name = type_name.lower()
    if name == "string":
        return "text"
    if name == "boolean":
        return "boolean"
    if name in ("date", "datetime") or name.startswith("timestamp"):
        return "time"
    if name in ("number", "int", "float") or name.startswith("decimal"):
        return "number"
    raise AssertionError(f"no kind for metadata type {type_name!r}: extend this test")


def _warned(body: dict[str, Any]) -> set[str]:
    return {
        w["context"]["column"]
        for w in body.get("warnings") or []
        if w.get("code") == "DECLARED_TYPE_NOT_APPLIED"
    }


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    cache = FileCache(
        cache_dir=str(tmp_path),
        max_value_bytes=10 * 1024 * 1024,
        max_disk_bytes=50 * 1024 * 1024,
        max_ttl_seconds=3600,
        sweep_interval_seconds=3600,
    )
    settings = Settings(session_ttl_seconds=3600, session_cleanup_interval=9999)
    app = create_app(settings=settings)
    init_session_manager(
        SessionManager(ttl_seconds=3600, cleanup_interval=9999),
        query_execute_enabled=True,
        db_vendor="duckdb",
        cache=cache,
        cache_config=CacheRuntimeConfig(
            backend="file",
            min_ttl_seconds=1,
            max_ttl_seconds=3600,
            unknown_policy="default_ttl",
            unknown_default_ttl_seconds=300,
            heartbeat_auth_token="test-token",
        ),
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        await cache.shutdown()
        reset_session_manager()


async def _deliveries(
    client: AsyncClient,
    table: pa.Table,
    model_yaml: str = MODEL_YAML,
    query: dict[str, Any] = QUERY,
) -> dict[str, dict[str, Any]]:
    """Every REST delivery of the query: JSON and Arrow, each a miss then a hit.

    Each format runs in a session of its own, so its first call is a miss.
    """

    def execute_sql(*_: Any, **kwargs: Any) -> ExecutionResult:
        return _arrow_result(table, time.monotonic(), tz=kwargs.get("tz"))

    out: dict[str, dict[str, Any]] = {}
    with patch("orionbelt.api.query_cache.execute_sql", side_effect=execute_sql):
        for fmt in ("json", "arrow"):
            # A model of its own per format, so the cache key differs and the
            # first call of each format is a miss.
            sid = (await client.post("/v1/sessions")).json()["session_id"]
            yaml = model_yaml + f"\n# {fmt}\n"
            load = await client.post(f"/v1/sessions/{sid}/models", json={"model_yaml": yaml})
            assert load.status_code in (200, 201), load.text
            body = {"model_id": load.json()["model_id"], "query": query, "dialect": "duckdb"}
            suffix = "?format=arrow" if fmt == "arrow" else ""
            for call in ("miss", "hit"):
                resp = await client.post(f"/v1/sessions/{sid}/query/execute{suffix}", json=body)
                assert resp.status_code == 200, resp.text
                if fmt == "arrow":
                    meta, data = _decode_frame(resp.content)
                    meta["_arrow"] = data
                else:
                    meta = resp.json()
                assert meta["cached"] is (call == "hit"), (fmt, call)
                out[f"{fmt} {call}"] = meta
    return out


@pytest.mark.parametrize("engine", list(DRIVER_TABLES))
async def test_the_data_is_the_kind_its_metadata_names(
    client: AsyncClient, engine: str, tmp_path: Path
) -> None:
    make_table, must_warn = DRIVER_TABLES[engine]
    deliveries = await _deliveries(client, make_table())

    for delivery, meta in deliveries.items():
        warned = _warned(meta)
        assert warned == must_warn, (engine, delivery, meta.get("warnings"))
        if "_arrow" not in meta:
            continue
        data: pa.Table = meta["_arrow"]
        named = {c["name"]: c["type"] for c in meta["columns"]}
        for field in data.schema:
            if field.name in warned:
                continue
            assert _arrow_kind(field.type) == _metadata_kind(named[field.name]), (
                f"{engine}, {delivery}: '{field.name}' is {field.type} in the data "
                f"but '{named[field.name]}' in the response's own metadata"
            )


@pytest.mark.parametrize("engine", list(DRIVER_TABLES))
async def test_every_delivery_names_the_same_types(client: AsyncClient, engine: str) -> None:
    """JSON and Arrow, miss and hit: one result, one set of column types."""
    make_table, _ = DRIVER_TABLES[engine]
    deliveries = await _deliveries(client, make_table())

    named = {
        delivery: [(c["name"], c["type"]) for c in meta["columns"]]
        for delivery, meta in deliveries.items()
    }
    assert len({tuple(v) for v in named.values()}) == 1, (engine, named)
    arrow = {
        delivery: meta["_arrow"].schema for delivery, meta in deliveries.items() if "_arrow" in meta
    }
    assert arrow["arrow miss"].equals(arrow["arrow hit"]), (engine, arrow)


async def test_a_declared_decimal_reaches_arrow_as_a_decimal(client: AsyncClient) -> None:
    """The case that went unnoticed: the column, exactly, on the Arrow surface."""
    make_table, _ = DRIVER_TABLES["postgres numeric without a width"]
    deliveries = await _deliveries(client, make_table())

    for delivery in ("arrow miss", "arrow hit"):
        revenue = deliveries[delivery]["_arrow"].column("Revenue")
        assert pa.types.is_decimal(revenue.type), (delivery, revenue.type)
        assert revenue.to_pylist() == [Decimal("93680675.29"), Decimal("0.10")]


#: Declares no boolean, date or decimal, so a raw-arrow cache hit ships the
#: stored blob undecoded (``reconciliation_possible`` is false for it).
NUMBERS_ONLY_YAML = """\
version: 1.0

dataObjects:
  Sales:
    code: SALES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Sale ID: {code: SALE_ID, abstractType: string, primaryKey: true}
      Country: {code: COUNTRY, abstractType: string}
      Sold At: {code: SOLD_AT, abstractType: timestamp}
      Qty: {code: QTY, abstractType: int, numClass: additive}
      Price: {code: PRICE, abstractType: float, numClass: additive}

dimensions:
  Sale Country: {dataObject: Sales, column: Country, resultType: string}

measures:
  Units:
    columns: [{dataObject: Sales, column: Qty}]
    resultType: int
    aggregation: sum
  Avg Price:
    columns: [{dataObject: Sales, column: Price}]
    resultType: float
    aggregation: avg
"""


async def test_an_undecoded_cache_hit_warns_as_its_miss_did(client: AsyncClient) -> None:
    """The raw-arrow hit of a model with only text, integer, float and
    timestamp declarations ships the blob without decoding it, and dropped the
    warning its miss gave for an integer that arrived as text."""
    table = pa.table(
        {
            "Sale Country": pa.array(["DE", "FR"]),
            "Units": pa.array(["3", "4"]),
            "Avg Price": pa.array([1.5, 2.5]),
        }
    )
    query = {"select": {"dimensions": ["Sale Country"], "measures": ["Units", "Avg Price"]}}

    decode = "orionbelt.cache.result_codec.decode_data"
    with patch(decode, side_effect=AssertionError("the raw-arrow hit decoded the blob")):
        deliveries = await _deliveries(client, table, NUMBERS_ONLY_YAML, query)

    for delivery, meta in deliveries.items():
        assert _warned(meta) == {"Units"}, (delivery, meta.get("warnings"))
