# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Query-execution helpers and core logic extracted from the session router."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import HTTPException, Response

from orionbelt.api.deps import (
    CacheRuntimeConfig,
    get_default_locale,
)
from orionbelt.api.query_cache import (
    build_explain_response,
    build_format_map,
    build_type_map,
    exec_columns_from_table,
    execute_federated_with_cache,
    execute_query_with_cache,
    execution_result_from_data,
)
from orionbelt.api.schemas import (
    ColumnMetadata,
    ExplainPlanResponse,
    FederationResponse,
    QueryExecuteResponse,
    ResolvedInfoResponse,
    StructuredWarning,
)
from orionbelt.api.services.query_compilation import federation_response
from orionbelt.api.warnings_adapter import semantic_error_to_warning
from orionbelt.cache.protocol import Cache
from orionbelt.compiler.validator import format_sql
from orionbelt.models.warnings import WarningCode
from orionbelt.service.datasource_selection import resolve_query_source
from orionbelt.service.db_executor import (
    ExecutionError,
    ExecutionUnavailableError,
    model_timezone,
)
from orionbelt.service.model_store import ModelStore
from orionbelt.service.result_schema import (
    contradictions,
    declared_arrow_types,
    reconcile_to_declared,
    reconciliation_possible,
)
from orionbelt.service.value_formatting import format_row, to_tsv

# Column type/format helpers live in orionbelt.api.query_cache (shared with the
# pgwire/Flight cache path). Re-exported here under their historical private
# names for existing importers (value_formatting, oneshot).
_build_type_map = build_type_map
_build_format_map = build_format_map
_build_explain_response = build_explain_response

# Response formats the execute endpoints can emit.
ExecuteFormat = Literal["json", "tsv", "arrow"]

# Historical Accept token used to negotiate the arrow surface.
ARROW_STREAM_MEDIA_TYPE = "application/vnd.apache.arrow.stream"

# The ``format=arrow`` response is a length-prefixed frame that separates the
# freshly-assembled metadata (JSON) from the cached row data (gzip'd Arrow IPC):
#
#     [u32 big-endian json_len][JSON envelope utf-8][gzip'd Arrow IPC stream]
#
# Only the row data is cached; the JSON envelope (sql, explain, timing,
# ``cached`` flag, …) is rebuilt per request, so a cache hit reports correct
# per-request metadata for every consumer. The Arrow sub-part carries its own
# gzip, so on a hit it is the verbatim cached data blob (data stays zero-copy);
# the whole frame is NOT additionally HTTP-gzip'd.
ORIONBELT_RESULT_MEDIA_TYPE = "application/vnd.orionbelt.result+arrow"


def negotiate_execute_format(format_param: ExecuteFormat, accept: str | None) -> ExecuteFormat:
    """Resolve the effective response format from ``?format=`` + the Accept header.

    An explicit ``?format=`` (``tsv``/``arrow``) always wins. Otherwise, a
    client asking for the Arrow frame via ``Accept`` — either the result frame
    media type this endpoint emits or the historical arrow-stream token — gets
    the Arrow frame; everything else stays JSON.
    """
    if format_param in ("tsv", "arrow"):
        return format_param
    if accept:
        lowered = accept.lower()
        if ORIONBELT_RESULT_MEDIA_TYPE in lowered or ARROW_STREAM_MEDIA_TYPE in lowered:
            return "arrow"
    return "json"


@dataclass(frozen=True)
class _Provenance:
    """Where a result came from: the federated legs, and the cache TTL it was
    stored or served with, or why it was not stored.

    Worked out before the response is built, so the JSON body and the Arrow
    envelope carry the same fields.
    """

    federation: FederationResponse | None = None
    ttl_seconds: int | None = None
    ttl_source: str | None = None
    ttl_limiting_table: str | None = None

    def fields(self) -> dict[str, Any]:
        """As ``QueryExecuteResponse`` keyword arguments."""
        return {
            "federation": self.federation,
            "ttl_seconds": self.ttl_seconds,
            "ttl_source": self.ttl_source,
            "ttl_limiting_table": self.ttl_limiting_table,
        }


