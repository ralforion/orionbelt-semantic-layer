# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Unit tests for the db_executor service module."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from orionbelt.service.db_executor import (
    ExecutionError,
    ExecutionResult,
    ExecutionUnavailableError,
    _map_type_code,
    _serialize_row,
    _serialize_value,
    execute_sql,
    explain_sql,
)

_has_ob_driver_core = importlib.util.find_spec("ob_driver_core") is not None
_has_ob_flight = importlib.util.find_spec("ob_flight") is not None


class TestSerializeValue:
    def test_none(self) -> None:
        assert _serialize_value(None) is None

    def test_string(self) -> None:
        assert _serialize_value("hello") == "hello"

    def test_int(self) -> None:
        assert _serialize_value(42) == 42

    def test_float(self) -> None:
        assert _serialize_value(3.14) == 3.14

    def test_bool(self) -> None:
        assert _serialize_value(True) is True

    def test_datetime(self) -> None:
        dt = datetime(2024, 1, 15, 10, 30, 0)
        assert _serialize_value(dt) == "2024-01-15T10:30:00"

    def test_date(self) -> None:
        d = date(2024, 6, 1)
        assert _serialize_value(d) == "2024-06-01"

    def test_decimal(self) -> None:
        # Decimals are preserved (not cast to float) so wide NUMERIC values
        # keep full precision on the pgwire / cache paths (issue #136).
        result = _serialize_value(Decimal("99.95"))
        assert result == Decimal("99.95")
        assert isinstance(result, Decimal)

    def test_high_precision_decimal_is_not_rounded(self) -> None:
        # A value wider than float's ~15-16 significant digits would round to
        # 123456789012345680.00 if cast to float.
        val = Decimal("123456789012345678.90")
        assert _serialize_value(val) == val

    def test_bytes(self) -> None:
        assert _serialize_value(b"\x00\x01\x02") == "AAEC"

    def test_other_type(self) -> None:
        assert _serialize_value({"key": "val"}) == "{'key': 'val'}"


class TestSerializeRow:
    def test_mixed_row(self) -> None:
        row = ("US", 42, Decimal("100.5"), None, datetime(2024, 1, 1))
        result = _serialize_row(row)
        assert result == ["US", 42, Decimal("100.5"), None, "2024-01-01T00:00:00"]


@pytest.mark.skipif(not _has_ob_driver_core, reason="ob_driver_core not installed")
class TestMapTypeCode:
    def test_number_type(self) -> None:
        from ob_driver_core.type_codes import NUMBER

        assert _map_type_code(NUMBER) == "number"

    def test_string_type(self) -> None:
        from ob_driver_core.type_codes import STRING

        assert _map_type_code(STRING) == "string"

    def test_datetime_type(self) -> None:
        from ob_driver_core.type_codes import DATETIME

        assert _map_type_code(DATETIME) == "datetime"

    def test_binary_type(self) -> None:
        from ob_driver_core.type_codes import BINARY

        assert _map_type_code(BINARY) == "binary"

    def test_unknown_defaults_to_string(self) -> None:
        assert _map_type_code("unknown") == "string"

    def test_none_defaults_to_string(self) -> None:
        assert _map_type_code(None) == "string"

    def test_postgres_numeric_oid_maps_to_number(self) -> None:
        """psycopg2/3 returns Postgres OIDs as integers in cursor.description.

        The descriptive-name fallback can't see "NUMERIC" inside "1700",
        which previously caused all DECIMAL/NUMERIC columns to surface
        as TEXT on the pgwire surface and Tableau to display 0 / NULL
        for measures.
        """

        assert _map_type_code(1700) == "number"  # NUMERIC
        assert _map_type_code(701) == "number"  # FLOAT8
        assert _map_type_code(700) == "number"  # FLOAT4
        assert _map_type_code(20) == "number"  # INT8
        assert _map_type_code(23) == "number"  # INT4
        assert _map_type_code(21) == "number"  # INT2

    def test_postgres_temporal_oids_map_to_datetime(self) -> None:
        assert _map_type_code(1082) == "datetime"  # DATE
        assert _map_type_code(1114) == "datetime"  # TIMESTAMP
        assert _map_type_code(1184) == "datetime"  # TIMESTAMPTZ

    def test_postgres_bytea_oid_maps_to_binary(self) -> None:
        assert _map_type_code(17) == "binary"  # BYTEA


