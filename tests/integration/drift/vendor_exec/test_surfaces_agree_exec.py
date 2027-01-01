# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""REST, pgwire, Flight and the CLI answer a query in its zone alike, on every engine.

One API process per engine serves all four, with the model's zone Berlin. Each
answer is checked against what the rows say, computed here: a ``timestamp_tz``
is the moment shown with Berlin's offset (REST, the CLI and Flight) or as its
Berlin clock time (pgwire, which carries no offset); a ``timestamp`` written in
Berlin is that clock time, labelled with Berlin's offset on REST and the CLI.

Before, Flight labelled Berlin's clock time UTC on five engines and answered
BigQuery with a status in place of the rows; Snowflake's REST and pgwire showed
the moment in its session's zone; Databricks' periods were a UTC time.

The hour the clocks go back over shows each of its times once, the column's as
its hour's, with the first of its two offsets: ClickHouse and Snowflake kept the
column's two moments apart. MySQL's and ClickHouse's day of a ``timestamp_tz``,
a date there, is its midnight in Berlin on every surface.

A second model reads the rows in Santiago, whose clocks skipped the midnight of
2024-09-08: that day starts when they jumped, 01:00-03:00, on every surface.

A third keeps the two times Berlin's clocks show twice apart (``repeatedDSTHour:
separate``): each is a row of its own, the time and its hour, with its own offset,
on every surface, pgwire's a ``timestamptz`` in Berlin.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import os
import random
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_reaggregate_exec import SCHEMAS, _create
from .test_zoned_period_exec import MOMENT, UNZONED

pytestmark = pytest.mark.docker

BERLIN = ZoneInfo("Europe/Berlin")
SANTIAGO = ZoneInfo("America/Santiago")
TABLE = "surfaces_agree"
#: A column stored without a zone, as each engine spells one; the rest as MOMENT.
NAIVE = {
    "duckdb": "TIMESTAMP",
    "mssql": "DATETIME2",
    "postgres": "TIMESTAMP",
    "databricks": "TIMESTAMP_NTZ",
    "bigquery": "DATETIME",
    "snowflake": "TIMESTAMP_NTZ",
}
#: (id, moment in UTC, amount): a winter time, the night the clocks go forward,
#: the first summer midnight, a time on the day Santiago's clocks skip midnight,
#: and the two moments Berlin's clocks show 02:30 at in the night they go back.
#: The naive column holds the same digits, as the clock time it was written at in
#: Berlin.
ROWS = [
    ("a", "2024-01-31 23:30:00", 1),
    ("b", "2024-03-31 00:30:00", 2),
    ("c", "2024-03-31 01:30:00", 4),
    ("d", "2024-03-31 22:30:00", 8),
    ("e", "2024-04-15 10:00:00", 16),
    ("f", "2024-09-08 05:00:00", 32),
    ("g", "2024-10-27 00:30:00", 64),
    ("h", "2024-10-27 01:30:00", 128),
]
#: Dimension -> (column, its OBML type, grain).
DIMENSIONS = {
    "At": ("At", "timestamp_tz", None),
    "Hour": ("At", "timestamp_tz", "hour"),
    "Day": ("At", "timestamp_tz", "day"),
    "Wall": ("Wall", "timestamp", None),
    "Wall Hour": ("Wall", "timestamp", "hour"),
}
#: The dimensions the CLI is checked on: one process per query.
CLI_DIMENSIONS = ("At", "Day", "Wall")


def _model(
    schema: str,
    dialect: str,
    name: str = "surfaces",
    zone: str = "Europe/Berlin",
    repeated: str = "merge",
) -> str:
    dims = "\n".join(
        f"  {name}: {{dataObject: Events, column: {column}, resultType: {kind}"
        + (f", timeGrain: {grain}" if grain else "")
        + "}"
        for name, (column, kind, grain) in DIMENSIONS.items()
    )
    return f"""version: 1.0
name: {name}
settings:
  defaultDialect: {dialect}
  queryTimezone: {zone}
  defaultTimezone: Europe/Berlin
  repeatedDSTHour: {repeated}
dataObjects:
  Events:
    code: {TABLE}
    schema: '{schema}'
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: at_tz, abstractType: timestamp_tz}}
      Wall: {{code: at_ntz, abstractType: timestamp}}
      Amount: {{code: amount, abstractType: float}}
dimensions:
{dims}
measures:
  Revenue:
    columns: [{{dataObject: Events, column: Amount}}]
    aggregation: sum
    resultType: float
"""


