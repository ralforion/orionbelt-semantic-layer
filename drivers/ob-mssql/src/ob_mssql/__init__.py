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

from typing import Any, Literal
from urllib.parse import quote, urlencode

import adbc_driver_manager
import adbc_driver_manager.dbapi
import certifi
import pytds

import ob_mssql.tls  # noqa: F401  (repairs python-tds's certificate check)
from ob_mssql.connection import Backend, Connection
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
    native: Any = None
    with public_errors(connecting=True):
        if backend != "pytds":
            uri = _adbc_uri(
                host=host,
                port=port,
                database=database,
                user=user,
                password=password,
                encrypt=encrypt,
                trust_server_certificate=trust_server_certificate,
                ssl_ca=ssl_ca,
                client_name=client_name,
                options=options or {},
            )
            native = _connect_adbc(uri, autocommit=autocommit)
            if native is None and backend == "adbc":
                raise InterfaceError(
                    "The ADBC SQL Server driver is not installed: run `pip install dbc` and "
                    "`dbc install mssql`, or connect with backend='pytds'."
                )
        chosen: Backend = "adbc" if native is not None else "pytds"
        if native is None:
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
                # Without a file of authorities python-tds does not encrypt.
                cafile=(ssl_ca or certifi.where()) if encrypt else None,
                appname=client_name,
                autocommit=autocommit,
                # Otherwise the first of its attempts gets 1.2 seconds, less
                # than a login over a slow network takes.
                disable_connect_retry=True,
            )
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
