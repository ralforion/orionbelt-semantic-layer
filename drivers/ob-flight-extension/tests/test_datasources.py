# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Data sources are configured by name, so one server can reach two databases of a kind.

Connections were global per dialect: one ``POSTGRES_HOST``, one pool, so a
server could not serve a CRM and a shop database both on Postgres. Named
sources are declared in the environment and read the dialect's variables
behind a ``DB_<NAME>_`` prefix. Ported from OrionBelt Analytics'
``test_named_databases.py``; the rules are the same so one ``.env`` serves both.
"""

from __future__ import annotations

import math
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ob_flight import db_router
from ob_flight.datasources import (
    DataSource,
    DataSourceConfigError,
    DataSourceNotFoundError,
    configured_datasources,
    env_key,
    find_datasource,
    implicit_datasource,
)

SHOPS = {
    "OBSL_DATABASES": "shop-eu, shop-us",
    "DB_SHOP_EU_TYPE": "mysql",
    "DB_SHOP_EU_DESCRIPTION": "EU web shop",
    "DB_SHOP_EU_MYSQL_HOST": "eu.shop.internal",
    "DB_SHOP_US_TYPE": "mysql",
    "DB_SHOP_US_MYSQL_HOST": "us.shop.internal",
    "DB_SHOP_US_MYSQL_DATABASE": "shop_us",
    # Shared by both: the reporting user and the default database.
    "MYSQL_HOST": "shared.internal",
    "MYSQL_USER": "reporting",
    "MYSQL_PASSWORD": "s3cret-pw",
    "MYSQL_DATABASE": "shop",
}


class TestTheRegistry:
    def test_named_sources_come_in_the_order_listed(self) -> None:
        assert [s.name for s in configured_datasources(SHOPS)] == ["shop-eu", "shop-us"]

    def test_a_setting_falls_back_to_the_unprefixed_variable(self) -> None:
        eu, us = configured_datasources(SHOPS)

        assert eu.credentials() == {
            "host": "eu.shop.internal",
            "database": "shop",
            "user": "reporting",
            "password": "s3cret-pw",
        }
        assert us.credentials()["database"] == "shop_us"
        assert eu.getenv("MYSQL_PORT") is None

    def test_a_description_never_shows_credentials_or_hosts(self) -> None:
        described = [s.describe() for s in configured_datasources(SHOPS)]

        assert described == [
            {
                "name": "shop-eu",
                "dialect": "mysql",
                "description": "EU web shop",
                "database": "shop",
            },
            {"name": "shop-us", "dialect": "mysql", "database": "shop_us"},
        ]
        for leaked in ("s3cret-pw", "reporting", "shop.internal", "shared.internal"):
            assert leaked not in str(described)

    def test_a_dialect_configured_without_a_name_is_still_listed(self) -> None:
        (source,) = configured_datasources({"POSTGRES_HOST": "db", "POSTGRES_DBNAME": "crm"})

        assert (source.name, source.dialect, source.named) == ("postgres", "postgres", False)
        assert source.describe() == {"name": "postgres", "dialect": "postgres", "dbname": "crm"}

    @pytest.mark.parametrize(
        ("env", "target"),
        [
            ({"ORACLE_HOST": "ora.internal", "ORACLE_SERVICE_NAME": "SALESPDB"}, "SALESPDB"),
            # A DSN may carry a host, which is never shown.
            ({"ORACLE_DSN": "ora.internal:1521/SALESPDB"}, None),
        ],
        ids=["host", "dsn"],
    )
    def test_oracle_is_configured_by_a_host_or_a_dsn(
        self, env: dict[str, str], target: str | None
    ) -> None:
        (source,) = configured_datasources({**env, "ORACLE_PASSWORD": "s3cret-pw"})

        assert source.describe().get("service_name") == target
        assert "ora.internal" not in str(source.describe())

    def test_once_a_dialect_has_named_sources_its_variables_are_only_defaults(self) -> None:
        sources = configured_datasources({**SHOPS, "POSTGRES_HOST": "crm.internal"})

        assert [s.name for s in sources] == ["shop-eu", "shop-us", "postgres"]

    def test_nothing_configured_lists_nothing(self) -> None:
        assert configured_datasources({}) == []

    def test_names_match_the_way_people_write_them(self) -> None:
        sources = configured_datasources(SHOPS)

        for spoken in ("shop-eu", "Shop EU", "SHOP_EU"):
            assert find_datasource(spoken, sources).name == "shop-eu"
        with pytest.raises(DataSourceNotFoundError, match="Configured data sources: shop-eu"):
            find_datasource("crm", sources)

    def test_the_variable_prefix_is_derived_from_the_name(self) -> None:
        assert env_key("shop-eu") == "SHOP_EU"
        assert env_key("Sales EU / gold") == "SALES_EU_GOLD"
        (source,) = configured_datasources(
            {"OBSL_DATABASES": "shop-eu", "DB_SHOP_EU_TYPE": "mysql"}
        )
        assert source.prefix == "DB_SHOP_EU_"

    def test_the_analytics_type_spelling_is_accepted(self) -> None:
        env = {"OBSL_DATABASES": "crm", "DB_CRM_TYPE": "PostgreSQL"}

        assert configured_datasources(env)[0].dialect == "postgres"

    @pytest.mark.parametrize(
        ("env", "message"),
        [
            ({"OBSL_DATABASES": "hr"}, "has no type"),
            ({"OBSL_DATABASES": "hr", "DB_HR_TYPE": "sqlserver"}, "unsupported type 'sqlserver'"),
            ({"OBSL_DATABASES": "hr,HR", "DB_HR_TYPE": "duckdb"}, "appears twice"),
            (
                {"OBSL_DATABASES": "sales.eu,sales/eu", "DB_SALES_EU_TYPE": "duckdb"},
                "would both read DB_SALES_EU_",
            ),
            ({"OBSL_DATABASES": "--"}, "no letters or digits"),
        ],
    )
    def test_a_broken_declaration_is_reported(self, env: dict[str, str], message: str) -> None:
        with pytest.raises(DataSourceConfigError, match=message):
            configured_datasources(env)


class TestSnowflakeSignIn:
    """Snowflake signs in with a key pair or a password; a source's own
    variables decide which, as they decide an endpoint."""

    SHARED_KEY = {
        "OBSL_DATABASES": "sales",
        "DB_SALES_TYPE": "snowflake",
        "DB_SALES_SNOWFLAKE_ACCOUNT": "xy12345",
        "DB_SALES_SNOWFLAKE_USER": "svc_sales",
    }

    def test_a_source_signing_in_as_the_user_is_not_refused_for_the_services(
        self,
    ) -> None:
        """The user's token says who connects, so a shared key file and
        password, which would conflict for a service sign-in, are both unused."""
        env = {
            "OBSL_DATABASES": "sso",
            "DB_SSO_TYPE": "snowflake",
            "DB_SSO_AUTH": "user",
            "DB_SSO_OAUTH_EXCHANGE": "token_exchange",
            "DB_SSO_OAUTH_SCOPE": "session:role-any",
            "SNOWFLAKE_ACCOUNT": "xy12345",
            "SNOWFLAKE_PASSWORD": "svc-pw",
            "SNOWFLAKE_PRIVATE_KEY_FILE": "/secrets/svc.p8",
        }
        (source,) = configured_datasources(env)

        unused, conflict = source.sign_in()
        assert conflict is None
        assert {"SNOWFLAKE_PASSWORD", "SNOWFLAKE_PRIVATE_KEY_FILE"} <= unused
        credentials = source.credentials()
        assert not {"password", "private_key_file", "private_key_file_pwd"} & credentials.keys()

    def test_a_shared_key_never_replaces_a_sources_own_password(self) -> None:
        """The connector takes a key over a password, so the shared key had
        been how a source with its own password signed in."""
        env = {
            **self.SHARED_KEY,
            "DB_SALES_SNOWFLAKE_PASSWORD": "sales-pw",
            "SNOWFLAKE_PRIVATE_KEY_FILE": "/secrets/shared.p8",
            "SNOWFLAKE_PRIVATE_KEY_FILE_PWD": "shared-phrase",
        }
        (source,) = configured_datasources(env)

        credentials = source.credentials()
        assert credentials["password"] == "sales-pw"
        assert "private_key_file" not in credentials
        assert "private_key_file_pwd" not in credentials

    def test_a_sources_own_key_replaces_a_shared_password(self) -> None:
        env = {
            **self.SHARED_KEY,
            "DB_SALES_SNOWFLAKE_PRIVATE_KEY_FILE": "/secrets/sales.p8",
            "SNOWFLAKE_PASSWORD": "shared-pw",
        }
        (source,) = configured_datasources(env)

        credentials = source.credentials()
        assert credentials["private_key_file"] == "/secrets/sales.p8"
        assert "password" not in credentials

    def test_a_shared_passphrase_goes_with_a_sources_own_key(self) -> None:
        """Within the form chosen, an unset variable falls back as ever."""
        env = {
            **self.SHARED_KEY,
            "DB_SALES_SNOWFLAKE_PRIVATE_KEY_FILE": "/secrets/sales.p8",
            "SNOWFLAKE_PRIVATE_KEY_FILE_PWD": "shared-phrase",
        }
        (source,) = configured_datasources(env)

        assert source.credentials()["private_key_file_pwd"] == "shared-phrase"

    def test_sql_server_signs_in_one_way(self) -> None:
        """A source's own user and password replace a shared Entra sign-in, and
        its own Entra sign-in a shared password."""
        env = {
            "OBSL_DATABASES": "sales,hr",
            "DB_SALES_TYPE": "mssql",
            "DB_SALES_MSSQL_USER": "sales",
            "DB_SALES_MSSQL_PASSWORD": "sales-pw",
            "DB_HR_TYPE": "mssql",
            "DB_HR_MSSQL_CLIENT_ID": "hr-app",
            "MSSQL_HOST": "s",
            "MSSQL_ENTRA_AUTH": "managed_identity",
        }
        sales, hr = configured_datasources(env)
        assert sales.credentials() == {"host": "s", "user": "sales", "password": "sales-pw"}
        assert hr.credentials() == {
            "host": "s",
            "entra_auth": "managed_identity",
            "client_id": "hr-app",
        }
        assert sales.fingerprint() != hr.fingerprint()

    @pytest.mark.parametrize(
        ("shared", "own", "used"),
        [
            ("service_principal", {"ENTRA_AUTH": "managed_identity"}, {}),
            ("service_principal", {"ENTRA_AUTH": "cli"}, {}),
            ("service_principal", {"ENTRA_AUTH": "default"}, {}),
            (
                "service_principal",
                {"ENTRA_AUTH": "managed_identity", "CLIENT_ID": "hr"},
                {"client_id": "hr"},
            ),
            (
                "service_principal",
                {"ENTRA_AUTH": "service_principal", "CLIENT_ID": "hr"},
                {"tenant_id": "t", "client_id": "hr", "client_secret": "s"},
            ),
            ("managed_identity", {"ENTRA_AUTH": "managed_identity"}, {"client_id": "c"}),
            (None, {"ENTRA_AUTH": "managed_identity"}, {"client_id": "c"}),
            (
                "managed_identity",
                {"ENTRA_AUTH": "service_principal"},
                {"tenant_id": "t", "client_secret": "s"},
            ),
            # Its own setting that does not fit is kept, for the driver to refuse.
            (
                "service_principal",
                {"ENTRA_AUTH": "cli", "TENANT_ID": "hr"},
                {"tenant_id": "hr"},
            ),
        ],
    )
    def test_shared_entra_settings_of_another_way_are_not_used(
        self, shared: str | None, own: dict[str, str], used: dict[str, str]
    ) -> None:
        env = {
            "OBSL_DATABASES": "hr",
            "DB_HR_TYPE": "mssql",
            **({"MSSQL_ENTRA_AUTH": shared} if shared else {}),
            "MSSQL_TENANT_ID": "t",
            "MSSQL_CLIENT_ID": "c",
            "MSSQL_CLIENT_SECRET": "s",
            **{f"DB_HR_MSSQL_{name}": value for name, value in own.items()},
        }
        (hr,) = configured_datasources(env)
        assert hr.credentials() == {"entra_auth": own["ENTRA_AUTH"], **used}

    def test_sql_server_set_up_both_ways_is_refused(self) -> None:
        both = implicit_datasource("mssql", {"MSSQL_ENTRA_AUTH": "cli", "MSSQL_USER": "me"})
        with pytest.raises(DataSourceConfigError, match="MSSQL_ENTRA_AUTH and MSSQL_USER"):
            both.credentials()

    @pytest.mark.parametrize(
        ("env", "named"),
        [
            (
                {"SNOWFLAKE_PRIVATE_KEY_FILE": "/k.p8", "SNOWFLAKE_PASSWORD": "pw"},
                "SNOWFLAKE_PRIVATE_KEY_FILE and SNOWFLAKE_PASSWORD",
            ),
        ],
    )
    def test_both_where_the_choice_is_made_are_refused(
        self, env: dict[str, str], named: str
    ) -> None:
        source = implicit_datasource("snowflake", {"SNOWFLAKE_ACCOUNT": "xy12345", **env})

        with pytest.raises(DataSourceConfigError, match=f"{named}, which each say how it signs in"):
            source.credentials()


class TestOracleEndpoint:
    """ORACLE_DSN says where the database is in place of host, port and
    service name; a source's own variables decide which way it is said."""

    def test_a_shared_dsn_never_replaces_a_sources_own_host(self) -> None:
        """The driver takes a DSN over a host, so the shared one had been the
        database a source naming its own was connected to."""
        env = {
            "OBSL_DATABASES": "reports",
            "DB_REPORTS_TYPE": "oracle",
            "DB_REPORTS_ORACLE_HOST": "reports.internal",
            "DB_REPORTS_ORACLE_SERVICE_NAME": "REPORTSPDB",
            "ORACLE_DSN": "shared.internal:1521/SHAREDPDB",
            "ORACLE_USER": "reporting",
        }
        (source,) = configured_datasources(env)

        assert source.credentials() == {
            "host": "reports.internal",
            "service_name": "REPORTSPDB",
            "user": "reporting",
        }
        assert source.describe()["service_name"] == "REPORTSPDB"

    def test_a_sources_own_service_name_shares_the_host_but_not_the_dsn(self) -> None:
        env = {
            "OBSL_DATABASES": "reports",
            "DB_REPORTS_TYPE": "oracle",
            "DB_REPORTS_ORACLE_SERVICE_NAME": "REPORTSPDB",
            "ORACLE_HOST": "ora.internal",
            "ORACLE_PORT": "1522",
        }
        (source,) = configured_datasources(env)

        assert source.credentials() == {
            "host": "ora.internal",
            "port": 1522,
            "service_name": "REPORTSPDB",
        }

    def test_a_sources_own_dsn_replaces_a_shared_host_and_service(self) -> None:
        env = {
            "OBSL_DATABASES": "reports",
            "DB_REPORTS_TYPE": "oracle",
            "DB_REPORTS_ORACLE_DSN": "reports.internal/REPORTSPDB",
            "ORACLE_HOST": "ora.internal",
            "ORACLE_SERVICE_NAME": "SHAREDPDB",
        }
        (source,) = configured_datasources(env)

        assert source.credentials() == {"dsn": "reports.internal/REPORTSPDB"}
        assert "service_name" not in source.describe()

    @pytest.mark.parametrize(
        ("env", "named"),
        [
            ({"ORACLE_DSN": "a/B", "ORACLE_HOST": "h"}, "ORACLE_DSN and ORACLE_HOST"),
            (
                {
                    "OBSL_DATABASES": "reports",
                    "DB_REPORTS_TYPE": "oracle",
                    "DB_REPORTS_ORACLE_DSN": "a/B",
                    "DB_REPORTS_ORACLE_SERVICE_NAME": "C",
                },
                "DB_REPORTS_ORACLE_DSN and DB_REPORTS_ORACLE_SERVICE_NAME",
            ),
        ],
        ids=["shared", "a source's own"],
    )
    def test_both_ways_in_one_place_are_refused_on_connecting(
        self, env: dict[str, str], named: str
    ) -> None:
        (source,) = configured_datasources(env)

        assert len(source.fingerprint()) == 16
        with pytest.raises(DataSourceConfigError, match=f"sets {named}, which each say"):
            source.credentials()

    @pytest.mark.parametrize("first", ["valid", "invalid"])
    def test_a_source_set_up_two_ways_never_shares_a_valid_ones_pool(self, first: str) -> None:
        """Without the host its fingerprint was the valid source's: queried
        second it took that one's pooled connection, queried first it left
        its settings in the pool the valid one then connected from."""
        env = {
            "OBSL_DATABASES": "valid,invalid",
            "DB_VALID_TYPE": "oracle",
            "DB_VALID_ORACLE_DSN": "ora.internal/PDB",
            "DB_INVALID_TYPE": "oracle",
            "DB_INVALID_ORACLE_DSN": "ora.internal/PDB",
            "DB_INVALID_ORACLE_HOST": "elsewhere.internal",
            "ORACLE_USER": "reporting",
        }
        valid, invalid = configured_datasources(env)
        assert valid.fingerprint() != invalid.fingerprint()
        driver = MagicMock()
        db_router.close_all_pools()
        try:
            with patch("importlib.import_module", return_value=driver):
                for source in (valid, invalid) if first == "valid" else (invalid, valid):
                    if source is invalid:
                        with (
                            pytest.raises(DataSourceConfigError, match="DB_INVALID_ORACLE_DSN"),
                            db_router.get_connection(source),
                        ):
                            pass
                    else:
                        with db_router.get_connection(source) as conn:
                            assert conn is driver.connect.return_value
        finally:
            db_router.close_all_pools()
        driver.connect.assert_called_once()
        assert driver.connect.call_args.kwargs["dsn"] == "ora.internal/PDB"
        assert "host" not in driver.connect.call_args.kwargs


