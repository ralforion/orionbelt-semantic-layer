"""The ``model`` table rules both wire surfaces share."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from orionbelt.compiler.model_table import (
    asks_for_every_column,
    expand_model_star,
    is_metadata_probe,
    model_table_columns,
)
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.pgwire.router import SemanticRouter
from orionbelt.service import gap_log
from orionbelt.service.model_store import ModelStore
from orionbelt.service.session_manager import SessionManager
from tests.conftest import SAMPLE_MODEL_YAML

COMMERCE = (
    Path(__file__).resolve().parents[2] / "examples" / "orionbelt_1_commerce.yaml"
).read_text()


@pytest.fixture
def model() -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(SAMPLE_MODEL_YAML)
    resolved, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return resolved


def test_the_columns_include_the_synthesized_counts(model: SemanticModel) -> None:
    columns = model_table_columns(model)
    assert columns[: len(model.dimensions)] == list(model.dimensions)
    assert set(model.effective_measures) - set(model.measures)
    assert set(model.effective_measures) <= set(columns)
    assert columns[-len(model.metrics) :] == list(model.metrics)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT * FROM "sales"."model"',
        "SELECT * FROM sales.model",
        'SELECT m.* FROM "sales"."model" AS m',
        "SELECT * FROM model",
    ],
)
def test_a_lone_star_over_the_model_table_names_every_column(
    model: SemanticModel, sql: str
) -> None:
    expanded = expand_model_star(sql, model)
    assert expanded is not None
    assert "*" not in expanded
    projection = expanded.split(" FROM ")[0]
    assert projection == "SELECT " + ", ".join(f'"{c}"' for c in model_table_columns(model))


def test_the_rest_of_the_statement_is_kept(model: SemanticModel) -> None:
    expanded = expand_model_star(
        'SELECT * FROM "sales"."model" WHERE "Customer Country" = \'US\' '
        'ORDER BY "Total Revenue" DESC LIMIT 5',
        model,
    )
    assert expanded is not None
    assert expanded.endswith(
        'FROM "sales"."model" WHERE "Customer Country" = \'US\' '
        'ORDER BY "Total Revenue" DESC LIMIT 5'
    )


@pytest.mark.parametrize(
    "sql",
    [
        # The OBSQL form: the translator refuses the star there.
        "SELECT * FROM sales",
        # A star beside an artefact: the translator's refusal is precise.
        'SELECT *, "Total Revenue" FROM sales.model',
        'SELECT COUNT(*) FROM "sales"."model"',
        'SELECT "Customer Country" FROM "sales"."model"',
        'SELECT * FROM "sales"."model" JOIN other ON TRUE',
        "SELECT * FROM (SELECT 1) AS model",
        "not sql at all (((",
        # Modifiers change the columns; expanding would silently drop them.
        'SELECT * REPLACE (0 AS "Total Revenue") FROM sales.model',
        'SELECT * EXCLUDE ("Customer Country") FROM sales.model',
        'SELECT m.* EXCLUDE ("Customer Country") FROM sales.model AS m',
    ],
)
def test_anything_else_is_left_alone(model: SemanticModel, sql: str) -> None:
    assert expand_model_star(sql, model) is None


@pytest.mark.parametrize(
    ("sql", "probe"),
    [
        ('SELECT * FROM "sales"."model" WHERE 1=0', True),
        ('SELECT * FROM "sales"."model" LIMIT 0', True),
        ('SELECT * FROM "sales"."model" WHERE false', True),
        ('SELECT * FROM "sales"."model" FETCH FIRST 0 ROWS ONLY', True),
        # FETCH keeps its count elsewhere than LIMIT; reading it as one raised.
        ('SELECT * FROM "sales"."model" FETCH FIRST 1 ROW ONLY', False),
        ('SELECT * FROM "sales"."model" FETCH NEXT ROWS ONLY', False),
        ('SELECT * FROM "sales"."model" LIMIT ALL', False),
        ('SELECT * FROM "sales"."model" WHERE 0 = 1 AND "Customer Country" = \'US\'', True),
        ('SELECT * FROM "sales"."model" WHERE 1=0 OR "Customer Country" = \'US\'', False),
        # Text that only looks like a zero-row clause.
        ('SELECT * FROM "sales"."model" /* LIMIT 0 */ WHERE "Customer Country" = \'US\'', False),
        ('SELECT * FROM "sales"."model" WHERE "Customer Country" = \'LIMIT 0\'', False),
        ('SELECT * FROM "sales"."model" WHERE "Customer Country" = \'WHERE 1=0\'', False),
        ('SELECT * EXCLUDE ("Customer Country") FROM "sales"."model" LIMIT 0', False),
        ('SELECT * FROM "sales"."model"', False),
        ('SELECT "Customer Country" FROM "sales"."model" LIMIT 0', False),
    ],
)
def test_a_zero_row_probe_needs_the_star_and_the_clause(sql: str, probe: bool) -> None:
    assert is_metadata_probe(sql) is probe


def _query(dimensions: list[Any], measures: list[str], **extra: Any) -> QueryObject:
    return QueryObject.model_validate(
        {"select": {"dimensions": dimensions, "measures": measures}, **extra}
    )


class TestAsksForEveryColumn:
    def test_every_column_of_the_model_table(self, model: SemanticModel) -> None:
        columns = model_table_columns(model)
        dimensions = [c for c in columns if c in model.dimensions]
        measures = [c for c in columns if c not in model.dimensions]

        assert asks_for_every_column(_query(dimensions, measures), model)
        assert asks_for_every_column(_query(dimensions[::-1], measures[::-1]), model)
        assert not asks_for_every_column(_query(dimensions, measures[1:]), model)

    def test_a_coalesce_group_or_a_grain_is_another_column(self, model: SemanticModel) -> None:
        columns = model_table_columns(model)
        dimensions = [c for c in columns if c in model.dimensions]
        measures = [c for c in columns if c not in model.dimensions]
        grouped = {"coalesce": dimensions[:1] * 2, "as": "Either"}

        assert not asks_for_every_column(_query([grouped, *dimensions[1:]], measures), model)
        assert not asks_for_every_column(
            _query([f"{dimensions[0]}:year", *dimensions[1:]], measures), model
        )


def test_every_column_with_a_misspelled_filter_field_keeps_its_own_error(
    model: SemanticModel,
) -> None:
    from orionbelt.compiler.pipeline import CompilationPipeline

    columns = model_table_columns(model)
    dimensions = [c for c in columns if c in model.dimensions]
    measures = [c for c in columns if c not in model.dimensions]
    CompilationPipeline().compile(_query(dimensions, measures), model, "duckdb")
    query = _query(
        dimensions,
        measures,
        where=[{"field": "Customer Countyr", "op": "equals", "value": "DE"}],
    )

    with pytest.raises(ResolutionError) as caught:
        CompilationPipeline().compile(query, model, "duckdb")

    [error] = caught.value.errors
    assert error.code == "UNKNOWN_FILTER_FIELD"
    assert error.suggestions == ["Customer Country"]


TRADES = """\
version: 1.0
dataObjects:
  Trades:
    code: TRADES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Ticker: {code: TICKER, abstractType: string}
      Price: {code: PRICE, abstractType: float}
      Traded At: {code: TRADED_AT, abstractType: timestamp}
