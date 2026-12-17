# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The route a query joins an object by does not depend on the order of its filters.

Fact -> A -> Dates and Fact -> B -> C -> Dates: ``Dates`` is reachable two
ways. Filters were joined one at a time, each from what the ones before it had
joined, so ``[C Flag, Date Name]`` reached ``Dates`` through ``C`` and
``[Date Name, C Flag]`` through ``A``: the same filters returned other rows.

Now every object the query names, selected or filtered, is planned at once:
a ``via:`` waypoint or a ``usePathNames`` entry decides its route, and
otherwise the nearest object the query names does, ties going to the one
nearer the base. A true tie is refused.
"""

from __future__ import annotations

from itertools import permutations
from typing import Any

import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.resolver import ReferenceResolver

A_FLAG = {"field": "A Flag", "op": "equals", "value": 1}
DATE_NAME = {"field": "Date Name", "op": "equals", "value": "target"}
C_PATH = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]


def _model(*, c: str = "C", secondary: bool = True, b_hop: bool = True) -> SemanticModel:
    """Fact -> A -> Dates, and Fact -> [B ->] C -> Dates.

    *c* names the second route's object, so a test can show its name plays no
    part; *secondary* makes C -> Dates a named secondary join (``c_dates``);
    without *b_hop* C joins Fact directly, as near the base as A.
    """
    fact_targets = ["A", "B"] if b_hop else ["A", c]
    shapes: dict[str, tuple[list[str], dict[str, tuple[str, str]]]] = {
        "Fact": (fact_targets, {"Amount": ("amount", "float")}),
        "A": (["Dates"], {"Flag": ("flag", "int")}),
        c: (["Dates"], {"Flag": ("flag", "int")}),
        "Dates": ([], {"Name": ("name", "string")}),
    }
    if b_hop:
        shapes["B"] = ([c], {})
    objects: dict[str, Any] = {}
    for name, (targets, extra) in shapes.items():
        columns: dict[str, Any] = {"ID": {"code": "id", "abstractType": "int", "primaryKey": True}}
        columns.update(
            {f"{t}ID": {"code": f"{t.lower()}_id", "abstractType": "int"} for t in targets}
        )
        columns.update({col: {"code": code, "abstractType": t} for col, (code, t) in extra.items()})
        joins = [
            {"joinType": "many-to-one", "joinTo": t, "columnsFrom": [f"{t}ID"], "columnsTo": ["ID"]}
            for t in targets
        ]
        objects[name] = {"code": name.lower(), "columns": columns, "joins": joins}
    if secondary:
        objects[c]["joins"][0].update(secondary=True, pathName="c_dates")
    raw = {
        "version": "1.0",
        "dataObjects": objects,
        "dimensions": {
            "A Flag": {"dataObject": "A", "column": "Flag", "resultType": "int"},
            "C Flag": {"dataObject": c, "column": "Flag", "resultType": "int"},
            "Date Name": {"dataObject": "Dates", "column": "Name", "resultType": "string"},
            "C Date Name": {
                "dataObject": "Dates",
                "column": "Name",
                "resultType": "string",
                "via": c,
            },
        },
        "measures": {
            "Revenue": {
                "columns": [{"dataObject": "Fact", "column": "Amount"}],
                "aggregation": "sum",
                "resultType": "float",
            }
        },
    }
    model, result = ReferenceResolver().resolve(raw)
    assert result.valid, result.errors
    return model


def _c_flag(c: str = "C") -> dict[str, Any]:
    return {"field": "C Flag", "op": "equals", "value": 1}


def _dates_joined_from(
    model: SemanticModel,
    where: list[dict[str, Any]],
    *,
    dimensions: list[str] | None = None,
    paths: list[dict[str, str]] | None = None,
) -> str:
    """The object ``Dates`` is joined from, and check it is joined once."""
    query = {"select": {"measures": ["Revenue"], "dimensions": dimensions or []}, "where": where}
    if paths:
        query["usePathNames"] = paths
    sql = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb").sql
    (join,) = [line for line in sql.splitlines() if 'JOIN "dates"' in line]
    return join.split(" ON ")[1].split(".")[0].strip('"')


class TestAPathNameDecides:
    @pytest.mark.parametrize("where", list(permutations([DATE_NAME, _c_flag(), A_FLAG])))
    def test_filters_in_any_order_reach_dates_through_c(self, where: Any) -> None:
        """A is still joined for its own filter, never as the route to Dates."""
        assert _dates_joined_from(_model(), list(where), paths=C_PATH) == "C"

    def test_the_dates_filter_alone_takes_the_named_path(self) -> None:
        assert _dates_joined_from(_model(), [DATE_NAME], paths=C_PATH) == "C"


class TestTheNearestNamedObjectWins:
    """No waypoint and no path name: two ordinary joins reach Dates."""

    @pytest.mark.parametrize("c", ["C", "Z"])
    @pytest.mark.parametrize("where", list(permutations([DATE_NAME, _c_flag()])))
    def test_a_filtered_c_is_nearer_than_a(self, where: Any, c: str) -> None:
        """Whatever the order, and whatever C is called."""
        model = _model(c=c, secondary=False)
        assert _dates_joined_from(model, list(where)) == c

    @pytest.mark.parametrize("where", list(permutations([DATE_NAME, _c_flag(), A_FLAG])))
    def test_between_two_as_near_the_one_nearer_the_base_wins(self, where: Any) -> None:
        assert _dates_joined_from(_model(secondary=False), list(where)) == "A"

    def test_a_dates_filter_alone_takes_the_shortest_route(self) -> None:
        assert _dates_joined_from(_model(secondary=False), [DATE_NAME]) == "A"

    def test_a_selected_field_takes_the_route_a_filter_would(self) -> None:
        model = _model(secondary=False)
        selected = _dates_joined_from(model, [_c_flag()], dimensions=["Date Name"])
        assert selected == _dates_joined_from(model, [_c_flag(), DATE_NAME]) == "C"


class TestAWaypointDecides:
    @pytest.mark.parametrize(
        "where",
        list(permutations([{"field": "C Date Name", "op": "equals", "value": "t"}, A_FLAG])),
    )
    def test_a_filtered_via_dimension_takes_its_waypoint(self, where: Any) -> None:
        """As the same dimension does when it is selected."""
        model = _model(secondary=False)
        assert _dates_joined_from(model, list(where)) == "C"
        assert _dates_joined_from(model, [], dimensions=["C Date Name"]) == "C"


def test_a_true_tie_is_refused() -> None:
    """A and C both join Fact and Dates directly: Date Name could mean either."""
    model = _model(secondary=False, b_hop=False)
    query = QueryObject.model_validate(
        {"select": {"measures": ["Revenue"]}, "where": [DATE_NAME, _c_flag(), A_FLAG]}
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    (error,) = [e for e in raised.value.errors if e.code == "AMBIGUOUS_JOIN_PATH"]
    assert error.path == "where"
    assert "'Date Name'" in error.message
