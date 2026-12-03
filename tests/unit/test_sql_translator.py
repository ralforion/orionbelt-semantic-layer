# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for the natural-SQL → QueryObject translator.

Spec: design/PLAN_flight_natural_sql.md
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from orionbelt.compiler.sql_translator import (
    SQLTranslationError,
    bind_placeholders,
    strip_where_for_schema,
    translate_sql_to_query,
)
from orionbelt.models.query import FilterOperator, Grouping, NullsPosition
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from tests.conftest import SAMPLE_MODEL_YAML


@pytest.fixture
def model() -> SemanticModel:
    loader = TrackedLoader()
    raw, source_map = loader.load_string(SAMPLE_MODEL_YAML)
    resolver = ReferenceResolver()
    sm, result = resolver.resolve(raw, source_map)
    assert result.valid
    return sm


# --- happy path ---------------------------------------------------------------


def test_select_dim_and_measure(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM sample_model',
        model,
    )
    assert q.select.dimensions == ["Customer Country"]
    assert q.select.measures == ["Total Revenue"]
    assert q.grouping is None


def test_select_metric_counts_as_measure(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Revenue per Order" FROM sample_model',
        model,
    )
    assert q.select.measures == ["Revenue per Order"]


def test_case_insensitive_labels(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "customer country", "TOTAL REVENUE" FROM sample_model',
        model,
    )
    assert q.select.dimensions == ["Customer Country"]
    assert q.select.measures == ["Total Revenue"]


def test_where_on_dim_routes_to_where(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Customer Country" = \'US\'',
        model,
    )
    assert len(q.where) == 1
    assert len(q.having) == 0
    f = q.where[0]
    assert isinstance(f.value, str) and f.value == "US"
    assert f.field == "Customer Country"
    assert f.op == FilterOperator.EQUALS


def test_where_on_measure_routes_to_having(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Total Revenue" > 1000',
        model,
    )
    assert len(q.where) == 0
    assert len(q.having) == 1
    f = q.having[0]
    assert f.field == "Total Revenue"
    assert f.op == FilterOperator.GT
    assert f.value == 1000


def test_having_passes_through(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m HAVING "Total Revenue" > 1000',
        model,
    )
    assert len(q.having) == 1


def test_in_predicate(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m '
        "WHERE \"Customer Country\" IN ('US', 'CA', 'MX')",
        model,
    )
    f = q.where[0]
    assert f.op == FilterOperator.IN_LIST
    assert f.value == ["US", "CA", "MX"]


def test_is_null_predicate(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Customer Country" IS NULL',
        model,
    )
    f = q.where[0]
    assert f.op == FilterOperator.IS_NULL


def test_like_predicate(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Customer Country" LIKE \'U%\'',
        model,
    )
    f = q.where[0]
    assert f.op == FilterOperator.LIKE
    assert f.value == "U%"


_COUNTRY = '"Customer Country"'


@pytest.mark.parametrize(
    ("predicate", "op", "value"),
    [
        # sqlglot builds NOT LIKE as Like(negate=True); it was read as LIKE.
        (f"{_COUNTRY} NOT LIKE 'U%'", FilterOperator.NOT_LIKE, "U%"),
        (f"NOT ({_COUNTRY} LIKE 'U%')", FilterOperator.NOT_LIKE, "U%"),
        (f"NOT ({_COUNTRY} NOT LIKE 'U%')", FilterOperator.LIKE, "U%"),
        (f"{_COUNTRY} NOT IN ('US', 'CA')", FilterOperator.NOT_IN_LIST, ["US", "CA"]),
        (f"{_COUNTRY} BETWEEN 'A' AND 'M'", FilterOperator.BETWEEN, ["A", "M"]),
        (f"{_COUNTRY} NOT BETWEEN 'A' AND 'M'", FilterOperator.NOT_BETWEEN, ["A", "M"]),
        (f"NOT ({_COUNTRY} BETWEEN 'A' AND 'M')", FilterOperator.NOT_BETWEEN, ["A", "M"]),
        (f"{_COUNTRY} ILIKE 'u%'", FilterOperator.ILIKE, "u%"),
        (f"{_COUNTRY} NOT ILIKE 'u%'", FilterOperator.NOT_ILIKE, "u%"),
        (f"NOT ({_COUNTRY} ILIKE 'u%')", FilterOperator.NOT_ILIKE, "u%"),
        # The backslash escape is OBML's own, so the pattern passes unchanged.
        (f"{_COUNTRY} LIKE 'a\\_b'", FilterOperator.LIKE, "a\\_b"),
    ],
)
def test_negated_and_range_predicates(
    model: SemanticModel, predicate: str, op: FilterOperator, value: object
) -> None:
    q = translate_sql_to_query(
        f'SELECT {_COUNTRY}, "Total Revenue" FROM m WHERE {predicate}', model
    )
    assert [(f.field, f.op, f.value) for f in q.where] == [("Customer Country", op, value)]


def test_between_on_a_measure_routes_to_having(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        f'SELECT {_COUNTRY}, "Total Revenue" FROM m WHERE "Total Revenue" BETWEEN 10 AND 20',
        model,
    )
    assert q.where == []
    assert [(f.field, f.op, f.value) for f in q.having] == [
        ("Total Revenue", FilterOperator.BETWEEN, [10, 20])
    ]


@pytest.mark.parametrize(
    ("predicate", "message"),
    [
        (f"{_COUNTRY} BETWEEN SYMMETRIC 'M' AND 'A'", "BETWEEN SYMMETRIC 'M' AND 'A'"),
        (f"{_COUNTRY} BETWEEN {_COUNTRY} AND 'Z'", "BETWEEN bounds must be literals"),
        (f"{_COUNTRY} LIKE 'a!_b' ESCAPE '!'", "Unsupported predicate"),
    ],
)
def test_predicates_without_a_faithful_translation_are_refused(
    model: SemanticModel, predicate: str, message: str
) -> None:
    with pytest.raises(SQLTranslationError, match=message):
        translate_sql_to_query(
            f'SELECT {_COUNTRY}, "Total Revenue" FROM m WHERE {predicate}', model
        )


