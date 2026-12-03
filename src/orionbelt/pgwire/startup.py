# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""FastAPI lifespan integration for the pgwire surface.

Unlike the Flight server (which runs in a background thread because
``pyarrow.flight`` is blocking), pgwire is asyncio-native so it shares
the FastAPI event loop directly. Step 1 wires only the start/stop seam;
Steps 2+ pass a real router as the ``query_handler``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from orionbelt.auth.pgwire_login import login_summary
from orionbelt.pgwire.router import SemanticRouter
from orionbelt.pgwire.server import PgWireServer, QueryHandler
from orionbelt.service.session_manager import SessionManager
from orionbelt.settings import Settings

logger = logging.getLogger(__name__)


class PgWireRuntime:
    """Holds the server + the asyncio task running ``serve_forever``."""

    def __init__(self, server: PgWireServer, task: asyncio.Task[None]) -> None:
        self.server = server
        self.task = task

    async def shutdown(self) -> None:
        await self.server.stop()
        if not self.task.done():
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task


async def start_pgwire(
    settings: Settings,
    *,
    session_manager: SessionManager | None = None,
    query_handler: QueryHandler | None = None,
    cache: object | None = None,
    cache_config: object | None = None,
) -> PgWireRuntime | None:
    """Bind the pgwire TCP socket and spawn the ``serve_forever`` task.

    Returns ``None`` if ``PGWIRE_ENABLED`` is false. When
    ``query_handler`` is omitted and a ``session_manager`` is supplied
    we build a :class:`SemanticRouter` bound to the manager — that is
    the production path used by the FastAPI lifespan. Tests that don't
    need semantic routing can pass a stub handler directly.
    """

    if not settings.pgwire_enabled:
        return None

    handler: QueryHandler | None = query_handler
    if handler is None and session_manager is not None:
        router = SemanticRouter(
            session_manager=session_manager,
            default_dialect=settings.db_vendor,
            cache=cache,
            cache_config=cache_config,
            list_sessions=not settings.disable_session_list,
        )
        handler = router.handle

    # Before the listener binds: a misconfiguration stops startup rather than
    # quietly answering ``N`` to every SSLRequest, which would leave clients
    # connecting in the clear against a configuration that reads as encrypted.
    from orionbelt.auth import (
        MODE_OIDC,
        AuthConfigError,
        get_api_keys,
        get_mode,
        get_token_store,
    )
    from orionbelt.service.tls import TLSConfigError, load_listener_tls

    try:
        tls = load_listener_tls(
            settings.pgwire_tls_cert,
            settings.pgwire_tls_key,
            settings.pgwire_tls_client_ca,
            prefix="PGWIRE",
        )
    except TLSConfigError as exc:
        raise RuntimeError(f"pgwire TLS configuration is unusable: {exc}") from None

    # Under AUTH_MODE=oidc a client logs in with an API key, with an access
    # token over TLS, or with a BI token (SCRAM, its id as the user name).
    # With none of them available nobody could connect.
    if get_mode() == MODE_OIDC and not get_api_keys() and tls is None and get_token_store() is None:
        raise AuthConfigError(
            "PGWIRE_ENABLED with AUTH_MODE=oidc needs API_KEYS, PGWIRE_TLS_CERT or "
            "TOKEN_STORE_PATH: an access token is accepted only over TLS."
        )

    server = PgWireServer(
        host=settings.pgwire_host,
        port=settings.pgwire_port,
        auth_mode=settings.pgwire_auth_mode,
        max_connections=settings.pgwire_max_connections,
        query_timeout_seconds=float(settings.pgwire_query_timeout_seconds),
        auth_timeout_seconds=float(settings.pgwire_auth_timeout_seconds),
        query_handler=handler,
        tls=tls,
    )
    bound = await server.start()
    task = asyncio.create_task(server.serve_forever(), name="pgwire-server")
    logger.info(
        "pgwire surface enabled on %s:%d (%s, TLS %s, semantic=%s)",
        settings.pgwire_host,
        bound,
        login_summary(settings.pgwire_auth_mode, tls=tls is not None),
        "on" if tls is not None else "off",
        handler is not None,
    )
    return PgWireRuntime(server=server, task=task)
