# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Surface-agnostic cached query execution.

The freshness-driven result cache used to live inline in the REST query
handlers, so the pgwire and Flight surfaces (which have their own execution
paths) bypassed it entirely. This module owns the compile -> cache key ->
freshness TTL -> get -> on-miss execute -> set pipeline once, so every surface
reuses the same cache. See ``design/PLAN_freshness_driven_cache.md`` and
issue #117.

The REST layer adapts :class:`CachedExecution` into ``QueryExecuteResponse``;
the pgwire layer adapts it into an ``ExecutionResult`` for wire encoding.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from orionbelt.api.schemas import (
    ColumnMetadata,
    ExplainCflLegResponse,
    ExplainJoinResponse,
    ExplainPlanResponse,
)
from orionbelt.cache import build_datasource_key, datasource_key_for, implicit_source
from orionbelt.cache.protocol import Cache
from orionbelt.cache.result_codec import decode_data, encode_data, encode_table
from orionbelt.cache.ttl import TtlResult
from orionbelt.compiler.type_resolver import governed_measure_data_type
from orionbelt.compiler.validator import format_sql
from orionbelt.service.db_executor import (
    ColumnMeta,
    ExecutionError,
    ExecutionResult,
    ExecutionUnavailableError,
    coarse_hint_from_type_name,
    execute_sql,
    session_timezone,
)
from orionbelt.service.query_execution import resolve_cache_plan, resolve_effective_ttl
from orionbelt.service.user_login import max_cache_ttl

if TYPE_CHECKING:
    # ob_flight is an optional extra: imported for the annotation only.
    from ob_flight.datasources import DataSource

    from orionbelt.compiler.federation import FederatedLeg

logger = logging.getLogger(__name__)


# --- model introspection (column types / formats) -------------------------

RESULT_TYPE_TO_HINT: dict[str, str] = {
    "string": "string",
    "json": "string",
    "int": "number",
    "float": "number",
    "decimal": "number",
    "date": "datetime",
    "time": "datetime",
    "time_tz": "datetime",
    "timestamp": "datetime",
    "timestamp_tz": "datetime",
    # Not "string": a declared boolean reported as text made the response
    # metadata contradict its own data on every engine that returns a real
    # bool, and hid the MySQL gap where the data really is an integer. The
    # field already carries raw declared types ("decimal(18, 2)"), so this
    # widens no vocabulary; ``is_numeric_type_hint`` stays False for it.
    "boolean": "boolean",
}


def build_type_map(model: Any, query: Any = None) -> dict[str, str]:
    """Build a column-name -> type map from model definitions.

    Uses ``dataType`` when available (e.g. ``decimal(18, 2)``), then falls back
    to ``settings.defaultNumericDataType`` for numeric measures/metrics,
    otherwise maps ``resultType`` to a simple hint.

    *query* adds the columns only a query can name. A coalesce entry outputs
    its ``as`` alias, which is not a model dimension, so a model-only map has
    no entry for it and the column falls back to the executor's coarse hint -
    reporting a reconciled boolean as "string", because that hint cannot tell
    the two apart. The alias takes its type from its members, which the model
    requires to agree.
    """
    default_num = None
    if model.settings and model.settings.default_numeric_data_type:
        default_num = model.settings.default_numeric_data_type

    types: dict[str, str] = {}
    for label, dim in model.dimensions.items():
        types[label] = RESULT_TYPE_TO_HINT.get(str(dim.result_type), "string")
    for label, measure in model.measures.items():
        governed = governed_measure_data_type(measure, model.settings, model)
        types[label] = governed or RESULT_TYPE_TO_HINT.get(str(measure.result_type), "number")
    for label, metric in model.metrics.items():
        if metric.data_type:
            types[label] = metric.data_type
        elif default_num:
            types[label] = default_num
        else:
            types[label] = "number"
    if query is not None:
        from orionbelt.service.result_schema import dimension_labels

        select = getattr(query, "select", None)
        for label, declared in dimension_labels(getattr(select, "dimensions", None), model):
            if label in model.dimensions:
                continue  # a dimension's own name, already mapped under it
            rt = getattr(getattr(declared, "result_type", None), "value", None)
            if label and rt:
                types[label] = RESULT_TYPE_TO_HINT.get(rt, "string")
    return types


def build_format_map(model: Any) -> dict[str, str | None]:
    """Build a column-name -> format-string map from model dims/measures/metrics."""
    fmt: dict[str, str | None] = {}
    for label, dim in model.dimensions.items():
        if dim.format:
            fmt[label] = dim.format
    for label, measure in model.measures.items():
        if measure.format:
            fmt[label] = measure.format
    for label, metric in model.metrics.items():
        if metric.format:
            fmt[label] = metric.format
    return fmt


