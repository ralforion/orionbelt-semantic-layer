# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Probe what Arrow type each driver returns for a declared OBML type.

A semantic layer's promise is that a measure declared ``decimal(18, 2)``
arrives as an exact fixed-point number. Whether it does is a property of the
driver, not of the SQL: nine of the ten ``ob-*`` drivers already hand back
an Arrow table, so the open question is not "is it Arrow" but "is the Arrow
faithful" -- does the column come back as ``decimal128(18, 2)``, or as a
float, or as a string?

Each case is rendered through the engine's own ``cast_to_obml_type``, so what
is measured is what OBSL emits rather than a hand-spelled approximation of it.
Execution goes through ``ob_flight.db_router`` -- the same path
``service/db_executor`` uses -- so the result is the driver's real
``fetch_arrow_table()`` output.

This is the type-fidelity companion to ``probe_functions.py``: that one asks
what an engine *computes*, this one asks what its driver *returns*.

Usage::

    set -a && source .env && set +a
    uv run python scripts/probe_types.py duckdb          # local, no credentials
    uv run python scripts/probe_types.py postgres snowflake
    uv run python scripts/probe_types.py all             # every reachable engine

All ten engines can be measured on a laptop. Six read their credentials from
``.env``; the others have containers, and a matrix missing them is an
incomplete matrix rather than a fact about the world - MySQL is the only engine
that loses ``boolean``, and nobody saw that while it sat out.

MySQL, on the image the tests pin::

    docker run -d --name probe-mysql -p 13306:3306 \
      -e MYSQL_ROOT_PASSWORD=probe -e MYSQL_DATABASE=probe mysql:8.0
    # ready in ~30s: docker exec probe-mysql mysqladmin ping -uroot -pprobe
    MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_DATABASE=probe \
    MYSQL_USER=root MYSQL_PASSWORD=probe \
    uv run python scripts/probe_types.py mysql

Dremio, from the demo stack in ``demo/dremio``. ``run-demo.sh`` builds images and
promotes datasets; a probe needs neither, only the engine and its admin user::

    docker compose -f demo/dremio/docker-compose.yml up -d dremio   # ~20s
    curl -s -X PUT http://localhost:19047/apiv2/bootstrap/firstuser \
      -H 'Content-Type: application/json' -H 'Authorization: _dremionull' \
      -d '{"userName":"obsl_admin","firstName":"OBSL","lastName":"Demo",
           "email":"obsl@example.invalid","createdAt":1756800000000,
           "password":"obsl_admin_pw_123!"}'
    DREMIO_HOST=localhost DREMIO_PORT=32010 DREMIO_USERNAME=obsl_admin \
    DREMIO_PASSWORD='obsl_admin_pw_123!' \
    uv run python scripts/probe_types.py dremio

Oracle, on Oracle AI Database Free 23ai, the image the tests pin::

    docker run -d --name probe-oracle -p 1521:1521 \
      -e ORACLE_PASSWORD=probe gvenzl/oracle-free:23-slim
    # ready in ~30s: docker logs probe-oracle | grep "DATABASE IS READY"
    ORACLE_HOST=localhost ORACLE_PORT=1521 ORACLE_SERVICE_NAME=FREEPDB1 \
    ORACLE_USER=system ORACLE_PASSWORD=probe \
    uv run python scripts/probe_types.py oracle

