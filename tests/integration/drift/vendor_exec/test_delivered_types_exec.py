# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Each surface delivers a column as the kind of value the model declares, on every engine.

The type a client receives is decided between the driver and the wire, not in
the SQL, so a test of the SQL's values cannot see it. From 2.27.0 to 3.3.0 a
Postgres NUMERIC reached ``format=arrow`` clients as text, its values exact,
while the response's own metadata called it ``decimal(18, 2)``: the values
were right, every value test passed, and a Parquet file written from it held a
string column.

So this asks the running server, as a client does: REST's Arrow frame (its data
and its metadata), Flight SQL's table, and pgwire's column OIDs, for a decimal,
an integer, a float, a date, a boolean and a string, on each engine.
"""

from __future__ import annotations

import gzip
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from .conftest import VendorTarget
from .test_pop_sub_day_exec import VENDORS
from .test_surfaces_agree_exec import Surfaces, create_served

pytestmark = pytest.mark.docker

TABLE = "delivered_types"
MODEL = "delivered"
#: The engines asked. Oracle's types on each surface are their own change, with
#: the rest of Oracle's surfaces: it is in ``VENDORS`` for its periods.
ASKED = [vendor for vendor in VENDORS if vendor != "oracle"]

#: A decimal(18, 2) and a boolean, as each engine spells them in a CAST.
#: BigQuery takes no width in a CAST, and its NUMERIC is (38, 9). MySQL has no
#: boolean: its integer is what the reconciliation exists for.
DECIMAL = {
    "duckdb": "DECIMAL(18, 2)",
    "postgres": "NUMERIC(18, 2)",
    "mysql": "DECIMAL(18, 2)",
    "clickhouse": "Nullable(Decimal(18, 2))",
    "snowflake": "NUMBER(18, 2)",
    "bigquery": "NUMERIC",
    "databricks": "DECIMAL(18, 2)",
    "dremio": "DECIMAL(18, 2)",
}
BOOLEAN = {
    "duckdb": "BOOLEAN",
    "postgres": "BOOLEAN",
    "mysql": "SIGNED",
    "clickhouse": "Nullable(Bool)",
    "snowflake": "BOOLEAN",
    "bigquery": "BOOL",
    "databricks": "BOOLEAN",
    "dremio": "BOOLEAN",
}

#: (id, country, amount, qty, price, day, flag)
ROWS = [
    ("a", "DE", "93680675.29", 3, 1.5, "2026-12-01", True),
    ("b", "DE", "0.10", 4, 2.5, "2026-12-01", True),
    ("c", "FR", "1.00", 5, 4.0, "2026-12-02", False),
]

#: Column -> the kind of value it holds, for a query grouped by country.
KINDS = {
    "Country": "text",
    "Revenue": "decimal",
    "Avg Amount": "decimal",
    "Units": "integer",
    "Avg Price": "float",
}
#: Each dimension, queried alone with Revenue, and its kind.
DIMENSION_KINDS = {"Day": "date", "Flag": "boolean", "Unit Amount": "decimal"}

#: The OID pgwire advertises for each kind: the type the catalog gives the
#: column, so that a BI tool reading it from either agrees.
PG_OIDS = {
    "text": {25, 1043},
    "decimal": {1700},
    "integer": {20},
    "float": {701},
    "date": {1082},
    "boolean": {16},
}
#: ClickHouse and Dremio sum an integer in a decimal, so that a total past
#: BIGINT is exact (#338): pgwire sends the integer total as NUMERIC there.
EXACT_INTEGER_SUMS = {"clickhouse", "dremio"}
#: A measure with a governed decimal type is NUMERIC on pgwire (#116).
PG_NUMERIC = 1700


def _model(schema: str) -> str:
    return f"""version: 1.0