class TestSpellings:
    """Both products read one ``.env``: Analytics' variable names work here."""

    @pytest.mark.parametrize(
        ("dialect", "variable", "kwarg"),
        [
            ("postgres", "POSTGRES_DATABASE", "dbname"),
            ("postgres", "POSTGRES_USERNAME", "user"),
            ("mssql", "MSSQL_USERNAME", "user"),
            ("mysql", "MYSQL_USERNAME", "user"),
            ("snowflake", "SNOWFLAKE_USERNAME", "user"),
            ("bigquery", "BIGQUERY_PROJECT_ID", "project"),
            ("bigquery", "BIGQUERY_CREDENTIALS_PATH", "credentials_file"),
            ("duckdb", "DUCKDB_DATABASE_PATH", "database"),
        ],
    )
    def test_an_analytics_spelling_supplies_the_setting(
        self, dialect: str, variable: str, kwarg: str
    ) -> None:
        assert implicit_datasource(dialect, {variable: "x"}).credentials()[kwarg] == "x"

    def test_a_snowflake_key_pair_is_passed_on(self) -> None:
        """A service user (``TYPE = SERVICE``) signs in with a key pair, not a password."""
        env = {
            "SNOWFLAKE_ACCOUNT": "xy12345",
            "SNOWFLAKE_PRIVATE_KEY_FILE": "/secrets/svc.p8",
            "SNOWFLAKE_PRIVATE_KEY_FILE_PWD": "phrase",
        }
        credentials = implicit_datasource("snowflake", env).credentials()
        assert credentials["private_key_file"] == "/secrets/svc.p8"
        assert credentials["private_key_file_pwd"] == "phrase"
        assert "password" not in credentials

    def test_the_canonical_spelling_wins(self) -> None:
        env = {"POSTGRES_DBNAME": "canonical", "POSTGRES_DATABASE": "alias"}

        assert implicit_datasource("postgres", env).credentials()["dbname"] == "canonical"

    def test_a_sources_own_alias_wins_over_a_shared_canonical(self) -> None:
        env = {
            "OBSL_DATABASES": "crm",
            "DB_CRM_TYPE": "postgres",
            "DB_CRM_POSTGRES_DATABASE": "crm",
            "POSTGRES_DBNAME": "shared",
        }

        assert configured_datasources(env)[0].credentials()["dbname"] == "crm"


