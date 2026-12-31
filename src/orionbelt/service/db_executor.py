# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Database query execution service.

Bridges the CompilationPipeline output to actual database execution
via ob-flight-extension's db_router. Used by POST /v1/query/execute.

Memory strategy: keeps result data in Arrow columnar format as long as
possible.  JSON-serializable rows are materialised lazily on first access
to ``ExecutionResult.rows``, avoiding an intermediate copy.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import re
import time
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orionbelt.models.semantic import query_zone, requested_zone
from orionbelt.service.user_login import DataSourceSignInError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    # ob_flight is an optional extra: imported for the annotation only.
    from ob_flight.datasources import DataSource

logger = logging.getLogger(__name__)


#: Rows per batch when a DuckDB result is streamed into a ``sink``.
STREAM_BATCH_ROWS = 65_536


class ExecutionUnavailableError(Exception):
    """Raised when query execution is not available (missing package or config)."""


class ExecutionError(Exception):
    """Raised when database execution fails."""


def _target(dialect: str, source: DataSource | None) -> DataSource | str:
    """What a statement connects to: the data source given, else the dialect.

    ``ob_flight.db_router`` reads a dialect name as that dialect's implicit
    source, its unprefixed variables, which is how every connection worked
    before named sources. Only a given source uses the data-source API, so a
    published ``ob-flight-extension`` older than it still runs every query
    without one.

    Raises:
        ImportError: ob-flight-extension is not installed.
        ExecutionUnavailableError: ``source`` is of another dialect than the
            SQL was compiled for.
    """
    import ob_flight.db_router  # noqa: F401  (ImportError: the extension is missing)

    if source is None:
        return dialect
    if source.dialect != dialect:
        raise ExecutionUnavailableError(
            f"Data source '{source.name}' is {source.dialect}, but the query was "
            f"compiled for {dialect}"
        )
    return source


def _tz_key(target: DataSource | str) -> str:
    """Cache key of a session timezone: the dialect, unless a named source is given.

    Two named sources of one dialect can run in different session timezones.
    """
    if isinstance(target, str):
        return target
    return f"{target.dialect}:{target.fingerprint()}" if target.named else target.dialect


class ColumnMeta:
    """Metadata for a single result column.

    ``default_format`` is the executor-suggested display pattern based on
    the column's Arrow / driver type. The API uses it as a fallback when
    the model has no explicit ``format`` for the column — typically raw-
    mode ``select.fields`` projections of physical columns.
    """

    __slots__ = ("name", "type_hint", "default_format", "scale", "precision")

    def __init__(
        self,
        name: str,
        type_hint: str,
        default_format: str | None = None,
        scale: int | None = None,
        precision: int | None = None,
    ) -> None:
        self.name = name
        self.type_hint = type_hint
        self.default_format = default_format
        # Populated for DECIMAL/NUMERIC columns so the pgwire surface can report
        # NUMERIC(precision, scale) instead of FLOAT8 (see issue #116).
        self.scale = scale
        self.precision = precision


class ExecutionResult:
    """Result of a database query execution.

    Holds data in Arrow format when available, deferring conversion to
    JSON-serializable Python rows until ``rows`` is first accessed.
    """

    def __init__(
        self,
        columns: list[ColumnMeta],
        *,
        arrow_table: Any = None,
        raw_rows: list[list[Any]] | None = None,
        row_count: int = 0,
        execution_time_ms: float = 0.0,
        tz: ZoneInfo | None = None,
        arrow_schema: Any = None,
        dates_as_timestamps: bool = False,
    ) -> None:
        self.columns = columns
        #: Whether its engine returns a date as a timestamp (set by
        #: :func:`execute_sql`): a declared date is then read back by its type.
        self.dates_as_timestamps = dates_as_timestamps
        self.row_count = row_count
        self.execution_time_ms = execution_time_ms
        self._arrow_table = arrow_table
        self._rows = raw_rows
        self._tz = tz
        # Captured up front, because ``rows`` drops the table to free memory.
        # Keeping the *schema* costs nothing and lets the response and cache
        # writers preserve declared types without having to read the table
        # before anything touches ``rows`` — an ordering hazard that would
        # otherwise be invisible at the call site.
        # ``arrow_schema`` lets a row-backed result still carry the types its
        # rows came from. That is the PEP 249 path - a driver with no Arrow at
        # all - since a cache hit is table-backed like a fresh result. Without
        # the schema a re-encode infers types from values, so an empty or
        # all-null ``int64`` column comes back ``null``.
        self._arrow_schema = getattr(arrow_table, "schema", None) or arrow_schema

    @property
    def timezone(self) -> str | None:
        """IANA timezone name used to label naive timestamps, or None."""
        return str(self._tz) if self._tz is not None else None

    @property
    def arrow_table(self) -> Any | None:
        """The driver's Arrow table, or ``None`` once :attr:`rows` freed it.

        Read it *before* ``rows``. Callers that store or re-encode the result
        want the table itself rather than its serialised rows: the cache and
        the ``format=arrow`` response both hold the warehouse's own types this
        way, instead of re-inferring them from values that have already been
        through ``_serialize_value``.
        """
        return self._arrow_table

    @property
    def arrow_schema(self) -> Any | None:
        """The driver's Arrow schema, or ``None`` for a PEP 249 result.

        Survives ``rows`` materialisation. Encoders use it so an empty or
        all-null column keeps its declared type instead of decoding as
        ``null`` — otherwise a raw-arrow payload contradicts the column
        metadata in its own envelope.
        """
        return self._arrow_schema

    def reconcile_to_declared(self, declared: dict[str, Any]) -> list[tuple[str, str]]:
        """Cast the held Arrow table to the types the model declares. Idempotent.

        Must run before :attr:`rows`, which materialises and then frees the
        table. Returns one ``(column, reason)`` pair per column left alone, so
        the caller can report what it could not apply.

        A PEP 249 result has no table to cast and is skipped: there is nothing
        to reconcile *to* a declaration without Arrow types to compare, and the
        coarse hint the caller has instead cannot tell a boolean from a string.
        Since #412 that path is the exception rather than the default.
        """
        if self._arrow_table is None or not declared:
            return []
        from orionbelt.service.result_schema import reconcile_to_declared

        table, skipped = reconcile_to_declared(
            self._arrow_table,
            declared,
            self.timezone,
            dates_as_timestamps=self.dates_as_timestamps,
        )
        self._arrow_table = table
        self._arrow_schema = table.schema
        by_name = {c.name: c for c in self.columns}
        for field in table.schema:
            column = by_name.get(field.name)
            if column is not None:
                column.type_hint = _arrow_type_to_hint(field.type)
        return skipped

    @property
    def rows(self) -> list[list[Any]]:
        """JSON-serializable rows — materialised lazily from Arrow table."""
        if self._rows is None:
            if self._arrow_table is not None:
                self._rows = _arrow_to_rows(self._arrow_table, self._tz)
                self._arrow_table = None  # free Arrow memory
            else:
                self._rows = []
        return self._rows


# ---------------------------------------------------------------------------
# Type mapping helpers
# ---------------------------------------------------------------------------