@pytest.mark.parametrize("negation", ["", "NOT "])
@pytest.mark.parametrize(
    ("select", "subject"),
    [
        (f'{_COUNTRY}, "Total Revenue"', _COUNTRY),
        ('"Customers"."Customer ID", "Customers"."Country"', '"Customers"."Country"'),
    ],
    ids=["model", "raw"],
)
def test_in_without_a_literal_list_is_refused(
    model: SemanticModel, select: str, subject: str, negation: str
) -> None:
    # sqlglot keeps UNNEST outside the IN list; read as a list it was IN ().
    with pytest.raises(SQLTranslationError, match="IN needs a list of literals"):
        translate_sql_to_query(
            f"SELECT {select} FROM m WHERE {subject} {negation}IN UNNEST(ARRAY['US'])", model
        )


def test_not_like_compiles_to_not_like(model: SemanticModel) -> None:
    from orionbelt.compiler.pipeline import CompilationPipeline

    q = translate_sql_to_query(
        f"SELECT {_COUNTRY}, \"Total Revenue\" FROM m WHERE {_COUNTRY} NOT LIKE 'U%'", model
    )
    assert "NOT LIKE 'U%'" in CompilationPipeline().compile(q, model, "duckdb").sql


@pytest.mark.parametrize(
    ("predicate", "op", "value"),
    [
        ('"Customers"."Country" NOT LIKE \'U%\'', FilterOperator.NOT_LIKE, "U%"),
        ('"Customers"."Country" NOT IN (\'US\')', FilterOperator.NOT_IN_LIST, ["US"]),
        ("\"Customers\".\"Country\" BETWEEN 'A' AND 'M'", FilterOperator.BETWEEN, ["A", "M"]),
        ('"Customers"."Country" ILIKE \'u%\'', FilterOperator.ILIKE, "u%"),
    ],
)
def test_raw_mode_negated_and_range_predicates(
    model: SemanticModel, predicate: str, op: FilterOperator, value: object
) -> None:
    q = translate_sql_to_query(
        f'SELECT "Customers"."Customer ID", "Customers"."Country" FROM m WHERE {predicate}',
        model,
    )
    assert [(f.field, f.op, f.value) for f in q.where] == [("Customers.Country", op, value)]


def test_order_by_alias(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m ORDER BY "Total Revenue" DESC',
        model,
    )
    assert len(q.order_by) == 1
    assert q.order_by[0].field == "Total Revenue"
    assert q.order_by[0].direction.value == "desc"


def test_order_by_position(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m ORDER BY 2 DESC',
        model,
    )
    assert q.order_by[0].field == "Total Revenue"
    assert q.order_by[0].direction.value == "desc"


@pytest.mark.parametrize(
    "predicate",
    [
        "\"Customer Country\" = CAST('US' AS VARCHAR)",
        "\"Customer Country\" IN (CAST('US' AS VARCHAR), CAST('DE' AS TEXT))",
        "\"Customer Country\" LIKE CAST('U%' AS VARCHAR)",
        '"Total Revenue" > CAST(5 AS BIGINT)',
        '"Total Revenue" > CAST(-2.5 AS DOUBLE)',
    ],
)
def test_bound_parameter_casts_read_as_literals(model: SemanticModel, predicate: str) -> None:
    """pgwire binds each parameter as a cast literal of its own type."""
    q = translate_sql_to_query(
        f'SELECT "Customer Country", "Total Revenue" FROM m WHERE {predicate}', model
    )
    assert q.where or q.having


@pytest.mark.parametrize(
    "predicate",
    [
        # Rounds to 1.23: the filter must not become = 1.2345 (review of #513).
        '"Total Revenue" = CAST(1.2345 AS DECIMAL(5,2))',
        '"Total Revenue" > CAST(3000000000 AS INTEGER)',  # out of range
        '"Total Revenue" > CAST(0.1 AS REAL)',  # not a float32
        '"Total Revenue" > CAST(1e39 AS REAL)',  # beyond a real's range
        # Not a double / real exactly: the cast rounds to ...992 (review of #516).
        '"Total Revenue" > CAST(9007199254740993.00 AS DOUBLE)',
        '"Total Revenue" > CAST(9007199254740993.00 AS REAL)',
        "\"Customer Country\" = CAST('USA' AS VARCHAR(2))",  # truncates
        "\"Customer Country\" = CAST('US' AS CHAR(5))",  # pads
        "\"Total Revenue\" > CAST('5' AS INTEGER)",  # converts
        "\"Customer Country\" = CAST('not a date' AS DATE)",
        "\"Customer Country\" = CAST('20240101' AS DATE)",  # not the canonical form
        # Rounds to 00:00:01 (review of #513): filtering on .678 picks the wrong row.
        "\"Customer Country\" = CAST('2024-01-01 00:00:00.678' AS TIMESTAMP(0))",
        "\"Customer Country\" = CAST('2024-01-01 10:00:00+02' AS TIMESTAMP)",  # drops the offset
        "\"Customer Country\" = CAST('2024-01-01 10:00:00' AS TIMESTAMPTZ)",  # session time zone
        "\"Customer Country\" = CAST('A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11' AS UUID)",
    ],
)
def test_a_cast_that_can_change_the_value_is_not_a_literal(
    model: SemanticModel, predicate: str
) -> None:
    with pytest.raises(SQLTranslationError):
        translate_sql_to_query(
            f'SELECT "Customer Country", "Total Revenue" FROM m WHERE {predicate}', model
        )


