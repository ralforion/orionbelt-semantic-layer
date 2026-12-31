# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Execution matrix for the portable function catalog.

Every canonical call in ``models/functions.py`` is rendered for the vendor's
dialect, executed there, and compared to the value the catalog documents. This
is the part that catches the divergences a compile-only golden cannot: an
engine whose ``concat`` drops a NULL, whose ``length`` counts bytes, or whose
``split_part`` hands back the last field instead of an empty string. Those
return wrong *numbers and strings*, not errors.

DuckDB is the oracle — the canonical form runs there unchanged — so its column
doubles as a check that the catalog's documented values are the ones DuckDB
actually produces.

Dremio has no fixture here and is the one dialect the matrix does not cover;
its renderings are derived from Dremio's published function reference.

Gated by the ``docker`` pytest marker::

    uv run pytest -m docker tests/integration/drift/vendor_exec/test_function_exec.py
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import orionbelt.dialect  # noqa: F401  -- triggers dialect registrations
from orionbelt.ast.nodes import Cast, FunctionCall, InTimeZone, Literal, RawSQL
from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula
from orionbelt.compiler.expr_rewrite import map_nodes
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.functions import FUNCTION_CATALOG, FunctionSpec
from orionbelt.models.semantic import TimeGrain, WeekStart

from ._catalog_values import matches as _matches
from .conftest import VendorTarget

pytestmark = pytest.mark.docker

CATALOG = list(FUNCTION_CATALOG.values())

#: The engines that store the empty string as NULL: a value the catalog writes
#: ``''`` comes back NULL there, and no SQL can return it otherwise.
NO_EMPTY_STRING = frozenset({"oracle"})


def _assert_catalog_values(spec: FunctionSpec, vendor: VendorTarget) -> None:
    """Execute every example of *spec* on *vendor* in one round trip."""
    engine = DialectRegistry.get(vendor.dialect)
    projections = []
    for index, example in enumerate(spec.examples):
        ast = parse_expression(tokenize_metric_formula(example.call))
        projections.append(f"{engine.compile_expr(ast)} AS c{index}")
    sql = "SELECT " + ", ".join(projections)

    row = vendor.execute(sql)[0]
    values = list(row.values())
    empty = None if vendor.dialect in NO_EMPTY_STRING else ""
    mismatches = [
        f"{example.call} -> {values[index]!r}, catalog says {example.expect!r}"
        for index, example in enumerate(spec.examples)
        if not _matches(empty if example.expect == "" else example.expect, values[index])
    ]
    assert not mismatches, (
        f"{vendor.name} disagrees with the catalog on '{spec.name}':\n  "
        + "\n  ".join(mismatches)
        + f"\nSQL: {sql}"
    )


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_duckdb_function_exec(spec: FunctionSpec, vendor_duckdb: VendorTarget) -> None:
    """DuckDB — the oracle the canonical forms are defined against."""
    _assert_catalog_values(spec, vendor_duckdb)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_postgres_function_exec(spec: FunctionSpec, vendor_postgres: VendorTarget) -> None:
    """Postgres 16 testcontainer."""
    _assert_catalog_values(spec, vendor_postgres)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_oracle_function_exec(spec: FunctionSpec, vendor_oracle: VendorTarget) -> None:
    """Oracle Free 23ai testcontainer."""
    _assert_catalog_values(spec, vendor_oracle)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_mssql_function_exec(spec: FunctionSpec, vendor_mssql: VendorTarget) -> None:
    """SQL Server 2022 testcontainer."""
    _assert_catalog_values(spec, vendor_mssql)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_mysql_function_exec(spec: FunctionSpec, vendor_mysql: VendorTarget) -> None:
    """MySQL 8 testcontainer."""
    _assert_catalog_values(spec, vendor_mysql)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_clickhouse_function_exec(spec: FunctionSpec, vendor_clickhouse: VendorTarget) -> None:
    """ClickHouse testcontainer."""
    _assert_catalog_values(spec, vendor_clickhouse)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_snowflake_function_exec(spec: FunctionSpec, vendor_snowflake: VendorTarget) -> None:
    """Live Snowflake account."""
    _assert_catalog_values(spec, vendor_snowflake)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_bigquery_function_exec(spec: FunctionSpec, vendor_bigquery: VendorTarget) -> None:
    """Live BigQuery project."""
    _assert_catalog_values(spec, vendor_bigquery)


