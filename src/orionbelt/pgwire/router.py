# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Semantic-SQL dispatcher for the Postgres wire surface.

The router takes a raw SQL string + the ``database`` value from the
Postgres StartupMessage and dispatches:

1. Canned protocol probes (``SELECT 1``, ``SHOW``, ``SET``,
   transaction wrappers, ``SELECT version()`` …) — handled in
   :mod:`pgwire.canned`.
2. Catalog probes (anything referencing ``pg_catalog.*`` or
   ``information_schema.*``) — routed to the embedded DuckDB
   in :mod:`pgwire.catalog`.
3. Semantic SQL — the same translate / compile / execute pipeline as
   the REST ``/v1/query/semantic-ql`` endpoint, then encoded as
   Postgres wire frames.

Step 4 adds the extended query protocol on top.
"""

from __future__ import annotations

import contextlib
import logging
import re
import struct
import threading
from dataclasses import dataclass
from typing import Any

import sqlglot
import sqlglot.expressions as exp

from orionbelt.api.query_cache import (
    CachedExecution,
    build_type_map,
    execute_federated_with_cache,
    execute_query_with_cache,
    execution_result_from_data,
)
from orionbelt.auth import current_principal
from orionbelt.auth.audit import audit_enabled, record
from orionbelt.cache.noop import NoopCache
from orionbelt.compiler.fanout import FanoutError
from orionbelt.compiler.model_table import (
    expand_model_star,
    is_metadata_probe,
    model_table_columns,
    read_perspective,
    table_perspective,
)
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.compiler.sql_translator import SQLTranslationError, translate_sql_to_query
from orionbelt.dialect.base import (
    AmbiguousTableReferenceError,
    UnsupportedAggregationError,
    UnsupportedFunctionError,
    UnsupportedGroupingError,
)
from orionbelt.dialect.registry import UnsupportedDialectError
from orionbelt.models.semantic import SemanticModel
from orionbelt.pgwire import protocol
from orionbelt.pgwire.canned import match_canned
from orionbelt.pgwire.catalog import (
    CATALOG_SCHEMA,
    UNDECLARED_DECIMAL,
    CatalogEmulator,
    model_column_types,
)
from orionbelt.pgwire.catalog_guard import catalog_rejection, qualify_bare_names
from orionbelt.pgwire.session import connection_settings
from orionbelt.pgwire.statements import without_leading_comments
from orionbelt.pgwire.types import (
    can_encode_binary,
    can_encode_binary_value,
    encode_value,
    hint_for_sql_type,
    oid_for_type_hint,
)
from orionbelt.service import gap_log
from orionbelt.service.datasource_selection import resolve_query_source
from orionbelt.service.db_executor import (
    ColumnMeta,
    ExecutionError,
    ExecutionResult,
    ExecutionUnavailableError,
    execute_sql,
    model_timezone,
    parse_decimal_type,
)
from orionbelt.service.model_store import ModelStore
from orionbelt.service.result_schema import (
    declared_arrow_types,
    reconcile_to_declared,
    utc_time_labels,
)
from orionbelt.service.session_manager import SessionManager
from orionbelt.service.user_login import DataSourceSignInError

logger = logging.getLogger(__name__)


# Postgres SQLSTATE codes used by the router. Keep in one place so the
# mapping is auditable; codes are documented in PostgreSQL Appendix A.
SQLSTATE_FEATURE_NOT_SUPPORTED = "0A000"
SQLSTATE_SYNTAX_ERROR = "42601"
SQLSTATE_UNDEFINED_COLUMN = "42703"
SQLSTATE_UNDEFINED_TABLE = "42P01"
SQLSTATE_DATA_EXCEPTION = "22000"
SQLSTATE_INVALID_AUTHORIZATION = "28000"
SQLSTATE_UNDEFINED_DATABASE = "3D000"
SQLSTATE_INVALID_CATALOG_NAME = "3D000"
SQLSTATE_INSUFFICIENT_PRIVILEGE = "42501"
SQLSTATE_SYSTEM_ERROR = "58000"
SQLSTATE_CANNOT_CONNECT_NOW = "57P03"


# Per-model metadata views the catalog emulator creates inside every
# model's schema (``orionbelt.<model>.<view>``). The Arrow Flight
# surface exposes them under the alias ``model.<view>``; pgwire
# accepts the same alias so users can write
# ``SELECT * FROM model.dimensions`` from any client without
# retyping the schema name.
_METADATA_VIEW_NAMES: frozenset[str] = frozenset(
    {
        "dimensions",
        "measures",
        "metrics",
        "_dimensions_metadata",
        "_measures_metadata",
        "_metrics_metadata",
        "model",
    }
)


_RE_MODEL_ALIAS_QUALIFIER = re.compile(
    # ``"model"."<view>"`` or ``model.<view>`` (case-insensitive).
    # Matches the metadata-view names exactly; the FROM / JOIN
    # surrounding context isn't required so an aliased reference
    # inside a JOIN clause also gets rewritten.
    r'"?model"?\s*\.\s*"?(?P<view>'
    r"dimensions|measures|metrics"
    r"|_dimensions_metadata|_measures_metadata|_metrics_metadata"
    r')"?',
    re.IGNORECASE,
)


class _ModelNotFoundError(Exception):
    """Raised when the Postgres ``database`` parameter resolves to nothing."""


class _ModelMismatchError(Exception):
    """Raised when the query's FROM names a model other than the one it would read."""


@dataclass(frozen=True)
class _ResolvedTarget:
    store: ModelStore
    model_id: str
    model: SemanticModel