def build_result_columns(
    model: Any,
    exec_result: ExecutionResult,
    *,
    type_map: dict[str, str] | None = None,
    fmt_map: dict[str, str | None] | None = None,
    query: Any = None,
    skipped: frozenset[str] = frozenset(),
) -> list[ColumnMetadata]:
    """Decorate executor columns with model-declared types and formats.

    This is the canonical column shape persisted in the cache and surfaced by
    REST, so both cache writers (REST and pgwire) agree on the stored payload.
    Callers that already built the type/format maps (the REST response builder)
    can pass them in to avoid rebuilding.
    """
    model_type_map = type_map if type_map is not None else build_type_map(model, query)
    fmt_map = fmt_map if fmt_map is not None else build_format_map(model)
    for c in exec_result.columns:
        if fmt_map.get(c.name) is None and getattr(c, "default_format", None):
            fmt_map[c.name] = c.default_format
    # See ``_columns_and_maps``: a column reconciliation could not apply keeps
    # the engine's type, and the sidecar has to say so or a hit rebuilds
    # metadata that contradicts the rows it ships with.
    return [
        ColumnMetadata(
            name=c.name,
            type=(c.type_hint if c.name in skipped else model_type_map.get(c.name, c.type_hint)),
            format=fmt_map.get(c.name),
        )
        for c in exec_result.columns
    ]


def build_explain_response(result: Any) -> ExplainPlanResponse | None:
    """Build an ExplainPlanResponse from a CompilationResult, if explain exists."""
    if not result.explain:
        return None
    return ExplainPlanResponse(
        planner=result.explain.planner,
        planner_reason=result.explain.planner_reason,
        base_object=result.explain.base_object,
        base_object_reason=result.explain.base_object_reason,
        joins=[
            ExplainJoinResponse(
                from_object=j.from_object,
                to_object=j.to_object,
                join_columns=j.join_columns,
                reason=j.reason,
            )
            for j in result.explain.joins
        ],
        where_filter_count=result.explain.where_filter_count,
        having_filter_count=result.explain.having_filter_count,
        has_totals=result.explain.has_totals,
        cfl_legs=[
            ExplainCflLegResponse(
                measure_source=leg.measure_source,
                common_root=leg.common_root,
                reason=leg.reason,
                measures=leg.measures,
                joins=leg.joins,
            )
            for leg in result.explain.cfl_legs
        ],
    )


# --- TTL + cache get/set ----------------------------------------------------
#
# ``resolve_effective_ttl`` (and the ``resolve_cache_plan`` core it feeds) now
# live in ``orionbelt.service.query_execution`` so the Flight driver shares the
# exact key + TTL derivation without importing ``orionbelt.api``. It is
# re-exported here for backwards-compatible imports. See issue #126.


@dataclass
class CachedEntry:
    """A cache hit: the entry's stored column schema + row count, plus either
    the decoded ``data_table`` (JSON/TSV/pgwire) or the verbatim ``payload_blob``
    (raw-arrow passthrough). ``columns`` is ``[{name, type, format}]`` or None
    for entries written before the schema sidecar existed."""

    cached_at_iso: str
    columns: list[dict[str, Any]] | None
    row_count: int
    expires_at: datetime | None
    data_table: Any | None = None
    payload_blob: bytes | None = None


async def try_cache_get(cache: Cache, key: str) -> CachedEntry | None:
    """Best-effort cache lookup; failures degrade to a miss.

    Returns a :class:`CachedEntry` with the decoded data table plus the stored
    column schema + row count, or ``None``. The blob holds only row data; the
    response envelope (sql, timing, ``cached`` flag, …) is rebuilt fresh by the
    caller, so a hit's metadata is always correct.
    """
    try:
        result = await cache.get(key)
    except Exception:
        logger.debug("cache.get error", exc_info=True)
        return None
    if result is None:
        return None
    try:
        # Decode (gzip + Arrow IPC) runs off the event loop.
        table = await asyncio.to_thread(decode_data, result.payload)
    except Exception:
        logger.debug("cache decode failed", exc_info=True)
        return None
    return CachedEntry(
        cached_at_iso=_cached_at_iso(result),
        columns=result.columns,
        row_count=result.row_count,
        expires_at=result.expires_at,
        data_table=table,
    )


async def try_cache_get_raw(cache: Cache, key: str) -> CachedEntry | None:
    """Fetch a cached data blob WITHOUT decoding it, for arrow byte-passthrough.

    Skips the gzip + Arrow IPC decode that :func:`try_cache_get` does, so a
    ``format=arrow`` hit ships the stored *data* blob verbatim (data stays
    zero-copy) and rebuilds the response envelope from the entry's stored column
    schema + row count — no decode at all. Returns ``None`` on a miss.
    """
    try:
        result = await cache.get(key)
    except Exception:
        logger.debug("cache.get error", exc_info=True)
        return None
    if result is None:
        return None
    return CachedEntry(
        cached_at_iso=_cached_at_iso(result),
        columns=result.columns,
        row_count=result.row_count,
        expires_at=result.expires_at,
        payload_blob=result.payload,
    )