# -- what the rows say ----------------------------------------------------------


def _expected(dimension: str, zone: ZoneInfo = BERLIN) -> dict[datetime, float]:
    """Each group, as the moment it starts at (zoned) or its clock time (naive).

    A period that starts at a time the clocks skip starts when they jump.
    """
    column, kind, grain = DIMENSIONS[dimension]
    groups: dict[datetime, float] = {}
    for _, at, amount in ROWS:
        stamp = datetime.fromisoformat(at)
        clock = stamp.replace(tzinfo=UTC).astimezone(zone).replace(tzinfo=None)
        if column == "Wall":
            clock = stamp
        if grain == "hour":
            clock = clock.replace(minute=0, second=0)
        elif grain == "day":
            clock = clock.replace(hour=0, minute=0, second=0)
        moment = clock.replace(tzinfo=zone).astimezone(UTC).astimezone(zone)
        key = moment if kind == "timestamp_tz" else clock
        groups[key] = groups.get(key, 0.0) + amount
    return groups


def _apart(dimension: str) -> list[tuple[datetime, float]]:
    """Each group of a model that keeps the repeated hour apart: the moment, or
    the start of its hour in its own offset, shown in Berlin.

    Keyed by the moment in UTC: Python finds a time in a fold equal to its twin.
    """
    _, _, grain = DIMENSIONS[dimension]
    groups: dict[datetime, float] = {}
    for _, at, amount in ROWS:
        moment = datetime.fromisoformat(at).replace(tzinfo=UTC).astimezone(BERLIN)
        if grain == "hour":
            moment = moment.replace(minute=0, second=0)
        key = moment.astimezone(UTC)
        groups[key] = groups.get(key, 0.0) + amount
    return [(moment.astimezone(BERLIN), total) for moment, total in groups.items()]


