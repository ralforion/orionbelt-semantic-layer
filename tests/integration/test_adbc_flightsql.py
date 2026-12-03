# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""ADBC conformance harness for the OBSL Flight SQL surface.

Track II-1 of ``design/PLAN_adbc.md``. OBSL implements the Flight SQL
command set, and ADBC's ``flightsql`` driver speaks exactly that — so
"any ADBC application can reach the semantic layer" *should* be true.
Nothing verified it. This harness does, by driving a real
``OBFlightServer`` on an ephemeral port through the real driver.

Deliberately end-to-end: the fixture seeds a genuine DuckDB file and
points ``DUCKDB_DATABASE`` at it, so queries compile *and execute*. A
mocked executor would prove the protocol works while hiding every type
and value question, which is most of what we need answered.

Run with::

    uv run pytest -m adbc_flight

Distinct from the ``adbc`` marker, which means "needs a live PostgreSQL"
(see ``test_adbc_postgres.py``) and belongs to the other ADBC track:
OBSL as a *client*. This file is OBSL as a *server*.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from tests.conftest import SAMPLE_MODEL_YAML

pytestmark = pytest.mark.adbc_flight

MODEL_NAME = "sales"

# Mirrors tests/integration/test_duckdb_execution.py's sample setup: the
# physical tables SAMPLE_MODEL_YAML's dataObjects point at.
_SETUP_SQL = """
CREATE SCHEMA IF NOT EXISTS PUBLIC;
CREATE OR REPLACE TABLE PUBLIC.CUSTOMERS (CUSTOMER_ID VARCHAR, COUNTRY VARCHAR);
INSERT INTO PUBLIC.CUSTOMERS VALUES ('C1', 'US'), ('C2', 'UK');
CREATE OR REPLACE TABLE PUBLIC.ORDERS (ORDER_ID VARCHAR, CUSTOMER_ID VARCHAR, AMOUNT DOUBLE);
INSERT INTO PUBLIC.ORDERS VALUES ('O1', 'C1', 100.0), ('O2', 'C1', 50.0), ('O3', 'C2', 75.0);
"""


# Every RPC the harness server receives, in order. Middleware ``start_call``
# runs once per call, so a test can bracket an operation and prove whether it
# reached the wire at all -- which is the only way to tell a client-side
# refusal from a server-side one. See ``TestStatistics``.
_RPC_CALLS: list[str] = []


def _rpc_counting_factory() -> Any:
    """A middleware factory that records each incoming call and does nothing else."""
    from pyarrow import flight

    class _CountingMiddleware(flight.ServerMiddleware):  # type: ignore[misc]
        pass

    class _CountingFactory(flight.ServerMiddlewareFactory):  # type: ignore[misc]
        def start_call(self, info: Any, headers: dict[str, list[str]]) -> Any:
            _RPC_CALLS.append(str(getattr(info, "method", info)))
            return _CountingMiddleware()

    return _CountingFactory()