@pytest.mark.parametrize("spec", CATALOG, ids=lambda s: s.name)
def test_databricks_function_exec(spec: FunctionSpec, vendor_databricks: VendorTarget) -> None:
    """Live Databricks SQL warehouse."""
    _assert_catalog_values(spec, vendor_databricks)


# ---------------------------------------------------------------------------
# settings.weekStart — the one catalog rule a model can change
# ---------------------------------------------------------------------------

_WEEK_CASES: list[tuple[str, str, str | int]] = [
    # 2026-08-15 is a Saturday. Its Monday is the 10th, its Sunday the 9th.
    ("date_trunc('week', DATE '2026-08-15')", "monday", "2026-08-10"),
    ("date_trunc('week', DATE '2026-08-15')", "sunday", "2026-08-09"),
    # 2026-08-09 is a Sunday, so it opens a week under one calendar and closes
    # the previous one under the other: the difference to the 15th differs.
    ("date_diff('week', DATE '2026-08-09', DATE '2026-08-15')", "monday", 1),
    ("date_diff('week', DATE '2026-08-09', DATE '2026-08-15')", "sunday", 0),
    # A timestamp input: the start of a week is midnight, so a rewrite that
    # subtracts days from the value rather than from its day keeps 13:45 and
    # fails here. Snowflake and Dremio did exactly that.
    ("date_trunc('week', TIMESTAMP '2026-08-15 13:45:00')", "monday", "2026-08-10"),
    ("date_trunc('week', TIMESTAMP '2026-08-15 13:45:00')", "sunday", "2026-08-09"),
]


def _assert_week_start(vendor: VendorTarget) -> None:
    """Execute both calendars, rather than trusting either engine's default.

    Covers both roads to a weekly bucket: the catalog function an author
    writes, and the ``timeGrain: week`` a dimension declares. They render
    through one implementation, and this is what proves they agree on data.
    """
    engine = DialectRegistry.get(vendor.dialect)
    failures = []
    for week_start, expected in (("monday", "2026-08-10"), ("sunday", "2026-08-09")):
        engine.week_start = WeekStart(week_start)
        grain = engine.render_time_grain(
            Cast(expr=Literal.string("2026-08-15"), type_name="date"), TimeGrain.WEEK
        )
        actual = next(
            iter(vendor.execute(f"SELECT {engine.compile_expr(grain)} AS c0")[0].values())
        )
        if not _matches(expected, actual):
            failures.append(
                f"timeGrain week under weekStart={week_start}: {actual!r} != {expected!r}"
            )
    for call, week_start, expected in _WEEK_CASES:
        engine.week_start = WeekStart(week_start)
        ast = parse_expression(tokenize_metric_formula(call))
        sql = f"SELECT {engine.compile_expr(ast)} AS c0"
        actual = next(iter(vendor.execute(sql)[0].values()))
        if not _matches(expected, actual):
            failures.append(f"{call} under weekStart={week_start}: {actual!r} != {expected!r}")
    assert not failures, f"{vendor.name}:\n  " + "\n  ".join(failures)


def test_duckdb_week_start(vendor_duckdb: VendorTarget) -> None:
    _assert_week_start(vendor_duckdb)


def test_postgres_week_start(vendor_postgres: VendorTarget) -> None:
    _assert_week_start(vendor_postgres)


def test_oracle_week_start(vendor_oracle: VendorTarget) -> None:
    _assert_week_start(vendor_oracle)


def test_mssql_week_start(vendor_mssql: VendorTarget) -> None:
    _assert_week_start(vendor_mssql)


def test_mysql_week_start(vendor_mysql: VendorTarget) -> None:
    _assert_week_start(vendor_mysql)