def _provenance(compile_result: Any, ttl_outcome: Any, *, report_no_cache: bool) -> _Provenance:
    """The provenance of one response.

    *ttl_outcome* is ``None`` where the cache was not consulted. The reason a
    result was not stored is reported for a fresh run only: a hit was stored.
    """
    federation = federation_response(compile_result)
    if ttl_outcome is None:
        return _Provenance(federation=federation)
    ttl = ttl_outcome.ttl
    if ttl is not None:
        return _Provenance(
            federation=federation,
            ttl_seconds=ttl.seconds,
            ttl_source=ttl.source,
            ttl_limiting_table=ttl.limiting_table,
        )
    reason = ttl_outcome.no_cache_reason
    if not report_no_cache or reason is None:
        return _Provenance(federation=federation)
    return _Provenance(
        federation=federation,
        ttl_source="no_cache"
        if reason.value == "unknown_freshness"
        else f"no_cache:{reason.value}",
        ttl_limiting_table=ttl_outcome.no_cache_table,
    )


def _arrow_envelope_dict(
    *,
    columns_meta: list[ColumnMetadata],
    sql: str,
    dialect: str,
    explain: ExplainPlanResponse | None,
    warnings: list[Any],
    sql_valid: bool,
    execution_time_ms: float,
    timezone: str | None,
    resolved: ResolvedInfoResponse,
    physical_tables: list[str],
    row_count: int,
    cached: bool,
    cached_at: str | None,
    provenance: _Provenance,
) -> dict[str, Any]:
    """Assemble the JSON metadata envelope prepended to the Arrow data frame.

    Mirrors the JSON ``QueryExecuteResponse`` fields minus ``rows`` (which ride
    in the Arrow data sub-part); a test holds the two to the same fields. Built
    fresh every request from the compile result + per-request timing, so it is
    never cached.
    """
    federation = provenance.federation
    return {
        "columns": [c.model_dump() for c in columns_meta],
        "sql": sql,
        "dialect": dialect,
        "explain": explain.model_dump() if explain else None,
        "warnings": [w.model_dump() for w in warnings],
        "sql_valid": sql_valid,
        "execution_time_ms": execution_time_ms,
        "timezone": timezone,
        "resolved": resolved.model_dump(),
        "physical_tables": list(physical_tables),
        "row_count": row_count,
        "cached": cached,
        "cached_at": cached_at,
        "ttl_seconds": provenance.ttl_seconds,
        "ttl_source": provenance.ttl_source,
        "ttl_limiting_table": provenance.ttl_limiting_table,
        "federation": federation.model_dump() if federation is not None else None,
    }


def _frame_result(meta: dict[str, Any], gzipped_data: bytes) -> Response:
    """Emit the length-prefixed ``[u32 len][json][gzip'd arrow]`` frame."""
    import json as _json

    meta_bytes = _json.dumps(meta, default=str).encode("utf-8")
    body = len(meta_bytes).to_bytes(4, "big") + meta_bytes + gzipped_data
    return Response(content=body, media_type=ORIONBELT_RESULT_MEDIA_TYPE)


def _physical_tables_for(model: Any, result: Any) -> list[str]:
    """Compute qualified physical tables touched by a compilation."""
    names = list(dict.fromkeys(result.resolved.fact_tables))
    if result.explain:
        for j in result.explain.joins:
            for nm in (j.from_object, j.to_object):
                if nm not in names:
                    names.append(nm)
        for leg in result.explain.cfl_legs:
            if leg.measure_source and leg.measure_source not in names:
                names.append(leg.measure_source)
    out: list[str] = []
    for nm in names:
        obj = model.data_objects.get(nm)
        if obj is None:
            out.append(nm)
            continue
        parts = [p for p in (obj.database, obj.schema_name, obj.code) if p]
        out.append(".".join(parts) if parts else nm)
    return out