@pytest.mark.parametrize(
    ("predicate", "value"),
    [
        ('"Total Revenue" = CAST(1.23 AS DECIMAL(5,2))', 1.23),
        ('"Total Revenue" > CAST(0.5 AS REAL)', 0.5),
        ('"Total Revenue" > CAST(0.5 AS DOUBLE)', 0.5),
        ("\"Customer Country\" = CAST('2024-01-01' AS DATE)", "2024-01-01"),
        (
            "\"Customer Country\" = CAST('2024-01-01 00:00:00.678' AS TIMESTAMP(3))",
            "2024-01-01 00:00:00.678",
        ),
        (
            "\"Customer Country\" = CAST('2024-01-01 10:00:00+02' AS TIMESTAMPTZ)",
            "2024-01-01 10:00:00+02",
        ),
        (
            "\"Customer Country\" = CAST('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11' AS UUID)",
            "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
        ),
    ],
)
def test_a_cast_that_keeps_the_value_reads_as_the_literal(
    model: SemanticModel, predicate: str, value: object
) -> None:
    q = translate_sql_to_query(
        f'SELECT "Customer Country", "Total Revenue" FROM m WHERE {predicate}', model
    )
    assert (q.where or q.having)[0].value == value


@pytest.mark.parametrize(
    ("clause", "direction", "nulls"),
    [
        # Postgres semantics on every backend: NULLs last ASC, first DESC.
        ("", "asc", NullsPosition.LAST),
        ("DESC", "desc", NullsPosition.FIRST),
        ("NULLS FIRST", "asc", NullsPosition.FIRST),
        ("DESC NULLS LAST", "desc", NullsPosition.LAST),
    ],
)
def test_order_by_null_placement_is_postgres(
    model: SemanticModel, clause: str, direction: str, nulls: NullsPosition
) -> None:
    """A plain ``ORDER BY`` used to come through as NULLS FIRST (generic sqlglot)."""
    q = translate_sql_to_query(f'SELECT "Customer Country" FROM m ORDER BY 1 {clause}', model)
    assert q.order_by[0].direction.value == direction
    assert q.order_by[0].nulls == nulls


def test_prepared_statement_rewrites_keep_an_explicit_nulls_first() -> None:
    """NULLS FIRST on ASC is the generic default and was dropped on regeneration."""
    sql = 'SELECT "Customer Country" FROM m WHERE "Customer Country" = ? ORDER BY 1 NULLS FIRST'
    assert strip_where_for_schema(sql).endswith("ORDER BY 1 NULLS FIRST")
    assert bind_placeholders(sql, ["US"]).endswith("ORDER BY 1 NULLS FIRST")


def test_is_not_null_filter(model: SemanticModel) -> None:
    """The Postgres reader builds a negated ``Is``; it must not read as IS NULL."""
    q = translate_sql_to_query(
        'SELECT "Customer Country" FROM m WHERE "Customer Country" IS NOT NULL', model
    )
    assert q.where[0].op == FilterOperator.IS_NOT_NULL


def test_limit(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country" FROM m LIMIT 50',
        model,
    )
    assert q.limit == 50


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "Customer Country" FROM m LIMIT CAST(50 AS INT) OFFSET 10::BIGINT',
        'SELECT "Customers"."Customer ID" FROM m LIMIT CAST(50 AS INT) OFFSET 10::BIGINT',
    ],
)
def test_limit_offset_bound_parameter_cast(model: SemanticModel, sql: str) -> None:
    """psycopg 3 under SQLAlchemy 2.x binds ``LIMIT $1::INTEGER`` server-side."""
    q = translate_sql_to_query(sql, model)
    assert q.limit == 50
    assert q.offset == 10


def test_limit_non_integer_cast_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query('SELECT "Customer Country" FROM m LIMIT CAST(50 AS TEXT)', model)
    assert any(
        e.code == "UNSUPPORTED_SQL_FEATURE" and e.message.startswith("LIMIT")
        for e in exc.value.errors
    )


def test_group_by_ignored(model: SemanticModel) -> None:
    """Explicit GROUP BY in Semantic QL is silently accepted (no error)."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m GROUP BY "Customer Country"',
        model,
    )
    assert q.select.dimensions == ["Customer Country"]
    assert q.grouping is None


# --- raw mode (qualified columns) --------------------------------------------


def test_raw_mode_qualified_columns(model: SemanticModel) -> None:
    """Every SELECT item is `"DataObject"."column"` → raw mode."""
    q = translate_sql_to_query(
        'SELECT "Customers"."Customer ID", "Customers"."Country" FROM sample_model',
        model,
    )
    assert q.select.is_raw
    assert q.select.fields == ["Customers.Customer ID", "Customers.Country"]
    assert q.select.dimensions == []
    assert q.select.measures == []


def test_raw_mode_with_where_and_limit(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customers"."Customer ID" FROM m WHERE "Customers"."Country" = \'US\' LIMIT 50',
        model,
    )
    assert q.select.is_raw
    assert q.limit == 50
    assert len(q.where) == 1
    assert q.where[0].field == "Customers.Country"
    assert q.where[0].op == FilterOperator.EQUALS
    assert q.where[0].value == "US"


def test_raw_mode_with_distinct(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT DISTINCT "Customers"."Country" FROM m',
        model,
    )
    assert q.select.is_raw
    assert q.select.distinct is True


def test_raw_mode_order_by_qualified_and_position(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customers"."Customer ID", "Customers"."Country" FROM m '
        'ORDER BY "Customers"."Country" DESC, 1 ASC',
        model,
    )
    assert q.select.is_raw
    assert q.order_by[0].field == "Customers.Country"
    assert q.order_by[0].direction.value == "desc"
    assert q.order_by[1].field == "Customers.Customer ID"
    assert q.order_by[1].direction.value == "asc"


def test_tableau_count_star_tautology_in_having_is_silently_stripped(
    model: SemanticModel,
) -> None:
    """Tableau decorates aggregation queries with ``HAVING (COUNT(1) > 0)``
    so empty source tables return zero rows instead of one row with NULL.
    It's a tautology when data exists; we silently drop it instead of
    rejecting the query with UNSUPPORTED_SQL_FEATURE.
    """

    sql = (
        'SELECT SUM("Total Revenue") AS "sum:Total Revenue:ok" '
        'FROM "orionbelt"."m" "m" HAVING (COUNT(1) > 0)'
    )
    q = translate_sql_to_query(sql, model)
    assert q.select.measures == ["Total Revenue"]
    # The tautology must not survive as a filter.
    assert q.having == []


def test_tableau_count_star_with_real_having_keeps_real(
    model: SemanticModel,
) -> None:
    """A genuine HAVING predicate alongside the COUNT(1) tautology must
    still apply — only the tautology is stripped.
    """

    sql = (
        'SELECT "Customer Country", "Total Revenue" FROM m '
        'HAVING "Total Revenue" > 1000 AND COUNT(*) > 0'
    )
    q = translate_sql_to_query(sql, model)
    assert len(q.having) == 1
    assert q.having[0].field == "Total Revenue"


def test_raw_mode_having_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customers"."Country" FROM m HAVING COUNT(*) > 5',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("HAVING" in m for m in msgs)


def test_raw_mode_group_by_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customers"."Country" FROM m GROUP BY "Customers"."Country"',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("GROUP BY" in m for m in msgs)


def test_raw_mode_with_rollup_rejected(model: SemanticModel) -> None:
    """Regression: trailing ``WITH ROLLUP`` is stripped pre-parse but must
    still be rejected in raw mode. Previously silently dropped.
    """
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customers"."Country" FROM m WITH ROLLUP',
            model,
        )
    codes = [e.code for e in exc.value.errors]
    msgs = [e.message for e in exc.value.errors]
    assert "UNSUPPORTED_SQL_FEATURE" in codes
    assert any("ROLLUP" in m for m in msgs)


def test_raw_mode_with_cube_rejected(model: SemanticModel) -> None:
    """Symmetric to ROLLUP — trailing ``WITH CUBE`` rejected in raw mode."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customers"."Country" FROM m WITH CUBE',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("CUBE" in m for m in msgs)