class SemanticRouter:
    """Per-process semantic-SQL router bound to a SessionManager.

    Instances are reusable across many client connections; all state is
    derived from the SessionManager at request time so model reloads are
    picked up immediately.
    """

    def __init__(
        self,
        *,
        session_manager: SessionManager,
        default_dialect: str,
        catalog: CatalogEmulator | None = None,
        cache: Any = None,
        cache_config: Any = None,
        list_sessions: bool = True,
    ) -> None:
        self._sessions = session_manager
        self._default_dialect = default_dialect
        # ``DISABLE_SESSION_LIST``: a connection learns a REST session's id
        # only by naming it, from the catalog or from any schema it is handed.
        self._list_sessions = list_sessions
        self._catalog = (
            catalog if catalog is not None else CatalogEmulator(list_sessions=list_sessions)
        )
        # A connection selecting one model sees a catalog holding that model
        # only, created on first use and dropped when the model goes away.
        self._model_catalogs: dict[str, CatalogEmulator] = {}
        self._model_catalogs_lock = threading.Lock()
        # When a result cache is supplied, semantic queries route through the
        # shared cached-execution service (the same one REST uses). Catalog /
        # metadata probes never reach that path, so they are never cached.
        self._cache = cache
        self._cache_config = cache_config

    async def handle(
        self,
        sql: str,
        database: str,
        *,
        result_formats: tuple[int, ...] = (),
    ) -> bytes:
        """Top-level entry point used by the pgwire server loop.

        Returns the raw bytes that go on the wire **before** the trailing
        ``ReadyForQuery`` — i.e., a sequence of RowDescription + DataRow
        + CommandComplete frames, or a single ErrorResponse.

        ``result_formats`` mirrors the same field in ``Bind`` — an empty
        tuple means "all text", one entry means "apply to every column",
        N entries means "one per column". When the client asks for
        binary on a numeric column (typical for pgjdbc with FLOAT8 in
        its binaryTransferEnable set) we honour it, otherwise we send
        text. Mismatched formats — server sends binary when the driver
        expected text — make pgjdbc throw ``ArrayIndexOutOfBoundsException``
        (`Index 7 out of bounds for length 7`) trying to read 8-byte
        FLOAT8 from a 7-char text literal.
        """

        # Every rule below reads a statement from its first word.
        sql = without_leading_comments(sql)

        # 1. Canned protocol probes (SELECT 1, SHOW, SET, BEGIN, …).
        canned = match_canned(sql, database, self._effective_schema(database))
        if canned is not None:
            return _canned_in_requested_formats(canned, result_formats)

        # 2. Catalog probes (pg_catalog.*, information_schema.*) AND
        #    BI-tool connect-check temp-table operations AND zero-row
        #    column-discovery probes. All run against the embedded
        #    DuckDB; the latter gives Tableau a real CREATE / INSERT /
        #    SELECT / DROP cycle so its round-trip check doesn't see
        #    zero rows, and ``SELECT * FROM t WHERE 1=0`` answers from
        #    the catalog's column shape rather than bouncing off the
        #    semantic translator.
        if (
            references_catalog(sql)
            or references_temp_table(sql)
            or is_metadata_probe(sql)
            or is_tableless_select(sql)
            or self._references_model_schema(sql)
        ):
            catalog = self._catalog_for(database)
            if catalog is not self._catalog:
                own = self._first_model_in(database)
                named = self._extract_model_name_from_sql(sql, own.model if own else None)
                try:
                    _refuse_other_model(database, database, named)
                except _ModelMismatchError as exc:
                    return protocol.build_error_response(
                        severity="ERROR",
                        code=SQLSTATE_UNDEFINED_TABLE,
                        message=str(exc),
                    )
            try:
                catalog.refresh(self._sessions)
                # Resolve the ``model.<view>`` alias to the connected
                # model's actual schema before executing. The alias is
                # the Arrow Flight surface's user-friendly shape; we
                # accept it on pgwire so the same SQL works from any
                # client without retyping the schema name the user
                # just ``SET search_path``'d to.
                catalog_sql = _in_its_schema(self._resolve_model_alias(sql, database), catalog)
                rejection = catalog_rejection(
                    catalog_sql, catalog.model_schemas, catalog.perspective_tables
                )
                if rejection is not None:
                    return protocol.build_error_response(
                        severity="ERROR",
                        code=SQLSTATE_INSUFFICIENT_PRIVILEGE,
                        message=f"[CATALOG_QUERY_REJECTED] {rejection}",
                    )
                result = catalog.execute(catalog_sql, database)
            except Exception as exc:  # noqa: BLE001 — protocol boundary
                logger.info("pgwire catalog probe failed: %s", exc)
                return protocol.build_error_response(
                    severity="ERROR",
                    code=SQLSTATE_SYNTAX_ERROR,
                    message=f"catalog query failed: {exc}",
                )
            tag = _command_tag(sql, result)
            if tag is not None:
                return protocol.build_command_complete(tag)
            return _encode_result(result, result_formats)

        answer = await self._semantic(sql, database, result_formats)
        if audit_enabled():
            record(
                surface="pgwire",
                action="query",
                outcome="error" if answer[:1] == b"E" else "ok",
                principal=current_principal(),
                database=database,
            )
        return answer

    async def _semantic(self, sql: str, database: str, result_formats: tuple[int, ...]) -> bytes:
        """A semantic query: translate, compile, run, encode (or an ErrorResponse).

        One audit event each (``handle``): the canned and catalog answers
        before it are the probes BI tools send by the hundred.
        """
        try:
            target = self._resolve_target(database, sql)
        except _ModelNotFoundError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_UNDEFINED_DATABASE,
                message=str(exc),
            )
        except _ModelMismatchError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_UNDEFINED_TABLE,
                message=str(exc),
            )

        # DuckDB counts a table's rows by selecting nothing from it. Answer
        # from every dimension - the model's own grain - and hand back a
        # projection of the same shape it asked for. See
        # ``null_projection_arity``.
        null_arity = null_projection_arity(sql)
        semantic_sql = sql
        if null_arity is not None:
            rewritten = project_the_whole_model(sql, target.model)
            if rewritten is None:
                null_arity = None
            else:
                semantic_sql = rewritten
        else:
            # ``SELECT * FROM "<model>"."model"`` reads the table the catalog
            # announced: every column it listed.
            semantic_sql = expand_model_star(sql, target.model) or sql

        try:
            query = translate_sql_to_query(_normalize_for_obsql(semantic_sql), target.model)
        except SQLTranslationError as exc:
            gap_log.record_refusal(target.model_id, exc)
            return _encode_translation_error(exc)
        except Exception as exc:  # noqa: BLE001 — broad guard at protocol boundary
            logger.exception("pgwire translator failed")
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_SYSTEM_ERROR,
                message=f"semantic translator error: {exc}",
            )

        # Per-model dialect: when the OBML declares ``settings.defaultDialect``
        # it wins over the global ``DB_VENDOR``. Lets a single OBSL serve
        # both a DuckDB-backed model and a Dremio-backed model from the
        # same pgwire surface — each query is compiled AND executed
        # against the right vendor.
        model_settings = target.model.settings
        dialect = (
            model_settings.default_dialect
            if model_settings is not None and model_settings.default_dialect
            else self._default_dialect
        )
        # The zone ``SET TIME ZONE`` named on this connection, over the model's.
        zone = connection_settings().timezone

        try:
            compile_result = target.store.compile_query(
                target.model_id, query, dialect, timezone=zone
            )
        except UnsupportedDialectError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_FEATURE_NOT_SUPPORTED,
                message=f"unsupported dialect: {exc}",
            )
        except ResolutionError as exc:
            message = "; ".join(e.as_text() for e in exc.errors) or "query resolution failed"
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_UNDEFINED_COLUMN,
                message=message,
            )
        except FanoutError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_FEATURE_NOT_SUPPORTED,
                message="; ".join(e.as_text() for e in exc.errors),
            )
        except (
            AmbiguousTableReferenceError,
            UnsupportedAggregationError,
            UnsupportedFunctionError,
            UnsupportedGroupingError,
        ) as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_FEATURE_NOT_SUPPORTED,
                message=str(exc),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("pgwire compiler failed")
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_SYSTEM_ERROR,
                message=f"compiler error: {exc}",
            )

        # A query reading one source of a model read from several is written in
        # that source's dialect, not the model's default: run it in that one.
        dialect = compile_result.dialect
        logger.info("pgwire compiled SQL (dialect=%s):\n%s", dialect, compile_result.sql)

        # Its timestamps are labeled with the zone the SQL is in, as on REST,
        # not the zone the database's sessions run in.
        tz = model_timezone(target.model.settings, zone)
        try:
            cached: CachedExecution | None = None
            if compile_result.federation is not None:
                # Each leg on its own data source, then the combine, through
                # the cache REST shares; with none attached, through no cache.
                cached = await execute_federated_with_cache(
                    store=target.store,
                    model=target.model,
                    compile_result=compile_result,
                    model_id=target.model_id,
                    cache=self._cache if self._cache is not None else NoopCache(),
                    cache_config=self._cache_config,
                    tz=tz,
                    override_db_tz=True,
                    cacheable=getattr(self._cache, "backend_name", "noop") != "noop",
                    declared_types=declared_arrow_types(target.model, query),
                    query=query,
                )
            elif self._cache is not None:
                source = resolve_query_source(target.model, compile_result)
                cached = await execute_query_with_cache(
                    store=target.store,
                    model=target.model,
                    compile_result=compile_result,
                    # The cache is scoped to the datasource (dialect today), so
                    # every pgwire connection to the same model+dialect shares
                    # entries regardless of which alias (model name vs brand
                    # database) it connected with -- and shares with REST too.
                    model_id=target.model_id,
                    dialect=dialect,
                    source=source,
                    cache=self._cache,
                    cache_config=self._cache_config,
                    tz=tz,
                    override_db_tz=True,
                    cacheable=getattr(self._cache, "backend_name", "noop") != "noop",
                    # pgwire reconciles too. A column's type is a property of
                    # the model, not of the engine behind it *or the transport
                    # in front of it* - and the cache is shared, so a surface
                    # that opted out would serve, and be served, results whose
                    # values depended on which surface warmed the entry.
                    declared_types=declared_arrow_types(target.model, query),
                    query=query,
                )
            else:
                # No cache configured - ``start_pgwire(cache=None)`` allows it,
                # and the tests use it. Reconciliation is a property of the
                # surface, not of whether a cache happens to be attached, so it
                # has to happen here too or a declared boolean comes back as
                # OID 701 with values 1/0 on exactly this path.
                source = resolve_query_source(target.model, compile_result)
                result = execute_sql(
                    compile_result.sql, dialect=dialect, source=source, tz=tz, override_db_tz=True
                )
                result.reconcile_to_declared(declared_arrow_types(target.model, query))
            if cached is not None and cached.cached:
                # Reconcile the cached table for the same reason REST does:
                # ``execution_result_from_data`` rebuilds with ``raw_rows``,
                # so reconciling the rebuilt result would be a no-op, and an
                # entry written before this - or by a surface that does not
                # reconcile - would come back in the engine's types.
                hit_table, _ = reconcile_to_declared(
                    cached.data_table, declared_arrow_types(target.model, query)
                )
                result = execution_result_from_data(
                    hit_table,
                    execution_time_ms=cached.fetch_elapsed_ms or 0.0,
                    # Labeled as the run that stored it was: the zone in the SQL.
                    tz=cached.timezone,
                    columns=cached.hit_columns,
                )
            elif cached is not None:
                assert cached.exec_result is not None  # a miss always executed
                result = cached.exec_result
        except DataSourceSignInError as exc:
            # The data source logs in as the user and could not: a sign-in
            # problem, not a warehouse failure.
            unavailable = exc.status == 503
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_CANNOT_CONNECT_NOW if unavailable else SQLSTATE_INVALID_AUTHORIZATION,
                message=str(exc),
            )
        except ExecutionUnavailableError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_CANNOT_CONNECT_NOW,
                message=f"execution unavailable: {exc}",
            )
        except ExecutionError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_DATA_EXCEPTION,
                message=f"execution failed: {exc}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("pgwire executor failed")
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_SYSTEM_ERROR,
                message=f"executor error: {exc}",
            )

        if null_arity is not None:
            # A row count, asked for as a projection of nothing. The values
            # were only ever the means of counting: the client bound its
            # result to the NULL it projected and cannot read anything else
            # back, so neither decimal reporting nor alias recovery below has
            # a column to apply to.
            return _encode_result(_null_columns(len(result.rows), null_arity), result_formats)

        # Tableau (and other BI tools) wrap measures in expressions like
        # ``SUM("Total Sales") AS "sum:Total Sales:ok"``. The translator
        # collapses the SUM onto the measure but loses the user alias —
        # the compiled SQL emits the measure label as the column name
        # ("Total Sales"), not "sum:Total Sales:ok". Tableau then looks
        # up its alias in the ResultSet, doesn't find it, and renders
        # the cell as NULL. Recover the aliases by re-parsing the
        # original SQL and rewriting ``result.columns[i].name``.
        #
        # Report governed DECIMAL columns as NUMERIC(precision, scale) rather
        # than FLOAT8 (issue #116) BEFORE aliasing — the model lookup keys on
        # the artefact label (``Total Sales``), which a user alias
        # (``sum:Total Sales:ok``) would otherwise hide.
        _decorate_decimal_columns(result, target.model)
        _decorate_declared_columns(result, target.model)
        zoned = _decorate_utc_time_columns(result, utc_time_labels(target.model, query, str(tz)))
        result = _apply_user_aliases(sql, result)

        return _reported_zone(zoned, str(tz)) + _encode_result(result, result_formats)

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------

    def _effective_schema(self, database: str) -> str:
        """Schema name that ``current_schema()`` / ``SHOW search_path`` report.

        v2.5.0 catalog layout puts the model at
        ``database=orionbelt``, ``schema=<model_name>``,
        ``table=model``. Pre-flip BI-tool connect-checks would set
        ``search_path`` to a model schema and immediately query
        ``current_schema()`` to confirm. The canned response used to
        return the literal ``"orionbelt"`` — which is now the
        DATABASE name, not a schema — so pgjdbc filtered
        ``pg_namespace`` by a non-existent schema and NPE'd when its
        next probe found no matching ``pg_class`` row for the
        expected ``model`` table.

        Heuristic:

        * ``database`` names a loaded model        → return ``database``
          (the schema-per-model name in ``pg_namespace``).
        * ``database`` is the brand ``"orionbelt"`` → return the
          first listed model name (sorted, so deterministic); a REST
          session is listed only while session listing is on.
        * Otherwise                                → return ``""``;
          canned falls back to the legacy literal.

        SET search_path is still accepted-and-ignored at this layer
        because no connection state is threaded through yet; that's
        fine for the immediate NPE fix because every loaded-model
        name appears in ``pg_namespace`` and DBeaver's follow-up
        ``pg_class`` filter resolves to a real row.
        """

        db_lower = (database or "").lower()
        if db_lower and db_lower in self._loaded_model_names():
            return database
        if db_lower == CATALOG_SCHEMA.lower():
            listed = self._loaded_model_names(listed_only=True)
            return sorted(listed)[0] if listed else ""
        return ""

    def _catalog_for(self, database: str) -> CatalogEmulator:
        """The catalog a connection sees: its own model's, or every model's.

        A connection on ``database=<model>`` lists and describes that model
        only, so the database parameter stays the one place a connection
        chooses its model; a per-model scope check filters here. The brand
        database (``orionbelt``), or a name that is no model, sees every
        loaded model.
        """
        names = self._loaded_model_names()
        with self._model_catalogs_lock:
            for gone in set(self._model_catalogs) - names:
                self._model_catalogs.pop(gone).close()
            if database == CATALOG_SCHEMA or database not in names:
                return self._catalog
            catalog = self._model_catalogs.get(database)
            if catalog is None:
                catalog = self._model_catalogs[database] = CatalogEmulator(scope=database)
            return catalog

    def _loaded_model_names(self, *, listed_only: bool = False) -> set[str]:
        """Return the set of currently-loaded model names (lowercased).

        Includes both preloaded protected sessions (``MODEL_FILES``) and
        sessions created over REST. ``listed_only`` keeps the names a
        connection may be handed without naming them (the brand database's
        schema and single-model fallback): REST sessions count only while
        session listing is on, since a session id is all a REST client needs
        to use that session.
        """

        names: set[str] = set()
        with contextlib.suppress(Exception):
            names.update(n.lower() for n in self._sessions.list_protected_session_ids())
        # In admin-curated mode the catalog exposes only curated models (see
        # CatalogEmulator._iter_loaded_models), so transient user/scratch
        # sessions must NOT be treated as catalog schemas here either —
        # otherwise a ``FROM <scratch_session>.measures`` reference would route
        # to the catalog, which never built that schema. Keep them in dynamic
        # mode, where user sessions ARE the catalog.
        hidden = listed_only and not self._list_sessions
        if not hidden and not getattr(self._sessions, "is_single_model_mode", False):
            with contextlib.suppress(Exception):
                for s in self._sessions.list_sessions():
                    names.add(s.session_id.lower())
        return names

    def _resolve_model_alias(self, sql: str, database: str) -> str:
        """Rewrite ``model.<view>`` → ``"<schema>"."<view>"``.

        ``<schema>`` is the connected model's pg_namespace.nspname —
        same value as ``current_schema()`` / ``SHOW search_path``
        report. Returns the SQL unchanged when no alias is present
        OR when the effective schema is unknown (multi-model
        connection on the brand database without a SET search_path),
        which preserves the original error path for ambiguous
        references.
        """

        schema = self._effective_schema(database)
        if not schema:
            return sql
        quoted = '"' + schema.replace('"', '""') + '"'
        return _RE_MODEL_ALIAS_QUALIFIER.sub(lambda m: f'{quoted}."{m.group("view")}"', sql)

    def _references_model_schema(self, sql: str) -> bool:
        """True when ``sql`` references a schema that matches a loaded model.

        ``database=orionbelt`` BI-tool browsing fires SQL like
        ``SELECT * FROM commerce.model`` or
        ``SELECT * FROM commerce.measures``. The schema (``commerce``)
        is a model name. Those queries belong in the catalog DuckDB,
        not the OBSQL translator. We detect them by parsing the SQL
        and checking if any FROM/JOIN target's schema qualifier
        matches a currently-loaded model.

        Also routes the ``model.<metadata_view>`` user-friendly alias
        (the Arrow Flight surface uses the same shape) so
        ``SELECT * FROM model.dimensions`` lands in the catalog
        DuckDB rather than the OBSQL translator. ``model`` is the
        v2.5.0 virtual table living inside each model schema; the
        alias ``model.<view>`` reads as "the metadata of the
        connected model" without forcing the user to retype the
        schema name they just ``SET search_path``'d to.
        """

        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return False
        model_names = self._loaded_model_names()
        for table in parsed.find_all(exp.Table):
            schema = (table.db or "").lower() or (table.text("db") or "").lower()
            tname = (table.name or "").lower()
            # ``<model>.model`` (the data virtual table, fully qualified
            # by Tableau / Dremio pushdown) is the OBSQL data path —
            # ``_unwrap_model_qualifier`` strips ``."model"`` so the
            # translator sees ``FROM "<model>"``. Routing it to the
            # catalog instead returns an empty column-shape table.
            if schema and schema in model_names and tname != "model":
                # So is a perspective's table, ``<model>.<perspective>``.
                if self._is_perspective_table(schema, tname):
                    continue
                return True
            if schema == "model" and tname in _METADATA_VIEW_NAMES:
                return True
        return False

    def _is_perspective_table(self, schema: str, table: str) -> bool:
        """Whether *table* of model schema *schema* is one of its perspectives."""
        try:
            store = self._sessions.get_store(schema)
        except Exception:  # noqa: BLE001 - a name that is no session is no perspective
            return False
        summaries = store.list_models()
        if not summaries:
            return False
        return table_perspective(store.get_model(summaries[0].model_id), table) is not None

    def _resolve_target(self, database: str, sql: str = "") -> _ResolvedTarget:
        """Pick a (store, model_id, model) tuple for the requested DB.

        Resolution order:

        1. ``database`` matches a SessionManager session id directly
           (multi-model preload uses the model name as the session id).
        2. The connection is on the brand database (``orionbelt``) and
           the SQL has a FROM target naming a loaded model — extract
           the model from the SQL. This is the BI-tool path: the user
           writes ``SELECT … FROM <model>`` against a connection on
           ``database=orionbelt``.
        3. ``__default__`` session (single-model preload, MCP stdio,
           tests).
        4. ``database`` matches a model in some other session's store
           by name (single unambiguous match), while sessions are listed.
        5. ``database='orionbelt'`` with exactly one listed model loaded —
           fall back to that single model (the demo case).

        Raises ``_ModelNotFoundError`` with a message that surfaces in the
        Postgres ErrorResponse on miss, and ``_ModelMismatchError`` when
        the FROM names a loaded model other than the one steps 1, 3 or 4
        found: reading that one would answer for the wrong model.
        """

        def named(model: SemanticModel | None = None) -> str | None:
            return self._extract_model_name_from_sql(sql, model) if sql else None

        if database and database != CATALOG_SCHEMA:
            target = self._first_model_in(database)
            if target is not None:
                _refuse_other_model(database, database, named(target.model))
                return target

        # On a brand-database connection (``database=orionbelt``), the
        # model comes from the SQL itself — the user's FROM clause
        # names the model directly.
        if database == CATALOG_SCHEMA and (from_model := named()):
            target = self._first_model_in(from_model)
            if target is not None:
                return target

        target = self._first_model_in("__default__")
        if target is not None:
            _refuse_other_model(database, "__default__", named(target.model))
            return target

        # Last-resort scan across all sessions for the case where the
        # client passed a database name that doesn't match a session id
        # but does identify a model in some other session. Only while
        # sessions are listed: the scan finds a REST session without its id
        # (``database=''`` matches any model).
        matches: list[tuple[str, _ResolvedTarget]] = []
        listed = self._sessions.list_sessions() if self._list_sessions else []
        for session_summary in listed:
            session_id = session_summary.session_id
            target = self._first_model_in(session_id, model_id=database or None)
            if target is not None:
                matches.append((session_id, target))
        if len(matches) == 1:
            session_id, target = matches[0]
            _refuse_other_model(database, session_id, named(target.model))
            return target
        if len(matches) > 1:
            raise _ModelNotFoundError(
                f"database='{database}' is ambiguous — multiple sessions hold a model "
                "with that name; supply a unique database parameter."
            )

        # Brand-database with exactly one listed model loaded — auto-resolve.
        if database == CATALOG_SCHEMA:
            all_models: list[_ResolvedTarget] = []
            for name in self._loaded_model_names(listed_only=True):
                target = self._first_model_in(name)
                if target is not None:
                    all_models.append(target)
            if len(all_models) == 1:
                return all_models[0]
            if len(all_models) > 1:
                raise _ModelNotFoundError(
                    f"database='{CATALOG_SCHEMA}' with multiple models loaded — "
                    "qualify the FROM with the model name (``SELECT … FROM <model>``) "
                    "or connect with ``database=<model>`` directly. "
                    "``GET /v1/models`` lists the available names."
                )

        raise _ModelNotFoundError(
            f"no model is available for database='{database}'. "
            "Load a model via REST /v1/sessions/{id}/models or start the server "
            "with MODEL_FILES=<path,...>."
        )

    def _extract_model_name_from_sql(
        self, sql: str, model: SemanticModel | None = None
    ) -> str | None:
        """Find the loaded model the query's own FROM names.

        With *model*, the model the connection reads: a bare name it declares
        as a perspective is that model's table, though a loaded model shares
        the name (``<model>.<table>`` still names the model).

        Handles both bare ``FROM <model>`` (semantic-mode shape) and
        schema-qualified ``FROM <schema>.<table>`` (catalog probe
        shape, where the schema IS the model name). Only the outer
        query's source counts, through derived tables in its FROM: a
        table in a predicate subquery (``EXISTS (SELECT 1 FROM
        "Customers")``) names a data object, whose name a model may share.
        So does a system relation: ``information_schema.tables``,
        ``pg_catalog.pg_class`` and a bare ``pg_class``, which Postgres
        reads from ``pg_catalog`` first and ``references_catalog`` always
        sends to the catalog, name no model ``tables`` or ``pg_class``. A
        CTE is followed to the table its body reads.
        """

        model_names = self._loaded_model_names()
        if not model_names:
            return None
        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        table = _outer_source_table(parsed)
        if table is None:
            return None
        schema = (table.db or "").lower()
        name = (table.name or "").lower()
        if schema in _CATALOG_SCHEMAS or (not schema and name.startswith("pg_")):
            return None
        if schema and schema in model_names:
            return schema
        if (
            name
            and name in model_names
            and (model is None or table_perspective(model, name) is None)
        ):
            return name
        return None

    def _first_model_in(
        self, session_id: str, *, model_id: str | None = None
    ) -> _ResolvedTarget | None:
        try:
            store = self._sessions.get_store(session_id)
        except Exception:
            return None
        summaries = store.list_models()
        if not summaries:
            return None
        chosen_id = model_id or summaries[0].model_id
        try:
            model = store.get_model(chosen_id)
        except KeyError:
            return None
        return _ResolvedTarget(store=store, model_id=chosen_id, model=model)


