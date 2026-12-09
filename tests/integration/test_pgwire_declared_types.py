# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""pgwire types each column as the catalog does, in text and in binary.

A BI tool learns a column's type twice: from the catalog
(``information_schema.columns``, ``pg_attribute``, a zero-row probe) and from
the query result. The catalog's ``model`` table is typed from the model, so it
said BIGINT for an integer measure, DATE for a date and DECIMAL for a decimal
dimension, while the result said FLOAT8, TIMESTAMP and FLOAT8. A float loses a
decimal's scale and its digits past about 15, the failure issue #116 fixed for
governed decimal measures only.

Each case runs through psycopg 3, which decodes every column by the OID the
server sent: text, and binary (the extended protocol, as a prepared statement
or pgjdbc reads it).
"""

from __future__ import annotations

import asyncio
import datetime
import time
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import psycopg
import pyarrow as pa
import pytest

from orionbelt.pgwire import protocol
from orionbelt.pgwire.extended import ExtendedSession
from orionbelt.pgwire.router import SemanticRouter
from orionbelt.pgwire.types import OID_BOOL
from orionbelt.service.db_executor import ExecutionResult, _arrow_result
from orionbelt.service.session_manager import SessionManager
from tests.integration.test_pgwire_psycopg3 import serve_pgwire

MODEL_YAML = """\
version: 1.0

dataObjects:
  Sales:
    code: SALES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Sale ID: {code: SALE_ID, abstractType: string, primaryKey: true}
      Sale Day: {code: SALE_DAY, abstractType: date}
      Paid: {code: PAID, abstractType: boolean}
      Amount:
        code: AMOUNT
        abstractType: decimal
        numClass: additive
        sqlPrecision: 18
        sqlScale: 2
      Qty: {code: QTY, abstractType: int, numClass: additive}
      Rate: {code: RATE, abstractType: decimal}

dimensions:
  Day: {dataObject: Sales, column: Sale Day, resultType: date}
  Flag: {dataObject: Sales, column: Paid, resultType: boolean}
  Unit Amount: {dataObject: Sales, column: Amount, resultType: decimal}
  Unit Rate: {dataObject: Sales, column: Rate, resultType: decimal}

measures:
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    aggregation: sum
    resultType: decimal
  Units:
    columns: [{dataObject: Sales, column: Qty}]
    aggregation: sum
    resultType: int
"""

COLUMNS = ["Day", "Flag", "Unit Amount", "Units", "Revenue"]
QUERY = "SELECT " + ", ".join(f'"{c}"' for c in COLUMNS) + " FROM commerce"

#: The OID each column is sent as, the one the catalog's pg_attribute names.
OIDS = {"Day": 1082, "Flag": 16, "Unit Amount": 1700, "Units": 20, "Revenue": 1700}
DAY = datetime.date(2026, 12, 1)
ROW = (DAY, True, Decimal("93680675.29"), 3, Decimal("93680675.39"))


def _table(**columns: pa.Array) -> pa.Table:
    """One row in the query's column order, as a driver returns it."""
    typed = {
        "Day": pa.array([DAY], pa.date32()),
        "Flag": pa.array([True]),
        "Unit Amount": pa.array([Decimal("93680675.29")], pa.decimal128(18, 2)),
        "Units": pa.array([3], pa.int64()),
        "Revenue": pa.array([Decimal("93680675.39")], pa.decimal128(18, 2)),
    }
    typed.update(columns)
    return pa.table(typed)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, dict[str, pa.Table]]]:
    """The server's port, and the table its warehouse answers with."""
    answer = {"table": _table()}

    def execute(sql: str, **kwargs: Any) -> ExecutionResult:
        # A statement is described from a run of its shape with LIMIT 0: the
        # same columns, no rows.
        table = answer["table"]
        if "LIMIT 0" in sql:
            table = table.slice(0, 0)
        return _arrow_result(table, time.monotonic(), tz=kwargs.get("tz"))

    for _, port in serve_pgwire(monkeypatch, MODEL_YAML, execute):
        yield port, answer


