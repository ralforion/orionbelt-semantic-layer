# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""API request/response Pydantic schemas."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from orionbelt.models.query import QueryFilterItem, QueryObject
from orionbelt.models.semantic import ExpressionMode, RepeatedDSTHour, WeekStart


class StructuredWarning(BaseModel):
    """Structured warning shape used uniformly across the API.

    Mirrors ``SemanticError`` from ``models/errors.py`` but is the public-facing
    API model. Agents can branch on ``code`` (stable identifier from the
    warning taxonomy in ``models/warnings.py``) without parsing ``message``.
    """

    code: str = Field(description="Stable identifier from the warning taxonomy")
    severity: str = Field(default="warning", description="One of: error, warning, info")
    message: str = Field(description="Human-readable description")
    path: str | None = Field(
        default=None,
        description="JSON path into the request body or model location",
    )
    hint: str | None = Field(default=None, description="Optional remediation suggestion")
    context: dict[str, Any] | None = Field(
        default=None,
        description="Optional structured detail (which measure, dataObject, etc.)",
    )


class ResolvedInfoResponse(BaseModel):
    """Information about what was resolved during compilation."""

    fact_tables: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)


class ExplainJoinResponse(BaseModel):
    """Explanation of a single join step."""

    from_object: str
    to_object: str
    join_columns: list[str] = Field(default_factory=list)
    reason: str


class ExplainCflLegResponse(BaseModel):
    """Explanation of a single CFL leg."""

    measure_source: str
    common_root: str
    reason: str
    measures: list[str] = Field(default_factory=list)
    joins: list[str] = Field(default_factory=list)


class ExplainPlanResponse(BaseModel):
    """Full query plan explanation with reasoning."""

    planner: str
    planner_reason: str
    base_object: str
    base_object_reason: str
    joins: list[ExplainJoinResponse] = Field(default_factory=list)
    where_filter_count: int = 0
    having_filter_count: int = 0
    has_totals: bool = False
    cfl_legs: list[ExplainCflLegResponse] = Field(default_factory=list)


class FederatedLegResponse(BaseModel):
    """One data source's query in a federated query."""

    name: str = Field(description="The relation the combine query reads it as (leg_0, ...)")
    data_source: str | None = Field(description="The data source it runs on")
    dialect: str
    sql: str
    data_objects: list[str] = Field(default_factory=list)


class FederationResponse(BaseModel):
    """How a query reading several data sources is split.

    Each leg runs on its data source; ``sql`` of the response is the combine
    query, which joins and re-aggregates the legs' results in DuckDB.
    """

    legs: list[FederatedLegResponse]
    combine_dialect: str


class QueryCompileResponse(BaseModel):
    """Response body for POST /query/sql."""

    sql: str
    dialect: str
    resolved: ResolvedInfoResponse
    warnings: list[StructuredWarning] = Field(default_factory=list)
    sql_valid: bool = True
    explain: ExplainPlanResponse | None = None
    physical_tables: list[str] = Field(
        default_factory=list,
        description=(
            "Deduplicated DATABASE.SCHEMA.CODE strings the query touches. "
            "Drives freshness-cache TTL composition and heartbeat invalidation."
        ),
    )
    federation: FederationResponse | None = Field(
        default=None,
        description=(
            "Set when the query reads data objects of several data sources: the "
            "query each runs, while `sql` is the DuckDB query combining them."
        ),
    )


class ColumnMetadata(BaseModel):
    """Metadata for a single result column."""

    name: str
    type: str = Field(
        description=(
            "Column type: 'string', 'number', 'datetime', 'boolean', 'binary', "
            "or a 'decimal(p, s)' string for governed DECIMAL columns. DECIMAL "
            "cells are delivered in JSON as an exact decimal string (not a "
            "float) so precision beyond float's ~15-16 significant digits is "
            "preserved (issue #136); the pgwire surface reports them as NUMERIC."
        )
    )
    format: str | None = Field(
        default=None,
        description="Display format pattern from model (e.g. '#,##0.00', '0.00%')",
    )


class QueryExecuteResponse(BaseModel):
    """Response body for POST /query/execute."""

    sql: str
    dialect: str
    columns: list[ColumnMetadata] = Field(default_factory=list)
    rows: list[list[object]] = Field(default_factory=list)
    row_count: int = 0
    execution_time_ms: float = 0.0
    timezone: str | None = Field(
        default=None,
        description="IANA timezone used to label naive timestamps in results",
    )
    resolved: ResolvedInfoResponse = Field(default_factory=ResolvedInfoResponse)
    warnings: list[StructuredWarning] = Field(default_factory=list)
    sql_valid: bool = True
    explain: ExplainPlanResponse | None = None
    physical_tables: list[str] = Field(
        default_factory=list,
        description="Deduplicated DATABASE.SCHEMA.CODE strings the query touched.",
    )
    cached: bool = Field(
        default=False,
        description="Whether the result came from the freshness-driven cache.",
    )
    cached_at: str | None = Field(
        default=None,
        description="ISO 8601 timestamp the cached result was first computed.",
    )
    ttl_seconds: int | None = Field(
        default=None,
        description="Effective TTL applied to this entry, in seconds.",
    )
    ttl_source: str | None = Field(
        default=None,
        description=(
            "Where the TTL came from: freshness_derived | caller_capped | "
            "user_login_capped | default_unknown | no_cache | floor_below_min."
        ),
    )
    ttl_limiting_table: str | None = Field(
        default=None,
        description="Physical table whose contract drove the effective TTL.",
    )
    federation: FederationResponse | None = Field(
        default=None,
        description=(
            "Set when the query read data objects of several data sources: the "
            "query each ran, while `sql` is the DuckDB query that combined them. "
            "The result is cached like any query's, and each leg's on its own."
        ),
    )


class SessionQueryExecuteRequest(BaseModel):
    """Request body for POST /sessions/{session_id}/query/execute."""

    model_id: str
    query: QueryObject
    dialect: str | None = Field(
        default=None,
        description=(
            "SQL dialect. Resolution: explicit value → model.settings.defaultDialect → "
            "DB_VENDOR env → 'postgres'."
        ),
    )


class SemanticQLRequest(BaseModel):
    """Request body for POST /sessions/{id}/query/semantic-ql.

    Accepts BI-style SQL against the model's virtual table — the translator
    in ``compiler/sql_translator.py`` converts it to a :class:`QueryObject`.
    See ``design/PLAN_flight_natural_sql.md``.
    """

    model_id: str = Field(description="Model loaded in the session")
    sql: str = Field(
        min_length=1,
        max_length=200_000,
        description=(
            "OrionBelt Semantic QL (OBSQL): SELECT <dim/measure labels> FROM <model_name> "
            "[WHERE ...] [HAVING ...] [ORDER BY ...] [LIMIT n] "
            "[WITH ROLLUP | WITH CUBE]. JOINs, CTEs, subqueries, UNION, "
            "window functions, and SELECT * are rejected."
        ),
    )
    dialect: str | None = Field(
        default=None,
        description=(
            "SQL dialect for compilation. Resolution: explicit → "
            "model.settings.defaultDialect → DB_VENDOR → 'postgres'."
        ),
    )


class SemanticQLCompileResponse(BaseModel):
    """Response body for POST /sessions/{id}/query/semantic-ql/compile.

    Mirrors :class:`QueryCompileResponse` but also surfaces the intermediate
    :class:`QueryObject` so callers can see *what their SQL translated to*.
    """

    sql: str
    dialect: str
    query: dict[str, Any] = Field(description="JSON shape of the translated QueryObject.")
    resolved: ResolvedInfoResponse
    warnings: list[StructuredWarning] = Field(default_factory=list)
    sql_valid: bool = True
    explain: ExplainPlanResponse | None = None
    physical_tables: list[str] = Field(default_factory=list)
    federation: FederationResponse | None = None


class ValidateRequest(BaseModel):
    """Request body for POST /validate."""

    model_yaml: str | None = Field(
        default=None,
        description="OBML model as YAML string (provide model_yaml OR model_json)",
        max_length=5_000_000,
    )
    model_json: dict[str, object] | str | None = Field(
        default=None,
        description="OBML model as JSON object or JSON string (auto-parsed)",
    )
    extends: list[str] | None = Field(
        default=None,
        description="Optional inline YAML strings of analytical fragments to merge",
    )
    inherits: str | None = Field(
        default=None,
        description="Optional model ID of an already-loaded parent model in the session",
    )

    @model_validator(mode="after")
    def _parse_model_json_string(self) -> ValidateRequest:
        if isinstance(self.model_json, str):
            self.model_json = json.loads(self.model_json)
        return self