class TestArrowTypeHint:
    """Covers _arrow_type_to_hint — the Arrow path used by ADBC drivers."""

    def test_standard_arrow_types(self) -> None:
        import pyarrow as pa

        from orionbelt.service.db_executor import _arrow_type_to_hint

        assert _arrow_type_to_hint(pa.int32()) == "number"
        assert _arrow_type_to_hint(pa.float64()) == "number"
        assert _arrow_type_to_hint(pa.decimal128(18, 2)) == "number"
        assert _arrow_type_to_hint(pa.string()) == "string"
        assert _arrow_type_to_hint(pa.timestamp("us")) == "datetime"
        assert _arrow_type_to_hint(pa.date32()) == "datetime"
        assert _arrow_type_to_hint(pa.binary()) == "binary"

    def test_opaque_numeric_maps_to_number(self) -> None:
        """ADBC PG driver wraps NUMERIC in OpaqueType with ``type_name='numeric'``.

        Before the fix, ``pa.types.is_decimal()`` returned False for
        OpaqueType, so NUMERIC columns surfaced as "string" on the
        pgwire surface and Tableau SUM rendered as 0.
        """
        from orionbelt.service.db_executor import _arrow_type_to_hint

        class _FakeOpaque:
            type_name = "numeric"
            vendor_name = "PostgreSQL"

        assert _arrow_type_to_hint(_FakeOpaque()) == "number"

    def test_opaque_money_and_decimal_pg_names(self) -> None:
        from orionbelt.service.db_executor import _arrow_type_to_hint

        class _Money:
            type_name = "money"

        class _Decimal:
            type_name = "decimal"

        assert _arrow_type_to_hint(_Money()) == "number"
        assert _arrow_type_to_hint(_Decimal()) == "number"

    def test_opaque_interval_maps_to_datetime(self) -> None:
        from orionbelt.service.db_executor import _arrow_type_to_hint

        class _Interval:
            type_name = "interval"

        assert _arrow_type_to_hint(_Interval()) == "datetime"


def _mock_get_connection(mock_conn: MagicMock):
    """Create a mock context manager for get_connection."""

    @contextmanager
    def _cm(dialect: str, **kw):  # noqa: ARG001
        yield mock_conn

    return _cm


