# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for ``aggregation: MEASURE`` — engine-delegated aggregation.

OBML ``Measure.aggregation = "measure"`` makes the compiler emit a
``MEASURE(...)`` call rather than wrapping a source column in ``SUM(...)`` /
``COUNT(...)`` / etc.: ``MEASURE(<column>)`` of the one column in ``columns``,
the metric view's measure column, else a bare ``MEASURE("<measure_label>")``.
Only Databricks Metric Views implement the function; every other dialect
raises ``UnsupportedAggregationError``.

Snowflake Semantic Views use a different construct
(``SEMANTIC_VIEW(view DIMENSIONS d METRICS m)``) and are out of scope.

See issue #92.
"""

from __future__ import annotations

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.dialect.base import UnsupportedAggregationError
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import AggregationType, Measure, SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.parser.validator import SemanticValidator

_MEASURE_VIEW_MODEL = """
version: 1.0

dataObjects:
  Sales Metric View:
    code: sales_metric_view
    database: warehouse
    schema: silver
    columns:
      Order Date:
        code: order_date
        abstractType: date
      Region:
        code: region
        abstractType: string

dimensions:
  Order Date:
    dataObject: Sales Metric View
    column: Order Date
    resultType: date
  Region:
    dataObject: Sales Metric View
    column: Region
    resultType: string

measures:
  Total Revenue:
    aggregation: measure
    resultType: float
    dataType: decimal(18, 2)

  Order Count:
    aggregation: MEASURE
    resultType: int
    dataType: bigint
"""


@pytest.fixture
def measure_view_model() -> SemanticModel:
    loader = TrackedLoader()
    raw, source_map = loader.load_string(_MEASURE_VIEW_MODEL)
    resolver = ReferenceResolver()
    model, result = resolver.resolve(raw, source_map)
    assert result.valid, [e.message for e in result.errors]
    return model


# ----------------------------------------------------------------------
# Enum / alias normalization
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "alias",
    ["measure", "MEASURE", "Measure", "agg", "AGG", "aggregate", "AGGREGATE"],
)
def test_measure_alias_normalizes_to_canonical_enum(alias: str) -> None:
    """``agg`` / ``aggregate`` are accepted as aliases for ``measure`` so OBML
    reads naturally regardless of which vendor convention the user is used to.
    """
    m = Measure(name="X", aggregation=alias)
    assert m.aggregation == AggregationType.MEASURE


# ----------------------------------------------------------------------
# Model-level validation: MEASURE takes at most one column and forbids
# expression / filters / total
# ----------------------------------------------------------------------


def test_measure_aggregation_accepts_one_column() -> None:
    """One column names the metric view's measure column."""
    m = Measure(
        name="Revenue",
        aggregation="measure",
        columns=[{"dataObject": "Sales", "column": "Amount"}],  # type: ignore[arg-type]
    )
    assert [(c.view, c.column) for c in m.columns] == [("Sales", "Amount")]


def test_measure_aggregation_rejects_two_columns() -> None:
    """``MEASURE()`` evaluates one measure; a second column would be ignored."""
    with pytest.raises(ValueError, match="at most one column"):
        Measure(
            name="Revenue",
            aggregation="measure",
            columns=[
                {"dataObject": "Sales", "column": "Amount"},
                {"dataObject": "Sales", "column": "Cost"},
            ],  # type: ignore[arg-type]
        )


def test_measure_aggregation_rejects_expression() -> None:
    with pytest.raises(ValueError, match="expression:"):
        Measure(
            name="Revenue",
            aggregation="measure",
            expression="{[Sales].[Amount]} * 1.1",
        )


def test_measure_aggregation_rejects_filters() -> None:
    with pytest.raises(ValueError, match="filters:"):
        Measure(
            name="Revenue",
            aggregation="measure",
            filters=[
                {
                    "column": {"dataObject": "Sales", "column": "Region"},
                    "operator": "equals",
                    "values": [{"dataType": "string", "valueString": "EMEA"}],
                }
            ],  # type: ignore[arg-type]
        )


def test_measure_aggregation_rejects_total() -> None:
    with pytest.raises(ValueError, match="total"):
        Measure(name="Revenue", aggregation="measure", total=True)


def test_measure_aggregation_allows_minimal_form() -> None:
    """Bare label + ``aggregation: measure`` must parse cleanly — that's
    the entire intended surface (the engine knows the rest).
    """
    m = Measure(name="Total Revenue", aggregation="measure")
    assert m.aggregation == AggregationType.MEASURE
    assert m.columns == []
    assert m.expression is None


# ----------------------------------------------------------------------
# Codegen: Databricks emits MEASURE("<label>"); other dialects reject
# ----------------------------------------------------------------------


