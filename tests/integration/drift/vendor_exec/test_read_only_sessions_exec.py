# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OBSL's warehouse sessions end each read as it finishes, and refuse to write.

A DB-API connection starts with autocommit off, so a ``SELECT`` opened a
transaction that only a commit, rollback or close ended, and the connection
pool did none of those. On Postgres a pooled connection stayed ``idle in
transaction``, holding a lock on every table it had read, and a ``DROP TABLE``
from anyone else waited behind it for as long as OBSL ran: the live suite hung
on it. MySQL holds a metadata lock the same way, and at InnoDB's default
isolation each later ``SELECT`` on the connection read the first one's snapshot.

So, on each engine, through OBSL's own executor and connection pool: read a
table, have someone else drop and recreate it with another row, read it again.
The second read sees the new row, and the drop did not wait. Where the engine
has a read-only session setting (Postgres, MySQL, ClickHouse), a write through
OBSL's connection is refused. DuckDB runs inside OBSL's process and holds no
warehouse session; its source is opened read-only already.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator

import pytest

from orionbelt.dialect.registry import DialectRegistry
from orionbelt.service.db_executor import ExecutionError, execute_sql

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

TABLE = "read_only_sessions"
#: The engines whose sessions OBSL opens read-only.
READ_ONLY = {"postgres", "mysql", "clickhouse", "oracle"}
#: How long the other session's DROP may wait for a lock before it fails,
#: rather than waiting for ever: (set, reset).
LOCK_WAIT = {
    "mssql": ("SET LOCK_TIMEOUT 10000", "SET LOCK_TIMEOUT -1"),
    "postgres": ("SET lock_timeout = '10s'", "RESET lock_timeout"),
    "mysql": ("SET SESSION lock_wait_timeout = 10", "SET SESSION lock_wait_timeout = DEFAULT"),
}


@pytest.fixture(params=[vendor for vendor in VENDORS if vendor != "duckdb"])
def target(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[VendorTarget]:
    """The engine, reached through OBSL's own driver and a fresh pool."""
    from ob_flight.db_router import close_all_pools

    vendor: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    monkeypatch.delenv("OBSL_DATABASES", raising=False)
    for name, value in vendor.connection_env.items():
        monkeypatch.setenv(name, value)
    close_all_pools()
    try:
        yield vendor
    finally:
        close_all_pools()


def _ref(target: VendorTarget) -> str:
    dialect = DialectRegistry.get(target.dialect)
    ref = dialect.quote_identifier(TABLE)
    schema = SCHEMAS.get(target.dialect)
    return f"{dialect.quote_identifier(schema)}.{ref}" if schema else ref


def _obsl_count(target: VendorTarget) -> int:
    """The table's rows, counted through OBSL's executor (a pooled connection)."""
    result = execute_sql(f"SELECT COUNT(*) AS n FROM {_ref(target)}", dialect=target.dialect)
    return int(result.rows[0][0])


def _statement(target: VendorTarget, sql: str) -> None:
    """A statement through the test's own connection, which returns no rows."""
    with contextlib.suppress(TypeError):
        target.execute(sql)


def _recreate(target: VendorTarget, rows: list[tuple[str]]) -> None:
    """Drop and recreate the table from the test's own session, waiting at most
    ``LOCK_WAIT`` for a lock someone else holds."""
    wait, reset = LOCK_WAIT.get(target.dialect, (None, None))
    if wait:
        _statement(target, wait)
    try:
        _create(target, TABLE, [("id", 0)], rows)
    finally:
        if reset:
            _statement(target, reset)


def test_a_read_holds_no_lock_and_the_next_read_is_fresh(target: VendorTarget) -> None:
    _recreate(target, [("a",)])
    assert _obsl_count(target) == 1

    # OBSL's connection is back in the pool. Had its read left a transaction
    # open, this DROP would wait on its lock and fail after LOCK_WAIT.
    _recreate(target, [("a",), ("b",)])

    assert _obsl_count(target) == 2, target.name


def test_no_obsl_session_is_left_in_a_transaction(target: VendorTarget) -> None:
    if target.dialect != "postgres":
        pytest.skip("pg_stat_activity is Postgres's; the other engines are covered by the DROP")
    _recreate(target, [("a",)])
    _obsl_count(target)

    rows = target.execute(
        "SELECT state FROM pg_stat_activity "
        "WHERE application_name LIKE 'orionbelt-semantic-layer/%'"
    )
    assert [row["state"] for row in rows] == ["idle"]


def test_a_write_through_obsl_is_refused(target: VendorTarget) -> None:
    if target.dialect not in READ_ONLY:
        pytest.skip(f"{target.dialect} has no read-only session setting OBSL sets")
    _recreate(target, [("a",)])

    # Oracle: "ORA-28193: Can perform read operations only".
    refused = re.compile("read.?only|read operations only", re.IGNORECASE)
    with pytest.raises(ExecutionError, match=refused):
        execute_sql(f"INSERT INTO {_ref(target)} VALUES ('b')", dialect=target.dialect)

    assert _obsl_count(target) == 1


def test_a_user_whose_profile_is_read_only_still_reads(
    target: VendorTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a profile may not change ``readonly``: had OBSL set it anyway, the
    driver would refuse the setting and no query would run."""
    from ob_flight.db_router import close_all_pools

    if target.dialect != "clickhouse":
        pytest.skip("readonly is ClickHouse's setting")
    _recreate(target, [("a",)])
    user, password = "obsl_read_only", "obsl-read-only"
    _statement(target, f"DROP USER IF EXISTS {user}")
    _statement(target, f"CREATE USER {user} IDENTIFIED BY '{password}' SETTINGS readonly = 1")
    _statement(target, f"GRANT SELECT ON *.* TO {user}")
    monkeypatch.setenv("CLICKHOUSE_USERNAME", user)
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", password)
    close_all_pools()
    try:
        assert _obsl_count(target) == 1
    finally:
        close_all_pools()
        _statement(target, f"DROP USER {user}")
