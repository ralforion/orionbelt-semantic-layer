# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""An aggregate of one column answers the same beside a measure of another fact.

The multi-fact plan aggregates the column of a union, and a dialect writes a date
or a float by its type: a ``DISTINCT`` list sorted by its own value needs both
written alike, and a float in a list needs every digit.
"""

from __future__ import annotations

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

MODEL_YAML = """
version: "1.0"
name: multi_fact_types
dataObjects:
  Visits:
    code: typed_visits
    schema: '{schema}'
    columns:
      Visit ID: {{code: id, abstractType: string, primaryKey: true}}
      Day: {{code: visited, abstractType: date}}
      Units: {{code: units, abstractType: int}}
  Returns:
    code: typed_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Refund: {{code: refund, abstractType: int}}
measures:
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: int
"""

MEASURES = {
    "First Day": ("Day", "min", "date", ""),
    "Last Day": ("Day", "max", "date", ""),
    "Days": ("Day", "count_distinct", "int", ""),
    "Day List": ("Day", "listagg", "string", "distinct: true, "),
    "Unit List": ("Units", "listagg", "string", "distinct: true, "),
}


def _assert_same_beside_another_fact(target: VendorTarget) -> None:
    visits = [("v1", "2026-01-02", 3), ("v2", "2026-01-01", 12), ("v3", "2026-01-02", 3)]
    _create(target, "typed_visits", [("id", 0), ("visited", 3), ("units", 2)], visits)
    _create(target, "typed_returns", [("id", 0), ("refund", 2)], [("r1", 5), ("r2", 7)])
    yaml = MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    for name, (column, aggregation, result, extra) in MEASURES.items():
        ref = f"{{dataObject: Visits, column: {column}}}"
        order = f"withinGroup: {{column: {ref}, order: ASC}}, " if result == "string" else ""
        yaml += (
            f"  {name}: {{columns: [{ref}], aggregation: {aggregation}, {extra}{order}"
            f"resultType: {result}}}\n"
        )
    raw, source_map = TrackedLoader().load_string(yaml)
    model, resolution = ReferenceResolver().resolve(raw, source_map)
    assert resolution.valid, resolution.errors
    for name in MEASURES:
        if target.dialect == "postgres" and name.endswith("List"):
            continue  # STRING_AGG lists texts only
        alone, beside = (
            _run(target, model, QueryObject.model_validate({"select": {"measures": measures}}))
            for measures in ([name], [name, "Refunds"])
        )
        assert beside[0][name.lower()] == alone[0][name.lower()], name
        assert int(beside[0]["refunds"]) == 12


@pytest.mark.parametrize("vendor", ["duckdb", "postgres", "mysql", "clickhouse", "oracle"])
def test_an_aggregate_is_the_same_beside_another_fact(
    vendor: str, request: pytest.FixtureRequest
) -> None:
    _assert_same_beside_another_fact(request.getfixturevalue(f"vendor_{vendor}"))