def _compile(model: SemanticModel, dialect: str, measures: list[str]) -> str:
    query = QueryObject.model_validate({"select": {"dimensions": ["Region"], "measures": measures}})
    return CompilationPipeline().compile(query, model, dialect).sql


def test_databricks_emits_measure_function(measure_view_model: SemanticModel) -> None:
    """On Databricks, ``aggregation: measure`` compiles to a bare
    ``MEASURE(`Total Revenue`)`` projection — no column reference, no
    wrapping aggregate, no GROUP BY rewriting.
    """
    sql = _compile(measure_view_model, "databricks", ["Total Revenue"])
    assert "MEASURE(`Total Revenue`)" in sql, f"missing MEASURE() call in:\n{sql}"
    # Sanity: the original metric-view column does NOT appear (the engine
    # resolves the measure by name, not by reading a column).
    assert "SUM(" not in sql and "COUNT(" not in sql, (
        f"unexpected wrapping aggregate in MEASURE() output:\n{sql}"
    )


def test_databricks_handles_multiple_measures(measure_view_model: SemanticModel) -> None:
    sql = _compile(measure_view_model, "databricks", ["Total Revenue", "Order Count"])
    assert "MEASURE(`Total Revenue`)" in sql
    assert "MEASURE(`Order Count`)" in sql


@pytest.mark.parametrize(
    "dialect",
    ["snowflake", "bigquery", "duckdb", "clickhouse", "postgres", "mysql", "dremio"],
)
def test_other_dialects_reject_measure_aggregation(
    dialect: str, measure_view_model: SemanticModel
) -> None:
    """All seven non-Databricks dialects must raise
    ``UnsupportedAggregationError`` — including Snowflake, which uses
    the separate ``SEMANTIC_VIEW(...)`` table function instead of bare
    ``MEASURE()`` and would emit invalid SQL otherwise.
    """
    with pytest.raises(UnsupportedAggregationError) as excinfo:
        _compile(measure_view_model, dialect, ["Total Revenue"])
    assert excinfo.value.aggregation == "measure"
    assert excinfo.value.dialect == dialect


def test_measure_aggregation_listed_unsupported_on_all_but_databricks() -> None:
    """The dialect capability matrix must agree with codegen: every
    non-Databricks dialect lists ``measure`` in its
    ``unsupported_aggregations`` so ``GET /v1/dialects`` reflects
    actual support.
    """
    from orionbelt.dialect import DialectRegistry

    for name in DialectRegistry.available():
        caps = DialectRegistry.get(name).capabilities
        if name == "databricks":
            assert "measure" not in caps.unsupported_aggregations, (
                "Databricks must accept aggregation: measure"
            )
        else:
            assert "measure" in caps.unsupported_aggregations, (
                f"{name}: must list 'measure' as unsupported "
                "(only Databricks Metric Views accept it)"
            )


# ----------------------------------------------------------------------
# columns: the metric view's measure column, MEASURE(<column>)
# ----------------------------------------------------------------------

_METRIC_VIEW_COLUMNS_MODEL = """
version: 1.0
settings: {queryTimezone: Europe/Berlin, defaultTimezone: UTC}
dataObjects:
  Customers:
    code: customers
    database: c
    schema: s
    columns:
      Id: {code: id, abstractType: string}
      Segment: {code: segment, abstractType: string}
  Sales:
    code: sales_mv
    database: c
    schema: s
    columns:
      Region: {code: region, abstractType: string}
      Customer Id: {code: customer_id, abstractType: string}
      Order Date: {code: order_date, abstractType: date}
      Total Revenue: {code: total_revenue, abstractType: decimal}
      Last Order: {code: last_order_ts, abstractType: timestamp}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Customer Id]
        columnsTo: [Id]
  Returns:
    code: returns
    database: c
    schema: s
    columns:
      Customer Id: {code: customer_id, abstractType: string}
      Qty: {code: qty, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Customer Id]
        columnsTo: [Id]
  Lines:
    code: order_lines
    database: c
    schema: s
    columns:
      Region: {code: region, abstractType: string}
      Units: {code: units, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Sales
        columnsFrom: [Region]
        columnsTo: [Region]
dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
  Segment: {dataObject: Customers, column: Segment, resultType: string}
  Order Month: {dataObject: Sales, column: Order Date, resultType: date, timeGrain: month}
measures:
  Revenue:
    aggregation: measure
    columns: [{dataObject: Sales, column: Total Revenue}]
  Last Order:
    aggregation: measure
    columns: [{dataObject: Sales, column: Last Order}]
    resultType: timestamp
  Returned: {aggregation: sum, columns: [{dataObject: Returns, column: Qty}]}
  Units: {aggregation: sum, columns: [{dataObject: Lines, column: Units}]}
  Orders: {aggregation: count, columns: [{dataObject: Sales, column: Customer Id}]}
metrics:
  Double Revenue: {expression: "{[Revenue]} * 2"}
  Running Revenue: {type: cumulative, measure: Revenue, timeDimension: Order Month}
  Revenue MoM:
    type: period_over_period
    expression: "{[Revenue]}"
    periodOverPeriod:
      timeDimension: Order Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
  Orders MoM:
    type: period_over_period
    expression: "{[Orders]}"
    periodOverPeriod:
      timeDimension: Order Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: difference
"""


