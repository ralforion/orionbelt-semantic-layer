# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-mssql: OrionBelt Semantic Layer driver for SQL Server 2022 and later, and
Azure SQL Database (PEP 249 DB-API 2.0).

SQL Server is read through the Columnar ADBC driver (Arrow-native) when it is
installed, and through python-tds otherwise. Neither needs ODBC. OBML queries
are compiled to SQL Server's SQL via the OrionBelt REST API running in
single-model mode.

The ADBC driver is not on PyPI; it installs with ``dbc install mssql`` (``pip
install dbc``). Both clients return one Arrow schema for a result (see
:mod:`ob_mssql.arrow_types`).

Usage::

    import ob_mssql

    conn = ob_mssql.connect(host="sql.example.com", database="sales",
                            user="me", password="secret")
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import quote, urlencode

import adbc_driver_manager
import adbc_driver_manager.dbapi
import certifi
import pytds

import ob_mssql.tls  # noqa: F401  (repairs python-tds's certificate check)
from ob_mssql.connection import Backend, Connection
from ob_mssql.entra import EntraAuth, EntraSignIn, check_options
from ob_mssql.exceptions import (
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    Warning,
    public_errors,
)

# PEP 249 module-level constants
apilevel = "2.0"
threadsafety = 1  # threads may share the module but not connections
paramstyle = "format"  # %s placeholders, written in as literals (ob_mssql.parameters)

#: The name the ADBC driver manager finds the driver's manifest under.
ADBC_DRIVER = "mssql"

#: The oldest release the dialect writes SQL for: 2022 is the first with
#: ``DATETRUNC``, ``GREATEST`` and ``GENERATE_SERIES``.
MINIMUM_SERVER_VERSION = 16

#: ``SERVERPROPERTY('EngineEdition')`` of the editions installed from a release.
#: Azure's report an old version number whatever they can do.
_INSTALLED_EDITIONS = frozenset({1, 2, 3, 4})

#: Every session reads dates and numbers written as text as US English does,
#: whatever language the login has: under French, ``'2026-01-05'`` compared with
#: a ``DATETIME`` is the first of May. Then the version of the server.
_OPEN_SESSION = (
    "SET LANGUAGE us_english; "
    "SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS INT), "
    "CAST(SERVERPROPERTY('EngineEdition') AS INT), "
    "CAST(SERVERPROPERTY('ProductVersion') AS NVARCHAR(128))"
)


def _adbc_uri(
    *,
    host: str,
    port: int,
    database: str | None,
    user: str | None,
    password: str | None,
    encrypt: bool,
    trust_server_certificate: bool,
    ssl_ca: str | None,
    client_name: str | None,
    options: dict[str, str],
) -> str:
    """The ADBC driver's ``mssql://`` URI.

    ``encrypt`` is always written: left out, the driver does not encrypt.
    """
    userinfo = ""
    if user is not None:
        userinfo = quote(user, safe="")
        if password is not None:
            userinfo += ":" + quote(password, safe="")
        userinfo += "@"
    params = {"encrypt": "true" if encrypt else "disable"}
    if encrypt:
        params["TrustServerCertificate"] = "true" if trust_server_certificate else "false"
    if ssl_ca is not None:
        params["certificate"] = ssl_ca
    if database is not None:
        params["database"] = database
    if client_name is not None:
        params["app name"] = client_name
    params.update(options)
    address = f"[{host}]" if ":" in host else host
    return f"mssql://{userinfo}{address}:{port}?{urlencode(params, quote_via=quote)}"


def _connect_adbc(uri: str, *, autocommit: bool) -> Any | None:
    """An ADBC connection, or ``None`` when the driver is not installed."""
    try:
        return adbc_driver_manager.dbapi.connect(
            driver=ADBC_DRIVER, db_kwargs={"uri": uri}, autocommit=autocommit
        )
    except adbc_driver_manager.Error as error:
        # The manager's NOT_FOUND: no manifest or library for the driver.
        if error.status_code == adbc_driver_manager.AdbcStatusCode.NOT_FOUND:
            return None
        raise


