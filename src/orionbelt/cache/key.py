# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Cache key construction.

See ``design/PLAN_freshness_driven_cache.md`` §14. Keys are server-internal —
callers do not see them. The construction is deterministic so the same query
under the same datasource/model/dialect always hashes to the same key.

v2 (2026-05): keys are computed from the **compiled SQL string**, not the
QueryObject. Single key shape covers every input path that converges on
compiled SQL (OBSQL, QueryObject, OBML YAML) and the hash trivially
matches what the warehouse executes. The compiler is deterministic, so
identical inputs still produce identical keys.

v3 (2026-06): keys are scoped to the **data source**, not the session. The
result of a compiled SQL string depends only on which physical connection it
runs against, not on which session issued it. Connections are global per
dialect today (``ob_flight.db_router`` resolves credentials from the
environment by dialect), so every session sharing a dialect shares cache
entries. When per-tenant / SSO connections land the datasource key gains the
principal so tenants stay isolated -- see
``design/PLAN_multi_tenant_connections.md``.

The SQL a caller passes is ``CompilationResult.key_sql``: the compiled SQL
with its AND-ed conditions in a fixed order (``compiler/condition_order.py``),
so filters listed in another order share an entry. ``KEY_VERSION`` did not
move for it: a key written before can only equal one written now for a query
holding the same conditions.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# v4: cache blobs hold only row data (no baked response envelope); entries
# written under v3 recompute-miss and age out.
# v5: a blob holds the driver's Arrow table verbatim - native ``timestamp``,
# ``date`` and ``binary`` - where v4 held whatever the writing surface's rows
# looked like: ISO strings and base64 from REST and pgwire, native types from
# Flight, in the same key. A v4 entry read as v5 would hand a string to a
# column the sidecar calls a datetime, so the version moves and they age out.
# v6: a column declared ``timestamp`` is stored as the wall clock it shows,
# where ClickHouse's zoned ``DateTime64`` was stored as its moment; read now,
# a v5 entry would be shown in the query's zone, its clock moved. A column
# declared a timestamp that an engine returns as a date (MySQL's and
# ClickHouse's day of a ``timestamp_tz``) is stored as its midnight.
KEY_VERSION = 6

# Separator for composite datasource keys; an ASCII unit separator that cannot
# appear in a dialect name or a sanitized principal id.
_DS_SEP = "\x1f"
# Separates a data source's key from its user part, for a source that logs in
# as the caller. Its own separator, so "this data source and all its users"
# is a prefix match that no other source's key can satisfy.
USER_SEP = "\x1e"


def build_datasource_key(dialect: str, principal: str | None = None) -> str:
    """Identity of the physical data source a query executes against.

    The result cache is shared across everything that resolves to the same
    data source. Today connections are global per dialect, so the identity is
    just the dialect. When per-tenant / SSO connections land (see
    ``design/PLAN_multi_tenant_connections.md``) ``principal`` carries the
    tenant / connection identity, so two principals on the same dialect get
    distinct keys and never read each other's cached rows.
    """
    return dialect if principal is None else f"{dialect}{_DS_SEP}{principal}"


def datasource_key_for(source: Any) -> str:
    """The cache scope of an ``ob_flight.datasources.DataSource``.

    The dialect and the source's fingerprint, who connects to what: two names
    for one target with the same credentials share entries, and a source with
    other credentials never reads them. An implicit source (a dialect
    configured without a name) is scoped so too, since #969: before, it kept
    the bare dialect, and another user, password or key on the default
    connection read the cached results of the one before. Its entries written
    before that are missed once. Typed ``Any`` because ob_flight is an
    optional extra.

    A source that logs in as the caller adds the caller (a hash, never the raw
    subject): the warehouse applies each user's grants and row-level
    security, which OBSL cannot see, so users never share an entry. Building
    the key refuses a caller who is not a signed-in user, before any lookup.
    """
    from orionbelt.service.user_login import caller_scope, logs_in_as_user

    key = build_datasource_key(source.dialect, source.fingerprint())
    if logs_in_as_user(source):
        key = f"{key}{USER_SEP}{caller_scope()}"
    return key


def implicit_source(dialect: str) -> Any | None:
    """A snapshot of *dialect*'s own connection, its implicit source: what a
    query on it is both keyed and run with, so the environment changing while
    the cache lookup awaits cannot store one database's rows under another's
    key, as it is for a named source. ``None`` where ob_flight, which opens
    that connection, is absent."""
    try:
        from ob_flight.datasources import implicit_datasource
    except ImportError:
        return None
    return implicit_datasource(dialect).snapshot()