def _cached_at_iso(result: Any) -> str:
    iso: str = result.cached_at.isoformat().replace("+00:00", "Z")
    return iso


async def try_cache_set(
    *,
    cache: Cache,
    key: str,
    columns: list[ColumnMetadata],
    table: Any,
    rows: list[list[Any]],
    sql: str,
    dialect: str,
    physical_tables: list[str],
    row_count: int,
    ttl_seconds: int,
    datasource: str,
    model_id: str,
    expires_by: datetime | None = None,
) -> None:
    """Encode and store the row data + column schema. Failures are logged.

    ``table`` is the executor's Arrow table (``ExecutionResult.arrow_table``),
    read before ``rows`` materialises and frees it. Where there is one it is
    stored **verbatim**, so the blob carries the warehouse's own types.
    ``rows`` is the fallback for a PEP 249 result that has no table - a driver
    with no Arrow at all, or a process that never imported pyarrow - and there
    the types are inferred from the serialised values, as they always were.

    Storing the table is what makes one entry mean the same thing to every
    surface. Encoding from serialised rows instead put an ISO ``string`` in a
    timestamp column and base64 in a binary one, while Flight - which already
    stored its table verbatim - put ``timestamp[us]`` and ``binary`` in the
    same key. Whoever wrote first decided what the other read.

    Only the row data (blob) and the result's column schema + row count (entry
    sidecar) are cached; the response envelope (sql, explain, timing, ``cached``
    flag, …) is rebuilt fresh on every read. The column schema is stored so a
    hit rebuilds exact types even for empty / all-null results and so a raw-arrow
    hit can serve the blob verbatim without decoding it. ``sql`` is used for the
    query-hash bookkeeping, not persisted in the blob.
    """
    import json

    from orionbelt.cache import key as cache_key_mod

    try:
        payload = (
            encode_table(table)
            if table is not None
            else encode_data([c.name for c in columns], rows)
        )
    except Exception:
        logger.debug("cache encode failed", exc_info=True)
        return
    columns_json = json.dumps([c.model_dump() for c in columns], default=str)
    try:
        await cache.set(
            key,
            payload,
            ttl_seconds=ttl_seconds,
            physical_tables=list(physical_tables),
            datasource=datasource,
            model_id=model_id,
            query_hash=cache_key_mod.query_hash(sql=sql),
            dialect=dialect,
            row_count=row_count,
            columns_json=columns_json,
            expires_by=expires_by,
        )
    except Exception:
        logger.debug("cache.set error", exc_info=True)


# --- shared cached execution -----------------------------------------------


@dataclass
class CachedExecution:
    """Neutral result of a cache-aware execution, adapted per surface.

    Only row data is cached; each surface rebuilds the response envelope fresh
    from ``compile_result`` + ``model``, so a hit's timing and ``cached`` flag
    are always correct. A hit carries the decoded ``data_table`` (JSON/TSV and
    pgwire) and/or the raw ``payload_blob`` (arrow data zero-copy), plus the
    cache-read ``fetch_elapsed_ms`` and the entry's ``cached_at_iso``.
    """

    cached: bool
    cache_key: str | None
    ttl_outcome: TtlResult | None
    # Fresh (miss) path:
    exec_result: ExecutionResult | None
    columns: list[ColumnMetadata] | None
    # Cached (hit) path:
    fetch_elapsed_ms: float | None
    data_table: Any | None = None
    cached_at_iso: str | None = None
    # Raw stored data blob (gzip'd Arrow IPC) for byte-passthrough on arrow hits.
    payload_blob: bytes | None = None
    # Entry sidecar: the result column schema ([{name, type, format}]) + row
    # count, so a hit rebuilds exact types (even empty results) and a raw-arrow
    # hit frames the verbatim blob without decoding it.
    hit_columns: list[dict[str, Any]] | None = None
    row_count: int | None = None
    # When the hit's entry expires, where the backend knows it.
    expires_at: datetime | None = None
    # The zone a hit labels its timestamps without a zone with, as a run of
    # its query labels them (``ExecutionResult.timezone`` on a miss).
    timezone: ZoneInfo | None = None
    # Columns reconciliation could not cast to their declared type, as
    # ``(column, reason)``. Carried rather than recomputed because
    # reconciliation happens here - before the cache write - and is a no-op by
    # the time the response builder sees the result.
    declared_skips: list[tuple[str, str]] = field(default_factory=list)