def test_mixed_raw_and_aggregate_rejected(model: SemanticModel) -> None:
    """Qualified column + bare dim/measure → MIXED_RAW_AND_AGGREGATE_MODE."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customers"."Country", "Total Revenue" FROM m',
            model,
        )
    codes = [e.code for e in exc.value.errors]
    assert "MIXED_RAW_AND_AGGREGATE_MODE" in codes


def test_raw_mode_compiles_through_pipeline(model: SemanticModel) -> None:
    """A raw-mode QueryObject compiles via the pipeline's RawPlanner."""
    from orionbelt.compiler.pipeline import CompilationPipeline

    q = translate_sql_to_query(
        'SELECT "Customers"."Customer ID", "Customers"."Country" FROM m LIMIT 10',
        model,
    )
    result = CompilationPipeline().compile(q, model, "duckdb")
    # Raw mode emits SELECT without GROUP BY
    assert "SELECT" in result.sql.upper()
    assert "GROUP BY" not in result.sql.upper()
    assert "LIMIT" in result.sql.upper()


# --- MEASURE() syntax ---------------------------------------------------------


def test_measure_wrapper_unwraps_to_label(model: SemanticModel) -> None:
    """MEASURE(<label>) is the Snowflake SEMANTIC_VIEW / Databricks marker."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", MEASURE("Total Revenue") FROM sample_model',
        model,
    )
    assert q.select.dimensions == ["Customer Country"]
    assert q.select.measures == ["Total Revenue"]


def test_measure_wrapper_case_insensitive(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", measure("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_measure_wrapper_with_rollup(model: SemanticModel) -> None:
    """MEASURE() composes with WITH ROLLUP."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", MEASURE("Total Revenue") FROM m WITH ROLLUP',
        model,
    )
    assert q.select.measures == ["Total Revenue"]
    assert q.grouping == Grouping.ROLLUP


def test_measure_wrapper_unknown_label(model: SemanticModel) -> None:
    """MEASURE(<unknown>) still surfaces UNKNOWN_SELECT_ITEM."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query('SELECT MEASURE("Bogus") FROM m', model)
    assert any(e.code == "UNKNOWN_SELECT_ITEM" for e in exc.value.errors)


# --- aggregate wrap matching --------------------------------------------------


def test_sum_wrap_on_sum_measure_accepted(model: SemanticModel) -> None:
    """SUM(SUM-measure) matches the declared aggregation → stripped."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", SUM("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_count_wrap_on_count_measure_accepted(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", COUNT("Order Count") FROM m',
        model,
    )
    assert q.select.measures == ["Order Count"]


def test_sum_wrap_on_count_measure_accepted_as_idempotent_shim(
    model: SemanticModel,
) -> None:
    """SUM is idempotent over a per-grain value — accepted as a shim even
    when the declared aggregation differs.

    Rationale: BI tools that go through Calcite (Dremio, Spark, Flink)
    cannot mirror each measure's declared aggregation — every grouped
    query is forced to wrap measures in *some* aggregate. SUM over a
    singleton returns the singleton, so wrapping a per-grain measure
    value in SUM(...) is provably a no-op shim. The measure's declared
    aggregation (COUNT here) still drives the actual SQL emitted.
    """
    q = translate_sql_to_query(
        'SELECT "Customer Country", SUM("Order Count") FROM m',
        model,
    )
    assert q.select.measures == ["Order Count"]


def test_min_wrap_on_sum_measure_accepted_as_idempotent_shim(
    model: SemanticModel,
) -> None:
    """MIN over a singleton returns the singleton — accepted as shim."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", MIN("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_avg_wrap_on_sum_measure_accepted_as_idempotent_shim(
    model: SemanticModel,
) -> None:
    """AVG over a singleton returns the singleton — accepted as shim.

    Crucially: this does NOT replace SUM with AVG semantics. The
    measure's declared aggregation (SUM) is still what runs; the AVG
    wrap is purely a Calcite-grammar appeasement.
    """
    q = translate_sql_to_query(
        'SELECT "Customer Country", AVG("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_max_wrap_on_count_distinct_measure_accepted_as_idempotent_shim(
    model: SemanticModel,
) -> None:
    """The motivating case: BI tools through Dremio cannot pass COUNT
    (DISTINCT ...) cleanly (Dremio rewrites it as a subquery), so users
    fall back to ``MAX(<count_distinct measure>)`` — MAX over a per-grain
    count is idempotent."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", MAX("Order Count") FROM m',
        model,
    )
    assert q.select.measures == ["Order Count"]


