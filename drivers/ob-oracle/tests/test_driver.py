# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Unit tests for the ob-oracle DB-API 2.0 driver.

python-oracledb is mocked: no live Oracle is needed. A mocked connection's
``fetch_df_batches`` yields ``pyarrow`` tables, which carry the same Arrow
stream interface as python-oracledb's ``DataFrame``.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pytest

import ob_oracle
from ob_oracle.connection import Connection
from ob_oracle.cursor import Cursor, returns_rows
from ob_oracle.exceptions import DataError, NotSupportedError, ProgrammingError
from ob_oracle.type_codes import DATETIME, NUMBER, STRING


def _native(*results: list[pa.Table], version: str = "23.26.4.0.0") -> MagicMock:
    """A mocked python-oracledb connection whose queries yield *results* in turn,
    each a list of batches."""
    native = MagicMock()
    native.version = version
    native.autocommit = False
    pending = list(results)
    native.closed_generators = []

    def fetch_df_batches(sql: str, parameters: Any = None, **kwargs: Any) -> Iterator[pa.Table]:
        native.last_fetch = (sql, parameters, kwargs)
        batches = pending.pop(0)

        def generate() -> Iterator[pa.Table]:
            try:
                yield from batches
            finally:
                native.closed_generators.append(sql)

        return generate()

    native.fetch_df_batches.side_effect = fetch_df_batches
    return native


def _batch(**columns: pa.Array) -> pa.Table:
    return pa.table(columns)


def _cursor(native: MagicMock) -> Cursor:
    return Connection(native).cursor()


# ---------------------------------------------------------------------------
# Module
# ---------------------------------------------------------------------------


def test_pep249_module_constants() -> None:
    assert ob_oracle.apilevel == "2.0"
    assert ob_oracle.paramstyle == "named"
    assert ob_oracle.threadsafety == 1


class TestConnect:
    def _connect(self, native: MagicMock | None = None, **kwargs: Any) -> MagicMock:
        native = native or _native()
        with patch("ob_oracle.oracledb.connect", return_value=native) as connect:
            ob_oracle.connect(**kwargs)
        return connect

    def test_host_port_and_service_name(self) -> None:
        connect = self._connect(host="db", port=1522, service_name="FREEPDB1", user="u")
        assert connect.call_args.kwargs == {
            "dsn": None,
            "user": "u",
            "password": None,
            "host": "db",
            "port": 1522,
            "service_name": "FREEPDB1",
        }

    def test_a_dsn_replaces_host_port_and_service_name(self) -> None:
        connect = self._connect(dsn="db:1521/FREEPDB1", host="ignored")
        assert connect.call_args.kwargs["dsn"] == "db:1521/FREEPDB1"
        assert "host" not in connect.call_args.kwargs

    def test_client_name_is_the_program_and_an_option_wins(self) -> None:
        assert self._connect(client_name="obsl/3").call_args.kwargs["program"] == "obsl/3"
        connect = self._connect(client_name="obsl/3", options={"program": "mine"})
        assert connect.call_args.kwargs["program"] == "mine"

    def test_every_session_reads_text_and_numbers_the_same_way(self) -> None:
        native = _native()
        self._connect(native)
        statements = [c.args[0] for c in native.cursor.return_value.execute.call_args_list]
        assert statements == [ob_oracle.SESSION_SETTINGS]
        for setting in (
            "NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'",
            "NLS_NUMERIC_CHARACTERS = '.,'",
            "NLS_SORT = BINARY",
            "NLS_COMP = BINARY",
        ):
            assert setting in ob_oracle.SESSION_SETTINGS

    def test_schema_and_read_only(self) -> None:
        native = _native()
        self._connect(native, schema='my"schema', read_only=True)
        statements = [c.args[0] for c in native.cursor.return_value.execute.call_args_list]
        assert statements[1:] == [
            'ALTER SESSION SET CURRENT_SCHEMA = "my""schema"',
            "ALTER SESSION SET READ_ONLY = TRUE",
        ]

    def test_autocommit(self) -> None:
        native = _native()
        self._connect(native, autocommit=True)
        assert native.autocommit is True

    def test_a_server_before_23ai_is_refused_and_closed(self) -> None:
        native = _native(version="19.3.0.0.0")
        with pytest.raises(NotSupportedError, match=r"19\.3\.0\.0\.0 is not supported"):
            self._connect(native)
        native.close.assert_called_once()

    def test_a_failing_session_setting_closes_the_connection(self) -> None:
        native = _native()
        native.cursor.return_value.execute.side_effect = RuntimeError("ORA-00922")
        with pytest.raises(RuntimeError):
            self._connect(native)
        native.close.assert_called_once()


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