async def hit_timezone(
    dialect: str, source: DataSource | None, tz: Any, override_db_tz: bool
) -> Any:
    """The zone a cache hit labels its timestamps without a zone with, as a run would.

    The zone of the source's sessions (:func:`session_timezone`, which
    connects to ask only where no query on the source has yet), unless
    ``override_db_tz``; else ``tz``.
    """
    if override_db_tz and tz is not None:
        return tz
    return await asyncio.to_thread(session_timezone, dialect, source) or tz


async def execute_query_with_cache(
    *,
    store: Any,
    model: Any,
    compile_result: Any,
    model_id: str,
    dialect: str,
    cache: Cache,
    cache_config: Any,
    datasource: str | None = None,
    source: DataSource | None = None,
    tz: Any = None,
    override_db_tz: bool = False,
    cacheable: bool = True,
    decode_payload: bool = True,
    declared_types: dict[str, Any] | None = None,
    query: Any = None,
    executor: Executor | None = None,
    key_sql: str | None = None,
    statements: Sequence[tuple[str, str]] | None = None,
    run: Callable[[], Awaitable[ExecutionResult]] | None = None,
    check_rows: Callable[[int], None] | None = None,
    expires_by: Callable[[], datetime | None] | None = None,
    sink: Callable[[Any], Any] | None = None,
    cache_if: Callable[[], bool] | None = None,
    max_ttl: float | None = None,
) -> CachedExecution:
    """Run a compiled query through the result cache, executing on a miss.

    Caching is skipped when ``cacheable`` is False or the SQL is
    non-deterministic. The actual DB execution runs off the event loop via
    ``asyncio.to_thread``. Shared by the REST, pgwire, and Flight surfaces so
    they hit one cache.

    ``decode_payload=False`` lets a caller that only needs the raw stored blob
    (the REST raw-arrow byte-passthrough) skip the gzip + Arrow decode on a hit:
    the returned :class:`CachedExecution` carries ``payload_blob`` and a ``None``
    ``envelope``. Every other surface leaves it True and gets the decoded rows.

    The query runs on ``source`` (``ob_flight.datasources.DataSource``),
    else on the dialect's implicit source. The cache is scoped to
    ``datasource`` if given, else to that source (see
    :func:`~orionbelt.cache.key.datasource_key_for`). Any session resolving
    to the same data source, model, dialect and compiled SQL shares entries.

    The query runs on ``executor``, else on the event loop's default one.

    ``key_sql`` is what the key is built from when the compiled SQL alone
    does not identify the result, and ``run`` computes the result in place of
    executing that SQL: a federated query uses both (see
    :func:`execute_federated_with_cache`). ``statements`` are then the queries
    ``run`` executes, each with its dialect. ``check_rows`` is called with the
    result's row count, on a hit and before a miss is stored, and may raise
    to refuse it: a result it refuses is never cached nor served.
    ``expires_by``, asked once the result is computed, is the moment the
    cached result must expire by: a result read from cached inputs expires no
    later than they do. The backend enforces it as it writes, so one whose
    inputs expired while it was computed or encoded is not stored.

    ``sink`` builds a fresh result's table from its batches (see
    :func:`~orionbelt.service.db_executor.execute_sql`), and ``cache_if``,
    asked once the result is computed, may decline to store it.

    A source that logs in as the user caps the TTL (``max_cache_ttl``);
    ``max_ttl`` caps it too, for a result that has no one source: a federated
    one passes the strictest cap among its legs' sources.

    A hit labels its timestamps without a zone as the run would have
    (:func:`hit_timezone`); one ``run`` computes, with ``tz``.
    """
    # One set of settings for the key and the query: the source's environment
    # may change while the cache lookup awaits. A query on the dialect's own
    # connection is given its implicit source's.
    source = source.snapshot() if source is not None else implicit_source(dialect)
    ds = datasource or (
        datasource_key_for(source) if source is not None else build_datasource_key(dialect)
    )
    caps = [max_ttl, max_cache_ttl(source) if source is not None else None]
    max_ttl = min((cap for cap in caps if cap is not None), default=None)
    cache_key: str | None = None
    ttl_outcome: TtlResult | None = None

    if cacheable:
        # Key + TTL derivation is shared with pgwire and Flight via
        # ``resolve_cache_plan`` so the same compiled query is keyed and TTL'd
        # identically on every surface (issue #126).
        plan = resolve_cache_plan(
            store=store,
            model_id=model_id,
            dialect=dialect,
            sql=key_sql if key_sql is not None else compile_result.key_sql,
            physical_tables=compile_result.physical_tables,
            cache=cache,
            cache_config=cache_config,
            datasource=ds,
            max_ttl=max_ttl,
            statements=statements,
        )
        ds = plan.datasource
        cache_key = plan.cache_key
        ttl_outcome = plan.ttl_outcome
        # A "no cache" TTL (unknown freshness, missing heartbeat, below-min)
        # must block reads as well as writes: serving an entry written
        # during an earlier cacheable window would defeat the freshness
        # policy. Writes are already gated on ttl below, so only read when
        # the current TTL says the query is cacheable.
        if cache_key is not None and ttl_outcome.ttl is not None:
            t0 = time.monotonic()
            entry = (
                await try_cache_get(cache, cache_key)
                if decode_payload
                else await try_cache_get_raw(cache, cache_key)
            )
            if entry is not None:
                if check_rows is not None:
                    check_rows(
                        entry.data_table.num_rows
                        if entry.data_table is not None
                        else entry.row_count or 0
                    )
                timezone = (
                    tz
                    if run is not None
                    else await hit_timezone(dialect, source, tz, override_db_tz)
                )
                return CachedExecution(
                    cached=True,
                    cache_key=cache_key,
                    ttl_outcome=ttl_outcome,
                    exec_result=None,
                    columns=None,
                    fetch_elapsed_ms=round((time.monotonic() - t0) * 1000, 2),
                    data_table=entry.data_table,
                    payload_blob=entry.payload_blob,
                    cached_at_iso=entry.cached_at_iso,
                    hit_columns=entry.columns,
                    row_count=entry.row_count,
                    expires_at=entry.expires_at,
                    timezone=timezone,
                )

    if run is not None:
        exec_result = await run()
    else:
        # In a copy of this context, so the thread knows the query's surface
        # (and the request's log context) as this coroutine does.
        exec_result = await asyncio.get_running_loop().run_in_executor(
            executor,
            contextvars.copy_context().run,
            functools.partial(
                execute_sql,
                compile_result.sql,
                dialect=dialect,
                source=source,
                tz=tz,
                override_db_tz=override_db_tz,
                # Passed only when given: callers' execute_sql need not take it.
                **({"sink": sink} if sink is not None else {}),
            ),
        )
    # Reconcile to the declared types *first*. ``rows`` below materialises the
    # Arrow table and frees it, and reconciliation needs that table - so doing
    # this later is doing it never, and the cache would additionally store the
    # engine's types rather than the model's. Both the response and the stored
    # blob therefore carry the reconciled column.
    # Opt-in, not defaulted. Defaulting to ``declared_arrow_types(model)``
    # enrolled every caller of this shared helper, including pgwire, which
    # asks for no reconciliation and whose wire types are consumed by BI
    # clients: a declared boolean cast to Arrow ``bool`` reports the coarse
    # hint "string", and pgwire's OID moved 701 (FLOAT8) -> 25 (TEXT) without
    # anyone choosing it. A surface opts in by passing its declared types.
    if check_rows is not None:
        check_rows(exec_result.row_count)
    declared_skips = (
        exec_result.reconcile_to_declared(declared_types) if declared_types is not None else []
    )

    columns = build_result_columns(
        model, exec_result, query=query, skipped=frozenset(n for n, _ in declared_skips)
    )
    # Read before ``rows`` is touched below, which materialises the table and
    # frees it. The table is what gets stored: encoding from serialised rows
    # instead is how the same key came to hold ISO strings when REST wrote it
    # and ``timestamp[us]`` when Flight did.
    arrow_table = exec_result.arrow_table

    if (
        cacheable
        and cache_key is not None
        and ttl_outcome is not None
        and ttl_outcome.ttl is not None
        and (cache_if is None or cache_if())
    ):
        await try_cache_set(
            cache=cache,
            key=cache_key,
            columns=columns,
            table=arrow_table,
            rows=exec_result.rows if arrow_table is None else [],
            sql=format_sql(compile_result.sql, dialect),
            dialect=dialect,
            physical_tables=compile_result.physical_tables,
            row_count=exec_result.row_count,
            ttl_seconds=ttl_outcome.ttl.seconds,
            datasource=ds,
            model_id=model_id,
            expires_by=expires_by() if expires_by is not None else None,
        )

    return CachedExecution(
        cached=False,
        cache_key=cache_key,
        ttl_outcome=ttl_outcome,
        exec_result=exec_result,
        columns=columns,
        fetch_elapsed_ms=None,
        declared_skips=declared_skips,
    )


