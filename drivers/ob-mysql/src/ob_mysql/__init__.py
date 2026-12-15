# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-mysql — OrionBelt Semantic Layer driver for MySQL 8.0.17+ (PEP 249 DB-API 2.0).

MySQL is read through the ADBC MySQL driver (Arrow-native, from the ADBC
Driver Foundry) when it is installed, and through PyMySQL otherwise. OBML
queries are compiled to MySQL SQL via the OrionBelt REST API running in
single-model mode.

The ADBC driver is not on PyPI; it installs with ``dbc install mysql`` (``pip
install dbc``), and the OrionBelt Docker images carry it. Both clients return
one Arrow schema for a result (see :mod:`ob_mysql.arrow_types`).

PyMySQL is the fallback rather than mysql-connector-python because concurrent
fetches stay concurrent: mysql-connector-python releases the GIL once or more
per row, and threads fetching at once spent most of their time handing it
over (100k rows: 0.08 s alone, 21 s for ten threads).

Usage::

    import ob_mysql

    conn = ob_mysql.connect(database="mydb", user="me", password="secret")
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote, urlencode

from ob_mysql.connection import Backend, Connection
from ob_mysql.exceptions import (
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
)

# PEP 249 module-level constants
apilevel = "2.0"
threadsafety = 1  # threads may share the module but not connections
paramstyle = "format"  # %s placeholders, escaped on the client by either backend

#: The name the ADBC driver manager finds the MySQL driver's manifest under.
ADBC_DRIVER = "mysql"


def _adbc_uri(
    *,
    host: str,
    port: int,
    database: str,
    user: str | None,
    password: str | None,
    charset: str,
    client_name: str | None,
) -> str:
    """The ADBC driver's ``mysql://`` URI.

    ``tls=preferred`` encrypts whenever the server offers TLS, without
    verifying its certificate, as PyMySQL and the MySQL clients do by default;
    the driver's own default is no TLS at all. The client name goes in
    ``connectionAttributes``: any other parameter the driver does not know it
    sets as a session variable, which MySQL refuses. It has no comma, where the
    driver would start another attribute: ``connect()`` sees to that.
    """
    userinfo = ""
    if user is not None:
        userinfo = quote(user, safe="")
        if password is not None:
            userinfo += ":" + quote(password, safe="")
        userinfo += "@"
    params = {"tls": "preferred", "charset": charset}
    if client_name is not None:
        params["connectionAttributes"] = f"program_name:{client_name}"
    query = urlencode(params)
    return f"mysql://{userinfo}{host}:{port}/{quote(database, safe='')}?{query}"


#: Makes every later transaction of the session read-only: MySQL refuses a
#: write to any table that is not a temporary one.
_READ_ONLY = "SET SESSION TRANSACTION READ ONLY"


def _connect_adbc(uri: str, *, autocommit: bool = False, read_only: bool = False) -> Any | None:
    """An ADBC connection, or ``None`` when the driver is not installed."""
    try:
        import adbc_driver_manager
        import adbc_driver_manager.dbapi
    except ImportError:
        return None
    try:
        native = adbc_driver_manager.dbapi.connect(
            driver=ADBC_DRIVER, db_kwargs={"uri": uri}, autocommit=autocommit
        )
    except adbc_driver_manager.Error as error:
        # The manager's NOT_FOUND: no manifest or library for the driver.
        if error.status_code == adbc_driver_manager.AdbcStatusCode.NOT_FOUND:
            return None
        raise
    # The driver sets the session's time zone to UTC, which would move
    # ``CURRENT_DATE``, ``NOW()`` and every TIMESTAMP away from the server's
    # own zone, the one PyMySQL's session keeps.
    with native.cursor() as cursor:
        cursor.execute("SET time_zone = @@global.time_zone")
        if read_only:
            cursor.execute(_READ_ONLY)
    if read_only and not autocommit:
        # With autocommit off the driver opens a transaction as it connects,
        # before the statement above, and a session's access mode applies from
        # its next transaction: this one stayed writable. Ending it makes the
        # first transaction the caller gets a read-only one. Session variables
        # are not rolled back.
        native.rollback()
    return native