def _map_type_code(type_code: Any) -> str:
    """Map a PEP 249 type code to a simple string type hint."""
    try:
        from ob_driver_core.type_codes import (
            BINARY,
            DATETIME,
            NUMBER,
            STRING,
        )

        if type_code == NUMBER or type_code is NUMBER:
            return "number"
        if type_code == STRING or type_code is STRING:
            return "string"
        if type_code == DATETIME or type_code is DATETIME:
            return "datetime"
        if type_code == BINARY or type_code is BINARY:
            return "binary"
    except ImportError:
        pass
    # psycopg2 / psycopg3 expose ``cursor.description[i].type_code`` as a
    # Postgres OID integer. ``str(1700)`` is ``"1700"`` — never matches
    # the descriptive-name fallback below, so a column would default to
    # "string" and a downstream BI client would receive the value as TEXT
    # instead of a number. Recognise the well-known OIDs first.
    if isinstance(type_code, int):
        hint = _PG_OID_TO_HINT.get(type_code)
        if hint is not None:
            return hint
    # Fallback: inspect string representation of the type object (works for
    # mysql-connector, pyodbc, etc. which expose descriptive names)
    s = str(type_code).upper()
    if any(k in s for k in ("NUMBER", "NUMERIC", "DECIMAL", "INT", "FLOAT", "DOUBLE", "REAL")):
        return "number"
    if any(k in s for k in ("DATE", "TIME", "TIMESTAMP", "INTERVAL")):
        return "datetime"
    if any(k in s for k in ("BINARY", "BLOB", "BYTEA", "BYTES")):
        return "binary"
    return "string"


# Postgres type OIDs (pg_type.oid). Built from the official ``pg_type.h``
# entries the drivers ship with. Only the categories we route to the
# four coarse hints are listed; anything missing falls through to the
# descriptive-name fallback and ultimately to "string".
_PG_OID_TO_HINT: dict[int, str] = {
    # Integers
    20: "number",  # INT8
    21: "number",  # INT2
    23: "number",  # INT4
    26: "number",  # OID
    # Floating / exact numeric
    700: "number",  # FLOAT4
    701: "number",  # FLOAT8
    1700: "number",  # NUMERIC
    790: "number",  # MONEY
    # Booleans — surfaced as "string" historically; keep that.
    16: "string",  # BOOL
    # Text-ish
    18: "string",  # CHAR
    19: "string",  # NAME
    25: "string",  # TEXT
    1042: "string",  # BPCHAR
    1043: "string",  # VARCHAR
    2950: "string",  # UUID
    # Date / time
    1082: "datetime",  # DATE
    1083: "datetime",  # TIME
    1114: "datetime",  # TIMESTAMP
    1184: "datetime",  # TIMESTAMPTZ
    1186: "datetime",  # INTERVAL
    1266: "datetime",  # TIMETZ
    # Binary
    17: "binary",  # BYTEA
}


_DUCKDB_INT_PREFIXES = (
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
)
_DUCKDB_FLOAT_DECIMAL_PREFIXES = ("FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "NUMBER")
_DUCKDB_NUMERIC_PREFIXES = _DUCKDB_INT_PREFIXES + _DUCKDB_FLOAT_DECIMAL_PREFIXES
_DUCKDB_DATETIME_PREFIXES = ("DATE", "TIME", "TIMESTAMP", "INTERVAL")


def _duckdb_type_hint(type_obj: Any) -> str:
    """Map a DuckDB type descriptor to a simple type hint string."""
    s = str(type_obj).upper()
    if s.startswith(_DUCKDB_NUMERIC_PREFIXES):
        return "number"
    if s.startswith(_DUCKDB_DATETIME_PREFIXES):
        return "datetime"
    if s in ("BLOB",):
        return "binary"
    return "string"


def _default_format_for_duckdb_type(type_obj: Any) -> str | None:
    """Companion to ``_default_format_for_arrow_type`` for the DuckDB local
    execution path (PEP 249 fetchall). Same policy: ints stay unformatted,
    floats and decimals default to ``"#,##0.00"``.
    """
    s = str(type_obj).upper()
    if s.startswith(_DUCKDB_INT_PREFIXES):
        return None
    if s.startswith(_DUCKDB_FLOAT_DECIMAL_PREFIXES):
        return "#,##0.00"
    return None


_DECIMAL_TYPE_RE = re.compile(r"\b(?:decimal|numeric)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", re.IGNORECASE)


def parse_decimal_type(type_str: str) -> tuple[int, int] | None:
    """Return ``(precision, scale)`` for a ``DECIMAL(p, s)`` / ``NUMERIC(p, s)``
    type string, or ``None`` if it isn't a fixed-scale decimal.

    Used by the pgwire surface to report NUMERIC(precision, scale) instead of
    FLOAT8 for decimal measures/metrics (issue #116).
    """

    m = _DECIMAL_TYPE_RE.search(type_str or "")
    if m is None:
        return None
    return int(m.group(1)), int(m.group(2))


def coarse_hint_from_type_name(name: str) -> str:
    """Map a SQL / Arrow type *name* string to a coarse hint.

    Single source of truth for the substring classification used by the Arrow
    OpaqueType fallback below and by the pgwire cache's column-type recovery
    (orionbelt.api.query_cache). Datetime / binary are matched *before* number
    so a temporal type whose name contains a numeric substring (e.g.
    ``interval`` contains ``int``) is not misclassified as a number.
    """
    lowered = (name or "").lower()
    # Before every other test: "bool" contains none of the numeric, temporal or
    # binary substrings, but keeping it first makes that independent of what is
    # added to those lists later.
    if "bool" in lowered:
        return "boolean"
    if any(t in lowered for t in ("timestamp", "date", "time", "interval")):
        return "datetime"
    if "bytea" in lowered or "binary" in lowered:
        return "binary"
    if any(
        t in lowered
        for t in ("int", "float", "double", "real", "decimal", "numeric", "money", "number")
    ):
        return "number"
    return "string"


def arrow_type_to_hint(arrow_type: Any) -> str:
    """Map a PyArrow type to a simple type hint string.

    ADBC's PostgreSQL driver wraps types Arrow can't represent natively
    (NUMERIC, MONEY, INTERVAL, …) in ``OpaqueType``. ``pa.types.is_*``
    helpers all return False for OpaqueType, so we'd fall back to
    "string" — which is what caused Tableau measures to surface as TEXT
    on the pgwire surface and SUM to render as 0. Inspect the
    ``type_name`` attribute that OpaqueType carries to recover the
    underlying Postgres type name.
    """
    import pyarrow as pa

    # ``pa.types.is_*`` helpers call ``t.id`` internally — non-DataType
    # objects raise AttributeError. We catch that to keep the function
    # robust to OpaqueType subclasses, mocks, and other types that may
    # not implement the full PyArrow DataType protocol.
    try:
        # Before the numeric branch: Arrow has no "is_numeric" that excludes
        # bool, and a boolean folded into "string" is what made pgwire advertise
        # a declared boolean as TEXT.
        if pa.types.is_boolean(arrow_type):
            return "boolean"
        if (
            pa.types.is_integer(arrow_type)
            or pa.types.is_floating(arrow_type)
            or pa.types.is_decimal(arrow_type)
        ):
            return "number"
        if (
            pa.types.is_timestamp(arrow_type)
            or pa.types.is_date(arrow_type)
            or pa.types.is_time(arrow_type)
            # DuckDB hands an INTERVAL back as month_day_nano_interval, and a
            # duration column as duration[unit]. Neither is a point in time,
            # but "datetime" is the bucket this codebase already puts
            # intervals in: ``_duckdb_type_hint`` classifies INTERVAL that
            # way, and ADBC's Postgres driver reaches the same answer via
            # ``coarse_hint_from_type_name("interval")`` (see
            # ``test_opaque_interval_maps_to_datetime``). Without these two
            # branches the same interval column would be "datetime" on the
            # PEP 249 path and "string" on the Arrow path, so a client would
            # see a different Postgres OID depending only on whether pyarrow
            # happened to be imported.
            or pa.types.is_interval(arrow_type)
            or pa.types.is_duration(arrow_type)
        ):
            return "datetime"
        if pa.types.is_binary(arrow_type) or pa.types.is_large_binary(arrow_type):
            return "binary"
    except (AttributeError, TypeError):
        pass
    type_name = getattr(arrow_type, "type_name", None)
    if isinstance(type_name, str):
        return coarse_hint_from_type_name(type_name)
    return "string"


#: The historical private name. Kept because this module and its tests use it
#: throughout, and renaming every call site would bury the one-line change
#: that matters: the mapping is now shared with the Flight driver, which had
#: its own copy.
_arrow_type_to_hint = arrow_type_to_hint

# ---------------------------------------------------------------------------
# Timezone resolution
# ---------------------------------------------------------------------------

_HOST_TZ: ZoneInfo | None = None


def _get_host_timezone() -> ZoneInfo | None:
    """Resolve and cache the host process timezone; ``None`` for UTC.

    By its IANA name: ``TZ``, else the zone ``/etc/localtime`` links to. The
    clock's abbreviation is the last resort only: it names no zone in summer
    (``CEST``), and in winter a legacy one (``CET``) a database calls
    ``Europe/Berlin``.
    """
    global _HOST_TZ  # noqa: PLW0603
    if _HOST_TZ is not None:
        return _HOST_TZ
    link = os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]
    for tz_name in (os.environ.get("TZ", "").removeprefix(":"), link, _clock_zone_name()):
        zone = zone_named(tz_name)
        if zone is not None:
            if tz_name in UTC_NAMES:
                return None
            _HOST_TZ = zone
            logger.info("Host timezone resolved: %s", tz_name)
            return _HOST_TZ
    return None


