# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Authentication handlers for the Flight SQL server.

When OBSL's shared auth subsystem is on (``AUTH_MODE=api_key`` or ``oidc``),
the Flight server authenticates each call's credential (an API key, or under
``oidc`` also the IdP's access token) two ways, because clients differ on how
they send it:

* :class:`AuthMiddlewareFactory` reads it from the call headers. This is the
  path every current client takes - see the long note below. It keeps the
  authenticated caller for the call (:func:`caller_of`), so the server can
  run the call as that caller and session ownership holds on Flight too.
* :class:`SharedKeyAuthHandler` answers Flight's legacy ``Handshake``, kept for
  anything that still speaks it.

Both take an *authenticate* function: it returns the caller, or raises
:class:`CredentialRejected` (refused: gRPC ``UNAUTHENTICATED``) or
:class:`ScopeMissing` (``PERMISSION_DENIED``), whose message the client sees.
See docs/guide/authentication.md.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Mapping
from typing import Any

from pyarrow import flight


class CredentialRejected(Exception):
    """The credential did not authenticate. The message is sent to the client."""


class ScopeMissing(Exception):
    """The caller authenticated but may not use Flight. Sent to the client.

    ``caller`` is who authenticated, for the audit log.
    """

    def __init__(self, message: str, caller: Any = None) -> None:
        super().__init__(message)
        self.caller = caller


#: Returns the caller a credential authenticates as; raises CredentialRejected
#: or ScopeMissing.
Authenticate = Callable[[str], Any]


def _audit(outcome: str, *, sign_in: bool, caller: Any = None, reason: str | None = None) -> None:
    """One audit event: a sign-in (ok or refused), or a call refused (``AUDIT_LOG``)."""
    from orionbelt.auth import Principal
    from orionbelt.auth.audit import record

    record(
        surface="flight",
        action="sign-in" if sign_in else "call",
        outcome=outcome,
        principal=caller if isinstance(caller, Principal) else None,
        reason=reason,
    )


def _check(authenticate: Authenticate, credential: str, *, sign_in: bool = False) -> Any:
    """Run ``authenticate``, turning its refusals into Flight errors.

    A refusal is audited, and so is a ``sign_in`` that succeeds: the
    handshake. Other calls authenticate on every RPC; one event each would
    drown the log.
    """
    try:
        caller = authenticate(credential)
    except CredentialRejected as exc:
        _audit("refused", sign_in=sign_in, reason="invalid_credential")
        raise flight.FlightUnauthenticatedError(str(exc)) from None
    except ScopeMissing as exc:
        _audit("refused", sign_in=sign_in, caller=exc.caller, reason="insufficient_scope")
        raise flight.FlightUnauthorizedError(str(exc)) from None
    if sign_in:
        _audit("ok", sign_in=True, caller=caller)
    return caller


def _decode_token(token: Any) -> str:
    """Coerce a handshake token (bytes or str) to a plain string."""
    if isinstance(token, bytes):
        return token.decode("utf-8", errors="replace")
    return str(token)


class NoopAuthHandler(flight.ServerAuthHandler):  # type: ignore[misc]
    """No authentication — accept all connections."""

    def authenticate(self, outgoing: Any, incoming: Any) -> None:
        """Accept all connections without authentication."""

    def is_valid(self, token: bytes) -> str:
        """All tokens are valid — return empty peer identity."""
        return ""


class SharedKeyAuthHandler(flight.ServerAuthHandler):  # type: ignore[misc]
    """Authenticate the legacy handshake's credential against OBSL's auth.

    The client sends its credential as the Basic-auth password (the username
    is ignored) or as the raw handshake token. On success the echoed token is
    reused as the session token, which ``is_valid`` re-checks on every
    subsequent call.
    """

    def __init__(self, authenticate: Authenticate, *, header_auth_installed: bool = False) -> None:
        super().__init__()
        self._authenticate = authenticate
        self._header_auth_installed = header_auth_installed

    def authenticate(self, outgoing: Any, incoming: Any) -> None:
        # Two protocols arrive here. The legacy Handshake puts the key on the
        # stream. AuthenticateBasicToken - what every current client speaks -
        # reuses the same RPC but puts the key in a header and sends nothing,
        # so this read fails with "Stream is closed". That error was the whole
        # symptom: it is not a broken client, it is a client speaking the
        # newer of the two protocols this RPC carries.
        try:
            token = incoming.read()
        except OSError:
            token = b""
        if not token:
            if self._header_auth_installed:
                # The middleware read the header, validated it, and will return
                # the bearer token in the response. Nothing to do here.
                return
            raise flight.FlightUnauthenticatedError(
                "No API key on the handshake stream. This server accepts the "
                "legacy handshake only; enable api_key mode for header auth."
            )
        _check(self._authenticate, _decode_token(token), sign_in=True)
        outgoing.write(token)

    def is_valid(self, token: bytes) -> str:
        if not token and self._header_auth_installed:
            # A client that authenticated by header never handshook, so there
            # is no token here to check. Rejecting it would veto every current
            # client - which is exactly what this server did. The middleware
            # has already accepted or refused this call; say nothing and let
            # its answer stand. Never reachable unless that middleware is
            # installed: ``build_shared_auth`` is the only way to set this,
            # and it builds the pair together.
            return ""
        _check(self._authenticate, _decode_token(token))
        return "authenticated"