class TestExecuteSql:
    _needs_ob_flight = pytest.mark.skipif(not _has_ob_flight, reason="ob_flight not installed")

    def test_import_error_raises_unavailable(self) -> None:
        with (
            patch.dict("sys.modules", {"ob_flight": None, "ob_flight.db_router": None}),
            pytest.raises(ExecutionUnavailableError, match="ob-flight-extension"),
        ):
            execute_sql("SELECT 1", dialect="duckdb")

    @_needs_ob_flight
    def test_successful_execution(self) -> None:
        mock_cursor = MagicMock()
        mock_cursor.description = [
            ("country", "STRING", None, None, None, None, None),
            ("revenue", "NUMBER", None, None, None, None, None),
        ]
        mock_cursor.fetchall.return_value = [("US", 100), ("UK", 200)]
        # Disable Arrow path — force PEP 249 fetchall
        del mock_cursor.fetch_arrow_table

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        # Use postgres dialect (duckdb now takes the native _execute_duckdb path)
        with patch(
            "ob_flight.db_router.get_connection",
            side_effect=_mock_get_connection(mock_conn),
            create=True,
        ):
            result = execute_sql("SELECT country, revenue FROM t", dialect="postgres")

        assert isinstance(result, ExecutionResult)
        assert result.row_count == 2
        assert len(result.columns) == 2
        assert result.columns[0].name == "country"
        assert result.rows == [["US", 100], ["UK", 200]]
        assert result.execution_time_ms >= 0
        mock_cursor.close.assert_called_once()

    @_needs_ob_flight
    @pytest.mark.parametrize("raised_by", ["driver", "pyarrow"])
    def test_a_query_that_fails_while_it_is_read_is_an_error(self, raised_by: str) -> None:
        """The driver has read up to the error, and has no more rows to give.

        On SQL Server a division by zero in row 200,000 had answered no rows.
        """
        import pyarrow as pa
        from ob_driver_core.exceptions import OperationalError

        failure = {"driver": OperationalError, "pyarrow": pa.ArrowNotImplementedError}[raised_by]
        cursor = MagicMock()
        cursor.fetch_arrow_table.side_effect = failure("Divide by zero")
        cursor.fetchall.return_value = []
        with (
            patch(
                "ob_flight.db_router.get_connection",
                side_effect=_mock_get_connection(MagicMock(cursor=lambda: cursor)),
            ),
            pytest.raises(ExecutionError, match="Divide by zero"),
        ):
            execute_sql("SELECT 1 / n FROM t", dialect="mssql")
        cursor.fetchall.assert_not_called()

    @_needs_ob_flight
    def test_a_result_without_arrow_is_read_as_rows(self) -> None:
        """Snowflake's connector says so before it reads one (``SHOW``)."""
        import pyarrow  # noqa: F401
        from ob_driver_core.exceptions import NotSupportedError

        cursor = MagicMock()
        cursor.description = [("name", "STRING", None, None, None, None, None)]
        cursor.fetch_arrow_table.side_effect = NotSupportedError
        cursor.fetchall.return_value = [("orders",)]
        with patch(
            "ob_flight.db_router.get_connection",
            side_effect=_mock_get_connection(MagicMock(cursor=lambda: cursor)),
        ):
            assert execute_sql("SHOW TABLES", dialect="snowflake").rows == [["orders"]]

    @_needs_ob_flight
    @pytest.mark.parametrize("streams", [True, False], ids=["with a sink", "without"])
    def test_a_driver_that_buffers_streams_through_execute_stream(self, streams: bool) -> None:
        """Only for a sink: ``execute()`` would read the whole result first."""
        import pyarrow as pa

        table = pa.table({"n": [1, 2, 3]})
        mock_cursor = MagicMock()
        mock_cursor.execute_stream.return_value = pa.RecordBatchReader.from_batches(
            table.schema, table.to_batches(max_chunksize=1)
        )
        mock_cursor.fetch_arrow_table.return_value = table
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        batches: list[int] = []

        def sink(reader: pa.RecordBatchReader) -> pa.Table:
            read = list(reader)
            batches.extend(b.num_rows for b in read)
            return pa.Table.from_batches(read, schema=reader.schema)

        with patch(
            "ob_flight.db_router.get_connection",
            side_effect=_mock_get_connection(mock_conn),
            create=True,
        ):
            result = execute_sql(
                "SELECT n FROM t", dialect="postgres", sink=sink if streams else None
            )

        assert result.arrow_table is not None and result.arrow_table.equals(table)
        ran = [c.args[0] for c in mock_cursor.execute.call_args_list]
        if streams:
            mock_cursor.execute_stream.assert_called_once_with("SELECT n FROM t")
            assert "SELECT n FROM t" not in ran
            assert batches == [1, 1, 1]
        else:
            mock_cursor.execute_stream.assert_not_called()
            assert "SELECT n FROM t" in ran
        mock_cursor.close.assert_called_once()

    @_needs_ob_flight
    def test_duckdb_direct_execution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """DuckDB falls back to the PEP 249 path when pyarrow is not loaded."""
        monkeypatch.delitem(sys.modules, "pyarrow", raising=False)
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [("US", 100)]
        mock_result.description = [("country",), ("revenue",)]

        mock_conn = MagicMock()
        mock_conn.sql.return_value = mock_result

        with (
            patch("orionbelt.service.duckdb_source.connect", return_value=mock_conn),
        ):
            result = execute_sql("SELECT 1", dialect="duckdb")

        assert isinstance(result, ExecutionResult)
        assert result.row_count == 1
        assert result.rows == [["US", 100]]
        mock_conn.close.assert_called_once()

    @_needs_ob_flight
    def test_duckdb_direct_execution_arrow(self) -> None:
        """DuckDB prefers the Arrow fetch and carries the exact schema.

        The zero-row case is the one that matters: rebuilding a table from
        Python rows re-infers types and would collapse an empty ``int64``
        column to ``null``, so a cached entry would no longer match the
        schema a fresh read advertises.
        """
        pa = pytest.importorskip("pyarrow")

        table = pa.table(
            {"country": pa.array([], type=pa.string()), "revenue": pa.array([], type=pa.int64())}
        )
        mock_result = MagicMock()
        # ``to_arrow_table`` is the non-deprecated name and the one the
        # DuckDB path probes first.
        mock_result.to_arrow_table.return_value = table

        mock_conn = MagicMock()
        mock_conn.sql.return_value = mock_result

        with (
            patch("orionbelt.service.duckdb_source.connect", return_value=mock_conn),
        ):
            result = execute_sql("SELECT 1", dialect="duckdb")

        assert isinstance(result, ExecutionResult)
        assert result.row_count == 0
        assert result.rows == []
        assert [c.name for c in result.columns] == ["country", "revenue"]
        assert [c.type_hint for c in result.columns] == ["string", "number"]
        mock_result.fetchall.assert_not_called()
        mock_conn.close.assert_called_once()

    @_needs_ob_flight
    def test_duckdb_error_while_reading_runs_the_query_once(self) -> None:
        """A relation runs its query when Arrow is read, so an error raised
        there is the query's: it surfaces, and the PEP 249 fallback does not
        run the query a second time."""
        pytest.importorskip("pyarrow")
        mock_result = MagicMock()
        mock_result.to_arrow_table.side_effect = RuntimeError("Invalid Input Error: boom")

        mock_conn = MagicMock()
        mock_conn.sql.return_value = mock_result

        with (
            patch("orionbelt.service.duckdb_source.connect", return_value=mock_conn),
            pytest.raises(ExecutionError, match="boom"),
        ):
            execute_sql("SELECT 1", dialect="duckdb")

        mock_result.to_arrow_table.assert_called_once()
        mock_result.fetchall.assert_not_called()
        mock_conn.close.assert_called_once()

    def test_interval_values_agree_across_paths(self) -> None:
        """An interval renders the same whether or not the Arrow path ran.

        ``to_pylist()`` yields a ``MonthDayNano`` namedtuple whose ``str()``
        is ``"MonthDayNano(months=0, days=1, nanoseconds=0)"``, while the
        PEP 249 path yields a ``timedelta`` serialising to
        ``"1 day, 0:00:00"``. Normalising in ``_arrow_to_rows`` keeps
        JSON / TSV / pgwire output stable regardless of whether pyarrow
        happened to be imported.

        The month->day rule mirrors DuckDB's own conversion: 30 days per
        month, so ``INTERVAL 3 MONTH`` is 90 days and ``INTERVAL 1 YEAR``
        is 360.
        """
        pa = pytest.importorskip("pyarrow")

        from datetime import timedelta

        from orionbelt.service.db_executor import _arrow_to_rows

        table = pa.table(
            {
                "one_day": pa.array(
                    [pa.MonthDayNano([0, 1, 0])], type=pa.month_day_nano_interval()
                ),
                "three_months": pa.array(
                    [pa.MonthDayNano([3, 0, 0])], type=pa.month_day_nano_interval()
                ),
                "ninety_min": pa.array(
                    [pa.MonthDayNano([0, 0, 5_400_000_000_000])],
                    type=pa.month_day_nano_interval(),
                ),
                "duration": pa.array([timedelta(hours=2)], type=pa.duration("us")),
                "null_interval": pa.array([None], type=pa.month_day_nano_interval()),
            }
        )

        expected = _serialize_row(
            (
                timedelta(days=1),
                timedelta(days=90),
                timedelta(minutes=90),
                timedelta(hours=2),
                None,
            )
        )
        assert _arrow_to_rows(table) == [expected]
        assert expected[0] == "1 day, 0:00:00"

    def test_interval_hint_agrees_across_mappings(self) -> None:
        """INTERVAL classifies the same whichever path produced it.

        Four mappings can see an interval: ``_duckdb_type_hint`` (PEP 249
        fallback), ``_arrow_type_to_hint`` (Arrow fetch, both DuckDB's
        month_day_nano_interval and a duration), pgwire's
        ``_duckdb_desc_to_hint`` (catalog), and ADBC's
        ``coarse_hint_from_type_name`` for the Postgres driver's opaque
        "interval" (see ``test_opaque_interval_maps_to_datetime``). They
        must agree, or the same column is advertised with a different
        Postgres OID depending only on which driver answered.

        ``_duckdb_desc_to_hint`` used to return "number" here, because
        "interval" contains "int" and the numeric substring check ran
        first.
        """
        pa = pytest.importorskip("pyarrow")

        from orionbelt.pgwire.catalog import _duckdb_desc_to_hint
        from orionbelt.service.db_executor import _arrow_type_to_hint, _duckdb_type_hint

        assert _duckdb_type_hint("INTERVAL") == "datetime"
        assert _arrow_type_to_hint(pa.month_day_nano_interval()) == "datetime"
        assert _arrow_type_to_hint(pa.duration("us")) == "datetime"
        assert _duckdb_desc_to_hint(("v", "INTERVAL")) == "datetime"

        # Genuine integers still read as numbers despite sharing the "int"
        # substring that used to swallow INTERVAL: BIGINT and INTEGER as the
        # INT8 and INT4 the catalog's pg_attribute reports for them.
        expected = {"INTEGER": "int4", "BIGINT": "int8", "TINYINT": "number", "HUGEINT": "number"}
        for name, hint in expected.items():
            assert _duckdb_desc_to_hint(("v", name)) == hint

    @_needs_ob_flight
    def test_db_error_raises_execution_error(self) -> None:
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = RuntimeError("connection refused")
        del mock_cursor.fetch_arrow_table
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        with (
            patch(
                "ob_flight.db_router.get_connection",
                side_effect=_mock_get_connection(mock_conn),
                create=True,
            ),
            pytest.raises(ExecutionError, match="connection refused"),
        ):
            execute_sql("SELECT 1", dialect="postgres")

    @_needs_ob_flight
    def test_a_readonly_clickhouse_user_is_told_what_to_change(self) -> None:
        """The statement's own ``SETTINGS join_use_nulls = 1`` refused for a
        ``readonly = 1`` user: the error says which setting to put where."""

        def execute(sql: str, *args: object, **kwargs: object) -> None:
            if "SETTINGS join_use_nulls" in sql:
                raise RuntimeError(
                    "Code: 164. DB::Exception: Cannot modify 'join_use_nulls' setting "
                    "in readonly mode. (READONLY)"
                )

        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = execute
        del mock_cursor.fetch_arrow_table
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        with (
            patch(
                "ob_flight.db_router.get_connection",
                side_effect=_mock_get_connection(mock_conn),
                create=True,
            ),
            pytest.raises(
                ExecutionError, match="in the user's settings profile, or use readonly = 2"
            ),
        ):
            execute_sql("SELECT 1\nSETTINGS join_use_nulls = 1", dialect="clickhouse")

    @_needs_ob_flight
    def test_unsupported_dialect_raises_unavailable(self) -> None:
        def _raise_key_error(dialect: str, **kw):  # noqa: ARG001
            raise KeyError("Unsupported dialect: 'mysql'")

        with (
            patch(
                "ob_flight.db_router.get_connection",
                side_effect=_raise_key_error,
                create=True,
            ),
            pytest.raises(ExecutionUnavailableError, match="mysql"),
        ):
            execute_sql("SELECT 1", dialect="mysql")

    @_needs_ob_flight
    def test_cursor_closed_on_error(self) -> None:
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = RuntimeError("boom")
        del mock_cursor.fetch_arrow_table
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        with (
            patch(
                "ob_flight.db_router.get_connection",
                side_effect=_mock_get_connection(mock_conn),
                create=True,
            ),
            pytest.raises(ExecutionError),
        ):
            execute_sql("SELECT 1", dialect="postgres")

        mock_cursor.close.assert_called_once()