def keyed_identity(source: Any) -> str | None:
    """The fingerprint a cache key for *source* is built from, kept so the
    result can be checked against it before it is stored
    (:func:`identity_held`). ``None`` without a source."""
    return source.fingerprint() if source is not None else None


def identity_held(source: Any, keyed: str | None) -> bool:
    """Whether *source* still has the fingerprint its cache key was built from.

    A key file is read when the query connects, after the key was built. One
    replaced in between may have signed the query in as another account (a
    BigQuery credentials file names its own service account, with its own
    grants), whose rows must not be stored under the first account's scope:
    the result is returned, and not cached. True without a source.
    """
    return source is None or source.fingerprint() == keyed


def implicit_datasource_key(dialect: str) -> str:
    """The cache scope of *dialect*'s own connection: :func:`datasource_key_for`
    its :func:`implicit_source`, else the bare dialect without ob_flight. For a
    query that is not run here; one that is takes the snapshot itself."""
    source = implicit_source(dialect)
    return datasource_key_for(source) if source is not None else build_datasource_key(dialect)


_WHITESPACE_RE = re.compile(r"\s+")

# Match any quoted region — single-quoted string literal, double-quoted
# identifier, or backtick-quoted identifier (MySQL / BigQuery / Databricks).
# Each form supports doubled-quote escaping. Whitespace inside these regions
# is significant and must NOT be collapsed, or two different inputs (e.g.
# ``name = 'A  B'`` vs ``name = 'A B'`` or ``"Order  Id"`` vs ``"Order Id"``)
# would hash identically and serve each other's cached rows.
_QUOTED_RE = re.compile(
    r"'(?:''|[^'])*'"  # 'sql literal' with '' escape
    r"|\"(?:\"\"|[^\"])*\""  # "ansi identifier" with "" escape
    r"|`(?:``|[^`])*`"  # `mysql/bq/databricks identifier`
)


def _normalize_sql(sql: str) -> str:
    """Collapse insignificant SQL formatting variations.

    The compiler is deterministic, but pretty-printing or trailing
    semicolons could vary across paths (REST `format_sql` vs Flight raw
    SQL). Strip trailing whitespace/semicolon and collapse internal
    whitespace runs so equivalent SQL hashes identically — but preserve
    whitespace inside quoted regions verbatim, since it's significant to
    the engine and to the resulting cache key.
    """
    cleaned = sql.strip().rstrip(";").strip()
    parts: list[str] = []
    last = 0
    for m in _QUOTED_RE.finditer(cleaned):
        parts.append(_WHITESPACE_RE.sub(" ", cleaned[last : m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(_WHITESPACE_RE.sub(" ", cleaned[last:]))
    return "".join(parts)


def build_cache_key(
    *,
    datasource: str,
    model_id: str,
    dialect: str,
    sql: str | None = None,
    query: Any = None,
) -> str:
    """Compute the deterministic 32-char cache key for a query.

    Scope is the ``datasource`` (see :func:`build_datasource_key`), not the
    session: any session resolving to the same data source, model, dialect and
    compiled SQL shares the entry.

    Pass ``sql`` (compiled SQL string) — that's the canonical input as
    of v2. The legacy ``query`` kwarg is accepted for back-compat with
    callers mid-migration; it gets JSON-canonicalized as a fallback.
    """
    if sql is None and query is None:
        raise ValueError("build_cache_key requires either sql or query")
    body: Any
    if sql is not None:
        body = _normalize_sql(sql)
    else:
        body = json.dumps(query, sort_keys=True, separators=(",", ":"), default=str)

    canonical = json.dumps(
        {
            "v": KEY_VERSION,
            "datasource": datasource,
            "model_id": model_id,
            "dialect": dialect,
            "sql": body,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def query_hash(sql: str | None = None, query: Any = None) -> str:
    """Short hash of the normalized SQL (for diagnostics / dedup).

    Same arg pattern as :func:`build_cache_key`: prefer ``sql``,
    fall back to ``query`` for legacy callers.
    """
    if sql is not None:
        payload = _normalize_sql(sql).encode("utf-8")
    elif query is not None:
        payload = json.dumps(
            query,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    else:
        raise ValueError("query_hash requires either sql or query")
    return hashlib.sha256(payload).hexdigest()[:16]