#: The error of a serverless Azure SQL database that is paused: the sign-in that
#: gets it wakes the database, and one a little later is let in.
_RESUMING = 40613

#: How long to keep signing in to a database that is waking up, and how often.
_RESUME_SECONDS = 120.0
_RESUME_INTERVAL_SECONDS = 5.0

#: How long one sign-in may take: both clients' own default.
_SIGN_IN_SECONDS = 15.0


def _error_number(error: BaseException | None) -> int | None:
    """SQL Server's error number for *error*: its own, or its cause's. python-tds
    tries a refused sign-in again itself, and then raises a timeout whose cause
    has the number."""
    while error is not None:
        number = getattr(error, "vendor_code", None) or getattr(error, "number", None)
        if number:
            return int(number)
        error = error.__cause__
    return None


def _when_awake[T](sign_in: Callable[[float], T]) -> T:
    """*sign_in*'s result, tried again while the database wakes up. It is given
    the seconds it may take.

    Once the server has said that it is waking the database, a sign-in it does
    not answer, which has no error number, is waited for too: Azure SQL let one
    time out between two refusals.
    """
    give_up = time.monotonic() + _RESUME_SECONDS
    waking = False
    while True:
        try:
            return sign_in(min(_SIGN_IN_SECONDS, give_up - time.monotonic()))
        except OperationalError as error:
            number = _error_number(error)
            waking = number == _RESUMING or (waking and number is None)
            left = give_up - time.monotonic() - _RESUME_INTERVAL_SECONDS
            # Less than a second is no time to sign in.
            if not waking or left < 1:
                raise
        time.sleep(_RESUME_INTERVAL_SECONDS)


def _dial_timeout(seconds: float) -> dict[str, str]:
    """The ADBC driver's parameter for a sign-in that may take less than usual."""
    return {"dial timeout": str(int(seconds))} if seconds < _SIGN_IN_SECONDS else {}


def _open_session(connection: Connection) -> None:
    """Set the session up, and refuse a server older than the dialect needs."""
    with connection.cursor() as cursor:
        row = cursor.execute(_OPEN_SESSION).fetchone()
    assert row is not None
    major, edition, version = row
    if edition in _INSTALLED_EDITIONS and major < MINIMUM_SERVER_VERSION:
        raise NotSupportedError(
            f"SQL Server {version} is not supported: OrionBelt writes SQL for "
            "SQL Server 2022 (16.0) and later, and for Azure SQL Database."
        )