def _render_response(
    *,
    response_format: ExecuteFormat,
    format_values: bool,
    locale: str,
    accept_encoding: str | None,
    columns_meta: list[ColumnMetadata],
    rows: list[list[Any]],
    fmt_map: dict[str, Any],
    type_map: dict[str, str],
    sql: str,
    dialect: str,
    explain: ExplainPlanResponse | None,
    warnings: list[Any],
    sql_valid: bool,
    resolved: ResolvedInfoResponse,
    physical_tables: list[str],
    row_count: int,
    execution_time_ms: float,
    timezone: str | None,
    cached: bool = False,
    cached_at: str | None = None,
    arrow_table: Any = None,
    provenance: _Provenance | None = None,
) -> QueryExecuteResponse | Response:
    """Render already-resolved columns + RAW rows into the requested surface.

    Shared by the fresh-execute and cache-hit paths so a cached raw result is
    delivered identically to a freshly executed one. Value-formatting is a
    delivery-time leaf op applied *here* (never baked into the cache): ``tsv``
    always formats, ``json`` and ``arrow`` format only when ``format_values`` is
    set. Arrow without ``format_values`` (the UI round trip) ships raw typed,
    locale-neutral values verbatim; arrow *with* ``format_values`` bakes the
    locale-aware display strings into the Arrow data.
    """
    column_names = [c.name for c in columns_meta]
    provenance = provenance or _Provenance()

    if response_format == "arrow":
        from orionbelt.cache import result_codec

        # Default (UI round trip): raw typed, locale-neutral values, formatted
        # client-side. With format_values the locale-aware display strings are
        # encoded into the Arrow data, mirroring the JSON format_values variant.
        arrow_rows: list[list[Any]]
        if format_values:
            # Every cell is a display string by construction, so there is no
            # driver type left to preserve and the table is the wrong source.
            arrow_rows = [
                cast(
                    list[Any],
                    format_row(
                        row,
                        column_names=column_names,
                        fmt_map=fmt_map,
                        type_map=type_map,
                        locale=locale,
                    ),
                )
                for row in rows
            ]
            gzipped_data = result_codec.encode_data(column_names, arrow_rows)
        else:
            # The driver's table, verbatim, so the bytes a miss returns are the
            # bytes the cache stored and a later hit hands back. Encoding from
            # ``rows`` instead re-inferred the types from values that had
            # already been serialised, which is how a timestamp column left as
            # ``string`` in an Arrow response whose own envelope called it a
            # datetime. Falls back to the rows for a result with no table (a
            # PEP 249 driver, or a process without pyarrow).
            arrow_rows = rows
            gzipped_data = (
                result_codec.encode_table(arrow_table)
                if arrow_table is not None
                else result_codec.encode_data(column_names, arrow_rows)
            )
        meta = _arrow_envelope_dict(
            columns_meta=columns_meta,
            sql=sql,
            dialect=dialect,
            explain=explain,
            warnings=warnings,
            sql_valid=sql_valid,
            execution_time_ms=execution_time_ms,
            timezone=timezone,
            resolved=resolved,
            physical_tables=physical_tables,
            row_count=row_count,
            cached=cached,
            cached_at=cached_at,
            provenance=provenance,
        )
        return _frame_result(meta, gzipped_data)

    if response_format == "tsv":
        formatted = [
            format_row(
                row,
                column_names=column_names,
                fmt_map=fmt_map,
                type_map=type_map,
                locale=locale,
            )
            for row in rows
        ]
        return Response(
            content=to_tsv(column_names, formatted),
            media_type="text/tab-separated-values",
        )

    if format_values:
        out_rows: list[list[Any]] = [
            cast(
                list[Any],
                format_row(
                    row,
                    column_names=column_names,
                    fmt_map=fmt_map,
                    type_map=type_map,
                    locale=locale,
                ),
            )
            for row in rows
        ]
    else:
        out_rows = rows

    return QueryExecuteResponse(
        sql=sql,
        dialect=dialect,
        columns=columns_meta,
        rows=out_rows,
        row_count=row_count,
        execution_time_ms=execution_time_ms,
        timezone=timezone,
        resolved=resolved,
        warnings=warnings,
        sql_valid=sql_valid,
        explain=explain,
        physical_tables=list(physical_tables),
        cached=cached,
        cached_at=cached_at,
        **provenance.fields(),
    )