name: {MODEL}
dataObjects:
  Sales:
    code: {TABLE}
    schema: '{schema}'
    columns:
      Sale ID: {{code: id, abstractType: string, primaryKey: true}}
      Country Code: {{code: country, abstractType: string}}
      Amount:
        code: amount
        abstractType: decimal
        numClass: additive
        sqlPrecision: 18
        sqlScale: 2
      Qty: {{code: qty, abstractType: int, numClass: additive}}
      Price: {{code: price, abstractType: float, numClass: additive}}
      Sale Day: {{code: sale_day, abstractType: date}}
      Paid: {{code: flag, abstractType: boolean}}
dimensions:
  Country: {{dataObject: Sales, column: Country Code, resultType: string}}
  Day: {{dataObject: Sales, column: Sale Day, resultType: date}}
  Flag: {{dataObject: Sales, column: Paid, resultType: boolean}}
  Unit Amount: {{dataObject: Sales, column: Amount, resultType: decimal}}
measures:
  Revenue:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    resultType: decimal
  Avg Amount:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: avg
    resultType: decimal
  Units:
    columns: [{{dataObject: Sales, column: Qty}}]
    aggregation: sum
    resultType: int
  Avg Price:
    columns: [{{dataObject: Sales, column: Price}}]
    aggregation: avg
    resultType: float
"""


class Delivered(Surfaces):
    """The surfaces server, serving the one model this test reads."""

    def models(self, schema: str) -> list[Path]:
        path = self.workdir / f"{MODEL}.yaml"
        path.write_text(_model(schema))
        return [path]

    def rest_arrow(self, query: dict[str, Any]) -> tuple[dict[str, Any], pa.Table]:
        """REST's ``format=arrow`` frame: its JSON metadata and its Arrow data."""
        models = urllib.request.urlopen(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{MODEL}/models"
        )
        body = {"model_id": json.load(models)[0]["model_id"], "query": query}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.rest_port}/v1/sessions/{MODEL}/query/execute?format=arrow",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        try:
            content = urllib.request.urlopen(request, timeout=300).read()
        except urllib.error.HTTPError as exc:
            raise AssertionError(exc.read().decode()[:2000]) from None
        size = int.from_bytes(content[:4], "big")
        meta = json.loads(content[4 : 4 + size])
        data = pa.ipc.open_stream(gzip.decompress(content[4 + size :])).read_all()
        return meta, data

    def pgwire_described(self, columns: list[str]) -> tuple[list[int], list[tuple[Any, ...]]]:
        """The OID pgwire advertises for each column, and the rows."""
        psycopg = pytest.importorskip("psycopg")
        dsn = f"host=127.0.0.1 port={self.pg_port} user=obsl dbname={MODEL}"
        selected = ", ".join(f'"{c}"' for c in columns)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute(f"SELECT {selected} FROM model")
            oids = [d.type_code for d in cursor.description or []]
            return oids, cursor.fetchall()


@pytest.fixture(scope="module", params=ASKED)
def delivered(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Delivered]:
    target: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    dialect = target.dialect
    columns: list[tuple[str, int | str]] = [
        ("id", 0),
        ("country", 0),
        ("amount", DECIMAL[dialect]),
        ("qty", 2),
        ("price", 1),
        ("sale_day", 3),
        ("flag", BOOLEAN[dialect]),
    ]
    rows = [
        (*row[:-1], int(row[-1]) if dialect == "mysql" else str(row[-1]).lower()) for row in ROWS
    ]
    server = Delivered(target, tmp_path_factory.mktemp(f"delivered_{dialect}"))
    schema = create_served(server, TABLE, columns, rows)
    yield from server.start(schema)


def _kind(arrow_type: pa.DataType) -> str:
    if pa.types.is_decimal(arrow_type):
        return "decimal"
    if pa.types.is_integer(arrow_type):
        return "integer"
    if pa.types.is_floating(arrow_type):
        return "float"
    if pa.types.is_date(arrow_type):
        return "date"
    if pa.types.is_boolean(arrow_type):
        return "boolean"
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return "text"
    return str(arrow_type)


def _metadata_kind(type_name: str) -> str:
    name = type_name.lower()
    if name.startswith("decimal"):
        return "decimal"
    return {"string": "text", "boolean": "boolean", "datetime": "date"}.get(name, "number")