class ValidateResponse(BaseModel):
    """Response body for POST /validate."""

    valid: bool
    errors: list[ErrorDetail] = Field(default_factory=list)
    warnings: list[ErrorDetail] = Field(default_factory=list)


class ErrorDetail(BaseModel):
    """A single validation error or warning detail.

    Same shape as :class:`StructuredWarning`. Used by the validation endpoint
    so callers see errors and warnings with the same fields.
    """

    code: str
    message: str
    path: str | None = None
    severity: str = "error"
    hint: str | None = None
    context: dict[str, Any] | None = None
    suggestions: list[str] = Field(default_factory=list)


class DialectInfo(BaseModel):
    """Information about a supported dialect."""

    name: str
    capabilities: dict[str, bool] = Field(
        default_factory=dict,
        description="Structural SQL feature flags (CTEs, QUALIFY, ILIKE, GROUP BY ALL).",
    )
    supported_aggregations: list[str] = Field(
        default_factory=list,
        description=(
            "Every OBML ``aggregation:`` value this dialect can compute, sorted. "
            "Stated positively because that is the question a client is asking: "
            "the answer needs no second call to learn the full vocabulary and "
            "subtract from it."
        ),
    )
    supported_functions: list[str] = Field(
        default_factory=list,
        description=(
            "Every portable-catalog scalar function this dialect can render, "
            "sorted. The catalog's signatures and pinned semantics are at "
            "/v1/reference/functions."
        ),
    )


class DialectListResponse(BaseModel):
    """Response for GET /dialects."""

    dialects: list[DialectInfo] = Field(default_factory=list)


class DataSourceInfo(BaseModel):
    """A configured data source, without anything secret."""

    name: str = Field(description="What models and requests call it (settings.defaultDataSource).")
    dialect: str
    description: str | None = Field(default=None, description="What it holds.")
    target: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "The database, catalog, schema or project it reads. Never a host, user, "
            "password or token."
        ),
    )


class DataSourceListResponse(BaseModel):
    """Response for GET /datasources."""

    datasources: list[DataSourceInfo] = Field(default_factory=list)


class DataSourceSchemasResponse(BaseModel):
    """Response for GET /datasources/{name}/schemas."""

    datasource: str
    dialect: str
    schemas: list[str] = Field(
        default_factory=list, description="User schemas, without the engine's own."
    )


class InspectedColumn(BaseModel):
    """A column as the database declares it."""

    model_config = {"populate_by_name": True}

    name: str
    data_type: str = Field(alias="dataType", description="The engine's own type name.")
    ordinal: int = Field(description="Position in the table, counted from 1.")
    nullable: bool | None = Field(default=None, description="None where the catalog does not say.")
    comment: str | None = None
    primary_key: bool = Field(default=False, alias="primaryKey")


class InspectedForeignKey(BaseModel):
    """A foreign key; ``columns`` pair with ``referredColumns`` by position."""

    model_config = {"populate_by_name": True}

    name: str | None = None
    columns: list[str]
    referred_schema: str | None = Field(default=None, alias="referredSchema")
    referred_table: str = Field(alias="referredTable")
    referred_columns: list[str] = Field(alias="referredColumns")


class InspectedTable(BaseModel):
    """A table or view and what the catalog knows of it."""

    model_config = {"populate_by_name": True}

    name: str
    kind: Literal["table", "view", "materialized_view"]
    comment: str | None = None
    columns: list[InspectedColumn] = Field(default_factory=list)
    primary_key: list[str] = Field(default_factory=list, alias="primaryKey")
    foreign_keys: list[InspectedForeignKey] = Field(default_factory=list, alias="foreignKeys")
    view_definition: str | None = Field(
        default=None,
        alias="viewDefinition",
        description="The view's SQL; only with ?view_definitions=true.",
    )


class SchemaInspectionResponse(BaseModel):
    """Response for GET /datasources/{name}/schemas/{schema}/tables."""

    model_config = {"populate_by_name": True}

    datasource: str
    dialect: str
    schema_name: str = Field(alias="schema")
    tables: list[InspectedTable] = Field(default_factory=list)
    warnings: list[str] = Field(
        default_factory=list,
        description="Catalog facts (keys, view bodies) that could not be read.",
    )


class HealthResponse(BaseModel):
    """Health check response."""

    status: str = "ok"
    version: str = ""
    auth_mode: str = Field(
        default="none",
        description="Effective auth mode: 'none', 'api_key', or 'oidc'. "
        "Clients check this to know whether a credential is required.",
    )


class CacheStatsResponse(BaseModel):
    """Response body for GET /v1/cache/stats."""

    backend: str
    entry_count: int = 0
    total_size_bytes: int = 0
    max_size_bytes: int = 0
    hit_count_total: int = 0
    miss_count_total: int = 0
    hit_rate: float = 0.0
    oldest_entry: str | None = None
    next_sweep_at: str | None = None
    tracked_physical_tables: int = 0
    heartbeat_invalidations_total: int = 0


class CacheSweepResponse(BaseModel):
    """Response body for POST /v1/cache/sweep."""

    backend: str
    ttl_evicted: int = 0
    capacity_evicted: int = 0


class CacheClearResponse(BaseModel):
    """Response body for POST /v1/cache/clear."""

    backend: str
    entries_cleared: int = 0


class CompilationCacheStatsResponse(BaseModel):
    """Response body for GET /v1/cache/compilation."""

    enabled: bool
    entries: int
    bytes: int
    max_entries: int
    max_bytes: int
    hits: int
    misses: int
    bypasses: int
    evictions: int


class CompilationCacheClearResponse(BaseModel):
    """Response body for POST /v1/cache/compilation/clear."""

    entries_cleared: int = 0


class HeartbeatRequest(BaseModel):
    """Request body for POST /v1/heartbeat.

    Identifies a *physical* table by its database/schema/code triple. The
    ETL job knows what it just refreshed; OBSL maps that to every cached
    query that touched the table. See PLAN_freshness_driven_cache.md §9.
    """

    database: str = Field(min_length=1, max_length=255)
    schema_name: str = Field(min_length=1, max_length=255, alias="schema")
    table: str = Field(min_length=1, max_length=255)
    timestamp: str | None = Field(
        default=None,
        description=(
            "ISO 8601 timestamp the refresh completed. Defaults to server "
            "now() when omitted; clamped to now() when in the future."
        ),
    )

    model_config = {"populate_by_name": True}


class HeartbeatResponse(BaseModel):
    """Response body for POST /v1/heartbeat."""

    table_ref: str
    recorded_at: str
    invalidated_cache_entries: int
    affected_data_objects: list[str] = Field(default_factory=list)


class CacheSettingsInfo(BaseModel):
    """Public view of result-cache configuration (GET /v1/settings).

    Always present so clients can see whether caching is on. Sensitive
    fields (heartbeat token) are reported as a flag, not the value.
    """

    backend: str = Field(description="'noop' (disabled) or 'file' (enabled)")
    enabled: bool = Field(description="True when ``backend != 'noop'``")
    min_ttl_seconds: int
    max_ttl_seconds: int
    max_value_bytes: int
    max_disk_bytes: int
    sweep_interval_seconds: int
    unknown_freshness_policy: str = Field(
        description="'no_cache' or 'default_ttl' — how to treat tables without a refresh: block"
    )
    unknown_freshness_default_ttl: int
    heartbeat_endpoint_enabled: bool = Field(
        description="True when HEARTBEAT_AUTH_TOKEN is configured (POST /v1/heartbeat live)"
    )


class FlightSettingsInfo(BaseModel):
    """Arrow Flight SQL server status (included when FLIGHT_ENABLED=true)."""

    enabled: bool = True
    port: int = 8815
    auth_mode: str = "none"
    db_vendor: str = "duckdb"


