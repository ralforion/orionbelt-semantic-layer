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

import datetime
import time
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import psycopg
import pyarrow as pa
import pytest

from orionbelt.service.db_executor import ExecutionResult, _arrow_result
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

dimensions:
  Day: {dataObject: Sales, column: Sale Day, resultType: date}
  Flag: {dataObject: Sales, column: Paid, resultType: boolean}
  Unit Amount: {dataObject: Sales, column: Amount, resultType: decimal}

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
        return _arrow_result(answer["table"], time.monotonic(), tz=kwargs.get("tz"))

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
