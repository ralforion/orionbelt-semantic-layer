# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Shared settings loaded from environment / .env file."""

from __future__ import annotations

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration for OrionBelt REST API server.

    Values are read from environment variables and from a ``.env`` file
    in the working directory.  See ``.env.template`` for all options.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Shared
    log_level: str = "INFO"
    # Log format:
    #   "console"  — pretty-printed for local dev (default)
    #   "json"     — structured JSON for log aggregators (ELK, Datadog, etc.)
    #   "cloudrun" — JSON + disables uvicorn access logs (Cloud Run provides its own)
    log_format: str = "console"

    # REST API
    api_server_host: str = "localhost"
    api_server_port: int = 8000
    port: int | None = None  # Cloud Run injects PORT; takes precedence over api_server_port

    # Authentication. Single AUTH_MODE selector drives every direct surface
    # (REST, Flight, pgwire). Off by default to preserve the public-demo /
    # local-dev behaviour. See docs/guide/authentication.md.
    #   "none"    - no auth (default)
    #   "api_key" - validate API_KEYS against the shared key store
    #   "oidc"    - every surface verifies the IdP's access tokens (JWT): REST and
    #               Flight as a bearer token, pgwire as the password over TLS;
    #               BI tokens and API_KEYS (service keys) stay valid too.
    auth_mode: str = "none"
    api_keys: str = ""  # comma-separated; required when auth_mode=api_key (>=32 chars each)
    api_key_header: str = "X-API-Key"  # REST header name; Bearer is always accepted as fallback
    # OIDC (auth_mode=oidc). The issuer must match the tokens' ``iss`` exactly;
    # its keys come from {issuer}/.well-known/openid-configuration unless
    # OIDC_JWKS_URI or OIDC_JWKS_FILE (air-gapped: no fetch at all) is set.
    oidc_issuer: str = ""
    oidc_audience: str = ""  # must be in the tokens' ``aud``
    oidc_jwks_uri: str = ""
    oidc_jwks_file: str = ""
    oidc_jwks_cache_ttl: int = 86400  # seconds before the keys are fetched again
    oidc_jwks_min_refetch_seconds: int = 60  # an unknown key id refetches at most this often
    # Claims that carry the caller's scopes or roles, merged; dot paths reach
    # into objects (Keycloak: realm_access.roles).
    oidc_scope_claims: str = "scope,scp,roles"
    # Optional IdP name -> OBSL scope pairs, e.g. "analysts=obsl:read,admins=obsl:admin".
    oidc_scope_map: str = ""
    oidc_clock_skew_seconds: int = 60  # leeway on exp / nbf / iat
    # Swagger UI sign-in (/docs "Authorize"): a public client at the IdP that
    # allows the authorization-code flow with PKCE and the redirect URI
    # <API URL>/docs/oauth2-redirect. Unset: /docs takes a pasted token or key.
    oidc_swagger_client_id: str = ""
    oidc_swagger_scopes: str = "openid"  # space-separated, asked for at sign-in
    # Where users sign in and codes are exchanged. Unset: from the discovery
    # document (needed when OIDC_JWKS_URI / OIDC_JWKS_FILE skip discovery).
    oidc_authorization_endpoint: str = ""
    oidc_token_endpoint: str = ""
    # Who did what: "off" (default), "log" (one event per authenticated action
    # through the logger orionbelt.audit, JSON with LOG_FORMAT=json/cloudrun),
    # "file" (JSON lines appended to AUDIT_LOG_PATH), or "custom" (each event
    # handed to the object AUDIT_SINK=<module>:<factory> makes).
    audit_log: str = "off"
    audit_log_path: str = ""
    audit_sink: str = ""
    # Where OBSL revokes a BI token's refresh token at the IdP (RFC 7009).
    # Unset: from the discovery document; Entra ID has none.
    oidc_revocation_endpoint: str = ""
    # OBSL's own confidential client at the IdP: asks it for a warehouse token
    # on a signed-in user's behalf where the IdP issues that token (Snowflake
    # with DB_<NAME>_AUTH=user). The secret, or a file holding it.
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_client_secret_file: str = ""
    # The BI tokens page (/tokens): its own public client at the IdP, separate
    # from Swagger's, with the redirect URI <API URL>/tokens; and the scopes
    # its sign-in asks for. Unset: no page.
    oidc_tokens_client_id: str = ""
    oidc_tokens_scopes: str = "openid"
    # BI tokens (AUTH_MODE=oidc): long-lived tokens users create for BI tools.
    # One SQLite file, opened when the first token is created; one OBSL
    # process (a persistent volume where the filesystem is not).
    token_store_path: str = "./tokens/bi_tokens.sqlite"
    token_default_days: int = 90
    token_max_days: int = 365
    # A BI token on a data source that logs in as the user (DB_<NAME>_AUTH=user):
    # when the token is created, OBSL signs the user in once as its own client
    # (OIDC_CLIENT_ID), asking for offline_access, and keeps the identity
    # provider's refresh token with the token, encrypted with TOKEN_STORE_KEY:
    # base64 32-byte keys, comma-separated, the first encrypts and each one
    # decrypts (rotation); or a file holding them. Unset: such sources refuse
    # BI tokens.
    token_store_key: SecretStr = SecretStr("")
    token_store_key_file: str = ""
    # That sign-in's scopes (empty: OIDC_TOKENS_SCOPES and offline_access) and
    # where the identity provider sends it back (empty: <API URL>/tokens/consent).
    oidc_consent_scopes: str = ""
    oidc_consent_redirect_uri: str = ""
    # Removed settings, read only so the server can refuse to start when one
    # is still set to turn auth on: ignoring it would start without auth.
    # See refuse_removed_auth_settings() in api/app.py.
    auth_enabled: bool = False  # was an alias for AUTH_MODE=api_key

    # Public-doc surfaces. Default True preserves current public-demo behaviour.
    # Set EXPOSE_API_DOCS=false on non-demo deployments to disable Swagger UI,
    # ReDoc, and the OpenAPI schema endpoint. EXPOSE_OPENAPI_SCHEMA can be
    # toggled independently to keep /openapi.json live (e.g. for client codegen)
    # while hiding the human-facing /docs and /redoc pages.
    expose_api_docs: bool = True
    expose_openapi_schema: bool = True

    @property
    def effective_port(self) -> int:
        """Return the port to listen on (Cloud Run PORT takes precedence)."""
        return self.port if self.port is not None else self.api_server_port

    # Sessions
    session_ttl_seconds: int = 1800  # 30 min inactivity
    session_max_age_seconds: int = 86400  # 24 h absolute max lifetime
    session_cleanup_interval: int = 60  # seconds between cleanup sweeps
    max_sessions: int = 500  # global concurrent session cap (429 when full)
    max_models_per_session: int = 10  # max models a single session may hold
    disable_session_list: bool = False  # hide GET /sessions endpoint
    session_rate_limit: int = 10  # max POST /sessions per IP per minute
    trusted_proxy_count: int = 0  # number of trusted reverse proxies in front of the app

    # Admin-curated model pre-loading. When MODEL_FILES is set, REST POST
    # /models returns 403 (the catalog is admin-managed) and the models are
    # loaded into named protected sessions at startup.
    #
    # MODEL_FILES (comma-separated paths):
    #     Each OBML YAML loads into its own internal session, addressable
    #     by the OBML `name:` field (fallback: filename stem, normalized to
    #     a valid identifier). BI tools select via the Flight `database`
    #     catalog or pgwire `database=` URL parameter. A single path is
    #     fine — it just means one named protected session.
    #     See design/PLAN_flight_natural_sql.md §3.x multi-model.
    model_dir: str | None = None  # base directory (set by Docker)
    model_files: str | None = None  # comma-separated paths
    # With MODEL_FILES: let a session load a fragment that adds measures and
    # metrics on top of a curated model (service/curated_extensions.py).
    curated_extensions_enabled: bool = False

    # Query execution
    query_execute: bool = False  # enable POST /v1/query/execute
    query_default_limit: int = 1000  # max rows when query has no LIMIT
    db_pool_size: int = 5  # connection pool size per dialect
    # Connections of one data source in use at once (0: no limit), and how long
    # a query waits in line for one before DATA_SOURCE_BUSY (503). Read by
    # ob_flight.db_router per source (DB_<NAME>_ overrides).
    db_max_connections: int = 10
    db_acquire_timeout_seconds: float = 30.0

    # Queries across data sources (service/federated_executor.py). Bounds per
    # process: queries running at once (the rest wait in order, then 503),
    # legs fetched at once, rows and memory per leg, and each DuckDB combine
    # step's size.
    federation_max_concurrent: int = 4
    federation_queue_timeout_seconds: float = 30.0
    federation_leg_threads: int = 16
    federation_max_leg_rows: int = 5_000_000
    federation_max_leg_mb: int = 512
    federation_combine_threads: int = 2
    federation_combine_memory_limit: str = "512MB"
    # Spilling large legs to disk: into this directory, else the system's
    # temp directory unless that is in memory (a tmpfs, Cloud Run's
    # filesystem), where spilling saves nothing; "off" turns it off. A leg
    # past the threshold streams to a file; per query and process-wide caps
    # on what is spilled.
    federation_spill_dir: str | None = None
    federation_spill_threshold_mb: int = 64
    federation_spill_max_mb: int = 4096
    federation_spill_budget_mb: int = 16384

    # Default locale for /v1/query/execute?format_values=true (and TSV output).
    # Used when the request omits the ``locale`` query param. BCP-47 tag
    # (e.g. "de", "en-US"). Empty → en-style separators ("," / ".").
    default_locale: str = ""

    # Prometheus metrics (service/metrics.py): off unless enabled, and on a port
    # of their own rather than the API's, so they stay off a public API.
    metrics_enabled: bool = False
    metrics_host: str = "0.0.0.0"  # noqa: S104 — server bind address
    metrics_port: int = 9090

    # Gap log (service/gap_log.py): one record per refused query, for the
    # model's author. ``names`` keeps error codes and names, ``full`` also the
    # error's message and the query's filters (which can hold customer data),
    # ``off`` nothing.
    gap_log: str = "names"
    gap_log_size: int = 10000  # records kept in memory, across all models

    # Arrow Flight SQL server (requires ob-flight-extension)
    flight_enabled: bool = False  # start gRPC Flight server on FLIGHT_PORT (implies query_execute)
    flight_port: int = 8815
    flight_auth_mode: str = "none"  # removed (was "token"); see auth_enabled above
    flight_api_token: str | None = None  # removed; see auth_enabled above
    # TLS for the Flight listener. Paths, not PEM content: a private key in the
    # environment is readable by ``docker inspect`` and by a crash dump.
    # Both or neither - a cert without a key is a configuration error rather
    # than a quiet fall back to plaintext, which would leave a deployment
    # believing it has TLS.
    flight_tls_cert: str | None = None
    flight_tls_key: str | None = None
    # Mutual TLS: the CA that client certificates are validated against.
    # Setting it requires client certs.
    flight_tls_client_ca: str | None = None
    db_vendor: str = "duckdb"  # default vendor driver for Flight query execution

    # Flight Semantic QL governance. See design/PLAN_flight_natural_sql.md.
    # Semantic QL / OBSQL (SELECT dim, measure FROM <model>) is always enabled.
    # Raw SQL pass-through and write operations are **not** configurable —
    # OBSL is a semantic layer, not a JDBC proxy. There are no env flags
    # that allow arbitrary SQL through to the warehouse.

    # Postgres wire surface. Today: trust auth only, simple-query protocol.
    # Auth modes "password" / "scram-sha-256" land in Phase 2 alongside the
    # shared auth subsystem (see design/PLAN_authentication.md §3.3).
    pgwire_enabled: bool = False
    pgwire_host: str = "0.0.0.0"  # noqa: S104 — server bind address
    pgwire_port: int = 5432
    pgwire_auth_mode: str = "trust"  # "trust" (Step 1) | "password" | "scram-sha-256" (Step 6)
    # TLS for the pgwire listener, same shape as the Flight settings and read
    # by the same loader. Postgres negotiates with an SSLRequest rather than
    # starting encrypted, so with these set the server answers ``S`` and
    # upgrades the socket; without them it answers ``N`` as before.
    # TLS for the REST listener, same shape and same loader as the two wire
    # surfaces. Unlike those, REST is usually behind something that terminates
    # TLS already (Cloud Run, an ingress, nginx) - these are for when it is not:
    # a LAN or on-premise deployment with no proxy, or a requirement that the
    # internal hop be encrypted too rather than only the edge.
    api_tls_cert: str | None = None
    api_tls_key: str | None = None
    api_tls_client_ca: str | None = None
    pgwire_tls_cert: str | None = None
    pgwire_tls_key: str | None = None
    pgwire_tls_client_ca: str | None = None
    pgwire_max_connections: int = 64
    pgwire_query_timeout_seconds: int = 60
    # Hard deadline for the pre-auth handshake (startup + password/SCRAM
    # exchange). Bounds how long an unauthenticated client can hold a
    # connection slot, preventing slot-exhaustion DoS.
    pgwire_auth_timeout_seconds: int = 10

    # One-shot batch endpoint (POST /v1/oneshot/batch). See PLAN_oneshot_batch.md.
    oneshot_batch_max_queries: int = 50
    oneshot_batch_max_parallelism: int = 8
    oneshot_batch_default_timeout_ms: int = 30000  # per-query
    oneshot_batch_batch_timeout_ms: int = 120000  # whole batch

    # Dimension-value search (POST /v1/values). See design/PLAN_dimension_value_search.md.
    value_search_enabled: bool = True
    value_search_max_limit: int = 200  # values per request
    value_search_fuzzy_domain_max: int = 10000  # largest domain ranked by fuzzy match
    value_search_timeout_ms: int = 30000  # whole search

    # Freshness-driven result cache. See design/PLAN_freshness_driven_cache.md.
    cache_backend: str = "noop"  # "noop" or "file"
    cache_dir: str = "./cache"
    cache_max_ttl_seconds: int = 86400
    cache_min_ttl_seconds: int = 5
    cache_max_value_bytes: int = 10 * 1024 * 1024  # 10 MB
    cache_max_disk_bytes: int = 5 * 1024 * 1024 * 1024  # 5 GB
    cache_sweep_interval_seconds: int = 86400
    cache_unknown_freshness_policy: str = "no_cache"  # or "default_ttl"
    cache_unknown_freshness_default_ttl: int = 300

    # In-memory compilation cache (service/compilation_cache.py): compiled SQL
    # and diagnostics per (model, dialect, query). About 3.7 KB per entry on
    # the TPC-DS example, so 2048 entries is ~7.5 MB. 0 disables it.
    compile_cache_max_entries: int = 2048
    compile_cache_max_bytes: int = 64 * 1024 * 1024  # 64 MB
    compile_cache_max_entry_bytes: int = 1024 * 1024  # 1 MB
    heartbeat_auth_token: str | None = None  # endpoint disabled (404) when unset