class TestIdentity:
    """A pool and, later, a cache entry belong to who connects to what."""

    def test_two_names_for_one_target_share_a_fingerprint(self) -> None:
        env = {
            "OBSL_DATABASES": "a,b",
            "DB_A_TYPE": "postgres",
            "DB_B_TYPE": "postgres",
            "POSTGRES_HOST": "db",
            "POSTGRES_PASSWORD": "pw",
        }
        a, b = configured_datasources(env)

        assert a.fingerprint() == b.fingerprint()

    def test_a_changed_password_is_a_different_identity(self) -> None:
        before = implicit_datasource("postgres", {"POSTGRES_HOST": "db", "POSTGRES_PASSWORD": "1"})
        after = implicit_datasource("postgres", {"POSTGRES_HOST": "db", "POSTGRES_PASSWORD": "2"})

        assert before.fingerprint() != after.fingerprint()

    def test_the_same_settings_on_another_dialect_differ(self) -> None:
        env = {"MYSQL_HOST": "db", "POSTGRES_HOST": "db"}

        assert (
            implicit_datasource("mysql", env).fingerprint()
            != implicit_datasource("postgres", env).fingerprint()
        )

    def test_a_key_files_content_counts(self, tmp_path: Any) -> None:
        key = tmp_path / "key.json"
        key.write_text('{"client_email": "a@x"}')
        source = implicit_datasource("bigquery", {"BIGQUERY_CREDENTIALS_FILE": str(key)})
        before = source.fingerprint()
        key.write_text('{"client_email": "b@x"}')

        assert source.fingerprint() != before

    def test_a_port_that_is_not_a_number_is_left_to_connect(self) -> None:
        """The fingerprint hashes it as written, so a cache key can still be
        built; connecting reports it, as a structured execution error."""
        source = implicit_datasource("postgres", {"POSTGRES_HOST": "db", "POSTGRES_PORT": "x"})

        assert len(source.fingerprint()) == 16
        with pytest.raises(ValueError, match="invalid literal"):
            source.credentials()

    def test_a_snowflake_keys_content_counts(self, tmp_path: Any) -> None:
        """A key replaced in place is another login: pooled connections and
        cached rows of the old one are not handed to it."""
        key = tmp_path / "svc.p8"
        key.write_text("first key")
        env = {"SNOWFLAKE_ACCOUNT": "xy12345", "SNOWFLAKE_PRIVATE_KEY_FILE": str(key)}
        source = implicit_datasource("snowflake", env)
        before = source.fingerprint()
        key.write_text("rotated key")

        assert source.fingerprint() != before

    def test_the_fingerprint_shows_no_secret(self) -> None:
        source = implicit_datasource("postgres", {"POSTGRES_PASSWORD": "s3cret-pw"})

        assert len(source.fingerprint()) == 16
        assert "s3cret" not in source.fingerprint()
        assert "s3cret" not in repr(source)

    def test_a_source_keeps_its_own_pool_size(self) -> None:
        env = {"OBSL_DATABASES": "big", "DB_BIG_TYPE": "mysql", "DB_BIG_POOL_SIZE": "20"}

        assert configured_datasources(env)[0].pool_size() == 20
        assert implicit_datasource("mysql", {"DB_POOL_SIZE": "3"}).pool_size() == 3
        assert implicit_datasource("mysql", {}).pool_size() == 5