def test_count_wrap_on_sum_measure_rejected_non_idempotent(
    model: SemanticModel,
) -> None:
    """COUNT is NOT idempotent (returns 1, not the input value), so it's
    only accepted when it matches the measure's declared aggregation."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country", COUNT("Total Revenue") FROM m',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("declared as `SUM`" in m and "COUNT" in m for m in msgs)


def test_count_distinct_wrap_on_sum_measure_rejected_non_idempotent(
    model: SemanticModel,
) -> None:
    """COUNT(DISTINCT ...) returns cardinality, never the input value."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT COUNT(DISTINCT "Total Revenue") FROM m',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("Total Revenue" in m and ("COUNT" in m or "count" in m) for m in msgs)


def test_idempotent_wrap_on_metric_accepted(model: SemanticModel) -> None:
    """Metrics are derived expressions at the grain — idempotent wraps
    (SUM/MIN/MAX/AVG/MEDIAN) return the metric value unchanged. This
    unblocks ``SUM(<derived metric>)`` through Calcite-validating BI
    tools like Dremio."""
    for wrap in ("SUM", "MIN", "MAX", "AVG", "MEDIAN"):
        q = translate_sql_to_query(
            f'SELECT "Customer Country", {wrap}("Revenue per Order") FROM m',
            model,
        )
        assert q.select.measures == ["Revenue per Order"], f"{wrap} wrap broke"


def test_count_wrap_on_metric_rejected(model: SemanticModel) -> None:
    """COUNT family changes cardinality semantics — rejected on metrics.

    The error message must surface the alternatives so the user can
    recover (bare label, MEASURE(...), or an idempotent wrap).
    """
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT COUNT("Revenue per Order") FROM m',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any(
        "Metric" in m
        and "Revenue per Order" in m
        and ("idempotent" in m or "MEASURE" in m or "bare" in m)
        for m in msgs
    )


def test_count_distinct_wrap_on_metric_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT COUNT(DISTINCT "Revenue per Order") FROM m',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("Metric" in m and "Revenue per Order" in m for m in msgs)


# --- AGG() / AGGREGATE() aliases for MEASURE() --------------------------------


def test_agg_alias_unwraps_to_label(model: SemanticModel) -> None:
    """``AGG()`` is recognised as a portable alias for ``MEASURE()``."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", AGG("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_aggregate_alias_unwraps_to_label(model: SemanticModel) -> None:
    """``AGGREGATE()`` is recognised as a portable alias for ``MEASURE()``."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", AGGREGATE("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_agg_alias_on_metric(model: SemanticModel) -> None:
    """All marker aliases work uniformly on metrics."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", AGG("Revenue per Order") FROM m',
        model,
    )
    assert q.select.measures == ["Revenue per Order"]


def test_aggregate_alias_case_insensitive(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", aggregate("Total Revenue") FROM m',
        model,
    )
    assert q.select.measures == ["Total Revenue"]


def test_wrap_on_dimension_rejected(model: SemanticModel) -> None:
    """Aggregating a dimension is never valid — dims are not measures."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT SUM("Customer Country") FROM m',
            model,
        )
    msgs = [e.message for e in exc.value.errors]
    assert any("dimension" in m.lower() and "Customer Country" in m for m in msgs)


def test_wrap_on_unknown_label_surfaces_unknown_select_item(
    model: SemanticModel,
) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query('SELECT SUM("Bogus") FROM m', model)
    assert any(e.code == "UNKNOWN_SELECT_ITEM" for e in exc.value.errors)


def test_sum_wrap_compiles_through_pipeline(model: SemanticModel) -> None:
    """The wrap is stripped — final SQL is identical to the bare form."""
    from orionbelt.compiler.pipeline import CompilationPipeline

    q_wrapped = translate_sql_to_query(
        'SELECT "Customer Country", SUM("Total Revenue") FROM m',
        model,
    )
    q_bare = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m',
        model,
    )
    sql_w = CompilationPipeline().compile(q_wrapped, model, "duckdb").sql
    sql_b = CompilationPipeline().compile(q_bare, model, "duckdb").sql
    assert sql_w == sql_b


# --- rollup / cube ------------------------------------------------------------


def test_trailing_with_rollup(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH ROLLUP',
        model,
    )
    assert q.grouping == Grouping.ROLLUP


def test_trailing_with_cube(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH CUBE',
        model,
    )
    assert q.grouping == Grouping.CUBE


def test_group_by_rollup_function_form(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m GROUP BY ROLLUP("Customer Country")',
        model,
    )
    assert q.grouping == Grouping.ROLLUP


def test_group_by_cube_function_form(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m GROUP BY CUBE("Customer Country")',
        model,
    )
    assert q.grouping == Grouping.CUBE


def test_group_by_with_rollup_trailing(model: SemanticModel) -> None:
    """MySQL/ClickHouse-style: GROUP BY dim WITH ROLLUP."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m GROUP BY "Customer Country" WITH ROLLUP',
        model,
    )
    assert q.grouping == Grouping.ROLLUP


# --- SQL comments -------------------------------------------------------------


def test_trailing_line_comment_after_with_cube(model: SemanticModel) -> None:
    """``WITH CUBE -- comment`` must classify as semantic, not RAW_SQL_REJECTED.

    The trailing-modifier regex looks for end-of-statement / ORDER BY /
    LIMIT etc. after ``WITH CUBE``; a trailing ``--`` line comment used
    to hide that marker, breaking sqlglot parsing downstream. Stripping
    comments first makes the modifier strip cleanly.
    """
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH CUBE -- ORDER BY 1 NULLS FIRST',
        model,
    )
    assert q.grouping == Grouping.CUBE


def test_trailing_line_comment_after_with_rollup(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH ROLLUP -- notes here',
        model,
    )
    assert q.grouping == Grouping.ROLLUP


def test_block_comment_between_clauses(model: SemanticModel) -> None:
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" /* picker hint */ FROM m WITH ROLLUP',
        model,
    )
    assert q.grouping == Grouping.ROLLUP


def test_multiline_block_comment(model: SemanticModel) -> None:
    """Block comments may span multiple lines (DBeaver pastes pretty-printed SQL)."""
    sql = (
        'SELECT "Customer Country", "Total Revenue"\n'
        "/* multi-line\n"
        "   comment block\n"
        "   spans newlines */\n"
        "FROM m WITH CUBE"
    )
    q = translate_sql_to_query(sql, model)
    assert q.grouping == Grouping.CUBE


def test_hash_line_comment(model: SemanticModel) -> None:
    """MySQL / BigQuery support ``#`` as a line comment."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH CUBE # MySQL-style comment',
        model,
    )
    assert q.grouping == Grouping.CUBE