def _as_shown(value: Any) -> datetime:
    """A surface's value as a datetime: aware where it names an offset."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _with_offsets(rows: list[tuple[datetime, float]]) -> dict[tuple[datetime, str], float]:
    """Moment and offset per group: the offset is what the surface labelled it.

    The moment in UTC: Python finds no two zones' times in a fold equal.
    """
    shown = {(value.astimezone(UTC), str(value.utcoffset())): total for value, total in rows}
    assert len(shown) == len(rows), rows
    return shown


def _check_zoned(
    rows: list[tuple[datetime, float]], dimension: str, surface: str, zone: ZoneInfo = BERLIN
) -> None:
    want = _expected(dimension, zone)
    assert all(value.tzinfo is not None for value, _ in rows), (surface, rows)
    assert _with_offsets(rows) == _with_offsets(list(want.items())), (surface, rows)


def _check_clock(
    rows: list[tuple[datetime, float]], dimension: str, surface: str, zone: ZoneInfo = BERLIN
) -> None:
    """As clock times in the zone: pgwire's, and a naive column's anywhere."""
    want = {
        (value.replace(tzinfo=None) if value.tzinfo else value): total
        for value, total in _expected(dimension, zone).items()
    }
    got = {
        (value.astimezone(zone).replace(tzinfo=None) if value.tzinfo else value): total
        for value, total in rows
    }
    assert len(got) == len(rows), (surface, rows)
    assert got == want, (surface, rows)


# -- the server -----------------------------------------------------------------


def _ports(count: int) -> list[int]:
    """*count* free ports, below those a system gives its outgoing connections:
    one of these was taken again before the server could listen on it."""
    free: list[int] = []
    for port in random.sample(range(20_000, 32_000), 200):
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            free.append(port)
        if len(free) == count:
            return free
    raise AssertionError("no free port")


class Surfaces:
    """One API process for an engine, with pgwire and Flight on."""

    def __init__(self, target: VendorTarget, workdir: Path) -> None:
        self.target = target
        self.workdir = workdir
        self.model_file = workdir / "surfaces.yaml"
        self.santiago_file = workdir / "santiago.yaml"
        self.apart_file = workdir / "apart.yaml"
        self.rest_port, self.flight_port, self.pg_port = _ports(3)
        self.env = dict(os.environ, **target.connection_env)

    def models(self, schema: str) -> list[Path]:
        """Write the models the server loads, over tables in *schema*."""
        self.model_file.write_text(_model(schema, self.target.dialect))
        self.santiago_file.write_text(
            _model(schema, self.target.dialect, "santiago", "America/Santiago")
        )
        self.apart_file.write_text(
            _model(schema, self.target.dialect, "apart", repeated="separate")
        )
        return [self.model_file, self.santiago_file, self.apart_file]

    def start(self, schema: str) -> Iterator[Surfaces]:
        model_files = self.models(schema)
        if self.target.dialect == "snowflake":
            self.env["SNOWFLAKE_SCHEMA"] = self.env.get("SNOWFLAKE_SCHEMA") or "PUBLIC"
        self.env.update(
            DB_VENDOR=self.target.dialect,
            MODEL_FILES=",".join(str(path) for path in model_files),
            QUERY_EXECUTE="true",
            FLIGHT_ENABLED="true",
            FLIGHT_PORT=str(self.flight_port),
            PGWIRE_ENABLED="true",
            PGWIRE_HOST="127.0.0.1",
            PGWIRE_PORT=str(self.pg_port),
            API_SERVER_HOST="127.0.0.1",
            API_SERVER_PORT=str(self.rest_port),
            CACHE_BACKEND="noop",
            AUTH_MODE="none",
            # The server's own zone is none of the query's business.
            TZ="America/New_York",
        )
        self.env.pop("DB_TIMEZONE", None)
        log = (self.workdir / "api.log").open("w")
        process = subprocess.Popen(
            [sys.executable, "-c", "from orionbelt.api.app import main; main()"],
            env=self.env,
            cwd=self.workdir,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(240):
                with contextlib.suppress(OSError):
                    urllib.request.urlopen(f"http://127.0.0.1:{self.rest_port}/health", timeout=1)
                    break
                assert process.poll() is None, (self.workdir / "api.log").read_text()[-2000:]
                time.sleep(0.5)
            else:
                raise AssertionError((self.workdir / "api.log").read_text()[-2000:])
            yield self
        finally:
            process.terminate()
            process.wait(30)
            log.close()

    def rest(
        self, dimension: str, model: str = "surfaces", *, zone: str | None = None
    ) -> list[tuple[Any, float]]:
        query = {"select": {"dimensions": [dimension], "measures": ["Revenue"]}}
        return [(row[0], float(row[1])) for row in self.rest_rows(query, model, zone=zone)]

    def rest_rows(
        self, query: dict[str, Any], model: str = "surfaces", *, zone: str | None = None
    ) -> list[list[Any]]:
        """The rows over REST; with *zone*, the request's ``?timezone=``."""
        models = urllib.request.urlopen(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{model}/models"
        )
        model_id = json.load(models)[0]["model_id"]
        body = {"model_id": model_id, "query": query}
        asked = f"?timezone={urllib.parse.quote(zone)}" if zone else ""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{model}/query/execute{asked}",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        try:
            answer = json.load(urllib.request.urlopen(request, timeout=300))
        except urllib.error.HTTPError as exc:
            raise AssertionError(exc.read().decode()[:2000]) from None
        rows: list[list[Any]] = answer["rows"]
        return rows

    def rest_arrow(self, query: dict[str, Any], model: str = "surfaces") -> Any:
        """REST's ``format=arrow`` answer: its Arrow table."""
        pa = pytest.importorskip("pyarrow")
        models = urllib.request.urlopen(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{model}/models"
        )
        body = {"model_id": json.load(models)[0]["model_id"], "query": query}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{model}/query/execute?format=arrow",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        try:
            content = urllib.request.urlopen(request, timeout=300).read()
        except urllib.error.HTTPError as exc:
            raise AssertionError(exc.read().decode()[:2000]) from None
        size = int.from_bytes(content[:4], "big")
        return pa.ipc.open_stream(gzip.decompress(content[4 + size :])).read_all()

    def pgwire(
        self,
        dimension: str,
        model: str = "surfaces",
        *,
        binary: bool = False,
        zone: str | None = None,
    ) -> list[tuple[Any, float]]:
        """The rows over pgwire; *binary* in binary format, which psycopg asks for
        in the extended protocol, as it does a prepared statement's; with *zone*,
        after ``SET TIME ZONE``."""
        psycopg = pytest.importorskip("psycopg")
        dsn = f"host=127.0.0.1 port={self.pg_port} user=obsl dbname={model}"
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cursor:
            if zone:
                cursor.execute(f"SET TIME ZONE '{zone}'")
            cursor.execute(f'SELECT "{dimension}", "Revenue" FROM model', binary=binary)
            return [(row[0], float(row[1])) for row in cursor.fetchall()]

    def flight(
        self, dimension: str, model: str = "surfaces", *, zone: str | None = None
    ) -> list[tuple[Any, float]]:
        statement = f'SELECT "{dimension}", "Revenue" FROM "{model}".model'
        table = self.flight_table(statement, model, zone=zone)
        values, totals = (column.to_pylist() for column in table.columns)
        return [(value, float(total)) for value, total in zip(values, totals, strict=True)]

    def flight_table(
        self, statement: str, model: str = "surfaces", *, zone: str | None = None
    ) -> Any:
        """*statement*, OBSQL or OBML YAML, over Flight SQL; with *zone*, the
        call's ``x-obsl-timezone``."""
        dbapi = pytest.importorskip("adbc_driver_flightsql.dbapi")
        header = {"adbc.flight.sql.rpc.call_header.x-obsl-model": model}
        if zone:
            header["adbc.flight.sql.rpc.call_header.x-obsl-timezone"] = zone
        conn = dbapi.connect(f"grpc://127.0.0.1:{self.flight_port}", db_kwargs=header)
        try:
            cursor = conn.cursor()
            cursor.execute(statement)
            return cursor.fetch_arrow_table()
        finally:
            conn.close()

    def cli(
        self, dimension: str, model_file: Path | None = None, *, zone: str | None = None
    ) -> list[tuple[Any, float]]:
        query = {"select": {"dimensions": [dimension], "measures": ["Revenue"]}}
        return [
            (row[0], float(row[1]))
            if isinstance(row, list)
            else (row[dimension], float(row["Revenue"]))
            for row in self.cli_rows(query, model_file, zone=zone)
        ]

    def cli_rows(
        self, body: dict[str, Any], model_file: Path | None = None, *, zone: str | None = None
    ) -> list[Any]:
        """The rows over the CLI; with *zone*, its ``--timezone``."""
        query = self.workdir / "query.json"
        query.write_text(json.dumps(body))
        run = subprocess.run(
            [
                sys.executable,
                "-c",
                "from orionbelt.cli.main import app; app()",
                "execute",
                "-q",
                str(query),
                str(model_file or self.model_file),
                "-d",
                self.target.dialect,
                "--format",
                "json",
                *(["--timezone", zone] if zone else []),
            ],
            env=self.env,
            cwd=self.workdir,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert run.returncode == 0, run.stderr[-2000:] or run.stdout[-2000:]
        rows: list[Any] = json.loads(run.stdout)["rows"]
        return rows


@pytest.fixture(scope="module", params=VENDORS)
def surfaces(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Surfaces]:
    target: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    workdir = tmp_path_factory.mktemp(f"surfaces_{target.dialect}")
    zoned = "" if target.dialect in UNZONED else "+00:00"
    columns = [
        ("id", 0),
        ("at_tz", MOMENT[target.dialect]),
        ("at_ntz", NAIVE.get(target.dialect, MOMENT[target.dialect])),
        ("amount", 1),
    ]
    rows = [(row_id, f"{at}{zoned}", at, amount) for row_id, at, amount in ROWS]
    server = Surfaces(target, workdir)
    schema = create_served(server, TABLE, columns, rows)
    yield from server.start(schema)


def create_served(
    server: Surfaces,
    table: str,
    columns: list[tuple[str, int | str]],
    rows: list[tuple[Any, ...]],
) -> str:
    """Create *table* where *server* reaches it; the schema its models name."""
    target = server.target
    if target.dialect == "duckdb":
        # The engine's in-memory database is out of the server's reach: a file.
        import duckdb

        path = server.workdir / f"{table}.duckdb"
        conn = duckdb.connect(str(path))

        def execute(sql: str) -> list[dict[str, Any]]:
            cursor = conn.execute(sql)
            if not cursor.description:
                raise TypeError
            names = [d[0] for d in cursor.description]
            return [dict(zip(names, r, strict=True)) for r in cursor.fetchall()]

        _create(VendorTarget("duckdb", "duckdb", execute), table, columns, rows)
        conn.close()
        server.env["DUCKDB_DATABASE"] = str(path)
        return ""
    _create(target, table, columns, rows)
    return SCHEMAS.get(target.dialect, "")


@pytest.mark.parametrize("dimension", list(DIMENSIONS))
def test_every_surface_answers_alike(surfaces: Surfaces, dimension: str) -> None:
    _, kind, _ = DIMENSIONS[dimension]
    answers = {
        "rest": surfaces.rest(dimension),
        "pgwire": surfaces.pgwire(dimension),
        "flight": surfaces.flight(dimension),
    }
    if dimension in CLI_DIMENSIONS:
        answers["cli"] = surfaces.cli(dimension)
    for surface, raw in answers.items():
        rows = [(_as_shown(value), total) for value, total in raw]
        if surface == "pgwire" or kind == "timestamp" and surface == "flight":
            _check_clock(rows, dimension, surface)
        elif kind == "timestamp":
            # REST and the CLI label a clock time with the query's zone.
            want = {
                value.replace(tzinfo=BERLIN): total for value, total in _expected(dimension).items()
            }
            assert _with_offsets(rows) == _with_offsets(list(want.items())), (surface, raw)
        else:
            _check_zoned(rows, dimension, surface)


def test_a_raw_field_keeps_its_wall_clock(surfaces: Surfaces) -> None:
    """``select.fields`` reads the physical column, a ``timestamp`` written in
    Berlin: its clock time, labelled with Berlin's offset, as the dimension's.
    Raw mode is a QueryObject's, so REST's and the CLI's: pgwire and Flight take
    OBSQL, and Flight's OBML only with dimensions or measures."""
    want = sorted(datetime.fromisoformat(at).replace(tzinfo=BERLIN) for _, at, _ in ROWS)
    query = {"select": {"fields": ["Events.Wall"]}}
    answers = {
        "rest": [row[0] for row in surfaces.rest_rows(query)],
        "cli": [
            # Events__Wall on BigQuery, which takes no dot in a column's name
            row[0] if isinstance(row, list) else next(iter(row.values()))
            for row in surfaces.cli_rows(query)
        ],
    }
    for surface, raw in answers.items():
        shown = sorted(_as_shown(value) for value in raw)
        assert shown == want, (surface, raw)
        assert [v.utcoffset() for v in shown] == [v.utcoffset() for v in want], (surface, raw)


@pytest.mark.parametrize("model", ["surfaces", "apart"])
def test_a_raw_zoned_field_is_its_moment(surfaces: Surfaces, model: str) -> None:
    """``select.fields`` of the ``timestamp_tz`` column: each moment in Berlin,
    the same on every surface, its two 02:30s as ``repeatedDSTHour`` says, as
    the dimension over the column shows them: one moment with ``merge``
    (``surfaces``), each its own with ``separate`` (``apart``). A raw field read
    only its clock time, which ClickHouse showed with its offset, so there each
    row kept its moment and elsewhere both had one, whatever the setting.

    BigQuery returns the clock time in Berlin without a zone, which is read as
    its moment there by the type the model declares for the column. The column
    is ``Events__At`` there, and the declaration was looked for under
    ``Events.At``: REST's Arrow column came back without its zone, and Flight
    advertised a column it did not send. Flight takes raw fields beside an
    empty ``dimensions``.
    """
    query = {"select": {"fields": ["Events.At"]}}
    model_file = surfaces.apart_file if model == "apart" else None
    arrow = surfaces.rest_arrow(query, model)
    assert arrow.schema.field(0).type.tz == "Europe/Berlin", ("rest arrow", arrow.schema)
    flight = surfaces.flight_table("select:\n  dimensions: []\n  fields: [Events.At]\n", model)
    assert flight.schema.field(0).type.tz == "Europe/Berlin", ("flight", flight.schema)
    assert flight.schema.names == arrow.schema.names, (flight.schema, arrow.schema)
    answers = {
        "rest": [row[0] for row in surfaces.rest_rows(query, model)],
        "rest arrow": arrow.column(0).to_pylist(),
        "flight": flight.column(0).to_pylist(),
        "cli": [
            row[0] if isinstance(row, list) else next(iter(row.values()))
            for row in surfaces.cli_rows(query, model_file)
        ],
    }
    moments = [
        datetime.fromisoformat(at).replace(tzinfo=UTC).astimezone(BERLIN) for _, at, _ in ROWS
    ]
    if model == "surfaces":
        # The clock time, read as the first of its moments.
        moments = [m.replace(tzinfo=None, fold=0).replace(tzinfo=BERLIN) for m in moments]
    # In UTC: Python finds no time in the repeated hour equal to another zone's.
    want = sorted((m.astimezone(UTC), m.utcoffset()) for m in moments)
    for surface, raw in answers.items():
        shown = sorted((v.astimezone(UTC), v.utcoffset()) for v in map(_as_shown, raw))
        assert shown == want, (surface, raw)


def test_a_skipped_midnight_starts_its_day_when_the_clocks_jump(surfaces: Surfaces) -> None:
    """Santiago's clocks went from 23:59:59 on 2024-09-07 to 01:00, so the
    day 2024-09-08 starts at 01:00-03:00. An engine that returns the day's
    start as the clock time 00:00 (a date on MySQL and ClickHouse) left REST
    and the CLI to label it with the offset from before the jump, 00:00-04:00:
    the same moment, named apart from Flight's and from the other engines'.
    pgwire shows its clock time, 01:00."""
    answers = {
        "rest": surfaces.rest("Day", "santiago"),
        "pgwire": surfaces.pgwire("Day", "santiago"),
        "flight": surfaces.flight("Day", "santiago"),
        "cli": surfaces.cli("Day", surfaces.santiago_file),
    }
    for surface, raw in answers.items():
        rows = [(_as_shown(value), total) for value, total in raw]
        if surface == "pgwire":
            _check_clock(rows, "Day", surface, SANTIAGO)
        else:
            _check_zoned(rows, "Day", surface, SANTIAGO)


@pytest.mark.parametrize("dimension", ["At", "Hour"])
def test_the_hour_the_clocks_go_back_over_kept_apart(surfaces: Surfaces, dimension: str) -> None:
    """With ``repeatedDSTHour: separate``, the two 02:30s of the night Berlin's
    clocks go back are two rows, ``02:30+02:00`` and ``02:30+01:00``, and so are
    their hours, on every surface: pgwire sends them as ``timestamptz`` and names
    Berlin the session's zone, in text and in binary format, and MySQL, Dremio and
    BigQuery return their UTC times, which each surface reads as UTC's."""
    answers = {
        "rest": surfaces.rest(dimension, "apart"),
        "pgwire": surfaces.pgwire(dimension, "apart"),
        "pgwire binary": surfaces.pgwire(dimension, "apart", binary=True),
        "flight": surfaces.flight(dimension, "apart"),
    }
    if dimension in CLI_DIMENSIONS:
        answers["cli"] = surfaces.cli(dimension, surfaces.apart_file)
    want = _with_offsets(_apart(dimension))
    for surface, raw in answers.items():
        rows = [(_as_shown(value), total) for value, total in raw]
        assert all(value.tzinfo is not None for value, _ in rows), (surface, raw)
        assert _with_offsets(rows) == want, (surface, raw)


def test_the_request_s_zone_decides_what_is_kept_apart(surfaces: Surfaces) -> None:
    """A request in Lord Howe Island's zone on the model in Berlin's: hours there
    are grouped by their clock time, as its clocks change by half an hour, and
    every surface reads them as those clock times. Asked by the model's zone,
    REST and pgwire read them as UTC times, eleven hours off."""
    zone = "Australia/Lord_Howe"
    answers = {
        "rest": surfaces.rest("Hour", "apart", zone=zone),
        "pgwire": surfaces.pgwire("Hour", "apart", zone=zone),
        "pgwire binary": surfaces.pgwire("Hour", "apart", zone=zone, binary=True),
        "flight": surfaces.flight("Hour", "apart", zone=zone),
        "cli": surfaces.cli("Hour", surfaces.apart_file, zone=zone),
    }
    lord_howe = ZoneInfo(zone)
    want: dict[datetime, float] = {}
    for _, at, amount in ROWS:
        moment = datetime.fromisoformat(at).replace(tzinfo=UTC).astimezone(lord_howe)
        hour = moment.replace(minute=0, second=0, tzinfo=None)
        want[hour] = want.get(hour, 0.0) + amount
    for surface, raw in answers.items():
        rows = [(_as_shown(value), total) for value, total in raw]
        got = {
            (value.astimezone(lord_howe).replace(tzinfo=None) if value.tzinfo else value): total
            for value, total in rows
        }
        assert len(got) == len(rows) and got == want, (surface, raw)
