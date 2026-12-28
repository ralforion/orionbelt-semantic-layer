# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""sqlglot-based metric decomposition.

The regex decomposer could only handle a bare ``AGG(col)``, ``AGG(expr)``, or a
flat ``AGG(...) op AGG(...)``; anything with an aggregate *nested inside* a
larger expression (``ROUND(SUM(...))``, ``CASE WHEN SUM(...)``) fell through to
preserve-verbatim + LOSSY. The sqlglot decomposer parses the real AST, so those
now decompose into auto-measures + a metric formula.
"""

from __future__ import annotations

from typing import Any

import osi_orionbelt.converter as conv


def _model(expression: str, dialect: str = "ANSI_SQL") -> dict[str, Any]:
    return {
        "version": "0.2.0.dev0",
        "name": "sales",
        "datasets": [
            {
                "name": "Orders",
                "source": "A.P.ORDERS",
                "fields": [
                    {
                        "name": c,
                        "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": c}]},
                    }
                    for c in ("amount", "tax", "id", "region", "net[amount")
                ],
            }
        ],
        "metrics": [
            {
                "name": "M",
                "expression": {"dialects": [{"dialect": dialect, "expression": expression}]},
            }
        ],
    }


def _convert(expression: str, dialect: str = "ANSI_SQL") -> tuple[dict[str, Any], list[str]]:
    c = conv.OSItoOBML(_model(expression, dialect))
    obml = c.convert()
    return obml, [w for w in c.warnings if w.startswith("LOSSY")]


class TestNewlyDecomposable:
    """Aggregates nested in a larger expression now decompose (were LOSSY)."""

    def test_round_of_sum(self) -> None:
        obml, lossy = _convert("ROUND(SUM(Orders.amount), 2)")
        assert not lossy
        (measure,) = obml["measures"].values()
        assert measure["aggregation"] == "sum"
        assert obml["metrics"]["M"]["expression"] == "ROUND({[_Orders_amount_sum]}, 2)"

    def test_case_when_over_aggregates(self) -> None:
        obml, lossy = _convert("CASE WHEN SUM(Orders.amount) > 0 THEN SUM(Orders.tax) ELSE 0 END")
        assert not lossy
        assert set(obml["measures"]) == {"_Orders_amount_sum", "_Orders_tax_sum"}
        expr = obml["metrics"]["M"]["expression"]
        assert "{[_Orders_amount_sum]}" in expr and "{[_Orders_tax_sum]}" in expr

    def test_string_literal_with_dot_is_not_a_ref(self) -> None:
        # 'north.us' looks exactly like a dataset.column ref; AST-based
        # resolution must leave the string literal alone (the regex resolver used
        # to mis-resolve it and preserve the whole metric as LOSSY).
        obml, lossy = _convert(
            "SUM(CASE WHEN Orders.region = 'north.us' THEN Orders.amount ELSE 0 END)"
        )
        assert not lossy
        (measure,) = obml["measures"].values()
        assert "{[Orders].[region]}" in measure["expression"]
        assert "'north.us'" in measure["expression"]
        assert "{[north]" not in measure["expression"]


class TestSingleColumnAggregates:
    """Every single-column OBML aggregation converts to a measure, not LOSSY -
    including MODE and LISTAGG (which sqlglot models as Anonymous) and the
    statistical family. VAR_POP normalises to OBML `var_pop` (sqlglot renders it
    `VARIANCE_POP`) rather than being dropped as invalid."""

    def test_single_column_aggregates_convert(self) -> None:
        for expr, agg in [
            ("VAR_POP(Orders.amount)", "var_pop"),
            ("STDDEV(Orders.amount)", "stddev"),
            ("VARIANCE(Orders.amount)", "variance"),
            ("MEDIAN(Orders.amount)", "median"),
            ("MODE(Orders.region)", "mode"),
            ("LISTAGG(Orders.region)", "listagg"),
        ]:
            obml, lossy = _convert(expr)
            assert not lossy, expr
            (measure,) = obml["measures"].values()
            assert measure["aggregation"] == agg, expr
            # OrionBelt infers it from the aggregation and the column's type.
            assert "resultType" not in measure, expr


class TestPreservedAggregates:
    """Aggregates OBML cannot model as a single-column measure -> preserved,
    never emitted with a dropped argument."""

    def test_multi_column_aggregate_is_preserved(self) -> None:
        # CORR(a, b) needs a two-column measure; dropping b would be wrong.
        obml, lossy = _convert("CORR(Orders.amount, Orders.tax)")
        assert lossy
        assert not obml.get("measures")

    def test_listagg_with_delimiter_is_preserved(self) -> None:
        # The delimiter is a second argument OBML can't carry here.
        obml, lossy = _convert("LISTAGG(Orders.region, ',')")
        assert lossy
        assert not obml.get("measures")

    def test_metric_mixing_supported_and_unmodellable_is_preserved(self) -> None:
        obml, lossy = _convert("SUM(Orders.amount) + CORR(Orders.amount, Orders.tax)")
        assert lossy
        assert not obml.get("measures")


class TestBracketIdentifiers:
    """T-SQL-style [bracket] identifiers parse via the fallback normalisation."""

    def test_bracket_quoted_refs_resolve(self) -> None:
        obml, lossy = _convert("SUM([Orders].[amount])")
        assert not lossy
        (measure,) = obml["measures"].values()
        assert measure["columns"] == [{"dataObject": "Orders", "column": "amount"}]

    def test_a_bracket_quoted_name_may_hold_an_opening_bracket(self) -> None:
        obml, lossy = _convert("SUM([Orders].[net[amount])")
        assert not lossy
        (measure,) = obml["measures"].values()
        assert measure["columns"] == [{"dataObject": "Orders", "column": "net[amount"}]


class TestDecomposedLeavesAreTypedByTheLoader:
    """The decompose path once hard-coded every leaf to float, then guessed a
    type from the aggregation alone. Neither knew the column, so neither is
    written: OrionBelt infers it from the aggregation and the column's type."""

    def test_leaves_carry_no_result_type(self) -> None:
        obml, _ = _convert("SUM(Orders.amount) / COUNT(DISTINCT Orders.id)")
        assert "resultType" not in obml["measures"]["_Orders_amount_sum"]
        count = obml["measures"]["_Orders_id_count_distinct"]
        assert "resultType" not in count
        assert count["aggregation"] == "count"
        assert count["distinct"] is True


class TestStillPreserved:
    """No aggregate, or unparseable -> preserved verbatim + LOSSY (unchanged)."""

    def test_no_aggregate_is_preserved(self) -> None:
        _, lossy = _convert("Orders.amount + Orders.tax")
        assert lossy

    def test_nested_aggregate_is_preserved(self) -> None:
        # SUM(COUNT(...)) has no measure+metric representation.
        _, lossy = _convert("SUM(COUNT(Orders.id))")
        assert lossy