# --- federated execution ------------------------------------------------------


# Admitted federated queries still running, held so a task whose caller was
# cancelled is not garbage-collected before it ends and frees its slot.
_admitted: set[asyncio.Future[Any]] = set()


def _admitted_done(gate: Any, work: asyncio.Future[Any]) -> None:
    """Free an admitted query's slot once its work has ended, however it ended."""
    _admitted.discard(work)
    gate.release()
    if not work.cancelled():
        # Retrieved so an error nobody waits for any more is not logged as
        # never retrieved; the caller still waiting has it raised.
        work.exception()


@dataclass(frozen=True)
class _LegQuery:
    """A leg as :func:`execute_query_with_cache` reads a compiled query."""

    sql: str
    physical_tables: list[str]

    @property
    def key_sql(self) -> str:
        """A leg is keyed on its own SQL: it carries no AST to reorder."""
        return self.sql


async def execute_federated_with_cache(
    *,
    store: Any,
    model: Any,
    compile_result: Any,
    model_id: str,
    cache: Cache,
    cache_config: Any,
    tz: Any = None,
    override_db_tz: bool = False,
    cacheable: bool = True,
    decode_payload: bool = True,
    declared_types: dict[str, Any] | None = None,
    query: Any = None,
) -> CachedExecution:
    """Run a federated query through the result cache: legs at once, then the combine.

    The result is cached like any query's. Its key covers the combine query
    and every leg's SQL with the data source it runs on, since the combine
    query alone (``... FROM leg_0 ...``) reads the same over any legs; its
    freshness comes from every table the legs read, so it lasts as long as the
    shortest-lived of them, and a change to any one invalidates it. A hit
    reads nothing else and runs nothing. A result computed from cached legs
    expires no later than the first of them, so it is never served after a
    fresh read of its legs would have changed it.

    On a miss the query waits for a federation slot (see
    ``service/federated_executor.py`` for the bounds it runs within), then
    each leg goes through the cache on its own, keyed by its source and SQL:
    a query that changes only the combine step - a filter after the join,
    HAVING, ORDER BY, LIMIT - still reuses the legs an earlier one fetched.
    A fact leg that may read only the keys its filtered dimension legs
    return, or join maps of a dimension leg's keys, runs after those legs
    (``federated_executor.injected_fact_leg``).

    Raises:
        ExecutionUnavailableError: No slot freed within the wait
            (``FEDERATION_BUSY``), or a leg's data source cannot be used.
        ExecutionError: A leg or the combine step failed; a leg's error names
            its data source.
    """
    from orionbelt.service import federated_executor as federation
    from orionbelt.service.datasource_selection import resolve_named_source

    plan = compile_result.federation
    if plan.timezone is not None:
        # The zone the legs read their timestamps without a zone in.
        tz = ZoneInfo(plan.timezone)
    sources: list[DataSource | None] = []
    for leg in plan.legs:
        try:
            source = resolve_named_source(leg.data_source, leg.dialect, model)
        except ExecutionUnavailableError as exc:
            raise ExecutionUnavailableError(f"{federation.leg_label(leg)}: {exc}") from exc
        # One set of settings for the key and the legs that run under it, an
        # implicit source's too.
        sources.append(source.snapshot() if source is not None else implicit_source(leg.dialect))
    leg_keys = [
        datasource_key_for(source) if source is not None else build_datasource_key(leg.dialect)
        for leg, source in zip(plan.legs, sources, strict=True)
    ]
    # The combined rows are as much each signed-in user's as their legs' are,
    # so they are cached no longer than the strictest of those sources allows.
    leg_caps = [max_cache_ttl(source) for source in sources if source is not None]
    max_ttl = min((cap for cap in leg_caps if cap is not None), default=None)
    key_sql = "\n;\n".join(
        [
            plan.combine_sql,
            *(
                f"-- {leg.name} on {key}\n{leg.sql}"
                for leg, key in zip(plan.legs, leg_keys, strict=True)
            ),
        ]
    )

    # When each leg served from the cache expires, as its backend recorded
    # it: the result expires with the first of them.
    leg_expiries: list[datetime] = []

    async def run_legs() -> ExecutionResult:
        limits = federation.federation_limits()
        gate = federation.admission_gate()
        ticket = gate.request()
        try:
            await asyncio.wait_for(asyncio.wrap_future(ticket), limits.queue_timeout_seconds)
        except (TimeoutError, asyncio.CancelledError) as exc:
            gate.withdraw(ticket)
            if isinstance(exc, TimeoutError):
                raise federation.busy_error(limits) from None
            raise
        pool = federation.leg_executor()

        async def run_admitted() -> ExecutionResult:
            spill = federation.QuerySpill(limits) if limits.spill_dir else None
            try:
                return await run_spilling(spill)
            finally:
                if spill is not None:
                    spill.close()

        async def run_spilling(spill: federation.QuerySpill | None) -> ExecutionResult:
            async def run_leg(leg: FederatedLeg, source: DataSource | None) -> Any:
                sink = federation.LegSink(leg, spill)
                try:
                    ran = await execute_query_with_cache(
                        store=store,
                        model=model,
                        compile_result=_LegQuery(leg.sql, list(leg.physical_tables)),
                        model_id=model_id,
                        dialect=leg.dialect,
                        source=source,
                        cache=cache,
                        cache_config=cache_config,
                        tz=tz,
                        override_db_tz=override_db_tz,
                        cacheable=cacheable,
                        executor=pool,
                        check_rows=functools.partial(federation.check_leg_rows, leg),
                        sink=sink,
                        # A spilled leg is not cached: storing it would read
                        # it all back into memory.
                        cache_if=lambda: not sink.spilled,
                    )
                except federation.FederatedLegError:
                    raise
                except ExecutionUnavailableError as exc:
                    raise ExecutionUnavailableError(f"{federation.leg_label(leg)}: {exc}") from exc
                except ExecutionError as exc:
                    raise federation.FederatedLegError(
                        f"{federation.leg_label(leg)} failed: {exc}"
                    ) from exc
                if ran.cached:
                    if ran.expires_at is not None:
                        leg_expiries.append(ran.expires_at)
                    table = ran.data_table
                else:
                    assert ran.exec_result is not None
                    table = federation.result_table(ran.exec_result)
                # The sink counted the leg as it streamed, but not as
                # normalizing converts it, nor a leg served from the cache or
                # fetched whole by a driver that does not stream.
                return federation.hold_leg(leg, table, spilled=sink.spilled)

            async def run_at_once(
                legs: list[tuple[FederatedLeg, DataSource | None]],
            ) -> dict[str, Any]:
                # Every leg runs to its end before an error is raised, so a
                # failed query does not give up its slot while its other legs
                # still hold connections.
                outcomes = await asyncio.gather(
                    *(run_leg(leg, source) for leg, source in legs), return_exceptions=True
                )
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
                return {leg.name: table for (leg, _), table in zip(legs, outcomes, strict=True)}

            legs = list(zip(plan.legs, sources, strict=True))
            fact, fact_source = legs[0]
            # The dimension legs the fact leg may read the keys of.
            first = {i.leg for i in plan.injections} | {m.leg for m in plan.key_maps}
            max_keys = federation.key_injection_max_keys(fact_source, fact.dialect) if first else 0
            if max_keys:
                # The fact leg waits for them, and reads only the keys they
                # return or joins maps of them; the other legs run beside it.
                # A leg it joins a map of is combined as the map's rows, which
                # replace it before the fact leg runs: its own rows are let go.
                joins_maps = (
                    asyncio.get_running_loop().run_in_executor(
                        pool,
                        contextvars.copy_context().run,
                        federation.joins_key_maps,
                        fact_source,
                        fact.dialect,
                    )
                    if plan.key_maps
                    else None
                )
                try:
                    tables = await run_at_once([leg for leg in legs[1:] if leg[0].name in first])
                finally:
                    # Run to its end, as the legs are: it holds a connection.
                    maps_keys = joins_maps is not None and await joins_maps
                fact, maps = federation.injected_fact_leg(
                    plan,
                    tables,
                    max_keys,
                    max_listed=federation.key_list_max_keys(fact_source, fact.dialect),
                    maps_keys=maps_keys,
                )
                tables.update(maps)
                rest = [leg for leg in legs[1:] if leg[0].name not in first]
                tables.update(await run_at_once([(fact, fact_source), *rest]))
            else:
                tables = await run_at_once(legs)
            return await asyncio.get_running_loop().run_in_executor(
                pool,
                contextvars.copy_context().run,
                federation.combine,
                plan,
                tables,
                tz,
                spill.directory if spill is not None else None,
            )

        # The work runs as a task of its own, and the slot is released when it
        # ends rather than when the caller stops waiting: cancelling a request
        # does not stop a leg or a combine already running in a thread, and
        # their connections and memory stay held until they finish.
        work = asyncio.ensure_future(run_admitted())
        _admitted.add(work)
        work.add_done_callback(functools.partial(_admitted_done, gate))
        return await asyncio.shield(work)

    return await execute_query_with_cache(
        store=store,
        model=model,
        compile_result=compile_result,
        model_id=model_id,
        dialect=plan.combine_dialect,
        datasource="federation:" + ",".join(leg_keys),
        cache=cache,
        cache_config=cache_config,
        tz=tz,
        cacheable=cacheable,
        decode_payload=decode_payload,
        declared_types=declared_types,
        query=query,
        key_sql=key_sql,
        statements=[
            (plan.combine_sql, plan.combine_dialect),
            *((leg.sql, leg.dialect) for leg in plan.legs),
        ],
        run=run_legs,
        expires_by=lambda: min(leg_expiries, default=None),
        max_ttl=max_ttl,
    )


