# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ob-bigquery — OrionBelt Semantic Layer driver for BigQuery (PEP 249 DB-API 2.0).

Requires the OrionBelt REST API running in single-model mode (MODEL_FILE set).
OBML queries are compiled to SQL via ``POST /v1/query/sql``.

Usage::

    import ob_bigquery

    conn = ob_bigquery.connect(project="my-gcp-project")
    with conn.cursor() as cur:
        cur.execute("select:\\n  dimensions:\\n    - Region\\n  measures:\\n    - Revenue")
        print(cur.fetchall())
"""

from __future__ import annotations

import json
from typing import Any

from google.api_core.client_info import ClientInfo
from google.cloud import bigquery

from ob_bigquery.connection import Connection
from ob_bigquery.exceptions import (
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
paramstyle = "pyformat"  # BigQuery uses %(name)s placeholders


def connect(
    *,
    project: str | None = None,
    credentials: Any = None,
    credentials_file: str | None = None,
    credentials_json: bytes | str | None = None,
    access_token: str | None = None,
    location: str | None = None,
    client_name: str | None = None,
    # OrionBelt parameters
    ob_api_url: str = "http://localhost:8000",
    ob_timeout: int = 30,
) -> Connection:
    """Open a BigQuery connection with OBML support.

    Parameters
    ----------
    project : str, optional
        GCP project ID. If not set, uses Application Default Credentials project.
    credentials : google.auth.credentials.Credentials, optional
        Explicit credentials object. If not set, uses ADC.
    credentials_file : str, optional
        Path to a service account JSON key file. Alternative to setting
        ``GOOGLE_APPLICATION_CREDENTIALS`` env var.
    credentials_json : bytes or str, optional
        The content of a ``credentials_file``, in its place: for a caller
        that read the file once and signs in with what it read.
    access_token : str, optional
        A Google access token to call BigQuery with, such as one Google's
        security token service issued for a federated user. It is not
        refreshed: connect again with a new one before it expires.
    location : str, optional
        Default dataset location (e.g. ``US``, ``EU``).
    client_name : str, optional
        Put in front of the User-Agent of the client's requests, as
        ``name/version``.
    ob_api_url : str
        OrionBelt REST API URL (must be running in single-model mode).
    ob_timeout : int
        HTTP timeout in seconds for OBML compilation.
    """
    if access_token is not None and credentials is None:
        from google.oauth2.credentials import Credentials as TokenCredentials

        credentials = TokenCredentials(token=access_token)  # type: ignore[no-untyped-call]
    if credentials_file is not None and credentials_json is not None:
        raise ValueError("Give credentials_file or credentials_json, not both")
    if credentials_json is not None and credentials is None:
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
            json.loads(credentials_json)
        )
    if credentials_file is not None and credentials is None:
        from google.oauth2 import service_account

        # google-auth annotates the class but not this constructor, so a
        # typed caller has to say it knows.
        credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
            credentials_file
        )

    client_kwargs: dict[str, Any] = {}
    if project is not None:
        client_kwargs["project"] = project
    if credentials is not None:
        client_kwargs["credentials"] = credentials
    if location is not None:
        client_kwargs["location"] = location
    if client_name is not None:
        # Untyped in google-api-core, as the service account constructor above.
        client_kwargs["client_info"] = ClientInfo(user_agent=client_name)  # type: ignore[no-untyped-call]

    native = bigquery.Client(**client_kwargs)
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
