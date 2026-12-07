# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-clickhouse — OrionBelt Semantic Layer driver for ClickHouse (PEP 249 DB-API 2.0).

Requires the OrionBelt REST API running in single-model mode (MODEL_FILE set).
OBML queries are compiled to SQL via ``POST /v1/query/sql``.

Usage::

    import ob_clickhouse

    conn = ob_clickhouse.connect(host="localhost", database="default")
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

from typing import Any

import clickhouse_connect

from ob_clickhouse.connection import Connection
from ob_clickhouse.exceptions import (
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
paramstyle = "pyformat"  # clickhouse-connect uses %(name)s placeholders

#: The ``readonly`` level a read-only connection asks for. Level 2 refuses
#: writes and DDL like level 1, but still lets a query change settings, which
#: clickhouse-connect sends with queries.
_READ_ONLY_LEVEL = "2"


def connect(
    *,
    host: str = "localhost",
    port: int = 8123,
    username: str = "default",
    password: str = "",
    database: str = "default",
    secure: bool = False,
    read_only: bool = False,
    # Extra clickhouse-connect kwargs
    settings: dict[str, Any] | None = None,
    client_name: str | None = None,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open a ClickHouse connection with OBML support.

    Parameters
    ----------
    host : str
        ClickHouse host (default: ``localhost``).
    port : int
        ClickHouse HTTP port (default: ``8123``).
    username : str
        Username (default: ``default``).
    password : str
        Password (default: empty string).
    database : str
        Database name (default: ``default``).
    secure : bool
        Use HTTPS (default: ``False``).
    read_only : bool
        Have the server refuse writes and DDL on this connection, with the
        ``readonly`` setting at level 2 (default: ``False``). Left as it is
        when ``settings`` sets ``readonly`` or the user's profile already
        does: a read-only profile may not change it.
    settings : dict, optional
        Extra ClickHouse server settings.
    client_name : str, optional
        Put in front of the HTTP User-Agent, as ``name/version``; ClickHouse
        shows it as ``http_user_agent`` in ``system.query_log``.
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.
    """
    client_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "database": database,
        "secure": secure,
    }
    if settings:
        client_kwargs["settings"] = settings
    if client_name is not None:
        client_kwargs["client_name"] = client_name

    client = clickhouse_connect.get_client(**client_kwargs)
    if read_only:
        _refuse_writes(client)
    return Connection(
        client,
        ob_api_url=ob_api_url,
        ob_timeout=ob_timeout,
    )


def _refuse_writes(client: Any) -> None:
    """Set ``readonly`` on ``client``'s queries, unless it is set already.

    A user whose profile sets ``readonly`` may not change it: clickhouse-connect
    refuses the setting, and the server would refuse every query that sent it.
    """
    if client.get_client_setting("readonly") is not None:
        return
    profile = client.server_settings.get("readonly")
    if profile is not None and profile.value != "0":
        return
    client.set_client_setting("readonly", _READ_ONLY_LEVEL)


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
