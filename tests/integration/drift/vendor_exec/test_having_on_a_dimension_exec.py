# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``having`` on a computed dimension beside a column of the table of the same name.

MySQL and BigQuery name a grouped dimension by its column in ``HAVING``
(:meth:`~orionbelt.dialect.base.Dialect.names_grouped_in_having`). The table
here also has a column ``Bucket``, all zeros: a predicate that read it, or an
aggregate written with the dimension's name inside, would find no groups.
"""

from __future__ import annotations

from typing import Any

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

VENDORS = [
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "bigquery",
    "snowflake",
    "databricks",
    "dremio",
    "mssql",
    "oracle",
]
TABLE = "having_bucket"
#: (id, x, the table's own Bucket): the dimension Bucket is ABS(x).
ROWS = [("r1", -1, 0), ("r2", 1, 0), ("r3", 2, 0), ("r4", -2, 0), ("r5", 3, 0)]

MODEL_YAML = """
version: "1.0"
name: having_bucket
dataObjects:
  Rows:
    code: {table}
    schema: '{schema}'
    columns:
      Row ID: {{code: id, abstractType: string, primaryKey: true}}
      X: {{code: x, abstractType: int}}
      Stored Bucket: {{code: Bucket, abstractType: int}}
      Abs X: {{expression: 'ABS({{X}})', abstractType: int}}
dimensions:
  Bucket: {{dataObject: Rows, column: Abs X, resultType: int}}
measures:
  Total: {{columns: [{{dataObject: Rows, column: Abs X}}], aggregation: sum, resultType: int}}
"""


@pytest.fixture(scope="module", params=VENDORS)
def model(request: pytest.FixtureRequest) -> tuple[VendorTarget, SemanticModel]:
    target: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    _create(target, TABLE, [("id", 0), ("x", 2), ("Bucket", 2)], ROWS)
    yaml_text = MODEL_YAML.format(table=TABLE, schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    loaded, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return target, loaded


def _totals(model: tuple[VendorTarget, SemanticModel], *having: Any) -> dict[int, int]:
    target, loaded = model
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Bucket"], "measures": ["Total"]}, "having": list(having)}
    )
    return {int(r["bucket"]): int(r["total"]) for r in _run(target, loaded, query)}


@pytest.mark.parametrize(
    ("having", "kept"),
    [
        ([{"field": "Total", "op": ">", "value": 2}], {2: 4, 3: 3}),
        ([{"field": "Bucket", "op": ">", "value": 1}], {2: 4, 3: 3}),
        (
            [
                {"field": "Bucket", "op": ">=", "value": 2},
                {"field": "Total", "op": ">", "value": 3},
            ],
            {2: 4},
        ),
    ],
    ids=["measure", "dimension", "both"],
)
def test_having_reads_the_dimension_not_the_tables_column(
    model: tuple[VendorTarget, SemanticModel], having: list[dict[str, Any]], kept: dict[int, int]
) -> None:
    assert _totals(model, *having) == kept