def _query(port: int, *, binary: bool) -> tuple[list[int], list[tuple[Any, ...]]]:
    dsn = f"host=127.0.0.1 port={port} user=obsl dbname=commerce"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cursor:
        cursor.execute(QUERY, binary=binary)
        oids = [d.type_code for d in cursor.description or []]
        return oids, cursor.fetchall()


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_each_column_is_the_type_the_catalog_names(
    served: tuple[int, dict[str, pa.Table]], binary: bool
) -> None:
    port, _ = served
    oids, rows = _query(port, binary=binary)

    assert dict(zip(COLUMNS, oids, strict=True)) == OIDS
    assert rows == [ROW]
    assert [type(v) for v in rows[0]] == [datetime.date, bool, Decimal, int, Decimal]


def test_the_catalog_and_a_zero_row_probe_say_the_same(
    served: tuple[int, dict[str, pa.Table]],
) -> None:
    """The three places a BI tool reads a type agree with the result."""
    port, _ = served
    dsn = f"host=127.0.0.1 port={port} user=obsl dbname=commerce"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cursor:
        cursor.execute('SELECT * FROM "commerce"."model" WHERE 1=0')
        probed = {d.name: d.type_code for d in cursor.description or []}
        cursor.execute(
            "SELECT a.attname, a.atttypid FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'commerce' AND c.relname = 'model'"
        )
        attributes = {name: int(oid) for name, oid in cursor.fetchall()}

    assert {name: probed[name] for name in COLUMNS} == OIDS
    assert {name: attributes[name] for name in COLUMNS} == OIDS


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_a_total_past_int8_is_sent_as_numeric(
    served: tuple[int, dict[str, pa.Table]], binary: bool
) -> None:
    """ClickHouse sums an integer in Decimal(38, 0), so a total past INT8 is
    exact (#338); sent as INT8 it could not be decoded."""
    port, answer = served
    total = Decimal(2**63 + 5)
    answer["table"] = _table(Units=pa.array([total], pa.decimal128(38, 0)))

    oids, rows = _query(port, binary=binary)

    assert oids[COLUMNS.index("Units")] == 1700
    assert rows[0][COLUMNS.index("Units")] == total


def test_a_date_holding_a_time_of_day_stays_a_timestamp(
    served: tuple[int, dict[str, pa.Table]],
) -> None:
    port, answer = served
    moment = datetime.datetime(2026, 12, 1, 13, 45)
    answer["table"] = _table(Day=pa.array([moment], pa.timestamp("us")))

    oids, rows = _query(port, binary=True)

    assert oids[COLUMNS.index("Day")] == 1114
    assert rows[0][COLUMNS.index("Day")] == moment


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_a_decimal_without_a_declared_width_keeps_every_digit(
    served: tuple[int, dict[str, pa.Table]], binary: bool
) -> None:
    """The catalog's default width, NUMERIC(38, 10), rounded 0.000000000012
    to 0.0000000000; the result's own width keeps it."""
    port, answer = served
    tiny = Decimal("0.000000000012")
    answer["table"] = pa.table({"Unit Rate": pa.array([tiny], pa.decimal128(18, 12))})
    dsn = f"host=127.0.0.1 port={port} user=obsl dbname=commerce"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cursor:
        cursor.execute('SELECT "Unit Rate" FROM commerce', binary=binary)
        (column,) = cursor.description or []
        rows = cursor.fetchall()

    assert column.type_code == 1700
    assert (column.precision, column.scale) == (18, 12)
    assert rows == [(tiny,)]


def test_a_declared_width_pads_but_never_rounds(
    served: tuple[int, dict[str, pa.Table]],
) -> None:
    """A value with more digits than its declared scale is sent as the engine
    answered it."""
    port, answer = served
    answer["table"] = _table(**{"Unit Amount": pa.array([Decimal("1.2345")], pa.decimal128(18, 4))})

    _, rows = _query(port, binary=True)

    assert rows[0][COLUMNS.index("Unit Amount")] == Decimal("1.2345")


