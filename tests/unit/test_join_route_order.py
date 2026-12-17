# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The route a query joins an object by does not depend on the order of its filters.

A model can reach one data object by two routes: through a secondary join a
query opens with ``usePathNames``, through a direct join beside a longer one,
or through a one-to-one join walked backwards. Filters were joined one at a
time, each from what the ones before it had joined, so the same filters in
another order could read the object in another role and return other rows.

Now every object the query names, selected or filtered, is planned at once:
a ``via`` or a ``usePathNames`` entry decides its route, and otherwise the
nearest object the query names does, ties going to the one nearer the base.
A true tie is refused, and so are two roles of one object in one query.

Every model here passes the semantic validator, and every route is checked by
the rows DuckDB returns, with data on which the two routes differ.
"""

from __future__ import annotations

import sys
from itertools import permutations
from pathlib import Path
from typing import Any

import duckdb
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.parser.validator import SemanticValidator

Join = tuple[str, str] | tuple[str, str, str]


def _model(
    objects: dict[str, tuple[list[str], list[Join]]],
    dimensions: dict[str, dict[str, Any]],
) -> SemanticModel:
    """A model of *objects* (name → its columns, its joins), validated.

    Each object has an integer key ``ID``; a join to ``T`` is many-to-one on
    ``TID`` unless it names its cardinality, and a third element makes it a
    secondary join of that ``pathName``. Columns are integers, ``Name`` text.
    """
    raw_objects: dict[str, Any] = {}
    for name, (columns, joins) in objects.items():
        cols: dict[str, Any] = {"ID": {"code": "id", "abstractType": "int", "primaryKey": True}}
        for column in columns:
            kind = "string" if column == "Name" else "int"
            cols[column] = {"code": column.lower(), "abstractType": kind}
        raw_joins = []
        for target, kind, *path in joins:
            cols[f"{target}ID"] = {"code": f"{target.lower()}_id", "abstractType": "int"}
            join: dict[str, Any] = {
                "joinType": kind,
                "joinTo": target,
                "columnsFrom": [f"{target}ID"],
                "columnsTo": ["ID"],
            }
            if path:
                join.update(secondary=True, pathName=path[0])
            raw_joins.append(join)
        raw_objects[name] = {"code": name.lower(), "columns": cols, "joins": raw_joins}
    raw = {
        "version": "1.0",
        "dataObjects": raw_objects,
        "dimensions": dimensions,
        "measures": {
            "Revenue": {
                "columns": [{"dataObject": "Fact", "column": "Amount"}],
                "aggregation": "sum",
                "resultType": "int",
            }
        },
    }
    model, result = ReferenceResolver().resolve(raw)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    return model


def _dim(obj: str, column: str, via: str | None = None) -> dict[str, Any]:
    dim: dict[str, Any] = {
        "dataObject": obj,
        "column": column,
        "resultType": "string" if column == "Name" else "int",
    }
    if via:
        dim["via"] = via
    return dim


def _rows(
    model: SemanticModel,
    setup: str,
    *,
    where: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    dimensions: list[str] | None = None,
    paths: list[dict[str, str]] | None = None,
) -> list[tuple[Any, ...]]:
    query: dict[str, Any] = {
        "select": {"measures": ["Revenue"], "dimensions": dimensions or []},
        "where": list(where),
    }
    if paths:
        query["usePathNames"] = paths
    sql = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb").sql
    con = duckdb.connect()
    con.execute(setup)
    return sorted(con.execute(sql).fetchall(), key=str)


def _refused(model: SemanticModel, where: list[dict[str, Any]]) -> list[Any]:
    query = QueryObject.model_validate({"select": {"measures": ["Revenue"]}, "where": where})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    return list(raised.value.errors)


def _is(field: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": "equals", "value": value}


# --- A path name: Fact -> A -> Dates, and Fact -> B -> C -> Dates on the secondary
# join c_dates. Fact 1 reaches 'target' through C, fact 2 through A.

PATH_SETUP = """
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'target'), (2, 'other')) t(id, name);
CREATE TABLE a AS SELECT * FROM (VALUES (1, 2, 1), (2, 1, 1)) t(id, dates_id, flag);
CREATE TABLE b AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, c_id);
CREATE TABLE c AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 1)) t(id, dates_id, flag);
CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
  t(id, a_id, b_id, amount);
