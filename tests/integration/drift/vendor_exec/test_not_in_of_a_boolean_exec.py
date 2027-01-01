# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""``not_in`` and ``in`` of a computed Boolean dimension, on every engine.

Dremio writes ``NOT IN`` of a computed value as a ``CASE`` that leaves a NULL
value NULL (:meth:`~orionbelt.dialect.dremio.DremioDialect._compile_in_list`).
Its ``IS NULL`` test must read the whole value: ``NOT A IS NULL`` is
``NOT (A IS NULL)``, and ``A OR B IS NULL`` is ``A OR (B IS NULL)``.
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
TABLE = "not_in_boolean"
#: Each engine's Boolean type; MySQL's is a number, 1 or 0.
BOOLEAN = {
    "duckdb": "BOOLEAN",
    "mssql": "BIT",
    "postgres": "BOOLEAN",
    "mysql": "SIGNED",
    "clickhouse": "Nullable(Bool)",
    "bigquery": "BOOL",
    "snowflake": "BOOLEAN",
    "databricks": "BOOLEAN",
    "dremio": "BOOLEAN",
    "oracle": "BOOLEAN",
}
#: (id, a, b): every pair of true, false and NULL.
ROWS = [
    (f"r{i}", a, b)
    for i, (a, b) in enumerate((a, b) for a in (True, False, None) for b in (True, False, None))
]

MODEL_YAML = """
version: "1.0"
name: not_in_boolean
dataObjects:
  Flags:
    code: {table}
    schema: '{schema}'
    columns:
      Row ID: {{code: id, abstractType: string, primaryKey: true}}
      A: {{code: a, abstractType: boolean}}
      B: {{code: b, abstractType: boolean}}
      Not A: {{expression: 'NOT {{A}}', abstractType: boolean}}
      A Or B: {{expression: '{{A}} OR {{B}}', abstractType: boolean}}
dimensions:
  Not A: {{dataObject: Flags, column: Not A, resultType: boolean}}
  A Or B: {{dataObject: Flags, column: A Or B, resultType: boolean}}
measures:
  Rows: {{columns: [{{dataObject: Flags, column: Row ID}}], aggregation: count, resultType: int}}
"""


@pytest.fixture(scope="module", params=VENDORS)
def model(request: pytest.FixtureRequest) -> tuple[VendorTarget, SemanticModel]:
    target: VendorTarget = request.getfixturevalue(f"vendor_{request.param}")
    boolean = BOOLEAN[target.dialect]
    rows = ROWS
    if target.dialect == "mssql":  # no word for either
        rows = [tuple(int(v) if isinstance(v, bool) else v for v in row) for row in ROWS]
    _create(target, TABLE, [("id", 0), ("a", boolean), ("b", boolean)], rows)
    yaml_text = MODEL_YAML.format(table=TABLE, schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    loaded, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return target, loaded


@pytest.mark.parametrize(
    ("field", "op", "value", "rows"),
    [
        # NOT A is true for (false, *): three rows.
        ("Not A", "not_in", [False], 3),
        ("Not A", "in", [True], 3),
        # A OR B is true for (true, *) and (*, true): five rows.
        ("A Or B", "not_in", [False], 5),
        ("A Or B", "in", [True], 5),
    ],
)
def test_not_in_reads_the_whole_value(
    model: tuple[VendorTarget, SemanticModel], field: str, op: str, value: list[Any], rows: int
) -> None:
    target, loaded = model
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Rows"]},
            "where": [{"field": field, "op": op, "value": value}],
        }
    )
    assert [int(r["rows"]) for r in _run(target, loaded, query)] == [rows]
