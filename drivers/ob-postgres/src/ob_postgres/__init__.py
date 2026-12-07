# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-postgres — OrionBelt Semantic Layer driver for PostgreSQL (PEP 249 DB-API 2.0).

Uses ``adbc-driver-postgresql`` for native Arrow support.  ADBC provides
zero-copy Arrow results directly from the PostgreSQL wire protocol, enabling
efficient Arrow Flight SQL streaming.

Requires the OrionBelt REST API running in single-model mode (MODEL_FILE set).
OBML queries are compiled to SQL via ``POST /v1/query/sql``.

Usage::

    import ob_postgres

    conn = ob_postgres.connect(dbname="mydb", user="me", password="secret")
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, quote_plus, urlencode

import adbc_driver_postgresql.dbapi

from ob_postgres.connection import Connection
from ob_postgres.exceptions import (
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
paramstyle = "qmark"  # ADBC uses ? placeholders


def _build_pg_uri(
    *,
    host: str,
    port: int,
    dbname: str,
    user: str | None,
    password: str | None,
    sslmode: str | None,
) -> str:
    """Build a PostgreSQL connection URI from keyword arguments."""
    userinfo = ""
    if user is not None:
        userinfo = quote_plus(user)
        if password is not None:
            userinfo += f":{quote_plus(password)}"
        userinfo += "@"
    params: dict[str, str] = {}
    if sslmode is not None:
        params["sslmode"] = sslmode
    query = f"?{urlencode(params)}" if params else ""
    return f"postgresql://{userinfo}{host}:{port}/{dbname}{query}"


def connect(
    dsn: str | None = None,
    *,
    host: str = "localhost",
    port: int = 5432,
    dbname: str = "postgres",
    user: str | None = None,
    password: str | None = None,
    sslmode: str | None = None,
    schema: str | None = None,
    options: dict[str, Any] | None = None,
    client_name: str | None = None,
    autocommit: bool = False,
    read_only: bool = False,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open a PostgreSQL connection with OBML support (ADBC driver).

    Parameters
    ----------
    dsn : str, optional
        Full PostgreSQL URI (overrides individual params).
    host : str
        PostgreSQL host (default: ``localhost``).
    port : int
        PostgreSQL port (default: ``5432``).
    dbname : str
        Database name (default: ``postgres``).
    user : str, optional
        Username.
    password : str, optional
        Password.
    sslmode : str, optional
        SSL mode (``disable``, ``require``, ``verify-full``, etc.).
    schema : str, optional
        PostgreSQL schema — sets ``search_path`` after connecting.
    options : dict, optional
        Extra connection options (added as URI query parameters). Its
        ``options`` entry, libpq's startup settings such as
        ``-cstatement_timeout=1000``, is kept, with ``schema`` and
        ``read_only`` added after it.
    client_name : str, optional
        Sent as ``application_name``, which Postgres shows in
        ``pg_stat_activity``. An ``application_name`` in ``options`` wins, and
        a ``dsn`` is used as given.
    autocommit : bool
        End each statement's transaction as it finishes (default: ``False``,
        the DB-API default). Without it, a ``SELECT`` opens a transaction that
        stays open, holding a lock on every table it read, until ``commit()``,
        ``rollback()`` or ``close()``.
    read_only : bool
        Open the session read-only, so Postgres refuses any write
        (``default_transaction_read_only``). Sent as a startup option, as
        ``schema`` is, so a connection pooler in front of Postgres has to pass
        ``options`` through. Not with a ``dsn``: add
        ``options=-cdefault_transaction_read_only%3Don`` to it instead.
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.
    """
    if dsn is not None:
        if read_only:
            raise NotSupportedError(
                "read_only applies to connection parameters, not a dsn; add "
                "options=-cdefault_transaction_read_only%3Don to the dsn instead."
            )
        uri = dsn
    else:
        extra_options = dict(options) if options else {}
        if client_name is not None:
            extra_options.setdefault("application_name", client_name)
        # Settings the server applies as the session starts: libpq's
        # ``options``, one ``-c`` per setting, after any the caller passed
        # there (a ``statement_timeout``, say), which a later one would
        # otherwise have replaced.
        startup = [extra_options["options"]] if extra_options.get("options") else []
        if schema:
            startup.append(f"-csearch_path={schema}")
        if read_only:
            startup.append("-cdefault_transaction_read_only=on")
        if startup:
            extra_options["options"] = " ".join(startup)

        uri = _build_pg_uri(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            sslmode=sslmode,
        )
        if extra_options:
            sep = "&" if "?" in uri else "?"
            # ``quote``, not urlencode's default ``quote_plus``: libpq does
            # not read a ``+`` in a URI as a space, so the two ``-c``
            # settings above arrived as one search_path that named no schema.
            uri += sep + urlencode(extra_options, quote_via=quote)

    native = adbc_driver_postgresql.dbapi.connect(uri, autocommit=autocommit)

    return Connection(
        native,
        ob_api_url=ob_api_url,
        ob_timeout=ob_timeout,
    )


__all__ = [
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
