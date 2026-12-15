# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Arrow Flight SQL server for OrionBelt Semantic Layer."""

from __future__ import annotations

import functools
import inspect
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import Any, cast

import pyarrow as pa
from orionbelt.auth import Binding, bind_principal, current_principal, reset_principal
from orionbelt.compiler.sql_translator import (
    SQLTranslationError,
    bind_placeholders,
    count_placeholders,
    placeholder_arrow_schema,
    strip_where_for_schema,
)
from orionbelt.service.user_login import DataSourceSignInError
from pyarrow import flight

from ob_flight import server_catalog, server_execution, server_routing
from ob_flight.auth import caller_of, user_credential_of
from ob_flight.datasources import DataSource
from ob_flight.db_router import connect as db_connect
from ob_flight.flight_sql import (
    ACTION_CLOSE_PREPARED_STATEMENT,
    ACTION_CREATE_PREPARED_STATEMENT,
    CATALOG_SCHEMA,
    CMD_GET_CATALOGS,
    CMD_GET_COLUMNS,
    CMD_GET_CROSS_REFERENCE,
    CMD_GET_DB_SCHEMAS,
    CMD_GET_EXPORTED_KEYS,
    CMD_GET_IMPORTED_KEYS,
    CMD_GET_PRIMARY_KEYS,
    CMD_GET_SQL_INFO,
    CMD_GET_TABLE_TYPES,
    CMD_GET_TABLES,
    CMD_GET_XDBC_TYPE_INFO,
    CMD_PREPARED_STATEMENT_QUERY,
    CMD_STATEMENT_QUERY,
    COLUMNS_SCHEMA,
    DB_SCHEMA_SCHEMA,
    FOREIGN_KEYS_SCHEMA,
    PRIMARY_KEYS_SCHEMA,
    SQL_INFO_SCHEMA,
    TABLE_SCHEMA_NO_SCHEMA,
    TABLE_TYPES_SCHEMA,
    build_prepared_statement_result,
    is_flight_sql_command,
    parse_any,
    parse_create_prepared_statement,
    parse_include_schema,
    parse_prepared_statement_handle,
    parse_statement_query,
    tables_response_schema,
)
from ob_flight.server_routing import (
    _ROUTING_MIDDLEWARE_KEY,
    _SessionRoutingFactory,
    _SessionRoutingMiddleware,
)

logger = logging.getLogger("ob_flight.server")

__all__ = [
    "_ROUTING_MIDDLEWARE_KEY",
    "OBFlightServer",
    "_SessionRoutingFactory",
    "_SessionRoutingMiddleware",
    "db_connect",
]


# Flight SQL catalog command type URLs that return metadata (no DB
# execution), each mapped to the schema ``get_flight_info`` must advertise.
#
# The advertised schema has to equal what ``do_get`` actually streams. A JDBC
# client reads FlightInfo first and treats a mismatch as an empty response;
# ADBC refuses the stream outright ("endpoint 0 returned inconsistent
# schema"). Keeping the set and the schemas in one mapping means a new
# command cannot be added to the routing without also declaring its shape.
#
# ``CMD_GET_XDBC_TYPE_INFO`` is deliberately ``info: utf8`` rather than the
# Flight SQL spec shape: ``handle_catalog_command`` streams an empty
# single-column table for it, and agreeing with the stream matters more than
# agreeing with the spec while that stays true.
_CATALOG_COMMAND_SCHEMAS = {
    CMD_GET_CATALOGS: CATALOG_SCHEMA,
    CMD_GET_DB_SCHEMAS: DB_SCHEMA_SCHEMA,
    # ``CommandGetTables`` alone has two shapes. The map holds the default
    # (``include_schema`` absent, so false); ``get_flight_info`` overrides it
    # per request via ``tables_response_schema``.
    CMD_GET_TABLES: TABLE_SCHEMA_NO_SCHEMA,
    CMD_GET_TABLE_TYPES: TABLE_TYPES_SCHEMA,
    CMD_GET_SQL_INFO: SQL_INFO_SCHEMA,
    CMD_GET_XDBC_TYPE_INFO: pa.schema([pa.field("info", pa.utf8())]),
    CMD_GET_PRIMARY_KEYS: PRIMARY_KEYS_SCHEMA,
    # FlightSql.proto gives imported / exported / cross-reference one
    # shared foreign-key schema; only GetPrimaryKeys uses the six-column one.
    CMD_GET_IMPORTED_KEYS: FOREIGN_KEYS_SCHEMA,
    CMD_GET_EXPORTED_KEYS: FOREIGN_KEYS_SCHEMA,
    CMD_GET_CROSS_REFERENCE: FOREIGN_KEYS_SCHEMA,
    CMD_GET_COLUMNS: COLUMNS_SCHEMA,
}

_CATALOG_COMMANDS = frozenset(_CATALOG_COMMAND_SCHEMAS)

# Catalog query modes — re-exported from server_execution for back-compat.
_MODE_SEMANTIC = server_execution._MODE_SEMANTIC
_MODE_CATALOG = server_execution._MODE_CATALOG
_MODE_REJECTED = server_execution._MODE_REJECTED

# Back-compat name retained while callers transition.
_CATALOG_VIRTUAL_TABLES = server_execution._METADATA_VIEW_NAMES