# ---------------------------------------------------------------------------
# Header-based authentication (what ADBC actually speaks)
# ---------------------------------------------------------------------------
#
# ``ServerAuthHandler`` implements Flight's *legacy* ``Handshake``. No current
# client uses it: ADBC and pyarrow's own ``authenticate_basic_token`` both call
# ``AuthenticateBasicToken``, the Flight SQL standard, which carries the
# credential in an ``authorization`` header and expects the *response* to carry
# the issued bearer token in one. A handshake handler can do neither - it reads
# a stream that this RPC does not open, and writes to a stream the client does
# not read - so with ``AUTH_MODE=api_key`` every ADBC connection failed with
# "Stream is closed" whether the key was right or wrong.
#
# Middleware sees the headers on every call and can set them on the way out,
# which is the whole protocol. Three spellings are accepted, and they are the
# three a client actually sends:
#
#     authorization: Basic  <base64(user:key)>   ADBC username/password
#     authorization: Bearer <key>                ADBC authorization_header
#     x-api-key: <key>                           the header REST uses
#
# The username in the Basic form is ignored, as it was by the handshake
# handler: OBSL has API keys, not accounts.

AUTH_MIDDLEWARE_KEY = "obsl_auth"

_BEARER_PREFIX = "bearer "
_BASIC_PREFIX = "basic "

#: Where pyarrow puts the token a legacy handshake issued.
_HANDSHAKE_TOKEN_HEADER = "auth-token-bin"


def _is_handshake(info: Any) -> bool:
    """Whether this call is the Handshake RPC itself."""
    try:
        return bool(getattr(info, "method", None) == flight.FlightMethod.HANDSHAKE)
    except AttributeError:  # pragma: no cover - older pyarrow without the enum
        return False


#: The headers a client puts a credential in. Offering one of these and no key
#: is a different thing from offering nothing, and must not be read as silence.
_CREDENTIAL_HEADERS = ("x-api-key", "authorization", _HANDSHAKE_TOKEN_HEADER)


def _presents_a_credential(headers: Mapping[str, Any]) -> bool:
    """Whether the call offered a credential at all, valid or not.

    An ``authorization: Basic`` whose password is empty parses to no key, the
    same as a call that sent no header - but the two mean opposite things. One
    is a client that tried and has nothing; the other is a legacy client about
    to send its key on the handshake stream. Only the second may pass.
    """
    lowered = {str(k).lower() for k in headers}
    return any(name in lowered for name in _CREDENTIAL_HEADERS)


def _credential_from_headers(headers: Mapping[str, Any]) -> str | None:
    """The API key a call carries, in whichever of the three forms it used.

    ``None`` means no key could be read - which is not the same as no key
    having been offered. Callers that care about the difference ask
    :func:`_presents_a_credential`.
    """
    lowered: dict[str, Any] = {str(k).lower(): v for k, v in headers.items()}

    def first(name: str) -> str | None:
        value = lowered.get(name)
        if value is None:
            return None
        if isinstance(value, list | tuple):
            value = value[0] if value else None
        if value is None:
            return None
        return _decode_token(value)

    api_key = first("x-api-key")
    if api_key:
        return api_key

    # What a legacy handshake issues, sent on every call after it. The token
    # is the key itself (``authenticate`` echoes it back), so it validates the
    # same way - without this, a handshake would succeed and every call after
    # it would be refused.
    handshake_token = first(_HANDSHAKE_TOKEN_HEADER)
    if handshake_token:
        return handshake_token

    authorization = first("authorization")
    if not authorization:
        return None
    if authorization.lower().startswith(_BEARER_PREFIX):
        return authorization[len(_BEARER_PREFIX) :].strip() or None
    if authorization.lower().startswith(_BASIC_PREFIX):
        encoded = authorization[len(_BASIC_PREFIX) :].strip()
        # ADBC sends this unpadded, which ``b64decode`` rejects outright - so
        # a correct key looked like no key at all, and the client was told to
        # send one it had already sent. Padding is re-added rather than the
        # error tolerated: an undecodable credential and an absent one deserve
        # different answers.
        encoded += "=" * (-len(encoded) % 4)
        try:
            decoded = base64.b64decode(encoded).decode("utf-8", errors="replace")
        except (ValueError, binascii.Error):
            return None
        # ``user:key`` - the username is ignored; OBSL has keys, not accounts.
        _, _, key = decoded.partition(":")
        return key or None
    return None