class TestPinnedKeyFiles:
    """A snapshot reads its key files once: its fingerprint hashes that
    content, and its connection signs in with it. A key file replaced while
    a query runs, with another account's key (and back), changes neither."""

    A = b'{"client_email": "a@x"}'
    B = b'{"client_email": "b@x"}'

    @staticmethod
    def _bigquery(key: Any) -> DataSource:
        return implicit_datasource(
            "bigquery", {"BIGQUERY_PROJECT": "p", "BIGQUERY_CREDENTIALS_FILE": str(key)}
        )

    def test_a_snapshot_signs_in_with_the_key_it_hashed(self, tmp_path: Any) -> None:
        key = tmp_path / "sa.json"
        key.write_bytes(self.A)
        live = self._bigquery(key)
        pinned = live.snapshot()
        keyed = pinned.fingerprint()
        # The same identity as before snapshots pinned: no cache key changes.
        assert keyed == live.fingerprint()

        key.write_bytes(self.B)

        assert pinned.fingerprint() == keyed
        assert live.fingerprint() != keyed
        creds = pinned.credentials()
        assert creds["credentials_json"] == self.A
        assert "credentials_file" not in creds
        assert live.credentials()["credentials_file"] == str(key)

    def test_a_snapshots_snapshot_keeps_what_it_read(self, tmp_path: Any) -> None:
        key = tmp_path / "sa.json"
        key.write_bytes(self.A)
        pinned = self._bigquery(key).snapshot()
        key.write_bytes(self.B)

        assert pinned.snapshot() is pinned

    def test_a_snowflake_key_is_handed_over_with_its_passphrase(self, tmp_path: Any) -> None:
        key = tmp_path / "svc.p8"
        key.write_bytes(b"PEM A")
        env = {
            "SNOWFLAKE_ACCOUNT": "xy12345",
            "SNOWFLAKE_USER": "svc",
            "SNOWFLAKE_PRIVATE_KEY_FILE": str(key),
            "SNOWFLAKE_PRIVATE_KEY_FILE_PWD": "phrase",
        }
        pinned = implicit_datasource("snowflake", env).snapshot()
        key.write_bytes(b"PEM B")

        creds = pinned.credentials()
        assert creds["private_key_pem"] == b"PEM A"
        assert creds["private_key_file_pwd"] == "phrase"
        assert "private_key_file" not in creds

    def test_an_overridden_key_file_hands_over_no_content(self, tmp_path: Any) -> None:
        """Signing in as the caller drops the service's key (``user_login``):
        its content is not handed over in its place."""
        key = tmp_path / "svc.p8"
        key.write_bytes(b"PEM A")
        env = {"SNOWFLAKE_ACCOUNT": "xy12345", "SNOWFLAKE_PRIVATE_KEY_FILE": str(key)}
        pinned = implicit_datasource("snowflake", env).snapshot()

        creds = pinned.credentials(private_key_file=None, private_key_file_pwd=None)
        assert creds["private_key_file"] is None
        assert "private_key_pem" not in creds

    def test_a_key_file_it_could_not_read_is_not_read_later(self, tmp_path: Any) -> None:
        """By then it may hold another account's key."""
        key = tmp_path / "sa.json"
        pinned = self._bigquery(key).snapshot()
        keyed = pinned.fingerprint()
        key.write_bytes(self.B)

        assert pinned.fingerprint() == keyed
        with pytest.raises(DataSourceConfigError, match="could not be read"):
            pinned.credentials()