#: First slot of a prepared entry whose statement still carries ``?``. The
#: entry holds the client's original SQL rather than a compiled query, and
#: stays unusable until ``do_put`` binds values and replaces it.
_UNBOUND = "__unbound__"


def _bound_values(table: Any) -> list[Any]:
    """The bound parameter values, in order, from a DoPut parameter batch.

    Flight SQL sends one column per parameter. A client that binds no rows -
    ADBC does this when a statement is executed without values - yields an
    empty list, which ``bind_placeholders`` then rejects by count rather than
    guessing.

    More than one row is a *parameter set*: the client asks for the statement
    to run once per row. That is a real Flight SQL feature and this does not
    implement it, so it is refused rather than served by reading row 0 and
    discarding the rest - which would answer a different question than the one
    asked, and look like a correct answer.
    """
    if table.num_rows == 0:
        return []
    if table.num_rows > 1:
        raise flight.FlightServerError(
            f"Bound {table.num_rows} parameter rows; OBSL executes a prepared "
            "statement once per bind. Parameter sets (one execution per row) "
            "are not supported - execute once per row instead."
        )
    return [table.column(i)[0].as_py() for i in range(table.num_columns)]


def _bind_caller(context: Any) -> Binding | None:
    """Bind the call's caller and, for a signed-in user, their token; None without auth."""
    caller = caller_of(context)
    if caller is None:
        return None
    return bind_principal(caller, user_credential_of(context))


#: Codes that refuse the caller rather than fail its request.
_REFUSALS = frozenset({"UNKNOWN_TICKET"})


def _reason_of(exc: BaseException) -> str:
    """A failure's code: the ``[CODE]`` its message opens with, else its type."""
    match = re.match(r"\[([A-Z_]+)\]", str(exc))
    return match.group(1) if match else type(exc).__name__


#: What the current Flight call is querying (model, data source), filled by
#: ``do_get`` before it runs, so a failure is recorded as that query's.
_CALL_QUERY: ContextVar[dict[str, str | None] | None] = ContextVar(
    "obsl_flight_call_query", default=None
)


def _audit_failure(
    rpc: str,
    exc: BaseException,
    *,
    reason: str | None = None,
    query: dict[str, str | None] | None = None,
) -> None:
    """One audit event for a Flight call that failed or was refused (``AUDIT_LOG``).

    A call that was running a query (``query``) is recorded as that query.
    """
    from orionbelt.auth.audit import audit_enabled, record

    if not audit_enabled():
        return
    code = reason or _reason_of(exc)
    refused = code in _REFUSALS or isinstance(
        exc, (flight.FlightUnauthenticatedError, flight.FlightUnauthorizedError)
    )
    record(
        surface="flight",
        action="query" if query else f"call {rpc}",
        outcome="refused" if refused else "error",
        principal=current_principal(),
        reason=code,
        **(query or {}),
    )


def _query_of(cache_meta: dict[str, Any] | None) -> dict[str, str | None]:
    """The model and data source a semantic query reads (``prepare_sql`` notes them)."""
    query = (cache_meta or {}).get("query")
    return dict(query) if isinstance(query, dict) else {}


def _audit_query(query: dict[str, str | None], *, outcome: str) -> None:
    """One audit event for a semantic query this call ran (``AUDIT_LOG``)."""
    from orionbelt.auth.audit import audit_enabled, record

    if not audit_enabled():
        return
    record(
        surface="flight",
        action="query",
        outcome=outcome,
        principal=current_principal(),
        **query,
    )


def _flight_error(exc: DataSourceSignInError) -> flight.FlightError:
    """The Flight error for a data source that could not log in as the user."""
    if exc.status == 401:
        return flight.FlightUnauthenticatedError(str(exc))
    if exc.status == 503:
        return flight.FlightUnavailableError(str(exc))
    return flight.FlightUnauthorizedError(str(exc))


def _as_caller[RPC: Callable[..., Any]](method: RPC) -> RPC:
    """Run a Flight RPC as the caller its credential authenticated as.

    Binds the caller (``orionbelt.auth.bind_principal``) so the session
    manager only shows the caller's own sessions, as on REST. Without auth
    there is no caller and nothing is bound.

    A generator RPC (``do_action``, ``list_flights``) is bound one step at a
    time: pyarrow runs each ``next()`` in a context of its own, so a binding
    made in one step is gone in the next and cannot be reset there.

    A data source that logs in as the user and cannot (no signed-in user, or
    the warehouse refused) answers with the matching Flight error.
    """
    if inspect.isgeneratorfunction(method):

        @functools.wraps(method)
        def generator(self: Any, context: Any, *args: Any, **kwargs: Any) -> Iterator[Any]:
            inner = method(self, context, *args, **kwargs)
            try:
                while True:
                    binding = _bind_caller(context)
                    try:
                        item = next(inner)
                    except StopIteration:
                        return
                    except DataSourceSignInError as exc:
                        error = _flight_error(exc)
                        _audit_failure(method.__name__, error, reason=exc.code)
                        raise error from None
                    except Exception as exc:
                        _audit_failure(method.__name__, exc)
                        raise
                    finally:
                        if binding is not None:
                            reset_principal(binding)
                    yield item
            finally:
                inner.close()

        return cast(RPC, generator)

    @functools.wraps(method)
    def call(self: Any, context: Any, *args: Any, **kwargs: Any) -> Any:
        binding = _bind_caller(context)
        query: dict[str, str | None] = {}
        running = _CALL_QUERY.set(query)
        try:
            return method(self, context, *args, **kwargs)
        except DataSourceSignInError as exc:
            error = _flight_error(exc)
            _audit_failure(method.__name__, error, reason=exc.code, query=query)
            raise error from None
        except Exception as exc:
            _audit_failure(method.__name__, exc, query=query)
            raise
        finally:
            _CALL_QUERY.reset(running)
            if binding is not None:
                reset_principal(binding)

    return cast(RPC, call)