class TestQuery:
    def test_a_query_is_fetched_as_arrow_with_exact_decimals(self) -> None:
        native = _native([_batch(N=pa.array([1]))])
        cursor = _cursor(native)
        cursor.execute("SELECT 1 n FROM dual", {"a": 1})
        sql, parameters, kwargs = native.last_fetch
        assert (sql, parameters) == ("SELECT 1 n FROM dual", {"a": 1})
        assert kwargs["fetch_decimals"] is True
        native.cursor.assert_not_called()

    def test_description_comes_from_the_arrow_schema(self) -> None:
        batch = _batch(
            N=pa.array([Decimal(1)], pa.decimal128(10, 0)),
            S=pa.array(["x"], pa.large_string()),
            D=pa.array([0], pa.timestamp("s")),
        )
        cursor = _cursor(_native([batch]))
        cursor.execute("SELECT * FROM t")
        assert [(d[0], d[1]) for d in cursor.description] == [
            ("N", NUMBER),
            ("S", STRING),
            ("D", DATETIME),
        ]
        assert cursor.rowcount == -1

    def test_an_empty_result_has_its_columns(self) -> None:
        empty = pa.table({"N": pa.array([], pa.decimal128(10, 0))})
        cursor = _cursor(_native([empty]))
        cursor.execute("SELECT n FROM t WHERE 1 = 0")
        assert cursor.description[0][0] == "N"
        assert cursor.fetchall() == []
        assert cursor.fetch_arrow_table().schema == pa.schema([("N", pa.int64())])

    def test_rows_are_read_across_batches(self) -> None:
        batches = [_batch(N=pa.array([1, 2])), _batch(N=pa.array([3, 4])), _batch(N=pa.array([5]))]
        cursor = _cursor(_native(batches))
        cursor.execute("SELECT n FROM t")
        assert cursor.fetchone() == (1,)
        assert cursor.fetchmany(2) == [(2,), (3,)]
        assert cursor.fetchall() == [(4,), (5,)]
        assert cursor.fetchone() is None

    def test_fetch_arrow_table_reads_the_rest(self) -> None:
        batches = [_batch(N=pa.array([1, 2])), _batch(N=pa.array([3]))]
        cursor = _cursor(_native(batches))
        cursor.execute("SELECT n FROM t")
        cursor.fetchone()
        assert cursor.fetch_arrow_table().column("N").to_pylist() == [2, 3]

    def test_fetch_record_batch_streams_the_rest(self) -> None:
        batches = [_batch(N=pa.array([1, 2])), _batch(N=pa.array([3]))]
        cursor = _cursor(_native(batches))
        cursor.execute("SELECT n FROM t")
        cursor.fetchone()
        reader = cursor.fetch_record_batch()
        assert reader.schema == pa.schema([("N", pa.int64())])
        assert [b.num_rows for b in reader] == [1, 1]

    def test_iteration(self) -> None:
        cursor = _cursor(_native([_batch(N=pa.array([1, 2]))]))
        cursor.execute("SELECT n FROM t")
        assert list(cursor) == [(1,), (2,)]

    def test_a_timestamp_is_read_in_microseconds(self) -> None:
        stamp = pa.array([1_000_000_001_000], pa.timestamp("ns"))
        cursor = _cursor(_native([_batch(T=stamp)], [_batch(T=stamp)]))
        cursor.execute("SELECT t FROM a")
        assert cursor.fetchone()[0].microsecond == 1
        cursor.execute("SELECT t FROM a")
        assert cursor.fetch_arrow_table().column("T").type == pa.timestamp("us")

    def test_a_new_query_stops_reading_the_last_one(self) -> None:
        native = _native(
            [_batch(N=pa.array([1])), _batch(N=pa.array([2]))], [_batch(N=pa.array([3]))]
        )
        cursor = _cursor(native)
        cursor.execute("SELECT 1")
        cursor.execute("SELECT 2")
        assert native.closed_generators == ["SELECT 1"]
        assert cursor.fetchall() == [(3,)]

    def test_fetching_without_a_result_is_an_error(self) -> None:
        cursor = _cursor(_native())
        with pytest.raises(ProgrammingError, match="No result set"):
            cursor.fetchall()

    def test_a_whole_number_past_int64_is_a_data_error(self) -> None:
        big = pa.array([Decimal("9223372036854775808")], pa.decimal128(19, 0))
        cursor = _cursor(_native([_batch(B=big)]))
        with pytest.raises(DataError, match="cannot be read as int64"):
            cursor.execute("SELECT b FROM t")


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1 FROM dual", True),
        ("  with a AS (SELECT 1 x) SELECT x FROM a", True),
        ("(SELECT 1) UNION ALL (SELECT 2)", True),
        ("-- note\n/* more */ SELECT 1", True),
        ("INSERT INTO t VALUES (1)", False),
        ("ALTER SESSION SET NLS_SORT = BINARY", False),
        ("BEGIN NULL; END;", False),
        ("SELECTED", False),
    ],
)
def test_returns_rows(sql: str, expected: bool) -> None:
    assert returns_rows(sql) is expected


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------