class ModelSettingsInfo(BaseModel):
    """The settings in force for the loaded model, not the keys it wrote.

    A setting with a default reports that default, whether the model stated it
    or not: a client asking which calendar or expression mode applies wants the
    answer, and an absent key cannot distinguish "unset" from "unsupported by
    this server". Only settings with no default — a timezone, a dialect — are
    absent when unset, since there is nothing to report.
    """

    model_config = {"populate_by_name": True}

    default_numeric_data_type: str | None = Field(
        default=None,
        alias="defaultNumericDataType",
        description="Default decimal(p, s) type used when a column omits dataType",
    )
    default_timezone: str | None = Field(
        default=None,
        alias="defaultTimezone",
        description=(
            "IANA zone the model's timestamps without one were written in, and the "
            "zone its queries are in when it sets no queryTimezone"
        ),
    )
    override_database_timezone: bool = Field(
        default=False,
        alias="overrideDatabaseTimezone",
        description=(
            "Deprecated, no effect: results are labeled with the zone written into the SQL"
        ),
    )
    default_dialect: str | None = Field(
        default=None,
        alias="defaultDialect",
        description="SQL dialect used when callers omit `dialect` on query requests",
    )
    default_data_source: str | None = Field(
        default=None,
        alias="defaultDataSource",
        description="Configured data source (GET /v1/datasources) the model's queries run on",
    )
    default_locale: str | None = Field(
        default=None,
        alias="defaultLocale",
        description="BCP-47 locale used to format result values when a request omits ?locale=",
    )
    query_timezone: str | None = Field(
        default=None,
        alias="queryTimezone",
        description=(
            "IANA zone the model's queries read and report timestamps in, written into "
            "the SQL; a request's ?timezone= wins over it"
        ),
    )
    repeated_dst_hour: str | None = Field(
        default=RepeatedDSTHour.MERGE.value,
        alias="repeatedDSTHour",
        description=(
            "How a timestamp_tz is grouped in the hour the clocks go back over: 'merge', "
            "one row per clock time, or 'separate', one per moment"
        ),
    )
    week_start: str | None = Field(
        default=WeekStart.MONDAY.value,
        alias="weekStart",
        description="Day a week begins on for weekly truncation: 'monday' (ISO) or 'sunday'",
    )
    fiscal_year_start_month: int = Field(
        default=1,
        alias="fiscalYearStartMonth",
        description=(
            "Month (1-12) the fiscal year starts in, for the fiscal_quarter and fiscal_year "
            "grains; a fiscal year is named after the year it ends in"
        ),
    )
    expression_mode: str | None = Field(
        default=ExpressionMode.PERMISSIVE.value,
        alias="expressionMode",
        description=(
            "Whether a function outside the portable catalog is a warning "
            "('permissive') or an error ('portable')"
        ),
    )


class TimezoneResolutionInfo(BaseModel):
    """The zone the model's queries read and report their timestamps in.

    ``effective`` is the model's ``queryTimezone``, else its ``defaultTimezone``,
    else UTC, written into each query's SQL; a request's ``?timezone=`` wins
    over it. ``host`` and ``database`` are shown for diagnostics only: neither
    decides a result. ``database`` is populated lazily on first query execution
    per dialect; it is ``null`` until then. Reading this endpoint never probes
    the database.
    """

    model: str | None = Field(default=None, description="settings.defaultTimezone")
    host: str | None = Field(default=None, description="OS / process timezone")
    database: str | None = Field(
        default=None,
        description="Detected database session timezone (null if not probed yet)",
    )
    effective: str = Field(
        description="The zone the model's queries are in without a request's own"
    )
    override_database_timezone: bool = Field(
        default=False,
        description="The model's overrideDatabaseTimezone, deprecated and without effect",
    )
    now: str = Field(description="Current wall-clock time in the effective TZ (ISO 8601)")
    utc: str = Field(description="Current UTC time (ISO 8601, Z suffix) for reference")
    database_detected: bool = Field(
        default=False,
        description="Whether DB session TZ detection has run for this dialect",
    )
    database_raw: str | None = Field(
        default=None,
        description=(
            "Raw cached DB session TZ value (for diagnostics). "
            "When `database_detected` is true and this is null, detection ran "
            "but did not store a value (query failed or returned SYSTEM)."
        ),
    )


class DialectResolutionInfo(BaseModel):
    """Dialect resolution chain for query compilation.

    Order on each request: explicit ``dialect`` body field →
    ``settings.defaultDialect`` → ``DB_VENDOR`` env → ``"postgres"``.
    ``effective`` here is what gets used when a caller omits ``dialect``.
    """

    model: str | None = Field(default=None, description="settings.defaultDialect")
    env: str | None = Field(default=None, description="DB_VENDOR env (server config)")
    effective: str = Field(description="Dialect used when request omits `dialect`")


class OneshotBatchLimits(BaseModel):
    """Server-side limits for the one-shot batch endpoint."""

    max_queries: int
    max_parallelism: int
    default_timeout_ms: int
    batch_timeout_ms: int


class SettingsResponse(BaseModel):
    """Response for GET /settings — public configuration for clients."""

    version: str = Field(default="", description="OrionBelt Semantic Layer release version")
    api_version: str = Field(default="v1", description="REST API version prefix")
    single_model_mode: bool = False
    model_yaml: str | None = Field(
        default=None,
        description="Pre-loaded OBML YAML content (only when single_model_mode is true)",
    )
    session_ttl_seconds: int = 1800
    session_max_age_seconds: int = Field(
        default=86400,
        description="Absolute max session lifetime in seconds",
    )
    max_sessions: int = Field(
        default=500,
        description="Global concurrent session cap",
    )
    max_models_per_session: int = Field(
        default=10,
        description="Maximum models per session",
    )
    query_execute: bool = Field(
        default=False,
        description="Whether POST /query/execute is available",
    )
    model_extensions: Literal["full", "measures_metrics", "none"] = Field(
        default="full",
        description=(
            "What a client may load on top of a model. `full`: no MODEL_FILES, any model "
            "with full `inherits`. `measures_metrics`: a fragment that inherits a curated "
            "model may add measures and metrics (CURATED_EXTENSIONS_ENABLED). `none`: curated "
            "models take no additions."
        ),
    )
    flight: FlightSettingsInfo | None = Field(
        default=None,
        description="Arrow Flight SQL server info (present only when Flight is enabled)",
    )
    model_settings: ModelSettingsInfo | None = Field(
        default=None,
        description="Loaded model's `settings:` block (single-model mode only)",
    )
    timezone: TimezoneResolutionInfo | None = Field(
        default=None,
        description="Timezone resolution chain (single-model mode only)",
    )
    dialect: DialectResolutionInfo | None = Field(
        default=None,
        description="SQL dialect resolution chain",
    )
    oneshot_batch: OneshotBatchLimits | None = Field(
        default=None,
        description="Limits for POST /v1/oneshot/batch",
    )
    cache: CacheSettingsInfo | None = Field(
        default=None,
        description="Result-cache configuration. Always present.",
    )


# ---------------------------------------------------------------------------
# Session schemas
# ---------------------------------------------------------------------------


class SessionCreateRequest(BaseModel):
    """Request body for POST /sessions."""

    metadata: dict[str, str] = Field(default_factory=dict)
    perspective: str | None = Field(
        default=None,
        description=(
            "The session's perspective: every query and listing on a model of the "
            "session that declares it is in it, unless it names another. A model "
            "without it is read whole."
        ),
    )


class SessionUpdateRequest(BaseModel):
    """Request body for PATCH /sessions/{session_id}."""

    perspective: str | None = Field(
        description=(
            "The session's perspective, or null for none: every query and listing "
            "on a model of the session that declares it is in it, unless it names "
            "another. A model without it is read whole."
        ),
    )

    model_config = {"extra": "forbid"}


class SessionResponse(BaseModel):
    """Single session info."""

    session_id: str
    created_at: datetime
    last_accessed_at: datetime
    model_count: int
    metadata: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime = Field(description="Idle TTL deadline (refreshed on each access)")
    max_expires_at: datetime = Field(description="Absolute lifetime deadline (fixed at creation)")
    perspective: str | None = Field(default=None, description="The session's perspective, if any")


class SessionListResponse(BaseModel):
    """Response for GET /sessions."""

    sessions: list[SessionResponse]


class FanTrapRisk(BaseModel):
    """A potential fan-trap: two facts joined to a shared dim via the same FK."""

    tables: list[str] = Field(description="Physical tables involved in the risk")
    reason: str = Field(description="Plain-text explanation of the risk")
    suggested_pattern: str = Field(
        default="composite_fact_layer",
        description="Recommended OBSL pattern for resolving the risk",
    )