def _columns_and_maps(
    model: Any,
    exec_columns: list[Any],
    query: Any = None,
    skipped: frozenset[str] = frozenset(),
) -> tuple[list[ColumnMetadata], dict[str, Any], dict[str, str]]:
    """Build ``columns_meta`` + the fmt/type maps from executor columns + model.

    Sourced from the executor's column list (name + ``type_hint`` +
    ``default_format``), so a cache hit — whose columns are reconstructed from
    the Arrow schema via :func:`exec_columns_from_table` — yields identical
    metadata to a fresh execution.
    """
    model_type_map = _build_type_map(model, query)
    fmt_map = _build_format_map(model)
    # Auto-default for columns without an explicit model-side format — the
    # executor proposes a pattern based on the column's Arrow / driver type
    # (None for ints/strings/dates so they stay as bare ``str(val)``;
    # ``"#,##0.00"`` for floats and decimals). Raw-mode ``select.fields``
    # projections benefit most: physical columns no longer need a measure
    # to inherit a sensible locale-aware render.
    for c in exec_columns:
        if fmt_map.get(c.name) is None and getattr(c, "default_format", None):
            fmt_map[c.name] = c.default_format

    # A column reconciliation could not apply keeps the engine's type, so
    # reporting the declared one makes the metadata contradict the rows beside
    # it - `Tier -> boolean` over values 0, 1, 7. The declaration is still
    # carried, as a DECLARED_TYPE_NOT_APPLIED warning; what the `type` field
    # says is what the data *is*. pgwire has always worked this way, since its
    # hint follows the Arrow type rather than the model map.
    columns_meta = [
        ColumnMetadata(
            name=c.name,
            type=(
                (c.type_hint or "string")
                if c.name in skipped
                else model_type_map.get(c.name, c.type_hint or "string")
            ),
            format=fmt_map.get(c.name),
        )
        for c in exec_columns
    ]
    # Merge the executor's type_hint as a fallback for columns that aren't
    # exposed via the dimension/measure/metric layer — notably raw-mode
    # ``select.fields`` projections, which reference physical columns the
    # model-level type_map doesn't list. Without this merge, a numeric raw
    # column ("decimal(18, 2)" from the driver) wouldn't be classified as
    # numeric in format_row.
    type_map: dict[str, str] = {
        c.name: (
            (c.type_hint or "")
            if c.name in skipped
            else model_type_map.get(c.name, c.type_hint or "")
        )
        for c in exec_columns
    }
    return columns_meta, fmt_map, type_map


def _declared_type_warnings(skips: list[tuple[str, str]]) -> list[StructuredWarning]:
    """A ``DECLARED_TYPE_NOT_APPLIED`` warning per column a result could not
    give its declared type."""
    return [
        StructuredWarning(
            code=WarningCode.DECLARED_TYPE_NOT_APPLIED,
            message=f"Column '{name}' was not reconciled to its declared type: {reason}",
            context={"column": name, "reason": reason},
        )
        for name, reason in skips
    ]