def test_clickhouse_week_start(vendor_clickhouse: VendorTarget) -> None:
    _assert_week_start(vendor_clickhouse)


def test_snowflake_week_start(vendor_snowflake: VendorTarget) -> None:
    _assert_week_start(vendor_snowflake)


def test_bigquery_week_start(vendor_bigquery: VendorTarget) -> None:
    _assert_week_start(vendor_bigquery)


def test_databricks_week_start(vendor_databricks: VendorTarget) -> None:
    _assert_week_start(vendor_databricks)


# ---------------------------------------------------------------------------
# settings.queryTimezone — the frame every timestamp column is read in
# ---------------------------------------------------------------------------

# The instant 2026-08-09 22:30 UTC is 00:30 on Monday the 10th in Zagreb, so a
# conversion that works moves the value across a day *and* a week boundary.
_TZ_INSTANT = "2026-08-09 22:30:00"
_TZ_EXPECTED_WALL_CLOCK = "2026-08-10 00:30:00"


def _tz_node() -> InTimeZone:
    return InTimeZone(
        expr=Cast(expr=Literal.string(_TZ_INSTANT), type_name="timestamp"),
        zone="Europe/Zagreb",
        from_zone="UTC",
    )


def _assert_timezone_conversion(vendor: VendorTarget) -> None:
    """A naive UTC timestamp read in the model's zone, executed."""
    engine = DialectRegistry.get(vendor.dialect)
    sql = f"SELECT {engine.compile_expr(_tz_node())} AS c0"
    actual = next(iter(vendor.execute(sql)[0].values()))
    # Engines differ on whether the result carries an offset; the wall clock is
    # what the model asked for.
    assert str(actual)[:19] == _TZ_EXPECTED_WALL_CLOCK, f"{vendor.name}: {actual!r}\nSQL: {sql}"


def test_duckdb_query_timezone(vendor_duckdb: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_duckdb)


def test_postgres_query_timezone(vendor_postgres: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_postgres)


def test_oracle_query_timezone(vendor_oracle: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_oracle)


def test_mssql_query_timezone(vendor_mssql: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_mssql)


def test_mysql_query_timezone(vendor_mysql: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_mysql)


def test_clickhouse_query_timezone(vendor_clickhouse: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_clickhouse)


def test_snowflake_query_timezone(vendor_snowflake: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_snowflake)


def test_bigquery_query_timezone(vendor_bigquery: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_bigquery)


def test_databricks_query_timezone(vendor_databricks: VendorTarget) -> None:
    _assert_timezone_conversion(vendor_databricks)


# Today, in the query zone. The two zones are 25 hours apart, so their dates
# always differ: a today that ignored the zone would get one of them wrong,
# whatever zone the session runs in.
_TODAY_ZONES = ("Pacific/Kiritimati", "Pacific/Pago_Pago")


def _assert_today_in_query_zone(vendor: VendorTarget) -> None:
    """``current_date()`` under ``queryTimezone``, executed, against the clock."""

    def today(zone: str) -> str:
        engine = DialectRegistry.get(vendor.dialect)
        engine.today_zone = zone
        return engine.compile_expr(FunctionCall(name="current_date", args=[]))

    def dates() -> list[str]:
        return [datetime.now(ZoneInfo(zone)).date().isoformat() for zone in _TODAY_ZONES]

    sql = "SELECT " + ", ".join(f"{today(zone)} AS c{i}" for i, zone in enumerate(_TODAY_ZONES))
    # Midnight may pass in a zone while the query runs: either date is its today.
    before = dates()
    row = list(vendor.execute(sql)[0].values())
    after = dates()
    for i, zone in enumerate(_TODAY_ZONES):
        got = str(row[i])[:10]
        assert got in {before[i], after[i]}, f"{vendor.name} {zone}: {got!r}\nSQL: {sql}"


def test_duckdb_today_in_query_zone(vendor_duckdb: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_duckdb)


def test_postgres_today_in_query_zone(vendor_postgres: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_postgres)


def test_oracle_today_in_query_zone(vendor_oracle: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_oracle)