class ModelHealth(BaseModel):
    """Structural health summary of a loaded model's join graph.

    Fields are computed during model load (no extra round trip needed). See
    ``design/PLAN_agent_api_improvements.md`` §1.4.
    """

    status: str = Field(
        default="ok",
        description="One of: ok, warnings, errors",
    )
    data_objects: int = 0
    joins: int = 0
    orphan_data_objects: list[str] = Field(default_factory=list)
    fan_trap_risks: list[FanTrapRisk] = Field(default_factory=list)
    unreachable_dimensions: list[str] = Field(default_factory=list)
    warnings_count: int = 0


class ModelLoadRequest(BaseModel):
    """Request body for POST /sessions/{session_id}/models."""

    model_yaml: str | None = Field(
        default=None,
        description="OBML model as YAML string (provide model_yaml OR model_json)",
        max_length=5_000_000,
    )
    model_json: dict[str, object] | str | None = Field(
        default=None,
        description="OBML model as JSON object or JSON string (auto-parsed)",
    )
    extends: list[str] | None = Field(
        default=None,
        description="Optional inline YAML strings of analytical fragments to merge",
    )
    inherits: str | None = Field(
        default=None,
        description=(
            "Optional model ID of an already-loaded parent model in the session. With "
            "MODEL_FILES and CURATED_EXTENSIONS_ENABLED it must be a curated model (the copy a "
            "new session starts with), and the model may only add measures and metrics."
        ),
    )
    inherits_curated: str | None = Field(
        default=None,
        description=(
            "Name of a curated model (MODEL_FILES, GET /v1/models) the model builds on, "
            "in place of `inherits`. Only with CURATED_EXTENSIONS_ENABLED; the model may "
            "then only add measures and metrics, under names the curated model does not have."
        ),
    )
    dedup: bool = Field(
        default=True,
        description=(
            "When True (default), identical OBML content already loaded in this session "
            "reuses the existing model_id (response.model_load == 'reused'). "
            "When False, always loads fresh."
        ),
    )
    datasource: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Name of a configured data source (GET /v1/datasources) to run this "
            "model's queries on, replacing its settings.defaultDataSource. The "
            "same YAML loaded with another data source is another model."
        ),
    )

    @model_validator(mode="after")
    def _parse_model_json_string(self) -> ModelLoadRequest:
        if isinstance(self.model_json, str):
            self.model_json = json.loads(self.model_json)
        if self.inherits and self.inherits_curated:
            raise ValueError("Provide either inherits or inherits_curated, not both")
        return self


class ModelLoadResponse(BaseModel):
    """Response for POST /sessions/{session_id}/models."""

    model_id: str
    data_objects: int
    dimensions: int
    measures: int
    metrics: int
    warnings: list[StructuredWarning] = Field(default_factory=list)
    model_load: str = Field(
        default="fresh",
        description=(
            "Whether the load parsed a fresh model or reused an existing one. "
            "Values: 'fresh' | 'reused'."
        ),
    )
    health: ModelHealth | None = Field(
        default=None,
        description=(
            "Structural health of the model's join graph: orphan dataObjects, "
            "fan-trap risks, unreachable dimensions. Always present on a fresh load."
        ),
    )


class ModelSummaryResponse(BaseModel):
    """Short model summary for listing."""

    model_id: str
    data_objects: int
    dimensions: int
    measures: int
    metrics: int


class SessionQueryRequest(BaseModel):
    """Request body for POST /sessions/{session_id}/query/sql."""

    model_id: str
    query: QueryObject
    dialect: str | None = Field(
        default=None,
        description=(
            "SQL dialect. Resolution: explicit value → model.settings.defaultDialect → "
            "DB_VENDOR env → 'postgres'."
        ),
    )


class DiagramResponse(BaseModel):
    """Response for GET /sessions/{session_id}/models/{model_id}/diagram/er."""

    mermaid: str = Field(description="Mermaid ER diagram script")


# ---------------------------------------------------------------------------
# OSI ↔ OBML conversion schemas
# ---------------------------------------------------------------------------


class ExampleSummary(BaseModel):
    """Short summary of a model example (list endpoint)."""

    name: str
    description: str
    intent_tags: list[str] = Field(default_factory=list)


class ExampleDetail(BaseModel):
    """Full detail of a single example, including the query payload."""

    name: str
    description: str
    intent_tags: list[str] = Field(default_factory=list)
    query: dict[str, Any]
    compiled_sql_preview: str | None = Field(
        default=None,
        description=(
            "Compiled SQL when the example resolves cleanly against the loaded model. "
            "Null when compilation fails."
        ),
    )


class ExampleListResponse(BaseModel):
    """Response body for GET .../examples and GET .../examples?intent=..."""

    examples: list[ExampleSummary] = Field(default_factory=list)
    suggestion: str | None = Field(
        default=None,
        description=(
            "When ?intent= matches no examples, lists the available tags so callers "
            "can adjust the query."
        ),
    )


class GapItem(BaseModel):
    """The refusals of one error code and name, counted."""

    code: str = Field(description="The error code, e.g. UNKNOWN_MEASURE or FANOUT")
    subject: str | None = Field(
        default=None,
        description="The name the error is about, e.g. the unknown measure; null when none",
    )
    count: int = Field(description="How many refused queries had this error")
    callers: int = Field(
        description="How many different callers asked; always 1 unless you see every caller"
    )
    first_seen: datetime
    last_seen: datetime
    suggestions: list[str] = Field(
        default_factory=list, description="Names the model suggested instead, in the latest refusal"
    )


class GapEvent(BaseModel):
    """One error of one refused query."""

    at: datetime
    surface: str = Field(description="Where the query came in: rest, pgwire or other")
    code: str
    subject: str | None = None
    suggestions: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(
        default_factory=list, description="Dimensions the query asked for"
    )
    measures: list[str] = Field(default_factory=list, description="Measures the query asked for")
    fields: list[str] = Field(default_factory=list, description="Raw fields the query asked for")
    message: str | None = Field(default=None, description="The error message; GAP_LOG=full only")
    filters: list[dict[str, Any]] | None = Field(
        default=None,
        description="The query's where and having filters; GAP_LOG=full only, null without any",
    )


class GapsResponse(BaseModel):
    """Response body for GET .../gaps: what the model could not answer."""

    model_id: str
    mode: str = Field(description="GAP_LOG as configured: off, names or full")
    scope: Literal["own", "all"] = Field(
        description="own: only your queries' refusals; all: every caller's (signed-in admins)"
    )
    gaps: list[GapItem] = Field(
        default_factory=list, description="One row per error code and name, most frequent first"
    )
    recent: list[GapEvent] = Field(
        default_factory=list, description="The latest refusals, newest first"
    )


class JoinPathStep(BaseModel):
    """A single step in the planner's join path."""

    from_object: str
    to_object: str
    cardinality: str = Field(description="many-to-one, one-to-one, or many-to-many")
    fk: str | None = Field(default=None, description="Join key columns as 'a, b'")


class DatabaseExplain(BaseModel):
    """Raw EXPLAIN output from the warehouse for the compiled SQL.

    OBSL does not normalize across dialects — the ``explain_output`` is
    opaque text in the dialect's native EXPLAIN format.
    """

    dialect: str
    compiled_sql: str
    explain_output: str
    explain_format: str = Field(default="text", description="Format of explain_output")
    leg: str | None = Field(
        default=None, description="For a query across data sources, the leg explained"
    )
    data_source: str | None = Field(
        default=None, description="For a query across data sources, the data source it runs on"
    )


class QueryPlanRequest(BaseModel):
    """Request body for POST /sessions/{sid}/query/plan.

    See ``design/PLAN_agent_api_improvements.md`` §2.
    """

    model_id: str
    query: QueryObject
    dialect: str | None = Field(
        default=None,
        description=(
            "SQL dialect. Resolution: explicit value → model.settings.defaultDialect → "
            "DB_VENDOR env → 'postgres'."
        ),
    )
    include_database_explain: bool = Field(
        default=False,
        description=(
            "When true, also run EXPLAIN <sql> against the configured warehouse and "
            "include the raw output. Off by default — opt in costs a warehouse round trip."
        ),
    )