@pytest.fixture
def fresh_pools() -> Any:
    db_router.close_all_pools()
    yield
    db_router.close_all_pools()


class TestPools:
    def test_a_dialect_name_still_means_its_implicit_source(
        self, monkeypatch: pytest.MonkeyPatch, fresh_pools: None
    ) -> None:
        monkeypatch.setenv("POSTGRES_HOST", "db.example.com")
        module = MagicMock()
        with (
            patch("importlib.import_module", return_value=module),
            db_router.get_connection("postgres"),
        ):
            pass

        assert module.connect.call_args.kwargs["host"] == "db.example.com"

    def test_a_named_source_connects_with_its_own_settings(self, fresh_pools: None) -> None:
        eu, us = configured_datasources(SHOPS)
        module = MagicMock()
        with patch("importlib.import_module", return_value=module):
            with db_router.get_connection(eu):
                pass
            with db_router.get_connection(us):
                pass

        hosts = [c.kwargs["host"] for c in module.connect.call_args_list]
        assert hosts == ["eu.shop.internal", "us.shop.internal"]

    def test_a_pool_connects_with_the_key_its_query_was_keyed_by(
        self, tmp_path: Any, fresh_pools: None
    ) -> None:
        key = tmp_path / "sa.json"
        key.write_bytes(b'{"client_email": "a@x"}')
        env = {"BIGQUERY_PROJECT": "p", "BIGQUERY_CREDENTIALS_FILE": str(key)}
        pinned = implicit_datasource("bigquery", env).snapshot()
        key.write_bytes(b'{"client_email": "b@x"}')
        module = MagicMock()
        with (
            patch("importlib.import_module", return_value=module),
            db_router.get_connection(pinned),
        ):
            pass

        assert module.connect.call_args.kwargs["credentials_json"] == b'{"client_email": "a@x"}'

    def test_one_target_under_two_names_reuses_the_connection(self, fresh_pools: None) -> None:
        env = {"OBSL_DATABASES": "a,b", "DB_A_TYPE": "mysql", "DB_B_TYPE": "mysql"}
        a, b = configured_datasources({**env, "MYSQL_HOST": "db"})
        module = MagicMock()
        with patch("importlib.import_module", return_value=module):
            with db_router.get_connection(a):
                pass
            with db_router.get_connection(b):
                pass

        assert module.connect.call_count == 1