PREPARED = QUERY + ' WHERE "Flag" = $1'


def _frames(blob: bytes) -> list[tuple[bytes, bytes]]:
    """``(type, payload)`` of each backend message in *blob*."""
    frames, pos = [], 0
    while pos < len(blob):
        kind, size = blob[pos : pos + 1], int.from_bytes(blob[pos + 1 : pos + 5], "big")
        frames.append((kind, blob[pos + 5 : pos + 1 + size]))
        pos += 1 + size
    return frames


def _described_oids(payload: bytes) -> list[int]:
    """The type OID of each column of a RowDescription's *payload*."""
    count, pos, oids = int.from_bytes(payload[:2], "big"), 2, []
    for _ in range(count):
        pos = payload.index(b"\x00", pos) + 1  # the column name
        oids.append(int.from_bytes(payload[pos + 6 : pos + 10], "big"))
        pos += 18
    return oids


@pytest.mark.parametrize(
    ("case", "column", "oid"),
    [
        ("typed as declared", "Units", 20),
        ("a total past int8", "Units", 1700),
        ("a date holding a time of day", "Day", 1114),
        ("an unsigned 64-bit total", "Units", 1700),
    ],
)
def test_a_prepared_statement_keeps_the_type_it_was_described_with(
    monkeypatch: pytest.MonkeyPatch, case: str, column: str, oid: int
) -> None:
    """Described before it is bound, as pgjdbc's server-prepared statements
    are, from a run with no rows (LIMIT 0); then executed with them. A type
    chosen from the values changed between the two, and the execution was
    refused: "cached plan must not change result type"."""
    tables = {
        "typed as declared": _table(),
        "a total past int8": _table(Units=pa.array([Decimal(2**63 + 5)], pa.decimal128(38, 0))),
        "a date holding a time of day": _table(
            Day=pa.array([datetime.datetime(2026, 12, 1, 13, 45)], pa.timestamp("us"))
        ),
        "an unsigned 64-bit total": _table(Units=pa.array([2**63 + 5], pa.uint64())),
    }
    table = tables[case]

    def execute(sql: str, **kwargs: Any) -> ExecutionResult:
        shaped = table.slice(0, 0) if "LIMIT 0" in sql else table
        return _arrow_result(shaped, time.monotonic(), tz=kwargs.get("tz"))

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", execute)
    manager = SessionManager()
    manager.get_or_create_named("commerce").load_model(MODEL_YAML)
    session = ExtendedSession(
        handler=SemanticRouter(session_manager=manager, default_dialect="duckdb").handle,
        database="commerce",
    )

    async def run() -> tuple[bytes, bytes]:
        await session.parse(protocol.ParseMessage("s1", PREPARED, (OID_BOOL,)))
        described = await session.describe(protocol.DescribeMessage(target=b"S", name="s1"))
        await session.bind(protocol.BindMessage("", "s1", (), (b"t",), (1,)))
        return described, session.execute(protocol.ExecuteMessage(portal_name="", max_rows=0))

    described, executed = asyncio.run(run())

    assert _described_oids(dict(_frames(described))[b"T"])[COLUMNS.index(column)] == oid
    kinds = [kind for kind, _ in _frames(executed)]
    assert b"E" not in kinds, _frames(executed)
    assert kinds.count(b"D") == 1