class QueryPlanResponse(BaseModel):
    """Response body for POST /sessions/{sid}/query/plan."""

    status: str = Field(default="ok", description="ok | error")
    planner: str = ""
    planner_reason: str = ""
    physical_tables: list[str] = Field(default_factory=list)
    join_path: list[JoinPathStep] = Field(default_factory=list)
    filters_applied: int = 0
    warnings: list[StructuredWarning] = Field(default_factory=list)
    would_compile: bool = True
    compiled_sql_length_estimate: int = 0
    database_explain: DatabaseExplain | None = None
    database_explain_legs: list[DatabaseExplain] = Field(
        default_factory=list,
        description=(
            "For a query across data sources, EXPLAIN of each leg on its own data source, "
            "and no database_explain: the step combining the legs runs in OBSL's in-memory "
            "DuckDB over their results, not in a warehouse."
        ),
    )


class ConvertRequest(BaseModel):
    """Request body for POST /convert/osi-to-obml."""

    input_yaml: str = Field(description="Source YAML content to convert", max_length=5_000_000)


class OBMLtoOSIRequest(ConvertRequest):
    """Request body for POST /convert/obml-to-osi."""

    model_name: str = Field(default="semantic_model", description="Name for the OSI model")
    model_description: str = Field(default="", description="Description for the OSI model")
    ai_instructions: str = Field(default="", description="AI instructions for the OSI model")
    include_ontology: bool = Field(
        default=False,
        # OpenAPI-only deprecation flag; using ``deprecated=True`` would make
        # Pydantic emit a DeprecationWarning on every attribute read (the handler
        # reads it on every request), so mark it via the JSON schema instead.
        json_schema_extra={"deprecated": True},
        description=(
            "Removed. The OSI ontology emit is no longer supported (generating an "
            "ontology from a logical model is out of scope). Sending true returns "
            "410 Gone; omit this field."
        ),
    )


class ValidationDetail(BaseModel):
    """Validation result from conversion."""

    schema_valid: bool = True
    semantic_valid: bool = True
    schema_errors: list[str] = Field(default_factory=list)
    semantic_errors: list[str] = Field(default_factory=list)
    semantic_warnings: list[str] = Field(default_factory=list)


class ConvertResponse(BaseModel):
    """Response body for conversion endpoints."""

    output_yaml: str = Field(description="Converted YAML content")
    warnings: list[str] = Field(default_factory=list, description="Conversion warnings")
    validation: ValidationDetail = Field(
        default_factory=ValidationDetail,
        description="Validation results for the converted output",
    )
    input_validation: ValidationDetail | None = Field(
        default=None,
        description=(
            "Validation results for the source input, when the endpoint runs an "
            "input-side schema check (e.g. /convert/osi-to-obml validates the OSI "
            "input against the vendored OSI v0.2 schema). None when no input-side "
            "validation runs."
        ),
    )


class OSIModelLoadRequest(BaseModel):
    """Request body for POST /sessions/{session_id}/models/from-osi."""

    osi_yaml: str = Field(
        description="Open Semantic Interchange (OSI) model as a YAML string",
        max_length=5_000_000,
    )
    dedup: bool = Field(
        default=True,
        description=(
            "When True (default), if the converted OBML content is already loaded in "
            "this session the existing model_id is reused (model_load == 'reused'). "
            "When False, always loads fresh."
        ),
    )


class OSIModelLoadResponse(ModelLoadResponse):
    """Response for POST /sessions/{session_id}/models/from-osi.

    Extends the standard model-load response with the OSI -> OBML
    conversion warnings and the input-side OSI schema validation so a
    caller sees both the conversion outcome and the resulting model.
    """

    conversion_warnings: list[str] = Field(
        default_factory=list,
        description="Warnings emitted while converting the OSI input to OBML",
    )
    input_validation: ValidationDetail | None = Field(
        default=None,
        description="Validation of the OSI input against the vendored OSI schema",
    )


# ---------------------------------------------------------------------------
# Model discovery schemas
# ---------------------------------------------------------------------------


class ConceptMappingDetail(BaseModel):
    """One external concept mapping as authored on a model artefact."""

    concept: str = Field(description="The concept as authored: a compact or full IRI")
    expanded_iri: str | None = Field(
        default=None, description="The concept as an absolute IRI (compact form expanded)"
    )
    relation: str = Field(
        description=(
            "SKOS mapping relation, artifact first: exact, close, broader (the external "
            "concept is the broader one), narrower (the external concept is the narrower "
            "one), related"
        )
    )
    justification: str | None = None
    source: str | None = None
    ontology_version: str | None = None
    confidence: float | None = None
    comment: str | None = None


class SemanticObjectRefResponse(BaseModel):
    """A model artefact by kind and name."""

    type: str = Field(description="model, dataObject, dimension, measure or metric")
    name: str


class ConceptMappingItem(ConceptMappingDetail):
    """A mapping together with the artefact it sits on."""

    object: SemanticObjectRefResponse


class ConceptMappingListResponse(BaseModel):
    """Response for GET /concept-mappings."""

    mappings: list[ConceptMappingItem] = Field(default_factory=list)
    total: int = 0
    concept: str | None = Field(
        default=None,
        description="When filtered by concept: the absolute IRI the filter expanded to",
    )


class ConceptNamespaceUsage(BaseModel):
    """How much of a model links into one external namespace."""

    prefix: str | None = Field(
        default=None, description="Declared or built-in prefix covering the namespace, if any"
    )
    namespace: str
    mapping_count: int
    object_count: int


class ConceptNamespacesResponse(BaseModel):
    """Response for GET /concept-mappings/namespaces."""

    prefixes: dict[str, str] = Field(
        default_factory=dict, description="The model's declared ontology.prefixes"
    )
    namespaces: list[ConceptNamespaceUsage] = Field(default_factory=list)


class UnmappedObjectsResponse(BaseModel):
    """Response for GET /concept-mappings/unmapped."""

    objects: list[SemanticObjectRefResponse] = Field(default_factory=list)
    total: int = 0
    types: list[str] = Field(
        default_factory=list, description="The artefact kinds the report covers"
    )


class RuleSummary(BaseModel):
    """A business rule as listed: what it is, what it reads, whether it compiles."""

    name: str
    type: str = Field(description="classification, validation, constraint or eligibility")
    level: str = Field(description="row (dimensions only, WHERE) or aggregate (HAVING at grain)")
    findings: str = Field(
        description="What an evaluation returns: matches (members) or violations (invariant)"
    )
    severity: str | None = None
    grain: list[str] = Field(default_factory=list)
    description: str | None = None
    owner: str | None = None
    dimensions: list[str] = Field(
        default_factory=list, description="Dimensions the rule's query selects"
    )
    measures: list[str] = Field(
        default_factory=list, description="Measures and metrics the rule reads"
    )
    depends_on: list[str] = Field(
        default_factory=list, description="Rules the condition references"
    )
    executable: bool = Field(description="Whether the rule's query compiles for the dialect")
    error: str | None = Field(default=None, description="Why it does not compile, if it does not")


class RuleStatistics(BaseModel):
    """Counts over a model's rules."""

    total: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)
    by_level: dict[str, int] = Field(default_factory=dict)
    by_severity: dict[str, int] = Field(default_factory=dict)
    executable: int = 0
    not_executable: int = 0


class RuleListResponse(BaseModel):
    """Response for GET /rules."""

    dialect: str
    rules: list[RuleSummary] = Field(default_factory=list)
    statistics: RuleStatistics = Field(default_factory=RuleStatistics)


class RuleDetail(RuleSummary):
    """One rule with its authored condition and the query it compiles to."""

    condition: dict[str, Any] = Field(description="The condition tree as authored (OBML shape)")
    synonyms: list[str] = Field(default_factory=list)
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)
    query: dict[str, Any] = Field(description="The QueryObject whose rows are the findings")


class RuleCompileRequest(BaseModel):
    """Request body for POST /rules/{name}/compile and /rules/compile."""

    dialect: str | None = Field(
        default=None, description="Target dialect; defaults like query/sql (model, then DB_VENDOR)"
    )


class RuleCompileResponse(BaseModel):
    """Response for POST /rules/{name}/compile."""

    name: str
    level: str
    findings: str
    dialect: str
    sql: str
    query: dict[str, Any]
    warnings: list[StructuredWarning] = Field(default_factory=list)


