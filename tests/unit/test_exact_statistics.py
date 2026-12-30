# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Exact statistics of integers and decimals on Dremio, Snowflake, PostgreSQL and MySQL.

Dremio's variance and covariance and Snowflake's covariance, correlation and
regression subtract sums of squares or products as doubles and cancel far from
zero: 0 for the variance of 10^9 + 0..9 on Dremio, 0 for a covariance of 18.5
there on Snowflake. PostgreSQL's covariance, correlation and regression and
MySQL's variance read a value past a double's 53 bits as a double: 0 for the
variance of 10^17 + 0..5. They are computed from exact moments instead
(``Dialect.exact_statistic``). These tests pin which measures are rewritten and
the shape of the SQL; the vendor suite (``test_exact_statistics_exec``) runs it
against the exact statistic.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.query import QueryObject, QuerySelect
from orionbelt.parser import ReferenceResolver, TrackedLoader

#: (measure, column, aggregation), each a plain statistic of one column.
STATISTICS = [
    ("Qty Variance", "Qty", "variance"),
    ("Qty Var Pop", "Qty", "var_pop"),
    ("Qty Stddev", "Qty", "stddev"),
    ("Qty Stddev Pop", "Qty", "stddev_pop"),
    ("Price Variance", "Price", "variance"),
    ("Loose Variance", "Loose", "variance"),
    ("Amount Variance", "Amount", "variance"),
    ("Fine Variance", "Fine", "variance"),
    ("Finest Variance", "Finest", "variance"),
]

#: The two-column statistics.
PAIRED = ("covar_samp", "covar_pop", "corr", "regr_slope", "regr_intercept")

MODEL_YAML = (
    """
version: "1.0"
dataObjects:
  Charges:
    code: charges
    columns:
      Day: {code: day, abstractType: int}
      Qty: {code: qty, abstractType: int}
      Price: {code: price, abstractType: decimal, sqlPrecision: 18, sqlScale: 2}
      Loose: {code: loose, abstractType: decimal}
      Amount: {code: amount, abstractType: float}
      Fine: {code: fine, abstractType: decimal, sqlPrecision: 38, sqlScale: 37}
      Finest: {code: finest, abstractType: decimal, sqlPrecision: 38, sqlScale: 38}
      Deep: {code: deep, abstractType: decimal, sqlPrecision: 38, sqlScale: 25}
      Deeper: {code: deeper, abstractType: decimal, sqlPrecision: 38, sqlScale: 26}
dimensions:
  Day: {dataObject: Charges, column: Day, resultType: int}
measures:
"""
    + "".join(
        f"  {name}: {{columns: [{{dataObject: Charges, column: {column}}}], "
        f"aggregation: {aggregation}, resultType: float}}\n"
        for name, column, aggregation in STATISTICS
    )
    + "".join(
        f"  Qty {other} {aggregation}: {{columns: [{{dataObject: Charges, column: Qty}}, "
        f"{{dataObject: Charges, column: {other}}}], aggregation: {aggregation}, "
        "resultType: float}\n"
        for other in ("Price", "Loose", "Deep", "Deeper")
        for aggregation in PAIRED
    )
    + """\
  Doubled Variance:
    expression: "{[Charges].[Qty]} * 2"
    aggregation: variance
    resultType: float
  Qty Variance Or Zero:
    columns: [{dataObject: Charges, column: Qty}]
    aggregation: variance
    resultType: float
    defaultValue: 0
metrics:
  Spread Ratio:
    expression: "{[Qty Stddev]} / {[Price Variance]}"
"""
)


def _sql(measure: str, dialect: str = "dremio") -> str:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    select = QuerySelect(dimensions=["Day"], measures=[measure])
    return CompilationPipeline().compile(QueryObject(select=select), model, dialect).sql


#: The exact route's mark: the remainder of the sum of the values' units.
EXACT = "MOD(SUM(CAST("