def _clock_zone_name() -> str:
    local_tz = datetime.now(UTC).astimezone().tzinfo
    return str(local_tz) if local_tz is not None else ""


#: The names a database or a host gives Coordinated Universal Time.
UTC_NAMES = frozenset(
    {"UTC", "Etc/UTC", "UCT", "Etc/UCT", "Universal", "Etc/Universal", "Zulu", "Etc/Zulu"}
    | {"GMT", "Etc/GMT", "GMT0", "Etc/GMT0", "GMT+0", "Etc/GMT+0", "GMT-0", "Etc/GMT-0"}
    | {"Greenwich", "Etc/Greenwich"}
)


def zone_key(zone: ZoneInfo) -> str:
    """*zone*'s name, ``UTC`` for every name of UTC: two names of one zone compare equal."""
    return "UTC" if zone.key in UTC_NAMES else zone.key


def zone_named(name: str) -> ZoneInfo | None:
    """The time zone *name* names: an IANA name, or a whole-hour UTC offset.

    MySQL names a session's zone as an offset (``+02:00``) where it was set
    as one; IANA's ``Etc/GMT-2`` is that offset, its sign inverted.
    """
    if not name:
        return None
    offset = re.fullmatch(r"([+-])(\d{2}):00", name)
    if offset is not None:
        hours = int(offset[2])
        if hours == 0:
            return ZoneInfo("UTC")
        name = f"Etc/GMT{'-' if offset[1] == '+' else '+'}{hours}"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return None


def model_timezone(settings: Any, request_zone: str | None = None) -> ZoneInfo:
    """The zone a query's results are labeled with, over the session's.

    The zone its SQL returns timestamps in as clock times
    (:func:`~orionbelt.models.semantic.query_zone`): the request's, the
    model's ``queryTimezone``, its ``defaultTimezone``, else UTC, whatever
    zone the warehouse session runs in. *request_zone* is checked as the
    compile checked it (:func:`~orionbelt.models.semantic.requested_zone`).
    """
    return ZoneInfo(query_zone(settings, requested_zone(request_zone)))


# ---------------------------------------------------------------------------
# Database session timezone detection
# ---------------------------------------------------------------------------

_DB_SESSION_TZ: dict[str, ZoneInfo] = {}
_DB_TZ_DETECTED: set[str] = set()
#: Changes whenever a session zone becomes known, or the cache is reset. A
#: federated plan converts between its data sources' zones as known when it
#: was compiled, so a compiled plan is reused only while this is unchanged
#: (``service/compilation_cache.py``).
_tz_epoch = 0

_TZ_QUERIES: dict[str, str | None] = {
    "snowflake": "SELECT CURRENT_TIMEZONE()",
    "postgres": "SELECT current_setting('TIMEZONE')",
    # A session in the server's zone says ``SYSTEM``, and the server's zone is
    # named as its operating system abbreviates it (see _detect_db_timezone).
    "mysql": "SELECT @@session.time_zone, @@system_time_zone",
    "duckdb": "SELECT current_setting('TimeZone')",
    # The server's zone, by its Windows name. That is a zone's name only for
    # UTC, as on Azure SQL and in containers: several others share each name.
    "mssql": "SELECT CURRENT_TIMEZONE_ID()",
    "bigquery": None,
    "clickhouse": "SELECT timezone()",
    "databricks": None,
    "dremio": None,
    # SESSIONTIMEZONE is the client's offset (python-oracledb sets it from the
    # machine OBSL runs on) and DBTIMEZONE only stores TIMESTAMP WITH LOCAL
    # TIME ZONE: neither is the zone a TIMESTAMP or DATE was written in.
    "oracle": None,
}