class RuleCompileStatus(BaseModel):
    """One rule's outcome in an all-rules compile."""

    name: str
    status: str = Field(description="compiled or failed")
    level: str
    findings: str
    sql: str | None = None
    error: str | None = None


class RuleCompileAllResponse(BaseModel):
    """Response for POST /rules/compile: every rule, nothing hidden."""

    dialect: str
    results: list[RuleCompileStatus] = Field(default_factory=list)
    compiled: int = 0
    failed: int = 0


class RuleEvaluateRequest(BaseModel):
    """Request body for POST /rules/{name}/evaluate."""

    dialect: str | None = None
    limit: int | None = Field(
        default=None, ge=1, le=10_000, description="Max findings to return (default: API limit)"
    )
    format_values: bool = Field(
        default=False, description="Render numeric cells with their display format"
    )


class RuleEvaluateResponse(BaseModel):
    """Response for POST /rules/{name}/evaluate: the rule's findings."""

    name: str
    type: str
    level: str
    findings: str
    severity: str | None = None
    dialect: str
    sql: str
    columns: list[ColumnMetadata] = Field(default_factory=list)
    rows: list[list[object]] = Field(default_factory=list)
    row_count: int = 0
    limit: int | None = None
    execution_time_ms: float = 0.0
    cached: bool = False
    warnings: list[StructuredWarning] = Field(default_factory=list)


class RuleReportRequest(BaseModel):
    """Request body for POST /rules/evaluate: which rules, how, and what to include."""

    dialect: str | None = None
    types: list[str] | None = Field(default=None, description="Only these rule types")
    severities: list[str] | None = Field(default=None, description="Only these severities")
    executable_only: bool = Field(
        default=False, description="Skip rules whose query does not compile instead of failing them"
    )
    max_rules: int | None = Field(default=None, ge=1, description="Stop after this many rules")
    limit: int = Field(default=20, ge=1, le=1_000, description="Sample findings per rule")
    dry_run: bool = Field(default=False, description="Compile only; report status without running")
    stop_on_first_failure: bool = False
    include_sql: bool = False
    include_rows: bool = True
    format_values: bool = False


class RuleReportItem(BaseModel):
    """One rule's outcome in an all-rules evaluation."""

    name: str
    type: str
    level: str
    findings: str
    severity: str | None = None
    status: str = Field(description="executed, compiled (dry run), skipped, or failed")
    finding_count: int | None = Field(
        default=None, description="Findings returned (capped by limit); null unless executed"
    )
    columns: list[str] = Field(default_factory=list)
    rows: list[list[object]] = Field(default_factory=list)
    sql: str | None = None
    error: str | None = None
    cached: bool = False
    elapsed_ms: float = 0.0


class RuleReportSummary(BaseModel):
    total: int = 0
    executed: int = 0
    compiled: int = 0
    skipped: int = 0
    failed: int = 0
    with_findings: int = 0


class RuleReportResponse(BaseModel):
    """Response for POST /rules/evaluate: every selected rule, nothing hidden."""

    model_id: str
    dialect: str
    generated_at: str
    filters: dict[str, Any] = Field(default_factory=dict)
    summary: RuleReportSummary = Field(default_factory=RuleReportSummary)
    results: list[RuleReportItem] = Field(default_factory=list)
    elapsed_ms: float = 0.0


class ColumnDetail(BaseModel):
    """Detail of a data object column."""

    name: str
    code: str
    abstract_type: str
    num_class: str | None = None
    grain: str | None = None
    description: str | None = None
    comment: str | None = None
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)


class DataObjectDetail(BaseModel):
    """Detail of a data object."""

    name: str
    code: str
    database: str
    schema_name: str = Field(alias="schema")
    columns: list[ColumnDetail] = Field(default_factory=list)
    join_targets: list[str] = Field(default_factory=list)
    description: str | None = None
    comment: str | None = None
    owner: str | None = None
    data_source: str | None = Field(
        default=None, description="Data source the object's table is read from (dataSource)"
    )
    synonyms: list[str] = Field(default_factory=list)
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class DimensionDetail(BaseModel):
    """Detail of a dimension."""

    name: str
    data_object: str
    column: str
    result_type: str
    time_grain: str | None = None
    via: str | None = None
    path_name: str | None = None
    description: str | None = None
    format: str | None = None
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    value_search: bool = Field(
        True, description="Whether POST /values may list this dimension's values."
    )
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)


class MeasureDetail(BaseModel):
    """Detail of a measure."""

    model_config = {"populate_by_name": True}

    name: str
    result_type: str
    aggregation: str
    expression: str | None = None
    columns: list[dict[str, str]] = Field(default_factory=list)
    distinct: bool = False
    total: bool = False
    default_value: str | int | float | bool | None = Field(
        default=None,
        alias="defaultValue",
        description=(
            "Value reported when the aggregate has nothing to add up. Unset "
            "means the SQL-standard NULL."
        ),
    )
    description: str | None = None
    format: str | None = None
    data_type: str | None = Field(default=None, alias="dataType")
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)


class MetricDetail(BaseModel):
    """Detail of a metric."""

    name: str
    type: str = "derived"
    expression: str | None = None
    measure: str | None = None
    time_dimension: str | None = Field(None, alias="timeDimension")
    component_measures: list[str] = Field(default_factory=list)
    description: str | None = None
    format: str | None = None
    data_type: str | None = Field(default=None, alias="dataType")
    owner: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class ModelFilterDetail(BaseModel):
    """Detail of a static model filter."""

    data_object: str
    column: str
    operator: str
    value: str | int | float | bool | None = None
    values: list[str | int | float | bool] = Field(default_factory=list)
    enforce: str = Field(
        "relevant",
        description="'relevant' (skipped with a warning where unreachable) or 'always' (refuses)",
    )


class PerspectiveDetail(BaseModel):
    """A perspective of a model: the subset an agent or BI tool working in it sees."""

    name: str = Field(description="Its name, also its table in OBSQL, pgwire and Flight SQL")
    description: str | None = None
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)


class SchemaResponse(BaseModel):
    """Response for GET /schema — full model structure."""

    model_id: str
    version: float = 1.0
    description: str | None = None
    owner: str | None = None
    data_objects: list[DataObjectDetail] = Field(default_factory=list)
    dimensions: list[DimensionDetail] = Field(default_factory=list)
    measures: list[MeasureDetail] = Field(default_factory=list)
    metrics: list[MetricDetail] = Field(default_factory=list)
    filters: list[ModelFilterDetail] = Field(default_factory=list)
    extends: list[str] = Field(default_factory=list)
    inherits: str | None = None
    ontology_prefixes: dict[str, str] = Field(default_factory=dict)
    external_concept_mappings: list[ConceptMappingDetail] = Field(default_factory=list)
    perspective: str | None = Field(
        default=None,
        description=(
            "The perspective this schema shows, if any: only its dimensions, measures "
            "and metrics are listed, and no data objects"
        ),
    )
    perspectives: list[PerspectiveDetail] = Field(
        default_factory=list, description="Every perspective the model declares"
    )


class ExplainLineageItem(BaseModel):
    """A single item in the lineage chain."""

    type: str
    name: str
    detail: str | None = None


class ExplainResponse(BaseModel):
    """Response for GET /explain/{name} — lineage & composition."""

    name: str
    type: str
    lineage: list[ExplainLineageItem] = Field(default_factory=list)


class LineageNodeItem(BaseModel):
    """One artefact in a lineage graph."""

    id: str = Field(description="Stable id: '<kind>:<name>' ('column:<data object>.<column>')")
    kind: str = Field(
        description="data_object, column, dimension, measure, metric, rule, union "
        "(the UNION ALL of a multi-fact query's legs) or query",
    )
    name: str
    detail: str | None = Field(
        default=None,
        description="Table reference, column's data object, aggregation, metric or rule type",
    )
    data_source: str | None = Field(
        default=None,
        description="For a data object, the data source its table is read from, as the "
        "model names it (dataSource, else settings.defaultDataSource)",
    )


class LineageEdgeItem(BaseModel):
    """``source`` feeds ``target``."""

    source: str
    target: str
    label: str | None = Field(
        default=None,
        description="How the source is used when it is not plain use: filter, grain, "
        "condition, rule, time, partition, where, having, order, via, anchor, rows, "
        "expression, 'join on <columns>' between data objects, or 'leg <fact>' into "
        "a union",
    )
    path_name: str | None = Field(
        default=None,
        description="The pathName of the secondary join a 'join on' edge follows",
    )


