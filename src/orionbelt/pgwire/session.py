# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What one pgwire connection has set for itself: the zone its queries are in.

A connection is served by one asyncio task, so its settings live in a context
variable bound when the session opens (:func:`begin_connection`). The router
is shared by every connection and reads them from there.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class ConnectionSettings:
    """The settings a connection changed with ``SET``.

    ``timezone`` is the zone ``SET TIME ZONE`` named, which the connection's
    queries are compiled in; ``None`` for the model's own. ``reported_timezone``
    is the zone the client was last told is the session's (``TimeZone``), in
    which it shows a ``timestamptz``.
    """

    timezone: str | None = None
    reported_timezone: str = "UTC"


_settings: ContextVar[ConnectionSettings | None] = ContextVar(
    "pgwire_connection_settings", default=None
)


def begin_connection() -> ConnectionSettings:
    """Bind fresh settings to the connection this task now serves."""
    settings = ConnectionSettings()
    _settings.set(settings)
    return settings


def connection_settings() -> ConnectionSettings:
    """The settings of the connection this task serves.

    Outside a connection, as when the router is called directly, settings no
    ``SET`` reaches: each call gets the defaults.
    """
    return _settings.get() or ConnectionSettings()