def test_leading_hash_comment_line(model: SemanticModel) -> None:
    sql = '# header comment\nSELECT "Customer Country", "Total Revenue" FROM m'
    q = translate_sql_to_query(sql, model)
    assert q.grouping is None


def test_comment_inside_string_literal_preserved(model: SemanticModel) -> None:
    """A ``--`` inside a quoted string must NOT be treated as a comment."""
    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Customer Country" = \'A--B\'',
        model,
    )
    # If the literal had been corrupted by comment stripping, translation
    # would have failed. Reaching this line is the assertion.
    assert q.grouping is None


# --- rejections ---------------------------------------------------------------


def test_unknown_select_item(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query('SELECT "Bogus Column" FROM m', model)
    assert any(e.code == "UNKNOWN_SELECT_ITEM" for e in exc.value.errors)


def test_select_star_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query("SELECT * FROM m", model)
    assert any(
        e.code == "UNSUPPORTED_SQL_FEATURE" and "SELECT *" in e.message for e in exc.value.errors
    )


def test_join_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m JOIN other ON 1 = 1',
            model,
        )
    assert any("JOIN" in e.message for e in exc.value.errors)


def test_cte_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'WITH cte AS (SELECT 1) SELECT "Customer Country" FROM cte',
            model,
        )
    assert any("CTE" in e.message or "WITH" in e.message for e in exc.value.errors)


def test_union_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m UNION SELECT "Customer Country" FROM m',
            model,
        )
    assert any("UNION" in e.message for e in exc.value.errors)


def test_subquery_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m WHERE "Customer Country" IN (SELECT 1)',
            model,
        )
    assert any("Subquer" in e.message for e in exc.value.errors)


def test_non_idempotent_mismatched_aggregate_over_measure_rejected(
    model: SemanticModel,
) -> None:
    """Non-idempotent wrap (COUNT) that doesn't match the declared
    aggregation is rejected. Idempotent wraps (SUM/MIN/MAX/AVG/MEDIAN)
    are now accepted as shims (covered in dedicated wrap tests)."""
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country", COUNT("Total Revenue") FROM m',
            model,
        )
    assert any(e.code == "UNSUPPORTED_SQL_FEATURE" for e in exc.value.errors)


def test_unknown_order_by_field(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m ORDER BY "Bogus"',
            model,
        )
    assert any(e.code == "UNKNOWN_ORDER_BY_FIELD" for e in exc.value.errors)


def test_invalid_order_by_position(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m ORDER BY 99',
            model,
        )
    assert any(e.code == "INVALID_ORDER_BY_POSITION" for e in exc.value.errors)


def test_or_predicate_rejected(model: SemanticModel) -> None:
    with pytest.raises(SQLTranslationError) as exc:
        translate_sql_to_query(
            'SELECT "Customer Country" FROM m '
            "WHERE \"Customer Country\" = 'US' OR \"Customer Country\" = 'CA'",
            model,
        )
    assert any("OR" in e.message for e in exc.value.errors)


def test_compiles_through_pipeline(model: SemanticModel) -> None:
    """Round-trip: translated QueryObject compiles successfully against the model."""
    from orionbelt.compiler.pipeline import CompilationPipeline

    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m '
        "WHERE \"Customer Country\" = 'US' "
        'ORDER BY "Total Revenue" DESC LIMIT 10',
        model,
    )
    result = CompilationPipeline().compile(q, model, "duckdb")
    assert "SELECT" in result.sql.upper()
    assert "ORDER BY" in result.sql.upper()
    assert "LIMIT" in result.sql.upper()


def test_compiles_with_rollup(model: SemanticModel) -> None:
    from orionbelt.compiler.pipeline import CompilationPipeline

    q = translate_sql_to_query(
        'SELECT "Customer Country", "Total Revenue" FROM m WITH ROLLUP',
        model,
    )
    result = CompilationPipeline().compile(q, model, "duckdb")
    assert "GROUP BY ROLLUP" in result.sql
    assert "GROUPING(" in result.sql