@pytest.mark.parametrize(
    ("measure", "own", "root"),
    [
        ("Qty Variance", "VARIANCE", False),
        ("Qty Var Pop", "VAR_POP", False),
        ("Qty Stddev", "STDDEV", True),
        ("Qty Stddev Pop", "STDDEV_POP", True),
        ("Doubled Variance", "VARIANCE", False),
    ],
)
def test_dremio_computes_an_integer_statistic_from_exact_moments(
    measure: str, own: str, root: bool
) -> None:
    sql = _sql(measure)

    assert EXACT in sql
    assert ("SQRT(" in sql) is root
    # Past the limit Dremio's own statistic, of the same values.
    assert f'ELSE {own}("Charges"."qty"' in sql
    assert "CAST('1E37' AS DOUBLE)" in sql


def test_a_decimal_is_read_in_units_of_its_last_place() -> None:
    sql = _sql("Price Variance")

    assert 'CAST("Charges"."price" AS DECIMAL(38, 2)) * CAST(\'100\' AS DECIMAL(3, 0))' in sql
    # The limit in the values' own terms, and the variance back in them.
    assert "CAST('1E33' AS DOUBLE)" in sql
    assert "CAST('1E4' AS DOUBLE)" in sql


@pytest.mark.parametrize(
    "measure",
    ["Loose Variance", "Amount Variance"],
    ids=["a_decimal_without_its_places", "a_float"],
)
def test_a_value_of_unknown_places_keeps_dremios_own(measure: str) -> None:
    sql = _sql(measure)

    assert EXACT not in sql
    assert "VARIANCE(" in sql


@pytest.mark.parametrize(
    ("measure", "exact"), [("Fine Variance", True), ("Finest Variance", False)]
)
def test_a_decimal_of_38_places_keeps_dremios_own(measure: str, exact: bool) -> None:
    """Its multiplier, 10^38, has a digit more than Dremio's widest decimal."""
    assert (EXACT in _sql(measure)) is exact


def test_a_default_holds_the_exact_statistic() -> None:
    sql = _sql("Qty Variance Or Zero")

    assert EXACT in sql
    assert sql.count("COALESCE(CAST(CASE WHEN COUNT(") + sql.count("COALESCE(CASE WHEN COUNT(") == 1


def test_a_metric_reads_the_exact_statistics() -> None:
    """Each once in the metric's formula, which Dremio writes four times: cast
    and tested, as a double and against its bound, and cast to return it
    (``DremioDialect._compile_checked_cast``)."""
    sql = _sql("Spread Ratio")

    assert sql.count('ELSE STDDEV("Charges"."qty")') == 4
    assert sql.count('ELSE VARIANCE("Charges"."price")') == 4


@pytest.mark.parametrize(
    "dialect", sorted(set(DialectRegistry.available()) - {"dremio", "mysql", "oracle"})
)
def test_the_other_engines_keep_their_own(dialect: str) -> None:
    """Right far from zero there, measured: ``test_statistics_exec``."""
    assert EXACT not in _sql("Qty Variance", dialect)


def test_mysql_sums_in_decimal_65() -> None:
    sql = _sql("Price Variance", "mysql")

    assert "MOD(SUM(CAST(CAST(`Charges`.`price` AS DECIMAL(65, 2))" in sql, sql
    assert "AS DECIMAL(65, 0))" in sql
    # Its limit: sums of squares under 10^63 units, at two places 10^59.
    assert "< CAST('1E59' AS DOUBLE)" in sql
    assert "ELSE VAR_SAMP(`Charges`.`price`)" in sql


@pytest.mark.parametrize(
    ("dialect", "rewritten"),
    [
        ("snowflake", PAIRED),
        ("dremio", ("covar_samp", "covar_pop")),
        ("postgres", PAIRED),
        ("oracle", PAIRED),
    ],
)
def test_a_pair_is_computed_from_exact_moments(dialect: str, rewritten: tuple[str, ...]) -> None:
    for aggregation in rewritten:
        sql = _sql(f"Qty Price {aggregation}", dialect)

        assert EXACT in sql, sql
        # A pair counts only where both of its values are.
        assert 'CASE WHEN "Charges"."price" IS NOT NULL THEN "Charges"."qty" END' in sql
        # Past the limit, the engine's own, as it renders it.
        assert f'{aggregation.upper()}("Charges"."qty", "Charges"."price")' in sql


