# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Unit tests for the ob-mssql DB-API 2.0 driver.

Both clients are replaced by :class:`FakeNative`, which like SQL Server carries
one result at a time: no server is needed.
"""

from __future__ import annotations

import contextlib
import datetime
import gc
import ipaddress
import weakref
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import adbc_driver_manager
import pyarrow as pa
import pytds
import pytds.tls
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import ob_mssql
from ob_mssql.connection import Connection
from ob_mssql.entra import EntraSignIn
from ob_mssql.type_codes import NUMBER, STRING

_FIELDS = pa.schema([pa.field("n", pa.int32(), metadata={"MSSQL:type": "INT"})])
_DESCRIPTION = [("n", 56, None, 4, None, None, True)]
_SESSION = (16, 3, "16.0.1000.6")
_BATCH = "SELECT 3; INSERT INTO t VALUES (1)"


class FakeNative:
    """A client's connection. Each query answers the next of *results*: a list
    of pages, each a list of integers or an exception to raise in its place;
    ``None`` stands for a statement without a result.

    An exception last in a list is a later statement's of the batch: python-tds
    raises it from ``nextset()``, the ADBC driver from the reader."""

    def __init__(self, backend: str, *results: Any) -> None:
        self.backend = backend
        self.results = list(results)
        self.executed: list[str] = []
        self.busy: FakeCursor | None = None
        self.calls: list[str] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def free(self, call: str) -> None:
        assert self.busy is None, f"{call} while a result is being read would never return"
        self.calls.append(call)

    def commit(self) -> None:
        self.free("commit")

    def rollback(self) -> None:
        self.free("rollback")

    def close(self) -> None:
        self.free("close")


class FakeCursor:
    def __init__(self, native: FakeNative) -> None:
        self.native = native
        self.description: Any = None
        self.rowcount = 2
        self.pages: Iterator[Any] = iter(())
        self.later: Exception | None = None

    def execute(self, sql: str) -> None:
        self.native.free("execute")
        self.native.executed.append(sql)
        result = self.native.results.pop(0)
        if isinstance(result, Exception):
            raise result
        if result is not None:
            self.description = _DESCRIPTION
            self.native.busy = self
            self.pages = iter(result)

    def nextset(self) -> bool:
        if self.later is not None:
            raise self.later
        return False

    def _next(self) -> Any:
        page = next(self.pages, None)
        if isinstance(page, Exception):
            raise page
        return page

    def fetchmany(self, _size: int) -> list[tuple[int]]:
        page = next(self.pages, None)
        if isinstance(page, Exception):
            self.later = page
            return []
        return [(n,) for n in page or ()]

    def fetch_record_batch(self) -> pa.RecordBatchReader:
        def batches() -> Iterator[pa.RecordBatch]:
            while (page := self._next()) is not None:
                yield pa.record_batch([pa.array(page, pa.int32())], schema=_FIELDS)

        return pa.RecordBatchReader.from_batches(_FIELDS, batches())

    def close(self) -> None:
        if self.native.busy is self:
            self.native.busy = None


@pytest.fixture(params=["adbc", "pytds"])
def backend(request) -> str:
    return request.param


def _connection(
    backend: str, *results: Any, autocommit: bool = False
) -> tuple[Connection, FakeNative]:
    native = FakeNative(backend, *results)
    return Connection(native, backend=backend, autocommit=autocommit), native


def _failure(backend: str) -> Exception:
    """How a query that fails while its rows are read shows in each client."""
    if backend == "adbc":
        return OSError("[mssql] Divide by zero error encountered.")
    return pytds.OperationalError("Divide by zero error encountered.", None)


class TestCursor:
    def test_rows_across_pages(self, backend):
        connection, native = _connection(backend, [[1, 2], [3, 4], [5]])
        cursor = connection.cursor().execute("SELECT n FROM t")
        assert cursor.description == (("n", NUMBER, None, None, None, None, None),)
        assert cursor.rowcount == -1
        assert cursor.fetchone() == (1,)
        assert cursor.fetchmany(2) == [(2,), (3,)]
        assert list(cursor) == [(4,), (5,)]
        assert cursor.fetchone() is None
        assert native.busy is None

    def test_an_empty_result_has_its_types(self, backend):
        connection, _ = _connection(backend, [])
        table = connection.cursor().execute("SELECT n FROM t").fetch_arrow_table()
        assert table.schema == pa.schema([("n", pa.int32())])
        assert table.num_rows == 0

    def test_a_reader_reads_page_by_page(self, backend):
        connection, native = _connection(backend, [[1, 2], [3]])
        reader = connection.cursor().execute("SELECT n FROM t").fetch_record_batch()
        assert reader.read_next_batch().to_pydict() == {"n": [1, 2]}
        assert native.busy is not None
        assert reader.read_all().to_pydict() == {"n": [3]}

    def test_a_statement_has_no_result(self, backend):
        connection, _ = _connection(backend, None)
        cursor = connection.cursor().execute("UPDATE t SET n = 1")
        assert cursor.description is None
        assert cursor.rowcount == 2
        with pytest.raises(ob_mssql.ProgrammingError, match="No result set"):
            cursor.fetchone()

    def test_parameters_are_written_in(self, backend):
        connection, native = _connection(backend, None, None)
        connection.cursor().executemany("INSERT t VALUES (%s)", [("a",), ("b",)])
        assert native.executed == ["INSERT t VALUES (N'a')", "INSERT t VALUES (N'b')"]

    def test_obml_is_compiled_for_mssql(self, backend):
        connection, native = _connection(backend, [[1]])
        with patch("ob_mssql.cursor.compile_obml", return_value="SELECT 1") as compile_obml:
            connection.cursor().execute("select:\n  measures:\n    - Revenue\n")
        assert compile_obml.call_args.kwargs["dialect"] == "mssql"
        assert native.executed == ["SELECT 1"]


class TestOneResultAtATime:
    def test_another_cursor_leaves_the_open_result_readable(self, backend):
        connection, _ = _connection(backend, [[1], [2], [3]], [[7]])
        first, second = connection.cursor(), connection.cursor()
        first.execute("SELECT n FROM t")
        assert first.fetchone() == (1,)
        assert second.execute("SELECT 7").fetchall() == [(7,)]
        assert first.fetchall() == [(2,), (3,)]

    def test_an_error_goes_to_the_result_it_belongs_to(self, backend):
        connection, _ = _connection(backend, [[1], [2], _failure(backend)], [[7]])
        first, second = connection.cursor(), connection.cursor()
        first.execute("SELECT n FROM t")
        assert second.execute("SELECT 7").fetchall() == [(7,)]
        assert first.fetchmany(2) == [(1,), (2,)]
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            first.fetchone()

    @pytest.mark.parametrize("call", ["commit", "rollback"])
    def test_a_transaction_ends_after_the_open_result(self, backend, call):
        connection, native = _connection(backend, [[1], [2]])
        cursor = connection.cursor().execute("SELECT n FROM t")
        getattr(connection, call)()
        assert native.calls[-1] == call
        assert cursor.fetchall() == [(1,), (2,)]

    def test_running_again_discards_the_cursors_own_result(self, backend):
        connection, _ = _connection(backend, [[1], [2]], [[7]])
        cursor = connection.cursor().execute("SELECT n FROM t")
        reader = cursor.fetch_record_batch()
        assert cursor.execute("SELECT 7").fetchall() == [(7,)]
        with pytest.raises(ob_mssql.ProgrammingError, match="discarded"):
            reader.read_next_batch()

    def test_close_discards_a_buffered_result(self, backend):
        connection, _ = _connection(backend, [[1], [2]], [[7]])
        first = connection.cursor().execute("SELECT n FROM t")
        reader = first.fetch_record_batch()
        connection.cursor().execute("SELECT 7")
        connection.close()
        for read in (first.fetchall, reader.read_all):
            with pytest.raises(ob_mssql.ProgrammingError, match="discarded"):
                read()

    def test_close_discards_an_open_result(self, backend):
        connection, native = _connection(backend, [[1], [2]])
        connection.cursor().execute("SELECT n FROM t")
        connection.close()
        connection.close()
        assert native.calls == ["execute", "close"]
        with pytest.raises(ob_mssql.ProgrammingError, match="closed"):
            connection.cursor()


class TestErrors:
    def test_an_error_while_reading_ends_the_query(self, backend):
        connection, native = _connection(backend, [[1], _failure(backend)], [[7]])
        cursor = connection.cursor().execute("SELECT n FROM t")
        with pytest.raises(ob_mssql.OperationalError) as caught:
            cursor.fetchall()
        assert str(caught.value).endswith("Divide by zero error encountered.")
        assert native.busy is None
        # Not "no more rows": nobody knows.
        with pytest.raises(ob_mssql.ProgrammingError, match="run the query again"):
            cursor.fetchall()
        assert cursor.execute("SELECT 7").fetchall() == [(7,)]

    @pytest.mark.parametrize("another", [False, True])
    def test_commit_reports_an_error_nobody_has_read(self, backend, another):
        """Of a batch such as ``SELECT 3; INSERT ...`` whose last statement fails."""
        connection, native = _connection(backend, [[3], _failure(backend)], [[7]])
        cursor = connection.cursor().execute(_BATCH)
        assert cursor.fetchone() == (3,)
        if another:
            assert connection.cursor().execute("SELECT 7").fetchall() == [(7,)]
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            connection.commit()
        assert "commit" not in native.calls
        connection.rollback()
        connection.commit()
        assert native.calls[-2:] == ["rollback", "commit"]

    def test_commit_reports_each_error(self, backend):
        batch = [[3], _failure(backend)]
        connection, native = _connection(backend, batch, batch, [[7]])
        first, second = connection.cursor(), connection.cursor()
        first.execute(_BATCH)
        second.execute(_BATCH)
        connection.cursor().execute("SELECT 7")
        with pytest.raises(ob_mssql.OperationalError):
            first.fetchall()
        with pytest.raises(ob_mssql.OperationalError):
            connection.commit()
        assert "commit" not in native.calls

    @pytest.mark.parametrize("release", ["close", "with", "execute"])
    @pytest.mark.parametrize("autocommit", [False, True])
    def test_a_cursor_reports_the_batch_it_lets_go(self, backend, release, autocommit):
        connection, native = _connection(
            backend, [[3], [4], _failure(backend)], autocommit=autocommit
        )
        cursor = connection.cursor().execute(_BATCH)
        assert cursor.fetchone() == (3,)
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            if release == "close":
                cursor.close()
            elif release == "execute":
                cursor.execute("SELECT 7")
            else:
                with cursor:
                    pass
        assert native.executed == [_BATCH]
        connection.commit()

    def test_a_buffered_batch_is_reported_too(self, backend):
        connection, _ = _connection(backend, [[3], _failure(backend)], [[7]])
        cursor = connection.cursor().execute(_BATCH)
        connection.cursor().execute("SELECT 7")
        with pytest.raises(ob_mssql.OperationalError):
            cursor.close()
        connection.commit()

    def test_a_blocks_own_error_comes_first_and_commit_has_the_other(self, backend):
        connection, native = _connection(backend, [[3], [4], _failure(backend)])
        with pytest.raises(ValueError, match="mine"), connection.cursor() as cursor:
            cursor.execute(_BATCH)
            raise ValueError("mine")
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            connection.commit()
        assert "commit" not in native.calls

    def test_a_rollback_that_undoes_nothing_reports(self, backend):
        connection, native = _connection(backend, [[3], [4], _failure(backend)], autocommit=True)
        connection.cursor().execute(_BATCH)
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            connection.rollback()
        assert native.calls[-1] == "rollback"
        connection.close()

    @pytest.mark.parametrize("fails", [False, True])
    def test_an_abandoned_result_is_freed_at_once(self, backend, fails):
        pages = [[3], [4], _failure(backend)] if fails else [[3], [4]]
        connection, _ = _connection(backend, pages, [[7]])
        cursor = connection.cursor().execute(_BATCH)
        cursor.fetchone()
        connection.cursor().execute("SELECT 7")
        result = weakref.ref(cursor._result)
        gc.disable()
        try:
            del cursor
            assert result() is None
        finally:
            gc.enable()

    def test_a_failure_read_leaves_no_rows_behind(self, backend):
        before = pa.total_allocated_bytes()
        rows = list(range(100_000))
        connection, _ = _connection(backend, [rows, rows, _failure(backend)], [[7]])
        cursor = connection.cursor().execute(_BATCH)
        cursor.fetchone()
        connection.cursor().execute("SELECT 7").fetchall()
        gc.disable()
        try:
            with contextlib.suppress(ob_mssql.OperationalError):
                cursor.fetchall()
            assert pa.total_allocated_bytes() - before < 100_000
        finally:
            gc.enable()

    def test_a_query_let_go_is_stopped(self, backend):
        read: list[int] = []

        def pages() -> Iterator[list[int]]:
            for n in range(1000):
                read.append(n)
                yield [n]

        connection, native = _connection(backend, pages())
        with connection.cursor() as cursor:
            cursor.execute("SELECT n FROM t")
            cursor.fetchone()
        assert len(read) < 10
        assert native.busy is None

    def test_closing_an_autocommit_connection_runs_the_batch_out(self, backend):
        connection, native = _connection(backend, [[3], [4], _failure(backend)], autocommit=True)
        connection.cursor().execute(_BATCH)
        with pytest.raises(ob_mssql.OperationalError, match="Divide by zero"):
            connection.close()
        assert native.calls[-1] == "close"

    def test_closing_a_transaction_stops_the_batch(self, backend):
        connection, native = _connection(backend, [[3], [4], _failure(backend)])
        connection.cursor().execute(_BATCH)
        connection.close()
        assert native.calls[-1] == "close"

    def test_commit_does_not_repeat_an_error_already_read(self, backend):
        connection, native = _connection(backend, [[3], _failure(backend)], [[7]])
        cursor = connection.cursor().execute(_BATCH)
        connection.cursor().execute("SELECT 7").fetchall()
        with pytest.raises(ob_mssql.OperationalError):
            cursor.fetchall()
        connection.commit()
        assert native.calls[-1] == "commit"

    @pytest.mark.parametrize("name", ["ProgrammingError", "IntegrityError", "NotSupportedError"])
    def test_a_clients_error_is_raised_as_the_drivers(self, name):
        native = getattr(pytds, name)("What went wrong.", None)
        connection, _ = _connection("pytds", native)
        with pytest.raises(getattr(ob_mssql, name), match="^What went wrong.$") as caught:
            connection.cursor().execute("SELECT 1")
        assert caught.value.__cause__ is native


# -- connect() -----------------------------------------------------------------


def _not_found() -> adbc_driver_manager.Error:
    return adbc_driver_manager.InternalError(
        "no manifest", status_code=adbc_driver_manager.AdbcStatusCode.NOT_FOUND
    )


def _connect(adbc: Any, *, session: tuple[Any, ...] = _SESSION, **arguments: Any) -> Any:
    """``connect()`` with the ADBC client answering *adbc* and python-tds a
    connection: the calls each got, and the connection."""
    fake = FakeNative("pytds")
    with (
        patch("adbc_driver_manager.dbapi.connect", side_effect=[adbc]) as open_adbc,
        patch("pytds.connect", return_value=fake) as open_tds,
        patch("ob_mssql.cursor.Cursor.execute", autospec=True) as execute,
    ):
        execute.return_value.fetchone.return_value = session
        connection = ob_mssql.connect(**arguments)
    return open_adbc, open_tds, connection


def _uri(open_adbc: Any) -> tuple[Any, dict[str, str]]:
    parts = urlsplit(open_adbc.call_args.kwargs["db_kwargs"]["uri"])
    return parts, {k: v[0] for k, v in parse_qs(parts.query).items()}


class TestConnect:
    def test_adbc_when_installed(self):
        open_adbc, open_tds, connection = _connect(
            FakeNative("adbc"),
            host="sql.test",
            database="s & d",
            user="me",
            password="p@:/%",
            client_name="obsl/1;x",
        )
        parts, params = _uri(open_adbc)
        assert connection.backend == "adbc"
        assert (parts.hostname, parts.port) == ("sql.test", 1433)
        assert parts.netloc.startswith("me:p%40%3A%2F%25@")
        assert params == {
            "encrypt": "true",
            "TrustServerCertificate": "false",
            "database": "s & d",
            "app name": "obsl/1;x",
        }
        open_tds.assert_not_called()

    @pytest.mark.parametrize(
        "arguments,expected",
        [
            ({"encrypt": False}, {"encrypt": "disable"}),
            (
                {"trust_server_certificate": True},
                {"encrypt": "true", "TrustServerCertificate": "true"},
            ),
            (
                {"ssl_ca": "/a b.pem"},
                {
                    "encrypt": "true",
                    "TrustServerCertificate": "false",
                    "certificate": "/a b.pem",
                },
            ),
            (
                {"options": {"encrypt": "strict"}},
                {"encrypt": "strict", "TrustServerCertificate": "false"},
            ),
        ],
    )
    def test_adbc_encryption_is_always_named(self, arguments, expected):
        """Without the parameter, the ADBC driver does not encrypt."""
        open_adbc, _, _ = _connect(FakeNative("adbc"), **arguments)
        assert _uri(open_adbc)[1] == expected

    def test_an_ipv6_host(self):
        open_adbc, _, _ = _connect(FakeNative("adbc"), host="::1")
        assert _uri(open_adbc)[0].netloc == "[::1]:1433"

    def test_python_tds_without_the_adbc_driver(self):
        _, open_tds, connection = _connect(_not_found(), host="sql.test", client_name="obsl")
        assert connection.backend == "pytds"
        assert open_tds.call_args.kwargs["cafile"].endswith(".pem")
        assert open_tds.call_args.kwargs["appname"] == "obsl"
        assert "validate_host" not in open_tds.call_args.kwargs

    def test_python_tds_in_the_clear_only_when_asked(self):
        _, open_tds, _ = _connect(None, backend="pytds", encrypt=False)
        assert open_tds.call_args.kwargs["cafile"] is None

    def test_adbc_insisted_on(self):
        with pytest.raises(ob_mssql.InterfaceError, match="dbc install mssql"):
            _connect(_not_found(), backend="adbc")

    def test_another_adbc_error_is_not_a_missing_driver(self):
        refused = adbc_driver_manager.ProgrammingError(
            "Login failed", status_code=adbc_driver_manager.AdbcStatusCode.UNAUTHENTICATED
        )
        with pytest.raises(ob_mssql.OperationalError, match="Login failed"):
            _connect(refused)

    @pytest.mark.parametrize(
        "arguments", [{"trust_server_certificate": True}, {"options": {"a": "b"}}]
    )
    def test_what_python_tds_cannot_do_is_refused(self, arguments):
        with pytest.raises(ob_mssql.NotSupportedError, match=next(iter(arguments))):
            _connect(_not_found(), **arguments)

    def test_a_certificate_without_encryption_is_refused(self):
        with pytest.raises(ob_mssql.ProgrammingError, match="encrypt=False"):
            ob_mssql.connect(encrypt=False, ssl_ca="ca.pem")

    def test_a_timeout_says_what_went_wrong(self):
        timeout = TimeoutError()
        timeout.__cause__ = ConnectionRefusedError("Connection refused")
        with (
            patch("pytds.connect", side_effect=timeout),
            pytest.raises(ob_mssql.OperationalError, match="Connection refused"),
        ):
            ob_mssql.connect(backend="pytds")

    def test_an_older_server_is_refused(self):
        with pytest.raises(ob_mssql.NotSupportedError, match="15.0.4000"):
            _connect(FakeNative("adbc"), session=(15, 3, "15.0.4000"))

    @pytest.mark.parametrize("edition", [5, 8])
    def test_azure_reports_an_old_version(self, edition):
        _connect(FakeNative("adbc"), session=(12, edition, "12.0.2000.8"))

    def test_the_session_reads_dates_as_us_english(self):
        native = FakeNative("adbc", RuntimeError("stop"))
        with (
            patch("adbc_driver_manager.dbapi.connect", return_value=native),
            pytest.raises(RuntimeError),
        ):
            ob_mssql.connect()
        assert native.executed[0].startswith("SET LANGUAGE us_english; SELECT")
        assert native.calls == ["execute", "close"]


# -- signing in with Entra ID --------------------------------------------------

_APP = {"tenant_id": "t-1", "client_id": "c-1", "client_secret": "s@/1"}


class TestEntra:
    @pytest.mark.parametrize(
        "arguments,userinfo,fedauth",
        [
            (
                {"entra_auth": "service_principal", **_APP},
                "c-1%40t-1:s%40%2F1@",
                "ActiveDirectoryServicePrincipal",
            ),
            ({"entra_auth": "managed_identity"}, "", "ActiveDirectoryManagedIdentity"),
            (
                {"entra_auth": "managed_identity", "client_id": "c-1"},
                "c-1@",
                "ActiveDirectoryManagedIdentity",
            ),
            ({"entra_auth": "cli"}, "", "ActiveDirectoryAzCli"),
            ({"entra_auth": "default"}, "", "ActiveDirectoryDefault"),
        ],
    )
    def test_adbc_gets_its_own_token(self, arguments, userinfo, fedauth):
        open_adbc, _, _ = _connect(FakeNative("adbc"), host="sql.test", **arguments)
        parts, params = _uri(open_adbc)
        assert parts.netloc == f"{userinfo}sql.test:1433"
        assert params["fedauth"] == fedauth
        assert params["encrypt"] == "true"

    @pytest.mark.parametrize(
        "arguments,credential,made_with",
        [
            (
                {"entra_auth": "service_principal", **_APP},
                "ClientSecretCredential",
                (("t-1", "c-1", "s@/1"), {}),
            ),
            (
                {"entra_auth": "managed_identity", "client_id": "c-1"},
                "ManagedIdentityCredential",
                ((), {"client_id": "c-1"}),
            ),
            ({"entra_auth": "cli"}, "AzureCliCredential", ((), {})),
            ({"entra_auth": "default"}, "DefaultAzureCredential", ((), {})),
        ],
    )
    def test_python_tds_is_given_one(self, arguments, credential, made_with):
        identity = pytest.importorskip("azure.identity")
        with patch.object(identity, credential) as made:
            made.return_value.__enter__.return_value = made.return_value
            made.return_value.get_token.return_value.token = "the-token"
            _, open_tds, _ = _connect(_not_found(), **arguments)
            sent = open_tds.call_args.kwargs
            assert sent["access_token_callable"]() == "the-token"
        assert (made.call_args.args, made.call_args.kwargs) == made_with
        made.return_value.get_token.assert_called_once_with("https://database.windows.net/.default")
        assert sent["user"] is None and sent["password"] is None

    def test_a_refused_token_is_a_failed_connection(self):
        identity = pytest.importorskip("azure.identity")
        with patch.object(identity, "AzureCliCredential") as made:
            made.return_value.get_token.side_effect = identity.CredentialUnavailableError(
                message="Please run 'az login'"
            )
            _, open_tds, _ = _connect(None, backend="pytds", entra_auth="cli")
            with pytest.raises(ob_mssql.OperationalError, match="az login"):
                open_tds.call_args.kwargs["access_token_callable"]()

    def test_without_azure_identity_the_error_says_what_to_install(self):
        with (
            patch.dict("sys.modules", {"azure.identity": None}),
            pytest.raises(ob_mssql.InterfaceError, match=r"ob-mssql\[entra\]"),
        ):
            _connect(_not_found(), entra_auth="cli")

    @pytest.mark.parametrize(
        "arguments,says",
        [
            ({"entra_auth": "password"}, "one of service_principal, managed_identity"),
            ({"entra_auth": "cli", "user": "me"}, "not both"),
            ({"entra_auth": "cli", "encrypt": False}, "encrypt=True"),
            ({"entra_auth": "cli", "client_id": "c-1"}, "does not use client_id"),
            (
                {"entra_auth": "service_principal", "client_id": "c-1"},
                "needs client_secret, tenant_id",
            ),
            ({"client_id": "c-1"}, "need entra_auth"),
        ],
    )
    def test_settings_that_do_not_fit_are_refused(self, arguments, says):
        with pytest.raises(ob_mssql.ProgrammingError, match=says):
            _connect(FakeNative("adbc"), **arguments)

    @pytest.mark.parametrize(
        "options,says",
        [
            ({"encrypt": "disable"}, "encrypted connection"),
            ({"Encrypt": "FALSE"}, "encrypted connection"),
            ({" ENCRYPT ": "optional"}, "encrypted connection"),
            ({"FedAuth": "ActiveDirectoryDefault"}, "FedAuth"),
            ({"User ID": "me"}, "User ID"),
            ({"pwd": "x"}, "pwd"),
            ({"Resource ID": "/subscriptions/x"}, "Resource ID"),
            ({"clientcertpath": "/x.pem"}, "clientcertpath"),
        ],
    )
    def test_options_cannot_undo_it(self, options, says):
        with pytest.raises(ob_mssql.ProgrammingError, match=says):
            _connect(FakeNative("adbc"), entra_auth="cli", options=options)

    def test_other_options_are_passed_on(self):
        options = {"encrypt": "strict", "ApplicationIntent": "ReadOnly"}
        open_adbc, _, _ = _connect(FakeNative("adbc"), entra_auth="cli", options=options)
        params = _uri(open_adbc)[1]
        assert (params["encrypt"], params["ApplicationIntent"]) == ("strict", "ReadOnly")

    def test_an_invalid_tenant_is_the_drivers_error(self):
        pytest.importorskip("azure.identity")
        with pytest.raises(ob_mssql.ProgrammingError, match="tenant"):
            _connect(
                _not_found(),
                entra_auth="service_principal",
                tenant_id="not a tenant!",
                client_id="c",
                client_secret="s",
            )

    def test_the_secret_is_not_shown(self):
        assert "s@/1" not in repr(EntraSignIn("service_principal", **_APP))


# -- a database that is waking up ----------------------------------------------


def _refused(backend: str, number: int) -> Exception:
    """What each client raises for a sign-in SQL Server refuses with *number*."""
    if backend == "adbc":
        return adbc_driver_manager.OperationalError(
            "refused",
            status_code=adbc_driver_manager.AdbcStatusCode.IO,
            vendor_code=number,
        )
    error = pytds.OperationalError("refused", None)
    error.number = number
    return error


def _silent(backend: str) -> Exception:
    """What each client raises for a sign-in that gets no answer."""
    if backend == "adbc":
        return adbc_driver_manager.OperationalError(
            "timed out", status_code=adbc_driver_manager.AdbcStatusCode.IO
        )
    return TimeoutError("timed out")


class TestWakingUp:
    def _connect(self, backend: str, *answers: Any, seconds: float = 120.0) -> list[float]:
        """Connect with the client giving each of *answers* in turn, on a clock
        that only waiting moves: the waits."""
        waits: list[float] = []
        target = "adbc_driver_manager.dbapi.connect" if backend == "adbc" else "pytds.connect"
        with (
            patch(target, side_effect=answers),
            patch("ob_mssql.cursor.Cursor.execute", autospec=True) as execute,
            patch("ob_mssql.time.sleep", side_effect=waits.append),
            patch("ob_mssql.time.monotonic", side_effect=lambda: sum(waits)),
            patch("ob_mssql._RESUME_SECONDS", seconds),
        ):
            execute.return_value.fetchone.return_value = _SESSION
            ob_mssql.connect(backend=backend)
        return waits

    def test_the_sign_in_is_tried_again(self, backend):
        asleep = [_refused(backend, 40613) for _ in range(3)]
        assert self._connect(backend, *asleep, FakeNative(backend)) == [5.0, 5.0, 5.0]

    def test_python_tds_hides_the_number_in_a_timeout(self):
        """Below ``pytds.connect()``: it tries the sign-in again itself, then
        raises an empty ``TimeoutError`` from the server's error."""
        refused = [_refused("pytds", 40613) for _ in range(2)]
        for error in refused:
            error.msg_no = 40613
        now, waits = [0.0], []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            now[0] += seconds

        with (
            patch("pytds._connect", side_effect=[*refused, FakeNative("pytds")]) as signed_in,
            patch("ob_mssql.cursor.Cursor.execute", autospec=True) as execute,
            patch("pytds.utils.time.time", side_effect=lambda: now[0]),
            patch("pytds.utils.time.sleep", side_effect=wait),
        ):
            execute.return_value.fetchone.return_value = _SESSION
            ob_mssql.connect(backend="pytds")
        assert signed_in.call_count == 3
        assert waits == [15, 5.0, 15, 5.0]

    def test_another_error_is_raised_at_once(self, backend):
        with pytest.raises(ob_mssql.OperationalError, match="refused"):
            self._connect(backend, _refused(backend, 18456))

    def test_a_database_that_stays_away_is_given_up(self, backend):
        asleep = [_refused(backend, 40613) for _ in range(4)]
        with pytest.raises(ob_mssql.OperationalError, match="refused"):
            self._connect(backend, *asleep, seconds=10.0)

    def test_one_that_is_not_answered_is_waited_for(self, backend):
        answers = [_refused(backend, 40613), _silent(backend), _refused(backend, 40613)]
        assert self._connect(backend, *answers, FakeNative(backend)) == [5.0, 5.0, 5.0]

    def test_a_server_that_never_answered_is_not(self, backend):
        with pytest.raises(ob_mssql.OperationalError, match="timed out"):
            self._connect(backend, _silent(backend))

    def test_a_refusal_ends_the_wait(self, backend):
        with pytest.raises(ob_mssql.OperationalError, match="refused"):
            self._connect(backend, _refused(backend, 40613), _refused(backend, 18456))

    def test_an_error_being_handled_is_not_the_cause(self, backend):
        """A program may connect elsewhere while it handles a 40613."""
        try:
            raise _refused(backend, 40613)
        except (adbc_driver_manager.Error, pytds.Error):
            with pytest.raises(ob_mssql.OperationalError, match="refused"):
                self._connect(backend, _refused(backend, 18456))

    def test_the_last_sign_in_ends_in_time(self, backend):
        """Each sign-in takes all the time it is given."""
        now, given = [0.0], []

        def sign_in(*_: Any, **sent: Any) -> Any:
            if backend == "adbc":
                query = parse_qs(urlsplit(sent["db_kwargs"]["uri"]).query)
                seconds = float(query.get("dial timeout", ["15"])[0])
            else:
                seconds = sent["login_timeout"]
            given.append(seconds)
            now[0] += seconds
            raise _refused(backend, 40613)

        def wait(seconds: float) -> None:
            now[0] += seconds

        target = "adbc_driver_manager.dbapi.connect" if backend == "adbc" else "pytds.connect"
        with (
            patch(target, side_effect=sign_in),
            patch("ob_mssql.time.sleep", side_effect=wait),
            patch("ob_mssql.time.monotonic", side_effect=lambda: now[0]),
            patch("ob_mssql._RESUME_SECONDS", 50.0),
            pytest.raises(ob_mssql.OperationalError, match="refused"),
        ):
            ob_mssql.connect(backend=backend)
        assert given == [15, 15, 10]
        assert now == [50]