def test_mssql_today_in_query_zone(vendor_mssql: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_mssql)


def test_mysql_today_in_query_zone(vendor_mysql: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_mysql)


def test_clickhouse_today_in_query_zone(vendor_clickhouse: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_clickhouse)


def test_snowflake_today_in_query_zone(vendor_snowflake: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_snowflake)


def test_bigquery_today_in_query_zone(vendor_bigquery: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_bigquery)


def test_databricks_today_in_query_zone(vendor_databricks: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_databricks)


def test_dremio_today_in_query_zone(vendor_dremio: VendorTarget) -> None:
    _assert_today_in_query_zone(vendor_dremio)


# --- round over a float column -----------------------------------------------
#
# The catalog examples are literals, and a literal is not a float everywhere:
# ``2.5`` is ``numeric`` to PostgreSQL and ``DECIMAL`` to MySQL, so
# ``_assert_catalog_values`` was executing ``round`` against the one type those
# engines already round the way the catalog wants. It passed while
# ``round(2.5)`` over a ``double precision`` column returned 2.
#
# ClickHouse, PostgreSQL and MySQL all round ties to even for their float type
# and away from zero for their decimal type, all three documented. So the tie
# has to be executed against *both* types, per engine, or half the behaviour
# stays untested.

#: How each engine spells a float-typed and an exact-decimal-typed value.
_NUMERIC_TYPES: dict[str, tuple[str, str]] = {
    "duckdb": ("CAST({v} AS DOUBLE)", "CAST({v} AS DECIMAL(9, 1))"),
    "mssql": ("CAST({v} AS FLOAT)", "CAST({v} AS DECIMAL(9, 1))"),
    "postgres": ("CAST({v} AS double precision)", "CAST({v} AS numeric)"),
    "mysql": ("CAST({v} AS DOUBLE)", "CAST({v} AS DECIMAL(9, 1))"),
    "clickhouse": ("toFloat64({v})", "toDecimal64({v}, 1)"),
    "snowflake": ("CAST({v} AS float)", "CAST({v} AS number(9, 1))"),
    "bigquery": ("CAST({v} AS FLOAT64)", "CAST({v} AS NUMERIC)"),
    "databricks": ("CAST({v} AS DOUBLE)", "CAST({v} AS DECIMAL(9, 1))"),
    "oracle": ("CAST({v} AS BINARY_DOUBLE)", "CAST({v} AS NUMBER(9, 1))"),
}

#: Ties the catalog documents as going away from zero.
_ROUND_TIES = [("2.5", 3), ("3.5", 4), ("-2.5", -3), ("0.5", 1)]


def _assert_round_ties_by_type(vendor: VendorTarget) -> None:
    """``round`` over a float column and over a decimal column, executed."""
    engine = DialectRegistry.get(vendor.dialect)
    float_cast, decimal_cast = _NUMERIC_TYPES[vendor.dialect]

    projections, expected = [], []
    for index, (value, want) in enumerate(_ROUND_TIES):
        for kind, cast in (("f", float_cast), ("d", decimal_cast)):
            # RawSQL, not a parsed column ref: the point is the *typed* argument,
            # and only the engine's own cast spelling pins the type.
            ast = FunctionCall(name="round", args=[RawSQL(sql=cast.format(v=value))])
            projections.append(f"{engine.compile_expr(ast)} AS c{kind}{index}")
            expected.append((f"round({value}) [{'float' if kind == 'f' else 'decimal'}]", want))

    sql = "SELECT " + ", ".join(projections)
    values = list(vendor.execute(sql)[0].values())
    mismatches = [
        f"{label} -> {values[i]!r}, catalog says {want!r}"
        for i, (label, want) in enumerate(expected)
        if values[i] is None or float(values[i]) != float(want)
    ]
    assert not mismatches, (
        f"{vendor.name} rounds ties the wrong way:\n  " + "\n  ".join(mismatches) + f"\nSQL: {sql}"
    )


def test_duckdb_round_ties_by_type(vendor_duckdb: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_duckdb)


def test_postgres_round_ties_by_type(vendor_postgres: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_postgres)