class TestPreparedStatementParameters:
    """The two halves of a parameterised statement (Track II-2).

    A placeholder never reaches the translator's predicate handling. Preparing
    strips the WHERE to learn the schema; binding substitutes literal nodes and
    translates the whole statement. That keeps ``QueryObject`` free of unbound
    markers, which would otherwise reach cache keys, explain output and logs.
    """

    def test_counts_placeholders(self) -> None:
        from orionbelt.compiler.sql_translator import count_placeholders

        assert count_placeholders("SELECT a FROM t") == 0
        assert count_placeholders("SELECT a FROM t WHERE a = ?") == 1
        assert count_placeholders("SELECT a FROM t WHERE a = ? AND b > ?") == 2

    def test_an_unparseable_statement_has_no_parameters(self) -> None:
        """The caller is about to translate it and will give the better error."""
        from orionbelt.compiler.sql_translator import count_placeholders

        assert count_placeholders("this is not sql (((") == 0

    def test_stripping_where_keeps_the_select_list(self) -> None:
        from orionbelt.compiler.sql_translator import strip_where_for_schema

        stripped = strip_where_for_schema('SELECT "A", "B" FROM t WHERE "A" = ?')
        assert '"A"' in stripped and '"B"' in stripped
        assert "?" not in stripped and "WHERE" not in stripped.upper()

    def test_stripping_removes_having_too(self) -> None:
        from orionbelt.compiler.sql_translator import strip_where_for_schema

        stripped = strip_where_for_schema(
            'SELECT "A", SUM("B") FROM t GROUP BY "A" HAVING SUM("B") > ?'
        )
        assert "?" not in stripped

    def test_binding_substitutes_values(self) -> None:
        from orionbelt.compiler.sql_translator import bind_placeholders

        assert bind_placeholders("SELECT a FROM t WHERE a = ?", ["US"]) == (
            "SELECT a FROM t WHERE a = 'US'"
        )
        assert bind_placeholders("SELECT a FROM t WHERE a > ?", [5]) == (
            "SELECT a FROM t WHERE a > 5"
        )

    def test_binding_is_positional(self) -> None:
        from orionbelt.compiler.sql_translator import bind_placeholders

        bound = bind_placeholders("SELECT a FROM t WHERE a = ? AND b = ?", ["x", "y"])
        assert bound.index("'x'") < bound.index("'y'")

    def test_a_bound_value_cannot_reshape_the_statement(self) -> None:
        """Substituted as a node, so this stays one string rather than becoming
        an OR and a comment."""
        from orionbelt.compiler.sql_translator import bind_placeholders

        bound = bind_placeholders("SELECT a FROM t WHERE a = ?", ["US' OR 1=1 --"])
        assert bound.count("WHERE") == 1
        assert " OR " not in bound.upper().replace("'US'' OR 1=1 --'", "")

    def test_a_wrong_count_is_refused(self) -> None:
        """Binding too few silently shifts every later value onto the wrong
        column, so it is an error rather than a partial bind."""
        import pytest

        from orionbelt.compiler.sql_translator import (
            SQLTranslationError,
            bind_placeholders,
        )

        with pytest.raises(SQLTranslationError) as exc:
            bind_placeholders("SELECT a FROM t WHERE a = ? AND b = ?", ["only-one"])
        assert exc.value.errors[0].code == "PARAMETER_COUNT_MISMATCH"

    def test_null_and_typed_values_bind(self) -> None:
        import datetime

        from orionbelt.compiler.sql_translator import bind_placeholders

        assert "NULL" in bind_placeholders("SELECT a FROM t WHERE a = ?", [None]).upper()
        assert "TRUE" in bind_placeholders("SELECT a FROM t WHERE a = ?", [True]).upper()
        assert "2026-08-15" in bind_placeholders(
            "SELECT a FROM t WHERE a = ?", [datetime.date(2026, 8, 15)]
        )

    def test_a_parameter_is_typed_by_the_column_it_compares_against(self, sales_model) -> None:
        import pyarrow as pa

        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        dim = next(iter(sales_model.dimensions))
        schema = placeholder_arrow_schema(
            f'SELECT "{dim}" FROM sales WHERE "{dim}" = ?', sales_model
        )
        assert len(schema) == 1
        assert schema.field(0).name == "$1"
        assert schema.field(0).type == pa.utf8()

    def test_the_column_may_be_on_either_side(self, sales_model) -> None:
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        dim = next(iter(sales_model.dimensions))
        left = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE "{dim}" = ?', sales_model)
        right = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE ? = "{dim}"', sales_model)
        assert left.field(0).type == right.field(0).type

    def test_the_field_count_is_the_parameter_count(self, sales_model) -> None:
        """An unresolvable placeholder is typed, not dropped: a short schema
        would misalign every later parameter."""
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        dim = next(iter(sales_model.dimensions))
        schema = placeholder_arrow_schema(
            f'SELECT 1 FROM s WHERE "{dim}" = ? AND "No Such Column" = ? AND UPPER(x) = ?',
            sales_model,
        )
        assert len(schema) == 3
        assert [f.name for f in schema] == ["$1", "$2", "$3"]

    def test_no_parameters_is_an_empty_schema(self, sales_model) -> None:
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        assert len(placeholder_arrow_schema("SELECT a FROM t", sales_model)) == 0

    def test_an_unparseable_statement_is_empty_not_an_error(self, sales_model) -> None:
        """Preparing is about to fail with a better message than this could."""
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        assert len(placeholder_arrow_schema("not sql (((", sales_model)) == 0

    def test_a_parameter_types_like_the_column_it_filters(self, sales_model) -> None:
        """The invariant behind all four review findings.

        A parameter is compared against a column the query resolves, so
        whatever that column comes back as, the parameter must bind as. Every
        divergence found in review - case, synthesized counts, metrics,
        governed decimals - was this invariant broken for one kind of label,
        and a per-case fix would have left the next kind broken.
        """
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema
        from orionbelt.models.query import QueryObject
        from orionbelt.service.result_schema import declared_result_schema

        mismatched = []
        for label in list(sales_model.effective_measures) + list(sales_model.metrics):
            parameter = placeholder_arrow_schema(
                f'SELECT 1 FROM s WHERE "{label}" > ?', sales_model
            ).field(0)
            result = declared_result_schema(
                QueryObject.model_validate({"select": {"measures": [label]}}), sales_model
            ).field(0)
            if parameter.type != result.type:
                mismatched.append(f"{label}: binds {parameter.type}, returns {result.type}")
        assert not mismatched, mismatched

    def test_a_label_binds_the_same_whatever_its_case(self, sales_model) -> None:
        """``"total revenue"`` executes, so it must type like ``"Total Revenue"``."""
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        label = next(iter(sales_model.effective_measures))
        upper = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE "{label}" > ?', sales_model)
        lower = placeholder_arrow_schema(
            f'SELECT 1 FROM s WHERE "{label.lower()}" > ?', sales_model
        )
        assert upper.field(0).type == lower.field(0).type

    def test_a_synthesized_count_is_an_integer_not_text(self, sales_model) -> None:
        """It lives in ``effective_measures``; a declared-only lookup made it
        unresolvable and typed it as a string."""
        import pyarrow as pa

        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        count = next(
            (m for m in sales_model.effective_measures if m not in sales_model.measures),
            None,
        )
        if count is None:
            pytest.skip("fixture synthesizes no counts")
        schema = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE "{count}" > ?', sales_model)
        assert schema.field(0).type == pa.int64()

    def test_a_metric_is_numeric_not_text(self, sales_model) -> None:
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        metric = next(iter(sales_model.metrics))
        schema = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE "{metric}" > ?', sales_model)
        assert str(schema.field(0).type) != "string"

    def test_binding_order_is_the_statement_s_order_not_the_tree_s(self) -> None:
        """The bug this ordering exists for.

        ``find_all`` walks the AST, which visits LIMIT before WHERE - so
        ``["x", 5]`` bound as ``WHERE a = 5 LIMIT 'x'``: both values accepted,
        both in the wrong place, and nothing raised.
        """
        from orionbelt.compiler.sql_translator import bind_placeholders

        bound = bind_placeholders("SELECT a FROM t WHERE a = ? LIMIT ?", ["x", 5])
        assert bound == "SELECT a FROM t WHERE a = 'x' LIMIT 5"

    def test_binding_order_across_several_clauses(self) -> None:
        from orionbelt.compiler.sql_translator import bind_placeholders

        bound = bind_placeholders(
            "SELECT a FROM t WHERE a = ? AND b = ? ORDER BY a LIMIT ? OFFSET ?",
            ["first", "second", 10, 20],
        )
        assert "a = 'first'" in bound
        assert "b = 'second'" in bound
        assert "LIMIT 10" in bound
        assert "OFFSET 20" in bound

    def test_a_question_mark_inside_a_literal_is_not_a_parameter(self) -> None:
        """It is data. Counting or rewriting it would shift every real
        parameter one place along."""
        from orionbelt.compiler.sql_translator import bind_placeholders, count_placeholders

        sql = "SELECT a FROM t WHERE a = ? AND b = 'has ? in it'"
        assert count_placeholders(sql) == 1
        assert bind_placeholders(sql, ["v"]) == (
            "SELECT a FROM t WHERE a = 'v' AND b = 'has ? in it'"
        )

    def test_the_parameter_schema_follows_the_same_order(self, sales_model) -> None:
        from orionbelt.compiler.sql_translator import placeholder_arrow_schema

        dim = next(iter(sales_model.dimensions))
        schema = placeholder_arrow_schema(f'SELECT 1 FROM s WHERE "{dim}" = ? LIMIT ?', sales_model)
        assert [f.name for f in schema] == ["$1", "$2"]


