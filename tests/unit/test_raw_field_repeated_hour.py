# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A raw field of a ``timestamp_tz`` column shows the hour the clocks go back
over as ``repeatedDSTHour`` says, as a dimension over the column does.

With ``merge`` the two 02:30s are one moment, with ``separate`` each row's own.
A raw field read only its clock time, which ClickHouse and Snowflake showed with
its offset, so there each row kept its moment and elsewhere both had one, whatever the
setting.
"""

from __future__ import annotations

import pyarrow as pa
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.dialect import DialectRegistry
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.service.result_schema import declared_arrow_types, moments_where_zoned

DIALECTS = (
    "bigquery",
    "clickhouse",
    "databricks",
    "dremio",
    "duckdb",
    "mysql",
    "oracle",
    "postgres",
    "snowflake",
)


def _model(repeated: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(f"""
version: "1.0"
settings:
  queryTimezone: Europe/Berlin
  repeatedDSTHour: {repeated}
dataObjects:
  Events:
    code: events
    columns:
      Event ID: {{code: id, abstractType: string, primaryKey: true}}
      At: {{code: at_tz, abstractType: timestamp_tz}}
      Wall: {{code: at_ntz, abstractType: timestamp}}
dimensions:
  At: {{dataObject: Events, column: At, resultType: timestamp_tz}}
  Wall: {{dataObject: Events, column: Wall, resultType: timestamp}}
""")
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _projection(model: SemanticModel, dialect: str, select: dict[str, list[str]]) -> str:
    sql = (
        CompilationPipeline()
        .compile(QueryObject.model_validate({"select": select}), model, dialect)
        .sql
    )
    first = sql.split("\nFROM", 1)[0].removeprefix("SELECT ")
    return first.rsplit(" AS ", 1)[0]


@pytest.mark.parametrize("repeated", ["merge", "separate"])
@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("column", ["At", "Wall"])
def test_a_raw_time_is_projected_as_its_dimension(dialect: str, repeated: str, column: str) -> None:
    model = _model(repeated)
    field = _projection(model, dialect, {"fields": [f"Events.{column}"]})
    dimension = _projection(model, dialect, {"dimensions": [column]})
    assert field == dimension


def test_kept_apart_the_moments_differ_from_the_clock_time() -> None:
    """On PostgreSQL: the UTC time made a moment again, not the clock time."""
    merged = _projection(_model("merge"), "postgres", {"fields": ["Events.At"]})
    apart = _projection(_model("separate"), "postgres", {"fields": ["Events.At"]})
    assert merged == '("Events"."at_tz" AT TIME ZONE \'Europe/Berlin\')'
    assert apart == "((\"Events\".\"at_tz\" AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"


def test_a_raw_time_kept_apart_arrives_as_utc_times_under_its_name() -> None:
    """BigQuery returns the UTC time without a zone, as ``Events__At``."""
    query = QueryObject.model_validate({"select": {"fields": ["Events.At", "Events.Wall"]}})
    apart = declared_arrow_types(_model("separate"), query, dialect="bigquery")
    assert apart.utc_times(None) == frozenset({"Events__At"})
    merged = declared_arrow_types(_model("merge"), query, dialect="bigquery")
    assert merged.utc_times(None) == frozenset()


def test_moments_are_shown_in_the_query_zone() -> None:
    """A column that arrives as moments in another zone, or as UTC times, is
    labelled with the query's zone, as Flight labels it; the moments stay."""
    utc = pa.array([0, 3_600_000_000], type=pa.timestamp("us", tz="UTC"))
    naive_utc = pa.array([0, 3_600_000_000], type=pa.timestamp("us"))
    table = pa.table({"moment": utc, "utc time": naive_utc})
    declared = {name: pa.timestamp("us", tz="UTC") for name in table.column_names}
    shown = moments_where_zoned(table, declared, "Europe/Berlin", frozenset({"utc time"}))
    for name in table.column_names:
        assert shown.schema.field(name).type == pa.timestamp("us", tz="Europe/Berlin")
        assert shown.column(name).cast(pa.int64()).to_pylist() == [0, 3_600_000_000]


@pytest.mark.parametrize("distinct", [False, True])
@pytest.mark.parametrize("repeated", ["merge", "separate"])
@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_raw_time_sorts_by_what_it_shows(dialect: str, repeated: str, distinct: bool) -> None:
    """An ``orderBy`` on the field sorts by its column, under the name the SQL
    gives it: by the value it shows, kept apart the moment, so the earlier of
    two moments shown as 02:45+02:00 and 02:15+01:00 comes first; and by a column
    ``SELECT DISTINCT`` returns, which PostgreSQL requires. The column read as
    its clock time put 02:15 first."""
    query = QueryObject.model_validate(
        {
            "select": {"fields": ["Events.At"], "distinct": distinct},
            "orderBy": [{"field": "Events.At", "direction": "desc"}],
        }
    )
    sql = CompilationPipeline().compile(query, _model(repeated), dialect).sql
    engine = DialectRegistry.get(dialect)
    alias = engine.quote_identifier(engine.raw_field_names(["Events.At"])[0])
    assert sql.rsplit("ORDER BY ", 1)[1].startswith(f"{alias} DESC"), sql