def execute_federated(
    *,
    model: Any,
    compile_result: Any,
    store: Any = None,
    model_id: str = "",
    cache: Cache | None = None,
    cache_config: Any = None,
    tz: Any = None,
    override_db_tz: bool = False,
    declared_types: dict[str, Any] | None = None,
    query: Any = None,
) -> ExecutionResult:
    """Run a federated query from synchronous code: a Flight handler, the CLI.

    The same run as :func:`execute_federated_with_cache`, on an event loop of
    its own, so the thread calling it must not be running one. Without a
    ``cache`` and a ``store`` to resolve freshness from, nothing is cached.
    A hit comes back table-backed and reconciled, like a miss.
    """
    from orionbelt.cache.noop import NoopCache

    backend: Cache = cache if cache is not None else NoopCache()
    ran = asyncio.run(
        execute_federated_with_cache(
            store=store,
            model=model,
            compile_result=compile_result,
            model_id=model_id,
            cache=backend,
            cache_config=cache_config,
            tz=tz,
            override_db_tz=override_db_tz,
            cacheable=store is not None and getattr(backend, "backend_name", "noop") != "noop",
            declared_types=declared_types,
            query=query,
        )
    )
    if not ran.cached:
        assert ran.exec_result is not None  # a miss always executed
        return ran.exec_result
    table = ran.data_table
    if declared_types:
        from orionbelt.service.result_schema import reconcile_to_declared

        table, _ = reconcile_to_declared(table, declared_types)
    return execution_result_from_data(
        table,
        execution_time_ms=ran.fetch_elapsed_ms or 0.0,
        tz=ran.timezone,
        columns=ran.hit_columns,
    )