class TestExecutionResult:
    def test_lazy_rows_from_raw(self) -> None:
        from orionbelt.service.db_executor import ColumnMeta

        result = ExecutionResult(
            columns=[ColumnMeta("a", "string")],
            raw_rows=[["x"], ["y"]],
            row_count=2,
        )
        assert result.rows == [["x"], ["y"]]

    def test_empty_result(self) -> None:
        result = ExecutionResult(columns=[], row_count=0)
        assert result.rows == []


def test_coarse_hint_from_type_name() -> None:
    """Shared coarse classifier: datetime/binary checked before number so a
    temporal type whose name contains a numeric substring (interval -> int)
    is not misclassified as a number."""
    from orionbelt.service.db_executor import coarse_hint_from_type_name

    assert coarse_hint_from_type_name("bigint") == "number"
    assert coarse_hint_from_type_name("decimal(18, 2)") == "number"
    assert coarse_hint_from_type_name("double precision") == "number"
    assert coarse_hint_from_type_name("timestamp with time zone") == "datetime"
    assert coarse_hint_from_type_name("date") == "datetime"
    assert coarse_hint_from_type_name("interval") == "datetime"  # contains "int"
    assert coarse_hint_from_type_name("bytea") == "binary"
    assert coarse_hint_from_type_name("varchar") == "string"
    assert coarse_hint_from_type_name("") == "string"


def test_parse_decimal_type() -> None:
    from orionbelt.service.db_executor import parse_decimal_type

    assert parse_decimal_type("decimal(18, 2)") == (18, 2)
    assert parse_decimal_type("DECIMAL(38,6)") == (38, 6)
    assert parse_decimal_type("numeric(10,4)") == (10, 4)
    assert parse_decimal_type("number") is None
    assert parse_decimal_type("string") is None
    assert parse_decimal_type("") is None


class TestExplainSql:
    def test_sql_server_is_sent_nothing(self) -> None:
        """It has no ``EXPLAIN``: it reads the word as a procedure's name, says
        there is none, and runs the query after it."""
        with (
            patch("orionbelt.service.db_executor._target") as target,
            pytest.raises(ExecutionError, match="query plan on mssql"),
        ):
            explain_sql("SELECT 1", dialect="mssql")
        target.assert_not_called()