"""
C_PATH = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]


@pytest.fixture(scope="module")
def path_model() -> SemanticModel:
    return _model(
        {
            "Fact": (["Amount"], [("A", "many-to-one"), ("B", "many-to-one")]),
            "A": (["Flag"], [("Dates", "many-to-one")]),
            "B": ([], [("C", "many-to-one")]),
            "C": (["Flag"], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], []),
        },
        {
            "A Flag": _dim("A", "Flag"),
            "C Flag": _dim("C", "Flag"),
            "Date Name": _dim("Dates", "Name"),
        },
    )


class TestAPathNameDecides:
    @pytest.mark.parametrize(
        "where",
        list(permutations([_is("Date Name", "target"), _is("C Flag", 1), _is("A Flag", 1)])),
    )
    def test_filters_in_any_order_read_dates_through_c(
        self, path_model: SemanticModel, where: Any
    ) -> None:
        """A is joined for its own filter only, never as the route to Dates."""
        assert _rows(path_model, PATH_SETUP, where=where, paths=C_PATH) == [(100,)]

    def test_the_dates_filter_alone_takes_the_named_path(self, path_model: SemanticModel) -> None:
        where = [_is("Date Name", "target")]
        assert _rows(path_model, PATH_SETUP, where=where, paths=C_PATH) == [(100,)]
        assert _rows(path_model, PATH_SETUP, where=where) == [(200,)]


# --- Roles: Fact joins Dates directly and through C. Fact 1 is dated 'x' and its C
# 'y'; fact 2 is dated 'y' and its C 'x'.

ROLE_SETUP = """
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'x'), (2, 'y')) t(id, name);
CREATE TABLE c AS SELECT * FROM (VALUES (10, 2), (20, 1)) t(id, dates_id);
CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 10, 100), (2, 2, 20, 200))
  t(id, dates_id, c_id, amount);
"""


@pytest.fixture(scope="module")
def role_model() -> SemanticModel:
    return _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("C", "many-to-one")]),
            "C": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {
            "Date Name": _dim("Dates", "Name"),
            "Fact Date": _dim("Dates", "Name", via="Fact"),
            "C Date": _dim("Dates", "Name", via="C"),
        },
    )


class TestAWaypointDecides:
    @pytest.mark.parametrize(
        "where", list(permutations([_is("C Date", "x"), _is("Date Name", "x")]))
    )
    def test_a_filtered_via_dimension_takes_its_waypoint(
        self, role_model: SemanticModel, where: Any
    ) -> None:
        """Fact 2's C is dated 'x'; through the direct join fact 1 would be."""
        assert _rows(role_model, ROLE_SETUP, where=where) == [(200,)]

    def test_filtering_a_role_keeps_the_rows_selecting_it_groups(
        self, role_model: SemanticModel
    ) -> None:
        grouped = _rows(role_model, ROLE_SETUP, dimensions=["C Date"])
        assert grouped == [("x", 200), ("y", 100)]
        assert _rows(role_model, ROLE_SETUP, where=[_is("C Date", "x")]) == [(200,)]

    @pytest.mark.parametrize(
        "where", list(permutations([_is("Fact Date", "x"), _is("C Date", "x")]))
    )
    def test_two_roles_of_one_object_are_refused(
        self, role_model: SemanticModel, where: Any
    ) -> None:
        """The query joins Dates once: both filters bound to whichever role
        came first, 100 in one order and 200 in the other."""
        errors = _refused(role_model, list(where))
        (error,) = [e for e in errors if e.code == "AMBIGUOUS_JOIN_PATH"]
        assert error.path == "where"
        assert "'Fact Date'" in error.message and "'C Date'" in error.message


# --- The nearest named object: Fact -> A -> Dates, and Fact -> B, where C joins B
# one-to-one and Dates. Fact 1 reaches 'target' through C, fact 2 through A.

NEAREST_SETUP = """
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'target'), (2, 'other')) t(id, name);
CREATE TABLE a AS SELECT * FROM (VALUES (1, 2, 1), (2, 1, 1)) t(id, dates_id, flag);
CREATE TABLE b AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE {c} AS SELECT * FROM (VALUES (11, 1, 1, 1), (12, 2, 2, 1)) t(id, b_id, dates_id, flag);
CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
  t(id, a_id, b_id, amount);
"""