# --- data-table adapters (cache-hit reconstruction) -------------------------


def exec_columns_from_sidecar(columns: list[dict[str, Any]]) -> list[ColumnMeta]:
    """Reconstruct executor ``ColumnMeta`` from the stored column schema.

    The sidecar preserves the exact type + format the executor produced, so
    types survive empty / all-null results (which an Arrow-schema fallback would
    infer as ``null``). ``type`` is mapped to the coarse pgwire hint.
    """
    return [
        ColumnMeta(
            name=c.get("name", ""),
            type_hint=coarse_hint_from_type_name(c.get("type") or "string"),
            default_format=c.get("format"),
        )
        for c in columns
    ]


def exec_columns_from_table(data_table: Any) -> list[ColumnMeta]:
    """Reconstruct executor ``ColumnMeta`` from a cached data table's schema.

    Fallback for entries written before the column-schema sidecar existed.
    Mirrors the executor's own column build from an Arrow result (same
    ``_arrow_type_to_hint`` / ``_default_format_for_arrow_type``). Empty /
    all-null columns come back as ``null``-typed here — prefer
    :func:`exec_columns_from_sidecar` when the schema is available.
    """
    from orionbelt.service.db_executor import (
        _arrow_type_to_hint,
        _default_format_for_arrow_type,
    )

    return [
        ColumnMeta(
            name=field.name,
            type_hint=_arrow_type_to_hint(field.type),
            default_format=_default_format_for_arrow_type(field.type),
        )
        for field in data_table.schema
    ]