@pytest.fixture
def metric_view_model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(_METRIC_VIEW_COLUMNS_MODEL)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, [e.message for e in result.errors]
    return model


def _databricks(model: SemanticModel, dimensions: list[str], measures: list[str]) -> str:
    query = QueryObject.model_validate({"select": {"dimensions": dimensions, "measures": measures}})
    return CompilationPipeline().compile(query, model, "databricks").sql


def test_column_compiles_to_measure_of_the_view_column(metric_view_model: SemanticModel) -> None:
    sql = _databricks(metric_view_model, ["Region"], ["Revenue"])
    assert "MEASURE(`Sales`.`total_revenue`) AS `Revenue`" in sql, sql
    assert "FROM `c`.`s`.`sales_mv` AS `Sales`" in sql, sql
    assert "SUM(" not in sql, sql


def test_column_reads_from_the_view_without_dimensions(metric_view_model: SemanticModel) -> None:
    sql = _databricks(metric_view_model, [], ["Revenue"])
    assert "MEASURE(`Sales`.`total_revenue`)" in sql, sql
    assert "FROM `c`.`s`.`sales_mv` AS `Sales`" in sql, sql


def test_column_joins_the_tables_the_view_reaches(metric_view_model: SemanticModel) -> None:
    sql = _databricks(metric_view_model, ["Segment"], ["Revenue"])
    assert "FROM `c`.`s`.`sales_mv` AS `Sales`" in sql, sql
    assert "LEFT JOIN `c`.`s`.`customers` AS `Customers`" in sql, sql
    assert "MEASURE(`Sales`.`total_revenue`)" in sql, sql


def test_timestamp_measure_converts_around_the_call(metric_view_model: SemanticModel) -> None:
    """``MEASURE`` reads the view's measure column as it is; the query zone
    goes around the call, never inside it."""
    sql = _databricks(metric_view_model, ["Region"], ["Last Order"])
    assert "convert_timezone('UTC', 'Europe/Berlin', MEASURE(`Sales`.`last_order_ts`))" in sql, sql


def test_derived_and_cumulative_metrics_evaluate_over_the_view(
    metric_view_model: SemanticModel,
) -> None:
    derived = _databricks(metric_view_model, ["Region"], ["Double Revenue"])
    assert "MEASURE(`Sales`.`total_revenue`) * 2" in derived, derived
    cumulative = _databricks(metric_view_model, ["Order Month"], ["Running Revenue"])
    assert "MEASURE(`Sales`.`total_revenue`)" in cumulative, cumulative
    assert "FROM `c`.`s`.`sales_mv` AS `Sales`" in cumulative, cumulative


def _resolution_error(model: SemanticModel, dimensions: list[str], measures: list[str]) -> str:
    with pytest.raises(ResolutionError) as excinfo:
        _databricks(model, dimensions, measures)
    return " | ".join(f"{e.code}: {e.message}" for e in excinfo.value.errors)


def test_facts_that_cannot_be_joined_are_refused(metric_view_model: SemanticModel) -> None:
    """A multi-fact UNION ALL carries each fact's rows, not the metric view."""
    errors = _resolution_error(metric_view_model, ["Segment"], ["Revenue", "Returned"])
    assert "INCOMPATIBLE_COMBINATION" in errors, errors
    assert "spans facts that cannot be joined" in errors, errors


def test_reading_from_another_data_object_is_refused(metric_view_model: SemanticModel) -> None:
    """Rooted at Lines, the view is joined to rows that repeat its own."""
    errors = _resolution_error(metric_view_model, ["Region"], ["Revenue", "Units"])
    assert "INCOMPATIBLE_COMBINATION" in errors, errors
    assert "reads from 'Lines'" in errors, errors


def test_period_over_period_over_the_measure_is_refused(
    metric_view_model: SemanticModel,
) -> None:
    errors = _resolution_error(metric_view_model, ["Order Month"], ["Revenue MoM"])
    assert "INVALID_METRIC" in errors, errors
    assert "MEASURE()" in errors, errors