def _outer_source_table(ast: exp.Expr) -> exp.Table | None:
    """The table the outermost SELECT reads, through derived tables and CTEs in its FROM.

    A CTE's body sees the CTEs defined before it, not itself: in
    ``WITH shop AS (SELECT ... FROM shop) SELECT * FROM shop`` the inner
    ``shop`` is a relation.
    """
    node = ast
    # The CTEs in scope, in definition order; a later one shadows an earlier.
    ctes: tuple[tuple[str, exp.Expr], ...] = ()
    for _ in range(_FLATTEN_MAX_DEPTH + 1):
        if not isinstance(node, exp.Select):
            return None
        with_ = node.args.get("with_")
        if with_ is not None:
            ctes += tuple((cte.alias_or_name.lower(), cte.this) for cte in with_.expressions)
        from_ = node.args.get("from_")
        if from_ is None:
            return None
        source = from_.this
        if isinstance(source, exp.Table):
            name = source.name.lower()
            bound = (
                None
                if source.db
                else next((i for i in reversed(range(len(ctes))) if ctes[i][0] == name), None)
            )
            if bound is None:
                return source
            node, ctes = ctes[bound][1], ctes[:bound]
            continue
        if not isinstance(source, exp.Subquery):
            return None
        node = source.this
    return None