def connect(
    dsn: str | None = None,
    *,
    host: str = "localhost",
    port: int = 3306,
    database: str = "mysql",
    user: str | None = None,
    password: str | None = None,
    ssl_ca: str | None = None,
    ssl_cert: str | None = None,
    ssl_key: str | None = None,
    charset: str = "utf8mb4",
    backend: Literal["auto", "adbc", "pymysql"] = "auto",
    client_name: str | None = None,
    autocommit: bool = False,
    read_only: bool = False,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open a MySQL connection with OBML support.

    Parameters
    ----------
    dsn : str, optional
        Not used for MySQL — provided for API consistency with other drivers.
    host : str
        MySQL host (default: ``localhost``).
    port : int
        MySQL port (default: ``3306``).
    database : str
        Database name (default: ``mysql``).
    user : str, optional
        Username.
    password : str, optional
        Password.
    ssl_ca : str, optional
        Path to CA certificate file.
    ssl_cert : str, optional
        Path to client certificate file.
    ssl_key : str, optional
        Path to client key file.
    charset : str
        Character set (default: ``utf8mb4`` for full Unicode support).
    backend : str
        ``"auto"`` (default) reads through the ADBC MySQL driver when it is
        installed and through PyMySQL otherwise; ``"adbc"`` or ``"pymysql"``
        insists on one. The ADBC driver takes no certificate files and splits
        connection attributes at commas, so ``"auto"`` with any ``ssl_*`` path,
        or with a ``client_name`` holding a comma, uses PyMySQL.
    client_name : str, optional
        Sent as the ``program_name`` connection attribute, which MySQL shows in
        ``performance_schema.session_connect_attrs``.
    autocommit : bool
        End each statement's transaction as it finishes (default: ``False``,
        the DB-API default). Without it, a ``SELECT`` opens a transaction that
        stays open until ``commit()``, ``rollback()`` or ``close()``: it holds
        a metadata lock on every table it read, and at InnoDB's default
        isolation every later ``SELECT`` reads the snapshot the first one took.
    read_only : bool
        Make the session read-only, so MySQL refuses a write to any table
        that is not a temporary one.
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.
    """
    ssl = {k: v for k, v in (("ca", ssl_ca), ("cert", ssl_cert), ("key", ssl_key)) if v}
    if backend == "adbc" and ssl:
        raise NotSupportedError(
            "The ADBC MySQL driver takes no certificate files; use backend='pymysql' "
            "or 'auto' with ssl_ca / ssl_cert / ssl_key."
        )
    comma = client_name is not None and "," in client_name
    if backend == "adbc" and comma:
        raise NotSupportedError(
            "The ADBC MySQL driver splits connection attributes at commas, so its "
            f"client_name cannot contain one ({client_name!r}); use backend='pymysql' "
            "or 'auto'."
        )

    def open_pymysql() -> Any:
        import pymysql

        return pymysql.connect(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password or "",
            charset=charset,
            ssl=ssl or None,
            program_name=client_name,
            autocommit=autocommit,
            init_command=_READ_ONLY if read_only else None,
        )

    native: Any = None
    if backend != "pymysql" and not ssl and not comma:
        uri = _adbc_uri(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            charset=charset,
            client_name=client_name,
        )
        native = _connect_adbc(uri, autocommit=autocommit, read_only=read_only)
        if native is None and backend == "adbc":
            raise InterfaceError(
                "The ADBC MySQL driver is not installed: run `pip install dbc` and "
                "`dbc install mysql`, or connect with backend='pymysql'."
            )
    chosen: Backend = "adbc" if native is not None else "pymysql"
    return Connection(
        native if native is not None else open_pymysql(),
        backend=chosen,
        ob_api_url=ob_api_url,
        ob_timeout=ob_timeout,
    )


__all__ = [
    "ADBC_DRIVER",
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
