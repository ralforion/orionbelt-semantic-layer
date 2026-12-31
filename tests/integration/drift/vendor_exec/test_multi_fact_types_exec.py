# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""An aggregate of one column answers the same beside a measure of another fact.

The multi-fact plan aggregates the column of a union, and a dialect writes a date
or a float by its type: a ``DISTINCT`` list sorted by its own value needs both
written alike, and a float in a list needs every digit. A boolean that is summed
is a number before the union, and has to stay one in it.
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
      Paid: {{code: paid, abstractType: boolean}}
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
    "First Day": ("[Day]", "min", "resultType: date"),
    "Last Day": ("[Day]", "max", "resultType: date"),
    "Days": ("[Day]", "count_distinct", "resultType: int"),
    "Day List": ("[Day]", "listagg", "resultType: string, distinct: true"),
    "Unit List": ("[Units]", "listagg", "resultType: string, distinct: true"),
    "Paid Visits": ("[Paid]", "sum", "resultType: int"),
    "Paid Share": ("[Paid]", "avg", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Any Paid": ("[Paid]", "max", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Paid Spread": ("[Paid]", "stddev", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Paid Units": ("[Units, Paid]", "count_distinct", "resultType: int"),
}

#: A boolean, and its two values, as each engine takes them in a CAST.
BOOLEANS = {
    "bigquery": ("BOOL", "true", "false"),
    "clickhouse": ("Bool", "true", "false"),
    "mysql": ("SIGNED", "1", "0"),
}


def _assert_same_beside_another_fact(target: VendorTarget) -> None:
    boolean, yes, no = BOOLEANS.get(target.dialect, ("BOOLEAN", "true", "false"))
    visits = [
        ("v1", "2026-01-02", 3, yes),
        ("v2", "2026-01-01", 12, no),
        ("v3", "2026-01-02", 3, yes),
    ]
    columns: list[tuple[str, int | str]] = [("id", 0), ("visited", 3), ("units", 2)]
    _create(target, "typed_visits", [*columns, ("paid", boolean)], visits)
    _create(target, "typed_returns", [("id", 0), ("refund", 2)], [("r1", 5), ("r2", 7)])
    yaml = MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    for name, (columns_read, aggregation, result) in MEASURES.items():
        refs = [
            f"{{dataObject: Visits, column: {column}}}"
            for column in columns_read.strip("[]").split(", ")
        ]
        order = f"withinGroup: {{column: {refs[0]}, order: ASC}}, " * (aggregation == "listagg")
        yaml += (
            f"  {name}: {{columns: [{', '.join(refs)}], aggregation: {aggregation}, "
            f"{order}{result}}}\n"
        )
    raw, source_map = TrackedLoader().load_string(yaml)
    model, resolution = ReferenceResolver().resolve(raw, source_map)
    assert resolution.valid, resolution.errors
    for name in MEASURES:
        if name.endswith("List") and target.dialect in ("postgres", "bigquery", "dremio"):
            continue  # they list no dates, alone either
        alone, beside = (
            _run(target, model, QueryObject.model_validate({"select": {"measures": measures}}))
            for measures in ([name], [name, "Refunds"])
        )
        assert beside[0][name.lower()] == alone[0][name.lower()], name
        assert int(beside[0]["refunds"]) == 12


@pytest.mark.parametrize(
    "vendor",
    [
        "duckdb",
        "postgres",
        "mysql",
        "clickhouse",
        "oracle",
        "bigquery",
        "snowflake",
        "databricks",
        "dremio",
    ],
)
def test_an_aggregate_is_the_same_beside_another_fact(
    vendor: str, request: pytest.FixtureRequest
) -> None:
    _assert_same_beside_another_fact(request.getfixturevalue(f"vendor_{vendor}"))