def _refuse_other_model(database: str, session_id: str, named: str | None) -> None:
    """Raise when the FROM names a loaded model other than session ``session_id``'s."""
    if named is not None and named != session_id.lower():
        raise _ModelMismatchError(
            f"[MODEL_MISMATCH] The query names model '{named}', but a connection on "
            f"database '{database}' reads another model. Connect with database={named}, "
            f"or with database={CATALOG_SCHEMA} to name the model in each query's FROM."
        )


def _in_its_schema(sql: str, catalog: CatalogEmulator) -> str:
    """*sql*, its bare ``model``, perspective and metadata tables read in their schema.

    That is the one model the connection's catalog holds: its own on
    ``database=<model>``, the only one listed on the brand database. With
    several listed a query refuses a bare ``model`` as ambiguous, and so the
    catalog leaves it bare.
    """
    schemas = catalog.model_schemas
    if len(schemas) != 1:
        return sql
    [schema] = schemas
    return qualify_bare_names(sql, schema, catalog.perspective_tables.get(schema, ()))


_CATALOG_SCHEMAS: frozenset[str] = frozenset({"pg_catalog", "information_schema"})


# Tableau and other BI tools run a connect-check that creates a temp
# table, inserts a row, reads it back, and drops it. Detection here is
# a cheap textual match — every operation against a ``"#..."``-quoted
# table or any CREATE [LOCAL|GLOBAL] TEMP[ORARY] TABLE gets routed to
# the catalog DuckDB so the full cycle actually executes.
_RE_TEMP_TABLE_DDL = re.compile(
    r"^\s*create\s+(?:local\s+|global\s+)?temp(?:orary)?\s+table\b",
    re.IGNORECASE,
)


def references_temp_table(sql: str) -> bool:
    """Return ``True`` when the query touches a BI-tool temp table.

    Recognises:

    * ``CREATE [LOCAL|GLOBAL] TEMP[ORARY] TABLE …`` — Postgres syntax;
    * any reference to a ``"#…"``-quoted table — the Tableau convention.

    Both shapes are routed to the catalog DuckDB so the temp-table
    round-trip actually executes; stubbing it with zero rows breaks
    Tableau's connect check.
    """

    if _RE_TEMP_TABLE_DDL.match(sql) is not None:
        return True
    return '"#' in sql


# Dremio's Postgres JDBC connector annotates every text column in
# pushdown SQL with ``COLLATE "C"`` to force byte-order comparison
# semantics across federated sources. The annotation is meaningless to
# a semantic layer (we don't do raw lexical comparison on column refs)
# and the OBSQL translator rejects anything but bare identifiers. Strip
# any ``COLLATE <quoted-or-bare-identifier>`` (optionally
# schema-qualified) before the translator sees the SQL.
_RE_COLLATE_ANNOTATION = re.compile(
    r'(?<!\s)\s+COLLATE\s+(?:"[^"]+"|[\w.]+)',
    re.IGNORECASE,
)

# Same BI-tool pushdown story for the SQL-standard pagination form:
# Dremio emits ``OFFSET m ROWS FETCH NEXT n ROWS ONLY``. The OBSQL
# translator only accepts the Postgres ``LIMIT n [OFFSET m]`` form, so
# we rewrite. Order matters — the combined ``OFFSET … FETCH …`` shape
# has to be tried before the standalone clauses, otherwise the OFFSET
# part is consumed first and the FETCH half ends up orphaned.
_RE_OFFSET_FETCH = re.compile(
    r"\bOFFSET\s+(\d+)\s+ROWS\s+FETCH\s+(?:FIRST|NEXT)\s+(\d+)\s+ROWS\s+ONLY\b",
    re.IGNORECASE,
)
_RE_FETCH_FIRST = re.compile(
    r"\bFETCH\s+(?:FIRST|NEXT)\s+(\d+)\s+ROWS\s+ONLY\b",
    re.IGNORECASE,
)
_RE_OFFSET_ROWS = re.compile(r"\bOFFSET\s+(\d+)\s+ROWS\b", re.IGNORECASE)


def _strip_collate_annotations(sql: str) -> str:
    """Drop ``COLLATE "<x>"`` / ``COLLATE foo.bar`` annotations from SQL."""

    return _RE_COLLATE_ANNOTATION.sub("", sql)