def _detect_db_timezone(executor: Any, dialect: str, key: str | None = None) -> ZoneInfo | None:
    """Detect and cache the database session timezone.

    Issues a one-time lightweight query per ``key`` (the data source, see
    :func:`_tz_key`; the dialect by default). Subsequent calls return the
    cached result. Returns None if detection fails or is unsupported.

    For Arrow Flight: the detection happens on the same connection before
    fetching results, so Flight-served results get the correct TZ applied.
    """
    key = key or dialect
    if key in _DB_TZ_DETECTED:
        return _DB_SESSION_TZ.get(key)

    _DB_TZ_DETECTED.add(key)

    if dialect == "bigquery":
        tz = ZoneInfo("UTC")
        _remember_timezone(key, tz)
        logger.info("Database session timezone for %s: UTC (fixed)", dialect)
        return tz

    query = _TZ_QUERIES.get(dialect)
    if not query:
        return None

    try:
        result = executor.execute(query)
        fetcher = result if hasattr(result, "fetchone") else executor
        row = fetcher.fetchone()
        if row:
            tz_name = str(row[0]).strip()
            if tz_name == "SYSTEM" and len(row) > 1 and str(row[1]).strip() in UTC_NAMES:
                # MySQL's server zone, by its abbreviation, which is the zone
                # only for UTC: ``EST`` names a fixed offset, New York has two.
                tz_name = "UTC"
            zi = zone_named(tz_name) if tz_name != "SYSTEM" else None
            if zi is not None:
                _remember_timezone(key, zi)
                logger.info("Database session timezone for %s: %s", dialect, tz_name)
                return zi
            logger.debug("Invalid timezone name from %s", dialect)
    except Exception:
        logger.debug("Could not detect session timezone for %s", dialect, exc_info=True)

    return None


def _remember_timezone(key: str, zone: ZoneInfo) -> None:
    global _tz_epoch  # noqa: PLW0603
    _DB_SESSION_TZ[key] = zone
    _tz_epoch += 1


def timezone_epoch() -> int:
    """A number that changes whenever a data source's session zone becomes known."""
    return _tz_epoch


def _reset_db_tz_cache() -> None:
    """Reset the database timezone cache (for testing)."""
    global _tz_epoch  # noqa: PLW0603
    _DB_SESSION_TZ.clear()
    _DB_TZ_DETECTED.clear()
    _tz_epoch += 1


def declared_timezone(target: DataSource | str) -> ZoneInfo | None:
    """The zone a data source's sessions are declared to run in, if one is.

    ``DB_<NAME>_TIMEZONE``, then ``DB_TIMEZONE``, which a dialect's implicit
    source (*target* a dialect name) reads alone. It stands for the zone
    detection would find, where there is none to find (Databricks, Dremio,
    Oracle, a MySQL session in its server's zone or a SQL Server where that is
    not UTC) or the
    naive timestamps a database returns were written in another.

    Raises:
        ExecutionUnavailableError: The variable names no time zone.
    """
    environ: Mapping[str, str]
    if isinstance(target, str):
        environ, variables = os.environ, ["DB_TIMEZONE"]
    else:
        environ = target.environ
        variables = (
            [f"{target.prefix}TIMEZONE", "DB_TIMEZONE"] if target.prefix else ["DB_TIMEZONE"]
        )
    for variable in variables:
        name = environ.get(variable, "").strip()
        if name:
            zone = zone_named(name)
            if zone is None:
                raise ExecutionUnavailableError(
                    f"{variable} is '{name}', which is not an IANA time zone (Europe/Berlin)"
                )
            return zone
    return None


def session_timezone(dialect: str, source: DataSource | None = None) -> ZoneInfo | None:
    """The zone a data source's sessions run in, as a query on it labels its timestamps.

    Declared (:func:`declared_timezone`), else detected
    (:func:`warm_db_tz_cache`, which connects to ask once per source).
    ``source`` defaults to the dialect's implicit source.

    Raises:
        ExecutionUnavailableError: The declared zone names none.
    """
    declared = declared_timezone(source if source is not None else dialect)
    return declared if declared is not None else warm_db_tz_cache(dialect, source)


def warm_db_tz_cache(dialect: str, source: DataSource | None = None) -> ZoneInfo | None:
    """Probe the DB session timezone of a data source and cache the result.

    ``source`` defaults to the dialect's implicit source.

    Idempotent: returns the cached value if detection has already run.
    Opens a short-lived connection (DuckDB read-only or pooled connection
    for other dialects) only when needed, so callers can pre-warm the
    cache from request handlers without waiting for the first query.

    Returns ``None`` (without raising) if the connection cannot be
    established or the detection query fails — leaves the cache in the
    same state ``_detect_db_timezone`` would on failure. A source with no
    connection free is not waited for: the probe is skipped, and a later
    call tries again.
    """
    try:
        datasource = _target(dialect, source)
        key = _tz_key(datasource)
        if key in _DB_TZ_DETECTED:
            return _DB_SESSION_TZ.get(key)

        if dialect == "duckdb":
            from orionbelt.service import duckdb_pool, duckdb_source

            with _connection_slot(datasource, wait=False):
                if (on_workers := duckdb_pool.pooled(datasource)) is not None:
                    with duckdb_pool.cursor(on_workers) as cursor:
                        return _detect_db_timezone(cursor, "duckdb", key)
                conn = duckdb_source.connect(datasource)
                try:
                    return _detect_db_timezone(conn, "duckdb", key)
                finally:
                    with contextlib.suppress(Exception):
                        conn.close()

        from ob_flight import db_router

        # Not with an ob-flight-extension older than the connection slots,
        # whose get_connection would pass ``wait`` on to the driver.
        busy_ok = {"wait": False} if hasattr(db_router, "connection_slot") else {}
        with db_router.get_connection(datasource, **busy_ok) as conn:
            cursor = conn.cursor()
            try:
                return _detect_db_timezone(cursor, dialect, key)
            finally:
                with contextlib.suppress(Exception):
                    cursor.close()
    except Exception:
        logger.debug("warm_db_tz_cache failed for %s", dialect, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Value serialisation (for non-Arrow fallback path)
# ---------------------------------------------------------------------------


def _serialize_value(val: Any, tz: ZoneInfo | None = None) -> Any:
    """Convert a Python value to a display-ready, mostly JSON-serializable type.

    A datetime is shown in the resolved timezone if available: a naive one is
    its clock time there, an aware one the moment it names.
    Microseconds are elided when zero for cleaner output.

    ``Decimal`` is preserved as-is rather than cast to ``float``: a float
    only holds ~15-16 significant digits, so a wide NUMERIC (e.g.
    ``Decimal('123456789012345678.90')``) would round on the way through and
    surface as ``123456789012345680.00`` on the pgwire NUMERIC path (issue
    #136). Every boundary carries the Decimal without a lossy float hop — the
    pgwire encoder emits exact fixed-scale text, the Arrow result cache stores
    it as ``decimal128``/``decimal256``, and ``value_formatting.format_row``
    formats it directly.

    On the raw REST/JSON surface the value is deliberately delivered as an
    **exact decimal string** (Pydantic v2 serializes ``Decimal`` as a JSON
    string), not a lossy float — a fixed, value-independent contract so a
    column's JSON type never changes row to row. This is documented on
    ``api.schemas.ColumnMetadata.type``.
    """
    if val is None:
        return None
    if isinstance(val, (str, int, float, bool)):
        return val
    if isinstance(val, datetime):
        if tz is not None:
            # A clock time is the zone's; a moment is shown in it. A driver
            # may hand back the moments the SQL wrote in that zone in its
            # session's (Snowflake's TIMESTAMP_TZ in America/Los_Angeles).
            val = val.replace(tzinfo=tz) if val.tzinfo is None else val.astimezone(tz)
        s = val.isoformat()
        if s.endswith("+00:00"):
            s = s[:-6] + "Z"
        return s
    if isinstance(val, dt_time):
        s = val.isoformat()
        if s.endswith(".000000"):
            s = s[:-7]
        return s
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, Decimal):
        return val
    if isinstance(val, bytes):
        return base64.b64encode(val).decode("ascii")
    return str(val)


