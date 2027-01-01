# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The dumped seed scripts load the seed by themselves.

The fixture runs the seed a statement at a time; someone given the scripts runs
each as a whole. SQL Server takes that as one batch, and refused a ``CREATE
SCHEMA`` that was not the first statement of it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ._seed import SCHEMA, dump_scripts, get_source, plan
from .conftest import VendorTarget

pytestmark = pytest.mark.docker


def test_mssql_scripts_load_the_seed(
    vendor_mssql: VendorTarget, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Into a database of their own, and again over what they loaded."""
    import ob_mssql

    monkeypatch.setenv("OBSL_SEED_SQL_DIR", str(tmp_path))
    folder = dump_scripts("mssql", plan("mssql"))
    assert folder is not None
    env = vendor_mssql.connection_env

    def connect(database: str) -> ob_mssql.Connection:
        return ob_mssql.connect(
            env["MSSQL_HOST"],
            port=int(env["MSSQL_PORT"]),
            database=database,
            user=env["MSSQL_USER"],
            password=env["MSSQL_PASSWORD"],
            encrypt=False,
            autocommit=True,
        )

    with connect("master") as admin:
        admin.cursor().execute("CREATE DATABASE seed_replay")
    with connect("seed_replay") as conn, conn.cursor() as cursor:
        for _ in range(2):
            for script in ("01_schema.sql", "02_data.sql"):
                cursor.execute((folder / script).read_text())
            for table, payload in get_source().items():
                cursor.execute(f"SELECT COUNT(*) FROM [{SCHEMA}].[{table}]")
                assert cursor.fetchone()[0] == len(payload["rows"]), table