def _rewrite_fetch_to_limit(sql: str) -> str:
    """Convert SQL-standard FETCH/OFFSET pagination to Postgres LIMIT/OFFSET."""

    sql = _RE_OFFSET_FETCH.sub(r"LIMIT \2 OFFSET \1", sql)
    sql = _RE_FETCH_FIRST.sub(r"LIMIT \1", sql)
    sql = _RE_OFFSET_ROWS.sub(r"OFFSET \1", sql)
    return sql


_FLATTEN_HOISTABLE = ("where", "order", "limit")
# Select args allowed on a flattenable wrapper: the projection list, the FROM
# (renamed "from" -> "from_" in sqlglot 30), and the hoistable clauses.
_FLATTEN_ALLOWED_ARGS = ("expressions", "from_", *_FLATTEN_HOISTABLE)
_FLATTEN_MAX_DEPTH = 8


def _flatten_unwrap(node: exp.Expression) -> exp.Expression:
    """Strip ``COLLATE`` and ``CAST`` wrappers down to the inner expression.

    Dremio wraps pushed-down columns in ``COLLATE "C"`` and, when the source
    column is typed (e.g. DECIMAL), ``CAST(... AS DECIMAL(38,6))``. Both are
    type/collation coercions the semantic layer re-derives, so we look through
    them to the underlying column/literal.
    """

    while isinstance(node, (exp.Collate, exp.Cast)):
        node = node.this
    return node


def _flatten_is_passthrough(proj: exp.Expression) -> bool:
    """``True`` if a projection is a bare column ref (optionally aliased / wrapped
    in COLLATE / CAST)."""

    col = proj.this if isinstance(proj, exp.Alias) else proj
    return isinstance(_flatten_unwrap(col), exp.Column)


def _flatten_literal_value(node: exp.Expression) -> str | None:
    """Return a literal's raw value if ``node`` is a literal (CAST/COLLATE-wrapped ok)."""

    node = _flatten_unwrap(node)
    if isinstance(node, exp.Literal):
        return str(node.this)
    return None


def _flatten_constant_projection(
    proj: exp.Expression, wheres: list[exp.Expression]
) -> exp.Expr | None:
    """Map Dremio's constant-folded ``<literal> AS <dim>`` projection to a bare column.

    When a view is filtered with ``WHERE <dim> = <value>``, Dremio proves the
    projected dimension is constant and rewrites it to ``CAST(<value>) AS <dim>``
    in the SELECT, pushing the equality into a nested ``WHERE``. We map that back
    to the bare ``<dim>`` column, but ONLY when a collected WHERE actually
    constrains ``<dim>`` to the same literal — otherwise we bail (return None) so
    a genuine constant projection still reaches the translator's rejection path.
    """

    if not isinstance(proj, exp.Alias):
        return None
    name = proj.alias
    lit = _flatten_literal_value(proj.this)
    if lit is None or not name:
        return None
    for where in wheres:
        for eq in where.find_all(exp.EQ):
            for col_side, lit_side in ((eq.this, eq.expression), (eq.expression, eq.this)):
                col = _flatten_unwrap(col_side)
                if (
                    isinstance(col, exp.Column)
                    and col.name == name
                    and _flatten_literal_value(lit_side) == lit
                ):
                    aliased: exp.Expr = exp.alias_(col.copy(), name)
                    return aliased
    return None


def _flatten_federation_subquery(sql: str) -> str:
    """Collapse Dremio's federation pushdown wrapper into a flat OBSQL SELECT.

    Dremio's Postgres-source connector wraps the virtual ``model`` table in one
    or more trivial derived tables and lifts ``WHERE`` / ``ORDER BY`` / ``FETCH``
    around them::

        SELECT "Country Name", "Total Sales"
        FROM (SELECT "model"."Country Name" COLLATE "C", "model"."Total Sales"
              FROM "commerce"."model") AS "model"
        WHERE ("Total Sales" > 1000000)
        ORDER BY "Total Sales" DESC FETCH NEXT 5 ROWS ONLY

    Filtering a *saved view* nests deeper: the view body becomes an inner derived
    table, the filter lands in a middle one, and an equality filter on a
    dimension is constant-folded (``WHERE "Channel" = 'B2B'`` -> a
    ``CAST('B2B') AS "Channel"`` projection). We walk the whole pass-through
    chain down to ``model``, gather every WHERE (AND-combined) plus a single
    ORDER BY / LIMIT, map any constant-folded projection back to its column, and
    rebuild one flat SELECT over ``model`` that the OBSQL translator accepts.

    Returns the SQL unchanged when the shape doesn't match, so a genuinely
    unsupported subquery still reaches the translator's rejection path.
    """

    try:
        ast = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return sql
    if not isinstance(ast, exp.Select) or ast.args.get("joins"):
        return sql
    # Only the projection list, FROM, and the hoistable clauses may appear; a
    # GROUP / DISTINCT / HAVING / CTE at any level means real work -> bail.
    if any(v for k, v in ast.args.items() if k not in _FLATTEN_ALLOWED_ARGS):
        return sql

    outer_projs = ast.expressions
    wheres: list[exp.Expression] = []
    where_depths: list[int] = []
    order = ast.args.get("order")
    order_depth = 0 if order is not None else None
    limit = ast.args.get("limit")
    limit_depth = 0 if limit is not None else None
    if ast.args.get("where"):
        wheres.append(ast.args["where"].this)
        where_depths.append(0)

    # Walk down the chain of single-source derived tables to the model table,
    # accumulating WHERE (combinable) and a single ORDER BY / LIMIT. ``depth``
    # increases inward (0 = outermost) so the LIMIT barrier below can tell which
    # clauses sit outside an inner row cap.
    node: exp.Select = ast
    base: exp.Table | None = None
    for depth in range(1, _FLATTEN_MAX_DEPTH + 1):
        from_ = node.args.get("from_")
        if from_ is None:
            return sql
        src = from_.this
        if isinstance(src, exp.Table):
            base = src
            break
        if not isinstance(src, exp.Subquery):
            return sql
        inner = src.this
        if not isinstance(inner, exp.Select) or inner.args.get("joins"):
            return sql
        if any(v for k, v in inner.args.items() if k not in _FLATTEN_ALLOWED_ARGS):
            return sql
        # Intermediate layers must be pure pass-through projections.
        if not all(_flatten_is_passthrough(p) for p in inner.expressions):
            return sql
        if inner.args.get("where"):
            wheres.append(inner.args["where"].this)
            where_depths.append(depth)
        if inner.args.get("order"):
            if order is not None:
                return sql
            order = inner.args["order"]
            order_depth = depth
        if inner.args.get("limit"):
            if limit is not None:
                return sql
            limit = inner.args["limit"]
            limit_depth = depth
        node = inner
    if base is None or base.name.lower() != "model":
        return sql

    # LIMIT barrier: an inner LIMIT/FETCH caps rows before any OUTER (shallower)
    # WHERE/ORDER would apply. Collapsing to one flat SELECT (WHERE -> ORDER ->
    # LIMIT) would filter / re-order BEFORE that cap, changing results — e.g.
    # ``SELECT * FROM <top-5 view> WHERE region = 'X'`` must filter the 5 rows,
    # not take the top 5 of the filtered set. Bail (the translator then rejects
    # the genuine subquery) rather than return wrong rows.
    if limit_depth is not None:
        if any(d < limit_depth for d in where_depths):
            return sql
        if order_depth is not None and order_depth < limit_depth:
            return sql

    # Resolve the outermost projections: a column (optionally CAST/COLLATE
    # wrapped) collapses to the bare column under its output alias — the OBSQL
    # translator only accepts bare artefact references, and the semantic layer
    # re-derives the real type. A constant-folded literal projection maps back
    # to its dimension column.
    new_projs: list[exp.Expr] = []
    for proj in outer_projs:
        if _flatten_is_passthrough(proj):
            inner = _flatten_unwrap(proj.this if isinstance(proj, exp.Alias) else proj)
            alias = proj.alias if isinstance(proj, exp.Alias) else None
            new_projs.append(exp.alias_(inner.copy(), alias) if alias else inner.copy())
            continue
        rewritten = _flatten_constant_projection(proj, wheres)
        if rewritten is None:
            return sql
        new_projs.append(rewritten)

    flat = exp.Select()
    flat.set("expressions", new_projs)
    flat.set("from_", exp.From(this=base.copy()))
    if wheres:
        cond: exp.Expr = wheres[0].copy()
        for extra in wheres[1:]:
            cond = exp.and_(cond, extra.copy())
        flat.set("where", exp.Where(this=cond))
    # Read and render as Postgres, the dialect the OBSQL translator reads.
    # sqlglot records each ORDER BY item's null placement as the read dialect
    # implies it, and a generator spells out only placements that differ
    # from its own default. A generic round trip therefore dropped
    # ``ASC NULLS FIRST`` and ``DESC NULLS LAST`` (both the generic default),
    # and the translator then applied the Postgres default, the opposite.
    if order is not None:
        flat.set("order", order.copy())
    if limit is not None:
        flat.set("limit", limit.copy())
    return flat.sql(dialect="postgres")


def _normalize_for_obsql(sql: str) -> str:
    """Apply pgjdbc-pushdown normalizations before OBSQL translation."""

    return _rewrite_fetch_to_limit(
        _strip_collate_annotations(_unwrap_model_qualifier(_flatten_federation_subquery(sql)))
    )