class _AuthMiddleware(flight.ServerMiddleware):  # type: ignore[misc]
    """Carries the issued bearer token back to the client, and the call's caller."""

    def __init__(self, token: str | None, caller: Any = None) -> None:
        super().__init__()
        self._token = token
        self.caller = caller

    @property
    def credential(self) -> str | None:
        """The credential this call authenticated with (an API key or a token)."""
        return self._token

    def sending_headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        # ``AuthenticateBasicToken`` answers with the token to use from here
        # on. Echoing the validated key keeps one secret rather than minting a
        # second one with its own lifetime - the client already holds it, and
        # `Bearer <key>` is a form this same middleware accepts.
        return {"authorization": f"Bearer {self._token}"}


class AuthMiddlewareFactory(flight.ServerMiddlewareFactory):  # type: ignore[misc]
    """Reject any call that does not carry a valid API key.

    Enforced per call rather than once per connection, because that is what
    the protocol gives us: a Flight client may open several streams, and a
    ticket issued to one caller must not be redeemable by another.
    """

    def __init__(
        self, authenticate: Authenticate, *, handshake_handler_installed: bool = False
    ) -> None:
        super().__init__()
        self._authenticate = authenticate
        self._handshake_handler_installed = handshake_handler_installed

    def start_call(self, info: Any, headers: Mapping[str, Any]) -> Any:
        credential = _credential_from_headers(headers)
        if credential is None:
            if _presents_a_credential(headers):
                _audit("refused", sign_in=_is_handshake(info), reason="missing_credential")
                # A credential header holding no key - an empty Basic password,
                # a bare "Bearer", undecodable base64. The client offered
                # something and it was not a key; saying so beats letting it
                # through as though it had offered nothing.
                raise flight.FlightUnauthenticatedError(
                    "No API key in the credential header. Send it as "
                    "'authorization: Bearer <key>', 'x-api-key: <key>', or the "
                    "password of a Basic credential."
                )
            if self._handshake_handler_installed and _is_handshake(info):
                # A handshake offering no credential at all is the legacy
                # protocol, where the key travels on the stream - so there is
                # nothing to check here yet, and the ServerAuthHandler refuses
                # it if it is wrong. Only this one call is let through: a
                # handshake that carries a credential header is
                # AuthenticateBasicToken and is validated like any other call.
                return None
            _audit("refused", sign_in=_is_handshake(info), reason="missing_credential")
            raise flight.FlightUnauthenticatedError(
                "Missing API key. Send it as 'authorization: Bearer <key>', "
                "'x-api-key: <key>', or the password of a Basic credential."
            )
        # AuthenticateBasicToken is the client's sign-in; every other call
        # carries the credential again.
        caller = _check(self._authenticate, credential, sign_in=_is_handshake(info))
        return _AuthMiddleware(credential, caller)


def caller_of(context: Any) -> Any:
    """The caller this call authenticated as, or None (no auth on this server).

    Only OBSL's own auth middleware is trusted to say who the caller is.
    """
    middleware = context.get_middleware(AUTH_MIDDLEWARE_KEY)
    return middleware.caller if isinstance(middleware, _AuthMiddleware) else None


def user_credential_of(context: Any) -> str | None:
    """The token a signed-in user called with, for a data source that logs in as them.

    None for an API key (it is not a user's token), for a BI token (no
    identity provider token, so nothing to exchange) and without auth.
    """
    middleware = context.get_middleware(AUTH_MIDDLEWARE_KEY)
    if not isinstance(middleware, _AuthMiddleware):
        return None
    caller = middleware.caller
    if getattr(caller, "kind", None) != "user" or getattr(caller, "token_id", None):
        return None
    return middleware.credential


def _authenticate_with_orionbelt(credential: str) -> Any:
    """OBSL's shared auth: an API key, or under ``oidc`` the IdP's token.

    Every Flight call reads, so the caller must hold ``obsl:read``.
    """
    from orionbelt.auth import SCOPE_READ, AuthError, authenticate

    try:
        principal = authenticate(credential)
    except AuthError as exc:
        raise CredentialRejected(exc.message) from None
    if not principal.has_scope(SCOPE_READ):
        raise ScopeMissing(f"Insufficient scope: requires {SCOPE_READ}", caller=principal)
    return principal


def build_shared_auth(
    authenticate: Authenticate | None = None,
) -> tuple[SharedKeyAuthHandler, dict[str, Any]]:
    """The handler and middleware for shared auth, built as one pair.

    They are returned together because neither is correct alone here. The
    handler must not veto calls that carry no handshake token, and the
    middleware must not refuse the Handshake RPC - each of those concessions
    is safe only because the other half is installed to cover it. Handing back
    a tuple is what stops the two from drifting apart in the caller, which is
    how the production wiring came to refuse every client while the parts
    passed their own tests.
    """
    check = authenticate or _authenticate_with_orionbelt
    handler = SharedKeyAuthHandler(check, header_auth_installed=True)
    middleware = {
        AUTH_MIDDLEWARE_KEY: AuthMiddlewareFactory(check, handshake_handler_installed=True)
    }
    return handler, middleware