@pytest.mark.parametrize(
    "dialect",
    sorted(
        set(DialectRegistry.available())
        - {"snowflake", "dremio", "postgres", "mysql", "oracle", "mssql"}
    ),
)
def test_the_other_engines_keep_their_own_covariance(dialect: str) -> None:
    """MySQL and SQL Server have none to keep."""
    assert EXACT not in _sql("Qty Price covar_samp", dialect)


def test_oracle_sums_in_number_38() -> None:
    """Its own rounds in 38 digits and subtracts; the exact sums are ``NUMBER(38)``,
    and the double the statistic is rounded to ``BINARY_DOUBLE``."""
    sql = _sql("Price Variance", "oracle")

    # A value of 19 digits in units, at two places 10^17, is in no sum: Oracle
    # computes the aggregates' arguments whichever branch the CASE takes, and
    # one past NUMBER(38) raised (ORA-01438). Its group keeps Oracle's own.
    guarded = (
        """CASE WHEN ABS(CAST("Charges"."price" AS BINARY_DOUBLE))"""
        """ < CAST('1E17' AS BINARY_DOUBLE) THEN "Charges"."price" END"""
    )
    assert f"MOD(SUM(CAST(CAST({guarded} AS NUMBER(38, 2))" in sql, sql
    assert """MAX(ABS(CAST("Charges"."price" AS BINARY_DOUBLE))) < CAST('1E17'""" in sql
    assert "AS NUMBER(38))" in sql
    # Its limit: sums of squares under 10^37 units, at two places 10^33.
    assert "< CAST('1E33' AS BINARY_DOUBLE)" in sql
    # Past it Oracle's own, the sample variance over NUMBER.
    assert 'ELSE VAR_SAMP(CAST("Charges"."price" AS NUMBER))' in sql
    assert "AS DOUBLE)" not in sql


@pytest.mark.parametrize(
    ("dialect", "measure"),
    [
        ("oracle", "Thou Variance"),
        ("oracle", "Qty Thou covar_samp"),
        ("postgres", "Qty Thou covar_samp"),
    ],
)
def test_a_negative_scale_is_read_as_whole_numbers(dialect: str, measure: str) -> None:
    """``NUMBER(10, -3)`` rounds to thousands: whole numbers, read at no places.
    At their scale, the multiplier was ``DECIMAL(-2, 0)``: ORA-01727. The OBML
    schema refuses a negative ``sqlScale``; a loader that skips it does not."""
    yaml_text = MODEL_YAML.replace(
        "      Day: {code: day, abstractType: int}\n",
        "      Day: {code: day, abstractType: int}\n"
        "      Thou: {code: thou, abstractType: decimal, sqlPrecision: 10, sqlScale: -3}\n",
    ).replace(
        "measures:\n",
        "measures:\n"
        "  Thou Variance: {columns: [{dataObject: Charges, column: Thou}], "
        "aggregation: variance, resultType: float}\n"
        "  Qty Thou covar_samp: {columns: [{dataObject: Charges, column: Qty}, "
        "{dataObject: Charges, column: Thou}], aggregation: covar_samp, resultType: float}\n",
        1,
    )
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    select = QuerySelect(dimensions=["Day"], measures=[measure])
    sql = CompilationPipeline().compile(QueryObject(select=select), model, dialect).sql

    assert EXACT in sql
    assert "(-" not in sql, sql


@pytest.mark.parametrize("measure", ["Fine Variance", "Finest Variance"])
def test_oracle_keeps_its_own_past_19_places(measure: str) -> None:
    """38 digits less the 19 a value may have in units: a decimal of 37 or 38
    places keeps Oracle's own."""
    sql = _sql(measure, "oracle")
    assert EXACT not in sql
    assert "VAR_SAMP(CAST(" in sql


def test_postgres_keeps_its_own_numeric_variance() -> None:
    """``NUMERIC``, exact: only its covariance family reads doubles."""
    assert EXACT not in _sql("Qty Variance", "postgres")
    assert EXACT not in _sql("Price Variance", "postgres")