def _serialize_row(row: Any, tz: ZoneInfo | None = None) -> list[Any]:
    """Convert a result row to a list of JSON-serializable values."""
    return [_serialize_value(v, tz) for v in row]


def _default_format_for_arrow_type(arrow_type: Any) -> str | None:
    """Suggest a display ``format`` pattern based on the column's Arrow type.

    Used as a fallback for columns that lack an explicit ``format`` on the
    model (raw-mode ``select.fields`` projections, measures that simply
    forgot to declare one). Integer columns deliberately get **no** default
    so IDs / keys render as plain digits (``"52965"``); floats and decimals
    get ``"#,##0.00"`` so monetary-style numbers come back locale-aware.

    For ADBC-style string-extension numerics the SQL ``type_name`` carried
    on the extension distinguishes int from decimal — int variants stay
    unformatted, others default to ``"#,##0.00"``.
    """
    try:
        import pyarrow as pa

        if pa.types.is_integer(arrow_type):
            return None  # plain str(val) — keeps IDs/keys clean
        if pa.types.is_floating(arrow_type) or pa.types.is_decimal(arrow_type):
            return "#,##0.00"
        if is_string_stored_numeric_arrow_type(arrow_type):
            type_name = str(getattr(arrow_type, "type_name", "")).lower()
            return None if "int" in type_name else "#,##0.00"
        return None
    except Exception:  # noqa: BLE001 — never block row delivery on a type probe
        return None


def is_string_stored_numeric_arrow_type(arrow_type: Any) -> bool:
    """Detect Arrow extension types that wrap a numeric SQL type as a string.

    ADBC's PostgreSQL driver (and similar high-precision-aware ADBC drivers)
    represents NUMERIC as ``arrow.opaque[storage_type=string, type_name=numeric]``
    to preserve precision beyond Arrow's ``decimal128`` limits. ``to_pydict()``
    then yields Python ``str`` rather than ``Decimal``. Without this detection
    every downstream consumer (UI, format_row, JSON, TSV, charts, runner) has
    to know to re-parse — easier to normalise once at the executor layer.
    """
    try:
        import pyarrow as pa

        # ADBC's ``OpaqueType`` (and other Arrow extension wrappers we care
        # about) carry both ``storage_type`` and ``type_name``. Plain Arrow
        # types (string, decimal128, etc.) carry neither — duck-type the
        # attribute pair rather than relying on a typecheck against
        # ``pa.ExtensionType`` which OpaqueType is not an instance of.
        storage = getattr(arrow_type, "storage_type", None)
        type_name = getattr(arrow_type, "type_name", None)
        if storage is None or type_name is None:
            return False
        if not pa.types.is_string(storage):
            return False
        if isinstance(type_name, bytes):
            type_name = type_name.decode("utf-8", "ignore")
        # Lazy import to avoid a circular dependency: db_executor is imported
        # by routers, which import schemas, which would otherwise pull this in.
        from orionbelt.service.value_formatting import is_numeric_type_hint

        return is_numeric_type_hint(str(type_name))
    except Exception:  # noqa: BLE001 — defensive: never block row delivery on a type probe
        return False


def _is_interval_arrow_type(arrow_type: Any) -> bool:
    """True for Arrow interval / duration types."""
    try:
        import pyarrow as pa

        return bool(pa.types.is_interval(arrow_type) or pa.types.is_duration(arrow_type))
    except (AttributeError, TypeError, ImportError):
        return False


def _interval_to_timedelta(val: Any) -> Any:
    """Normalise an Arrow interval cell to ``timedelta``, as DuckDB does.

    ``month_day_nano_interval`` comes out of ``to_pylist()`` as a
    ``MonthDayNano`` namedtuple, whose ``str()`` is
    ``"MonthDayNano(months=0, days=1, nanoseconds=0)"`` — while the PEP 249
    path returns a ``timedelta`` that serialises to ``"1 day, 0:00:00"``.
    The same query would then render differently depending only on whether
    pyarrow was imported.

    DuckDB's own PEP 249 conversion counts a month as 30 days (``INTERVAL 3
    MONTH`` -> ``timedelta(days=90)``, ``INTERVAL 1 YEAR`` -> 360 days), so
    reproducing that rule makes the two paths agree exactly. Arrow
    ``duration`` cells are already ``timedelta`` and pass through.
    """
    months = getattr(val, "months", None)
    if months is None:
        return val
    return timedelta(
        days=months * 30 + val.days,
        microseconds=val.nanoseconds // 1000,
    )


def arrow_to_rows(table: Any, tz: ZoneInfo | None = None) -> list[list[Any]]:
    """Convert an Arrow Table to a list of JSON-serializable rows.

    String-stored numeric extension types are parsed to ``Decimal`` before
    the per-cell serialiser runs, so every downstream consumer sees the
    same shape regardless of driver. ``_serialize_value`` then handles the
    Decimal in its existing branch.
    """
    pydict = table.to_pydict()
    col_names = list(pydict.keys())
    n_rows = table.num_rows

    # Pre-compute which columns need string→Decimal parsing.
    string_numeric_cols: set[str] = {
        field.name for field in table.schema if is_string_stored_numeric_arrow_type(field.type)
    }
    interval_cols: set[str] = {
        field.name for field in table.schema if _is_interval_arrow_type(field.type)
    }

    result: list[list[Any]] = []
    for i in range(n_rows):
        row: list[Any] = []
        for name in col_names:
            val = pydict[name][i]
            if name in string_numeric_cols and isinstance(val, str):
                with contextlib.suppress(TypeError, ValueError, InvalidOperation):
                    val = Decimal(val)
            elif name in interval_cols:
                val = _interval_to_timedelta(val)
            row.append(_serialize_value(val, tz))
        result.append(row)
    return result