# When OBSL exposes a model as ``"<model>"."model"`` (v2.5.0 catalog
# layout: schema=model, table='model'), BI tools that pushdown queries
# (Dremio's Postgres-source connector, DBeaver query builders,
# Tableau's custom-SQL path) emit fully-qualified references the
# OBSQL translator doesn't accept:
#
#   FROM "orionbelt"."commerce"."model"  → strip db+table to ``"commerce"``
#   FROM "commerce"."model"              → strip ``.model`` to ``"commerce"``
#   "model"."Region", "model"."Sales"    → strip ``"model".`` column-refs
#
# After the rewrite the SQL looks exactly like what an OBSQL-savvy
# caller would write: ``SELECT "Region", "Sales" FROM "commerce"``.
#
# The leading ``"<db>".`` is optional because BI tools differ on
# whether they include the database in pushdown SQL: pgjdbc/DBeaver
# typically omit it (search_path covers the schema), Tableau's
# JDBC-source pushdown emits the full three-part form.
_RE_FROM_MODEL_QUALIFIER = re.compile(
    r'(\bFROM\s+)(?:"[^"]+"\s*\.\s*)?("[^"]+")\s*\.\s*"model"(?!\w)',
    re.IGNORECASE,
)
_RE_JOIN_MODEL_QUALIFIER = re.compile(
    r'(\bJOIN\s+)(?:"[^"]+"\s*\.\s*)?("[^"]+")\s*\.\s*"model"(?!\w)',
    re.IGNORECASE,
)
_RE_MODEL_TABLE_PREFIX = re.compile(r'(?<![\w"])"model"\s*\.\s*"', re.IGNORECASE)


def _unwrap_model_qualifier(sql: str) -> str:
    """Strip the ``."model"`` table qualifier from FROM/JOIN + column refs.

    Handles both 2-part (``"schema"."model"``) and 3-part
    (``"db"."schema"."model"``) qualified references so Tableau's
    pushdown SQL is accepted by the OBSQL translator.
    """

    sql = _RE_FROM_MODEL_QUALIFIER.sub(r"\1\2", sql)
    sql = _RE_JOIN_MODEL_QUALIFIER.sub(r"\1\2", sql)
    sql = _RE_MODEL_TABLE_PREFIX.sub('"', sql)
    return sql


#: A ``SELECT`` with no ``FROM`` at all. ``FROM`` is matched at a word
#: boundary so ``SELECT from_date`` and ``SELECT x AS fromage`` are not
#: mistaken for one, and a subquery's own ``FROM`` is why this is a search
#: rather than a structural check: a literal-only projection has no subquery
#: to confuse it, and anything with a ``FROM`` anywhere falls through to the
#: paths that were already handling it.
_RE_HAS_FROM = re.compile(r"\bfrom\b", re.IGNORECASE)


def is_tableless_select(sql: str) -> bool:
    """Whether this is a ``SELECT`` that names no table.

    DuckDB's ``postgres`` extension probes for enum support with

        SELECT 0 AS oid, 0 AS enumtypid, '' AS typname, '' AS enumlabel LIMIT 0

    which asks only "what shape would these columns be". It references no
    catalog table, so the catalog gate does not claim it, and it then reaches
    the semantic translator - which rejects literal projections, correctly,
    since a measure cannot be a string constant.

    A query with no ``FROM`` cannot be a semantic query: there is no model to
    resolve against. Answering it from the embedded DuckDB is both correct and
    what every other engine does, and it covers the family of shape probes BI
    tools send rather than this one query.
    """
    stripped = sql.strip().lstrip("(").lstrip()
    if stripped[:6].lower() != "select":
        return False
    return _RE_HAS_FROM.search(stripped) is None


def references_catalog(sql: str) -> bool:
    """Return ``True`` when the query needs the catalog emulator.

    Detects three shapes:

    * a ``FROM`` / ``JOIN`` target whose schema or database is
      ``pg_catalog`` or ``information_schema``;
    * a function reference like ``pg_catalog.set_config(...)``;
    * a bare ``pg_*`` function call or relation (``pg_get_keywords()``,
      ``pg_total_relation_size(...)``, ``FROM pg_description``, …) —
      Postgres clients routinely drop the schema qualifier on
      well-known catalog objects, and the catalog stubs / DuckDB's
      own pg_catalog views can answer those.

    Falls back to a cheap substring test if sqlglot can't parse the
    query — Postgres clients sometimes emit dialect-specific snippets
    (e.g. operator classes) sqlglot doesn't fully understand.
    """

    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        lowered = sql.lower()
        return (
            "pg_catalog" in lowered
            or "information_schema" in lowered
            or _RE_BARE_PG_OBJECT.search(sql) is not None
        )

    for table in parsed.find_all(exp.Table):
        if (table.db or "").lower() in _CATALOG_SCHEMAS:
            return True
        if (table.text("db") or "").lower() in _CATALOG_SCHEMAS:
            return True
        if (table.text("catalog") or "").lower() in _CATALOG_SCHEMAS:
            return True
        # Bare ``FROM pg_description`` — Postgres clients drop the
        # ``pg_catalog.`` prefix on well-known objects. Route to the
        # catalog DuckDB; DuckDB's own pg_catalog views answer those.
        if (table.name or "").lower().startswith("pg_"):
            return True
    for column in parsed.find_all(exp.Column):
        if (column.text("table") or "").lower() in _CATALOG_SCHEMAS:
            return True
        if (column.text("db") or "").lower() in _CATALOG_SCHEMAS:
            return True
    for func in parsed.find_all(exp.Anonymous):
        func_name = (func.text("this") or "").lower()
        if func_name in _CATALOG_SCHEMAS:
            return True
        # Bare ``pg_*`` function calls — pg_get_keywords(),
        # pg_total_relation_size(oid), pg_size_pretty(bytes), … —
        # answered by _STUB_MACROS in catalog.py.
        if func_name.startswith("pg_"):
            return True
    # Some catalog functions parse as Dot expressions (schema.func()).
    for dot in parsed.find_all(exp.Dot):
        left = dot.args.get("this")
        if isinstance(left, exp.Identifier) and (left.name or "").lower() in _CATALOG_SCHEMAS:
            return True
    return False


# Fallback regex for the ``except`` branch above: matches a bare
# ``pg_<name>`` token that sits in a SQL position where it would
# resolve to a catalog object (FROM/JOIN target or function call).
_RE_BARE_PG_OBJECT = re.compile(
    r"\b(?:from|join)\s+pg_[a-z_]+\b|\bpg_[a-z_]+\s*\(",
    re.IGNORECASE,
)


def _encode_translation_error(exc: SQLTranslationError) -> bytes:
    """Map a SQLTranslationError to a Postgres ErrorResponse frame."""

    if not exc.errors:
        return protocol.build_error_response(
            severity="ERROR",
            code=SQLSTATE_SYNTAX_ERROR,
            message="OBSQL translation failed",
        )
    # Use the first error's code as the SQLSTATE driver; the message
    # carries every diagnostic so users can fix multi-clause mistakes
    # in one pass.
    first = exc.errors[0]
    sqlstate = _translation_code_to_sqlstate(first.code)
    message = "; ".join(e.as_text() for e in exc.errors)
    return protocol.build_error_response(
        severity="ERROR",
        code=sqlstate,
        message=message,
    )


def _translation_code_to_sqlstate(code: str) -> str:
    if code in {"UNKNOWN_SELECT_ITEM", "UNKNOWN_COLUMN", "UNKNOWN_ORDER_BY_FIELD"}:
        return SQLSTATE_UNDEFINED_COLUMN
    if code == "UNSUPPORTED_SQL_FEATURE":
        return SQLSTATE_FEATURE_NOT_SUPPORTED
    return SQLSTATE_SYNTAX_ERROR


def _apply_user_aliases(original_sql: str, result: ExecutionResult) -> ExecutionResult:
    """Rewrite ``result.columns[i].name`` to the alias from ``original_sql``.

    Tableau emits queries like::

        SELECT CAST("dim" AS TEXT) AS "Dim",
               SUM("Total Sales") AS "sum:Total Sales:ok",
               SUM("Total Returns") AS "sum:Total Returns:ok"
        FROM ... GROUP BY 1

    The translator collapses the aggregate wrapping onto the measure
    but loses the user alias. The compiled SQL then emits the *measure
    label* (``Total Sales``) as the column name. Tableau, which looks
    up columns by the alias it requested, sees no matching column and
    renders the cell as NULL.

    Renaming by **position** is wrong: the CFL planner groups measures
    by their source fact object so the compiler's column order can
    differ from the user's SELECT order — by-position renaming then
    puts Tableau's alias for ``Total Sales`` onto the Total Returns
    column. Match by the **original measure name** instead: extract
    each Alias's inner column reference from the user SQL, build a
    ``{inner_name: user_alias}`` map, and apply it by name lookup on
    the executor's columns. Order-independent.

    Falls back to a no-op on parse errors so the surrounding pipeline
    keeps working.
    """

    try:
        ast = sqlglot.parse_one(original_sql, read="postgres", error_level=None)
    except Exception:  # noqa: BLE001 — we silently fall back on any parse issue
        return result
    if not isinstance(ast, exp.Select):
        return result
    alias_for_name: dict[str, str] = {}
    for item in ast.expressions:
        if not isinstance(item, exp.Alias):
            continue
        inner_name = _alias_inner_column_name(item.this)
        user_alias = item.alias_or_name
        if inner_name and inner_name != user_alias:
            alias_for_name[inner_name] = user_alias
    if not alias_for_name:
        return result
    for col in result.columns:
        new_name = alias_for_name.get(col.name)
        if new_name is not None:
            col.name = new_name
    return result