dimensions:
  Ticker: {dataObject: Trades, column: Ticker, resultType: string}
measures:
  Close:
    columns: [{dataObject: Trades, column: Price}]
    aggregation: last
    withinGroup: {column: {dataObject: Trades, column: Traded At}}
"""


def test_every_column_a_database_refuses_with_a_misspelled_filter_field() -> None:
    # MySQL has no ordered aggregate for ``Close``: the database refuses a
    # column, the model answers them together, and the misspelling is the
    # query's own error.
    from orionbelt.compiler.pipeline import CompilationPipeline

    raw, source_map = TrackedLoader().load_string(TRADES)
    trades, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    columns = model_table_columns(trades)
    query = _query(
        [c for c in columns if c in trades.dimensions],
        [c for c in columns if c not in trades.dimensions],
        where=[{"field": "Tickr", "op": "equals", "value": "ACME"}],
    )

    with pytest.raises(ResolutionError) as caught:
        CompilationPipeline().compile(query, trades, "mysql")

    assert [e.code for e in caught.value.errors] == ["UNKNOWN_FILTER_FIELD"]


@pytest.mark.parametrize("dialect", ["bigquery", "databricks", "snowflake"])
def test_every_column_of_a_table_without_schema_with_a_misspelled_filter_field(
    dialect: str,
) -> None:
    # A database but no schema cannot be named on a three-part dialect, which
    # only the SQL of the columns alone reaches: the query's own error stands.
    from orionbelt.compiler.pipeline import CompilationPipeline

    yaml = TRADES.replace("    schema: PUBLIC\n", "")
    yaml = yaml.replace("aggregation: last", "aggregation: max")
    raw, source_map = TrackedLoader().load_string(yaml)
    trades, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    columns = model_table_columns(trades)
    query = _query(
        [c for c in columns if c in trades.dimensions],
        [c for c in columns if c not in trades.dimensions],
        where=[{"field": "Tickr", "op": "equals", "value": "ACME"}],
    )

    with pytest.raises(ResolutionError) as caught:
        CompilationPipeline().compile(query, trades, dialect)

    [error] = caught.value.errors
    assert error.code == "UNKNOWN_FILTER_FIELD"
    assert error.suggestions == ["Ticker"]


SALES = """\
version: 1.0
dataObjects:
  Sales:
    code: SALES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      Region: {code: REGION, abstractType: string}
      Amount: {code: AMOUNT, abstractType: float}
      Sold At: {code: SOLD_AT, abstractType: timestamp}