def _nearest_model(c: str = "C") -> SemanticModel:
    return _model(
        {
            "Fact": (["Amount"], [("A", "many-to-one"), ("B", "many-to-one")]),
            "A": (["Flag"], [("Dates", "many-to-one")]),
            "B": ([], []),
            c: (["Flag"], [("B", "one-to-one"), ("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {
            "A Flag": _dim("A", "Flag"),
            "C Flag": _dim(c, "Flag"),
            "Date Name": _dim("Dates", "Name"),
        },
    )


class TestTheNearestNamedObjectWins:
    @pytest.mark.parametrize("c", ["C", "Z"])
    @pytest.mark.parametrize(
        "where", list(permutations([_is("Date Name", "target"), _is("C Flag", 1)]))
    )
    def test_a_named_c_is_nearer_than_a(self, where: Any, c: str) -> None:
        """Whatever the order, and whatever C is called."""
        rows = _rows(_nearest_model(c), NEAREST_SETUP.format(c=c.lower()), where=where)
        assert rows == [(100,)]

    @pytest.mark.parametrize(
        "where",
        list(permutations([_is("Date Name", "target"), _is("C Flag", 1), _is("A Flag", 1)])),
    )
    def test_of_two_as_near_the_one_nearer_the_base_wins(self, where: Any) -> None:
        """A and C both join Dates directly; A joins the base directly too."""
        assert _rows(_nearest_model(), NEAREST_SETUP.format(c="c"), where=where) == [(200,)]

    def test_a_dates_filter_alone_takes_the_shortest_route(self) -> None:
        where = [_is("Date Name", "target")]
        assert _rows(_nearest_model(), NEAREST_SETUP.format(c="c"), where=where) == [(200,)]

    def test_a_field_takes_one_route_selected_or_filtered(self) -> None:
        model, setup = _nearest_model(), NEAREST_SETUP.format(c="c")
        grouped = _rows(model, setup, where=[_is("C Flag", 1)], dimensions=["Date Name"])
        assert grouped == [("other", 200), ("target", 100)]
        filtered = _rows(model, setup, where=[_is("C Flag", 1), _is("Date Name", "target")])
        assert filtered == [(100,)]

    def test_a_one_to_one_join_walked_backwards_reaches_its_object(self) -> None:
        """C is reached from B against the declared direction of C -> B."""
        rows = _rows(_nearest_model(), NEAREST_SETUP.format(c="c"), dimensions=["C Flag"])
        assert rows == [(1, 300)]


def test_a_true_tie_is_refused() -> None:
    """C1 and C2 each join Dates and sit two joins from the base: 'Date Name'
    could mean either one's date."""
    model = _model(
        {
            "Fact": (["Amount"], [("B1", "many-to-one"), ("B2", "many-to-one")]),
            "B1": ([], []),
            "B2": ([], []),
            "C1": (["Flag"], [("B1", "one-to-one"), ("Dates", "many-to-one")]),
            "C2": (["Flag"], [("B2", "one-to-one"), ("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {
            "C1 Flag": _dim("C1", "Flag"),
            "C2 Flag": _dim("C2", "Flag"),
            "Date Name": _dim("Dates", "Name"),
        },
    )
    for where in permutations([_is("C1 Flag", 1), _is("C2 Flag", 1), _is("Date Name", "x")]):
        (error,) = [e for e in _refused(model, list(where)) if e.code == "AMBIGUOUS_JOIN_PATH"]
        assert error.path == "where"
        assert "'Date Name'" in error.message


# --- A cycle through a one-to-one join: Fact -> X -> Products <-> Suppliers -> Dates,
# and Fact -> Dates directly. The supplier's date is 2026, the fact's 2020.


@pytest.mark.parametrize("dates", ["Dates", "ZDates"])
def test_a_cycle_keeps_the_waypoint_whatever_the_names(dates: str) -> None:
    model = _model(
        {
            "Fact": (["Amount"], [("X", "many-to-one"), (dates, "many-to-one")]),
            "X": ([], [("Products", "many-to-one")]),
            "Products": (["Name"], [("Suppliers", "one-to-one")]),
            "Suppliers": ([], [(dates, "many-to-one")]),
            dates: (["Year"], []),
        },
        {
            "Product Name": _dim("Products", "Name"),
            "Supplier Year": _dim(dates, "Year", via="Suppliers"),
        },
    )
    setup = f"""
    CREATE TABLE {dates.lower()} AS SELECT * FROM (VALUES (1, 2020), (2, 2026)) t(id, year);
    CREATE TABLE suppliers AS SELECT * FROM (VALUES (5, 2)) t(id, {dates.lower()}_id);
    CREATE TABLE products AS SELECT * FROM (VALUES (7, 5, 'p')) t(id, suppliers_id, name);
    CREATE TABLE x AS SELECT * FROM (VALUES (3, 7)) t(id, products_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 3, 1, 100))
      t(id, x_id, {dates.lower()}_id, amount);
    """
    rows = _rows(model, setup, dimensions=["Product Name", "Supplier Year"])
    assert rows == [("p", 2026, 100)]


def test_a_filtered_waypoint_the_query_cannot_reach_is_refused() -> None:
    """``Purchase Channel`` reads Channels through Purchases, which a Revenue
    query on Sales cannot reach: the sales channel is not used instead, as
    selecting the dimension is refused too."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_cfl_via_dimension import MODEL_YAML

    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    errors = _refused(model, [_is("Purchase Channel", "web")])
    assert "UNREACHABLE_FILTER_OBJECT" in {e.code for e in errors}
