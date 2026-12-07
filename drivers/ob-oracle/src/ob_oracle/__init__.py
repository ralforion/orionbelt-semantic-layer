# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-oracle: OrionBelt Semantic Layer driver for Oracle Database 23ai and later
(PEP 249 DB-API 2.0).

Reads Oracle through python-oracledb in thin mode: pure Python, no Oracle
Instant Client. Every query is read as Arrow (see :mod:`ob_oracle.cursor`), with
a ``NUMBER(p, s)`` as the exact decimal it is.

OBML queries are compiled to SQL via ``POST /v1/query/sql`` of an OrionBelt
REST API in single-model mode.

Usage::

    import ob_oracle

    conn = ob_oracle.connect(
        host="db.example.com", service_name="FREEPDB1", user="me", password="secret"
    )
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

from typing import Any

import oracledb

from ob_oracle.connection import Connection
from ob_oracle.cursor import DEFAULT_BATCH_SIZE
from ob_oracle.exceptions import (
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
paramstyle = "named"  # python-oracledb binds :name (and :1)

#: The oldest Oracle release the dialect writes SQL for: 23ai is the first with
#: a ``BOOLEAN`` type and a ``SELECT`` without ``FROM``, which that SQL uses.
MINIMUM_SERVER_RELEASE = 23

#: How every session OBSL opens reads text, numbers and the order of text,
#: whatever the client machine or the database defaults to.
#:
#: python-oracledb sets a session's language from the client, and Oracle reads a
#: value without a type of its own through it: text compared with a date
#: (``DD-MON-RR`` by default), a date written as text, a number with a comma for
#: its point (``NLS_NUMERIC_CHARACTERS``). The SQL OBSL writes types every
#: value it can (``DATE '2026-01-01'``); these settings decide the rest, as
#: ISO text and a point, which the other engines read and write. A date keeps
#: its time of day, which an Oracle ``DATE`` has, and ``2026-01-01`` reads as
#: its midnight. ``BINARY`` sort and comparison order and compare text by its
#: characters, as the other engines do, not by a linguistic collation.
#:
#: Not the time zone: the SQL never reads the session's (``SYSTIMESTAMP``, or a
#: zone it names).
SESSION_SETTINGS = (
    "ALTER SESSION SET"
    " NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'"
    " NLS_TIMESTAMP_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF'"
    " NLS_TIMESTAMP_TZ_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF TZH:TZM'"
    " NLS_NUMERIC_CHARACTERS = '.,'"
    " NLS_SORT = BINARY"
    " NLS_COMP = BINARY"
)


def _quoted(name: str) -> str:
    """*name* as a quoted Oracle identifier."""
    return '"' + name.replace('"', '""') + '"'


def connect(
    dsn: str | None = None,
    *,
    host: str = "localhost",
    port: int = 1521,
    service_name: str | None = None,
    user: str | None = None,
    password: str | None = None,
    schema: str | None = None,
    client_name: str | None = None,
    autocommit: bool = False,
    read_only: bool = False,
    options: dict[str, Any] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open an Oracle connection with OBML support (python-oracledb, thin mode).

    Refuses a server older than Oracle Database 23ai with
    :class:`NotSupportedError`. A python-oracledb error is raised as the
    :mod:`ob_oracle.exceptions` class of the same name, here and from every
    connection and cursor method.

    Parameters
    ----------
    dsn : str, optional
        An Easy Connect string (``host:port/service``), a connect descriptor or
        a ``tnsnames.ora`` alias; overrides ``host``, ``port`` and
        ``service_name``.
    host : str
        Database host (default: ``localhost``).
    port : int
        Listener port (default: ``1521``).
    service_name : str, optional
        The database service, a pluggable database's (``FREEPDB1``, say).
    user : str, optional
        Username.
    password : str, optional
        Password.
    schema : str, optional
        Sets the session's ``CURRENT_SCHEMA``, which an unqualified table
        name is read in. Quoted: written as stored, upper case unless it was
        created quoted.
    client_name : str, optional
        Sent as the session's ``PROGRAM``, which ``V$SESSION`` shows. A
        ``program`` in ``options`` wins.
    autocommit : bool
        End each statement's transaction as it finishes (default: ``False``,
        the DB-API default). A query takes no locks in Oracle and opens no
        transaction, so this matters for writes only.
    read_only : bool
        Open the session read-only (``ALTER SESSION SET READ_ONLY = TRUE``,
        Oracle 23ai and later), so Oracle refuses any write or DDL with
        ORA-28193. A guard against a statement that should not write, not a
        permission: the session may set it back, as any user may.
    options : dict, optional
        Further python-oracledb ``connect()`` arguments, such as
        ``tcp_connect_timeout`` or ``ssl_server_dn_match``.
    batch_size : int
        Rows each Arrow batch of a result carries (default: 10,000).
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.

    Every session reads text, numbers and the order of text as
    :data:`SESSION_SETTINGS` says.
    """
    arguments: dict[str, Any] = dict(options) if options else {}
    if client_name is not None:
        arguments.setdefault("program", client_name)
    if dsn is None:
        arguments.update(host=host, port=port, service_name=service_name)
    with public_errors():
        native = oracledb.connect(dsn=dsn, user=user, password=password, **arguments)
        try:
            release = int(native.version.split(".", 1)[0])
            if release < MINIMUM_SERVER_RELEASE:
                raise NotSupportedError(
                    f"Oracle Database {native.version} is not supported: OrionBelt writes SQL "
                    f"for Oracle Database {MINIMUM_SERVER_RELEASE}ai and later."
                )
            native.autocommit = autocommit
            cursor = native.cursor()
            try:
                cursor.execute(SESSION_SETTINGS)
                if schema:
                    cursor.execute(f"ALTER SESSION SET CURRENT_SCHEMA = {_quoted(schema)}")
                if read_only:
                    cursor.execute("ALTER SESSION SET READ_ONLY = TRUE")
            finally:
                cursor.close()
        except Exception:
            native.close()
            raise
    return Connection(
        native,
        ob_api_url=ob_api_url,
        ob_timeout=ob_timeout,
        batch_size=batch_size,
    )


__all__ = [
    "MINIMUM_SERVER_RELEASE",
    "SESSION_SETTINGS",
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