"""
SALES_FIELDS = """\
dimensions:
  Region: {dataObject: Sales, column: Region, resultType: string}
  Sold Hour: {dataObject: Sales, column: Sold At, resultType: timestamp, timeGrain: hour}
measures:
  Revenue: {columns: [{dataObject: Sales, column: Amount}], resultType: float, aggregation: sum}
"""
HOURLY = """\
metrics:
  Previous Hour:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Sold Hour
      grain: hour
      offset: -1
      offsetGrain: hour
      comparison: previousValue
"""
STORES = """\
    joins:
      - {joinType: many-to-one, joinTo: Stores, columnsFrom: [], columnsTo: []}
  Stores:
    code: STORES
    database: WAREHOUSE
    schema: PUBLIC
    columns:
      City: {code: CITY, abstractType: string}
"""
CITY = "dimensions:\n  City: {dataObject: Stores, column: City, resultType: string}\n"


@pytest.mark.parametrize(
    ("yaml", "dialect"),
    [
        pytest.param(SALES + SALES_FIELDS + HOURLY, "databricks", id="unit"),
        pytest.param(
            SALES + STORES + SALES_FIELDS.replace("dimensions:\n", CITY), "duckdb", id="join"
        ),
    ],
)
def test_the_columns_alone_failing_otherwise_leave_the_query_its_own_error(
    yaml: str, dialect: str
) -> None:
    # Neither is a refusal: a unit the database does not take, a join without
    # columns. The columns alone raise ``ValueError``; the query's error stands.
    from orionbelt.compiler.pipeline import CompilationPipeline

    raw, source_map = TrackedLoader().load_string(yaml)
    sales, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    columns = model_table_columns(sales)
    dimensions = [c for c in columns if c in sales.dimensions]
    measures = [c for c in columns if c not in sales.dimensions]
    with pytest.raises(ValueError, match="Unsupported unit|no join columns"):
        CompilationPipeline().compile(_query(dimensions, measures), sales, dialect)
    query = _query(
        dimensions, measures, where=[{"field": "Regoin", "op": "equals", "value": "EMEA"}]
    )

    with pytest.raises(ResolutionError) as caught:
        CompilationPipeline().compile(query, sales, dialect)

    [error] = caught.value.errors
    assert error.code == "UNKNOWN_FILTER_FIELD"
    assert error.suggestions == ["Region"]


@pytest.mark.parametrize("failure", [RuntimeError, KeyError, RecursionError, AssertionError])
def test_no_exception_of_the_columns_alone_replaces_the_query_s_error(
    model: SemanticModel, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    from orionbelt.compiler.pipeline import CompilationPipeline

    compile_query = CompilationPipeline._compile

    def fail_without_filters(self: Any, query: QueryObject, *args: Any) -> Any:
        if not query.where:
            raise failure("columns alone")
        return compile_query(self, query, *args)

    monkeypatch.setattr(CompilationPipeline, "_compile", fail_without_filters)
    columns = model_table_columns(model)
    query = _query(
        [c for c in columns if c in model.dimensions],
        [c for c in columns if c not in model.dimensions],
        where=[{"field": "Customer Countyr", "op": "equals", "value": "DE"}],
    )

    with pytest.raises(ResolutionError) as caught:
        CompilationPipeline().compile(query, model, "duckdb")

    assert [e.code for e in caught.value.errors] == ["UNKNOWN_FILTER_FIELD"]


@pytest.fixture(scope="module")
def commerce() -> tuple[ModelStore, str, SemanticModel]:
    store = ModelStore()
    model_id = store.load_model(COMMERCE).model_id
    return store, model_id, store.get_model(model_id)


class TestEveryColumnRefused:
    """``SELECT *`` asks for every column at once; refused, it says so."""

    def test_a_refusal_names_the_table_and_its_reasons(
        self, commerce: tuple[ModelStore, str, SemanticModel]
    ) -> None:
        store, model_id, model = commerce
        columns = model_table_columns(model)
        query = _query(
            [c for c in columns if c in model.dimensions],
            [c for c in columns if c not in model.dimensions],
        )

        with pytest.raises(ResolutionError) as caught:
            store.compile_query(model_id, query, "duckdb")

        [error] = caught.value.errors
        assert error.code == "ALL_COLUMNS_UNANSWERABLE"
        assert error.context == {"table": "model", "reasons": ["INCOMPATIBLE_COMBINATION"]}
        assert "every column of the table 'model'" in error.message
        assert "'Unfiltered Sales' declare a filterContext" in error.message
        assert error.hint == "Name only the dimensions and measures you need."

    def test_a_query_naming_its_columns_keeps_its_own_error(
        self, commerce: tuple[ModelStore, str, SemanticModel]
    ) -> None:
        store, model_id, _ = commerce
        query = _query(["Sales Month"], ["Unfiltered Sales", "Sales YoY Growth"])

        with pytest.raises(ResolutionError) as caught:
            store.compile_query(model_id, query, "duckdb")

        assert [e.code for e in caught.value.errors] == ["INCOMPATIBLE_COMBINATION"]

    def test_a_filter_does_not_hide_it(
        self, commerce: tuple[ModelStore, str, SemanticModel]
    ) -> None:
        store, model_id, model = commerce
        columns = model_table_columns(model)
        query = _query(
            [c for c in columns if c in model.dimensions],
            [c for c in columns if c not in model.dimensions],
            where=[{"field": "Country Name", "op": "equals", "value": "Germany"}],
        )

        with pytest.raises(ResolutionError) as caught:
            store.compile_query(model_id, query, "duckdb")

        assert [e.code for e in caught.value.errors] == ["ALL_COLUMNS_UNANSWERABLE"]

    def test_a_misspelled_filter_field_keeps_its_own_error(
        self, commerce: tuple[ModelStore, str, SemanticModel]
    ) -> None:
        # The columns alone are refused here too, but the misspelling is the
        # query's own error: it keeps its suggestion and is a gap of the model.
        store, model_id, model = commerce
        columns = model_table_columns(model)
        query = _query(
            [c for c in columns if c in model.dimensions],
            [c for c in columns if c not in model.dimensions],
            where=[{"field": "Country Nmae", "op": "equals", "value": "Germany"}],
        )
        gap_log.configure(gap_log.GAP_NAMES, 10)
        try:
            with pytest.raises(ResolutionError) as caught:
                store.compile_query(model_id, query, "duckdb")
            records = gap_log.read(model_id, caller=None, see_all=True)
        finally:
            gap_log.configure(gap_log.GAP_OFF, 1)

        [error] = caught.value.errors
        assert error.code == "UNKNOWN_FILTER_FIELD"
        assert "Country Name" in error.suggestions
        assert [r.code for r in records] == ["UNKNOWN_FILTER_FIELD"]

    def test_it_is_no_gap_of_the_model(
        self, commerce: tuple[ModelStore, str, SemanticModel]
    ) -> None:
        store, model_id, model = commerce
        columns = model_table_columns(model)
        query = _query(
            [c for c in columns if c in model.dimensions],
            [c for c in columns if c not in model.dimensions],
        )
        gap_log.configure(gap_log.GAP_NAMES, 10)
        try:
            with pytest.raises(ResolutionError):
                store.compile_query(model_id, query, "duckdb")
            assert gap_log.read(model_id, caller=None, see_all=True) == []
        finally:
            gap_log.configure(gap_log.GAP_OFF, 1)

    def test_over_pgwire(self) -> None:
        mgr = SessionManager()
        mgr.get_or_create_named("commerce").load_model(COMMERCE)
        router = SemanticRouter(session_manager=mgr, default_dialect="duckdb")

        reply = asyncio.run(router.handle("SELECT * FROM commerce.model", database="commerce"))

        assert reply[:1] == b"E"
        assert b"[ALL_COLUMNS_UNANSWERABLE]" in reply
        assert b"INCOMPATIBLE_COMBINATION" in reply

    def test_over_flight(self, commerce: tuple[ModelStore, str, SemanticModel]) -> None:
        from types import SimpleNamespace

        from ob_flight.server_execution import _compile
        from pyarrow import flight

        from orionbelt.compiler.pipeline import CompilationPipeline

        _, _, model = commerce
        columns = model_table_columns(model)
        query = _query(
            [c for c in columns if c in model.dimensions],
            [c for c in columns if c not in model.dimensions],
        )
        server = SimpleNamespace(_session_manager=None)

        with pytest.raises(flight.FlightServerError, match=r"\[ALL_COLUMNS_UNANSWERABLE\]"):
            _compile(server, CompilationPipeline(), query, model, "duckdb")  # type: ignore[arg-type]