def _queries() -> list[tuple[list[str], dict[str, str]]]:
    """(dimensions, the kind of every column) for each query the test asks."""
    grouped = (["Country"], KINDS)
    alone = [([name], {name: kind, "Revenue": "decimal"}) for name, kind in DIMENSION_KINDS.items()]
    return [grouped, *alone]


def _query(dimensions: list[str], kinds: dict[str, str]) -> dict[str, Any]:
    measures = [name for name in kinds if name not in dimensions]
    return {"select": {"dimensions": dimensions, "measures": measures}}


@pytest.mark.parametrize(("dimensions", "kinds"), _queries())
def test_rest_arrow_data_is_the_kind_its_metadata_names(
    delivered: Delivered, dimensions: list[str], kinds: dict[str, str]
) -> None:
    meta, data = delivered.rest_arrow(_query(dimensions, kinds))
    engine = delivered.target.dialect
    assert not meta.get("warnings"), (engine, meta["warnings"])
    named = {column["name"]: column["type"] for column in meta["columns"]}
    for field in data.schema:
        kind = _kind(field.type)
        if kind == "decimal" and field.type.scale == 0 and kinds[field.name] == "integer":
            # ClickHouse sums an integer in Decimal(38, 0), so a total past
            # Int64 is exact rather than wrapped (#338).
            kind = "integer"
        assert kind == kinds[field.name], (engine, field.name, field.type)
        metadata_kind = _metadata_kind(named[field.name])
        assert metadata_kind in (kinds[field.name], "number"), (engine, field.name, named)
        if metadata_kind == "number":
            assert kinds[field.name] in ("decimal", "integer", "float"), (engine, field.name)


@pytest.mark.parametrize(("dimensions", "kinds"), _queries())
def test_flight_streams_each_column_as_its_kind(
    delivered: Delivered, dimensions: list[str], kinds: dict[str, str]
) -> None:
    selected = ", ".join(f'"{c}"' for c in kinds)
    table = delivered.flight_table(f'SELECT {selected} FROM "{MODEL}".model', MODEL)
    engine = delivered.target.dialect
    for field in table.schema:
        assert _kind(field.type) == kinds[field.name], (engine, field.name, field.type)


@pytest.mark.parametrize(("dimensions", "kinds"), _queries())
def test_pgwire_advertises_each_column_as_its_kind(
    delivered: Delivered, dimensions: list[str], kinds: dict[str, str]
) -> None:
    oids, _ = delivered.pgwire_described(list(kinds))
    engine = delivered.target.dialect
    for name, oid in zip(kinds, oids, strict=True):
        expected = PG_OIDS[kinds[name]]
        if name == "Units" and engine in EXACT_INTEGER_SUMS:
            expected = {PG_NUMERIC}
        assert oid in expected, (engine, name, oid)
        if name in ("Revenue", "Avg Amount"):
            assert oid == PG_NUMERIC, (engine, name, oid)


def test_the_decimal_is_exact_on_every_surface(delivered: Delivered) -> None:
    query = _query(["Country"], KINDS)
    _, data = delivered.rest_arrow(query)
    rest = dict(
        zip(data.column("Country").to_pylist(), data.column("Revenue").to_pylist(), strict=True)
    )
    flight_table = delivered.flight_table(
        f'SELECT "Country", "Revenue" FROM "{MODEL}".model', MODEL
    )
    flight = dict(zip(*(c.to_pylist() for c in flight_table.columns), strict=True))
    _, rows = delivered.pgwire_described(["Country", "Revenue"])
    pgwire = dict(rows)
    want = {"DE": Decimal("93680675.39"), "FR": Decimal("1.00")}
    engine = delivered.target.dialect
    for surface, got in (("rest", rest), ("flight", flight), ("pgwire", pgwire)):
        assert {k: Decimal(str(v)) for k, v in got.items()} == want, (engine, surface, got)