# -- python-tds's certificate check --------------------------------------------


def _certificate(common_name: str, names: list[x509.GeneralName]) -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
    )
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
    return builder.sign(key, hashes.SHA256())


_AZURE = [x509.DNSName("*.database.windows.net"), x509.DNSName("*.db.windows.net")]


@pytest.mark.parametrize(
    "common_name,names,host,covered",
    [
        ("sql.test", [], "SQL.test", True),
        ("sql.test", [], "other.test", False),
        ("*.sql.test", [], "a.sql.test", True),
        ("x", _AZURE, "mine.database.windows.net", True),
        ("x", _AZURE, "a.b.database.windows.net", False),
        ("x", _AZURE, "database.windows.net", False),
        # A common name counts only without alternative names.
        ("sql.test", _AZURE, "sql.test", False),
        ("x", [x509.DNSName("*.net")], "windows.net", False),
        ("x", [x509.IPAddress(ipaddress.ip_address("10.0.0.1"))], "10.0.0.1", True),
        ("x", [x509.IPAddress(ipaddress.ip_address("10.0.0.1"))], "10.0.0.2", False),
        ("x", [x509.DNSName("10.0.0.1")], "10.0.0.1", False),
    ],
)
def test_python_tds_checks_the_host(common_name, names, host, covered):
    from OpenSSL.crypto import X509

    cert = X509.from_cryptography(_certificate(common_name, names))
    assert pytds.tls.validate_host(cert=cert, name=host.encode()) is covered


def test_a_text_column_is_a_string():
    from ob_mssql.type_codes import type_object_for

    assert type_object_for(pa.string()) is STRING