def _build_execute_response(
    *,
    compile_result: Any,
    exec_result: Any,
    model: Any,
    response_format: ExecuteFormat,
    format_values: bool,
    locale: str,
    accept_encoding: str | None = None,
    cached: bool = False,
    cached_at: str | None = None,
    declared_skips: list[tuple[str, str]] | None = None,
    query: Any = None,
    provenance: _Provenance | None = None,
) -> QueryExecuteResponse | Response:
    """Build the JSON QueryExecuteResponse, or a TSV / Arrow Response.

    ``format_values`` is forced True for TSV; numeric cells are rendered with
    each column's display ``format`` pattern using locale-aware separators. On a
    cache hit ``exec_result`` is reconstructed from the cached data table, with
    ``execution_time_ms`` set to the cache fetch time and ``cached=True``.
    """
    # Reconcile against the declaration before anything reads ``rows``, which
    # materialises the Arrow table and frees it. An engine answers in the types
    # it has, and those are not always the ones the model named: MySQL has no
    # boolean, so a declared one arrives as ``int64`` 1; Dremio returns ``date``
    # as ``date64[ms]``. Flight has always cast to the declared schema; this is
    # REST catching up, so a column's type is a property of the model rather
    # than of whichever engine is behind it today.
    # ``None`` means nobody has reconciled this result yet; a list - including
    # an empty one - means the cache-aware path already did, before it wrote
    # the entry. Adding to it instead of choosing would double-report: a column
    # that could not be cast keeps its engine type, so re-running re-derives
    # the same skip and the caller sees the warning twice.
    #
    # A cache *hit* deliberately passes ``None``. Its data is already
    # reconciled, so the re-run is a no-op for every column that succeeded and
    # re-derives the skips for the ones that did not - which is how a hit
    # reports the same warnings as the miss that filled it, without the entry
    # having to carry them.
    skips = (
        list(declared_skips)
        if declared_skips is not None
        else exec_result.reconcile_to_declared(
            declared_arrow_types(model, query, dialect=compile_result.dialect)
        )
    )
    declared_warnings = _declared_type_warnings(skips)
    columns_meta, fmt_map, type_map = _columns_and_maps(
        model, exec_result.columns, query, frozenset(name for name, _ in skips)
    )
    # Before ``rows`` below, which materialises the table and frees it.
    arrow_table = exec_result.arrow_table
    # The Arrow frame carries the table itself. Only values to format, or a
    # result without a table (a PEP 249 driver), need the rows: building them
    # cost 39 ms on a 100k-row result that an Arrow response then never read.
    needs_rows = response_format != "arrow" or format_values or arrow_table is None

    return _render_response(
        response_format=response_format,
        format_values=format_values,
        locale=locale,
        accept_encoding=accept_encoding,
        columns_meta=columns_meta,
        rows=exec_result.rows if needs_rows else [],
        arrow_table=arrow_table,
        fmt_map=fmt_map,
        type_map=type_map,
        sql=format_sql(compile_result.sql, compile_result.dialect),
        dialect=compile_result.dialect,
        explain=_build_explain_response(compile_result),
        warnings=[semantic_error_to_warning(w) for w in compile_result.warnings]
        + declared_warnings,
        sql_valid=compile_result.sql_valid,
        resolved=ResolvedInfoResponse(
            fact_tables=compile_result.resolved.fact_tables,
            dimensions=compile_result.resolved.dimensions,
            measures=compile_result.resolved.measures,
        ),
        physical_tables=list(compile_result.physical_tables),
        row_count=exec_result.row_count,
        execution_time_ms=exec_result.execution_time_ms,
        timezone=exec_result.timezone,
        cached=cached,
        cached_at=cached_at,
        provenance=provenance,
    )