#: The historical private name, used throughout this module.
#:
#: Public because a cached result and a fresh one must serialise identically,
#: and the UI decodes the same Arrow the cache stores - so all three go
#: through this one function rather than each having its own idea of what a
#: ``timestamp`` cell looks like.
_arrow_to_rows = arrow_to_rows


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def execute_sql(
    sql: str,
    *,
    dialect: str,
    source: DataSource | None = None,
    tz: ZoneInfo | None = None,
    override_db_tz: bool = False,
    sink: Callable[[Any], Any] | None = None,
) -> ExecutionResult:
    """Execute SQL against a data source: ``source``, else the dialect's implicit one.

    Uses connection pooling (via ``get_connection``) and tries Arrow-native
    fetch when the cursor supports it (e.g. DuckDB ``fetch_arrow_table``).

    The SQL is expected to include a LIMIT clause (enforced by the caller).

    Args:
        sql: The compiled SQL to execute.
        dialect: Target database dialect name.
        tz: Resolved timezone for naive timestamp coercion in results.
        override_db_tz: If True, use ``tz`` instead of the detected
            database session timezone (for cases where naive timestamps
            are stored in a known timezone that differs from the DB session).
        sink: Builds the result's Arrow table from a ``pyarrow.RecordBatchReader``
            over the rows, where the driver streams them (DuckDB, drivers
            whose cursor has ``fetch_record_batch()``, and those that buffer a
            result in ``execute()`` but stream one from ``execute_stream()``);
            elsewhere the result is fetched whole, as without one. A federated
            leg spills through it.

    Raises:
        ExecutionUnavailableError: if ob-flight-extension or vendor driver
            is not installed, or credentials are missing.
        ExecutionError: if the database connection or query fails.
    """
    from orionbelt.service import metrics

    started = time.monotonic()
    outcome = "error"
    try:
        result = _execute_sql(
            sql, dialect=dialect, source=source, tz=tz, override_db_tz=override_db_tz, sink=sink
        )
    except ExecutionUnavailableError:
        outcome = "unavailable"
        raise
    else:
        outcome = "ok"
        result.dates_as_timestamps = _dates_as_timestamps(dialect)
        return result
    finally:
        metrics.observe_query(
            dialect=dialect,
            source=source.name if source is not None else dialect,
            outcome=outcome,
            seconds=time.monotonic() - started,
        )


def _dates_as_timestamps(dialect: str) -> bool:
    """Whether *dialect*'s dates come back as timestamps (Oracle's ``DATE``)."""
    from orionbelt.dialect import DialectRegistry
    from orionbelt.dialect.registry import UnsupportedDialectError

    try:
        return DialectRegistry.get(dialect).dates_as_timestamps
    except UnsupportedDialectError:
        return False


def _execute_sql(
    sql: str,
    *,
    dialect: str,
    source: DataSource | None,
    tz: ZoneInfo | None,
    override_db_tz: bool,
    sink: Callable[[Any], Any] | None,
) -> ExecutionResult:
    """:func:`execute_sql`, without counting the query for the metrics."""
    try:
        datasource = _target(dialect, source)
    except ImportError:
        raise ExecutionUnavailableError(
            "ob-flight-extension package is not installed. Install with: uv sync --extra flight"
        ) from None

    t0 = time.monotonic()
    try:
        if dialect == "duckdb":
            return _execute_duckdb(
                sql, datasource, t0, tz=tz, override_db_tz=override_db_tz, sink=sink
            )
        # Non-DuckDB: use the full ob driver via db_router
        from ob_flight.db_router import get_connection

        with get_connection(datasource) as conn:
            cursor = conn.cursor()
            try:
                effective_tz: ZoneInfo | None
                if override_db_tz and tz is not None:
                    effective_tz = tz
                else:
                    db_tz = declared_timezone(datasource) or _detect_db_timezone(
                        cursor, dialect, _tz_key(datasource)
                    )
                    effective_tz = db_tz or tz
                if sink is not None and hasattr(cursor, "execute_stream"):
                    # The driver buffers what ``execute()`` returns, so asking
                    # it for batches afterwards would read the result whole.
                    return _arrow_result(sink(cursor.execute_stream(sql)), t0, tz=effective_tz)
                cursor.execute(sql)
                return _fetch_result(cursor, t0, tz=effective_tz, sink=sink)
            finally:
                with contextlib.suppress(Exception):
                    cursor.close()
    except (ExecutionUnavailableError, ExecutionError, DataSourceSignInError):
        # Raised by ``sink``, which says what went wrong itself; or a source
        # that logs in as the user could not (401/403, not a warehouse failure).
        raise
    except KeyError as exc:
        raise ExecutionUnavailableError(str(exc)) from None
    except _unavailable_errors() as exc:
        # A credential / configuration problem, or a source with no connection
        # free, not a warehouse failure: surfacing it as ExecutionError would
        # render as a 502 and send the reader looking at the database instead
        # of at their environment.
        raise ExecutionUnavailableError(str(exc)) from None
    except Exception as exc:
        raise ExecutionError(f"Database execution failed: {exc}{_hint(exc)}") from exc


def _connection_slot(
    source: DataSource | str, *, wait: bool = True
) -> contextlib.AbstractContextManager[None]:
    """One of the source's connection slots, for a connection opened outside the pool.

    ``wait=False`` refuses at once when none is free. Nothing to hold with
    an ``ob-flight-extension`` older than the slots.
    """
    try:
        from ob_flight.db_router import connection_slot
    except ImportError:
        return contextlib.nullcontext()
    return connection_slot(source, wait=wait)


def _hint(exc: Exception) -> str:
    """What to change where the database refused the statement's own setting.

    A ClickHouse statement with an outer join carries ``SETTINGS
    join_use_nulls = 1``, which a ``readonly = 1`` user may not set. A DuckDB
    source reads no path its ``DUCKDB_ALLOWED_PATHS`` leaves out
    (:mod:`orionbelt.service.duckdb_source`).
    """
    message = str(exc)
    if "Hardcharger blocked" in message and "privilege" in message:
        return (
            ". A DuckDB data source on Hardcharger workers reads what its user's grants "
            "allow: GRANT READ FILESYSTEM | READ OBJECT STORAGE | READ HTTP ON LOCATION ... "
            "in the workers' init SQL."
        )
    if "join_use_nulls" in message and "readonly" in message.lower():
        return (
            ". The statement sets join_use_nulls = 1 so that a LEFT JOIN without a "
            "match reads NULL; a readonly = 1 user may not change settings. Set "
            "join_use_nulls = 1 in the user's settings profile, or use readonly = 2."
        )
    if "disabled by configuration" in message:
        return (
            ". A DuckDB data source reads only its database and the directories, files "
            "and URL prefixes its DUCKDB_ALLOWED_PATHS lists (DB_<NAME>_DUCKDB_ALLOWED_PATHS "
            "for a named source); * lifts the limit."
        )
    return ""


def _duckdb_fetch_arrow(result: Any) -> Any:
    """Arrow fetch for a DuckDB relation, or ``None`` without pyarrow.

    A relation runs its query here, so an error raised while it runs is the
    query's own and propagates: swallowing it would fall back to
    ``fetchall()``, which runs the query a second time.
    """
    import sys

    if "pyarrow" not in sys.modules:
        return None
    return result.to_arrow_table()