SQL Server, on the 2022 image the tests pin (``ACCEPT_EULA=Y`` accepts
Microsoft's licence terms for it)::

    docker run -d --name probe-mssql -p 1433:1433 -e ACCEPT_EULA=Y \
      -e MSSQL_SA_PASSWORD='Probe_types_1' mcr.microsoft.com/mssql/server:2022-latest
    MSSQL_HOST=localhost MSSQL_DATABASE=master MSSQL_USER=sa \
    MSSQL_PASSWORD='Probe_types_1' MSSQL_ENCRYPT=false \
    uv run python scripts/probe_types.py mssql

Each row prints a verdict, the Arrow type and the round-tripped value:

* ``EXACT``   -- the declared type came back unchanged.
* ``WIDENED`` -- still fixed-point, but a wider precision or scale. An engine
  widening the result of a SUM is doing the right thing; a widened *cast* is
  the engine's own decimal rules and is recorded, not judged.
* ``FAMILY``  -- the right family, a different width (an int8 where the model
  said integer). Value-dependent widths are worth knowing about: two pages of
  one column can disagree.
* ``TEXT``    -- a number carried as a string with every digit intact. ADBC
  does this for Postgres NUMERIC, whose precision Arrow's decimal cannot hold;
  ``db_executor`` parses the cells back to ``Decimal``. Nothing is lost, which
  is why it is not ``LOSSY``.
* ``LOSSY``   -- the fixed-point type became a float, or a string that does not
  carry the digits. This is the one that silently costs money.
"""

from __future__ import annotations

import datetime
import json
import sys
import traceback
from typing import Any

import pyarrow as pa

#: ``(label, SQL literal spliced into the cast, OBML type, wrap in SUM)``.
#: The aggregate cases are here because an aggregate is where an engine
#: actually decides a result precision, and it is the shape every OBSL
#: measure has.
CASES: list[tuple[str, str, str, bool]] = [
    ("decimal(18,2)", "2.55", "decimal(18, 2)", False),
    ("decimal(38,9)", "2.123456789", "decimal(38, 9)", False),
    # 19 significant digits (17 + 2), so this needs decimal(19, 2) and the
    # label has to say so: the published table's first column is the *declared*
    # type, and a row labelled decimal(18,2) beside a CAST to DECIMAL(19, 2)
    # publishes a declaration nobody made.
    ("decimal(19,2) big", "12345678901234567.89", "decimal(19, 2)", False),
    ("SUM decimal(18,2)", "2.55", "decimal(18, 2)", True),
    ("integer", "42", "integer", False),
    ("bigint", "9007199254740993", "bigint", False),
    ("double", "2.5", "double", False),
    ("string", "'x'", "string", False),
    ("boolean", "1", "boolean", False),
    ("date", "'2026-08-15'", "date", False),
    ("timestamp", "'2026-08-15 13:45:00'", "timestamp", False),
]

#: The Arrow type a faithful driver hands back for each non-decimal OBML type.
#: ``timestamp`` is deliberately absent: any unit counts, but a zone does not,
#: which :func:`_timestamp_verdict` checks separately.
EXPECTED: dict[str, pa.DataType] = {
    "integer": pa.int32(),
    "bigint": pa.int64(),
    "double": pa.float64(),
    "string": pa.string(),
    "boolean": pa.bool_(),
    "date": pa.date32(),
}

#: Engines whose ``SELECT`` needs a FROM clause for a bare scalar expression.
#: Engines that will not select from nothing. BigQuery takes a bare constant but
#: refuses to aggregate one - "Aggregate function SUM not allowed in SELECT
#: without FROM clause" - and the aggregate cases are the ones worth measuring,
#: since an aggregate is where an engine decides a result precision. So it gets
#: a row source rather than losing those cases: skipping them printed nothing at
#: all, which reads as a missing row rather than a case that was never run.
FROM_SUFFIX: dict[str, str] = {
    "dremio": " FROM (VALUES (1))",
    "bigquery": " FROM (SELECT 1)",
}

ENGINES = (
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "snowflake",
    "bigquery",
    "databricks",
    "dremio",
    "oracle",
    "mssql",
)


def _today() -> str:
    """UTC date the measurement was taken, for the published matrix."""
    return datetime.datetime.now(datetime.UTC).date().isoformat()


def _family(t: pa.DataType) -> str:
    for name, test in (
        ("decimal", pa.types.is_decimal),
        ("integer", pa.types.is_integer),
        ("floating", pa.types.is_floating),
        ("boolean", pa.types.is_boolean),
        ("date", pa.types.is_date),
        ("timestamp", pa.types.is_timestamp),
        ("null", pa.types.is_null),
    ):
        if test(t):
            return name
    if pa.types.is_string(t) or pa.types.is_large_string(t):
        return "string"
    # ADBC wraps PostgreSQL NUMERIC as an opaque string extension type rather
    # than narrowing it to decimal128, so the storage type is what matters.
    storage = getattr(t, "storage_type", None)
    if storage is not None and pa.types.is_string(storage):
        return "string"
    return str(t)


def _is_exact_text_decimal(got: pa.DataType) -> bool:
    """Whether *got* is a number carried as text, with its digits intact.

    ADBC wraps Postgres NUMERIC in ``arrow.opaque[storage_type=string,
    type_name=numeric]`` because the type is arbitrary precision with NaN and
    Infinity, Arrow's ``decimal128`` caps at 38 digits and needs the scale up
    front, and typmod is ``-1`` for a computed expression. Every digit
    survives, and ``db_executor`` parses the cells back to ``Decimal`` before a
    caller sees them - so this is not the float-or-string downgrade ``LOSSY``
    is for, and calling it that contradicted this file's own definition.
    """
    type_name = getattr(got, "type_name", None)
    storage = getattr(got, "storage_type", None)
    if not isinstance(type_name, str) or storage is None:
        return False
    return pa.types.is_string(storage) and any(
        token in type_name.lower() for token in ("numeric", "decimal")
    )


def _decimal_verdict(obml: str, got: pa.DataType) -> str:
    precision, scale = (int(x) for x in obml[obml.index("(") + 1 : -1].split(","))
    if _is_exact_text_decimal(got):
        return "TEXT    exact digits"
    if not pa.types.is_decimal(got):
        return f"LOSSY   {_family(got)}"
    if (got.precision, got.scale) == (precision, scale):
        return "EXACT"
    return f"WIDENED {got}"


def _timestamp_verdict(got: pa.DataType) -> str:
    if not pa.types.is_timestamp(got):
        return f"LOSSY   {_family(got)}"
    # OBML's cast vocabulary has one timestamp and it is the naive one, so a
    # zone here is a zone the model never declared.
    return "EXACT" if got.tz is None else f"ZONED   tz={got.tz}"


def verdict(obml: str, got: pa.DataType) -> str:
    """Judge the returned Arrow type against what the model declared."""
    if obml.startswith("decimal"):
        return _decimal_verdict(obml, got)
    if obml == "timestamp":
        return _timestamp_verdict(got)
    want = {"integer": "integer", "bigint": "integer", "double": "floating"}.get(obml, obml)
    if _family(got) != want:
        return f"LOSSY   {_family(got)}"
    expected = EXPECTED[obml]
    return "EXACT" if got == expected else f"FAMILY  {got}"


def render(engine: str) -> list[tuple[str, str, str]]:
    """:data:`CASES` as *engine* would emit them: (label, OBML type, SQL)."""
    from orionbelt.ast.nodes import FunctionCall, RawSQL
    from orionbelt.dialect.registry import DialectRegistry
    from orionbelt.models.types import parse_data_type

    dialect = DialectRegistry.get(engine)
    out: list[tuple[str, str, str]] = []
    for label, literal, obml_type, aggregate in CASES:
        expr: Any = dialect.cast_to_obml_type(RawSQL(sql=literal), parse_data_type(obml_type))
        if aggregate:
            expr = FunctionCall(name="SUM", args=[expr])
        out.append((label, obml_type, dialect.compile_expr(expr)))
    return out


def fetch(engine: str, sql: str) -> pa.Table:
    from ob_flight.db_router import get_connection

    with get_connection(engine) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(sql + FROM_SUFFIX.get(engine, ""))
            return cursor.fetch_arrow_table()
        finally:
            cursor.close()


class EngineUnreachableError(RuntimeError):
    """No case got an answer, so there is nothing to report about the engine."""


def measure(engine: str) -> dict[str, dict[str, str]]:
    """Run every case against *engine* and return its row of the matrix.

    Keyed by case label, so a caller comparing two runs compares like with
    like even if the case list grows.

    Raises :class:`EngineUnreachableError` when not one case came back. The
    per-case retry below exists so a single unsupported cast cannot blank an
    engine, but it cannot tell "this cast failed" from "nothing answered", and
    on a dead connection it turns one connection error into a full row of
    them. That row then reads as eleven measured failures, which is a claim
    about the engine rather than about the connection - and in JSON it is
    worse, because a published matrix showing a blank row claims a measurement
    nobody took.
    """
    cases = render(engine)
    tables: dict[int, pa.Table] = {}
    row: dict[str, dict[str, str]] = {}
    try:
        combined = "SELECT " + ", ".join(f"{sql} AS c{i}" for i, (_, _, sql) in enumerate(cases))
        table = fetch(engine, combined)
        tables = {i: table.select([i]) for i in range(len(cases))}
    except Exception:
        # One unsupported cast must not blank the whole engine: retry per case
        # so the rest of the matrix still gets filled in.
        for i, (label, _, sql) in enumerate(cases):
            try:
                tables[i] = fetch(engine, f"SELECT {sql} AS c{i}")
            except Exception as exc:  # noqa: BLE001 — a failure is a result here
                detail = str(exc).splitlines()[0][:64] if str(exc).strip() else type(exc).__name__
                row[label] = {"verdict": "ERR", "arrow": "", "detail": detail}
    for i, (label, obml_type, _) in enumerate(cases):
        table = tables.get(i)
        if table is None:
            continue
        arrow_type = table.schema.field(0).type
        row[label] = {
            "verdict": verdict(obml_type, arrow_type),
            "arrow": str(arrow_type),
            "value": repr(table.column(0)[0].as_py()),
        }
    if not tables:
        detail = next((c.get("detail", "") for c in row.values()), "")
        raise EngineUnreachableError(detail or "no case returned a result")
    return row


def probe(engine: str) -> dict[str, dict[str, str]]:
    print(f"\n===== {engine}")
    row = measure(engine)
    for label, cell in row.items():
        if cell["verdict"] == "ERR":
            print(f"  {label:19} ERR     {cell['detail']}")
        else:
            print(f"  {label:19} {cell['verdict']:24} {cell['arrow']:28} {cell['value']}")
    return row


def main(argv: list[str]) -> int:
    requested = [a for a in argv[1:] if a != "--json"]
    as_json = "--json" in argv[1:]
    if not requested:
        print(f"usage: probe_types.py [--json] <{' | '.join(ENGINES)} | all>", file=sys.stderr)
        return 2
    engines = list(ENGINES) if requested == ["all"] else requested
    unknown = [e for e in engines if e not in ENGINES]
    if unknown:
        print(f"unknown engine(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    matrix: dict[str, dict[str, dict[str, str]]] = {}
    for engine in engines:
        try:
            matrix[engine] = measure(engine) if as_json else probe(engine)
        except EngineUnreachableError as exc:
            # The normal state for an engine with no live target. Omitted from
            # JSON rather than recorded as empty, because a published matrix
            # showing a blank row claims a measurement nobody took.
            if as_json:
                print(f"unreachable: {engine}: {exc}", file=sys.stderr)
            else:
                # ``probe`` has already printed the engine header.
                print(f"  UNREACHABLE  {exc}")
        except Exception:
            # A probe bug rather than a dead connection; show it as one.
            if as_json:
                print(f"failed: {engine}", file=sys.stderr)
            else:
                print("  FAILED")
            traceback.print_exc(limit=2)
    if as_json:
        json.dump(
            {"measured": _today(), "engines": matrix},
            sys.stdout,
            indent=2,
            sort_keys=True,
        )
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
