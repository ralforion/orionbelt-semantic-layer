# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""File-backed cache: DuckDB metadata + Arrow IPC result files.

See ``design/PLAN_freshness_driven_cache.md`` §7, §12, §13 and
``design/PLAN_arrow_cache.md`` §3. Layout:

    {CACHE_DIR}/
      meta.duckdb                       — control plane (entries, deps, heartbeats)
      results/{prefix}/{ds}/{key}.arrow  — payloads ({ds} = datasource)

Payloads are gzip'd Arrow IPC streams (``orionbelt.cache.result_codec``); the
backend treats them as opaque bytes. The ``.arrow`` extension marks them as
OBSL-internal — do not read them as Parquet. The metadata DB is opened once and
protected by a lock; DuckDB is not async-safe. The threads using the cache (the
API's event loop, Flight's handlers) share that connection, so each statement
runs with its result read, and each transaction with its ``ROLLBACK``, under the
lock. ``stats()`` reads on a cursor of its own, under a lock of its own.
Filesystem writes happen via temp+rename for atomicity.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb

from orionbelt.cache.key import USER_SEP
from orionbelt.cache.protocol import Cache, CachedResult, CacheStats

logger = logging.getLogger(__name__)


def _read_bytes(path: str) -> bytes:
    """Read a payload file's bytes (offloaded to a worker thread by ``get``)."""
    with open(path, "rb") as f:
        return f.read()