def duckdb_execution_result(
    result: Any,
    t0: float,
    *,
    tz: ZoneInfo | None = None,
    sink: Callable[[Any], Any] | None = None,
) -> ExecutionResult:
    """Build an :class:`ExecutionResult` from a DuckDB relation (``conn.sql(sql)``).

    A relation builds the Arrow table straight from the query. An executed
    result (``conn.execute(sql)``) holds the rows first and copies them into
    Arrow, which DuckDB 2.0 warns about on every query.

    Prefers an Arrow-native fetch, like :func:`_fetch_result` does for the
    pooled drivers. DuckDB already holds the result columnar, so
    ``fetchall()`` builds a Python object per cell only for
    ``ExecutionResult`` to hand most callers back to Arrow — and the
    round trip *re-infers* types, which collapses an empty or all-null
    ``int64`` column to ``null``. Carrying the table through preserves the
    exact schema and defers row materialisation to
    ``ExecutionResult.rows``. Falls back to the PEP 249 path when the
    Arrow fetch declines (pyarrow not loaded).

    Public (no leading underscore) so integration tests that must run
    against their own DuckDB connection can share this exact code rather
    than reimplementing it and silently drifting from production.

    ``sink``, given a relation, builds the table from its batches instead
    (see :func:`execute_sql`).
    """
    if sink is not None and hasattr(result, "to_arrow_reader"):
        arrow_table = sink(result.to_arrow_reader(STREAM_BATCH_ROWS))
    else:
        arrow_table = _duckdb_fetch_arrow(result)
    if arrow_table is not None:
        arrow_columns = [
            ColumnMeta(
                name=f.name,
                type_hint=_arrow_type_to_hint(f.type),
                default_format=_default_format_for_arrow_type(f.type),
            )
            for f in arrow_table.schema
        ]
        elapsed_ms = (time.monotonic() - t0) * 1000
        return ExecutionResult(
            columns=arrow_columns,
            arrow_table=arrow_table,
            row_count=arrow_table.num_rows,
            execution_time_ms=round(elapsed_ms, 2),
            tz=tz,
        )

    rows_raw = result.fetchall()
    desc = result.description or []
    columns = [
        ColumnMeta(
            name=d[0],
            type_hint=_duckdb_type_hint(d[1]) if len(d) > 1 else "string",
            default_format=(_default_format_for_duckdb_type(d[1]) if len(d) > 1 else None),
        )
        for d in desc
    ]
    rows = [_serialize_row(r, tz) for r in rows_raw]
    elapsed_ms = (time.monotonic() - t0) * 1000
    return ExecutionResult(
        columns=columns,
        raw_rows=rows,
        row_count=len(rows),
        execution_time_ms=round(elapsed_ms, 2),
        tz=tz,
    )


def _execute_duckdb(
    sql: str,
    source: DataSource | str,
    t0: float,
    *,
    tz: ZoneInfo | None = None,
    override_db_tz: bool = False,
    sink: Callable[[Any], Any] | None = None,
) -> ExecutionResult:
    """Execute SQL directly via native duckdb.

    The connection comes from :mod:`orionbelt.service.duckdb_source`: a
    database file read-only, to avoid cross-process file lock conflicts with
    the notebook process; a source without one on the instance it keeps.
    Result shaping lives in :func:`duckdb_execution_result`. A source on
    Hardcharger workers runs there instead (:func:`_execute_on_workers`).
    """
    from orionbelt.service import duckdb_pool, duckdb_source

    if (on_workers := duckdb_pool.pooled(source)) is not None:
        return _execute_on_workers(
            sql, on_workers, t0, tz=tz, override_db_tz=override_db_tz, sink=sink
        )
    with _connection_slot(source):
        conn = duckdb_source.connect(source)
        try:
            effective_tz: ZoneInfo | None
            if override_db_tz and tz is not None:
                effective_tz = tz
            elif (declared := declared_timezone(source)) is not None:
                effective_tz = declared
            else:
                # On a cursor of its own: the probe reads one row and leaves its
                # result unfinished, which DuckDB 2.0 holds against the query
                # that follows on the same connection.
                probe = conn.cursor()
                try:
                    db_tz = _detect_db_timezone(probe, "duckdb", _tz_key(source))
                finally:
                    probe.close()
                effective_tz = db_tz or tz
            relation = conn.sql(sql)
            if relation is None:
                # DuckDB 1.x runs a statement without a result set at once and
                # returns no relation; 2.0 returns one.
                elapsed_ms = (time.monotonic() - t0) * 1000
                return ExecutionResult(
                    columns=[], raw_rows=[], row_count=0, execution_time_ms=round(elapsed_ms, 2)
                )
            return duckdb_execution_result(relation, t0, tz=effective_tz, sink=sink)
        finally:
            conn.close()


def _execute_on_workers(
    sql: str,
    source: DataSource,
    t0: float,
    *,
    tz: ZoneInfo | None,
    override_db_tz: bool,
    sink: Callable[[Any], Any] | None,
) -> ExecutionResult:
    """Execute SQL on a DuckDB source's Hardcharger workers.

    :mod:`orionbelt.service.duckdb_pool` picks the worker and holds its
    connection until the result is read. The workers answer in Arrow, so the
    result is typed from its schema as in process.
    """
    from orionbelt.service import duckdb_pool

    with _connection_slot(source), duckdb_pool.cursor(source) as cursor:
        effective_tz: ZoneInfo | None
        if override_db_tz and tz is not None:
            effective_tz = tz
        elif (declared := declared_timezone(source)) is not None:
            effective_tz = declared
        else:
            effective_tz = _detect_db_timezone(cursor, "duckdb", _tz_key(source)) or tz
        cursor.execute(sql)
        if cursor.description is None:
            elapsed_ms = (time.monotonic() - t0) * 1000
            return ExecutionResult(
                columns=[], raw_rows=[], row_count=0, execution_time_ms=round(elapsed_ms, 2)
            )
        return _fetch_result(cursor, t0, tz=effective_tz, sink=sink)


def _arrow_result(arrow_table: Any, t0: float, *, tz: ZoneInfo | None) -> ExecutionResult:
    """An Arrow result, its columns typed from the table's schema."""
    columns = [
        ColumnMeta(
            name=f.name,
            type_hint=_arrow_type_to_hint(f.type),
            default_format=_default_format_for_arrow_type(f.type),
        )
        for f in arrow_table.schema
    ]
    elapsed_ms = (time.monotonic() - t0) * 1000
    return ExecutionResult(
        columns=columns,
        arrow_table=arrow_table,
        row_count=arrow_table.num_rows,
        execution_time_ms=round(elapsed_ms, 2),
        tz=tz,
    )


def _fetch_result(
    cursor: Any,
    t0: float,
    *,
    tz: ZoneInfo | None = None,
    sink: Callable[[Any], Any] | None = None,
) -> ExecutionResult:
    """Fetch query results, preferring Arrow format when available.

    ``sink`` builds the table from the cursor's batches where it streams them
    (see :func:`execute_sql`).
    """
    if sink is not None and hasattr(cursor, "fetch_record_batch"):
        arrow_table = sink(cursor.fetch_record_batch())
    else:
        # Try Arrow-native fetch first (DuckDB, Snowflake, etc.)
        arrow_table = _try_fetch_arrow(cursor)
    if arrow_table is not None:
        return _arrow_result(arrow_table, t0, tz=tz)

    # Fallback: PEP 249 fetchall()
    pep_columns: list[ColumnMeta] = []
    if cursor.description:
        for col_desc in cursor.description:
            name = col_desc[0]
            type_code = col_desc[1]
            pep_columns.append(ColumnMeta(name=name, type_hint=_map_type_code(type_code)))

    raw_rows = cursor.fetchall()
    rows = [_serialize_row(r, tz) for r in raw_rows]
    elapsed_ms = (time.monotonic() - t0) * 1000

    return ExecutionResult(
        columns=pep_columns,
        raw_rows=rows,
        row_count=len(rows),
        execution_time_ms=round(elapsed_ms, 2),
        tz=tz,
    )


