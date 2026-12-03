# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Hand-written replies for Postgres protocol-level probes (Step 3).

Many Postgres clients and BI tools fire a flurry of trivial queries
before they let the user run anything:

* ``SELECT 1``                                    — connectivity probe
* ``SELECT version()``                            — server identity
* ``SHOW <param>`` / ``SET <param> = <value>``    — session state
* ``BEGIN`` / ``COMMIT`` / ``ROLLBACK`` / ``SAVEPOINT``
                                                  — transaction wrappers
* ``SELECT current_schema()`` / ``current_database()`` / ``current_user``
* ``SELECT pg_catalog.set_config(...)``           — search_path tweaks

OBSL is read-only and keeps one piece of session state, the time zone a
connection sets (``SET TIME ZONE``), which its queries are compiled in
(:mod:`orionbelt.pgwire.session`). The other probes are no-ops, accepted
with a clean reply rather than letting them fall through to the semantic
translator (which would treat them as a model query and error). DDL / DML /
writes still hit the semantic router and bounce there per
design/PLAN_postgres_wire.md §10.
"""

from __future__ import annotations

import re

from orionbelt.models.semantic import requested_zone
from orionbelt.pgwire import protocol
from orionbelt.pgwire.session import connection_settings

# Connectivity probes that don't need a model loaded.
_CONNECTIVITY_PATTERNS: dict[str, tuple[str, str, str]] = {
    # normalised SQL → (column name, postgres-typed OID name, value)
    "select 1": ("?column?", "int4", "1"),
}


# Parameter values surfaced via ``SHOW``.  Mirrors the ParameterStatus
# frames the server sends after AuthenticationOk so clients see a
# consistent view of session state.
_SHOW_VALUES: dict[str, str] = {
    "server_version": "15.0 (orionbelt-pgwire 2.5.0)",
    "server_encoding": "UTF8",
    "client_encoding": "UTF8",
    "datestyle": "ISO, MDY",
    "timezone": "UTC",
    "integer_datetimes": "on",
    "standard_conforming_strings": "on",
    "application_name": "",
    "is_superuser": "off",
    "session_authorization": "obsl",
    "search_path": '"$user", orionbelt',
    "transaction_isolation": "read committed",
    "transaction_read_only": "off",
    "default_transaction_isolation": "read committed",
    "default_transaction_read_only": "off",
    "extra_float_digits": "3",
    "max_index_keys": "32",
    "max_identifier_length": "63",
    "block_size": "8192",
    # Locale parameters — Tableau and other BI tools probe these during
    # connect to detect collation behaviour. UTF-8 / en_US matches the
    # values reported by a default Postgres install on Linux.
    "lc_collate": "en_US.UTF-8",
    "lc_ctype": "en_US.UTF-8",
    "lc_messages": "en_US.UTF-8",
    "lc_monetary": "en_US.UTF-8",
    "lc_numeric": "en_US.UTF-8",
    "lc_time": "en_US.UTF-8",
    "server_version_num": "150000",
}


_VERSION_LITERAL = "PostgreSQL 15.0 on x86_64-pc-linux-gnu (OrionBelt pgwire 2.5.0)"


_RE_SHOW = re.compile(r'^show\s+"?([a-z_][a-z0-9_]*)"?\s*$', re.IGNORECASE)
# Multi-word SHOW forms are aliases for a parameter, and Postgres names the
# result column after the parameter. SQLAlchemy sends the isolation one on
# every connect.
_SHOW_ALIASES: dict[str, str] = {
    "show transaction isolation level": "transaction_isolation",
    "show session authorization": "session_authorization",
    "show time zone": "timezone",
}
_RE_SET = re.compile(r"^set\s+", re.IGNORECASE)
# ``SET [SESSION | LOCAL] TIME ZONE <zone>`` and ``SET timezone {TO | =} <zone>``.
_RE_SET_TIME_ZONE = re.compile(
    r'^set\s+(?:(session|local)\s+)?(?:time\s+zone\s+|"?timezone"?\s*(?:=|to\b)\s*)(.+)$',
    re.IGNORECASE,
)
_RE_RESET_TIME_ZONE = re.compile(r'^reset\s+(?:time\s+zone|"?timezone"?|all)$', re.IGNORECASE)
# What Postgres answers an unknown zone with: invalid_parameter_value.
SQLSTATE_INVALID_PARAMETER_VALUE = "22023"
_RE_RESET = re.compile(r"^reset\s+", re.IGNORECASE)
_RE_DISCARD = re.compile(r"^discard\s+", re.IGNORECASE)
_RE_BEGIN = re.compile(r"^(begin|start\s+transaction)\b", re.IGNORECASE)
_RE_COMMIT = re.compile(r"^(commit|end)\b", re.IGNORECASE)
_RE_ROLLBACK = re.compile(r"^rollback\b", re.IGNORECASE)
_RE_SAVEPOINT = re.compile(r"^(savepoint|release\s+savepoint)\b", re.IGNORECASE)


def match_canned(
    sql: str,
    database: str = "",
    current_schema: str = "",
) -> bytes | None:
    """Return wire bytes for a recognised protocol probe, else ``None``.

    The caller appends ``ReadyForQuery``; we only emit the per-statement
    reply (RowDescription + DataRow + CommandComplete or a bare
    CommandComplete).  Returns ``None`` so the router falls through to
    catalog / semantic dispatch.

    ``database`` is the value the client passed in StartupMessage; used
    by ``current_database`` / ``current_catalog`` probes so BI tools see
    the database they actually connected to (not the session user).

    ``current_schema`` is the effective schema name reported by
    ``SELECT current_schema()`` and ``SHOW search_path``. The router
    computes it from the connection's effective model (database == a
    model name → that model; database == 'orionbelt' brand → the
    sole / first loaded model). Falls back to the v2.5.0 placeholder
    ``"orionbelt"`` only when no model is available, so the canned
    response never reports a schema that doesn't appear in
    ``pg_namespace``. The previous hard-coded ``"orionbelt"`` was a
    DBeaver NPE source: DBeaver issued ``SET search_path = <model>``,
    then ``SELECT current_schema()`` got back ``"orionbelt"`` (the
    database, not a schema), and subsequent ``pg_class`` filters by
    that "schema" returned zero rows → pgjdbc NPE on the missing
    table.
    """

    normalised = _strip_terminator(sql).lower()
    if not normalised:
        # Empty / whitespace-only query — Postgres replies with
        # EmptyQueryResponse; we approximate with a bare
        # CommandComplete.  Behaviour matches what jdbc / psql expect.
        return protocol.build_command_complete("")

    # Connectivity probes (SELECT 1, etc.)
    canned = _CONNECTIVITY_PATTERNS.get(normalised)
    if canned is not None:
        name, type_name, value = canned
        oid = protocol.OID_INT4 if type_name == "int4" else protocol.OID_TEXT
        return (
            protocol.build_row_description([(name, oid)])
            + protocol.build_data_row([value])
            + protocol.build_command_complete("SELECT 1")
        )

    # SQLAlchemy's postgres dialects schema-qualify it on every connect.
    if normalised in {"select version()", "select pg_catalog.version()"}:
        return (
            protocol.build_row_description([("version", protocol.OID_TEXT)])
            + protocol.build_data_row([_VERSION_LITERAL])
            + protocol.build_command_complete("SELECT 1")
        )

    if normalised in {
        "select current_schema()",
        "select current_schema",
    }:
        # Default to the connected database when it names a model (the
        # ``database=<model>`` connect mode), else the explicit
        # current_schema passed by the router. The legacy literal
        # ``"orionbelt"`` is the last-resort fallback — see docstring.
        value = current_schema or database or "orionbelt"
        return _single_text_row("current_schema", value)

    # DBeaver's SQL-editor session opener fires the combined two-column
    # form ``SELECT current_schema(),session_user``. Without a canned
    # response it falls through to the semantic translator, which
    # errors (no FROM clause) — pgjdbc then NPEs in the schema-tree
    # refresh path because the expected metadata row never lands.
    # Handle the combined shape verbatim so the response carries the
    # two columns DBeaver expects, in order.
    if re.sub(r"\s+", "", normalised) in {
        "selectcurrent_schema(),session_user",
        "selectcurrent_schema,session_user",
    }:
        schema_value = current_schema or database or "orionbelt"
        user_value = _SHOW_VALUES["session_authorization"]
        return (
            protocol.build_row_description(
                [
                    ("current_schema", protocol.OID_TEXT),
                    ("session_user", protocol.OID_TEXT),
                ]
            )
            + protocol.build_data_row([schema_value, user_value])
            + protocol.build_command_complete("SELECT 1")
        )

    if normalised in {
        "select current_database()",
        "select current_database",
        "select current_catalog",
        "select current_catalog()",
    }:
        # current_catalog is the SQL-standard alias for current_database;
        # Tableau and other BI tools probe with it during connect to
        # confirm which database/model they're scoped to.
        column = "current_catalog" if "catalog" in normalised else "current_database"
        value = database or _SHOW_VALUES["session_authorization"]
        return _single_text_row(column, value)

    if normalised in {
        "select current_user",
        "select current_user()",
        "select user",
        "select current_role",
        "select session_user",
    }:
        column = (
            "current_role"
            if "current_role" in normalised
            else "session_user"
            if "session_user" in normalised
            else "current_user"
        )
        return _single_text_row(column, _SHOW_VALUES["session_authorization"])

    show_match = _RE_SHOW.match(normalised)
    param = _SHOW_ALIASES.get(re.sub(r"\s+", " ", normalised)) or (
        show_match.group(1).lower() if show_match is not None else None
    )
    if param is not None:
        if param == "search_path":
            # search_path mirrors the effective schema so BI tools'
            # ``SET search_path = X`` / ``SHOW search_path`` cycle
            # round-trips to a real, queryable schema. Pre-v2.5.0 we
            # returned the literal ``"$user", orionbelt`` for every
            # connection, which left the schema name out of sync with
            # ``pg_namespace`` after the schema-per-model layout flip
            # and contributed to the DBeaver NPE.
            value = current_schema or database or _SHOW_VALUES["search_path"]
            return _single_text_row(param, value)
        if param == "timezone":
            return _single_text_row(param, connection_settings().timezone or "UTC")
        value = _SHOW_VALUES.get(param, "")
        return _single_text_row(param, value)

    time_zone = _RE_SET_TIME_ZONE.match(normalised)
    if time_zone is not None:
        return _set_time_zone(time_zone.group(1), time_zone.group(2))
    if _RE_RESET_TIME_ZONE.match(normalised) is not None or normalised == "discard all":
        connection_settings().timezone = None

    # SET / RESET / DISCARD / transaction wrappers — accept and ignore.
    if _RE_SET.match(normalised) is not None:
        return protocol.build_command_complete("SET")
    if _RE_RESET.match(normalised) is not None:
        return protocol.build_command_complete("RESET")
    if _RE_DISCARD.match(normalised) is not None:
        return protocol.build_command_complete("DISCARD ALL")
    if _RE_BEGIN.match(normalised) is not None:
        return protocol.build_command_complete("BEGIN")
    if _RE_COMMIT.match(normalised) is not None:
        return protocol.build_command_complete("COMMIT")
    if _RE_ROLLBACK.match(normalised) is not None:
        return protocol.build_command_complete("ROLLBACK")
    if _RE_SAVEPOINT.match(normalised) is not None:
        return protocol.build_command_complete("SAVEPOINT")

    # Tableau connect-check temp-table dance is NOT handled here — the
    # router routes those to the catalog DuckDB so CREATE / INSERT /
    # SELECT / DROP actually execute. See ``references_temp_table`` in
    # router.py. Stubbing the SELECT with zero rows broke Tableau,
    # which inserts one row and expects to read it back.

    return None


def _set_time_zone(scope: str | None, value: str) -> bytes:
    """``SET TIME ZONE``: the zone this connection's queries are compiled in.

    ``DEFAULT`` and ``LOCAL`` go back to the model's own. ``SET LOCAL`` lasts
    for a transaction, which OBSL does not keep, so it changes nothing, as in
    Postgres outside a transaction block. A zone must be an IANA name: an
    offset such as ``-7`` would say nothing about the clock changes.
    """
    value = value.strip()
    zone: str | None = None
    if value not in ("default", "local"):
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        try:
            zone = requested_zone(value)
        except ValueError as exc:
            return protocol.build_error_response(
                severity="ERROR",
                code=SQLSTATE_INVALID_PARAMETER_VALUE,
                message=f'invalid value for parameter "TimeZone": "{value}": {exc}',
            )
    if scope is None or scope.lower() != "local":
        connection_settings().timezone = zone
    return protocol.build_command_complete("SET")


def _strip_terminator(sql: str) -> str:
    text = sql.strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    return text


def _single_text_row(column_name: str, value: str) -> bytes:
    return (
        protocol.build_row_description([(column_name, protocol.OID_TEXT)])
        + protocol.build_data_row([value])
        + protocol.build_command_complete("SELECT 1")
    )