_SCHEMA_DDL = [
    """
    CREATE TABLE IF NOT EXISTS cache_entries (
        cache_key      VARCHAR PRIMARY KEY,
        datasource     VARCHAR NOT NULL,
        model_id       VARCHAR NOT NULL,
        query_hash     VARCHAR NOT NULL,
        dialect        VARCHAR NOT NULL,
        file_path      VARCHAR NOT NULL,
        row_count      BIGINT,
        columns_json   VARCHAR,
        size_bytes     BIGINT,
        created_at     TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at     TIMESTAMP WITH TIME ZONE NOT NULL,
        last_hit_at    TIMESTAMP WITH TIME ZONE,
        hit_count      BIGINT DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cache_entry_tables (
        cache_key VARCHAR,
        table_ref VARCHAR,
        PRIMARY KEY (cache_key, table_ref)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS table_heartbeats (
        table_ref      VARCHAR PRIMARY KEY,
        last_heartbeat TIMESTAMP WITH TIME ZONE NOT NULL,
        received_at    TIMESTAMP WITH TIME ZONE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cache_counters (
        name  VARCHAR PRIMARY KEY,
        value BIGINT  NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_datasource ON cache_entries(datasource)",
    "CREATE INDEX IF NOT EXISTS idx_expires    ON cache_entries(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_last_hit   ON cache_entries(last_hit_at)",
    "CREATE INDEX IF NOT EXISTS idx_table_ref  ON cache_entry_tables(table_ref)",
]


class FileCache(Cache):
    """DuckDB metadata + Arrow IPC payload cache backend."""

    backend_name = "file"

    def __init__(
        self,
        *,
        cache_dir: str,
        max_value_bytes: int,
        max_disk_bytes: int,
        max_ttl_seconds: int,
        sweep_interval_seconds: int,
    ) -> None:
        self._cache_dir = os.path.abspath(cache_dir)
        self._results_dir = os.path.join(self._cache_dir, "results")
        self._meta_path = os.path.join(self._cache_dir, "meta.duckdb")
        self._max_value_bytes = max_value_bytes
        self._max_disk_bytes = max_disk_bytes
        self._max_ttl_seconds = max_ttl_seconds
        self._sweep_interval_seconds = sweep_interval_seconds
        self._lock = threading.Lock()
        self._sweep_task: asyncio.Task[None] | None = None
        self._next_sweep_at: float | None = None
        # Hit/miss counts accumulate in memory and flush to DuckDB lazily (on
        # sweep / shutdown). This keeps the read-hot ``get`` path off a
        # per-hit DuckDB UPDATE under the global lock — the counter write was a
        # synchronous OLTP point-write on an OLAP engine on every cache hit.
        # ``_totals`` holds each counter's total, flushed and pending, which
        # ``stats`` reports without touching DuckDB.
        self._counter_lock = threading.Lock()
        self._pending_counters: dict[str, int] = {}
        self._totals: dict[str, int] = {}

        os.makedirs(self._results_dir, exist_ok=True)
        self._meta = duckdb.connect(self._meta_path)
        self._migrate_schema()
        for ddl in _SCHEMA_DDL:
            self._meta.execute(ddl)
        self._meta.execute(
            "INSERT INTO cache_counters VALUES ('hits', 0), ('misses', 0), "
            "('heartbeat_invalidations', 0) ON CONFLICT DO NOTHING"
        )
        for name, value in self._meta.execute("SELECT name, value FROM cache_counters").fetchall():
            self._totals[str(name)] = int(value)
        # ``stats`` reads on a connection of its own, under a lock of its own,
        # so it can run on any thread (the metrics read it from their scrape
        # thread) without waiting for ``_lock`` or touching ``_meta``, which
        # refuses a second thread's call while it is busy.
        self._stats_lock = threading.Lock()
        self._stats_cursor: duckdb.DuckDBPyConnection | None = self._meta.cursor()

    # -- internals ----------------------------------------------------------

    def _migrate_schema(self) -> None:
        """Bring a pre-existing meta DB up to the current schema.

        v3 (2026-06): the cache scope changed from per-session to
        per-datasource (see ``orionbelt.cache.key``). Rename the legacy
        ``session_id`` column on caches created before the change so the new
        DDL and queries find it. Stored rows survive, but their keys are
        recomputed under the bumped ``KEY_VERSION`` and simply miss + age out.
        """
        try:
            cols = {
                row[0]
                for row in self._meta.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'cache_entries'"
                ).fetchall()
            }
        except Exception:
            return
        if "session_id" in cols and "datasource" not in cols:
            with contextlib.suppress(Exception):
                self._meta.execute(
                    "ALTER TABLE cache_entries RENAME COLUMN session_id TO datasource"
                )
            with contextlib.suppress(Exception):
                self._meta.execute("DROP INDEX IF EXISTS idx_session")
        # v4 (2026-07): the cached blob holds only row data; the result column
        # schema now rides in this column so a hit rebuilds without decoding.
        if "columns_json" not in cols:
            with contextlib.suppress(Exception):
                self._meta.execute("ALTER TABLE cache_entries ADD COLUMN columns_json VARCHAR")

    # The metadata connection is shared by every thread using the cache.
    # DuckDB refuses a call on a connection while another thread's call on it
    # runs, and a result left unread when the lock is let go is the next
    # statement's to replace: so a statement's rows are read, and a
    # transaction ends, before the lock is let go.

    def _exec(self, sql: str, params: list[object] | tuple[object, ...] | None = None) -> None:
        """Run a statement whose result is not read."""
        with self._lock:
            self._meta.execute(sql, params or [])

    def _fetchone(
        self, sql: str, params: list[object] | tuple[object, ...] | None = None
    ) -> tuple[Any, ...] | None:
        """The first row of a query, read under the lock."""
        with self._lock:
            return self._meta.execute(sql, params or []).fetchone()

    def _fetchall(
        self, sql: str, params: list[object] | tuple[object, ...] | None = None
    ) -> list[Any]:
        """The rows of a query, read under the lock."""
        with self._lock:
            return self._meta.execute(sql, params or []).fetchall()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """``BEGIN`` ... ``COMMIT`` under the lock; on a failure ``ROLLBACK``, still under it."""
        with self._lock:
            self._meta.execute("BEGIN")
            try:
                yield self._meta
                self._meta.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    self._meta.execute("ROLLBACK")
                raise

    def _bump(self, name: str, by: int = 1) -> None:
        try:
            self._exec("UPDATE cache_counters SET value = value + ? WHERE name = ?", [by, name])
        except Exception:
            logger.debug("cache counter bump failed", exc_info=True)

    def _count(self, name: str, by: int = 1) -> None:
        """Count in memory: into the total, and pending for :meth:`_flush_counters`."""
        with self._counter_lock:
            self._pending_counters[name] = self._pending_counters.get(name, 0) + by
            self._totals[name] = self._totals.get(name, 0) + by

    def _flush_counters(self) -> None:
        """Drain the in-memory counters into the DuckDB ``cache_counters`` table."""
        with self._counter_lock:
            pending = {k: v for k, v in self._pending_counters.items() if v}
            self._pending_counters.clear()
        for name, by in pending.items():
            self._bump(name, by)

    def _file_path(self, datasource: str, key: str) -> str:
        safe = (datasource or "_").replace(os.sep, "_")
        prefix = safe[:2]
        directory = os.path.join(self._results_dir, prefix, safe)
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, f"{key}.arrow")

    def _unlink(self, path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("cache unlink failed for %s: %s", path, exc)

    # -- Cache Protocol -----------------------------------------------------

    async def get(self, key: str) -> CachedResult | None:
        # The metadata lookups are short and serialized by ``self._lock``, so
        # they stay on the caller's thread. Only the potentially-large payload
        # file read is offloaded, and the per-hit counter is an in-memory
        # increment (no DuckDB write): the two things that blocked the loop on
        # a hit.
        try:
            row = self._fetchone(
                "SELECT file_path, expires_at, created_at, row_count, columns_json "
                "FROM cache_entries WHERE cache_key = ?",
                [key],
            )
        except Exception as exc:
            logger.warning("cache.get metadata error: %s", exc)
            return None

        if row is None:
            self._count("misses")
            return None

        file_path, expires_at, created_at, row_count, columns_json = row
        now = datetime.now(UTC)
        if expires_at is None or expires_at <= now:
            await self._evict(key, file_path)
            self._count("misses")
            return None

        try:
            payload = await asyncio.to_thread(_read_bytes, file_path)
        except FileNotFoundError:
            await self._evict(key, file_path)
            self._count("misses")
            return None
        except Exception as exc:
            logger.warning("cache.get file error for %s: %s", key, exc)
            self._count("misses")
            return None

        try:
            tables_rows = self._fetchall(
                "SELECT table_ref FROM cache_entry_tables WHERE cache_key = ?", [key]
            )
            physical_tables = [r[0] for r in tables_rows]
        except Exception:
            physical_tables = []

        columns = None
        if columns_json:
            with contextlib.suppress(Exception):
                columns = json.loads(columns_json)

        self._count("hits")
        return CachedResult(
            payload=payload,
            cached_at=created_at if isinstance(created_at, datetime) else now,
            ttl_remaining_seconds=max(0, int((expires_at - now).total_seconds())),
            physical_tables=physical_tables,
            row_count=int(row_count) if row_count is not None else 0,
            columns=columns,
            expires_at=expires_at,
        )

    async def set(
        self,
        key: str,
        payload: bytes,
        *,
        ttl_seconds: int,
        physical_tables: list[str],
        datasource: str,
        model_id: str,
        query_hash: str,
        dialect: str,
        row_count: int,
        columns_json: str | None = None,
        expires_by: datetime | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            return
        if len(payload) > self._max_value_bytes:
            return

        file_path = self._file_path(datasource, key)
        tmp_path = file_path + ".tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(payload)
            os.replace(tmp_path, file_path)
        except Exception as exc:
            logger.warning("cache.set file error for %s: %s", key, exc)
            with contextlib.suppress(Exception):
                os.unlink(tmp_path)
            return

        now = datetime.now(UTC)
        ttl = min(ttl_seconds, self._max_ttl_seconds)
        expires_at = now + timedelta(seconds=ttl)
        if expires_by is not None:
            if expires_by <= now:
                self._unlink(file_path)
                return
            expires_at = min(expires_at, expires_by)
        size_bytes = len(payload)

        try:
            with self._transaction() as meta:
                meta.execute(
                    """
                    INSERT OR REPLACE INTO cache_entries
                        (cache_key, datasource, model_id, query_hash, dialect,
                         file_path, row_count, columns_json, size_bytes, created_at,
                         expires_at, last_hit_at, hit_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                    """,
                    [
                        key,
                        datasource,
                        model_id,
                        query_hash,
                        dialect,
                        file_path,
                        row_count,
                        columns_json,
                        size_bytes,
                        now,
                        expires_at,
                    ],
                )
                meta.execute("DELETE FROM cache_entry_tables WHERE cache_key = ?", [key])
                deduped = sorted(set(physical_tables))
                for table_ref in deduped:
                    meta.execute(
                        "INSERT INTO cache_entry_tables (cache_key, table_ref) VALUES (?, ?)",
                        [key, table_ref],
                    )
        except Exception as exc:
            logger.warning("cache.set metadata error for %s: %s", key, exc)
            self._unlink(file_path)

    async def delete(self, key: str) -> None:
        try:
            row = self._fetchone("SELECT file_path FROM cache_entries WHERE cache_key = ?", [key])
        except Exception:
            return
        if row is None:
            return
        await self._evict(key, row[0])

    async def clear(self) -> int:
        try:
            with self._transaction() as meta:
                rows = meta.execute("DELETE FROM cache_entries RETURNING file_path").fetchall()
                meta.execute("DELETE FROM cache_entry_tables")
        except Exception as exc:
            logger.warning("cache.clear error: %s", exc)
            return 0
        for (file_path,) in rows:
            self._unlink(file_path)
        return len(rows)

    async def delete_datasource(self, datasource: str) -> int:
        # The data source's own entries, and those of each of its users when it
        # logs in as the user (``<datasource>`` + USER_SEP + a user hash).
        try:
            with self._transaction() as meta:
                rows = meta.execute(
                    "DELETE FROM cache_entries WHERE datasource = ? OR starts_with(datasource, ?) "
                    "RETURNING cache_key, file_path",
                    [datasource, datasource + USER_SEP],
                ).fetchall()
                keys = [r[0] for r in rows]
                if keys:
                    placeholders = ",".join("?" * len(keys))
                    meta.execute(
                        f"DELETE FROM cache_entry_tables WHERE cache_key IN ({placeholders})",
                        keys,
                    )
        except Exception as exc:
            logger.warning("cache.delete_datasource error: %s", exc)
            return 0
        for _, file_path in rows:
            self._unlink(file_path)
        return len(rows)

    async def invalidate_table(self, table_ref: str) -> int:
        try:
            with self._transaction() as meta:
                rows = meta.execute(
                    """
                    DELETE FROM cache_entries
                    WHERE cache_key IN (
                        SELECT cache_key FROM cache_entry_tables WHERE table_ref = ?
                    )
                    RETURNING cache_key, file_path
                    """,
                    [table_ref],
                ).fetchall()
                keys = [r[0] for r in rows]
                if keys:
                    placeholders = ",".join("?" * len(keys))
                    meta.execute(
                        f"DELETE FROM cache_entry_tables WHERE cache_key IN ({placeholders})",
                        keys,
                    )
        except Exception as exc:
            logger.warning("cache.invalidate_table error: %s", exc)
            return 0
        for _, file_path in rows:
            self._unlink(file_path)
        if rows:
            self._count("heartbeat_invalidations", len(rows))
        return len(rows)

    async def stats(self) -> CacheStats:
        # Safe on any thread: the counters come from memory and the entries
        # from the statistics cursor, so this never waits for ``_lock``.
        with self._counter_lock:
            counter_map = dict(self._totals)
        count, total, oldest, tracked_count = self._read_entry_stats()

        hits = int(counter_map.get("hits", 0))
        misses = int(counter_map.get("misses", 0))
        total_lookups = hits + misses
        hit_rate = round(hits / total_lookups, 3) if total_lookups else 0.0

        # Use the canonical "Z" suffix for UTC instead of Python's default
        # "+00:00", matching the format used elsewhere in the API
        # (e.g. /v1/settings.timezone.now). datetime.isoformat() doesn't
        # accept a Z suffix flag, so we substitute after the fact.
        def _utc_iso(dt: datetime) -> str:
            return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")

        next_sweep = None
        if self._next_sweep_at is not None:
            next_sweep = _utc_iso(datetime.fromtimestamp(self._next_sweep_at, tz=UTC))

        return CacheStats(
            backend=self.backend_name,
            entry_count=count,
            total_size_bytes=total,
            max_size_bytes=self._max_disk_bytes,
            hit_count_total=hits,
            miss_count_total=misses,
            hit_rate=hit_rate,
            oldest_entry=(_utc_iso(oldest) if isinstance(oldest, datetime) else None),
            next_sweep_at=next_sweep,
            tracked_physical_tables=tracked_count,
            heartbeat_invalidations_total=int(counter_map.get("heartbeat_invalidations", 0)),
        )

    def _read_entry_stats(self) -> tuple[int, int, datetime | None, int]:
        """Entries, their bytes, the oldest's creation and the tables tracked.

        Read on the statistics cursor: zeros when it fails or the cache is shut down.
        """
        count, total, oldest, tracked_count = 0, 0, None, 0
        with self._stats_lock:
            cursor = self._stats_cursor
            if cursor is None:
                return count, total, oldest, tracked_count
            try:
                row = cursor.execute(
                    "SELECT count(*), coalesce(sum(size_bytes), 0), min(created_at) "
                    "FROM cache_entries"
                ).fetchone()
                if row:
                    count, total, oldest = int(row[0]), int(row[1]), row[2]
            except Exception:
                logger.debug("cache entry statistics unavailable", exc_info=True)
            try:
                tracked = cursor.execute(
                    "SELECT count(DISTINCT table_ref) FROM cache_entry_tables"
                ).fetchone()
                tracked_count = int(tracked[0]) if tracked else 0
            except Exception:
                logger.debug("cache table statistics unavailable", exc_info=True)
        return count, total, oldest, tracked_count

    async def record_hit(self, key: str) -> None:
        now = datetime.now(UTC)
        try:
            self._exec(
                "UPDATE cache_entries SET last_hit_at = ?, hit_count = hit_count + 1 "
                "WHERE cache_key = ?",
                [now, key],
            )
        except Exception:
            return

    async def warmup(self) -> None:
        """Drive the full hit fetch path once so the first real hit isn't cold.

        A plain ``get`` miss short-circuits at ``row is None`` before the
        off-loop blob read and the ``cache_entry_tables`` lookup, so it warms
        only the first metadata SELECT. Instead run a reserved-key
        ``set`` -> read-back -> ``_evict`` round-trip, exercising the INSERT,
        both hit-path SELECTs and the off-loop ``_read_bytes`` a real hit uses.
        It bypasses the public hit/miss counters and evicts the entry before
        returning, so ``stats()`` is untouched. Best-effort and idempotent.
        """
        key = "__obsl_warmup__"
        file_path: str | None = None
        try:
            await self.set(
                key,
                b"warmup",
                ttl_seconds=60,
                physical_tables=["__obsl_warmup__"],
                datasource="__obsl_warmup__",
                model_id="__obsl_warmup__",
                query_hash="__obsl_warmup__",
                dialect="__obsl_warmup__",
                row_count=0,
            )
            # Re-run the exact reads ``get`` does on a hit, minus the counters.
            row = self._fetchone("SELECT file_path FROM cache_entries WHERE cache_key = ?", [key])
            if row is not None:
                file_path = row[0]
                await asyncio.to_thread(_read_bytes, file_path)
                self._fetchall(
                    "SELECT table_ref FROM cache_entry_tables WHERE cache_key = ?", [key]
                )
        except Exception:
            logger.debug("cache warmup failed", exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                await self._evict(key, file_path)

    async def record_heartbeat(self, table_ref: str, observed_at: datetime) -> None:
        """Record a heartbeat for a physical table (idempotent on regression)."""
        now = datetime.now(UTC)
        try:
            row = self._fetchone(
                "SELECT last_heartbeat FROM table_heartbeats WHERE table_ref = ?",
                [table_ref],
            )
            if row is not None and isinstance(row[0], datetime) and row[0] >= observed_at:
                return  # idempotency: ignore older or equal observations
            self._exec(
                """
                INSERT INTO table_heartbeats (table_ref, last_heartbeat, received_at)
                VALUES (?, ?, ?)
                ON CONFLICT (table_ref) DO UPDATE SET
                    last_heartbeat = EXCLUDED.last_heartbeat,
                    received_at    = EXCLUDED.received_at
                """,
                [table_ref, observed_at, now],
            )
        except Exception:
            logger.debug("record_heartbeat failed", exc_info=True)

    def heartbeats_snapshot(self) -> dict[str, datetime]:
        """Return ``{table_ref: last_heartbeat}`` for TTL derivation."""
        try:
            rows = self._fetchall("SELECT table_ref, last_heartbeat FROM table_heartbeats")
        except Exception:
            return {}
        out: dict[str, datetime] = {}
        for ref, ts in rows:
            if isinstance(ts, datetime):
                out[str(ref)] = ts
        return out

    async def shutdown(self) -> None:
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            with contextlib.suppress(BaseException):
                await self._sweep_task
            self._sweep_task = None
        with contextlib.suppress(Exception):
            self._flush_counters()
        # The statistics cursor first: ``_meta`` refuses to close while it is busy.
        with contextlib.suppress(Exception), self._stats_lock:
            cursor, self._stats_cursor = self._stats_cursor, None
            if cursor is not None:
                cursor.close()
        with contextlib.suppress(Exception), self._lock:
            self._meta.close()

    # -- maintenance --------------------------------------------------------

    async def _evict(self, key: str, file_path: str | None) -> None:
        try:
            with self._transaction() as meta:
                meta.execute("DELETE FROM cache_entries WHERE cache_key = ?", [key])
                meta.execute("DELETE FROM cache_entry_tables WHERE cache_key = ?", [key])
        except Exception:
            return
        if file_path:
            self._unlink(file_path)

    async def sweep_once(self) -> tuple[int, int]:
        """Run a single sweep pass. Returns ``(ttl_evicted, capacity_evicted)``."""
        self._flush_counters()
        ttl_evicted = await self._sweep_ttl()
        capacity_evicted = await self._sweep_capacity()
        return ttl_evicted, capacity_evicted

    async def _sweep_ttl(self) -> int:
        now = datetime.now(UTC)
        try:
            with self._transaction() as meta:
                rows = meta.execute(
                    "DELETE FROM cache_entries WHERE expires_at <= ? "
                    "RETURNING cache_key, file_path",
                    [now],
                ).fetchall()
                keys = [r[0] for r in rows]
                if keys:
                    placeholders = ",".join("?" * len(keys))
                    meta.execute(
                        f"DELETE FROM cache_entry_tables WHERE cache_key IN ({placeholders})",
                        keys,
                    )
        except Exception as exc:
            logger.warning("cache sweep TTL error: %s", exc)
            return 0
        for _, file_path in rows:
            self._unlink(file_path)
        return len(rows)

    async def _sweep_capacity(self) -> int:
        try:
            row = self._fetchone("SELECT coalesce(sum(size_bytes), 0) FROM cache_entries")
            total = int(row[0]) if row else 0
        except Exception:
            return 0
        if total <= self._max_disk_bytes:
            return 0
        evicted = 0
        while total > self._max_disk_bytes:
            try:
                with self._transaction() as meta:
                    rows = meta.execute(
                        """
                        DELETE FROM cache_entries WHERE cache_key IN (
                            SELECT cache_key FROM cache_entries
                            ORDER BY last_hit_at NULLS FIRST, created_at ASC
                            LIMIT 100
                        )
                        RETURNING cache_key, file_path, size_bytes
                        """
                    ).fetchall()
                    keys = [r[0] for r in rows]
                    if keys:
                        placeholders = ",".join("?" * len(keys))
                        meta.execute(
                            f"DELETE FROM cache_entry_tables WHERE cache_key IN ({placeholders})",
                            keys,
                        )
            except Exception as exc:
                logger.warning("cache sweep capacity error: %s", exc)
                return evicted
            if not rows:
                break
            for _, file_path, _size in rows:
                self._unlink(file_path)
            evicted += len(rows)
            total -= sum(int(r[2] or 0) for r in rows)
        return evicted

    def start_sweep_task(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Spawn the periodic sweep on a running event loop. Idempotent."""
        if self._sweep_task is not None and not self._sweep_task.done():
            return
        loop = loop or asyncio.get_event_loop()
        self._sweep_task = loop.create_task(self._sweep_loop())

    async def _sweep_loop(self) -> None:
        try:
            while True:
                self._next_sweep_at = time.time() + self._sweep_interval_seconds
                await asyncio.sleep(self._sweep_interval_seconds)
                with contextlib.suppress(Exception):
                    await self.sweep_once()
        except asyncio.CancelledError:
            return