def test_postgres_sums_in_numeric_under_what_a_double_holds() -> None:
    """``NUMERIC`` holds any sum; the double it is rounded to, 1.8e308."""
    sql = _sql("Qty Price covar_samp", "postgres")

    assert (
        'CAST(CAST(CASE WHEN "Charges"."qty" IS NOT NULL THEN "Charges"."price" END AS NUMERIC)'
        in sql
    )
    assert "AS DOUBLE PRECISION)" in sql
    assert "AS DOUBLE)" not in sql
    # 10^300 units, tested on the exact sums of squares: squared as doubles,
    # values near 10^200 overflowed before the CASE could keep its own.
    assert sql.count("< CAST('1E300' AS NUMERIC)") == 2
    assert "AS DOUBLE PRECISION) * CAST(" not in sql


@pytest.mark.parametrize(("places", "exact"), [(150, True), (151, False)])
def test_postgres_keeps_its_own_past_150_places(places: int, exact: bool) -> None:
    """The route scales by powers of ten written as doubles, up to twice the
    places: PostgreSQL refused ``CAST('1E320' AS DOUBLE PRECISION)`` for a
    ``NUMERIC(162, 160)``, in a branch not taken too."""
    model = f"""
version: "1.0"
dataObjects:
  T:
    code: t
    columns:
      X: {{code: x, abstractType: decimal, sqlPrecision: {places + 2}, sqlScale: {places}}}
      Y: {{code: y, abstractType: decimal, sqlPrecision: {places + 2}, sqlScale: {places}}}
measures:
  Spread:
    columns: [{{dataObject: T, column: X}}, {{dataObject: T, column: Y}}]
    aggregation: covar_samp
    resultType: float
"""
    raw, source_map = TrackedLoader().load_string(model)
    resolved, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    query = QueryObject(select=QuerySelect(measures=["Spread"]))
    sql = CompilationPipeline().compile(query, resolved, "postgres").sql

    assert (EXACT in sql) is exact


@pytest.mark.parametrize("dialect", ["snowflake", "dremio"])
def test_a_pair_of_unknown_places_keeps_the_engines_own(dialect: str) -> None:
    assert EXACT not in _sql("Qty Loose covar_samp", dialect)


@pytest.mark.parametrize(("dialect", "bounded"), [("snowflake", True), ("dremio", False)])
def test_snowflake_sums_only_values_under_its_bound(dialect: str, bounded: bool) -> None:
    """Its ``SUM`` past 128 bits raises, in a ``CASE`` branch not taken too."""
    sql = _sql("Qty Price covar_pop", dialect)

    paired = 'CASE WHEN "Charges"."price" IS NOT NULL THEN "Charges"."qty" END'
    bound = f"MAX(ABS(CAST({paired} AS DOUBLE))) < CAST('1E13' AS DOUBLE)"
    assert (bound in sql) is bounded


@pytest.mark.parametrize(
    ("dialect", "measure", "exact"),
    [
        ("snowflake", "Qty Deep covar_samp", True),
        ("snowflake", "Qty Deeper covar_samp", False),
        ("dremio", "Qty Deeper covar_samp", True),
    ],
)
def test_snowflake_keeps_its_own_past_25_places(dialect: str, measure: str, exact: bool) -> None:
    """A value under its bound of 13 digits in units, unscaled by 10^26 or
    more, can pass 128 bits, which Snowflake raises on: a ``DECIMAL(38, 37)``
    of 10^-33 did. Dremio's product rounds instead, past places it has none in."""
    assert (EXACT in _sql(measure, dialect)) is exact


@pytest.mark.parametrize("dialect", ["snowflake", "dremio"])
def test_the_limits_read_the_paired_values(dialect: str) -> None:
    """A value without its pair is in no sum, so it cannot send its group to
    the engine's own statistic: (9e18, NULL) beside a covariance of 18.5 did."""
    sql = _sql("Qty Price covar_samp", dialect)

    paired = 'CAST(CASE WHEN "Charges"."price" IS NOT NULL THEN "Charges"."qty" END AS DOUBLE)'
    assert f"SUM({paired} * {paired})" in sql, sql
    assert 'SUM(CAST("Charges"."qty" AS DOUBLE)' not in sql, sql