def test_period_over_period_beside_the_measure_is_refused(
    metric_view_model: SemanticModel,
) -> None:
    """The PoP wrapper aggregates every measure of the query over its spine rows,
    the ones it does not compare too."""
    errors = _resolution_error(metric_view_model, ["Order Month"], ["Revenue", "Orders MoM"])
    assert "INVALID_METRIC" in errors, errors
    assert "measure 'Revenue'" in errors, errors


def test_window_span_over_the_measure_does_not_load() -> None:
    """A span aggregates the rows in each window; a metric view's measure has none."""
    yaml = _METRIC_VIEW_COLUMNS_MODEL.replace(
        "metrics:\n",
        "metrics:\n  Revenue 90d:\n    type: cumulative\n    measure: Revenue\n"
        "    timeDimension: Order Month\n    windowSpan: {count: 90, unit: day}\n",
        1,
    )
    raw, source_map = TrackedLoader().load_string(yaml)
    _, result = ReferenceResolver().resolve(raw, source_map)
    found = [e for e in result.errors if e.code == "WINDOW_SPAN_NOT_SUPPORTED"]
    assert found, [f"{e.code}: {e.message}" for e in result.errors]
    assert found[0].path == "metrics.Revenue 90d.windowSpan"


@pytest.mark.parametrize("dialect", ["snowflake", "duckdb", "postgres"])
def test_other_dialects_reject_the_column_form(
    dialect: str, metric_view_model: SemanticModel
) -> None:
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Region"], "measures": ["Revenue"]}}
    )
    with pytest.raises(UnsupportedAggregationError):
        CompilationPipeline().compile(query, metric_view_model, dialect)


def _validation_errors(yaml: str) -> list[SemanticError]:
    """Resolve, then run the semantic validator the way ``ModelStore`` does."""
    raw, source_map = TrackedLoader().load_string(yaml)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, [e.message for e in result.errors]
    return SemanticValidator().validate(model)


_LABELS = """  Order Labels:
    nestedIn: {dataObject: Sales, column: Labels}
    columns:
      Label Value: {code: Value, abstractType: decimal}
"""


@pytest.mark.parametrize(
    ("extra_column", "extra_object", "column", "reason"),
    [
        (
            "      Doubled: {code: doubled, abstractType: decimal, "
            "expression: '{Total Revenue} * 2'}\n",
            "",
            "{dataObject: Sales, column: Doubled}",
            "a computed column",
        ),
        (
            "",
            _LABELS,
            "{dataObject: Order Labels, column: Label Value}",
            "a column of a nested data object",
        ),
    ],
    ids=["computed", "nested"],
)
def test_measure_column_must_be_a_stored_view_column(
    extra_column: str, extra_object: str, column: str, reason: str
) -> None:
    """The column names the metric view's measure column: a computed column
    and an element of a nested array are not one."""
    last_order = "      Last Order: {code: last_order_ts, abstractType: timestamp}\n"
    yaml = (
        _METRIC_VIEW_COLUMNS_MODEL.replace(last_order, last_order + extra_column)
        .replace("dimensions:\n", extra_object + "dimensions:\n", 1)
        .replace(
            "    columns: [{dataObject: Sales, column: Last Order}]", f"    columns: [{column}]"
        )
    )
    found = [e for e in _validation_errors(yaml) if e.code == "INVALID_MEASURE_COLUMN"]
    assert len(found) == 1, found
    assert reason in found[0].message
    assert found[0].path == "measures.Last Order.columns[0]"


def test_stored_view_column_passes_validation(metric_view_model: SemanticModel) -> None:
    assert not [
        e
        for e in SemanticValidator().validate(metric_view_model)
        if e.code == "INVALID_MEASURE_COLUMN"
    ]


def test_an_ossie_source_measure_compiles_to_measure_of_its_column() -> None:
    """``AGG(source.<measure>)`` on a dataset over a metric view imports as
    ``aggregation: measure`` naming the view's measure column."""
    import json

    import osi_orionbelt.converter as conv

    doc = {
        "version": "0.3.0.dev0",
        "name": "views",
        "datasets": [
            {
                "name": "sales",
                "source": "main.gold.sales_mv",
                "fields": [{"name": "region", "expression": {"sql": "region"}}],
                "metrics": [
                    {"name": "revenue", "expression": {"sql": "AGG(source.total_revenue)"}}
                ],
            }
        ],
    }
    obml = conv.OSItoOBML(doc).convert()
    raw, source_map = TrackedLoader().load_string(json.dumps(obml))
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, [e.message for e in result.errors]
    assert not SemanticValidator().validate(model)
    sql = _databricks(model, ["region"], ["revenue"])
    assert "MEASURE(`sales`.`total_revenue`) AS `revenue`" in sql, sql
    assert "FROM `main`.`gold`.`sales_mv` AS `sales`" in sql, sql