class OBFlightServer(flight.FlightServerBase):  # type: ignore[misc]
    """Arrow Flight server that compiles OBML queries via the OrionBelt pipeline.

    Runs inside the orionbelt-api process with direct access to
    CompilationPipeline and SessionManager — no HTTP hop.

    Handles Flight SQL protocol commands (protobuf) for DBeaver/JDBC compatibility
    in addition to plain-text SQL and OBML queries.
    """

    def __init__(
        self,
        location: str = "grpc://0.0.0.0:8815",
        *,
        auth_handler: flight.ServerAuthHandler | None = None,
        auth_middleware: dict[str, Any] | None = None,
        tls_certificates: list[tuple[bytes, bytes]] | None = None,
        verify_client: bool = False,
        root_certificates: bytes | None = None,
        session_manager: Any = None,
        default_dialect: str = "duckdb",
        batch_size: int = 1024,
        cache: Any = None,
        cache_config: Any = None,
    ) -> None:
        # Header auth is middleware, not a ``ServerAuthHandler``: the standard
        # ``AuthenticateBasicToken`` carries the credential in a header and
        # expects the issued token back in one, and a handshake handler can do
        # neither. See ``ob_flight.auth``.
        middleware: dict[str, Any] = {_ROUTING_MIDDLEWARE_KEY: _SessionRoutingFactory()}
        middleware.update(auth_middleware or {})
        # TLS is pyarrow's to implement; ours to configure. ``tls_certificates``
        # is a list of (cert, key) byte pairs, and ``verify_client`` +
        # ``root_certificates`` turn on mutual TLS. Passed only when set, so a
        # plaintext server constructs exactly as it did before.
        tls_kwargs: dict[str, Any] = {}
        if tls_certificates:
            tls_kwargs["tls_certificates"] = tls_certificates
        if verify_client:
            tls_kwargs["verify_client"] = True
        if root_certificates is not None:
            tls_kwargs["root_certificates"] = root_certificates

        super().__init__(
            location,
            auth_handler=auth_handler,
            middleware=middleware,
            **tls_kwargs,
        )
        self._session_manager = session_manager
        self._default_dialect = default_dialect
        self._batch_size = batch_size
        # Freshness-driven result cache + config. When ``cache`` is None
        # (or its backend is "noop") the Flight path skips all cache ops.
        # Wired from app.py lifespan so the Flight surface participates
        # in the same TTL / heartbeat contracts as REST /query/execute.
        self._cache = cache
        self._cache_config = cache_config
        self._lock = threading.Lock()
        # Pending queries: ticket_id -> (payload, timestamp, owner). Payload is one
        # of: ``("sql", sql, dialect, cache_meta|None, advertised_schema|None)``,
        # ``("catalog", type_url, body_hex)``, or
        # ``("obsql_catalog_table", pa.Table)`` — so the element types are
        # heterogeneous (str / dict / pa.Schema / pa.Table). Use ``tuple[Any, ...]``.
        self._pending: dict[str, tuple[tuple[Any, ...], float, Any]] = {}
        # Prepared statements: handle_hex -> (kind_or_sql, dialect_or_table,
        # schema, cache_meta|None). Element 2 is either the dialect string
        # (regular SQL) or a precomputed ``pa.Table`` (catalog mode marked
        # by ``kind_or_sql == "__catalog__"``), so the tuple's middle
        # elements are heterogeneous — Any here, narrowed at the read site.
        self._prepared: dict[str, tuple[Any, ...]] = {}
        # Current binding of a parameterised handle: handle_hex -> (compiled
        # sql, dialect, cache_meta). Held apart from ``_prepared`` so binding
        # never consumes the template. A prepared statement exists to be
        # executed more than once, and overwriting the entry with its first
        # bound form made the second execute fail with "takes no parameters".
        self._bound: dict[str, tuple[Any, ...]] = {}
        # Who created each prepared statement: handle_hex -> caller. A ticket
        # carries its creator in ``_pending``. Both are usable by that caller
        # only, so one user cannot redeem, bind, run or close another's - the
        # ids are random but they travel (logs, a shared notebook).
        self._prepared_owner: dict[str, Any] = {}
        # TTL for pending tickets (seconds) — entries older than this are evicted
        self._pending_ttl = 300

    @staticmethod
    def _caller() -> Any:
        """The caller this RPC runs as (bound by ``_as_caller``); None without auth."""
        return current_principal()

    def _store_pending(self, ticket_id: str, payload: tuple[Any, ...]) -> None:
        """Store a pending query for the current caller, evicting stale entries."""
        now = time.monotonic()
        with self._lock:
            # Evict expired entries
            expired = [
                k for k, (_, ts, _o) in self._pending.items() if now - ts > self._pending_ttl
            ]
            for k in expired:
                del self._pending[k]
            self._pending[ticket_id] = (payload, now, self._caller())

    def _pop_pending(self, ticket_id: str) -> tuple[str, ...] | None:
        """Pop the current caller's pending query; None if not found, expired or not theirs.

        Another caller's ticket is answered as unknown and left in place: it is
        not theirs to redeem, nor to use up.
        """
        now = time.monotonic()
        with self._lock:
            entry = self._pending.get(ticket_id)
            if entry is None or entry[2] != self._caller():
                return None
            del self._pending[ticket_id]
        payload, ts, _owner = entry
        if now - ts > self._pending_ttl:
            return None
        return payload

    def _put_prepared(self, handle_hex: str, entry: tuple[Any, ...]) -> None:
        """Register a prepared statement as the current caller's."""
        self._prepared[handle_hex] = entry
        self._prepared_owner[handle_hex] = self._caller()

    def _own_prepared(self, handle_hex: str) -> tuple[Any, ...] | None:
        """The prepared statement behind ``handle_hex`` if it is the caller's, else None."""
        entry = self._prepared.get(handle_hex)
        if entry is None or self._prepared_owner.get(handle_hex) != self._caller():
            return None
        return entry

    def _close_prepared(self, handle_hex: str) -> None:
        """Drop the caller's prepared statement; another caller's is left alone."""
        if self._own_prepared(handle_hex) is None:
            return
        self._prepared.pop(handle_hex, None)
        self._bound.pop(handle_hex, None)
        self._prepared_owner.pop(handle_hex, None)

    # ------------------------------------------------------------------
    # Session / model routing — delegates to ``server_routing``.
    # ------------------------------------------------------------------
    @staticmethod
    def _selector_from_context(
        context: flight.ServerCallContext | None,
    ) -> str | None:
        return server_routing.selector_from_context(context)

    def _list_available_model_names(self) -> list[str]:
        return server_routing.list_available_model_names(self)

    def _reachable_model_names(self, context: flight.ServerCallContext | None) -> list[str]:
        return server_routing.reachable_model_names(self, context)

    def _resolve_model_by_name(
        self,
        stashed_name: str,
        context: flight.ServerCallContext | None,
    ) -> Any:
        return server_routing.resolve_model_by_name(self, stashed_name, context)

    def _get_model(self, context: flight.ServerCallContext | None = None) -> tuple[Any, str]:
        return server_routing.get_model(self, context)

    def _resolve_target(
        self, context: flight.ServerCallContext | None = None
    ) -> tuple[Any, Any, str]:
        return server_routing.resolve_target(self, context)

    def _stamp_model(self, store: Any, session_id: str) -> tuple[Any, str]:
        return server_routing.stamp_model(self, store, session_id)

    @staticmethod
    def _format_unknown_model_error(selector: str, available: list[str]) -> str:
        return server_routing.format_unknown_model_error(selector, available)

    @staticmethod
    def _format_ambiguous_model_error(available: list[str]) -> str:
        return server_routing.format_ambiguous_model_error(available)

    # ------------------------------------------------------------------
    # SQL classification / preparation / execution — delegates to
    # ``server_execution``.
    # ------------------------------------------------------------------
    def _classify_sql(self, sql: str, model: Any) -> str:
        return server_execution.classify_sql(self, sql, model)

    def _semantic_result_schema(
        self,
        query: Any,
        model: Any,
        context: flight.ServerCallContext | None = None,
        dialect: str | None = None,
    ) -> pa.Schema:
        return server_execution.semantic_result_schema(self, query, model, context, dialect)

    def _prepare_sql(
        self,
        sql: str,
        context: flight.ServerCallContext | None = None,
    ) -> tuple[str, str, Any, pa.Schema | None, str, dict[str, Any] | None]:
        return server_execution.prepare_sql(self, sql, context)

    def _build_cache_meta(
        self,
        *,
        compiled_sql: str,
        dialect: str,
        context: flight.ServerCallContext | None,
        physical_tables: list[str],
        source: DataSource | None = None,
        key_sql: str | None = None,
    ) -> dict[str, Any] | None:
        return server_execution.build_cache_meta(
            self,
            compiled_sql=compiled_sql,
            dialect=dialect,
            context=context,
            physical_tables=physical_tables,
            source=source,
            key_sql=key_sql,
        )

    @staticmethod
    def _source_for(model: Any, dialect: str, compiled: Any = None) -> DataSource | None:
        return server_execution.source_for(model, dialect, compiled)

    @staticmethod
    def _reject_write_operation(sql: str) -> None:
        server_execution.reject_write_operation(sql)

    def _compile_obml(
        self,
        obml: dict[str, Any],
        model: Any,
        dialect: str,
        store: Any = None,
        timezone: str | None = None,
    ) -> tuple[Any, Any]:
        return server_execution.compile_obml(self, obml, model, dialect, store, timezone)

    def _execute_sql(
        self,
        sql: str,
        dialect: str,
        cache_meta: dict[str, Any] | None = None,
        result_schema: pa.Schema | None = None,
        source: DataSource | None = None,
    ) -> flight.RecordBatchStream:
        return server_execution.execute_sql(self, sql, dialect, cache_meta, result_schema, source)

    def _cache_get_table(self, key: str) -> pa.Table | None:
        return server_execution.cache_get_table(self, key)

    def _cache_put_table(self, table: pa.Table, cache_meta: dict[str, Any]) -> None:
        server_execution.cache_put_table(self, table, cache_meta)

    # ------------------------------------------------------------------
    # Catalog / metadata — delegates to ``server_catalog``.
    # ------------------------------------------------------------------
    def _handle_catalog_sql(self, sql: str, model: Any) -> pa.Table:
        return server_catalog.handle_catalog_sql(self, sql, model)

    def _handle_catalog_sql_unprojected(self, sql: str, model: Any) -> pa.Table:
        """The catalog view with its full column set, for typing parameters."""
        return server_catalog.handle_catalog_sql(self, sql, model, project=False)

    @staticmethod
    def _catalog_tables_table(model: Any) -> pa.Table:
        return server_catalog.catalog_tables_table(model)

    @staticmethod
    def _catalog_columns_table(model: Any) -> pa.Table:
        return server_catalog.catalog_columns_table(model)

    @staticmethod
    def _catalog_empty_table() -> pa.Table:
        return server_catalog.catalog_empty_table()

    def _catalog_scalar_probe_table(self, ast: Any) -> pa.Table:
        return server_catalog.catalog_scalar_probe_table(ast)

    @staticmethod
    def _detect_virtual_table(sql: str) -> str | None:
        return server_catalog.detect_virtual_table(sql)

    def _query_virtual_table(
        self,
        vt_name: str,
        context: flight.ServerCallContext | None = None,
    ) -> flight.RecordBatchStream:
        return server_catalog.query_virtual_table(self, vt_name, context)

    def _probe_schema(self, sql: str, dialect: str, source: DataSource | None = None) -> pa.Schema:
        return server_catalog.probe_schema(self, sql, dialect, source)

    def _resolve_model_for_catalog(
        self,
        catalog_filter: str | None,
        context: flight.ServerCallContext | None,
        db_schema_filter: str | None = None,
    ) -> Any:
        return server_catalog.resolve_model_for_catalog(
            self, catalog_filter, context, db_schema_filter
        )

    def _build_tables_from_model(
        self,
        context: flight.ServerCallContext | None = None,
        *,
        table_filter: str | None = None,
        catalog_filter: str | None = None,
        db_schema_filter: str | None = None,
        include_schema: bool = True,
    ) -> pa.Table:
        return server_catalog.build_tables_from_model(
            self,
            context,
            table_filter=table_filter,
            catalog_filter=catalog_filter,
            db_schema_filter=db_schema_filter,
            include_schema=include_schema,
        )

    def _build_columns_from_model(
        self,
        context: flight.ServerCallContext | None = None,
        *,
        table_filter: str | None = None,
        catalog_filter: str | None = None,
        db_schema_filter: str | None = None,
    ) -> pa.Table:
        return server_catalog.build_columns_from_model(
            self,
            context,
            table_filter=table_filter,
            catalog_filter=catalog_filter,
            db_schema_filter=db_schema_filter,
        )

    def _handle_catalog_command(
        self,
        type_url: str,
        cmd_value: bytes = b"",
        context: flight.ServerCallContext | None = None,
    ) -> flight.RecordBatchStream:
        return server_catalog.handle_catalog_command(self, type_url, cmd_value, context)

    # ------------------------------------------------------------------
    # Flight protocol overrides — stay on the server class.
    # ------------------------------------------------------------------
    @_as_caller
    def get_flight_info(
        self, context: flight.ServerCallContext, descriptor: flight.FlightDescriptor
    ) -> flight.FlightInfo:
        """Handle a query request — Flight SQL commands, OBML, or plain SQL."""
        command_bytes = descriptor.command
        ticket_id = str(uuid.uuid4())

        # Check for Flight SQL protobuf commands first
        if is_flight_sql_command(command_bytes):
            parsed = parse_any(command_bytes)
            assert parsed is not None
            type_url, value = parsed
            logger.debug("Flight SQL command: %s", type_url)

            if type_url == CMD_STATEMENT_QUERY:
                # Extract the SQL query from the protobuf
                sql = parse_statement_query(value)
                if sql is None:
                    raise flight.FlightServerError("Failed to parse SQL from Flight SQL command")
                (
                    prepared_sql,
                    dialect,
                    prep_model,
                    schema_hint,
                    mode,
                    cache_meta,
                ) = self._prepare_sql(sql, context=context)
                if mode == _MODE_CATALOG:
                    # Pre-compute the catalog table so the FlightInfo schema
                    # matches what do_get streams. Without this, JDBC clients
                    # see the placeholder ``result`` schema and the actual
                    # columns of e.g. ``_dimensions_metadata`` never appear.
                    table = self._handle_catalog_sql(prepared_sql, prep_model)
                    self._store_pending(ticket_id, ("obsql_catalog_table", table))
                    schema = table.schema
                else:
                    schema = (
                        schema_hint
                        if schema_hint is not None
                        else self._probe_schema(
                            prepared_sql, dialect, self._source_for(prep_model, dialect)
                        )
                    )
                    # Stash the advertised schema so a cache hit in do_get can
                    # be cast back to it (an empty result's cached blob decodes
                    # to null-typed columns otherwise).
                    self._store_pending(
                        ticket_id, ("sql", prepared_sql, dialect, cache_meta, schema)
                    )

            elif type_url == CMD_PREPARED_STATEMENT_QUERY:
                # Look up prepared statement by handle
                handle = parse_prepared_statement_handle(value)
                if handle is None:
                    raise flight.FlightServerError("Invalid prepared statement handle")
                handle_hex = handle.hex()
                entry = self._own_prepared(handle_hex)
                if entry is None:
                    raise flight.FlightServerError(f"Unknown prepared statement: {handle_hex}")
                first, payload, schema = entry[0], entry[1], entry[2]
                cache_meta_pp = entry[3] if len(entry) > 3 else None
                if first == _UNBOUND:
                    bound = self._bound.get(handle_hex)
                    if bound is None:
                        # Executed without binding. Saying so beats compiling
                        # the statement with its ``?`` still in it, which fails
                        # deep in the translator with a message about predicate
                        # shapes.
                        raise flight.FlightServerError(
                            f"Prepared statement {handle_hex} expects "
                            f"{entry[4]} parameter(s); none were bound. "
                            "Bind them with DoPut before executing."
                        )
                    # The template stays put, so the next DoPut on this handle
                    # binds different values against the same statement.
                    first, payload, cache_meta_pp = bound
                if first == "__catalog__":
                    # Precomputed catalog table — stream it directly.
                    self._store_pending(ticket_id, ("obsql_catalog_table", payload))
                else:
                    # Regular SQL path: first=sql, payload=dialect, schema=entry[2].
                    # Carry the advertised schema so a cache hit is cast to it.
                    self._store_pending(ticket_id, ("sql", first, payload, cache_meta_pp, schema))

            elif type_url in _CATALOG_COMMANDS:
                # Stash both the command type and its protobuf body so
                # do_get can parse filters (e.g. table_name_filter_pattern
                # for CommandGetTables / CommandGetColumns). Stored as hex
                # so the tuple stays plain str/bytes-only.
                self._store_pending(ticket_id, ("catalog", type_url, value.hex()))
                # Advertise the command's real Flight SQL schema. Clients
                # inspect FlightInfo before calling do_get: a JDBC client
                # treats a mismatched placeholder as an empty response
                # (DBeaver showed "Server: ?" until SqlInfo was special-cased
                # here), and ADBC rejects the stream outright with
                # "endpoint 0 returned inconsistent schema". Every command
                # already has its spec schema as a constant, so there is no
                # reason to guess.
                schema = _CATALOG_COMMAND_SCHEMAS.get(type_url)
                if type_url == CMD_GET_TABLES:
                    # Two shapes, chosen by the request. Advertising the
                    # five-column one for a four-column request is the same
                    # inconsistency this block exists to avoid, one level in.
                    schema = tables_response_schema(parse_include_schema(value))
                if schema is None:
                    raise flight.FlightServerError(
                        f"No advertised schema for catalog command: {type_url}"
                    )

            else:
                raise flight.FlightServerError(f"Unsupported Flight SQL command: {type_url}")

            ticket = flight.Ticket(ticket_id.encode("utf-8"))
            endpoint = flight.FlightEndpoint(ticket, [])
            return flight.FlightInfo(schema, descriptor, [endpoint], -1, -1)

        # Plain text: SQL or OBML
        query_str = command_bytes.decode("utf-8")
        (
            prepared_sql,
            dialect,
            prep_model,
            schema_hint,
            mode,
            cache_meta,
        ) = self._prepare_sql(query_str, context=context)
        if mode == _MODE_CATALOG:
            # Precompute table so FlightInfo advertises the real schema.
            table = self._handle_catalog_sql(prepared_sql, prep_model)
            self._store_pending(ticket_id, ("obsql_catalog_table", table))
            schema = table.schema
        else:
            schema = (
                schema_hint
                if schema_hint is not None
                else self._probe_schema(
                    prepared_sql, dialect, self._source_for(prep_model, dialect)
                )
            )
            # Advertised schema rides along so a cache hit can be cast to it.
            self._store_pending(ticket_id, ("sql", prepared_sql, dialect, cache_meta, schema))
        ticket = flight.Ticket(ticket_id.encode("utf-8"))
        endpoint = flight.FlightEndpoint(ticket, [])
        return flight.FlightInfo(schema, descriptor, [endpoint], -1, -1)

    @_as_caller
    def do_get(
        self, context: flight.ServerCallContext, ticket: flight.Ticket
    ) -> flight.RecordBatchStream:
        """Execute a query or return catalog metadata."""
        ticket_id = ticket.ticket.decode("utf-8")

        pending = self._pop_pending(ticket_id)
        if pending is None:
            # Also another caller's ticket: it is not told apart from none.
            raise flight.FlightServerError(f"[UNKNOWN_TICKET] Unknown ticket: {ticket_id}")

        kind = pending[0]

        if kind == "catalog":
            # pending = ("catalog", type_url, value_hex)
            cmd_value = bytes.fromhex(pending[2]) if len(pending) > 2 else b""
            return self._handle_catalog_command(pending[1], cmd_value, context=context)

        if kind == "obsql_catalog_table":
            # Precomputed at get_flight_info time so the FlightInfo schema
            # advertised to the JDBC client matches the streamed payload.
            return flight.RecordBatchStream(pending[1])

        if kind == "obsql_catalog":
            # Legacy lazy path — kept for callers that store SQL + selector
            # instead of the precomputed table. Compute on demand.
            stashed_selector = str(pending[2]) if len(pending) > 2 else ""
            model = self._resolve_model_by_name(stashed_selector, context)
            table = self._handle_catalog_sql(str(pending[1]), model)
            return flight.RecordBatchStream(table)

        # kind == "sql" — 4th element is cache_meta, 5th the advertised schema
        sql = str(pending[1])
        dialect = str(pending[2])
        cache_meta_raw = pending[3] if len(pending) > 3 else None
        cache_meta: dict[str, Any] | None = (
            cache_meta_raw if isinstance(cache_meta_raw, dict) else None
        )
        schema_raw = pending[4] if len(pending) > 4 else None
        result_schema: pa.Schema | None = schema_raw if isinstance(schema_raw, pa.Schema) else None
        # A failure is recorded by ``_as_caller``, as this query's.
        query = _query_of(cache_meta)
        running = _CALL_QUERY.get()
        if running is not None:
            running.update(query)
        stream = self._execute_sql(sql, dialect, cache_meta=cache_meta, result_schema=result_schema)
        _audit_query(query, outcome="ok")
        return stream

    @_as_caller
    def do_put(
        self,
        context: flight.ServerCallContext,
        descriptor: flight.FlightDescriptor,
        reader: Any,
        writer: Any,
    ) -> None:
        """Bind parameters to a prepared statement.

        This is the second half of a prepared statement that carries ``?``:
        CreatePreparedStatement described the result without knowing any
        values, and the values arrive here as a record batch, one column per
        parameter in order.

        Binding substitutes them as literal *nodes* and re-prepares the whole
        statement, so what finally executes is an ordinary query that has been
        through the translator's governance in full. A value cannot change the
        shape of the statement it lands in.
        """
        command = descriptor.command
        if not command:
            raise flight.FlightServerError("DoPut requires a Flight SQL command descriptor")
        parsed = parse_any(bytes(command))
        if parsed is None or parsed[0] != CMD_PREPARED_STATEMENT_QUERY:
            raise flight.FlightServerError(
                "DoPut is supported only for CommandPreparedStatementQuery "
                "(binding prepared-statement parameters). OBSL is a semantic "
                "layer: it has no writable tables to ingest into."
            )
        handle = parse_prepared_statement_handle(parsed[1])
        if handle is None:
            raise flight.FlightServerError("Invalid prepared statement handle")
        handle_hex = handle.hex()
        entry = self._own_prepared(handle_hex)
        if entry is None:
            raise flight.FlightServerError(f"Unknown prepared statement: {handle_hex}")
        if entry[0] != _UNBOUND:
            raise flight.FlightServerError(f"Prepared statement {handle_hex} takes no parameters")

        original_sql = entry[1]
        values = _bound_values(reader.read_all())
        try:
            bound_sql = bind_placeholders(original_sql, values)
        except SQLTranslationError as exc:
            raise flight.FlightServerError("; ".join(e.message for e in exc.errors)) from None

        (
            prepared_sql,
            dialect,
            _model,
            schema_hint,
            mode,
            cache_meta,
        ) = self._prepare_sql(bound_sql, context=context)
        if mode == _MODE_CATALOG:
            # Recompute the catalog rows for the *bound* statement. Refused
            # rather than served if the predicate is one the catalog filter
            # cannot evaluate: returning the unfiltered table would be the
            # accepted-and-discarded predicate this whole path exists to stop,
            # only now with the client's own value in it.
            from ob_flight.server_catalog import handle_catalog_sql_checked

            # One pass, reporting as it goes. Re-running the filter over the
            # answer refused a perfectly good predicate: filtering happens
            # before projection, so by then the projection had dropped the
            # column the predicate names - ``SELECT table_name ... WHERE
            # table_type = ?`` bound fine and was rejected.
            catalog_table, applied = handle_catalog_sql_checked(self, prepared_sql, _model)
            if not applied:
                raise flight.FlightServerError(
                    "This catalog predicate cannot be evaluated, so the bound "
                    "value would be ignored and every row returned. Supported: "
                    "=, <>, <, <=, >, >=, LIKE, ILIKE, IN, IS NULL, AND/OR/NOT "
                    "over catalog columns."
                )
            self._bound[handle_hex] = ("__catalog__", catalog_table, None)
            logger.debug(
                "Bound %d parameter(s) to catalog prepared statement %s",
                len(values),
                handle_hex,
            )
            return
        # The schema advertised at Prepare stands: binding a value changes
        # which rows come back, never which columns. Recorded beside the
        # template rather than over it, so the handle can be bound again.
        self._bound[handle_hex] = (prepared_sql, dialect, cache_meta)
        logger.debug("Bound %d parameter(s) to prepared statement %s", len(values), handle_hex)
        if schema_hint is not None and len(schema_hint) != len(entry[2]):
            logger.warning(
                "Bound statement %s describes %d columns, prepared %d",
                handle_hex,
                len(schema_hint),
                len(entry[2]),
            )

    @_as_caller
    def do_action(self, context: flight.ServerCallContext, action: flight.Action) -> Any:
        """Handle Flight SQL actions (CreatePreparedStatement, ClosePreparedStatement)."""
        action_type = action.type

        if action_type == ACTION_CREATE_PREPARED_STATEMENT:
            sql = parse_create_prepared_statement(action.body.to_pybytes())
            if sql is None:
                raise flight.FlightServerError("Failed to parse prepared statement query")

            # A statement still carrying ``?`` cannot be compiled yet, and must
            # still be *described* now: a client reads the schema from the
            # CreatePreparedStatement result, before it binds anything. The
            # schema comes from the SELECT list, so preparing translates the
            # statement with its WHERE removed purely to learn it, and keeps
            # the original for ``do_put`` to bind. See
            # ``compiler.sql_translator.strip_where_for_schema``.
            parameter_count = count_placeholders(sql)
            sql_to_prepare = strip_where_for_schema(sql) if parameter_count else sql

            (
                prepared_sql,
                dialect,
                prep_model,
                schema_hint,
                mode,
                cache_meta,
            ) = self._prepare_sql(sql_to_prepare, context=context)
            if mode == _MODE_CATALOG:
                # DBeaver's SQL editor uses prepared statements, so we
                # MUST advertise the real schema here. Precompute the
                # catalog table (same trick as get_flight_info) and stash
                # the pa.Table for the eventual do_get.
                catalog_table = self._handle_catalog_sql(prepared_sql, prep_model)
                schema = catalog_table.schema
                handle = uuid.uuid4().bytes
                handle_hex = handle.hex()
                if parameter_count:
                    # Describable now, answerable once bound. The catalog table
                    # is the same whatever the values are - a WHERE selects
                    # from it - so the schema is already right, and ``do_put``
                    # recomputes the rows. Kept unbound rather than
                    # materialised: materialising the WHERE-stripped form
                    # returned every row as though the filter had matched.
                    self._put_prepared(handle_hex, (_UNBOUND, sql, schema, None, parameter_count))
                    # Typed from the catalog view, not the model: a catalog
                    # predicate compares against a catalog column, and the
                    # model knows nothing called ``ordinal_position`` - so
                    # every catalog parameter was advertised as text, and a
                    # client honouring that failed a supported numeric filter.
                    from ob_flight.server_catalog import catalog_placeholder_schema

                    result_bytes = build_prepared_statement_result(
                        handle,
                        schema,
                        catalog_placeholder_schema(
                            sql,
                            self._handle_catalog_sql_unprojected(prepared_sql, prep_model),
                        ),
                    )
                    yield flight.Result(pa.py_buffer(result_bytes))
                    return
                handle = uuid.uuid4().bytes
                handle_hex = handle.hex()
                # Sentinel first element lets CMD_PREPARED_STATEMENT_QUERY
                # dispatch to the catalog-table branch (precomputed pa.Table
                # instead of SQL/dialect to execute on the warehouse).
                # 4th slot is cache_meta for SQL prepared statements; catalog
                # prepared statements have no cache plumbing — pad with None
                # so the tuple shape matches ``self._prepared``'s annotation.
                self._put_prepared(handle_hex, ("__catalog__", catalog_table, schema, None))
            else:
                sql_for_entry = prepared_sql
                schema = (
                    schema_hint
                    if schema_hint is not None
                    else self._probe_schema(
                        prepared_sql, dialect, self._source_for(prep_model, dialect)
                    )
                )
                handle = uuid.uuid4().bytes
                handle_hex = handle.hex()
                if parameter_count:
                    # ``prepared_sql`` here is the compiled form of the
                    # WHERE-less statement - the right schema and the wrong
                    # query. Keep the client's original text instead; do_put
                    # binds it and prepares the result properly.
                    self._put_prepared(handle_hex, (_UNBOUND, sql, schema, None, parameter_count))
                else:
                    # Stash cache_meta on the prepared entry under a 4th slot
                    # so CMD_PREPARED_STATEMENT_QUERY can forward it to do_get.
                    self._put_prepared(handle_hex, (sql_for_entry, dialect, schema, cache_meta))

            logger.debug(
                "Created prepared statement %s (mode=%s, %d cols)",
                handle_hex,
                mode,
                len(schema),
            )

            # Only a parameterised statement has one, and it is derived from
            # the model rather than inferred: see
            # ``sql_translator.placeholder_arrow_schema``.
            param_schema = (
                placeholder_arrow_schema(sql, prep_model)
                if parameter_count and prep_model is not None
                else None
            )
            result_bytes = build_prepared_statement_result(handle, schema, param_schema)
            yield flight.Result(pa.py_buffer(result_bytes))

        elif action_type == ACTION_CLOSE_PREPARED_STATEMENT:
            # Best-effort cleanup — handle may already be gone
            try:
                handle = action.body.to_pybytes()
                handle_hex = handle.hex()
                self._close_prepared(handle_hex)
                logger.debug("Closed prepared statement %s", handle_hex)
            except Exception:
                pass
            yield flight.Result(pa.py_buffer(b""))

        else:
            raise flight.FlightServerError(f"Unsupported action: {action_type}")

    @_as_caller
    def list_flights(self, context: flight.ServerCallContext, _criteria: bytes) -> Any:
        """List the semantic virtual table + metadata views."""
        from ob_flight.catalog import model_to_flight_infos

        try:
            model, _ = self._get_model(context)
        except Exception:
            return
        yield from model_to_flight_infos(model, "default")
