# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A metric that returns its measure's values keeps them exact, past a double's 53 bits.

A running sum, a moving sum, a previous value, a difference, a lag, and the sum
or ``max`` of a measure per customer return the values of an integer measure,
or a sum of them, and declare no type of their own. On Oracle the window or the
second aggregate over the measure is a ``NUMBER`` without a precision, which
python-oracledb reads as a double: each of them came back as one, and
9007199254740993 as 9007199254740992. Each engine is held to the exact integer,
in any type but a float.
"""

from __future__ import annotations

from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.models.query import QueryObject
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create

pytestmark = pytest.mark.docker

TABLE = "inherited_types"
BIG = 9007199254740993

#: (customer, day, amount): a sum past 2^53 on the second day.
ROWS = [("x", "2024-01-01", BIG), ("x", "2024-01-02", 2), ("y", "2024-01-02", BIG)]

MODEL_YAML = """
version: "1.0"
dataObjects:
  Sales:
    code: {table}
    schema: '{schema}'
    columns:
      Customer: {{code: customer, abstractType: string}}
      Day: {{code: day, abstractType: date}}
      Amount: {{code: amount, abstractType: int}}
dimensions:
  Customer: {{dataObject: Sales, column: Customer, resultType: string}}
  Day: {{dataObject: Sales, column: Day, resultType: date}}
measures:
  Amount Sum:
    columns: [{{dataObject: Sales, column: Amount}}]
    aggregation: sum
    resultType: int
metrics:
  Running Amount: {{type: cumulative, measure: Amount Sum, timeDimension: Day, cumulativeType: sum}}
  Moving Amount:
    type: window
    windowFunction: sum
    measure: Amount Sum
    timeDimension: Day
    frame: {{preceding: 1}}
  Amount Before: {{type: window, windowFunction: lag, measure: Amount Sum, timeDimension: Day,
                  offset: 1}}
  Customer Total: {{type: reaggregate, measure: Amount Sum, per: [Customer], aggregation: sum}}
  Best Customer: {{type: reaggregate, measure: Amount Sum, per: [Customer], aggregation: max}}
  Previous Amount:
    type: period_over_period
    expression: '{{[Amount Sum]}}'
    periodOverPeriod: {{timeDimension: Day, grain: day, offset: -1, offsetGrain: day,
                       comparison: previousValue}}
  Amount Change:
    type: period_over_period
    expression: '{{[Amount Sum]}}'
    periodOverPeriod: {{timeDimension: Day, grain: day, offset: -1, offsetGrain: day,
                       comparison: difference}}
"""

#: (dimensions, metric, its value on the last row).
CASES = [
    (["Day"], "Running Amount", 2 * BIG + 2),
    (["Day"], "Moving Amount", 2 * BIG + 2),
    (["Day"], "Amount Before", BIG),
    ([], "Customer Total", 2 * BIG + 2),
    ([], "Best Customer", BIG + 2),
    (["Day:day"], "Previous Amount", BIG),
    (["Day:day"], "Amount Change", 2),
]


def _wrong(target: VendorTarget) -> list[str]:
    _create(target, TABLE, [("customer", 0), ("day", 3), ("amount", 2)], ROWS)
    yaml_text = MODEL_YAML.format(table=TABLE, schema=SCHEMAS.get(target.dialect, ""))
    raw, source_map = TrackedLoader().load_string(yaml_text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    wrong = []
    for dimensions, metric, want in CASES:
        query: dict[str, Any] = {"select": {"dimensions": dimensions, "measures": [metric]}}
        if dimensions:
            query["orderBy"] = [{"field": "Day"}]
        sql = CompilationPipeline().compile(
            QueryObject.model_validate(query), model, target.dialect
        )
        got = target.execute(sql.sql)[-1][metric]
        if isinstance(got, float) or got is None or int(got) != want:
            wrong.append(f"{metric}: {got!r}, want {want}")
    return wrong


def test_duckdb_inherited_metric_type(vendor_duckdb: VendorTarget) -> None:
    assert _wrong(vendor_duckdb) == []


def test_postgres_inherited_metric_type(vendor_postgres: VendorTarget) -> None:
    assert _wrong(vendor_postgres) == []


def test_oracle_inherited_metric_type(vendor_oracle: VendorTarget) -> None:
    assert _wrong(vendor_oracle) == []


def test_mysql_inherited_metric_type(vendor_mysql: VendorTarget) -> None:
    assert _wrong(vendor_mysql) == []


def test_clickhouse_inherited_metric_type(vendor_clickhouse: VendorTarget) -> None:
    assert _wrong(vendor_clickhouse) == []