class LineageResponse(BaseModel):
    """Lineage of one artefact or query, down to the tables it reads."""

    root: str = Field(description="Id of the node the lineage is for")
    nodes: list[LineageNodeItem] = Field(default_factory=list)
    edges: list[LineageEdgeItem] = Field(default_factory=list)
    mermaid: str = Field(description="The graph as a Mermaid flowchart, sources on the left")


class SearchRequest(BaseModel):
    """Request body for POST /find."""

    query: str = Field(description="Search term")
    types: list[str] = Field(
        default_factory=lambda: ["dimension", "measure", "metric", "data_object"],
        description="Object types to search (dimension, measure, metric, data_object)",
    )


class SearchResultItem(BaseModel):
    """A single search result."""

    type: str
    name: str
    match_field: str
    score: float = 1.0


class FuzzyMatch(BaseModel):
    """A near-miss fuzzy match (no exact/synonym hit)."""

    name: str
    kind: str
    score: float
    reason: str


class SearchResponse(BaseModel):
    """Response for POST /find.

    When the query produced zero exact and synonym matches, ``fuzzy_matches``
    surfaces near-miss suggestions ordered by score. See
    ``design/PLAN_agent_api_improvements.md`` §4.
    """

    query: str = ""
    results: list[SearchResultItem] = Field(default_factory=list)
    exact_matches: list[SearchResultItem] = Field(
        default_factory=list,
        description="Subset of results matched on name (kept for clarity).",
    )
    synonym_matches: list[SearchResultItem] = Field(
        default_factory=list,
        description="Subset of results matched on a synonym.",
    )
    fuzzy_matches: list[FuzzyMatch] = Field(
        default_factory=list,
        description=(
            "Near-miss candidates returned only when no exact or synonym "
            "match was found. Ordered by score descending."
        ),
    )


class JoinEdge(BaseModel):
    """A single edge in the join graph."""

    from_object: str
    to_object: str
    cardinality: str
    columns_from: list[str] = Field(default_factory=list)
    columns_to: list[str] = Field(default_factory=list)
    secondary: bool = False
    path_name: str | None = None
    required: bool = Field(
        False,
        description=(
            "Whether an unmatched row survives this join. False compiles to "
            "LEFT JOIN, true to INNER JOIN."
        ),
    )


class JoinGraphResponse(BaseModel):
    """Response for GET /join-graph — adjacency list."""

    nodes: list[str] = Field(default_factory=list)
    edges: list[JoinEdge] = Field(default_factory=list)


class ComposablesResponse(BaseModel):
    """Response for the /composables endpoint (Artefacts Composability Resolution).

    ``dimensions`` / ``measures`` / ``metrics`` are directly composable with the
    anchor (they share a fanout-safe common root). ``cflMeasures`` / ``cflMetrics``
    are composable only via the Composite Fact Layer (independent fact, UNION ALL).
    """

    anchor_objects: list[str] = Field(default_factory=list, alias="anchorObjects")
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    cfl_measures: list[str] = Field(default_factory=list, alias="cflMeasures")
    cfl_metrics: list[str] = Field(default_factory=list, alias="cflMetrics")

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# OBSL graph / SPARQL schemas
# ---------------------------------------------------------------------------


class SPARQLRequest(BaseModel):
    """Request body for POST /sparql."""

    query: str = Field(description="SPARQL query (SELECT or ASK only)", max_length=100_000)


class SPARQLResponse(BaseModel):
    """Response body for POST /sparql."""

    type: str = Field(description="Query type: select or ask")
    variables: list[str] = Field(default_factory=list, description="Binding variable names")
    results: list[dict[str, str | None]] = Field(
        default_factory=list, description="Rows of variable bindings"
    )
    boolean: bool | None = Field(default=None, description="ASK query result")
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Non-fatal findings, e.g. a variable ordered by or projected but never bound "
            "(valid SPARQL, almost always a typo)"
        ),
    )


# ---------------------------------------------------------------------------
# One-shot batch schemas (PLAN_oneshot_batch.md)
# ---------------------------------------------------------------------------


class OneshotBatchQueryItem(BaseModel):
    """A single query in a one-shot batch."""

    id: str | None = Field(
        default=None,
        description=(
            "Optional caller-provided ID. Must be unique within the batch when supplied. "
            "When omitted, the server assigns 'q0', 'q1', ... based on submission order."
        ),
    )
    query: QueryObject
    execute: bool | None = Field(
        default=None,
        description="Per-query override for compile-only vs. execute (default inherits batch).",
    )
    dialect: str | None = Field(
        default=None,
        description="Per-query dialect override (default inherits batch).",
    )


class OneshotBatchRequest(BaseModel):
    """Request body for POST /v1/oneshot/batch."""

    session_id: str | None = Field(
        default=None,
        description="Existing session to use. If omitted, a new session is created.",
    )
    model_yaml: str | None = Field(
        default=None,
        description=(
            "OBML YAML. Mutually exclusive with `model_id`. One of them must be provided."
        ),
        max_length=5_000_000,
    )
    model_id: str | None = Field(
        default=None,
        description=(
            "ID of an already-loaded model in the given session. "
            "Mutually exclusive with `model_yaml`."
        ),
    )
    inherits: str | None = Field(
        default=None,
        description=(
            "With `model_yaml`: ID of a model in the given session that `model_yaml` builds "
            "on, as in POST /v1/sessions/{session_id}/models."
        ),
    )
    inherits_curated: str | None = Field(
        default=None,
        description=(
            "Name of a curated model (MODEL_FILES, GET /v1/models) the model builds on, "
            "in place of `inherits`. Only with CURATED_EXTENSIONS_ENABLED; the model may "
            "then only add measures and metrics, under names the curated model does not have."
        ),
    )
    queries: list[OneshotBatchQueryItem] = Field(
        description="List of queries to run. Min 1, server caps maximum.",
        min_length=1,
    )
    dialect: str | None = Field(
        default=None,
        description="Default dialect for all queries in the batch.",
    )
    execute: bool = Field(
        default=False,
        description="Default execute flag for all queries.",
    )
    max_parallelism: int | None = Field(
        default=None,
        description="Max concurrent query executions. Server caps this.",
        ge=1,
    )
    fail_fast: bool = Field(
        default=False,
        description="If true, cancel remaining queries on first failure.",
    )
    persist_model: bool = Field(
        default=False,
        description=(
            "If true, a model loaded via `model_yaml` is kept in the session after the call. "
            "Ignored when `model_id` is supplied."
        ),
    )
    dedup: bool = Field(
        default=True,
        description=(
            "When true, identical OBML content already loaded in the resolved session reuses "
            "the existing model_id. When false, always loads fresh. Ignored when `model_id` "
            "is supplied."
        ),
    )

    @model_validator(mode="after")
    def _validate_request(self) -> OneshotBatchRequest:
        # Exactly one of model_yaml / model_id must be provided.
        has_yaml = bool(self.model_yaml)
        has_id = bool(self.model_id)
        if has_yaml and has_id:
            raise ValueError("Provide either model_yaml or model_id, not both")
        if not has_yaml and not has_id:
            raise ValueError("Provide either model_yaml or model_id")
        if (self.inherits or self.inherits_curated) and not has_yaml:
            raise ValueError("inherits and inherits_curated go with model_yaml")
        if self.inherits and self.inherits_curated:
            raise ValueError("Provide either inherits or inherits_curated, not both")
        # Auto-assign an id (q0, q1, ...) for any query that omits one. Then
        # check uniqueness across the resulting set so a caller-supplied
        # "q3" can't collide silently with an auto-assigned "q3".
        for idx, q in enumerate(self.queries):
            if q.id is None:
                q.id = f"q{idx}"
        seen: set[str] = set()
        for q in self.queries:
            assert q.id is not None  # filled in above
            if q.id in seen:
                raise ValueError(f"Duplicate query id: '{q.id}'")
            seen.add(q.id)
        return self


