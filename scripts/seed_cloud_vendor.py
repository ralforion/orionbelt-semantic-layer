# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Load the commerce seed into a cloud warehouse.

The vendor-execution suite seeds Postgres, MySQL and ClickHouse into a
throwaway testcontainer on every run. The cloud warehouses have no container,
and re-loading 26k rows over the network per session would dominate the suite,
so their seed is applied once, out of band, by this script. The data is static,
so "once" is the right cadence; the fixtures assert the schema is present and
current rather than creating it.

The SQL executed is exactly the generated dump under
``tests/integration/drift/vendor_exec/seed_sql/<vendor>/``, which
``_seed.py`` writes from ``examples/orionbelt_1_commerce.duckdb``. Regenerate
those with::

    uv run python tests/integration/drift/vendor_exec/_seed.py

Usage::

    uv run python scripts/seed_cloud_vendor.py snowflake
    uv run python scripts/seed_cloud_vendor.py --check snowflake
    uv run python scripts/seed_cloud_vendor.py motherduck

Credentials come from the environment (``.env`` is not read automatically -
``set -a && source .env && set +a`` first). This drops and recreates the
``orionbelt_1`` schema, so point it only at a database you own.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_SQL = REPO_ROOT / "tests" / "integration" / "drift" / "vendor_exec" / "seed_sql"
SCHEMA = "orionbelt_1"
EXPECTED_SALES_ROWS = 10000


# Vendors whose seed dump lives under another dialect's directory. MotherDuck
# *is* DuckDB served remotely and accepts the same SQL, so it reuses the
# generated duckdb dump rather than carrying a byte-identical copy.
_SEED_DIALECT = {"motherduck": "duckdb"}


def statements(vendor: str) -> Iterator[tuple[str, str]]:
    """Yield ``(filename, statement)`` for a vendor's seed dump, comments stripped."""
    dialect = _SEED_DIALECT.get(vendor, vendor)
    for name in ("01_schema.sql", "02_data.sql"):
        path = SEED_SQL / dialect / name
        if not path.exists():
            raise SystemExit(f"No seed dump at {path}. Generate it with _seed.py first.")
        for chunk in path.read_text(encoding="utf-8").split(";\n"):
            body = "\n".join(
                line for line in chunk.splitlines() if not line.strip().startswith("--")
            ).strip()
            if body:
                yield name, body


def _snowflake_sign_in() -> dict[str, str]:
    """The key pair or the password, chosen as OBSL chooses: both set are
    refused, with OBSL's message, as OBSL refuses them."""
    from ob_flight.datasources import DataSourceConfigError
    from ob_flight.db_router import get_credentials

    try:
        credentials = get_credentials("snowflake")
    except DataSourceConfigError as exc:
        raise SystemExit(str(exc)) from None
    sign_in = {
        name: credentials[name]
        for name in ("password", "private_key_file_pwd")
        if credentials.get(name)
    }
    if credentials.get("private_key_file"):
        sign_in["private_key_file"] = os.path.expanduser(credentials["private_key_file"])
    return sign_in


def _snowflake() -> tuple[Callable[[str], None], Callable[[str], list[tuple]], Callable[[], None]]:
    import snowflake.connector

    required = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_DATABASE")
    missing = [n for n in required if not os.environ.get(n)]
    key_file = os.environ.get("SNOWFLAKE_PRIVATE_KEY_FILE")
    if not (key_file or os.environ.get("SNOWFLAKE_PASSWORD")):
        missing.append("SNOWFLAKE_PRIVATE_KEY_FILE or SNOWFLAKE_PASSWORD")
    if missing:
        raise SystemExit(f"Missing environment: {', '.join(missing)}")
    conn = snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE"),
        database=os.environ["SNOWFLAKE_DATABASE"],
        **_snowflake_sign_in(),
    )
    cur = conn.cursor()
    return (lambda sql: cur.execute(sql), lambda sql: cur.execute(sql).fetchall(), conn.close)


def _bigquery() -> tuple[Callable[[str], None], Callable[[str], list[tuple]], Callable[[], None]]:
    from google.cloud import bigquery

    project = os.environ.get("BIGQUERY_PROJECT")
    if not project:
        raise SystemExit("Missing environment: BIGQUERY_PROJECT")
    client = bigquery.Client(project=project, location=os.environ.get("BIGQUERY_LOCATION"))

    def execute(sql: str) -> None:
        client.query(sql).result()

    def query(sql: str) -> list[tuple]:
        return [tuple(row.values()) for row in client.query(sql).result()]

    return execute, query, client.close