@pytest.fixture(scope="module")
def flight_uri(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A live OBFlightServer over a real DuckDB file. Yields its grpc URI."""
    pytest.importorskip("adbc_driver_flightsql", reason="ADBC Flight SQL driver not installed")
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("ob_flight", reason="ob-flight-extension not installed")

    from ob_flight.server import OBFlightServer

    from orionbelt.service.session_manager import SessionManager

    db_path = tmp_path_factory.mktemp("adbc") / "sample.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute(_SETUP_SQL)
    conn.close()

    prev = os.environ.get("DUCKDB_DATABASE")
    os.environ["DUCKDB_DATABASE"] = str(db_path)

    mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999)
    mgr.get_or_create_named(MODEL_NAME).load_model(SAMPLE_MODEL_YAML, dedup=False)

    # Port 0 lets the OS pick a free port, so parallel runs cannot collide.
    server = OBFlightServer(
        "grpc://127.0.0.1:0",
        session_manager=mgr,
        default_dialect="duckdb",
        # ``auth_middleware`` is merged into the server's middleware dict, so
        # it is also the way to add a non-auth observer without touching
        # production code.
        auth_middleware={"rpc-counter": _rpc_counting_factory()},
    )
    thread = threading.Thread(target=server.serve, name="adbc-harness-flight", daemon=True)
    thread.start()
    try:
        yield f"grpc://127.0.0.1:{server.port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        if prev is None:
            os.environ.pop("DUCKDB_DATABASE", None)
        else:
            os.environ["DUCKDB_DATABASE"] = prev


@pytest.fixture
def conn(flight_uri: str) -> Iterator[Any]:
    """An ADBC DB-API connection to the harness server."""
    from adbc_driver_flightsql import dbapi

    connection = dbapi.connect(flight_uri)
    try:
        yield connection
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Connect and negotiate
# ---------------------------------------------------------------------------


class TestConnect:
    def test_handshake(self, conn: Any) -> None:
        """The bare connect must work — everything else is downstream."""
        assert conn is not None

    def test_get_info(self, conn: Any) -> None:
        """ADBC drivers branch on SqlInfo, so it has to answer."""
        info = conn.adbc_get_info()
        assert isinstance(info, dict)
        assert info

    def test_get_table_types(self, conn: Any) -> None:
        """BI tools call this before anything else."""
        types = conn.adbc_get_table_types()
        assert isinstance(types, list)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


class TestCatalog:
    def test_get_objects_lists_the_model(self, conn: Any) -> None:
        """ADBC's depth semantics differ from Flight SQL's filter semantics.

        This is the likeliest mismatch in the whole surface: OBSL answers
        ``CommandGetTables`` with a ``table_name_filter_pattern``, while
        ADBC asks for a depth and expects the nesting to come back whole.
        """
        objects = conn.adbc_get_objects(depth="all").read_all().to_pylist()
        assert objects, "no catalogs returned"
        schemas = [s for cat in objects for s in (cat.get("catalog_db_schemas") or [])]
        assert schemas, f"no db_schemas under catalogs: {objects}"
        names = {s.get("db_schema_name") for s in schemas}
        assert MODEL_NAME in names, f"model schema missing, saw {names}"

    def test_get_objects_exposes_the_virtual_table(self, conn: Any) -> None:
        objects = conn.adbc_get_objects(depth="all").read_all().to_pylist()
        tables = [
            t
            for cat in objects
            for s in (cat.get("catalog_db_schemas") or [])
            for t in (s.get("db_schema_tables") or [])
        ]
        assert tables, "no tables returned at depth=all"
        assert "model" in {t.get("table_name") for t in tables}

    def test_get_objects_columns_are_artefacts(self, conn: Any) -> None:
        """The model relation's columns are the model's artefacts."""
        objects = conn.adbc_get_objects(depth="all").read_all().to_pylist()
        cols: list[str] = [
            c.get("column_name", "")
            for cat in objects
            for s in (cat.get("catalog_db_schemas") or [])
            for t in (s.get("db_schema_tables") or [])
            if t.get("table_name") == "model"
            for c in (t.get("table_columns") or [])
        ]
        assert "Customer Country" in cols, cols
        assert "Total Revenue" in cols, cols

    def test_get_table_schema(self, conn: Any) -> None:
        schema = conn.adbc_get_table_schema("model", db_schema_filter=MODEL_NAME)
        assert "Customer Country" in schema.names
        assert "Total Revenue" in schema.names


# ---------------------------------------------------------------------------
# TLS — Track T-2 of design/PLAN_flight_tls.md
# ---------------------------------------------------------------------------


def _self_signed(tmp: Any) -> tuple[bytes, bytes]:
    """A certificate for localhost / 127.0.0.1, valid for a day."""
    import datetime as dt
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
    )


@pytest.fixture(scope="module")
def tls_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, bytes]]:
    """A Flight server serving ``grpc+tls`` with a self-signed certificate.

    Yields ``(uri, cert_pem)`` - the certificate so a client can be told to
    trust it, which is the whole question a self-signed deployment raises.
    """
    pytest.importorskip("adbc_driver_flightsql", reason="ADBC Flight SQL driver not installed")
    pytest.importorskip("cryptography", reason="cryptography required to mint a test cert")
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("ob_flight", reason="ob-flight-extension not installed")

    from ob_flight.server import OBFlightServer

    from orionbelt.service.session_manager import SessionManager

    tmp = tmp_path_factory.mktemp("flight-tls")
    cert_pem, key_pem = _self_signed(tmp)

    db_path = tmp / "sample.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute(_SETUP_SQL)
    conn.close()

    prev = os.environ.get("DUCKDB_DATABASE")
    os.environ["DUCKDB_DATABASE"] = str(db_path)

    mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999)
    mgr.get_or_create_named(MODEL_NAME).load_model(SAMPLE_MODEL_YAML, dedup=False)

    server = OBFlightServer(
        "grpc+tls://127.0.0.1:0",
        session_manager=mgr,
        default_dialect="duckdb",
        tls_certificates=[(cert_pem, key_pem)],
    )
    thread = threading.Thread(target=server.serve, name="adbc-harness-tls", daemon=True)
    thread.start()
    try:
        # 127.0.0.1, not localhost: on CI that name resolves to ::1 first
        # while the listener binds IPv4, so the client never reaches the
        # server and a "must be refused" test passes for the wrong reason.
        # Both test certificates carry 127.0.0.1 as an IP SAN.
        yield f"grpc+tls://127.0.0.1:{server.port}", cert_pem
    finally:
        server.shutdown()
        thread.join(timeout=5)
        if prev is None:
            os.environ.pop("DUCKDB_DATABASE", None)
        else:
            os.environ["DUCKDB_DATABASE"] = prev


def _mini_pki(tmp: Any) -> dict[str, bytes]:
    """A CA, a server certificate it signs, and a client certificate it signs.

    Mutual TLS cannot be tested with a self-signed certificate: the point is
    that the server validates the client against a CA, so there has to be one.
    """
    import datetime as dt
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = dt.datetime.now(dt.UTC)

    def _name(cn: str) -> Any:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def _pem_key(k: Any) -> bytes:
        return k.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca = (
        x509.CertificateBuilder()
        .subject_name(_name("OBSL Test CA"))
        .issuer_name(_name("OBSL Test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    def _signed(cn: str, *, server: bool) -> tuple[bytes, bytes]:
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(cn))
            .issuer_name(ca.subject)
            .public_key(k.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(
                x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]
                ),
                critical=False,
            )
        )
        if server:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("localhost"),
                        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    ]
                ),
                critical=False,
            )
        crt = builder.sign(ca_key, hashes.SHA256())
        return crt.public_bytes(serialization.Encoding.PEM), _pem_key(k)

    server_crt, server_key = _signed("localhost", server=True)
    client_crt, client_key = _signed("obsl-client", server=False)
    return {
        "ca": ca.public_bytes(serialization.Encoding.PEM),
        "server_crt": server_crt,
        "server_key": server_key,
        "client_crt": client_crt,
        "client_key": client_key,
    }


@pytest.fixture(scope="module")
def mtls_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """A Flight server that requires a client certificate."""
    pytest.importorskip("adbc_driver_flightsql", reason="ADBC Flight SQL driver not installed")
    pytest.importorskip("cryptography", reason="cryptography required to mint test certs")
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("ob_flight", reason="ob-flight-extension not installed")

    from ob_flight.server import OBFlightServer

    from orionbelt.service.session_manager import SessionManager

    tmp = tmp_path_factory.mktemp("flight-mtls")
    pki = _mini_pki(tmp)

    db_path = tmp / "sample.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute(_SETUP_SQL)
    conn.close()

    prev = os.environ.get("DUCKDB_DATABASE")
    os.environ["DUCKDB_DATABASE"] = str(db_path)

    mgr = SessionManager(ttl_seconds=3600, cleanup_interval=9999)
    mgr.get_or_create_named(MODEL_NAME).load_model(SAMPLE_MODEL_YAML, dedup=False)

    server = OBFlightServer(
        "grpc+tls://127.0.0.1:0",
        session_manager=mgr,
        default_dialect="duckdb",
        tls_certificates=[(pki["server_crt"], pki["server_key"])],
        verify_client=True,
        root_certificates=pki["ca"],
    )
    thread = threading.Thread(target=server.serve, name="adbc-harness-mtls", daemon=True)
    thread.start()
    try:
        yield {"uri": f"grpc+tls://127.0.0.1:{server.port}", **pki}
    finally:
        server.shutdown()
        thread.join(timeout=5)
        if prev is None:
            os.environ.pop("DUCKDB_DATABASE", None)
        else:
            os.environ["DUCKDB_DATABASE"] = prev


class TestMutualTLS:
    """``FLIGHT_TLS_CLIENT_CA`` makes a client certificate mandatory."""

    QUERY = f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}'

    @staticmethod
    def _rows(uri: str, options: dict[str, str]) -> int:
        from adbc_driver_flightsql import dbapi

        connection = dbapi.connect(uri, db_kwargs=options)
        try:
            with connection.cursor() as cur:
                cur.execute(TestMutualTLS.QUERY)
                return int(cur.fetch_arrow_table().num_rows)
        finally:
            connection.close()

    def test_a_client_without_a_certificate_is_refused(self, mtls_server: dict[str, Any]) -> None:
        """Trusting the server is not enough when the server must trust back."""
        with pytest.raises(Exception, match="(?i)certificate|handshake|tls|preface|unavailable"):
            self._rows(
                mtls_server["uri"],
                {"adbc.flight.sql.client_option.tls_root_certs": mtls_server["ca"].decode()},
            )

    def test_a_client_with_a_signed_certificate_is_served(
        self, mtls_server: dict[str, Any]
    ) -> None:
        assert (
            self._rows(
                mtls_server["uri"],
                {
                    "adbc.flight.sql.client_option.tls_root_certs": mtls_server["ca"].decode(),
                    "adbc.flight.sql.client_option.mtls_cert_chain": mtls_server[
                        "client_crt"
                    ].decode(),
                    "adbc.flight.sql.client_option.mtls_private_key": mtls_server[
                        "client_key"
                    ].decode(),
                },
            )
            == 2
        )


class TestTLS:
    """Serving over TLS, and refusing a client that will not check it."""

    QUERY = f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}'

    @staticmethod
    def _rows(uri: str, options: dict[str, str]) -> int:
        from adbc_driver_flightsql import dbapi

        connection = dbapi.connect(uri, db_kwargs=options)
        try:
            with connection.cursor() as cur:
                cur.execute(TestTLS.QUERY)
                return int(cur.fetch_arrow_table().num_rows)
        finally:
            connection.close()

    def test_a_client_trusting_the_cert_is_served(self, tls_server: tuple[str, bytes]) -> None:
        uri, cert_pem = tls_server
        options = {"adbc.flight.sql.client_option.tls_root_certs": cert_pem.decode()}
        assert self._rows(uri, options) == 2

    def test_skip_verify_also_works(self, tls_server: tuple[str, bytes]) -> None:
        """The option a first-time operator reaches for. It has to work, and
        the docs have to be honest that it checks nothing."""
        uri, _ = tls_server
        assert self._rows(uri, {"adbc.flight.sql.client_option.tls_skip_verify": "true"}) == 2

    def test_a_client_that_will_not_trust_it_is_refused(
        self, tls_server: tuple[str, bytes]
    ) -> None:
        """The property that makes TLS worth offering rather than merely
        available: the connection fails rather than quietly downgrading.

        The assertion names the *reason*, not just the failure. A test happy
        with any exception passes when the client cannot reach the server at
        all - which is precisely what happened on CI when this connected to
        ``localhost`` and got ``::1`` while the listener bound IPv4.
        """
        uri, _ = tls_server
        with pytest.raises(Exception) as excinfo:
            self._rows(uri, {})
        message = str(excinfo.value).lower()
        assert "certificate" in message or "handshake" in message, message
        assert "connection refused" not in message, (
            f"the client never reached the server, so nothing about TLS was tested: {message}"
        )


# ---------------------------------------------------------------------------
# Statistics — Track II-4
# ---------------------------------------------------------------------------


class TestStatistics:
    """ADBC 1.1 defines ``GetStatistics``; over Flight SQL nobody can answer it.

    The question was whether OBSL should compute cardinality estimates for
    client planners. It cannot matter either way: Flight SQL carries no
    statistics command, so the ``flightsql`` driver refuses both entrypoints
    in the client, before a request is ever put on the wire. Nothing a server
    implements can reach a caller.

    These assert the refusal rather than skip it. If a future driver starts
    answering, they fail, and that failure is the signal to revisit II-4 --
    the model has the inputs (per-artefact distinct counts, ``dataObject``
    row counts) the moment there is a way to deliver them.
    """

    def test_statistic_names_are_refused_by_the_driver(self, conn: Any) -> None:
        from adbc_driver_manager import NotSupportedError

        # The ADBC C-API entrypoint by name: a server message could not
        # mention it, since no request carrying it is ever built.
        with pytest.raises(
            NotSupportedError, match=r"AdbcConnectionGetStatistic\w*: not supported"
        ):
            conn.adbc_get_statistic_names()

    def test_statistics_are_refused_by_the_driver(self, conn: Any) -> None:
        from adbc_driver_manager import NotSupportedError

        with pytest.raises(
            NotSupportedError, match=r"AdbcConnectionGetStatistic\w*: not supported"
        ):
            conn.adbc_get_statistics(
                catalog_filter="orionbelt",
                db_schema_filter=MODEL_NAME,
                table_name_filter="model",
                approximate=True,
            )

    def test_no_request_reaches_the_server(self, conn: Any) -> None:
        """The distinction the other two rest on: nothing is put on the wire.

        A ``[FlightSQL]`` prefix proves nothing by itself -- the driver stamps
        it on server-originated errors too, so a rejected query surfaces as
        ``UNKNOWN: [FlightSQL] [RAW_SQL_REJECTED] ...``. What separates the
        two is that this call never becomes an RPC: the driver has no Flight
        SQL command to translate it into, so it declines locally.

        The counting middleware sees every call the server receives, so
        bracketing the operation settles it by observation rather than by
        reading the message.
        """
        from adbc_driver_manager import NotSupportedError

        before = len(_RPC_CALLS)
        with pytest.raises(NotSupportedError):
            conn.adbc_get_statistic_names()
        assert _RPC_CALLS[before:] == [], (
            f"statistics reached the server as {_RPC_CALLS[before:]}, so the refusal is "
            "the server's and OBSL could answer it after all"
        )

    def test_a_server_side_failure_looks_different(self, conn: Any) -> None:
        """The contrast, so the two are pinned apart rather than asserted apart.

        A refused query does reach the server, and comes back as a different
        exception class carrying the server's own error code.
        """
        from adbc_driver_manager import NotSupportedError

        before = len(_RPC_CALLS)
        with pytest.raises(Exception) as excinfo, conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {MODEL_NAME}")
            cur.fetch_arrow_table()
        assert not isinstance(excinfo.value, NotSupportedError), str(excinfo.value)
        assert _RPC_CALLS[before:], "the rejected query never reached the server either"


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _fetch(conn: Any, sql: str) -> Any:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return cur.fetch_arrow_table()
    finally:
        cur.close()


class TestExecution:
    def test_obsql_returns_rows(self, conn: Any) -> None:
        """The whole point: a semantic query, executed, as Arrow."""
        table = _fetch(conn, f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}')
        assert table.num_rows == 2
        by_country = {r["Customer Country"]: r["Total Revenue"] for r in table.to_pylist()}
        assert by_country["US"] == pytest.approx(150.0)
        assert by_country["UK"] == pytest.approx(75.0)

    def test_where_is_pushed_into_the_semantic_query(self, conn: Any) -> None:
        table = _fetch(
            conn,
            f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
            "WHERE \"Customer Country\" = 'US'",
        )
        assert table.to_pylist() == [{"Customer Country": "US", "Total Revenue": 150.0}]

    def test_qualified_from_target(self, conn: Any) -> None:
        """A qualified name must resolve to the model, not be rejected.

        ADBC clients and BI tools qualify table names from the catalog
        they just browsed. pgwire needed ``_normalize_for_obsql`` /
        ``_resolve_model_alias`` for exactly this; the Flight
        ``classify_sql`` path has no equivalent, so an unrecognised FROM
        target falls to ``_MODE_REJECTED`` -> ``RAW_SQL_REJECTED``.
        """
        table = _fetch(
            conn,
            f'SELECT "Customer Country", "Total Revenue" FROM "{MODEL_NAME}"."model"',
        )
        assert table.num_rows == 2

    def test_qualified_cast_projection_is_a_data_query(self, conn: Any) -> None:
        """Tableau wraps every dimension in ``CAST(... AS TEXT)``.

        The translator unwraps casts, so a qualified projection of a cast
        artefact is a data query — not a metadata preview.
        """
        table = _fetch(
            conn,
            f'SELECT CAST("Customer Country" AS TEXT) FROM "{MODEL_NAME}"."model"',
        )
        assert table.num_rows == 2
        assert "column_name" not in table.column_names, table.column_names

    def test_qualified_aggregate_projection_is_a_data_query(self, conn: Any) -> None:
        """``SUM(<measure>)`` is a shape the translator folds, not metadata."""
        table = _fetch(conn, f'SELECT SUM("Total Revenue") FROM "{MODEL_NAME}"."model"')
        assert table.num_rows == 1
        assert "column_name" not in table.column_names, table.column_names
        assert list(table.to_pylist()[0].values())[0] == pytest.approx(225.0)

    def test_qualified_unsupported_expression_errors_not_previews(self, conn: Any) -> None:
        """An artefact in a shape the translator rejects must *error*.

        ``LOWER(...)`` is not a shape OBSQL compiles, but the projection
        plainly references a dimension, so answering with column-metadata
        rows would answer a different question. The caller should get the
        translator's specific refusal instead.
        """
        with pytest.raises(Exception, match="(?i)unsupported|reject|translation"):
            _fetch(conn, f'SELECT LOWER("Customer Country") FROM "{MODEL_NAME}"."model"')

    def test_qualified_star_mixed_with_artefact_errors(self, conn: Any) -> None:
        """A star *alongside* an artefact is a data query, so it must error.

        Short-circuiting on the star sent this to the catalog, which
        answered with metadata rows even though the projection plainly
        names a measure. The translator has a precise refusal for
        ``SELECT *``; that is the answer the caller should get.
        """
        with pytest.raises(Exception, match="(?i)unsupported|reject|translation|\\*"):
            _fetch(conn, f'SELECT *, "Total Revenue" FROM "{MODEL_NAME}"."model"')

    @staticmethod
    def _model_columns() -> list[str]:
        from orionbelt.compiler.model_table import model_table_columns
        from orionbelt.parser.loader import TrackedLoader
        from orionbelt.parser.resolver import ReferenceResolver

        raw, source_map = TrackedLoader().load_string(SAMPLE_MODEL_YAML)
        model, _ = ReferenceResolver().resolve(raw, source_map)
        return model_table_columns(model)

    @pytest.mark.parametrize("star", ["*", '"model".*'])
    def test_qualified_star_reads_the_model_table(self, conn: Any, star: str) -> None:
        """``SELECT *`` over ``<model>.model`` returns the announced columns.

        It answered with nine columns of metadata, while the catalog had
        announced the model's own: a client that bound the announced schema
        (DuckDB's ``ATTACH ... (TYPE adbc)``) failed on the count mismatch.
        """
        table = _fetch(conn, f'SELECT {star} FROM "{MODEL_NAME}"."model"')
        assert table.column_names == self._model_columns()
        assert sorted(table.column("Customer Country").to_pylist()) == ["UK", "US"]

    def test_qualified_star_keeps_its_filter(self, conn: Any) -> None:
        table = _fetch(
            conn,
            f'SELECT * FROM "{MODEL_NAME}"."model" WHERE "Customer Country" = \'US\'',
        )
        assert table.column("Customer Country").to_pylist() == ["US"]

    def test_a_zero_row_clause_in_a_comment_is_not_a_probe(self, conn: Any) -> None:
        """The probe is read from the statement: a ``LIMIT 0`` in a comment
        turned a real query into a probe, and it came back empty."""
        table = _fetch(
            conn,
            f'SELECT * FROM "{MODEL_NAME}"."model" /* LIMIT 0 */ WHERE "Customer Country" = \'US\'',
        )
        assert table.column("Customer Country").to_pylist() == ["US"]

    @pytest.mark.parametrize(
        "star",
        [
            '* REPLACE (0 AS "Total Revenue")',
            '* EXCLUDE ("Customer Country")',
            '"model".* EXCLUDE ("Customer Country")',
        ],
    )
    def test_a_decorated_star_is_refused(self, conn: Any, star: str) -> None:
        """Expanding it to the plain column list dropped the modifier: REPLACE
        returned the real revenues, EXCLUDE kept the column."""
        with pytest.raises(Exception, match=r"SELECT \* is not supported|`\*` is not a dimension"):
            _fetch(conn, f'SELECT {star} FROM "{MODEL_NAME}"."model"')

    @pytest.mark.parametrize("clause", ["WHERE 1=0", "LIMIT 0"])
    def test_a_zero_row_probe_returns_the_announced_shape(self, conn: Any, clause: str) -> None:
        table = _fetch(conn, f'SELECT * FROM "{MODEL_NAME}"."model" {clause}')
        assert table.num_rows == 0
        assert table.column_names == self._model_columns()

    @pytest.mark.parametrize("count", ["COUNT(*)", "COUNT(1)"])
    def test_a_row_count_is_refused_with_the_count_measures(self, conn: Any, count: str) -> None:
        """A model has no fixed rows; its counts are measures, and the error
        names them."""
        with pytest.raises(Exception, match='counts rows.*"Order Count"'):
            _fetch(conn, f'SELECT {count} FROM "{MODEL_NAME}"."model"')

    def test_empty_result_keeps_its_schema(self, conn: Any) -> None:
        """A zero-row result must still describe its columns."""
        table = _fetch(
            conn,
            f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
            "WHERE \"Customer Country\" = '__none__'",
        )
        assert table.num_rows == 0
        assert table.column_names == ["Customer Country", "Total Revenue"]
        assert not any(str(f.type) == "null" for f in table.schema), [
            (f.name, str(f.type)) for f in table.schema
        ]

    def test_rejected_query_raises(self, conn: Any) -> None:
        """A refusal must arrive as an exception, not an empty result."""
        with pytest.raises(Exception, match="(?i)reject|unsupported|not.*support|error"):
            _fetch(conn, "SELECT * FROM nonexistent_relation_xyz")

    def test_select_star_is_refused(self, conn: Any) -> None:
        """``SELECT *`` over the model relation is a governance refusal."""
        with pytest.raises(Exception, match="(?i)reject|unsupported|\\*"):
            _fetch(conn, f"SELECT * FROM {MODEL_NAME}")

    def test_prepared_statement_with_parameters(self, conn: Any) -> None:
        """ADBC clients bind parameters, and OBSL binds them.

        The statement is prepared with its ``?`` intact - described from the
        SELECT list, which no value can change - and the value arrives over
        DoPut, where it is substituted as a literal node and the whole
        statement translated normally. Track II-2.
        """
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
                'WHERE "Customer Country" = ?',
                parameters=("US",),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.num_rows == 1


# ---------------------------------------------------------------------------
# Type fidelity — feeds the II-6 matrix
# ---------------------------------------------------------------------------


class TestTypeFidelity:
    def test_measure_is_numeric_not_text(self, conn: Any) -> None:
        """A measure arriving as string is the bug that broke Tableau."""
        import pyarrow as pa

        table = _fetch(conn, f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}')
        rev = table.schema.field("Total Revenue").type
        assert pa.types.is_floating(rev) or pa.types.is_decimal(rev) or pa.types.is_integer(rev), (
            f"Total Revenue arrived as {rev}"
        )

    def test_dimension_is_string(self, conn: Any) -> None:
        import pyarrow as pa

        table = _fetch(conn, f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}')
        assert pa.types.is_string(table.schema.field("Customer Country").type)

    def test_count_measure_is_integer(self, conn: Any) -> None:
        import pyarrow as pa

        table = _fetch(conn, f'SELECT "Customer Country", "Order Count" FROM {MODEL_NAME}')
        assert pa.types.is_integer(table.schema.field("Order Count").type)


# ---------------------------------------------------------------------------
# Multi-model addressing
# ---------------------------------------------------------------------------


class TestModelSelection:
    def test_model_selected_by_call_header(self, flight_uri: str) -> None:
        """The documented way to pick a model over ADBC.

        Flight routing reads the model from the gRPC ``database`` /
        ``x-obsl-model`` header; ADBC sets arbitrary headers through
        ``adbc.flight.sql.rpc.call_header.*``.
        """
        from adbc_driver_flightsql import dbapi

        connection = dbapi.connect(
            flight_uri,
            db_kwargs={"adbc.flight.sql.rpc.call_header.x-obsl-model": MODEL_NAME},
        )
        try:
            table = _fetch(
                connection, f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}'
            )
            assert table.num_rows == 2
        finally:
            connection.close()


class TestPreparedStatementParameters:
    """Track II-2. The halves arrive separately: a statement is described
    before any value exists, and the value binds later over DoPut.
    """

    def test_a_parameter_filters_the_result(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
                'WHERE "Customer Country" = ?',
                parameters=("US",),
            )
            bound = cur.fetch_arrow_table()
            cur.execute(f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME}')
            unfiltered = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert bound.num_rows < unfiltered.num_rows
        assert bound.column("Customer Country").to_pylist() == ["US"]

    def test_the_bound_value_is_a_value_not_syntax(self, conn: Any) -> None:
        """Substituted as a literal node, so it cannot reshape the statement.

        Inlined as text this would read as ``= 'US' OR 1=1 --'`` and return
        every row; as a node it is one string that matches nothing.
        """
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT "Customer Country" FROM {MODEL_NAME} WHERE "Customer Country" = ?',
                parameters=("US' OR 1=1 --",),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.num_rows == 0

    def test_two_parameters_bind_in_order(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
                'WHERE "Customer Country" = ? AND "Total Revenue" > ?',
                parameters=("US", 0),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column("Customer Country").to_pylist() == ["US"]

    def test_the_schema_is_known_before_binding(self, conn: Any) -> None:
        """A client reads the schema from CreatePreparedStatement, and a value
        changes which rows come back, never which columns."""
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
                'WHERE "Customer Country" = ?',
                parameters=("__none__",),
            )
            empty = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert empty.num_rows == 0
        assert empty.column_names == ["Customer Country", "Total Revenue"]
        assert not any(str(f.type) == "null" for f in empty.schema), [
            (f.name, str(f.type)) for f in empty.schema
        ]

    def test_a_parameter_still_refuses_what_the_translator_refuses(self, conn: Any) -> None:
        """Binding produces an ordinary statement, so governance is unchanged -
        a bound value cannot buy access to a shape the translator rejects."""
        cur = conn.cursor()
        try:
            with pytest.raises(Exception, match="(?i)reject|unsupported|unknown|error"):
                cur.execute(
                    f'SELECT "Customer Country" FROM {MODEL_NAME} WHERE "No Such Column" = ?',
                    parameters=("US",),
                )
                cur.fetch_arrow_table()
        finally:
            cur.close()

    def test_a_handle_can_be_bound_again(self, conn: Any) -> None:
        """Reuse is the point of preparing.

        Binding used to overwrite the prepared entry with its first bound form,
        so the template was consumed and the second execute failed with
        "takes no parameters".
        """
        sql = (
            f'SELECT "Customer Country", "Total Revenue" FROM {MODEL_NAME} '
            'WHERE "Customer Country" = ?'
        )
        cur = conn.cursor()
        try:
            cur.execute(sql, parameters=("US",))
            first = cur.fetch_arrow_table()
            cur.execute(sql, parameters=("__none__",))
            second = cur.fetch_arrow_table()
            cur.execute(sql, parameters=("US",))
            third = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert first.column("Customer Country").to_pylist() == ["US"]
        assert second.num_rows == 0
        assert third.column("Customer Country").to_pylist() == ["US"]

    def test_rebinding_changes_the_result(self, conn: Any) -> None:
        """Not just that it works twice - that the second value is the one used."""
        sql = f'SELECT "Customer Country" FROM {MODEL_NAME} WHERE "Customer Country" = ?'
        cur = conn.cursor()
        try:
            cur.execute(sql, parameters=("US",))
            us = cur.fetch_arrow_table().num_rows
            cur.execute(sql, parameters=("__none__",))
            none = cur.fetch_arrow_table().num_rows
        finally:
            cur.close()
        assert us == 1
        assert none == 0

    def test_the_client_learns_what_to_bind(self, conn: Any) -> None:
        """``adbc_prepare`` returns the parameter schema, not None.

        A generic engine often has to infer a parameter's type. A semantic
        layer does not: the column a placeholder is compared against has a
        declared type, so ``WHERE "Customer Country" = ?`` takes whatever
        that dimension is declared to be.
        """
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                f'SELECT "Customer Country" FROM {MODEL_NAME} WHERE "Customer Country" = ?'
            )
        finally:
            cur.close()
        assert params is not None, "parameter schema is still unknown to the client"
        assert len(params) == 1
        assert str(params.field(0).type) == "string"

    def test_each_parameter_is_typed_by_its_own_column(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                f'SELECT "Customer Country" FROM {MODEL_NAME} '
                'WHERE "Customer Country" = ? AND "Total Revenue" > ?'
            )
        finally:
            cur.close()
        assert params is not None
        assert len(params) == 2
        assert str(params.field(0).type) == "string"
        assert str(params.field(1).type) != "string", (
            "a measure parameter should not be typed as text"
        )

    def test_a_statement_without_parameters_advertises_none(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(f'SELECT "Customer Country" FROM {MODEL_NAME}')
        finally:
            cur.close()
        assert params is None or len(params) == 0

    def test_a_parameterised_catalog_query_filters(self, conn: Any) -> None:
        """The catalog surface reads a WHERE now, so a parameter can be honoured.

        It could not before: ``server_catalog`` dispatched on the FROM target
        and returned a whole canned view, so the predicate was accepted and
        discarded - and preparing materialised that unfiltered form as the
        result.
        """
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            everything = cur.fetch_arrow_table()
            first = everything.column("table_name")[0].as_py()
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
                parameters=(first,),
            )
            one = cur.fetch_arrow_table()
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
                parameters=("__no_such_table__",),
            )
            none = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert everything.num_rows > 1
        assert one.column("table_name").to_pylist() == [first]
        assert none.num_rows == 0

    def test_a_catalog_parameter_is_typed(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?"
            )
        finally:
            cur.close()
        assert params is not None
        assert len(params) == 1

    def test_a_catalog_query_binds_again(self, conn: Any) -> None:
        """Same reuse guarantee as a semantic statement."""
        sql = "SELECT table_name FROM information_schema.tables WHERE table_name = ?"
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            first = cur.fetch_arrow_table().column("table_name")[0].as_py()
            cur.execute(sql, parameters=(first,))
            hit = cur.fetch_arrow_table().num_rows
            cur.execute(sql, parameters=("__no_such_table__",))
            miss = cur.fetch_arrow_table().num_rows
        finally:
            cur.close()
        assert hit == 1
        assert miss == 0

    def test_a_catalog_projection_returns_only_what_was_asked_for(self, conn: Any) -> None:
        """The SELECT list was discarded with the WHERE: a client asking for
        one column received the whole canned view, and so did the schema."""
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            one = cur.fetch_arrow_table()
            cur.execute("SELECT * FROM information_schema.tables")
            everything = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert one.column_names == ["table_name"]
        assert len(everything.column_names) > 1

    def test_a_projected_catalog_query_advertises_what_it_streams(self, conn: Any) -> None:
        """The advertised schema is built from the same table, so narrowing it
        must narrow both - or ADBC rejects the stream outright."""
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name, table_type FROM information_schema.tables")
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column_names == ["table_name", "table_type"]

    def test_a_catalog_alias_is_honoured(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name AS name FROM information_schema.tables")
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column_names == ["name"]

    def test_projection_and_a_bound_filter_together(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            first = cur.fetch_arrow_table().column("table_name")[0].as_py()
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
                parameters=(first,),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column_names == ["table_name"]
        assert table.column("table_name").to_pylist() == [first]

    def test_a_literal_catalog_filter_also_applies(self, conn: Any) -> None:
        """Not a parameter feature: the predicate was ignored either way."""
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name = '__no_such_table__'"
            )
            none = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert none.num_rows == 0

    def test_an_unparameterised_catalog_query_still_works(self, conn: Any) -> None:
        """The refusal is scoped to parameters, not to catalog queries."""
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.num_rows > 0

    def test_a_declared_count_binds_as_an_integer(self, conn: Any) -> None:
        """The compiler infers ``bigint`` for COUNT before any default, so the
        model's ``defaultNumericDataType`` must not reach it."""
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                f'SELECT "Customer Country" FROM {MODEL_NAME} WHERE "Order Count" > ?'
            )
        finally:
            cur.close()
        assert params is not None
        assert "int" in str(params.field(0).type), str(params.field(0).type)

    def test_raw_mode_streams_what_it_advertised(self, conn: Any) -> None:
        """Raw mode projects physical columns, and the schema must say so.

        ``declared_result_schema`` emitted only dimensions and measures, so a
        raw projection advertised *zero* fields - which a client does not read
        as "unknown" but as a promise, and Flight then contradicted it:
        "endpoint 0 returned inconsistent schema: expected fields: 0 but got
        Orders.Amount: float64". Broken for every raw query, parameters or not.
        """
        cur = conn.cursor()
        try:
            cur.execute(f'SELECT "Orders"."Amount" FROM {MODEL_NAME}')
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column_names == ["Orders.Amount"]
        assert str(table.schema.field(0).type) != "null"

    def test_a_raw_mode_parameter_is_typed_by_its_column(self, conn: Any) -> None:
        """The data object declares the column's type, so this is a lookup."""
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                f'SELECT "Orders"."Amount" FROM {MODEL_NAME} WHERE "Orders"."Amount" > ?'
            )
        finally:
            cur.close()
        assert params is not None
        assert str(params.field(0).type) != "string", str(params.field(0).type)

    def test_a_raw_mode_parameter_filters(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute(f'SELECT "Orders"."Amount" FROM {MODEL_NAME}')
            everything = cur.fetch_arrow_table().num_rows
            cur.execute(
                f'SELECT "Orders"."Amount" FROM {MODEL_NAME} WHERE "Orders"."Amount" > ?',
                parameters=(10_000_000,),
            )
            none = cur.fetch_arrow_table().num_rows
        finally:
            cur.close()
        assert everything > 0
        assert none == 0

    def test_a_bound_filter_may_name_a_column_the_projection_drops(self, conn: Any) -> None:
        """``SELECT table_name ... WHERE table_type = ?`` is an ordinary ask.

        Filtering runs before projection, so the predicate is evaluable - but
        the bind check re-ran the filter over the *answer*, by which time the
        projection had dropped ``table_type``, and a good predicate was
        refused as unevaluable.
        """
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_type = ?",
                parameters=("VIEW",),
            )
            views = cur.fetch_arrow_table()
            cur.execute("SELECT table_name FROM information_schema.tables")
            everything = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert views.column_names == ["table_name"]
        assert 0 < views.num_rows < everything.num_rows

    def test_a_numeric_catalog_parameter_is_advertised_numeric(self, conn: Any) -> None:
        """The model knows nothing called ``ordinal_position``, so typing the
        parameter from it advertised text for a numeric filter - and a client
        honouring the schema would bind a string and fail."""
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                "SELECT column_name FROM information_schema.columns WHERE ordinal_position > ?"
            )
        finally:
            cur.close()
        assert params is not None
        assert str(params.field(0).type) != "string", str(params.field(0).type)

    def test_a_numeric_catalog_filter_binds_and_filters(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT column_name FROM information_schema.columns")
            everything = cur.fetch_arrow_table().num_rows
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE ordinal_position > ?",
                parameters=(1,),
            )
            some = cur.fetch_arrow_table().num_rows
        finally:
            cur.close()
        assert 0 < some < everything

    def test_a_string_catalog_parameter_is_still_a_string(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ?"
            )
        finally:
            cur.close()
        assert params is not None
        assert str(params.field(0).type) == "string"

    def test_the_model_table_honours_a_bound_value(self, conn: Any) -> None:
        """``<model>.model`` answered with the whole metadata view and reported
        a bound filter as applied, so the value was ignored. Read as the
        model's table, the bound value filters its rows."""
        cur = conn.cursor()
        try:
            cur.execute(
                f'SELECT * FROM "{MODEL_NAME}"."model" WHERE "Customer Country" = ?',
                parameters=("UK",),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column("Customer Country").to_pylist() == ["UK"]

    def test_a_catalog_listing_sorts(self, conn: Any) -> None:
        """BI tools sort catalog listings; the view's insertion order used to
        come back whatever was asked."""
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables ORDER BY table_name")
            ascending = cur.fetch_arrow_table().column("table_name").to_pylist()
            cur.execute("SELECT table_name FROM information_schema.tables ORDER BY table_name DESC")
            descending = cur.fetch_arrow_table().column("table_name").to_pylist()
        finally:
            cur.close()
        assert ascending == sorted(ascending)
        assert descending == list(reversed(ascending))

    def test_a_catalog_sort_composes_with_filter_and_projection(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_type = 'VIEW' ORDER BY table_name DESC"
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        names = table.column("table_name").to_pylist()
        assert table.column_names == ["table_name"]
        assert names == sorted(names, reverse=True)

    def test_a_catalog_listing_limits(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables ORDER BY table_name")
            everything = cur.fetch_arrow_table().column("table_name").to_pylist()
            cur.execute(
                "SELECT table_name FROM information_schema.tables ORDER BY table_name LIMIT 2"
            )
            first_two = cur.fetch_arrow_table().column("table_name").to_pylist()
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "ORDER BY table_name LIMIT 2 OFFSET 2"
            )
            next_two = cur.fetch_arrow_table().column("table_name").to_pylist()
        finally:
            cur.close()
        assert len(everything) > 4
        assert first_two == everything[:2]
        assert next_two == everything[2:4], "OFFSET was ignored"

    def test_a_limit_parameter_is_advertised_as_a_number(self, conn: Any) -> None:
        """``LIMIT ?`` takes a row count, not a value compared to a column, so
        the sibling-column rule found nothing and typed it as text. A client
        honouring that binds ``"1"``, which the clause cannot read."""
        cur = conn.cursor()
        try:
            params = cur.adbc_prepare("SELECT table_name FROM information_schema.tables LIMIT ?")
        finally:
            cur.close()
        assert params is not None
        assert "int" in str(params.field(0).type), str(params.field(0).type)

    def test_a_bound_limit_actually_limits(self, conn: Any) -> None:
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            everything = cur.fetch_arrow_table().num_rows
            cur.execute(
                "SELECT table_name FROM information_schema.tables ORDER BY table_name LIMIT ?",
                parameters=(2,),
            )
            limited = cur.fetch_arrow_table().num_rows
        finally:
            cur.close()
        assert everything > 2
        assert limited == 2

    def test_parameters_bind_in_statement_order_across_clauses(self, conn: Any) -> None:
        """The swap: the AST visits LIMIT before WHERE, so both values were
        accepted into the wrong slots."""
        cur = conn.cursor()
        try:
            cur.execute("SELECT table_name FROM information_schema.tables")
            first = cur.fetch_arrow_table().column("table_name")[0].as_py()
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_name = ? LIMIT ?",
                parameters=(first, 5),
            )
            table = cur.fetch_arrow_table()
        finally:
            cur.close()
        assert table.column("table_name").to_pylist() == [first]