def test_oracle_round_ties_by_type(vendor_oracle: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_oracle)


def test_mssql_round_ties_by_type(vendor_mssql: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_mssql)


def test_mysql_round_ties_by_type(vendor_mysql: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_mysql)


def test_clickhouse_round_ties_by_type(vendor_clickhouse: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_clickhouse)


def test_snowflake_round_ties_by_type(vendor_snowflake: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_snowflake)


def test_bigquery_round_ties_by_type(vendor_bigquery: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_bigquery)


def test_databricks_round_ties_by_type(vendor_databricks: VendorTarget) -> None:
    _assert_round_ties_by_type(vendor_databricks)


# --- the boundary of the ClickHouse rewrite ----------------------------------
#
# ClickHouse's own ROUND is already away-from-zero for Decimal*, so the rewrite
# exists for Float64 alone - but it cannot be applied to one type and not the
# other, because nothing distinguishes them when the SQL is built.
#
# Adding a half of scale n+1 promotes a Decimal256 to Decimal(76, n+1), and a
# value with more than 76-(n+1) integer digits then wraps. Measured, that is
# silent: it returns a sign-flipped number rather than raising, and no guard
# helps, because ClickHouse resolves the result type and converts before it
# evaluates any condition.
#
# What bounds the damage is that the two conditions cannot both be interesting.
# Decimal256 holds 76 digits, so needing i > 76-(n+1) integer digits forces the
# scale to n or less, and a value whose scale is already n or less is unchanged
# by rounding to n places. **Every value the rewrite corrupts is one it did not
# need to touch.** This test pins that: wherever rounding actually does
# something, the rewrite agrees with ClickHouse's own ROUND.

#: (integer digits, scale, digit count). Every row has scale > digits, so the
#: rounding is real, and each sits as close to the overflow edge as it can.
_CH_DECIMAL_ROUNDING = [
    (75, 1, 0),  # one digit under the edge for n=0
    (74, 2, 1),  # one digit under the edge for n=1
    (73, 3, 2),
    (60, 16, 2),
    (20, 3, 2),
]


def test_clickhouse_round_agrees_with_native_wherever_rounding_matters(
    vendor_clickhouse: VendorTarget,
) -> None:
    """The rewrite must match ClickHouse's own ROUND on every Decimal256 whose
    scale exceeds the digit count, right up to the width of the type.
    """
    engine = DialectRegistry.get(vendor_clickhouse.dialect)
    mismatches = []
    for integer_digits, scale, digits in _CH_DECIMAL_ROUNDING:
        literal = "9" * integer_digits + "." + "9" * scale
        value = f"toDecimal256('{literal}', {scale})"
        ast = FunctionCall(name="round", args=[RawSQL(sql=value), Literal.number(digits)])
        sql = f"SELECT {engine.compile_expr(ast)} AS ours, round({value}, {digits}) AS native"
        row = list(vendor_clickhouse.execute(sql)[0].values())
        if str(row[0]) != str(row[1]):
            mismatches.append(
                f"i={integer_digits} s={scale} n={digits}: ours={row[0]!r} native={row[1]!r}"
            )
    assert not mismatches, (
        "the round rewrite diverges from ClickHouse's own ROUND where the "
        "rounding is real:\n  " + "\n  ".join(mismatches)
    )


#: (integer digits, scale, digit count) where the rewrite is known to be wrong.
#: Scale <= digits in every row, so ClickHouse's own ROUND returns the value
#: untouched and there was nothing to do.
_CH_DECIMAL_OVERFLOW = [
    (76, 0, 1),
    (75, 0, 1),
    (76, 0, 2),
]