def execution_result_from_data(
    data_table: Any,
    *,
    execution_time_ms: float,
    tz: Any = None,
    columns: list[dict[str, Any]] | None = None,
) -> ExecutionResult:
    """Rebuild an ExecutionResult from a cached data table for wire encoding.

    The blob holds only row data; columns come from the stored schema sidecar
    (``columns``) when present — preserving exact types for empty / all-null
    results — else from the Arrow schema. ``execution_time_ms`` is the
    per-request value (cache fetch time on a hit), never a stored one.

    The result is **table-backed**, like a fresh one. That is the whole point:
    ``rows`` then runs the same ``_arrow_to_rows`` a miss runs, so a hit and
    the miss that filled it serialise identically instead of a hit returning
    whatever the stored cells happened to be. It also makes
    ``reconcile_to_declared`` work on a hit rather than silently doing nothing
    for want of a table, which is the trap four read paths rediscovered.

    ``tz`` labels naive timestamps exactly as it does on a miss.
    """
    cols = exec_columns_from_sidecar(columns) if columns else exec_columns_from_table(data_table)
    return ExecutionResult(
        columns=cols,
        arrow_table=data_table,
        row_count=data_table.num_rows,
        execution_time_ms=execution_time_ms,
        tz=tz,
    )


__all__ = [
    "CachedEntry",
    "CachedExecution",
    "ExecutionUnavailableError",
    "build_explain_response",
    "build_format_map",
    "build_result_columns",
    "build_type_map",
    "exec_columns_from_sidecar",
    "exec_columns_from_table",
    "execute_federated",
    "execute_federated_with_cache",
    "execute_query_with_cache",
    "execution_result_from_data",
    "RESULT_TYPE_TO_HINT",
    "resolve_cache_plan",
    "resolve_effective_ttl",
    "try_cache_get",
    "try_cache_get_raw",
    "try_cache_set",
]