async def _run_with_cache(
    *,
    store: ModelStore,
    model: Any,
    compile_result: Any,
    session_id: str,
    model_id: str,
    dialect: str,
    cache: Cache,
    cache_config: CacheRuntimeConfig,
    response_format: ExecuteFormat,
    format_values: bool,
    locale: str | None,
    timezone_override: str | None,
    accept_encoding: str | None = None,
    query: Any = None,
) -> QueryExecuteResponse | Response:
    """Cache-aware execute pipeline shared by session and shortcut endpoints.

    ``query`` is optional and used only to name the columns a query invents: a
    coalesce entry's ``as`` alias is not a model dimension, so without it that
    column keeps whatever type the engine returned.

    Looks up the cache before executing, stores on miss, and surfaces the
    ``cached`` / ``ttl_*`` metadata. The cache holds RAW, locale-neutral rows
    keyed on the query alone, so every surface — raw JSON, value-formatted JSON,
    TSV and Arrow — shares one entry and is rendered on delivery. Formatting is
    never baked into the cache.
    """
    tz = model_timezone(model.settings, timezone_override)

    # Both the canonical JSON shape and the Arrow stream cache the same typed,
    # locale-neutral rows, so they share entries. TSV and value-formatted JSON
    # skip caching (locale-keyed proliferation). Skip the whole cache machinery
    # (key + freshness TTL + get) when the backend is a no-op, so the default
    # deployment doesn't pay a per-query model scan for a cache that never hits.
    # Caching stores RAW, locale-neutral rows keyed on the query only;
    # presentation (format_values / tsv / arrow) is a delivery-time leaf op.
    # So cacheability is format-independent — every surface reads/writes the
    # same raw entry. Determinism + freshness TTL still gate the actual store
    # inside execute_query_with_cache.
    cacheable = getattr(cache, "backend_name", "noop") != "noop"

    # A raw ``format=arrow`` request (no value formatting) only needs the stored
    # blob to hand back verbatim, so tell the cache to skip the gzip + Arrow
    # decode on a hit (true zero-copy). Every other surface needs decoded rows.
    # A raw-arrow response ships the stored blob verbatim, so it normally needs
    # no decode. The exception is a model that declares a type an engine may
    # have failed to express: the entry could have been written by a surface
    # that does not reconcile - pgwire shares this cache and passes no declared
    # types - and serving it verbatim hands a REST arrow client int64 data
    # under a sidecar that says boolean. Where that is possible the blob is
    # decoded and reconciled like any other hit; where it is not, which is
    # almost every query, the zero-copy path is unchanged.
    declared_for_query = declared_arrow_types(model, query, dialect=compile_result.dialect)
    decode_payload = not (
        response_format == "arrow"
        and not format_values
        and not reconciliation_possible(declared_for_query)
    )

    try:
        if compile_result.federation is not None:
            cached = await execute_federated_with_cache(
                store=store,
                model=model,
                compile_result=compile_result,
                model_id=model_id,
                cache=cache,
                cache_config=cache_config,
                tz=tz,
                override_db_tz=True,
                cacheable=cacheable,
                decode_payload=decode_payload,
                declared_types=declared_for_query,
                query=query,
            )
        else:
            cached = await execute_query_with_cache(
                store=store,
                model=model,
                compile_result=compile_result,
                model_id=model_id,
                dialect=compile_result.dialect,
                source=resolve_query_source(model, compile_result),
                cache=cache,
                cache_config=cache_config,
                tz=tz,
                override_db_tz=True,
                cacheable=cacheable,
                decode_payload=decode_payload,
                declared_types=declared_for_query,
                query=query,
            )
    except ExecutionUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except ExecutionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None

    # Locale resolution order: request ?locale= -> model settings.defaultLocale
    # -> DEFAULT_LOCALE env. Drives value-formatting separators. Resolved before
    # the hit/miss split because cache hits now format on delivery too.
    model_default_locale = model.settings.default_locale if model.settings else None
    effective_locale = (
        locale if locale is not None else (model_default_locale or get_default_locale())
    )

    if cached.cached:
        # Only row data is cached; rebuild the response envelope fresh from the
        # compile result so per-request fields (timing, ``cached``) are correct
        # for every surface. ``execution_time_ms`` becomes the cache fetch time.
        assert cached.fetch_elapsed_ms is not None
        fetch_ms = cached.fetch_elapsed_ms
        if (
            response_format == "arrow"
            and not format_values
            and not reconciliation_possible(declared_for_query)
        ):
            # Raw-arrow hit: ship the stored DATA blob verbatim (data stays
            # zero-copy) with a fresh JSON envelope prepended. The column schema
            # + row count come from the entry sidecar, so nothing decodes the
            # blob. (Legacy entries without the sidecar decode for schema.)
            assert cached.payload_blob is not None
            from orionbelt.cache import result_codec

            # The blob is shipped as it is, but its types are judged as the
            # miss judged them: from the schema alone, without its rows.
            skips = contradictions(
                result_codec.decode_schema(cached.payload_blob), declared_for_query
            )
            if cached.hit_columns is not None:
                columns_meta = [ColumnMetadata.model_validate(c) for c in cached.hit_columns]
                row_count = cached.row_count or 0
            else:
                data_table = result_codec.decode_data(cached.payload_blob)
                columns_meta, _, _ = _columns_and_maps(model, exec_columns_from_table(data_table))
                row_count = data_table.num_rows
            meta = _arrow_envelope_dict(
                columns_meta=columns_meta,
                sql=format_sql(compile_result.sql, compile_result.dialect),
                dialect=compile_result.dialect,
                explain=_build_explain_response(compile_result),
                warnings=[semantic_error_to_warning(w) for w in compile_result.warnings]
                + _declared_type_warnings(skips),
                sql_valid=compile_result.sql_valid,
                execution_time_ms=fetch_ms,
                timezone=str(cached.timezone) if cached.timezone is not None else None,
                resolved=ResolvedInfoResponse(
                    fact_tables=compile_result.resolved.fact_tables,
                    dimensions=compile_result.resolved.dimensions,
                    measures=compile_result.resolved.measures,
                ),
                physical_tables=list(compile_result.physical_tables),
                row_count=row_count,
                cached=True,
                cached_at=cached.cached_at_iso,
                provenance=_provenance(compile_result, cached.ttl_outcome, report_no_cache=False),
            )
            return _frame_result(meta, cached.payload_blob)

        # JSON / TSV / value-formatted-arrow hit: reconstruct the executor result
        # from the cached data table (columns from the schema sidecar, so exact
        # types survive empty / all-null results) and render like a fresh run.
        assert cached.data_table is not None
        # Reconcile the table here rather than leaving it to the response
        # builder. The rebuilt result is table-backed now, so the builder
        # *could* do it - but it is handed ``declared_skips`` and would then
        # double-report every column it could not cast.
        #
        # The cast itself is a no-op: the entry was reconciled before it was
        # written. What this recovers is the *skips* - the columns that could
        # not be cast are still at their engine type in the stored table, so
        # re-examining it names them again, and a hit reports the same warnings
        # as the miss that filled it without the entry having to carry them.
        hit_table, hit_skips = reconcile_to_declared(
            cached.data_table, declared_arrow_types(model, query, dialect=compile_result.dialect)
        )
        hit_exec_result = execution_result_from_data(
            hit_table,
            execution_time_ms=fetch_ms,
            tz=cached.timezone,
            columns=cached.hit_columns,
        )
        return _build_execute_response(
            compile_result=compile_result,
            exec_result=hit_exec_result,
            model=model,
            declared_skips=hit_skips,
            query=query,
            response_format=response_format,
            format_values=format_values,
            locale=effective_locale,
            accept_encoding=accept_encoding,
            cached=True,
            cached_at=cached.cached_at_iso,
            provenance=_provenance(compile_result, cached.ttl_outcome, report_no_cache=False),
        )

    # A fresh run reports its TTL, or why it was not stored, only where a cache
    # was consulted at all.
    return _build_execute_response(
        compile_result=compile_result,
        exec_result=cached.exec_result,
        model=model,
        response_format=response_format,
        format_values=format_values,
        locale=effective_locale,
        accept_encoding=accept_encoding,
        declared_skips=cached.declared_skips,
        provenance=_provenance(
            compile_result, cached.ttl_outcome if cacheable else None, report_no_cache=True
        ),
    )