class OneshotBatchQueryError(BaseModel):
    """Error envelope for a single failed query in a batch.

    The top-level fields describe the first error; ``errors`` lists every one
    when compilation reported several.
    """

    code: str
    message: str
    path: str | None = None
    hint: str | None = None
    context: dict[str, Any] | None = None
    suggestions: list[str] = Field(default_factory=list)
    errors: list[ErrorDetail] = Field(default_factory=list)


class OneshotBatchQueryResult(BaseModel):
    """Result of a single query in a one-shot batch."""

    id: str
    status: str = Field(description="One of: 'ok', 'error', 'cancelled'")
    sql: str | None = None
    dialect: str | None = None
    sql_valid: bool | None = None
    explain: ExplainPlanResponse | None = None
    columns: list[ColumnMetadata] | None = None
    rows: list[list[object]] | None = None
    row_count: int | None = None
    execution_time_ms: float | None = None
    executed: bool | None = Field(
        default=None,
        description="Whether this query executed (vs compile-only). Only set when status='ok'.",
    )
    warnings: list[StructuredWarning] = Field(default_factory=list)
    error: OneshotBatchQueryError | None = None
    physical_tables: list[str] = Field(default_factory=list)
    cached: bool = False
    cached_at: str | None = None
    ttl_seconds: int | None = None
    ttl_source: str | None = None
    ttl_limiting_table: str | None = None
    federation: FederationResponse | None = Field(
        default=None,
        description="For a query across data sources, its legs and the step combining them",
    )


class OneshotBatchResponse(BaseModel):
    """Response body for POST /v1/oneshot/batch."""

    session_id: str
    model_id: str
    model_persisted: bool
    model_load: str = Field(
        default="fresh",
        description=(
            "How the model was acquired: 'fresh' (parsed and loaded), 'reused' (dedup hit), "
            "or 'referenced' (existing model_id supplied by caller)."
        ),
    )
    results: list[OneshotBatchQueryResult] = Field(default_factory=list)
    batch_warnings: list[StructuredWarning] = Field(default_factory=list)


class ValueSearchRequest(BaseModel):
    """Request body for POST /values: the values a dimension holds."""

    dimension: str = Field(description="The dimension whose values are listed or searched")
    search: str | None = Field(
        default=None,
        description=(
            "Term to look for (case-insensitive). Ranked exact, prefix, contains, then "
            "fuzzy (misspellings) where the dimension has few enough values. Omitted, "
            "the values are listed in order; a date or number dimension returns its "
            "range instead."
        ),
    )
    where: list[QueryFilterItem] = Field(
        default_factory=list, description="Query filters that narrow the values"
    )
    limit: int = Field(
        default=20, description="Values to return (server cap VALUE_SEARCH_MAX_LIMIT)"
    )
    dialect: str | None = Field(
        default=None,
        description=(
            "SQL dialect. Resolution: explicit value -> model.settings.defaultDialect -> "
            "DB_VENDOR env -> 'postgres'."
        ),
    )


class ValueMatchItem(BaseModel):
    """A value and why it was returned."""

    value: Any
    match: str = Field(description="exact, prefix, contains, fuzzy, or listed (no search)")
    score: float | None = Field(default=None, description="Similarity of a fuzzy match")


class ValueSearchResponse(BaseModel):
    """Response for POST /values."""

    dimension: str
    values: list[ValueMatchItem] = Field(default_factory=list)
    truncated: bool = Field(default=False, description="More values match than were returned")
    minimum: Any = Field(default=None, description="Smallest value of a date or number dimension")
    maximum: Any = Field(default=None, description="Largest value of a date or number dimension")
    sql: list[str] = Field(default_factory=list, description="The SQL of each query run")
    warnings: list[str] = Field(default_factory=list)


# --- BI tokens (/v1/auth/tokens) -----------------------------------------------


class BiTokenCreateRequest(BaseModel):
    """Request body for POST /v1/auth/tokens."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(
        min_length=1, max_length=100, description="What the token is for, e.g. 'Tableau, laptop'"
    )
    scopes: list[str] | None = Field(
        default=None,
        description="OBSL scopes for the token, a subset of yours. Default: obsl:read",
    )
    days: int | None = Field(
        default=None,
        ge=1,
        description="Lifetime in days. Default TOKEN_DEFAULT_DAYS, at most TOKEN_MAX_DAYS",
    )
    consent: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "A finished warehouse sign-in (POST /v1/auth/tokens/consents) the token takes "
            "along, for data sources that log in as the user"
        ),
    )


class BiTokenInfo(BaseModel):
    """A BI token as listed: never its secret."""

    id: str = Field(description="The token's id, the part after obsl_tok_")
    label: str
    owner: str = Field(description="The owner's subject (sub)")
    scopes: list[str]
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None = None
    warehouse_sign_in: bool = Field(
        default=False,
        description="Holds a warehouse sign-in, for data sources that log in as the user",
    )


class BiTokenCreated(BiTokenInfo):
    """A new BI token, the only time its value is shown."""

    token: str = Field(description="The token. Shown once: OrionBelt keeps only a hash of it")


class BiTokenList(BaseModel):
    """Response of GET /v1/auth/tokens."""

    tokens: list[BiTokenInfo]


class BiTokenConsentStarted(BaseModel):
    """Response of POST /v1/auth/tokens/consents: open ``authorize_url`` in a popup."""

    consent: str = Field(description="The sign-in's id, for its status and the new token")
    authorize_url: str = Field(description="Where the user signs in at the identity provider")
    expires_in: int = Field(description="Seconds the sign-in may take, until the token exists")


class BiTokenConsentStatus(BaseModel):
    """Response of GET /v1/auth/tokens/consents/{consent}."""

    consent: str
    status: Literal["pending", "finished", "failed"]
    message: str = Field(default="", description="Why the sign-in failed")


class AuthKeyStatus(BaseModel):
    """An API key, by its id: never the key."""

    id: str = Field(description="Eight hex characters of a SHA-256 of the key")
    last_used_since_start: datetime | None = Field(
        default=None, description="Last authenticated a caller, since this process started"
    )


class AuthSigningKeys(BaseModel):
    """The identity provider's signing keys OrionBelt verifies tokens with."""

    source: str = Field(description="The JWKS URL, or OIDC_JWKS_FILE")
    count: int
    loaded_at: datetime | None = None


class AuthOidcStatus(BaseModel):
    """What AUTH_MODE=oidc verifies tokens against, and where it talks to the IdP."""

    issuer: str
    audience: str
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    revocation_endpoint: str | None = None
    signing_keys: AuthSigningKeys
    scope_claims: list[str]
    scope_map: dict[str, list[str]]
    client_id: str | None = Field(
        default=None, description="OrionBelt's own client at the IdP (OIDC_CLIENT_ID)"
    )


class AuthBiTokensStatus(BaseModel):
    """The BI token store."""

    enabled: bool
    store: str | None = None
    active: int = Field(default=0, description="Neither revoked nor expired")
    with_warehouse_sign_in: int = 0
    default_days: int | None = None
    max_days: int | None = None


class AuthWarehouseSignIn(BaseModel):
    """Whether a new BI token gets a warehouse sign-in, and what it still needs."""

    ready: bool
    missing: list[str]


class AuthUserLoginSource(BaseModel):
    """A data source that logs in as the user."""

    name: str
    login: str = Field(description="How it gets the user's warehouse token")


class AuthSurfaceStatus(BaseModel):
    """A network surface besides REST."""

    enabled: bool
    tls: bool
    login: str | None = Field(default=None, description="How a client logs in")


class AuthSurfaces(BaseModel):
    """Flight SQL, the Postgres wire protocol, and the sign-in pages."""

    flight: AuthSurfaceStatus
    pgwire: AuthSurfaceStatus
    tokens_page: bool = Field(description="The /tokens page is served")
    swagger_sign_in: bool = Field(description="/docs signs in with the IdP")


class AuthStatus(BaseModel):
    """Response of GET /v1/auth/status: how authentication is set up. Never a secret."""

    mode: str
    api_key_header: str
    service_keys: list[AuthKeyStatus]
    oidc: AuthOidcStatus | None = None
    bi_tokens: AuthBiTokensStatus
    warehouse_sign_in: AuthWarehouseSignIn
    user_login_sources: list[AuthUserLoginSource]
    surfaces: AuthSurfaces


class BiTokensRevoked(BaseModel):
    """Response of DELETE /v1/auth/tokens?owner=..."""

    revoked: int