@pytest.mark.parametrize(
    ("value", "oid"),
    [
        (b"0.1", 700),  # float4: bound as the real it denotes
        (b"9007199254740993", 701),  # float8: bound as the double it denotes
        (b"0.1", 701),
        (b"A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11", 2950),  # uuid: canonical form
        (b"2024-01-01", 1082),
        (b"2024-01-01 10:00:00.5", 1114),
        (b"2024-01-01 10:00:00+02", 1184),
        (b"9007199254740993.00", 1700),
        (b"42", 23),
    ],
)
def test_every_bound_parameter_reads_as_a_literal(
    model: SemanticModel, value: bytes, oid: int
) -> None:
    """Whatever cast Bind writes, the translator must accept (review of #513)."""
    from orionbelt.pgwire.extended import substitute_parameters

    where = substitute_parameters('"Total Revenue" > $1', (value,), [0], param_oids=(oid,))
    q = translate_sql_to_query(
        f'SELECT "Customer Country", "Total Revenue" FROM m WHERE {where}', model
    )
    assert q.where or q.having


def test_placeholder_numbering_leaves_dollar_quoted_strings_alone() -> None:
    """``$$?$$`` is a string: binding must not rewrite its contents (review of #514)."""
    sql = (
        'SELECT "Customer Country" FROM m WHERE "Customer Country" = $$?$$ AND "Total Revenue" > ?'
    )
    bound = bind_placeholders(sql, [5])
    assert "$$?$$" in bound or "'?'" in bound
    assert "_obsl_param" not in bound
    assert bound.endswith("> 5")


@pytest.mark.parametrize(
    ("literal", "value"),
    [
        # Past a float's ~15 significant digits the literal stays exact.
        ("9007199254740993.00", Decimal("9007199254740993.00")),
        ("-12345678901234567890.123", Decimal("-12345678901234567890.123")),
        # Negation must not round to the decimal context's 28 digits (review of #516).
        (
            "-123456789012345678901234567890.12345678",
            Decimal("-123456789012345678901234567890.12345678"),
        ),
        # Ordinary values are floats, as before.
        ("1.5", 1.5),
        ("0.1", 0.1),
    ],
)
def test_decimal_literals_keep_their_digits(
    model: SemanticModel, literal: str, value: object
) -> None:
    q = translate_sql_to_query(
        f'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Total Revenue" > {literal}',
        model,
    )
    filt = (q.having or q.where)[0]
    assert filt.value == value
    assert type(filt.value) is type(value)


@pytest.mark.parametrize("literal", ["1e100000", "1e1000000000", "1e-1001"])
def test_an_oversized_numeric_literal_is_refused(model: SemanticModel, literal: str) -> None:
    """Plain notation of 1e1000000000 would be a gigabyte of SQL (review of #516)."""
    with pytest.raises(SQLTranslationError, match="out of range"):
        translate_sql_to_query(
            f'SELECT "Customer Country", "Total Revenue" FROM m WHERE "Total Revenue" > {literal}',
            model,
        )


@pytest.mark.parametrize("count", ["COUNT(*)", "COUNT(1)"])
def test_a_row_count_names_the_count_measures(model: SemanticModel, count: str) -> None:
    """A model has no fixed rows; its counts are measures, so the refusal names them."""
    with pytest.raises(SQLTranslationError) as excinfo:
        translate_sql_to_query(f'SELECT "Customer Country", {count} FROM m', model)
    message = str(excinfo.value)
    assert "counts rows" in message
    for name, measure in model.effective_measures.items():
        if measure.aggregation in ("count", "count_distinct"):
            assert f'"{name}"' in message