def test_an_oracle_date_is_described_and_sent_as_a_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oracle's driver returns a date as a timestamp at its midnight. Read back
    as the date by its type alone, the statement described from the run with
    no rows is a ``date``, and so is the run with them."""
    midnight = _table(Day=pa.array([datetime.datetime(2026, 12, 1)], pa.timestamp("us")))

    def execute(sql: str, **kwargs: Any) -> ExecutionResult:
        shaped = midnight.slice(0, 0) if "LIMIT 0" in sql else midnight
        result = _arrow_result(shaped, time.monotonic(), tz=kwargs.get("tz"))
        result.dates_as_timestamps = True
        return result

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", execute)
    manager = SessionManager()
    manager.get_or_create_named("commerce").load_model(MODEL_YAML)
    session = ExtendedSession(
        handler=SemanticRouter(session_manager=manager, default_dialect="duckdb").handle,
        database="commerce",
    )

    async def run() -> tuple[bytes, bytes]:
        await session.parse(protocol.ParseMessage("s1", PREPARED, (OID_BOOL,)))
        described = await session.describe(protocol.DescribeMessage(target=b"S", name="s1"))
        await session.bind(protocol.BindMessage("", "s1", (), (b"t",), (1,)))
        return described, session.execute(protocol.ExecuteMessage(portal_name="", max_rows=0))

    described, executed = asyncio.run(run())

    assert _described_oids(dict(_frames(described))[b"T"])[COLUMNS.index("Day")] == 1082
    kinds = [kind for kind, _ in _frames(executed)]
    assert b"E" not in kinds, _frames(executed)
    assert kinds.count(b"D") == 1


@pytest.mark.parametrize(
    ("arrow_type", "value", "oid"),
    [
        (pa.uint64(), 2**64 - 1, 1700),
        (pa.uint64(), 2**63, 1700),
        (pa.uint64(), 0, 1700),
        (pa.int64(), 2**63 - 1, 20),
        (pa.int64(), -(2**63), 20),
        (pa.uint32(), 2**32 - 1, 20),
        (pa.int32(), -(2**31), 20),
    ],
)
@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_an_integer_is_sent_as_a_type_that_holds_its_range(
    served: tuple[int, dict[str, pa.Table]],
    arrow_type: pa.DataType,
    value: int,
    oid: int,
    binary: bool,
) -> None:
    """By its type, at the edges of each range: a UBIGINT past 2**63 is no
    INT8, so an unsigned 64-bit column is NUMERIC, also where its values fit."""
    port, answer = served
    answer["table"] = _table(Units=pa.array([value], arrow_type))

    oids, rows = _query(port, binary=binary)

    assert oids[COLUMNS.index("Units")] == oid
    assert rows[0][COLUMNS.index("Units")] == value


def _data_row_texts(payload: bytes) -> list[bytes | None]:
    """The values of a DataRow's *payload*, as the bytes sent."""
    count, pos, values = int.from_bytes(payload[:2], "big"), 2, []
    for _ in range(count):
        size = int.from_bytes(payload[pos : pos + 4], "big", signed=True)
        pos += 4
        values.append(None if size < 0 else payload[pos : pos + size])
        pos += max(size, 0)
    return values


@pytest.mark.parametrize(
    "day",
    [
        datetime.datetime(2026, 12, 1, 13, 45),
        datetime.datetime(2026, 12, 1, 13, 45, tzinfo=datetime.UTC),
    ],
    ids=["naive", "aware"],
)
def test_a_timestamp_goes_out_in_postgres_text(
    monkeypatch: pytest.MonkeyPatch, day: datetime.datetime
) -> None:
    """The executor's rows carry a time as JSON's ISO text, which went out as
    ``2026-12-01T13:45:00Z``; pgjdbc, the driver of DBeaver and Tableau,
    refused it: "Bad value for type timestamp". The bytes are checked, since
    psycopg reads either."""
    table = _table(Day=pa.array([day], pa.timestamp("us", tz=day.tzinfo and "UTC")))

    def execute(sql: str, **kwargs: Any) -> ExecutionResult:
        return _arrow_result(table, time.monotonic(), tz=kwargs.get("tz"))

    monkeypatch.setattr("orionbelt.pgwire.router.execute_sql", execute)
    manager = SessionManager()
    manager.get_or_create_named("commerce").load_model(MODEL_YAML)
    handle = SemanticRouter(session_manager=manager, default_dialect="duckdb").handle

    reply = asyncio.run(handle(QUERY, "commerce"))

    (row,) = [payload for kind, payload in _frames(reply) if kind == b"D"]
    assert _data_row_texts(row)[COLUMNS.index("Day")] == b"2026-12-01 13:45:00"