class TestIdleConnections:
    """An open connection keeps a serverless Azure SQL database from pausing."""

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        now = [1000.0]
        monkeypatch.setattr(db_router.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(db_router, "_start_sweeper", lambda: None)
        return now

    def _use(self, source: DataSource, module: MagicMock) -> None:
        with (
            patch("importlib.import_module", return_value=module),
            db_router.get_connection(source),
        ):
            pass

    def test_the_limit_is_read_per_source(self) -> None:
        assert implicit_datasource("mssql", {}).connection_idle_seconds() == 300
        assert implicit_datasource("postgres", {}).connection_idle_seconds() == math.inf
        env = {
            "OBSL_DATABASES": "a,b",
            "DB_A_TYPE": "mssql",
            "DB_B_TYPE": "mysql",
            "DB_A_CONNECTION_IDLE_SECONDS": "60",
            "DB_CONNECTION_IDLE_SECONDS": "900",
        }
        assert [s.connection_idle_seconds() for s in configured_datasources(env)] == [60, 900]

    def test_one_idle_too_long_is_closed_not_used(
        self, clock: list[float], fresh_pools: None
    ) -> None:
        source, module = implicit_datasource("mssql", {"MSSQL_HOST": "s"}), MagicMock()
        self._use(source, module)
        clock[0] += 299
        self._use(source, module)
        assert module.connect.call_count == 1

        clock[0] += 300
        self._use(source, module)
        assert module.connect.call_count == 2
        module.connect.return_value.close.assert_called_once()

    def test_the_sweep_closes_it_without_another_query(
        self, clock: list[float], fresh_pools: None
    ) -> None:
        sql_server, postgres = MagicMock(), MagicMock()
        self._use(implicit_datasource("mssql", {"MSSQL_HOST": "s"}), sql_server)
        self._use(implicit_datasource("postgres", {"POSTGRES_HOST": "p"}), postgres)
        clock[0] += 299
        db_router.sweep_idle_connections()
        sql_server.connect.return_value.close.assert_not_called()

        clock[0] += 1
        db_router.sweep_idle_connections()
        sql_server.connect.return_value.close.assert_called_once()
        postgres.connect.return_value.close.assert_not_called()

    @pytest.mark.parametrize("keeps_first", [True, False])
    def test_two_names_of_one_pool_keep_their_own_limits(
        self, clock: list[float], fresh_pools: None, keeps_first: bool
    ) -> None:
        env = {
            "OBSL_DATABASES": "keeps,none",
            "DB_KEEPS_TYPE": "mssql",
            "DB_NONE_TYPE": "mssql",
            "DB_NONE_CONNECTION_IDLE_SECONDS": "0",
            "MSSQL_HOST": "s",
        }
        keeps, none = configured_datasources(env)
        module = MagicMock()
        module.connect.side_effect = lambda **_: MagicMock()
        for source in (keeps, none) if keeps_first else (none, keeps):
            self._use(source, module)
        assert module.connect.call_count == 2  # neither took the other's

        self._use(keeps, module)
        assert module.connect.call_count == 2
        self._use(none, module)
        assert module.connect.call_count == 3

    def test_zero_keeps_none(self, clock: list[float], fresh_pools: None) -> None:
        env = {"MSSQL_HOST": "s", "DB_CONNECTION_IDLE_SECONDS": "0"}
        source, module = implicit_datasource("mssql", env), MagicMock()
        self._use(source, module)
        module.connect.return_value.close.assert_called_once()


class TestTwoDuckDBFiles:
    """Two files of one dialect, each its own source: the case the old router could not serve."""

    def test_each_source_reads_its_own_file(self, tmp_path: Any, fresh_pools: None) -> None:
        duckdb = pytest.importorskip("duckdb")
        pytest.importorskip("ob_duckdb")
        for name in ("eu", "us"):
            con = duckdb.connect(str(tmp_path / f"{name}.duckdb"))
            con.execute(f"CREATE TABLE shop AS SELECT '{name}' AS region")
            con.close()
        env = {
            "OBSL_DATABASES": "shop-eu,shop-us",
            "DB_SHOP_EU_TYPE": "duckdb",
            "DB_SHOP_EU_DUCKDB_DATABASE": str(tmp_path / "eu.duckdb"),
            "DB_SHOP_US_TYPE": "duckdb",
            "DB_SHOP_US_DUCKDB_DATABASE": str(tmp_path / "us.duckdb"),
        }

        regions = []
        for source in configured_datasources(env):
            assert isinstance(source, DataSource)
            with db_router.get_connection(source) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT region FROM shop")
                regions.append(cursor.fetchall()[0][0])

        assert regions == ["eu", "us"]

    def test_a_shared_pool_keeps_its_settings_when_one_source_moves(
        self, tmp_path: Any, fresh_pools: None
    ) -> None:
        """Two names share a pool while they point at one file. When the first
        moves to another file, the shared pool still serves the second its own
        file, on a new connection too."""
        duckdb = pytest.importorskip("duckdb")
        pytest.importorskip("ob_duckdb")
        for name in ("one", "two"):
            con = duckdb.connect(str(tmp_path / f"{name}.duckdb"))
            con.execute(f"CREATE TABLE shop AS SELECT '{name}' AS region")
            con.close()
        env = {
            "OBSL_DATABASES": "a,b",
            "DB_A_TYPE": "duckdb",
            "DB_B_TYPE": "duckdb",
            "DUCKDB_DATABASE": str(tmp_path / "one.duckdb"),
        }
        a, b = configured_datasources(env)
        with db_router.get_connection(a):
            pass  # the shared pool is created from a's settings
        env["DB_A_DUCKDB_DATABASE"] = str(tmp_path / "two.duckdb")

        regions = []
        with db_router.get_connection(b) as first, db_router.get_connection(b) as second:
            for conn in (first, second):  # the second is a new connection
                cursor = conn.cursor()
                cursor.execute("SELECT region FROM shop")
                regions.append(cursor.fetchall()[0][0])

        assert regions == ["one", "one"]


def limited(name: str, limit: int, timeout: float = 5.0) -> DataSource:
    """A named MySQL source allowing ``limit`` connections in use at once."""
    upper = name.upper()
    env = {
        "OBSL_DATABASES": name,
        f"DB_{upper}_TYPE": "mysql",
        f"DB_{upper}_MYSQL_HOST": f"{name}.internal",
        f"DB_{upper}_MAX_CONNECTIONS": str(limit),
        f"DB_{upper}_ACQUIRE_TIMEOUT_SECONDS": str(timeout),
    }
    return configured_datasources(env)[0]


class TestConnectionLimit:
    """A source's connections in use at once are bounded; past the bound a query
    waits its turn, then is refused by name. The pool used to open a new
    connection whenever none was idle, so N queries meant N connections."""

    def test_the_limit_and_the_wait_are_read_per_source(self) -> None:
        env = {
            "OBSL_DATABASES": "big",
            "DB_BIG_TYPE": "mysql",
            "DB_BIG_MAX_CONNECTIONS": "40",
            "DB_ACQUIRE_TIMEOUT_SECONDS": "2.5",
        }
        big = configured_datasources(env)[0]

        assert (big.max_connections(), big.acquire_timeout_seconds()) == (40, 2.5)
        default = implicit_datasource("mysql", {})
        assert (default.max_connections(), default.acquire_timeout_seconds()) == (10, 30.0)
        assert implicit_datasource("mysql", {"DB_MAX_CONNECTIONS": "0"}).max_connections() == 0

    def test_a_query_past_the_limit_waits_for_a_connection_to_free(self, fresh_pools: None) -> None:
        source = limited("shop", 1)
        held = threading.Event()
        free = threading.Event()
        opened: list[str] = []

        def first() -> None:
            with db_router.get_connection(source):
                opened.append("first")
                held.set()
                free.wait(5)

        def second() -> None:
            with db_router.get_connection(source):
                opened.append("second")

        with patch("importlib.import_module", return_value=MagicMock()):
            one = threading.Thread(target=first)
            one.start()
            held.wait(5)
            two = threading.Thread(target=second)
            two.start()
            two.join(0.2)
            assert opened == ["first"]
            assert two.is_alive()
            free.set()
            one.join(5)
            two.join(5)

        assert opened == ["first", "second"]

    def test_a_query_still_waiting_at_the_timeout_is_refused_by_name(
        self, fresh_pools: None
    ) -> None:
        source = limited("shop", 1, timeout=0.05)
        module = MagicMock()
        with (
            patch("importlib.import_module", return_value=module),
            db_router.get_connection(source),
            pytest.raises(db_router.DataSourceBusyError) as refused,
            db_router.get_connection(source),
        ):
            pass

        assert "[DATA_SOURCE_BUSY] Data source 'shop' has all 1" in str(refused.value)
        assert "DB_SHOP_MAX_CONNECTIONS" in str(refused.value)
        assert module.connect.call_count == 1

    def test_waiting_queries_are_served_in_order_of_arrival(self, fresh_pools: None) -> None:
        slots = db_router.ConnectionPool(limited("shop", 1), max_connections=1).slots
        served: list[int] = []
        slots.acquire()

        def wait(n: int) -> None:
            slots.acquire()
            served.append(n)
            slots.release()

        threads = []
        for n in range(5):
            thread = threading.Thread(target=wait, args=(n,))
            thread.start()
            threads.append(thread)
            # Each in line before the next arrives.
            while len(slots._waiters) <= n:
                threading.Event().wait(0.001)
        slots.release()
        for thread in threads:
            thread.join(5)

        assert served == [0, 1, 2, 3, 4]
        assert slots.in_use == 0

    def test_a_connection_opened_outside_the_pool_counts_too(self, fresh_pools: None) -> None:
        source = limited("shop", 1, timeout=0.05)
        with (
            patch("importlib.import_module", return_value=MagicMock()),
            db_router.connection_slot(source),
            pytest.raises(db_router.DataSourceBusyError),
            db_router.get_connection(source),
        ):
            pass

        with db_router.connection_slot(source):
            pass

    def test_no_limit_when_set_to_zero(self, fresh_pools: None) -> None:
        source = limited("shop", 0, timeout=0.05)
        with patch("importlib.import_module", return_value=MagicMock()):
            with db_router.get_connection(source), db_router.get_connection(source):
                pass

    def test_idle_connections_kept_never_exceed_the_limit(self) -> None:
        pool = db_router.ConnectionPool(limited("shop", 2), max_size=5, max_connections=2)

        assert pool._pool.maxsize == 2
