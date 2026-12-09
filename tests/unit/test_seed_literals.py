# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Every vendor's seed literal survives a round trip through its own escaping.

The Databricks seed carried corrupted names for months: it doubled apostrophes
as the SQL standard says, and Spark SQL silently drops the character rather
than erroring. ``SELECT 'O''Brien'`` returns ``OBrien`` - six characters, no
complaint - so 500 rows of the commerce seed lost an apostrophe and only two
corpus queries ever noticed.

BigQuery needs the same backslash form and fails loudly, which is why it was
already handled. The lesson is the silent one: a vendor added without checking
its string escaping corrupts data rather than refusing it, and the only signal
is a golden comparison that happens to include an affected value.
"""

from __future__ import annotations

from datetime import date

import pytest

from tests.integration.drift.vendor_exec import _seed
from tests.integration.drift.vendor_exec._seed import _SPECS, VENDORS, _lit

# Measured per engine, not assumed. Postgres, MySQL, ClickHouse, DuckDB and
# Dremio take the doubled form; Snowflake accepts either; BigQuery and
# Databricks require the backslash.
BACKSLASH_VENDORS = {"bigquery", "databricks"}


@pytest.mark.parametrize("vendor", sorted(VENDORS))
def test_the_escape_style_matches_what_the_engine_accepts(vendor: str) -> None:
    assert _SPECS[vendor].backslash_escape is (vendor in BACKSLASH_VENDORS), (
        f"{vendor} would emit the wrong quote escaping for its engine"
    )


@pytest.mark.parametrize("vendor", sorted(VENDORS))
def test_an_apostrophe_is_escaped_rather_than_dropped(vendor: str) -> None:
    """The specific value that was corrupted, per vendor."""
    rendered = _lit("Alex O'Brien", backslash_escape=_SPECS[vendor].backslash_escape)
    expected = "'Alex O\\'Brien'" if _SPECS[vendor].backslash_escape else "'Alex O''Brien'"
    assert rendered == expected, f"{vendor}: {rendered}"


def test_a_backslash_is_escaped_before_the_quote() -> None:
    """Order matters: escape backslashes first or they consume the quote escape."""
    assert _lit("a\\'b", backslash_escape=True) == "'a\\\\\\'b'"


def test_an_oracle_schema_is_a_user_the_tests_can_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oracle has no CREATE SCHEMA: the seed creates a user, and grants the reader.

    One table stands in for the commerce seed, which is generated rather than
    committed (``scripts/build_demo_duckdb.py``).
    """
    columns = [("date", "DATE"), ("ym", "VARCHAR")]
    source = {"calendar": {"columns": columns, "rows": [(date(2024, 3, 1), "2024-03")]}}
    monkeypatch.setattr(_seed, "get_source", lambda: source)

    seed_plan = _seed.plan("oracle", grant_user="obsl")
    assert seed_plan.ddl == [
        'DROP USER IF EXISTS "orionbelt_1" CASCADE',
        'CREATE USER "orionbelt_1" NO AUTHENTICATION QUOTA UNLIMITED ON USERS',
        'CREATE TABLE "orionbelt_1"."calendar" ("date" DATE, "ym" VARCHAR2(4000))',
    ]
    assert seed_plan.grants == ['GRANT SELECT ANY TABLE ON SCHEMA "orionbelt_1" TO obsl']
    # A plain string would reach a DATE through the session's date format.
    assert seed_plan.dml == [
        "INSERT INTO \"orionbelt_1\".\"calendar\" VALUES (DATE '2024-03-01', '2024-03')"
    ]