def _databricks() -> tuple[Callable[[str], None], Callable[[str], list[tuple]], Callable[[], None]]:
    from databricks import sql as dbsql

    required = ("DATABRICKS_SERVER_HOSTNAME", "DATABRICKS_HTTP_PATH")
    if missing := [n for n in required if not os.environ.get(n)]:
        raise SystemExit(f"Missing environment: {', '.join(missing)}")
    token = os.environ.get("DATABRICKS_TOKEN") or os.environ.get("DATABRICKS_ACCESS_TOKEN")
    if not token:
        raise SystemExit("Missing environment: DATABRICKS_TOKEN")
    conn = dbsql.connect(
        server_hostname=os.environ["DATABRICKS_SERVER_HOSTNAME"],
        http_path=os.environ["DATABRICKS_HTTP_PATH"],
        access_token=token,
        catalog=os.environ.get("DATABRICKS_CATALOG", "main"),
    )
    cur = conn.cursor()

    def execute(sql: str) -> None:
        cur.execute(sql)

    def query(sql: str) -> list[tuple]:
        cur.execute(sql)
        return list(cur.fetchall())

    return execute, query, conn.close


def _motherduck() -> tuple[Callable[[str], None], Callable[[str], list[tuple]], Callable[[], None]]:
    import duckdb

    database = os.environ.get("DUCKDB_DATABASE", "")
    if not database.startswith("md:"):
        raise SystemExit(
            "Missing environment: DUCKDB_DATABASE must be a MotherDuck database "
            f"(md:<name>), got {database!r}"
        )
    # Same spellings db_router accepts. SIM112 wants an uppercase name; the
    # lowercase one is MotherDuck's own documented variable and what its CLI
    # exports, so it is accepted verbatim rather than renamed.
    token = next(
        (
            v
            for v in (
                os.environ.get("MOTHERDUCK_ACCESS_TOKEN"),
                os.environ.get("MOTHERDUCK_TOKEN"),
                os.environ.get("motherduck_token"),  # noqa: SIM112
            )
            if v
        ),
        None,
    )
    if not token:
        raise SystemExit(
            "Missing environment: MOTHERDUCK_ACCESS_TOKEN "
            "(or MOTHERDUCK_TOKEN / motherduck_token). Seeding writes, so this "
            "must be a read/write token - a read-scaling token cannot create tables."
        )
    sep = "&" if "?" in database else "?"
    # Seeding writes, so unlike the query path this connection is not read-only.
    conn = duckdb.connect(f"{database}{sep}motherduck_token={quote(token, safe='')}")

    def execute(sql: str) -> None:
        conn.execute(sql)

    def query(sql: str) -> list[tuple]:
        return list(conn.execute(sql).fetchall())

    return execute, query, conn.close


VENDORS: dict[str, Callable[[], tuple]] = {
    "bigquery": _bigquery,
    "databricks": _databricks,
    "motherduck": _motherduck,
    "snowflake": _snowflake,
}

# Identifier quoting per vendor, for the row-count probe. The seed dumps
# themselves already carry the right quoting.
_QUOTE = {"bigquery": "`", "databricks": "`", "motherduck": '"', "snowflake": '"'}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vendor", choices=sorted(VENDORS))
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only report whether the schema is loaded and current; change nothing.",
    )
    args = parser.parse_args(argv)

    execute, query, close = VENDORS[args.vendor]()
    q = _QUOTE[args.vendor]
    sales = f"{q}{SCHEMA}{q}.{q}sales{q}"
    try:
        if args.check:
            try:
                rows = query(f"SELECT COUNT(*) FROM {sales}")[0][0]
            except Exception as exc:  # noqa: BLE001 — any failure means "not loaded"
                print(f"{args.vendor}: schema '{SCHEMA}' not loaded ({exc})")
                return 1
            ok = rows == EXPECTED_SALES_ROWS
            print(f"{args.vendor}: sales has {rows} rows, expected {EXPECTED_SALES_ROWS}")
            return 0 if ok else 1

        counts: dict[str, int] = {}
        for name, statement in statements(args.vendor):
            execute(statement)
            counts[name] = counts.get(name, 0) + 1
        for name, n in counts.items():
            print(f"{args.vendor}: {name} -> {n} statements")
        rows = query(f"SELECT COUNT(*) FROM {sales}")[0][0]
        print(f"{args.vendor}: sales has {rows} rows")
        if rows != EXPECTED_SALES_ROWS:
            print(f"WARNING: expected {EXPECTED_SALES_ROWS}")
            return 1
        return 0
    finally:
        close()


if __name__ == "__main__":
    sys.exit(main())