class TestStatement:
    def test_a_statement_runs_on_a_plain_cursor(self) -> None:
        native = _native()
        native.cursor.return_value.rowcount = 3
        cursor = _cursor(native)
        cursor.execute("UPDATE t SET x = :x", {"x": 1})
        native.cursor.return_value.execute.assert_called_once_with("UPDATE t SET x = :x", {"x": 1})
        native.cursor.return_value.close.assert_called_once()
        native.fetch_df_batches.assert_not_called()
        assert cursor.rowcount == 3
        assert cursor.description is None

    def test_executemany(self) -> None:
        native = _native()
        native.cursor.return_value.rowcount = 2
        cursor = _cursor(native)
        cursor.executemany("INSERT INTO t VALUES (:1)", [(1,), (2,)])
        native.cursor.return_value.executemany.assert_called_once()
        assert cursor.rowcount == 2

    def test_executemany_refuses_obml(self) -> None:
        cursor = _cursor(_native())
        with pytest.raises(NotSupportedError):
            cursor.executemany("select:\n  dimensions:\n    - Region\n", [])


# ---------------------------------------------------------------------------
# OBML
# ---------------------------------------------------------------------------


def test_obml_is_compiled_for_oracle() -> None:
    native = _native([_batch(R=pa.array(["EU"]))])
    cursor = Connection(native, ob_api_url="http://ob:8000", ob_timeout=5).cursor()
    with patch("ob_oracle.cursor.compile_obml", return_value='SELECT "r" FROM t') as compile_:
        cursor.execute("select:\n  dimensions:\n    - Region\n")
    assert compile_.call_args.kwargs == {
        "dialect": "oracle",
        "ob_api_url": "http://ob:8000",
        "ob_timeout": 5,
    }
    assert native.last_fetch[0] == 'SELECT "r" FROM t'
    assert cursor.fetchall() == [("EU",)]


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_a_closed_cursor_refuses_work() -> None:
    cursor = _cursor(_native())
    cursor.close()
    with pytest.raises(ProgrammingError, match="Cursor is closed"):
        cursor.execute("SELECT 1")


def test_a_closed_connection_refuses_a_cursor() -> None:
    native = _native()
    connection = Connection(native)
    connection.close()
    connection.close()
    native.close.assert_called_once()
    with pytest.raises(ProgrammingError, match="Connection is closed"):
        connection.cursor()


def test_commit_rollback_and_autocommit_reach_the_native_connection() -> None:
    native = _native()
    with Connection(native) as connection:
        connection.autocommit = True
        assert connection.autocommit is True
        connection.commit()
        connection.rollback()
    native.commit.assert_called_once()
    native.rollback.assert_called_once()
    native.close.assert_called_once()