def test_clickhouse_round_is_known_wrong_for_a_full_width_decimal(
    vendor_clickhouse: VendorTarget,
) -> None:
    """Pin the limitation rather than leave it to the prose.

    These are the values the rewrite spoils: a Decimal256 wide enough that
    adding a half of scale n+1 overflows it, which by the arithmetic above can
    only happen when its scale is already n or less and the round is therefore
    the identity. Every route out was measured and none works - an ``if`` guard
    overflows in the branch it was meant to avoid, ``toDecimal256`` wraps
    instead of raising and drifts floats on the way, and dispatching on
    ``toTypeName`` does not help because the result type is resolved and
    converted before the condition is folded, even though the test is constant.

    **If this test starts failing, that is good news**: something now handles
    the case, and the limit should come out of
    :meth:`ClickHouseDialect._round_half_sql`, the catalog ``semantics`` for
    ``round``, ``docs/guide/functions.md`` and the changelog, along with this
    test.
    """
    engine = DialectRegistry.get(vendor_clickhouse.dialect)
    still_correct = []
    for integer_digits, scale, digits in _CH_DECIMAL_OVERFLOW:
        literal = "9" * integer_digits + ("." + "9" * scale if scale else "")
        value = f"toDecimal256('{literal}', {scale})"
        ast = FunctionCall(name="round", args=[RawSQL(sql=value), Literal.number(digits)])
        sql = f"SELECT {engine.compile_expr(ast)} AS ours, round({value}, {digits}) AS native"
        row = list(vendor_clickhouse.execute(sql)[0].values())
        if str(row[0]) == str(row[1]):
            still_correct.append(f"i={integer_digits} s={scale} n={digits}")
    assert not still_correct, (
        "the ClickHouse Decimal256 overflow no longer reproduces for "
        f"{still_correct}, so the rewrite now handles a case the docs say it "
        "does not. Take the limit out of the dialect, the catalog semantics, "
        "the guide and the changelog, and delete this test."
    )


# --- a ClickHouse FixedString must answer like the same String ---------------
#
# ClickHouse pads a FixedString to its declared width with NUL bytes, and they
# count as content. TPC-DS types its CHAR columns that way, following
# ClickHouse's own published DDL, so this is how a real schema arrives.
#
# The invariant is simple and needs no second engine: the same characters, held
# as FixedString or as String, must give a catalog function the same answer.

#: One call per string entry, with {X} standing in for the subject.
_STRING_CALLS = [
    "length({X})",
    "substring({X}, 2, 3)",
    "upper({X})",
    "lower({X})",
    "trim({X})",
    "ltrim({X})",
    "rtrim({X})",
    "concat({X}, '|')",
    "replace({X}, 'oo', 'XX')",
    "position('ook', {X})",
    "split_part({X}, 'o', 1)",
    "lpad({X}, 8, '*')",
    "rpad({X}, 8, '*')",
    "starts_with({X}, 'Bo')",
    "ends_with({X}, 'ks')",
]


def test_clickhouse_fixedstring_answers_like_a_string(
    vendor_clickhouse: VendorTarget,
) -> None:
    """Every catalog string function, over 'Books' held both ways.

    Before the coercion 13 of these 15 disagreed: ``length`` answered 50,
    ``upper`` came back still carrying 45 NULs, ``ends_with(x, 'ks')`` was
    **false**, and ``replace`` and ``split_part`` raised outright.
    """
    engine = DialectRegistry.get(vendor_clickhouse.dialect)
    mismatches = []
    for template in _STRING_CALLS:
        ast = parse_expression(tokenize_metric_formula(template.format(X="'Books'")))

        def as_column(node: object, column: str = "") -> object:
            return (
                RawSQL(sql=column) if isinstance(node, Literal) and node.value == "Books" else None
            )

        fixed = engine.compile_expr(
            map_nodes(ast, lambda n: as_column(n, "toFixedString('Books', 50)"))
        )
        plain = engine.compile_expr(map_nodes(ast, lambda n: as_column(n, "toString('Books')")))
        row = list(
            vendor_clickhouse.execute(f"SELECT {fixed} AS fixed, {plain} AS plain")[0].values()
        )
        if str(row[0]) != str(row[1]):
            mismatches.append(f"{template.format(X='col')}: fixed={row[0]!r} string={row[1]!r}")
    assert not mismatches, (
        "a FixedString answers differently from the same String:\n  " + "\n  ".join(mismatches)
    )