def _alias_inner_column_name(node: exp.Expression) -> str | None:
    """Find the column name an Alias's inner expression resolves to.

    Tableau wraps measures in aggregates and dimensions in CAST. We
    unwrap both so the user alias maps back to the underlying
    dim/measure/metric label:

    * ``SUM("Total Sales")`` → ``"Total Sales"``
    * ``CAST("Client Name" AS TEXT)`` → ``"Client Name"``
    * bare ``Column("X")`` → ``"X"``

    Returns ``None`` when the expression doesn't unwrap to a single
    column reference (literals, arithmetic, multi-arg functions).
    """

    if isinstance(node, exp.Column):
        return node.name
    if isinstance(node, exp.Cast | exp.TryCast):
        return _alias_inner_column_name(node.this)
    if isinstance(node, exp.AggFunc):
        return _alias_inner_column_name(node.this)
    return None


def _numeric_typmod(col: Any) -> int:
    """Postgres NUMERIC ``atttypmod`` for a decimal column, else -1.

    Packs the declared precision/scale as ``((precision << 16) | scale) + 4``
    so clients learn the scale from RowDescription (issue #116).
    """

    scale = getattr(col, "scale", None)
    precision = getattr(col, "precision", None)
    if scale is None or precision is None:
        return -1
    return ((int(precision) << 16) | int(scale)) + 4


def _decorate_decimal_columns(result: ExecutionResult, model: SemanticModel) -> None:
    """Mark governed DECIMAL columns so pgwire reports NUMERIC, not FLOAT8.

    OBSL knows each governed column's declared type from the model (the
    compiled SQL also CASTs measures/metrics to that type), so we set
    ``type_hint='decimal'`` + scale/precision from the OBML dataType. This is
    the single source of truth, consistent across cache miss and hit, and never
    stale (re-derived from the live model). Raw-mode columns absent from the
    model keep their executor-derived hint. See issue #116.
    """

    type_map = build_type_map(model)
    for col in result.columns:
        declared = type_map.get(col.name)
        if not declared:
            continue
        parsed = parse_decimal_type(declared)
        if parsed is None:
            continue
        col.type_hint = "decimal"
        col.precision, col.scale = parsed


def _decorate_declared_columns(result: ExecutionResult, model: SemanticModel) -> None:
    """Type each model column as the catalog's ``model`` table does.

    BI tools learn a column's type from ``information_schema.columns`` /
    ``pg_attribute`` and from the result, and the two disagreed: the catalog
    said BIGINT, DATE and DECIMAL for an integer measure, a date and a decimal
    dimension, the result FLOAT8, TIMESTAMP and FLOAT8 (losing the scale, the
    failure issue #116 fixed for governed decimals, which keep their own width
    from :func:`_decorate_decimal_columns`).

    Decided from the column's type in the result, never from its values: a
    statement is described from a run that returns no rows, and the type it
    was described with has to be the one its execution sends. Where that type
    cannot hold what the catalog's can, the result's own is sent: ClickHouse
    and Dremio sum integers in a decimal (#338), so their totals are NUMERIC, as is
    an unsigned 64-bit integer, which reaches past INT8; a date
    column the engine returns as a timestamp stays TIMESTAMP. A decimal takes
    its declared width, else the result's, so no digit is rounded away.
    """
    import pyarrow as pa

    declared = model_column_types(model)
    schema = result.arrow_schema
    arrow_types = {field.name: field.type for field in schema} if schema is not None else {}
    for col in result.columns:
        if col.type_hint == "decimal" or col.name not in declared:
            continue
        sql_type = declared[col.name]
        hint = hint_for_sql_type(sql_type)
        # The result's type, where it has one: a row-backed result of no rows
        # may carry NULL columns, which say nothing.
        arrow = arrow_types.get(col.name)
        if arrow is not None and pa.types.is_null(arrow):
            arrow = None
        width: tuple[int, int] | None = None
        if hint in ("int8", "int4"):
            if arrow is not None and pa.types.is_decimal(arrow) and arrow.scale == 0:
                hint, width = "decimal", (arrow.precision, 0)
            elif arrow is not None and pa.types.is_integer(arrow):
                # An unsigned type needs a bit more than its width as a signed
                # one: a UBIGINT past 2**63 is no INT8, and an empty result
                # has the same type, so it is NUMERIC whatever the values.
                bits = arrow.bit_width + (1 if pa.types.is_unsigned_integer(arrow) else 0)
                if bits > 64:
                    hint, width = "decimal", (20, 0)
                else:
                    hint = "int8" if hint == "int8" or bits > 32 else "int4"
            elif arrow is not None:
                continue
        elif hint == "date":
            if arrow is not None and not pa.types.is_date(arrow):
                continue
        elif hint == "decimal":
            if sql_type != UNDECLARED_DECIMAL:
                width = parse_decimal_type(sql_type)
            elif arrow is not None and pa.types.is_decimal(arrow):
                width = (arrow.precision, arrow.scale)
        else:
            continue
        col.type_hint = hint
        if width is not None:
            col.precision, col.scale = width


def _decorate_utc_time_columns(result: ExecutionResult, labels: frozenset[str]) -> bool:
    """Send the columns that keep apart the two times the clocks show twice
    (:func:`~orionbelt.service.result_schema.utc_time_labels`) as ``timestamptz``:
    a ``timestamp`` showed both as one clock time. Whether there is one."""
    zoned = False
    for col in result.columns:
        if col.name in labels and col.type_hint == "datetime":
            col.type_hint = "timestamptz"
            zoned = True
    return zoned


def _reported_zone(zoned: bool, zone: str) -> bytes:
    """``ParameterStatus`` naming *zone*, the query's, as the session's, where a
    ``timestamptz`` column is sent and the client was told another: it shows the
    moments in that zone, with their offsets there. Postgres reports the zone
    when it changes, and a client reads it as it arrives."""
    settings = connection_settings()
    if not zoned or settings.reported_timezone == zone:
        return b""
    settings.reported_timezone = zone
    return protocol.build_parameter_status("TimeZone", zone)


def _encode_result(
    result: ExecutionResult,
    result_formats: tuple[int, ...] = (),
) -> bytes:
    """Encode an ``ExecutionResult`` as RowDescription + DataRow* + CommandComplete.

    Per-column ``format_code`` is taken from ``Bind.result_formats``
    (empty → all text; single-entry → broadcast; N-entry → per column).
    pgjdbc uses the values it requested in Bind to decode each column,
    NOT the format_code in RowDescription — sending text bytes when
    Bind asked for binary FLOAT8 makes pgjdbc throw
    ``ArrayIndexOutOfBoundsException`` indexing byte 7 of a 7-char
    ``"1329.87"`` text payload as the 8th byte of an IEEE 754 double.
    """

    n_cols = len(result.columns)
    requested_formats = _expand_result_formats(result_formats, n_cols)
    # Effective per-column format: client gets binary only on columns
    # where ``encode_value`` actually emits binary bytes. Advertising
    # binary on a column we can only encode as text makes pgjdbc /
    # asyncpg / psycopg misdecode the payload using the column's OID.
    per_col_formats = [
        1
        if requested_formats[i] == 1
        and can_encode_binary(col.type_hint)
        and all(can_encode_binary_value(row[i], col.type_hint) for row in result.rows)
        else 0
        for i, col in enumerate(result.columns)
    ]
    columns_for_desc = [
        (
            col.name,
            oid_for_type_hint(col.type_hint),
            per_col_formats[i],
            _numeric_typmod(col),
        )
        for i, col in enumerate(result.columns)
    ]
    out = protocol.build_row_description(columns_for_desc)
    debug_enabled = logger.isEnabledFor(logging.DEBUG)
    if debug_enabled:
        logger.debug(
            "pgwire RowDescription cols=%s",
            [
                {
                    "name": c.name,
                    "type_hint": c.type_hint,
                    "oid": oid_for_type_hint(c.type_hint),
                    "fmt": per_col_formats[i],
                }
                for i, c in enumerate(result.columns)
            ],
        )
    for row_idx, row in enumerate(result.rows):
        encoded: list[str | bytes | None] = []
        for i, (value, col) in enumerate(zip(row, result.columns, strict=True)):
            encoded.append(
                encode_value(value, col.type_hint, per_col_formats[i], getattr(col, "scale", None))
            )
        if debug_enabled:
            _log_data_row(row_idx, row, encoded, result.columns)
        out += protocol.build_data_row(encoded)
    out += protocol.build_command_complete(f"SELECT {len(result.rows)}")
    return out