def connect(
    host: str = "localhost",
    *,
    port: int = 1433,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    entra_auth: EntraAuth | None = None,
    tenant_id: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    encrypt: bool = True,
    trust_server_certificate: bool = False,
    ssl_ca: str | None = None,
    backend: Literal["auto", "adbc", "pytds"] = "auto",
    client_name: str | None = None,
    autocommit: bool = False,
    options: dict[str, str] | None = None,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open a SQL Server or Azure SQL connection with OBML support.

    Refuses a server older than SQL Server 2022 with :class:`NotSupportedError`.
    A client's error is raised as the :mod:`ob_mssql.exceptions` class of the
    same name, here and from every connection and cursor method; a connection
    that fails is an :class:`OperationalError`.

    A serverless Azure SQL database that is paused wakes up when it is connected
    to: this then waits for it, for up to two minutes.

    Parameters
    ----------
    host : str
        Server host (default: ``localhost``).
    port : int
        Server port (default: ``1433``). A named instance is reached by its port.
    database : str, optional
        Database name (default: the login's own).
    user : str, optional
        SQL login.
    password : str, optional
        Password.
    entra_auth : str, optional
        Sign in to Azure SQL with Microsoft Entra ID instead of a user and
        password: ``"service_principal"`` (an app registration: ``tenant_id``,
        ``client_id`` and ``client_secret``), ``"managed_identity"`` (the Azure
        resource this runs on, or the one ``client_id`` names), ``"cli"`` (the
        account ``az login`` signed in) or ``"default"`` (the first of these
        that Azure's own search order finds). Through python-tds, needs
        ``pip install "ob-mssql[entra]"``.
    tenant_id, client_id, client_secret : str, optional
        For ``entra_auth``, as above.
    encrypt : bool
        Encrypt the connection and check the server's certificate (default:
        ``True``, which Azure SQL requires). ``False`` sends everything in the
        clear, the password included.
    trust_server_certificate : bool
        Encrypt, but accept any certificate, such as the one SQL Server signs
        itself when it is given none (default: ``False``). Someone in between
        could then read the connection. ADBC only.
    ssl_ca : str, optional
        Path to a PEM file with the authority that signed the server's
        certificate, when it is not a public one.
    backend : str
        ``"auto"`` (default) reads through the ADBC driver when it is installed
        and through python-tds otherwise; ``"adbc"`` or ``"pytds"`` insists on
        one.
    client_name : str, optional
        Sent as the application name, which ``sys.dm_exec_sessions`` shows as
        ``program_name``.
    autocommit : bool
        End each statement's transaction as it finishes (default: ``False``,
        the DB-API default).
    options : dict, optional
        Further parameters of the ADBC driver's connection string, such as
        ``{"ApplicationIntent": "ReadOnly"}``. ADBC only; one here wins.
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.
    """
    if not encrypt and (trust_server_certificate or ssl_ca is not None):
        raise ProgrammingError(
            "encrypt=False uses no certificate: leave out trust_server_certificate and ssl_ca."
        )
    entra: EntraSignIn | None = None
    if entra_auth is not None:
        if user is not None or password is not None:
            raise ProgrammingError("Sign in with entra_auth or with user and password, not both.")
        if not encrypt:
            raise ProgrammingError(
                "entra_auth needs encrypt=True: a token is not sent in the clear."
            )
        entra = EntraSignIn(entra_auth, tenant_id, client_id, client_secret)
        check_options(options or {})
    elif tenant_id is not None or client_id is not None or client_secret is not None:
        raise ProgrammingError("tenant_id, client_id and client_secret need entra_auth.")

    def sign_in(seconds: float) -> tuple[Any, Backend]:
        with public_errors(connecting=True):
            if backend != "pytds":
                adbc_user, adbc_password, adbc_options = (
                    entra.adbc() if entra is not None else (user, password, {})
                )
                uri = _adbc_uri(
                    host=host,
                    port=port,
                    database=database,
                    user=adbc_user,
                    password=adbc_password,
                    encrypt=encrypt,
                    trust_server_certificate=trust_server_certificate,
                    ssl_ca=ssl_ca,
                    client_name=client_name,
                    options=adbc_options | _dial_timeout(seconds) | (options or {}),
                )
                native = _connect_adbc(uri, autocommit=autocommit)
                if native is not None:
                    return native, "adbc"
                if backend == "adbc":
                    raise InterfaceError(
                        "The ADBC SQL Server driver is not installed: run `pip install dbc` and "
                        "`dbc install mssql`, or connect with backend='pytds'."
                    )
            for name, given in (
                ("trust_server_certificate", trust_server_certificate),
                ("options", options),
            ):
                if given:
                    raise NotSupportedError(
                        f"{name} needs the ADBC SQL Server driver (`pip install dbc`, "
                        "`dbc install mssql`): python-tds has no such setting. To check a "
                        "certificate no public authority signed, pass ssl_ca."
                    )
            native = pytds.connect(
                host,
                port=port,
                database=database,
                user=user,
                password=password,
                access_token_callable=entra.token() if entra is not None else None,
                cafile=(ssl_ca or certifi.where()) if encrypt else None,
                appname=client_name,
                autocommit=autocommit,
                login_timeout=seconds,
                disable_connect_retry=True,
            )
            return native, "pytds"

    native, chosen = _when_awake(sign_in)
    connection = Connection(
        native, backend=chosen, autocommit=autocommit, ob_api_url=ob_api_url, ob_timeout=ob_timeout
    )
    try:
        _open_session(connection)
    except BaseException:
        connection.close()
        raise
    return connection


__all__ = [
    "ADBC_DRIVER",
    "MINIMUM_SERVER_VERSION",
    "Connection",
    "DataError",
    "DatabaseError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "Warning",
    "apilevel",
    "connect",
    "paramstyle",
    "threadsafety",
]