#: Dialects where ``EXPLAIN <sql>`` runs the query. SQL Server takes the line for
#: two statements: a procedure called ``EXPLAIN``, which it does not find, and
#: then the query.
_EXPLAIN_RUNS_THE_QUERY = frozenset({"mssql"})


def explain_sql(sql: str, *, dialect: str, source: DataSource | None = None) -> str:
    """Run ``EXPLAIN <sql>`` on a data source and return raw text.

    ``source`` defaults to the dialect's implicit source.

    Returns the dialect-native EXPLAIN output as opaque text (newline-joined
    rows). OBSL does not normalize across dialects — callers should treat
    the output as a string in the named dialect's format.

    Raises:
        ExecutionUnavailableError: ob-flight or driver missing / not configured.
        ExecutionError: warehouse rejected the EXPLAIN, or has no such statement.
    """
    if dialect in _EXPLAIN_RUNS_THE_QUERY:
        raise ExecutionError(f"OrionBelt cannot ask for a query plan on {dialect}.")
    try:
        datasource = _target(dialect, source)
    except ImportError:
        raise ExecutionUnavailableError(
            "ob-flight-extension package is not installed. Install with: uv sync --extra flight"
        ) from None

    explain_stmt = f"EXPLAIN {sql}"
    try:
        if dialect == "duckdb":
            from orionbelt.service import duckdb_pool, duckdb_source

            with _connection_slot(datasource):
                if (on_workers := duckdb_pool.pooled(datasource)) is not None:
                    with duckdb_pool.cursor(on_workers) as cursor:
                        cursor.execute(explain_stmt)
                        rows = cursor.fetchall()
                else:
                    conn = duckdb_source.connect(datasource)
                    try:
                        rows = conn.execute(explain_stmt).fetchall()
                    finally:
                        conn.close()
            return "\n".join("\t".join("" if c is None else str(c) for c in row) for row in rows)

        from ob_flight.db_router import get_connection

        with get_connection(datasource) as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(explain_stmt)
                rows = cursor.fetchall() or []
            finally:
                with contextlib.suppress(Exception):
                    cursor.close()
        return "\n".join("\t".join("" if c is None else str(c) for c in row) for row in rows)
    except (ExecutionUnavailableError, DataSourceSignInError):
        raise
    except KeyError as exc:
        raise ExecutionUnavailableError(str(exc)) from None
    except _unavailable_errors() as exc:
        # Same contract as execute_sql: a credential / configuration problem
        # or a busy source is not an EXPLAIN failure, and reporting it as one
        # sends the reader to the database instead of to their environment.
        raise ExecutionUnavailableError(str(exc)) from None
    except Exception as exc:
        raise ExecutionError(f"EXPLAIN failed: {exc}") from exc


def _unavailable_errors() -> tuple[type[BaseException], ...]:
    """Exception types that mean "cannot run now", not "the warehouse failed".

    A misconfigured source, or one whose connections all stayed in use for
    the whole wait (``DATA_SOURCE_BUSY``). Looked up when an error is
    caught: ``ob_flight`` is an optional install, and the core package must
    not import it at module scope. Empty when it is absent, which makes the
    ``except`` clause a no-op.
    """
    found: list[type[BaseException]] = []
    with contextlib.suppress(ImportError):
        from ob_flight.db_router import MotherDuckTokenMissingError

        found.append(MotherDuckTokenMissingError)
    with contextlib.suppress(ImportError):
        from ob_flight.datasources import DataSourceConfigError

        found.append(DataSourceConfigError)
    # Not in an ob-flight-extension older than the connection slots.
    with contextlib.suppress(ImportError):
        from ob_flight.db_router import DataSourceBusyError

        found.append(DataSourceBusyError)
    return tuple(found)


def ensure_arrow() -> bool:
    """Import pyarrow so the Arrow fetch paths are available. Idempotent.

    The two ``_try_fetch_*_arrow`` helpers refuse to fetch unless pyarrow is
    *already* in ``sys.modules``, and that guard is deliberate: importing it
    lazily inside a running uvicorn loop on macOS triggers heavy gRPC
    initialisation at the worst possible moment. What the guard does not do is
    ensure the import ever happens - so whether a result carries a driver
    schema depended on whatever else the process had touched first.

    That mattered more than it looks. ``ExecutionResult.arrow_schema`` is what
    ``cache.result_codec.build_result_table`` reads to type a column from the
    driver's declaration instead of from the values a result happens to
    contain (#410, and #393/#407 before it). With no schema it falls back to
    inference, and a ``decimal(18, 2)`` column comes back ``decimal128(3, 2)``
    for one filter and a different width for the next. The only thing importing
    pyarrow early was a cache warm-up gated on ``cache_backend == "file"``, and
    that setting defaults to ``noop`` - so on a default deployment the fix
    shipped in #410 never ran.

    Call this at a startup or entry boundary, never mid-request from inside a
    server's event loop; that is the hazard the guard exists for. Returns
    whether pyarrow is available, so a caller can log the degraded case rather
    than wonder about it.
    """
    with contextlib.suppress(ImportError):
        import pyarrow  # noqa: F401
        import pyarrow.ipc  # noqa: F401

        return True
    return False


def try_fetch_arrow(cursor: Any) -> Any:
    """The result as an Arrow table, or ``None`` where the cursor has no Arrow.

    That is a cursor without ``fetch_arrow_table``, or one that raises
    ``NotSupportedError`` from it: Snowflake's does, before it reads a row, for
    a result the server sent as JSON (``SHOW``). Any other error is the query's
    and propagates. A driver may have read the result to where it failed, and
    ``fetchall()`` would then answer no rows as though there were none.

    Disabled when pyarrow is not loaded to avoid triggering heavy gRPC
    initialization inside uvicorn on macOS.

    Public because the Flight driver asks the same question of the same
    cursors. It used to answer it differently - by inferring Arrow types
    from sampled row values - and two paths inferring types two ways is
    how a column ends up with one type on REST and another on Flight.
    """
    import sys

    if "pyarrow" not in sys.modules:
        return None
    fetch_fn = getattr(cursor, "fetch_arrow_table", None)
    if fetch_fn is None:
        return None
    try:
        return fetch_fn()
    except Exception as exc:
        if _is_not_supported(exc):
            return None
        raise


def _is_not_supported(exc: Exception) -> bool:
    """Whether *exc* is a driver's PEP 249 ``NotSupportedError``.

    By name: each driver has a class of its own, and they share no base.
    """
    return any(cls.__name__ == "NotSupportedError" for cls in type(exc).__mro__)


#: The historical private name, kept for the call sites in this module.
_try_fetch_arrow = try_fetch_arrow