def _command_tag(sql: str, result: ExecutionResult) -> str | None:
    """Postgres's CommandComplete tag for a write or DDL statement, else None.

    The embedded DuckDB answers ``INSERT`` / ``CREATE TABLE ... AS`` /
    ``SELECT ... INTO`` with a one-row ``Count`` result (``Success`` for
    ``DROP``). Postgres sends no rows for these, only the tag, and a client
    that described the statement (``NoData``) rejects rows it was not told
    about: pgjdbc's ``SELECT ... INTO "#temp"`` with ``prepareThreshold=-1``.
    """

    from sqlglot import TokenType
    from sqlglot.dialects.postgres import Postgres

    try:
        tokens = [t.token_type for t in Postgres.tokenizer_class().tokenize(sql)]
    except Exception:  # noqa: BLE001 — not a statement we can tag
        return None
    if not tokens or TokenType.RETURNING in tokens:
        # RETURNING hands rows back, as in Postgres.
        return None
    verb = tokens[0]
    if verb == TokenType.SELECT:
        return f"SELECT {_affected(result)}" if TokenType.INTO in tokens else None
    if verb == TokenType.INSERT:
        return f"INSERT 0 {_affected(result)}"
    if verb == TokenType.CREATE:
        # CREATE TABLE ... AS SELECT reports the rows it wrote, as SELECT INTO.
        if TokenType.ALIAS in tokens:
            return f"SELECT {_affected(result)}"
        return "CREATE TABLE"
    if verb == TokenType.DROP:
        return "DROP TABLE"
    # UPDATE / DELETE / TRUNCATE never get here: catalog_rejection refuses them.
    return None


def _affected(result: ExecutionResult) -> int:
    """The row count DuckDB reports for a write: a single integer ``Count``."""

    if [c.name for c in result.columns] == ["Count"] and result.rows:
        value = result.rows[0][0]
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 0


def _canned_in_requested_formats(reply: bytes, result_formats: tuple[int, ...]) -> bytes:
    """A canned reply re-encoded in the formats the client asked for in Bind.

    Canned replies are built as text. A client holding a statement's
    description from ``Describe('S')`` (pgjdbc server-prepared ``SELECT 1``)
    asks for binary ``int4`` and reads the bytes that way, so the value must
    arrive in binary. Canned columns are ``int4`` or ``text``; anything else
    stays text, announced as text.
    """

    if not any(fmt == 1 for fmt in result_formats):
        return reply
    frames: list[tuple[bytes, bytes]] = []
    pos = 0
    while pos < len(reply):
        (length,) = struct.unpack("!I", reply[pos + 1 : pos + 5])
        frames.append((reply[pos : pos + 1], reply[pos + 5 : pos + 1 + length]))
        pos += 1 + length
    if not frames or frames[0][0] != b"T":
        return reply
    columns: list[tuple[str, int]] = []
    body = frames[0][1]
    at = 2
    for _ in range(struct.unpack("!H", body[:2])[0]):
        end = body.index(b"\x00", at)
        oid = struct.unpack("!I", body[end + 7 : end + 11])[0]
        columns.append((body[at:end].decode("utf-8"), oid))
        at = end + 19
    requested = _expand_result_formats(result_formats, len(columns))
    formats = [
        1 if requested[i] == 1 and oid in (protocol.OID_INT4, protocol.OID_TEXT) else 0
        for i, (_, oid) in enumerate(columns)
    ]
    out = protocol.build_row_description(
        [(name, oid, formats[i]) for i, (name, oid) in enumerate(columns)]
    )
    for tag, payload in frames[1:]:
        if tag != b"D":
            out += tag + struct.pack("!I", len(payload) + 4) + payload
            continue
        values: list[str | bytes | None] = []
        at = 2
        for i in range(struct.unpack("!H", payload[:2])[0]):
            (size,) = struct.unpack("!i", payload[at : at + 4])
            at += 4
            if size < 0:
                values.append(None)
                continue
            raw = payload[at : at + size]
            at += size
            if formats[i] and columns[i][1] == protocol.OID_INT4:
                values.append(struct.pack("!i", int(raw)))
            elif formats[i]:
                values.append(raw)
            else:
                values.append(raw.decode("utf-8"))
        out += protocol.build_data_row(values)
    return out


def _expand_result_formats(result_formats: tuple[int, ...], n_cols: int) -> list[int]:
    """Expand ``Bind.result_formats`` to one entry per column.

    Per the Postgres wire protocol: empty → all text (0), single entry
    → apply to every column, N entries → one per column. Anything else
    is a protocol violation we surface as "all text" to stay safe.
    """

    if not result_formats:
        return [0] * n_cols
    if len(result_formats) == 1:
        return [result_formats[0]] * n_cols
    if len(result_formats) == n_cols:
        return list(result_formats)
    return [0] * n_cols


def _log_data_row(
    row_idx: int,
    raw_row: Any,
    encoded_row: list[str | bytes | None],
    columns: Any,
) -> None:
    """Dump per-column raw value + wire bytes + pgjdbc-style decode.

    Logged at DEBUG. For binary FLOAT8 columns we also unpack the bytes
    with ``struct.unpack("!d", ...)`` so the log shows the round-trip
    value pgjdbc should see — if that round-trip is non-zero but
    Tableau still renders 0, the bug is downstream of our encoder.
    """

    import struct as _struct

    parts: list[str] = []
    for raw_value, enc, col in zip(raw_row, encoded_row, columns, strict=True):
        if enc is None:
            parts.append(f"{col.name}=NULL(hint={col.type_hint})")
            continue
        if isinstance(enc, bytes):
            hex_repr = enc.hex()
            decoded: object
            if col.type_hint == "number" and len(enc) == 8:
                try:
                    decoded = _struct.unpack("!d", enc)[0]
                except _struct.error as exc:
                    decoded = f"<unpack error: {exc}>"
            else:
                decoded = f"<{len(enc)} bytes>"
            parts.append(
                f"{col.name}={raw_value!r}(hint={col.type_hint}) "
                f"-> bytes(len={len(enc)}, hex={hex_repr}, decoded={decoded!r})"
            )
        else:
            parts.append(f"{col.name}={raw_value!r}(hint={col.type_hint}) -> text({enc!r})")
    logger.debug("pgwire DataRow[%d]: %s", row_idx, " | ".join(parts))


def null_projection_arity(sql: str) -> int | None:
    """How many ``NULL`` literals a ``SELECT`` projects, when it projects only those.

    DuckDB's ``postgres`` extension asks a table for its row count by
    projecting nothing from it: ``SELECT count(*) FROM t`` leaves the client
    as ``SELECT NULL FROM t``, and the count is taken from how many rows come
    back. There is no column to resolve, so the semantic translator rejects it
    - correctly, on its own terms - and every ``count(*)`` over a model fails
    with a message about bare column references.

    The count is well defined even though the projection is empty: it is the
    number of rows a ``SELECT *`` over the virtual table returns. So the query
    is answered by projecting exactly that and discarding the values - see
    ``project_the_whole_model``, and note that "exactly that" is load-bearing.

    Returns ``None`` for anything else, table-less ``SELECT NULL`` included -
    that one has no model to count and the catalog gate has already claimed it.
    """
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:  # noqa: BLE001 - unparseable is "not this shape"
        return None
    # ``from_``, not ``from`` - sqlglot 30 renamed the arg (see
    # ``_FLATTEN_ALLOWED_ARGS``). The old key reads as absent, which would
    # make every SELECT look table-less and answer a count with no rows.
    if not isinstance(parsed, exp.Select) or not parsed.args.get("from_"):
        return None
    if not parsed.expressions:
        return None
    for item in parsed.expressions:
        node = item.this if isinstance(item, exp.Alias) else item
        if not isinstance(_flatten_unwrap(node), exp.Null):
            return None
    return len(parsed.expressions)


def project_the_whole_model(sql: str, model: SemanticModel) -> str | None:
    """Rewrite a NULL-only projection to select every column of the model.

    Every column, not just the dimensions. Dimensions alone were the first
    attempt and they count a different thing: a dimension-only query needs no
    fact table, so the compiler picks a different base object and a narrower
    join scope, and a dimension value with no facts behind it - a customer who
    has never ordered - becomes a row. ``count(*)`` then exceeded what
    ``SELECT *`` returned, which is the one number it has to agree with.

    Projecting dimensions + measures + metrics is exactly what ``SELECT *``
    over the virtual table expands to (see ``model_table.model_table_columns``), so the
    count matches it by construction rather than by coincidence.

    ``WHERE`` / ``ORDER BY`` / ``LIMIT`` are left alone, so a filtered count
    still counts the filtered rows. Returns ``None`` when the model exposes no
    columns at all, which leaves the translator to reject the query as before
    rather than inventing an answer.
    """
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:  # noqa: BLE001
        return None
    # A perspective's table has its own columns.
    names = model_table_columns(model, read_perspective(parsed, model))
    if not names:
        return None
    parsed.set("expressions", [exp.column(name, quoted=True) for name in names])
    return parsed.sql(dialect="postgres")


def _null_columns(row_count: int, arity: int) -> ExecutionResult:
    """A result of *row_count* rows, each *arity* NULLs wide."""
    return ExecutionResult(
        columns=[ColumnMeta("NULL", "string") for _ in range(arity)],
        raw_rows=[[None] * arity for _ in range(row_count)],
        row_count=row_count,
    )
