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
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from orionbelt.ast.nodes import ColumnRef
from orionbelt.compiler.fanout import FanoutError
from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import QueryResolver, ResolutionError, ResolvedFilter
from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import ModelFilter, SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver
from orionbelt.parser.validator import SemanticValidator

Join = tuple[str, str] | tuple[str, str, str]


def _model(
    objects: dict[str, tuple[list[str], list[Join]]],
    dimensions: dict[str, dict[str, Any]],
    measures: dict[str, tuple[str, str]] | None = None,
    filters: list[dict[str, Any]] | None = None,
) -> SemanticModel:
    """A model of *objects* (name → its columns, its joins), validated.

    Each object has an integer key ``ID``; a join to ``T`` is on ``TID``, of
    the cardinality given, and a third element makes it a secondary join of
    that ``pathName``. Columns are integers, ``Name`` text. ``Revenue`` sums
    ``Fact.Amount``; *measures* adds sums of other ``(object, column)``s, and
    *filters* the model's static filters.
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
            name: {
                "columns": [{"dataObject": obj, "column": column}],
                "aggregation": "sum",
                "resultType": "int",
            }
            for name, (obj, column) in {"Revenue": ("Fact", "Amount"), **(measures or {})}.items()
        },
        **({"filters": filters} if filters else {}),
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
    measures: list[str] | None = None,
) -> list[tuple[Any, ...]]:
    query: dict[str, Any] = {
        "select": {"measures": measures or ["Revenue"], "dimensions": dimensions or []},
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


def _nearest_model(c: str = "C", filters: list[dict[str, Any]] | None = None) -> SemanticModel:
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
        filters=filters,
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


# --- Review round 2.


@pytest.mark.parametrize("a", ["A", "Z"])
def test_a_cycle_whose_way_in_ties_is_refused_whatever_the_names(a: str) -> None:
    """A and S join each other one-to-one, and A is reached from the base
    through B1 or through B2, equally near: which one is not the compiler's
    call, under either name."""
    model = _model(
        {
            "Fact": (["Amount"], [("B1", "many-to-one"), ("B2", "many-to-one")]),
            "B1": ([], []),
            "B2": ([], []),
            a: (["Flag"], [("B1", "one-to-one"), ("B2", "one-to-one"), ("S", "one-to-one")]),
            "S": (["Flag"], []),
        },
        {"A Flag": _dim(a, "Flag"), "S Flag": _dim("S", "Flag")},
    )
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["A Flag", "S Flag"], "measures": ["Revenue"]}}
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


# Fact -> X -> Record and Fact -> Profile, Record -> Profile one-to-one: naming
# Profile reaches Record through it, against the join's declared direction.
PROFILE_OBJECTS: dict[str, tuple[list[str], list[Join]]] = {
    "Fact": (["Amount"], [("X", "many-to-one"), ("Profile", "many-to-one")]),
    "X": ([], [("Record", "many-to-one")]),
    "Record": (["Credits", "Name"], [("Profile", "one-to-one")]),
    "Profile": (["Name"], []),
}
PROFILE_DIMENSIONS = {
    "Profile Name": _dim("Profile", "Name"),
    "Record Name": _dim("Record", "Name"),
}


def test_a_measure_reached_backwards_through_a_one_to_one_is_not_repeated() -> None:
    """Two sales of one record holding 7 credits: 7, not 14."""
    model = _model(PROFILE_OBJECTS, PROFILE_DIMENSIONS, {"Credits": ("Record", "Credits")})
    setup = """
    CREATE TABLE profile AS SELECT * FROM (VALUES (1, 'p')) t(id, name);
    CREATE TABLE record AS SELECT * FROM (VALUES (9, 1, 7, 'r')) t(id, profile_id, credits, name);
    CREATE TABLE x AS SELECT * FROM (VALUES (3, 9)) t(id, record_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 3, 1, 100), (2, 3, 1, 200))
      t(id, x_id, profile_id, amount);
    """
    rows = _rows(model, setup, dimensions=["Profile Name"], measures=["Revenue", "Credits"])
    assert rows == [("p", 300, 7)]


def test_a_union_leg_joins_what_a_one_to_one_reached_backwards_brings_in() -> None:
    """The leg joined ``to_object`` of every step, the one it came from on a
    step walked backwards, and named a table it never joined. The returns'
    leg reaches the record of their profile too, one to one, and shows it."""
    objects = {**PROFILE_OBJECTS, "Returns": (["Refund"], [("Profile", "many-to-one")])}
    model = _model(objects, PROFILE_DIMENSIONS, {"Refunds": ("Returns", "Refund")})
    setup = """
    CREATE TABLE profile AS SELECT * FROM (VALUES (1, 'p'), (2, 'q')) t(id, name);
    CREATE TABLE record AS SELECT * FROM (VALUES (9, 1, 7, 'r'), (8, 2, 0, 's'))
      t(id, profile_id, credits, name);
    CREATE TABLE x AS SELECT * FROM (VALUES (3, 9), (4, 8)) t(id, record_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 3, 1, 100), (2, 4, 2, 200))
      t(id, x_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 10)) t(id, profile_id, refund);
    """
    rows = _rows(
        model,
        setup,
        dimensions=["Profile Name", "Record Name"],
        measures=["Revenue", "Refunds"],
    )
    assert ("p", "r", 100, 10) in rows
    assert ("q", "s", 200, None) in rows
    assert sum(r[3] or 0 for r in rows) == 10


def test_a_role_filter_leaves_a_leg_that_cannot_reach_its_waypoint() -> None:
    """``Purchase Channel`` is the channel read through Purchases: the Sales
    leg cannot read it, so Revenue is computed without it and the query says
    so, rather than filtering sales by their own channel."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_cfl_via_dimension import MODEL_YAML

    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Revenue", "Spend"]},
            "where": [_is("Purchase Channel", "Web")],
        }
    )
    compiled = CompilationPipeline().compile(query, model, "duckdb")
    con = duckdb.connect()
    con.execute(
        """
        CREATE TABLE channels AS SELECT * FROM (VALUES ('c1', 'Web'), ('c2', 'Shop')) t(id, name);
        CREATE TABLE sales AS SELECT * FROM (VALUES ('s1', 'c1', 10.0), ('s2', 'c2', 20.0))
          t(id, channel_id, amount);
        CREATE TABLE purchases AS SELECT * FROM
          (VALUES ('p1', 'c1', 's1', 3.0), ('p2', 'c2', 's2', 5.0), ('p3', 'c2', 's2', 7.0))
          t(id, channel_id, sale_id, cost);
        """
    )
    assert con.execute(compiled.sql).fetchall() == [(30.0, 3.0)]
    assert [w.code for w in compiled.warnings] == ["FILTER_NOT_APPLIED"]


def test_an_object_reached_through_a_named_path_is_read_the_same_selected_or_not() -> None:
    """Fact joins Dates directly (the order date) and through X on the named
    path x_dates; Months hangs off Dates. Grouping by Month alone passes
    through Dates, which the query reaches by the path it names: adding Date
    to the grouping must not swap January's revenue with February's."""
    model = _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("X", "many-to-one")]),
            "X": ([], [("Dates", "many-to-one", "x_dates")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name"), "Month": _dim("Months", "Name")},
    )
    setup = """
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan'), (2, 'Feb')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, months_id, name);
    CREATE TABLE x AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, dates_id, x_id, amount);
    """
    path = [{"source": "X", "target": "Dates", "pathName": "x_dates"}]
    by_month = _rows(model, setup, dimensions=["Month"], paths=path)
    by_month_and_date = _rows(model, setup, dimensions=["Month", "Date"], paths=path)
    assert by_month == [("Feb", 100), ("Jan", 200)]
    assert sorted((r[0], r[-1]) for r in by_month_and_date) == by_month


# --- Review round 3.


def _cfl_via_model() -> SemanticModel:
    sys.path.insert(0, str(Path(__file__).parent))
    from test_cfl_via_dimension import MODEL_YAML

    raw, source_map = TrackedLoader().load_string(MODEL_YAML)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    return model


CFL_VIA_SETUP = """
CREATE TABLE channels AS SELECT * FROM (VALUES ('c1', 'Web'), ('c2', 'Shop')) t(id, name);
CREATE TABLE sales AS SELECT * FROM (VALUES ('s1', 'c1', 10.0), ('s2', 'c2', 20.0))
  t(id, channel_id, amount);
CREATE TABLE purchases AS SELECT * FROM
  (VALUES ('p1', 'c1', 's1', 3.0), ('p2', 'c2', 's2', 5.0), ('p3', 'c2', 's2', 7.0))
  t(id, channel_id, sale_id, cost);
"""


@pytest.mark.parametrize("grouped", [False, True])
def test_an_and_group_applies_each_condition_a_leg_can(grouped: bool) -> None:
    """Purchase Channel (via Purchases) and Sales.Sale Id: the Sales leg
    applies the sale filter and skips the role one, whether the two are
    written apart or as one AND group."""
    filters = [_is("Purchase Channel", "Web"), _is("Sales.Sale Id", "s1")]
    where = [{"logic": "and", "filters": filters}] if grouped else filters
    query = QueryObject.model_validate(
        {"select": {"measures": ["Revenue", "Spend"]}, "where": where}
    )
    compiled = CompilationPipeline().compile(query, _cfl_via_model(), "duckdb")
    con = duckdb.connect()
    con.execute(CFL_VIA_SETUP)
    assert con.execute(compiled.sql).fetchall() == [(10.0, 3.0)]


def test_a_raw_union_leg_leaves_a_role_filter_it_cannot_reach() -> None:
    """Listing sales and purchases: the sales rows are not cut by the channel
    read through Purchases, and the query says so."""
    query = QueryObject.model_validate(
        {
            "select": {"fields": ["Sales.Amount", "Purchases.Cost"]},
            "where": [_is("Purchase Channel", "Web")],
        }
    )
    compiled = CompilationPipeline().compile(query, _cfl_via_model(), "duckdb")
    con = duckdb.connect()
    con.execute(CFL_VIA_SETUP)
    rows = sorted(con.execute(compiled.sql).fetchall(), key=str)
    assert rows == [(10.0, None), (20.0, None), (None, 3.0)]
    assert "FILTER_NOT_APPLIED" in {w.code for w in compiled.warnings}


def test_the_rows_without_children_match_the_route_the_query_names() -> None:
    """Credits live on Dates, which the query reaches through C on the named
    path. The dates no accepted fact reaches are counted beside it, by that
    same route: 6 for the date fact 1 reaches through C, 5 + 7 for the
    others. By the direct join, date 2 counted twice and date 1 not at all."""
    model = _model(
        {
            "Fact": (["Amount", "Note"], [("Dates", "many-to-one"), ("C", "many-to-one")]),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Credits"], []),
        },
        {},
        {"Credits": ("Dates", "Credits")},
    )
    setup = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 5), (2, 6), (3, 7)) t(id, credits);
    CREATE TABLE c AS SELECT * FROM (VALUES (10, 2)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 10, 100, NULL))
      t(id, dates_id, c_id, amount, note);
    """
    rows = _rows(
        model,
        setup,
        where=[{"field": "Fact.Note", "op": "notset"}],
        paths=[{"source": "C", "target": "Dates", "pathName": "c_dates"}],
        measures=["Revenue", "Credits"],
    )
    assert rows == [(100, 18)]


def test_a_parent_without_children_keeps_what_a_one_to_one_reached_backwards_holds() -> None:
    """Profile 2 has no sales: the leg for it still reads its record's name
    through Record -> Profile, joined against its declared direction."""
    model = _model(
        {
            "Fact": (["Amount", "Note"], [("Profile", "many-to-one")]),
            "Profile": (["Credits"], []),
            "Record": (["Name"], [("Profile", "one-to-one")]),
        },
        {"Record Name": _dim("Record", "Name")},
        {"Credits": ("Profile", "Credits")},
    )
    setup = """
    CREATE TABLE profile AS SELECT * FROM (VALUES (1, 5), (2, 6)) t(id, credits);
    CREATE TABLE record AS SELECT * FROM (VALUES (11, 1, 'r1'), (12, 2, 'r2'))
      t(id, profile_id, name);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100, NULL)) t(id, profile_id, amount, note);
    """
    rows = _rows(
        model,
        setup,
        where=[{"field": "Fact.Note", "op": "notset"}],
        dimensions=["Record Name"],
        measures=["Revenue", "Credits"],
    )
    assert rows == [("r1", 100, 5), ("r2", None, 6)]


def test_two_chained_path_names_route_a_month_alone_as_with_its_date() -> None:
    """C -> Dates and Dates -> Months (the calendar month) both named: a
    grouping by Month alone passes through Dates by the same two paths as one
    by Month and Date."""
    objects: dict[str, Any] = {
        "Fact": {
            "code": "fact",
            "columns": {
                "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                "Amount": {"code": "amount", "abstractType": "int"},
                "DatesID": {"code": "dates_id", "abstractType": "int"},
                "CID": {"code": "c_id", "abstractType": "int"},
            },
            "joins": [
                {
                    "joinType": "many-to-one",
                    "joinTo": "Dates",
                    "columnsFrom": ["DatesID"],
                    "columnsTo": ["ID"],
                },
                {
                    "joinType": "many-to-one",
                    "joinTo": "C",
                    "columnsFrom": ["CID"],
                    "columnsTo": ["ID"],
                },
            ],
        },
        "C": {
            "code": "c",
            "columns": {
                "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                "DatesID": {"code": "dates_id", "abstractType": "int"},
            },
            "joins": [
                {
                    "joinType": "many-to-one",
                    "joinTo": "Dates",
                    "columnsFrom": ["DatesID"],
                    "columnsTo": ["ID"],
                    "secondary": True,
                    "pathName": "c_dates",
                },
            ],
        },
        "Dates": {
            "code": "dates",
            "columns": {
                "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                "Name": {"code": "name", "abstractType": "string"},
                "FiscalID": {"code": "fiscal_id", "abstractType": "int"},
                "CalendarID": {"code": "calendar_id", "abstractType": "int"},
            },
            "joins": [
                {
                    "joinType": "many-to-one",
                    "joinTo": "Months",
                    "columnsFrom": ["FiscalID"],
                    "columnsTo": ["ID"],
                },
                {
                    "joinType": "many-to-one",
                    "joinTo": "Months",
                    "columnsFrom": ["CalendarID"],
                    "columnsTo": ["ID"],
                    "secondary": True,
                    "pathName": "calendar",
                },
            ],
        },
        "Months": {
            "code": "months",
            "columns": {
                "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                "Name": {"code": "name", "abstractType": "string"},
            },
        },
    }
    raw = {
        "version": "1.0",
        "dataObjects": objects,
        "dimensions": {"Date": _dim("Dates", "Name"), "Month": _dim("Months", "Name")},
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
    # Fact 1 is dated d1 and its C d2; fact 2 the other way round. d1's
    # calendar month is Jan and its fiscal one Feb; d2 the other way round.
    setup = """
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan'), (2, 'Feb')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1', 2, 1), (2, 'd2', 1, 2))
      t(id, name, fiscal_id, calendar_id);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, dates_id, c_id, amount);
    """
    paths = [
        {"source": "C", "target": "Dates", "pathName": "c_dates"},
        {"source": "Dates", "target": "Months", "pathName": "calendar"},
    ]
    by_month = _rows(model, setup, dimensions=["Month"], paths=paths)
    by_month_and_date = _rows(model, setup, dimensions=["Month", "Date"], paths=paths)
    # Through C: fact 1 is on d2 (calendar Feb), fact 2 on d1 (calendar Jan).
    assert by_month == [("Feb", 100), ("Jan", 200)]
    assert sorted((r[0], r[-1]) for r in by_month_and_date) == by_month


# --- Review round 4.


def _cfl_rows(where: list[Any], *, raw: bool = False) -> tuple[list[Any], set[str]]:
    select: dict[str, Any] = (
        {"fields": ["Sales.Amount", "Purchases.Cost"]}
        if raw
        else {"measures": ["Revenue", "Spend"]}
    )
    query = QueryObject.model_validate({"select": select, "where": where})
    compiled = CompilationPipeline().compile(query, _cfl_via_model(), "duckdb")
    con = duckdb.connect()
    con.execute(CFL_VIA_SETUP)
    rows = sorted(con.execute(compiled.sql).fetchall(), key=str)
    return rows, {w.code for w in compiled.warnings}


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("grouped", [False, True])
def test_one_predicate_in_two_roles_keeps_each_role(grouped: bool, raw: bool) -> None:
    """``Channel = Web`` and ``Purchase Channel = Web`` render the same SQL:
    the Sales leg applies the first and skips the second."""
    filters = [_is("Channel", "Web"), _is("Purchase Channel", "Web")]
    where = [{"logic": "and", "filters": filters}] if grouped else filters
    rows, warnings = _cfl_rows(where, raw=raw)
    assert rows == ([(10.0, None), (None, 3.0)] if raw else [(10.0, 3.0)])
    assert "FILTER_NOT_APPLIED" in warnings


@pytest.mark.parametrize("raw", [False, True])
def test_a_role_filter_of_two_conditions_keeps_its_role_in_both(raw: bool) -> None:
    """``notblank`` is a NULL test and a blank test: the Sales leg skips both."""
    rows, warnings = _cfl_rows([{"field": "Purchase Channel", "op": "notblank"}], raw=raw)
    if raw:
        assert rows == [(10.0, None), (20.0, None), (None, 3.0), (None, 5.0), (None, 7.0)]
    else:
        assert rows == [(30.0, 15.0)]
    assert "FILTER_NOT_APPLIED" in warnings


POP_MODEL = """
version: 1.0
dataObjects:
  Customers:
    code: customers
    columns:
      Customer ID: {code: id, abstractType: int, primaryKey: true}
      Credit: {code: credit, abstractType: float}
  Accounts:
    code: accounts
    columns:
      Account ID: {code: id, abstractType: int, primaryKey: true}
      Account Customer ID: {code: customer_id, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Account Customer ID]
        columnsTo: [Customer ID]
        secondary: true
        pathName: account_customer
  Orders:
    code: orders
    columns:
      Order ID: {code: id, abstractType: int, primaryKey: true}
      Order Customer ID: {code: customer_id, abstractType: int}
      Order Account ID: {code: account_id, abstractType: int}
      Order Date: {code: order_date, abstractType: date}
      Note: {code: note, abstractType: string}
      Amount: {code: amount, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer ID]
        columnsTo: [Customer ID]
      - joinType: many-to-one
        joinTo: Accounts
        columnsFrom: [Order Account ID]
        columnsTo: [Account ID]
dimensions:
  Order Month: {dataObject: Orders, column: Order Date, resultType: date, timeGrain: month}
measures:
  Revenue:
    columns: [{dataObject: Orders, column: Amount}]
    aggregation: sum
    resultType: float
  Total Credit:
    columns: [{dataObject: Customers, column: Credit}]
    aggregation: sum
    resultType: float
metrics:
  Prior Revenue:
    type: period_over_period
    expression: '{[Revenue]}'
    periodOverPeriod:
      timeDimension: Order Month
      grain: month
      offset: -1
      offsetGrain: month
      comparison: previousValue
"""


def test_a_period_over_period_query_counts_the_same_parents_without_children() -> None:
    """The order reaches customer 2 through its account, the path the query
    names; customers 1 and 3 (credit 10 + 40) have no order by that route.
    Adding a prior-period metric must not count them by the direct join
    instead (customers 2 and 3, 60)."""
    raw, source_map = TrackedLoader().load_string(POP_MODEL)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1, 10.0), (2, 20.0), (3, 40.0))
      t(id, credit);
    CREATE TABLE accounts AS SELECT * FROM (VALUES (7, 2)) t(id, customer_id);
    CREATE TABLE orders AS SELECT * FROM
      (VALUES (1, 1, 7, DATE '2026-01-05', CAST(NULL AS VARCHAR), 100.0))
      t(id, customer_id, account_id, order_date, note, amount);
    """

    def credit_rows(measures: list[str]) -> list[Any]:
        query = QueryObject.model_validate(
            {
                "select": {"dimensions": ["Order Month"], "measures": measures},
                "where": [{"field": "Orders.Note", "op": "notset"}],
                "usePathNames": [
                    {"source": "Accounts", "target": "Customers", "pathName": "account_customer"}
                ],
            }
        )
        sql = CompilationPipeline().compile(query, model, "duckdb").sql
        con = duckdb.connect()
        con.execute(setup)
        cursor = con.execute(sql)
        names = [d[0] for d in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        return sorted(((str(r["Order Month"])[:7], r["Total Credit"]) for r in rows), key=str)

    plain = credit_rows(["Revenue", "Total Credit"])
    assert plain == [("2026-01", 20.0), ("None", 50.0)]
    assert credit_rows(["Revenue", "Total Credit", "Prior Revenue"]) == plain


def test_a_cycle_falls_back_on_the_named_path_too() -> None:
    """Months and its Label join one-to-one, so each is the other's nearest:
    the cycle is broken from the base, and that route to Months passes Dates,
    which the query reaches through C. Month alone and Month with Label read
    the same dates."""
    model = _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("C", "many-to-one")]),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
            "Label": (["Name"], [("Months", "one-to-one")]),
        },
        {
            "Month": _dim("Months", "Name"),
            "Month Label": _dim("Label", "Name"),
        },
    )
    setup = """
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan'), (2, 'Feb')) t(id, name);
    CREATE TABLE label AS SELECT * FROM (VALUES (21, 1, 'January'), (22, 2, 'February'))
      t(id, months_id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, months_id, name);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, dates_id, c_id, amount);
    """
    path = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    by_month = _rows(model, setup, dimensions=["Month"], paths=path)
    with_label = _rows(model, setup, dimensions=["Month", "Month Label"], paths=path)
    # Through C: fact 1 is on d2 (Feb), fact 2 on d1 (Jan).
    assert by_month == [("Feb", 100), ("Jan", 200)]
    assert sorted((r[0], r[-1]) for r in with_label) == by_month


# --- Review round 5.


@pytest.mark.parametrize("raw", [False, True])
def test_a_single_child_or_group_keeps_its_childs_roles(raw: bool) -> None:
    """An OR of one AND group renders as that group: the Sales leg applies
    the sale filter and skips the role one, as it does without the OR."""
    inner = {
        "logic": "and",
        "filters": [_is("Purchase Channel", "Web"), _is("Sales.Sale Id", "s1")],
    }
    rows, warnings = _cfl_rows([{"logic": "or", "filters": [inner]}], raw=raw)
    assert rows == ([(10.0, None), (None, 3.0)] if raw else [(10.0, 3.0)])
    assert "FILTER_NOT_APPLIED" in warnings


@pytest.mark.parametrize("reverse", [False, True])
def test_two_path_names_to_one_object_are_refused_in_either_order(reverse: bool) -> None:
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [("Dates", "many-to-one"), ("A", "many-to-one"), ("C", "many-to-one")],
            ),
            "A": ([], [("Dates", "many-to-one", "a_dates")]),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], []),
        },
        {"Date Name": _dim("Dates", "Name")},
    )
    paths = [
        {"source": "A", "target": "Dates", "pathName": "a_dates"},
        {"source": "C", "target": "Dates", "pathName": "c_dates"},
    ]
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Date Name"], "measures": ["Revenue"]},
            "usePathNames": paths[::-1] if reverse else paths,
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    (error,) = [e for e in raised.value.errors if e.code == "AMBIGUOUS_JOIN_PATH"]
    assert error.path == "usePathNames"


# Fact and Returns both join Profile; Record joins Profile one-to-one.
RECORD_OBJECTS: dict[str, tuple[list[str], list[Join]]] = {
    "Fact": (["Amount"], [("Profile", "many-to-one")]),
    "Returns": (["Refund"], [("Profile", "many-to-one")]),
    "Profile": ([], []),
    "Record": (["Name"], [("Profile", "one-to-one")]),
}
RECORD_SETUP = """
CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE record AS SELECT * FROM (VALUES (11, 1, 'r'), (12, 2, 's')) t(id, profile_id, name);
CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, profile_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 10), (2, 2, 20)) t(id, profile_id, refund);
"""


def _record_model() -> SemanticModel:
    return _model(
        RECORD_OBJECTS, {"Record Name": _dim("Record", "Name")}, {"Refunds": ("Returns", "Refund")}
    )


def test_a_plan_with_one_fact_filters_what_a_one_to_one_reached_backwards_reaches() -> None:
    where = [_is("Record Name", "r")]
    assert _rows(_record_model(), RECORD_SETUP, where=where) == [(100,)]
    assert _rows(_record_model(), RECORD_SETUP, where=where, measures=["Refunds"]) == [(10,)]


def test_a_union_leg_applies_a_filter_a_one_to_one_reached_backwards_reaches() -> None:
    """The record of each profile is reached by walking its one-to-one join
    backwards. Each leg reaches it at its fact's grain and applies the
    filter, where it computed without it (``FILTER_NOT_APPLIED``)."""
    where = [_is("Record Name", "r")]
    rows = _rows(_record_model(), RECORD_SETUP, where=where, measures=["Revenue", "Refunds"])
    assert rows == [(100, 10)]


def test_a_tie_in_a_union_leg_is_refused_as_in_a_plan_with_one_fact() -> None:
    """Purchases reaches Dates through C1 and through C2, equally near: Spend
    by date is refused as ambiguous. Beside Revenue, whose fact (with the most
    joins) is the base, the query ran on the Purchases leg's first route,
    which followed the object names: it is refused too."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [("Dates", "many-to-one"), ("X1", "many-to-one"), ("X2", "many-to-one")],
            ),
            "X1": ([], []),
            "X2": ([], []),
            "Purchases": (["Cost"], [("B1", "many-to-one"), ("B2", "many-to-one")]),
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
        {"Spend": ("Purchases", "Cost")},
    )
    for measures in (["Spend"], ["Revenue", "Spend"]):
        query = QueryObject.model_validate(
            {
                "select": {
                    "dimensions": ["C1 Flag", "C2 Flag", "Date Name"],
                    "measures": measures,
                }
            }
        )
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(query, model, "duckdb")
        if measures == ["Spend"]:
            assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


@pytest.mark.parametrize("b", ["A", "Z"])
def test_every_candidate_of_a_tie_is_checked_for_a_named_path(b: str) -> None:
    """Months is two joins from the base through Dates and through B (Months
    joins B one-to-one): a tie. The route through Dates passes the date path
    the query names, so Dates joins the plan and Months is read through it,
    whatever B is called."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [("Dates", "many-to-one"), ("C", "many-to-one"), (b, "many-to-one")],
            ),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], [(b, "one-to-one")]),
            b: ([], []),
        },
        {"Month": _dim("Months", "Name")},
    )
    setup = f"""
    CREATE TABLE {b.lower()} AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan', 1), (2, 'Feb', 2))
      t(id, name, {b.lower()}_id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, months_id, name);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, dates_id, c_id, {b.lower()}_id, amount);
    """
    path = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    # Through C: fact 1 is on d2 (Feb), fact 2 on d1 (Jan). Through B or the
    # direct date it would be the other way round.
    assert _rows(model, setup, dimensions=["Month"], paths=path) == [("Feb", 100), ("Jan", 200)]


def test_a_skipped_role_filter_joins_nothing() -> None:
    """Sales joins Channels with ``required: true`` (an inner join). The
    Sales leg skips the Purchase Channel filter, so it must not join Channels
    for it and drop the sale without a channel: Revenue 70, not 30."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_cfl_via_dimension import MODEL_YAML

    required = MODEL_YAML.replace(
        "        joinTo: Channels\n        columnsFrom: [Sale Channel Id]",
        "        joinTo: Channels\n        required: true\n        columnsFrom: [Sale Channel Id]",
    )
    assert required != MODEL_YAML
    raw, source_map = TrackedLoader().load_string(required)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    query = QueryObject.model_validate(
        {"select": {"measures": ["Revenue", "Spend"]}, "where": [_is("Purchase Channel", "Web")]}
    )
    compiled = CompilationPipeline().compile(query, model, "duckdb")
    con = duckdb.connect()
    con.execute(CFL_VIA_SETUP + "INSERT INTO sales VALUES ('s3', NULL, 40.0);")
    assert con.execute(compiled.sql).fetchall() == [(70.0, 3.0)]
    assert "FILTER_NOT_APPLIED" in {w.code for w in compiled.warnings}


# --- Review round 6. The union legs reach along declared joins again (round
# 5 had them walk joins backwards, which multiplied rows the dedup and the raw
# union were not built for). Since round 48 an aggregating leg walks one-to-one
# joins backwards again, and only those, which repeat no row; a raw listing
# still follows declared joins.


def test_a_raw_union_of_facts_sharing_a_one_to_one_object_lists_each_fact_once() -> None:
    """Fact and Returns each join Shared one-to-one: each leg lists its own
    fact's rows, not the other's too (600 and 120 instead of 300 and 60)."""
    model = _model(
        {
            "Fact": (["Amount"], [("Shared", "one-to-one")]),
            "Returns": (["Refund"], [("Shared", "one-to-one")]),
            "Shared": (["Name"], []),
        },
        {},
        {"Refunds": ("Returns", "Refund")},
    )
    setup = """
    CREATE TABLE shared AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) t(id, name);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, shared_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 20), (2, 2, 40)) t(id, shared_id, refund);
    """
    query = QueryObject.model_validate({"select": {"fields": ["Fact.Amount", "Returns.Refund"]}})
    con = duckdb.connect()
    con.execute(setup)
    rows = con.execute(CompilationPipeline().compile(query, model, "duckdb").sql).fetchall()
    assert sum(r[0] or 0 for r in rows) == 300
    assert sum(r[1] or 0 for r in rows) == 60


def _shipping_model() -> SemanticModel:
    """Sales and Returns each join Dates by its order date, and by a named
    shipping path of its own."""

    def fact(name: str, measure: str) -> dict[str, Any]:
        return {
            "code": name.lower(),
            "columns": {
                "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                measure: {"code": measure.lower(), "abstractType": "int"},
                "OrderDateID": {"code": "order_date_id", "abstractType": "int"},
                "ShipDateID": {"code": "ship_date_id", "abstractType": "int"},
            },
            "joins": [
                {
                    "joinType": "many-to-one",
                    "joinTo": "Dates",
                    "columnsFrom": ["OrderDateID"],
                    "columnsTo": ["ID"],
                },
                {
                    "joinType": "many-to-one",
                    "joinTo": "Dates",
                    "columnsFrom": ["ShipDateID"],
                    "columnsTo": ["ID"],
                    "secondary": True,
                    "pathName": f"{name.lower()}_shipped",
                },
            ],
        }

    raw = {
        "version": "1.0",
        "dataObjects": {
            "Sales": fact("Sales", "Amount"),
            "Returns": fact("Returns", "Refund"),
            "Dates": {
                "code": "dates",
                "columns": {
                    "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                    "Name": {"code": "name", "abstractType": "string"},
                },
            },
        },
        "dimensions": {"Date": _dim("Dates", "Name")},
        "measures": {
            "Revenue": {
                "columns": [{"dataObject": "Sales", "column": "Amount"}],
                "aggregation": "sum",
                "resultType": "int",
            },
            "Refunds": {
                "columns": [{"dataObject": "Returns", "column": "Refund"}],
                "aggregation": "sum",
                "resultType": "int",
            },
        },
    }
    model, result = ReferenceResolver().resolve(raw)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    return model


SHIPPING_SETUP = """
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE sales AS SELECT * FROM (VALUES (1, 100, 1, 2))
  t(id, amount, order_date_id, ship_date_id);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 10, 1, 2))
  t(id, refund, order_date_id, ship_date_id);
"""
SHIPPED = [
    {"source": "Sales", "target": "Dates", "pathName": "sales_shipped"},
    {"source": "Returns", "target": "Dates", "pathName": "returns_shipped"},
]


@pytest.mark.parametrize("reverse", [False, True])
def test_each_fact_takes_its_own_named_path(reverse: bool) -> None:
    """Two facts, each with its own shipping path to Dates: each leg reaches
    one of the two sources, so neither is ambiguous, whatever the order."""
    paths = SHIPPED[::-1] if reverse else SHIPPED
    rows = _rows(
        _shipping_model(),
        SHIPPING_SETUP,
        dimensions=["Date"],
        measures=["Revenue", "Refunds"],
        paths=paths,
    )
    assert rows == [("d2", 100, 10)]
    query = QueryObject.model_validate(
        {
            "select": {"fields": ["Sales.Amount", "Dates.Name", "Returns.Refund"]},
            "usePathNames": paths,
        }
    )
    con = duckdb.connect()
    con.execute(SHIPPING_SETUP)
    listed = con.execute(CompilationPipeline().compile(query, _shipping_model(), "duckdb").sql)
    assert sorted(listed.fetchall(), key=str) == [(100, "d2", None), (None, "d2", 10)]


@pytest.mark.parametrize("reverse", [False, True])
def test_two_path_names_for_one_join_are_refused(reverse: bool) -> None:
    paths = [
        {"source": "Sales", "target": "Dates", "pathName": "sales_shipped"},
        {"source": "Sales", "target": "Dates", "pathName": "returns_shipped"},
    ]
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Date"], "measures": ["Revenue"]},
            "usePathNames": paths[::-1] if reverse else paths,
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, _shipping_model(), "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


def test_a_role_a_leg_pads_joins_nothing() -> None:
    """Purchase Channel (via Purchases) selected beside Revenue: the Sales
    leg pads it, so it must not join Channels for it, and with ``required:
    true`` drop the sale without a channel: Revenue still totals 70."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_cfl_via_dimension import MODEL_YAML

    required = MODEL_YAML.replace(
        "        joinTo: Channels\n        columnsFrom: [Sale Channel Id]",
        "        joinTo: Channels\n        required: true\n        columnsFrom: [Sale Channel Id]",
    )
    raw, source_map = TrackedLoader().load_string(required)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Purchase Channel"], "measures": ["Revenue", "Spend"]}}
    )
    con = duckdb.connect()
    con.execute(CFL_VIA_SETUP + "INSERT INTO sales VALUES ('s3', NULL, 40.0);")
    rows = con.execute(CompilationPipeline().compile(query, model, "duckdb").sql).fetchall()
    assert sum(r[1] or 0 for r in rows) == 70.0
    assert sum(r[2] or 0 for r in rows) == 15.0


# --- Review round 7.


def _bridged_model() -> SemanticModel:
    """Fact joins Dates directly, and a Bridge many-to-many whose named path
    bridged reaches Dates too; Purchases joins Dates."""
    return _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("Bridge", "many-to-many")]),
            "Bridge": ([], [("Dates", "many-to-one", "bridged")]),
            "Purchases": (["Cost"], [("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name")},
        {"Spend": ("Purchases", "Cost")},
    )


@pytest.mark.parametrize("measures", [["Revenue"], ["Revenue", "Spend"]])
def test_a_named_path_through_a_bridge_is_refused_beside_another_fact_too(
    measures: list[str],
) -> None:
    """A Date filter read through the bridge's path repeats each sale once
    per bridge row, and nothing grouped tells the copies apart: refused
    alone, and refused beside Spend rather than summing Revenue twice (600
    for 300). Grouped by Date the bridge is a junction, and allowed."""
    query = QueryObject.model_validate(
        {
            "select": {"measures": measures},
            "where": [_is("Date", "d1")],
            "usePathNames": [{"source": "Bridge", "target": "Dates", "pathName": "bridged"}],
        }
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, _bridged_model(), "duckdb")


@pytest.mark.parametrize("exclude", [False, True])
def test_competing_path_names_are_refused_with_dimensions_exclude_too(exclude: bool) -> None:
    """Paths named to Dates from A and from C, both reached: refused for a
    dimension query, with dimensionsExclude as without."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [
                    ("Dates", "many-to-one"),
                    ("A", "many-to-one"),
                    ("C", "many-to-one"),
                    ("Store", "many-to-one"),
                ],
            ),
            "A": ([], [("Dates", "many-to-one", "a_dates")]),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], []),
            "Store": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name"), "Store": _dim("Store", "Name")},
    )
    query: dict[str, Any] = {
        "select": {"dimensions": ["Date", "Store"]},
        "usePathNames": [
            {"source": "A", "target": "Dates", "pathName": "a_dates"},
            {"source": "C", "target": "Dates", "pathName": "c_dates"},
        ],
    }
    if exclude:
        query["dimensionsExclude"] = True
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


def test_a_named_path_on_any_route_into_the_same_join_is_found() -> None:
    """Months is reached through Dates, and Dates through A or through P, two
    joins from the base either way. Only P's way in is the named path fp:
    networkx returned the route through A, so P went unseen, and grouping by
    Month alone read the dates A reaches while Month with Date read P's."""
    model = _model(
        {
            "Fact": (["Amount"], [("A", "many-to-one"), ("P", "many-to-one", "fp")]),
            "A": ([], [("Dates", "many-to-one")]),
            "P": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name"), "Month": _dim("Months", "Name")},
    )
    setup = """
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan'), (2, 'Feb')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, months_id, name);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE p AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, a_id, p_id, amount);
    """
    path = [{"source": "Fact", "target": "P", "pathName": "fp"}]
    # Through P: fact 1 is on d2 (Feb), fact 2 on d1 (Jan).
    by_month = _rows(model, setup, dimensions=["Month"], paths=path)
    assert by_month == [("Feb", 100), ("Jan", 200)]
    with_date = _rows(model, setup, dimensions=["Month", "Date"], paths=path)
    assert sorted((r[0], r[-1]) for r in with_date) == by_month


@pytest.mark.parametrize("reverse", [False, True])
def test_two_selected_roles_of_one_object_are_refused_in_either_order(
    role_model: SemanticModel, reverse: bool
) -> None:
    """Fact Date and C Date read one Dates in two roles: the query joins it
    once, so it is refused, whichever is selected first and with a C Date
    filter as without (one order showed C's date in both columns)."""
    dimensions = ["Fact Date", "C Date"][::-1] if reverse else ["Fact Date", "C Date"]
    for where in ([], [_is("C Date", "x")]):
        query = QueryObject.model_validate(
            {"select": {"dimensions": dimensions, "measures": ["Revenue"]}, "where": where}
        )
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(query, role_model, "duckdb")
        assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


# --- Review round 8.


def _account_bridged_model(extra_dimensions: dict[str, Any] | None = None) -> SemanticModel:
    """As ``_bridged_model``, with an Account between Fact and the bridge."""
    return _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("Account", "many-to-one")]),
            "Account": ([], [("Bridge", "many-to-many")]),
            "Bridge": ([], [("Dates", "many-to-one", "bridged")]),
            "Purchases": (["Cost"], [("Dates", "many-to-one")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name"), **(extra_dimensions or {})},
        {"Spend": ("Purchases", "Cost")},
    )


BRIDGED = [{"source": "Bridge", "target": "Dates", "pathName": "bridged"}]


@pytest.mark.parametrize("measures", [["Revenue"], ["Revenue", "Spend"]])
def test_a_bridge_behind_another_join_is_refused_too(measures: list[str]) -> None:
    """Fact -> Account -> Bridge: the bridge repeats each Account row and so
    each sale joined to it, though the step starts from Account (600 for 300)."""
    query = QueryObject.model_validate(
        {"select": {"measures": measures}, "where": [_is("Date", "d1")], "usePathNames": BRIDGED}
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, _account_bridged_model(), "duckdb")


def test_a_role_a_leg_pads_does_not_make_a_bridge_a_junction() -> None:
    """Purchase Month (via Purchases) is behind the bridge's Dates, but in the
    Purchases leg only: the Fact leg pads it, so it is no month in that leg's
    GROUP BY to tell the bridge's copies apart."""
    model = _account_bridged_model({"Purchase Month": _dim("Months", "Name", via="Purchases")})
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Purchase Month"], "measures": ["Revenue", "Spend"]},
            "where": [_is("Date", "d1")],
            "usePathNames": BRIDGED,
        }
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, model, "duckdb")


def _store_roles_model() -> SemanticModel:
    """Sales and Returns join Store; Sales and Store join Dates."""
    return _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("Store", "many-to-one")]),
            "Returns": (["Refund"], [("Store", "many-to-one")]),
            "Store": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {
            "Sale Date": _dim("Dates", "Name", via="Fact"),
            "Store Date": _dim("Dates", "Name", via="Store"),
        },
        {"Refunds": ("Returns", "Refund")},
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_each_leg_reads_its_own_facts_role_whatever_the_order(reverse: bool) -> None:
    """The Fact leg reaches Dates as the sale's and as the store's date; it
    shows its own fact's role (Sale Date) and pads the store's, and the
    Returns leg shows Store Date. The last role selected was the route of
    every leg, so the order of the selection changed Revenue (100 or 200)."""
    dimensions = ["Sale Date", "Store Date"][::-1] if reverse else ["Sale Date", "Store Date"]
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": dimensions, "measures": ["Revenue", "Refunds"]},
            "where": [_is("Sale Date", "d1")],
        }
    )
    compiled = CompilationPipeline().compile(query, _store_roles_model(), "duckdb")
    con = duckdb.connect()
    con.execute(
        """
        CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
        CREATE TABLE store AS SELECT * FROM (VALUES (1, 2)) t(id, dates_id);
        CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 1, 200))
          t(id, dates_id, store_id, amount);
        CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 10)) t(id, store_id, refund);
        """
    )
    cursor = con.execute(compiled.sql)
    names = [d[0] for d in cursor.description]
    rows = sorted(
        (
            (r["Sale Date"], r["Store Date"], r["Revenue"], r["Refunds"])
            for r in (dict(zip(names, row, strict=True)) for row in cursor.fetchall())
        ),
        key=str,
    )
    assert rows == [("d1", None, 100, None), (None, "d2", None, 10)]
    assert "FILTER_NOT_APPLIED" in {w.code for w in compiled.warnings}


def test_a_named_route_among_many_alternatives_is_found() -> None:
    """Dates is four joins from the base through each of 70 objects A00..A69
    (each joined to Hub one-to-one) and through P, which the query reaches
    by the named path hp. Listing the routes stopped at 64, so P went unseen
    and Month alone read another date than Month with Date."""
    # The alternatives are declared first, so P's route is listed after them.
    objects: dict[str, tuple[list[str], list[Join]]] = {
        f"A{i:02d}": ([], [("Hub", "one-to-one"), ("Dates", "many-to-one")]) for i in range(70)
    }
    objects.update(
        {
            "Fact": (["Amount"], [("Hub", "many-to-one")]),
            "Hub": ([], [("P", "many-to-one", "hp")]),
            "P": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
        }
    )
    model = _model(objects, {"Date": _dim("Dates", "Name"), "Month": _dim("Months", "Name")})
    setup = """
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'Jan'), (2, 'Feb')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, months_id, name);
    CREATE TABLE p AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE hub AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, p_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, hub_id, amount);
    """
    path = [{"source": "Hub", "target": "P", "pathName": "hp"}]
    # Through P: fact 1 is on d2 (Feb), fact 2 on d1 (Jan).
    by_month = _rows(model, setup, dimensions=["Month"], paths=path)
    assert by_month == [("Feb", 100), ("Jan", 200)]
    with_date = _rows(model, setup, dimensions=["Month", "Date"], paths=path)
    assert sorted((r[0], r[-1]) for r in with_date) == by_month


# --- Review round 9.


def test_a_one_to_one_siblings_measure_is_repeated_by_the_bridge_too() -> None:
    """Fact joins Profile one-to-one (one profile row per sale, holding its
    credits) and Bridge many-to-many: a Date filter read through the bridge
    repeats each sale and its profile row with it (600 for 300)."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [
                    ("Dates", "many-to-one"),
                    ("Profile", "one-to-one"),
                    ("Bridge", "many-to-many"),
                ],
            ),
            "Profile": (["Credits"], []),
            "Bridge": ([], [("Dates", "many-to-one", "bridged")]),
            "Dates": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name")},
        {"Credits": ("Profile", "Credits")},
    )
    query = QueryObject.model_validate(
        {"select": {"measures": ["Credits"]}, "where": [_is("Date", "d1")], "usePathNames": BRIDGED}
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, model, "duckdb")


@pytest.mark.parametrize("reverse", [False, True])
def test_a_role_filter_on_a_table_a_leg_reads_in_another_role_is_refused(reverse: bool) -> None:
    """The Fact leg reads Dates as the sale's date (its own role, selected):
    a Store Date filter there compared the sale's date (Revenue 200 for 300)."""
    dimensions = ["Sale Date", "Store Date"][::-1] if reverse else ["Sale Date", "Store Date"]
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": dimensions, "measures": ["Revenue", "Refunds"]},
            "where": [_is("Store Date", "d2")],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, _store_roles_model(), "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


def test_a_leg_reaching_two_roles_neither_its_own_is_refused() -> None:
    """Fact reaches Dates as X's and as Y's date, and neither is its own; the
    other facts each reach one. Padding both in the Fact leg hid the question."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [("Dates", "many-to-one"), ("X", "many-to-one"), ("Y", "many-to-one")],
            ),
            "Returns": (["Refund"], [("X", "many-to-one")]),
            "Purchases": (["Cost"], [("Y", "many-to-one")]),
            "X": ([], [("Dates", "many-to-one")]),
            "Y": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {"X Date": _dim("Dates", "Name", via="X"), "Y Date": _dim("Dates", "Name", via="Y")},
        {"Refunds": ("Returns", "Refund"), "Spend": ("Purchases", "Cost")},
    )
    query = QueryObject.model_validate(
        {
            "select": {
                "dimensions": ["X Date", "Y Date"],
                "measures": ["Revenue", "Refunds", "Spend"],
            }
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


def test_two_named_paths_are_a_tie_even_from_the_plans_own_start() -> None:
    """Sales names its shipping path to Dates and C its own; a plan from
    Sales reaches both. The fact's own preference is for selected roles,
    not for paths the query named: refused, as before round 8."""
    raw = {
        "version": "1.0",
        "dataObjects": {
            "Sales": {
                "code": "sales",
                "columns": {
                    "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                    "Amount": {"code": "amount", "abstractType": "int"},
                    "OrderDateID": {"code": "order_date_id", "abstractType": "int"},
                    "ShipDateID": {"code": "ship_date_id", "abstractType": "int"},
                    "CID": {"code": "c_id", "abstractType": "int"},
                },
                "joins": [
                    {
                        "joinType": "many-to-one",
                        "joinTo": "Dates",
                        "columnsFrom": ["OrderDateID"],
                        "columnsTo": ["ID"],
                    },
                    {
                        "joinType": "many-to-one",
                        "joinTo": "Dates",
                        "columnsFrom": ["ShipDateID"],
                        "columnsTo": ["ID"],
                        "secondary": True,
                        "pathName": "shipped",
                    },
                    {
                        "joinType": "many-to-one",
                        "joinTo": "C",
                        "columnsFrom": ["CID"],
                        "columnsTo": ["ID"],
                    },
                ],
            },
            "C": {
                "code": "c",
                "columns": {
                    "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                    "DatesID": {"code": "dates_id", "abstractType": "int"},
                },
                "joins": [
                    {
                        "joinType": "many-to-one",
                        "joinTo": "Dates",
                        "columnsFrom": ["DatesID"],
                        "columnsTo": ["ID"],
                        "secondary": True,
                        "pathName": "c_dates",
                    }
                ],
            },
            "Dates": {
                "code": "dates",
                "columns": {
                    "ID": {"code": "id", "abstractType": "int", "primaryKey": True},
                    "Name": {"code": "name", "abstractType": "string"},
                },
            },
        },
        "dimensions": {"Date": _dim("Dates", "Name")},
        "measures": {
            "Revenue": {
                "columns": [{"dataObject": "Sales", "column": "Amount"}],
                "aggregation": "sum",
                "resultType": "int",
            }
        },
    }
    model, result = ReferenceResolver().resolve(raw)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Date"], "measures": ["Revenue"]},
            "usePathNames": [
                {"source": "Sales", "target": "Dates", "pathName": "shipped"},
                {"source": "C", "target": "Dates", "pathName": "c_dates"},
            ],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


# --- Review round 10.


@pytest.mark.parametrize("measure", ["Revenue", "Credits"])
def test_an_object_joined_past_the_bridge_is_no_junction_for_it(measure: str) -> None:
    """Grouped by Channel, which the bridge reaches too but the query joins
    from the fact directly: the channel does not tell the bridge's copies of
    a sale apart, nor those of its one-to-one profile row."""
    model = _model(
        {
            "Fact": (
                ["Amount"],
                [
                    ("Channel", "many-to-one"),
                    ("Profile", "one-to-one"),
                    ("Bridge", "many-to-many"),
                ],
            ),
            "Profile": (["Credits"], []),
            "Bridge": ([], [("Channel", "many-to-one"), ("Dates", "many-to-one", "bridged")]),
            "Channel": (["Name"], []),
            "Dates": (["Name"], []),
        },
        {"Channel": _dim("Channel", "Name"), "Date": _dim("Dates", "Name")},
        {"Credits": ("Profile", "Credits")},
    )
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Channel"], "measures": [measure]},
            "where": [_is("Date", "d1")],
            "usePathNames": BRIDGED,
        }
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, model, "duckdb")


@pytest.mark.parametrize("enforce", ["relevant", "always"])
def test_a_role_filter_like_a_static_one_keeps_its_role(enforce: str) -> None:
    """A Store Date filter written the same as the model's static filter on
    Dates: dropped as a duplicate, it lost its role, and the Fact leg tested
    the sale's date. Kept, it is refused as any role filter there."""
    base = _store_roles_model()
    model = base.model_copy(
        update={
            "filters": _model(
                {"Fact": (["Amount"], [("Dates", "many-to-one")]), "Dates": (["Name"], [])},
                {},
                filters=[
                    {
                        "dataObject": "Dates",
                        "column": "Name",
                        "operator": "equals",
                        "value": "d1",
                        "enforce": enforce,
                    }
                ],
            ).filters
        }
    )
    query = QueryObject.model_validate(
        {
            "select": {
                "dimensions": ["Sale Date", "Store Date"],
                "measures": ["Revenue", "Refunds"],
            },
            "where": [_is("Store Date", "d1")],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


CONFORMED_MODEL = """
version: 1.0
dataObjects:
  Customers:
    code: customers
    columns:
      Customer ID: {code: id, abstractType: int, primaryKey: true}
  Dates:
    code: dates
    columns:
      Date ID: {code: id, abstractType: int, primaryKey: true}
      Date Name: {code: name, abstractType: string}
  C:
    code: c
    columns:
      C ID: {code: id, abstractType: int, primaryKey: true}
      C Date ID: {code: dates_id, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [C Date ID]
        columnsTo: [Date ID]
        secondary: true
        pathName: c_dates
  Orders:
    code: orders
    columns:
      Order ID: {code: id, abstractType: int, primaryKey: true}
      Order Customer ID: {code: customer_id, abstractType: int}
      Order Amount: {code: amount, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Order Customer ID]
        columnsTo: [Customer ID]
  Returns:
    code: returns
    columns:
      Return ID: {code: id, abstractType: int, primaryKey: true}
      Return Customer ID: {code: customer_id, abstractType: int}
      Return Date ID: {code: dates_id, abstractType: int}
      Return C ID: {code: c_id, abstractType: int}
      Return Amount: {code: amount, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Customers
        columnsFrom: [Return Customer ID]
        columnsTo: [Customer ID]
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [Return Date ID]
        columnsTo: [Date ID]
      - joinType: many-to-one
        joinTo: C
        columnsFrom: [Return C ID]
        columnsTo: [C ID]
dimensions:
  Date: {dataObject: Dates, column: Date Name, resultType: string}
  C Date: {dataObject: Dates, column: Date Name, resultType: string, via: C}
measures:
  Refunds:
    columns: [{dataObject: Returns, column: Return Amount}]
    aggregation: sum
    resultType: int
  Order Refunds:
    aggregation: sum
    anchor: Orders
    expression: '{[Orders].[Order Amount]} + {[Returns].[Return Amount]}'
    resultType: int
"""


@pytest.mark.parametrize("route", ["via", "path"])
def test_a_conformed_subquery_reads_a_filter_by_the_querys_route(route: str) -> None:
    """Refunds where the date through C is d1: 200, for the plain measure and
    for the one anchored at Orders (each customer has one order, of amount 0).
    Conformed, the returns were read by their own date instead (100)."""
    # A via needs an ordinary join from C to Dates, a named path a secondary
    # one, which no dimension may name with ``via``.
    secondary = "        secondary: true\n        pathName: c_dates\n"
    role = "  C Date: {dataObject: Dates, column: Date Name, resultType: string, via: C}\n"
    text = CONFORMED_MODEL.replace(secondary if route == "via" else role, "")
    assert text != CONFORMED_MODEL
    raw, source_map = TrackedLoader().load_string(text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 0), (2, 2, 0)) t(id, customer_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, customer_id, dates_id, c_id, amount);
    """
    query: dict[str, Any] = (
        {"where": [_is("C Date", "d1")]}
        if route == "via"
        else {
            "where": [_is("Date", "d1")],
            "usePathNames": [{"source": "C", "target": "Dates", "pathName": "c_dates"}],
        }
    )
    for measure in ("Refunds", "Order Refunds"):
        compiled = CompilationPipeline().compile(
            QueryObject.model_validate({"select": {"measures": [measure]}, **query}),
            model,
            "duckdb",
        )
        con = duckdb.connect()
        con.execute(setup)
        assert con.execute(compiled.sql).fetchall() == [(200,)], measure
        # A change to C changes the result: the cache depends on its table.
        assert "c" in compiled.physical_tables, measure


@pytest.mark.parametrize("a", ["A", "Z"])
def test_two_named_routes_into_one_join_are_a_tie_whatever_the_names(a: str) -> None:
    """Both named paths lead into Dates, and Months is read through Dates:
    the month differs by the route into Dates, though its last join is the
    same. Refused, as it is when Date is selected too."""
    model = _model(
        {
            "Fact": (["Amount"], [(a, "many-to-one", "fa"), ("P", "many-to-one", "fp")]),
            a: ([], [("Dates", "many-to-one")]),
            "P": ([], [("Dates", "many-to-one")]),
            "Dates": (["Name"], [("Months", "many-to-one")]),
            "Months": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name"), "Month": _dim("Months", "Name")},
    )
    paths = [
        {"source": "Fact", "target": a, "pathName": "fa"},
        {"source": "Fact", "target": "P", "pathName": "fp"},
    ]
    for dimensions in (["Month"], ["Month", "Date"]):
        query = QueryObject.model_validate(
            {"select": {"dimensions": dimensions, "measures": ["Revenue"]}, "usePathNames": paths}
        )
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(query, model, "duckdb")
        assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}, dimensions


def test_a_static_filter_takes_the_route_the_query_names() -> None:
    """The model keeps dates d1 only. Read through C, as the query names,
    fact 2 is on d1 (200); by the direct join fact 1 was (100). Written in
    the query as well, it is the same filter by the same route."""
    model = _model(
        {
            "Fact": (["Amount"], [("Dates", "many-to-one"), ("C", "many-to-one")]),
            "C": ([], [("Dates", "many-to-one", "c_dates")]),
            "Dates": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name")},
        filters=[{"dataObject": "Dates", "column": "Name", "operator": "equals", "value": "d1"}],
    )
    setup = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, dates_id, c_id, amount);
    """
    path = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    assert _rows(model, setup, paths=path) == [(200,)]
    assert _rows(model, setup, where=[_is("Date", "d1")], paths=path) == [(200,)]


@pytest.mark.parametrize("measure", ["Revenue", "Best Day"])
@pytest.mark.parametrize("route", ["path", "via"])
def test_a_metrics_first_stage_takes_the_named_route_across_sources(
    route: str, measure: str
) -> None:
    """Dates read through C, which another source holds, by a named path or
    by the dimension's own via. Best Day's first stage groups by that date:
    planned by the fact's own join to Dates, it was sent whole to the shop,
    joining a C the shop does not have."""
    text = """
version: 1.0
settings: {defaultDataSource: shop}
dataObjects:
  Dates:
    code: dates
    columns:
      Date ID: {code: id, abstractType: int, primaryKey: true}
      Date Name: {code: name, abstractType: string}
  C:
    code: c
    dataSource: crm
    columns:
      C ID: {code: id, abstractType: int, primaryKey: true}
      C Date ID: {code: dates_id, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [C Date ID]
        columnsTo: [Date ID]
        secondary: true
        pathName: c_dates
  Fact:
    code: fact
    columns:
      Fact ID: {code: id, abstractType: int, primaryKey: true}
      Fact Date ID: {code: dates_id, abstractType: int}
      Fact C ID: {code: c_id, abstractType: int}
      Amount: {code: amount, abstractType: int}
    joins:
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [Fact Date ID]
        columnsTo: [Date ID]
      - joinType: many-to-one
        joinTo: C
        columnsFrom: [Fact C ID]
        columnsTo: [C ID]
dimensions:
  Date: {dataObject: Dates, column: Date Name, resultType: string}
measures:
  Revenue:
    columns: [{dataObject: Fact, column: Amount}]
    aggregation: sum
    resultType: int
metrics:
  Best Day: {type: reaggregate, measure: Revenue, per: [Date], aggregation: max}
"""
    if route == "via":
        text = text.replace("        secondary: true\n        pathName: c_dates\n", "")
        text = text.replace(
            "Date Name, resultType: string}", "Date Name, resultType: string, via: C}"
        )
    raw, source_map = TrackedLoader().load_string(text)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    select = {"dimensions": ["Date"] if measure == "Revenue" else [], "measures": [measure]}
    paths = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    query = {"select": select, "usePathNames": paths if route == "path" else []}
    shop = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 1, 200), (3, 2, 2, 50))
      t(id, dates_id, c_id, amount);
    """
    crm = "CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id)"
    # By the facts' own dates: 100 and 250.
    expected = [("d1", 300), ("d2", 50)] if measure == "Revenue" else [(300,)]
    assert _combined(model, query, {"shop": shop, "crm": crm}) == expected


# --- Review round 11.


def _yaml_model(raw: dict[str, Any]) -> SemanticModel:
    model, result = ReferenceResolver().resolve(raw)
    assert result.valid, result.errors
    assert SemanticValidator().validate(model) == []
    return model


def _join(source: str, target: str, kind: str = "many-to-one", path: str = "") -> dict[str, Any]:
    join: dict[str, Any] = {
        "joinType": kind,
        "joinTo": target,
        "columnsFrom": [f"{source} {target} ID"],
        "columnsTo": [f"{target} ID"],
    }
    return {**join, "secondary": True, "pathName": path} if path else join


def _objects(
    joins: dict[str, list[dict[str, Any]]], sources: dict[str, str] | None = None
) -> dict[str, Any]:
    """A data object per entry of *joins*, with an ID, a name and an amount."""
    objects: dict[str, Any] = {}
    for name, declared in joins.items():
        columns: dict[str, Any] = {
            f"{name} ID": {"code": "id", "abstractType": "int", "primaryKey": True},
            f"{name} Name": {"code": "name", "abstractType": "string"},
            f"{name} Amount": {"code": "amount", "abstractType": "int"},
        }
        for join in declared:
            target = join["joinTo"]
            columns[f"{name} {target} ID"] = {
                "code": f"{target.lower()}_id",
                "abstractType": "int",
            }
        objects[name] = {"code": name.lower(), "columns": columns, "joins": declared}
        if sources and name in sources:
            objects[name]["dataSource"] = sources[name]
    return objects


def _anchored_model(
    *,
    returns: list[dict[str, Any]],
    orders: tuple[dict[str, Any], ...] = (),
    others: dict[str, list[dict[str, Any]]],
    dimensions: dict[str, dict[str, Any]],
    sources: dict[str, str] | None = None,
    filters: tuple[dict[str, Any], ...] = (),
    measures: dict[str, dict[str, Any]] | None = None,
    metrics: dict[str, dict[str, Any]] | None = None,
    columns: dict[str, dict[str, Any]] | None = None,
) -> SemanticModel:
    """Orders and Returns share Customers. ``Refunds`` sums the returns,
    ``Order Refunds`` the same per order, the returns conformed; *measures*
    and *metrics* add more, *columns* columns no join declares."""
    joins = {
        "Customers": [],
        "Orders": [_join("Orders", "Customers"), *orders],
        "Returns": [_join("Returns", "Customers"), *returns],
        **others,
    }
    objects = _objects(joins, sources)
    for name, extra in (columns or {}).items():
        objects[name]["columns"].update(extra)
    return _yaml_model(
        {
            "version": "1.0",
            **({"settings": {"defaultDataSource": "shop"}} if sources else {}),
            "dataObjects": objects,
            "filters": list(filters),
            "dimensions": {
                label: {"resultType": "string", "column": f"{dim['dataObject']} Name", **dim}
                for label, dim in dimensions.items()
            },
            "measures": {
                **{
                    name: {
                        "columns": [{"dataObject": obj, "column": f"{obj} Amount"}],
                        "aggregation": "sum",
                        "resultType": "int",
                    }
                    for name, obj in (("Refunds", "Returns"), ("Ordered", "Orders"))
                },
                "Order Refunds": {
                    "aggregation": "sum",
                    "anchor": "Orders",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                },
                **(measures or {}),
            },
            **({"metrics": metrics} if metrics else {}),
        }
    )


@pytest.mark.parametrize("measure", ["Refunds", "Order Refunds"])
def test_a_conformed_subquery_refuses_a_bridge_as_a_plan_with_one_fact_does(measure: str) -> None:
    """The named path leads through a many-to-many bridge, which repeats each
    return: conformed, the returns were summed twice (600 for 300)."""
    model = _anchored_model(
        returns=[_join("Returns", "Dates"), _join("Returns", "Bridge", "many-to-many")],
        others={"Dates": [], "Bridge": [_join("Bridge", "Dates", path="bridged")]},
        dimensions={"Date": {"dataObject": "Dates"}},
    )
    query = QueryObject.model_validate(
        {
            "select": {"measures": [measure]},
            "where": [_is("Date", "d1")],
            "usePathNames": BRIDGED,
        }
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, model, "duckdb")


@pytest.mark.parametrize("dimension", ["Extra", "Channel"])
@pytest.mark.parametrize("backwards", [False, True])
def test_only_what_the_bridge_names_is_a_junctions_other_side(
    backwards: bool, dimension: str
) -> None:
    """Extra holds one row per bridge row and names its channel: it is as the
    bridge's own columns are, which group no sale. The bridge names a shop,
    and through it a country."""
    one_to_one: list[Join] = [("Extra", "one-to-one")]
    model = _model(
        {
            "Fact": (["Amount"], [("Bridge", "many-to-many")]),
            "Bridge": ([], [("Shop", "many-to-one"), *([] if backwards else one_to_one)]),
            "Extra": (
                ["Name"],
                [("Channel", "many-to-one"), *([("Bridge", "one-to-one")] if backwards else [])],
            ),
            "Shop": (["Name"], [("Country", "many-to-one")]),
            "Channel": (["Name"], []),
            "Country": (["Name"], []),
        },
        {name: _dim(name, "Name") for name in ("Extra", "Channel", "Country", "Shop")},
    )
    for named in ("Shop", "Country"):
        by_named = QueryObject.model_validate(
            {"select": {"dimensions": [named], "measures": ["Revenue"]}}
        )
        assert CompilationPipeline().compile(by_named, model, "duckdb").warnings
    query = QueryObject.model_validate(
        {"select": {"dimensions": [dimension], "measures": ["Revenue"]}}
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(query, model, "duckdb")


@pytest.mark.parametrize("route", ["via", "path"])
def test_a_conformed_subquery_over_another_source_is_seen(route: str) -> None:
    """The returns' filter is read through C, which another source holds: the
    query reads two sources, though only the conformed subquery joins C."""
    c_dates = _join("C", "Dates", path="" if route == "via" else "c_dates")
    model = _anchored_model(
        returns=[_join("Returns", "Dates"), _join("Returns", "C")],
        others={"Dates": [], "C": [c_dates]},
        dimensions={
            "Date": {"dataObject": "Dates"},
            **({"C Date": {"dataObject": "Dates", "via": "C"}} if route == "via" else {}),
        },
        sources={"C": "crm"},
    )
    query = (
        {"where": [_is("C Date", "d1")]}
        if route == "via"
        else {
            "where": [_is("Date", "d1")],
            "usePathNames": [{"source": "C", "target": "Dates", "pathName": "c_dates"}],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(
            QueryObject.model_validate({"select": {"measures": ["Order Refunds"]}, **query}),
            model,
            "duckdb",
        )
    assert all(e.code.startswith("FEDERATION_") for e in raised.value.errors), raised.value.errors


ORDER_DATE_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0), (2, 2, 1, 0))
  t(id, customers_id, dates_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
  t(id, customers_id, c_id, amount);
"""


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("with_orders", [False, True])
@pytest.mark.parametrize("field", ["C Date", "Date", "Dates.Dates Name"])
def test_a_role_only_the_conformed_fact_reaches_filters_that_fact(
    field: str, with_orders: bool, grouped: bool
) -> None:
    """Orders reach Dates themselves, but the query names the returns' date,
    through C, by the dimension's via or by a path: 200 is on d1. Kept outside
    the subquery the filter tested the orders' date, d1 for both (300). One
    on the orders stays on them."""
    model = _anchored_model(
        orders=(_join("Orders", "Dates"),),
        returns=[_join("Returns", "C")],
        others={
            "Dates": [],
            "C": [_join("C", "Dates", path="" if field == "C Date" else "c_dates")],
        },
        dimensions={
            "Order Date": {"dataObject": "Dates", "via": "Orders"},
            **(
                {"C Date": {"dataObject": "Dates", "via": "C"}}
                if field == "C Date"
                else {"Date": {"dataObject": "Dates"}}
            ),
        },
    )
    paths = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    asked: dict[str, Any] = {"paths": None if field == "C Date" else paths}
    filters = [_is(field, "d1")]
    plain = _rows(model, ORDER_DATE_SETUP, where=filters, measures=["Refunds"], **asked)
    assert plain == [(200,)]
    if with_orders:
        filters.append(_is("Orders.Orders Amount", 0))
    where = [{"logic": "and", "filters": filters}] if grouped else filters
    rows = _rows(model, ORDER_DATE_SETUP, where=where, measures=["Order Refunds"], **asked)
    assert rows == [(200,)]


def _combined(
    model: SemanticModel, query: dict[str, Any], sources: dict[str, str], *, sort: bool = True
) -> list[Any]:
    """The rows of a federated *query*, each source a database set up by its SQL;
    sorted, unless *sort* is false."""
    compiled = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    assert compiled.federation is not None, compiled.sql
    databases = {name: duckdb.connect() for name in sources}
    for name, setup in sources.items():
        databases[name].execute(setup)
    combine = duckdb.connect()
    for leg in compiled.federation.legs:
        assert leg.data_source is not None
        combine.register(leg.name, databases[leg.data_source].sql(leg.sql).to_arrow_table())
    rows = combine.execute(compiled.sql).fetchall()
    return sorted(rows, key=str) if sort else rows


def test_a_source_only_a_union_leg_passes_through_is_seen() -> None:
    """Orders join Dates themselves, the returns through C, which another
    source holds: only the returns' leg joins it, and the query was sent whole
    to the shop, which has no C."""
    model = _anchored_model(
        orders=(_join("Orders", "Dates"),),
        returns=[_join("Returns", "C")],
        others={"Dates": [], "C": [_join("C", "Dates")]},
        dimensions={"Date": {"dataObject": "Dates"}},
        sources={"C": "crm"},
    )
    query = {"select": {"measures": ["Ordered", "Refunds"]}, "where": [_is("Date", "d1")]}
    shop = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 2, 2, 20))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, customers_id, c_id, amount);
    """
    crm = "CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id)"
    assert _combined(model, query, {"shop": shop, "crm": crm}) == [(10, 200)]


def _return_date_model(sources: dict[str, str] | None = None) -> SemanticModel:
    """Orders reach their date through A, and the returns, one per row of A,
    have a date of their own."""
    return _anchored_model(
        orders=(_join("Orders", "A"),),
        returns=[_join("Returns", "A", "one-to-one"), _join("Returns", "Dates")],
        others={"A": [_join("A", "Dates")], "Dates": []},
        dimensions={
            "Date": {"dataObject": "Dates"},
            "Return Date": {"dataObject": "Dates", "via": "Returns"},
        },
        sources=sources,
    )


RETURN_DATE_QUERY = {
    "select": {"dimensions": ["Date"], "measures": ["Order Refunds"]},
    "where": [_is("Return Date", "d1")],
}


def test_a_conformed_facts_role_does_not_move_what_the_query_selects() -> None:
    """Refunds of returns dated d1, by the order's date: 200 on d2. The role
    is how the subquery reads Dates, not how the orders do."""
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0), (2, 2, 2, 0))
      t(id, customers_id, a_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 2, 100), (2, 2, 2, 1, 200))
      t(id, customers_id, a_id, dates_id, amount);
    """
    sql = (
        CompilationPipeline()
        .compile(QueryObject.model_validate(RETURN_DATE_QUERY), _return_date_model(), "duckdb")
        .sql
    )
    con = duckdb.connect()
    con.execute(setup)
    assert sorted(con.execute(sql).fetchall()) == [("d1", 0), ("d2", 200)]


def test_an_anchored_measure_over_two_sources_is_refused() -> None:
    """The combine step reads the legs' rows, where one database totals the
    returns per customer first: their amounts were added up row by row."""
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(
            QueryObject.model_validate(RETURN_DATE_QUERY),
            _return_date_model({"A": "crm"}),
            "duckdb",
        )
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize("federated", [False, True])
def test_a_first_stage_joining_another_source_is_not_sent_to_one(federated: bool) -> None:
    """The query reads D1 through D3. Best's first stage groups by D0 too, and
    reads D1 from there, through D4 of another source: one database was sent
    a statement joining a table it does not have."""
    joins = {
        "Fact": [_join("Fact", "D0", "one-to-one"), _join("Fact", "D3", path="fact_d3")],
        "Other": [_join("Other", "D1"), _join("Other", "D3", "one-to-one")],
        "D0": [_join("D0", "D4", "one-to-one")],
        "D1": [_join("D1", "D4", "one-to-one")],
        "D3": [],
        "D4": [],
    }
    model = _yaml_model(
        {
            "version": "1.0",
            **({"settings": {"defaultDataSource": "shop"}} if federated else {}),
            "dataObjects": _objects(joins, {"D4": "crm"} if federated else None),
            "dimensions": {
                f"{name} Name": {
                    "dataObject": name,
                    "column": f"{name} Name",
                    "resultType": "string",
                }
                for name in ("D0", "D1")
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                "Best": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": ["D0 Name"],
                    "aggregation": "max",
                }
            },
        }
    )
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["D1 Name"], "measures": ["Best"]},
            "usePathNames": [{"source": "Fact", "target": "D3", "pathName": "fact_d3"}],
        }
    )
    if not federated:
        assert '"d4"' in CompilationPipeline().compile(query, model, "duckdb").sql
        return
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize("enforce", ["relevant", "always"])
@pytest.mark.parametrize("flag_first", [False, True])
def test_static_filters_join_the_same_way_in_either_order(flag_first: bool, enforce: str) -> None:
    """The model filters a flag of C and a date, which C reaches nearest once
    it is joined. Joined one at a time, the date first was read through A."""
    filters = [
        {"dataObject": obj, "column": column, "operator": "equals", "value": value}
        for obj, column, value in (("C", "Flag", 1), ("Dates", "Name", "target"))
    ]
    model = _nearest_model(
        filters=[{**f, "enforce": enforce} for f in (filters if flag_first else filters[::-1])]
    )
    assert _rows(model, NEAREST_SETUP.format(c="c")) == [(100,)]


def test_static_filters_do_not_move_what_the_query_selects() -> None:
    """The query names Dates alone, read through A. A flag the model filters
    on C joins C, and leaves the date's route to the query."""
    flag = {"dataObject": "C", "column": "Flag", "operator": "equals", "value": 1}
    setup = NEAREST_SETUP.format(c="c")
    selected = _rows(_nearest_model(), setup, dimensions=["Date Name"])
    assert selected == [("other", 100), ("target", 200)]
    assert _rows(_nearest_model(filters=[flag]), setup, dimensions=["Date Name"]) == selected


@pytest.mark.parametrize("raw", [False, True])
def test_a_static_filter_moves_no_route_in_a_union_leg_either(raw: bool) -> None:
    """Returns read the region through their store, 100 of them in 'r1'. The
    model filters a flag of Deal, from which the sale beside it, and the
    sale's region, are nearer."""
    joins = {
        "Sales": [_join("Sales", "Deal", "one-to-one", "deal"), _join("Sales", "Region")],
        "Returns": [_join("Returns", "Deal"), _join("Returns", "Store")],
        "Store": [_join("Store", "Region")],
        "Deal": [],
        "Region": [],
    }
    flag = {"dataObject": "Deal", "column": "Deal Name", "operator": "equals", "value": "yes"}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": _objects(joins),
            "dimensions": {
                "Region": {
                    "dataObject": "Region",
                    "column": "Region Name",
                    "resultType": "string",
                }
            },
            "measures": {
                name: {
                    "columns": [{"dataObject": name, "column": f"{name} Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
                for name in ("Sales", "Returns")
            },
            "filters": [flag],
        }
    )
    fields = ["Sales.Sales Amount", "Returns.Returns Amount"]
    query = QueryObject.model_validate(
        {
            "select": {"fields": fields} if raw else {"measures": ["Sales", "Returns"]},
            "where": [_is("Region", "r1")],
            "usePathNames": [{"source": "Sales", "target": "Deal", "pathName": "deal"}],
        }
    )
    con = duckdb.connect()
    con.execute("""
    CREATE TABLE region AS SELECT * FROM (VALUES (1, 'r1'), (2, 'r2')) t(id, name);
    CREATE TABLE store AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, region_id);
    CREATE TABLE deal AS SELECT * FROM (VALUES (1, 'yes'), (2, 'yes')) t(id, name);
    CREATE TABLE sales AS SELECT * FROM (VALUES (1, 1, 2, 10), (2, 2, 1, 20))
      t(id, deal_id, region_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
      t(id, deal_id, store_id, amount);
    """)
    rows = con.execute(CompilationPipeline().compile(query, model, "duckdb").sql).fetchall()
    assert sorted(rows, key=str) == ([(20, None), (None, 100)] if raw else [(20, 100)])


@pytest.mark.parametrize("flag_first", [False, True])
def test_filters_inside_exists_join_the_same_way_in_either_order(flag_first: bool) -> None:
    """The heads with a fact of C's flag on the target date: head 1."""
    model = _model(
        {
            "Head": (["Total"], []),
            "Fact": (
                ["Amount"],
                [("Head", "many-to-one"), ("A", "many-to-one"), ("B", "many-to-one")],
            ),
            "A": (["Flag"], [("Dates", "many-to-one")]),
            "B": ([], []),
            "C": (["Flag"], [("B", "one-to-one"), ("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {"Head": _dim("Head", "Total")},
        {"Total": ("Head", "Total")},
    )
    setup = """
    CREATE TABLE head AS SELECT * FROM (VALUES (1, 10), (2, 20)) t(id, total);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'target'), (2, 'other')) t(id, name);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 2, 1), (2, 1, 1)) t(id, dates_id, flag);
    CREATE TABLE b AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE c AS SELECT * FROM (VALUES (11, 1, 1, 1), (12, 2, 2, 1))
      t(id, b_id, dates_id, flag);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, head_id, a_id, b_id, amount);
    """
    filters = [_is("C.Flag", 1), _is("Dates.Name", "target")]
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Fact", "filter": filters if flag_first else filters[::-1]},
    }
    assert _rows(model, setup, where=[exists], measures=["Total"]) == [(10,)]


# --- Review round 12.


@pytest.mark.parametrize("flags", [(), ("before",), ("after",)])
def test_a_filters_via_inside_exists_is_its_route(flags: tuple[str, ...]) -> None:
    """Heads with a fact whose date through A is the target: head 2, by its
    own route. A flag of C that every row has joined C, the date then read
    from there."""
    model = _model(
        {
            "Head": (["Total"], []),
            "Fact": (
                ["Amount"],
                [("Head", "many-to-one"), ("A", "many-to-one"), ("B", "many-to-one")],
            ),
            "A": (["Flag"], [("Dates", "many-to-one")]),
            "B": ([], []),
            "C": (["Flag"], [("B", "one-to-one"), ("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
        },
        {"Head": _dim("Head", "Total"), "A Date": _dim("Dates", "Name", "A")},
        {"Total": ("Head", "Total")},
    )
    setup = """
    CREATE TABLE head AS SELECT * FROM (VALUES (1, 10), (2, 20)) t(id, total);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'target'), (2, 'other')) t(id, name);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 2, 1), (2, 1, 1)) t(id, dates_id, flag);
    CREATE TABLE b AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE c AS SELECT * FROM (VALUES (11, 1, 1, 1), (12, 2, 2, 1))
      t(id, b_id, dates_id, flag);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, head_id, a_id, b_id, amount);
    """
    inner = [_is("A Date", "target")]
    if flags:
        inner.insert(0 if flags == ("before",) else 1, _is("C.Flag", 1))
    exists = {"field": "Head", "op": "exists", "subquery": {"dataObject": "Fact", "filter": inner}}
    assert _rows(model, setup, where=[exists], measures=["Total"]) == [(20,)]


@pytest.mark.parametrize("dialect", ["snowflake", "bigquery", "databricks"])
def test_an_unused_table_of_another_source_does_not_matter(dialect: str) -> None:
    """Remote has a database and no schema, which this dialect cannot name.
    The query does not read it."""
    objects = _objects({"Fact": [], "Remote": []}, {"Remote": "crm"})
    objects["Remote"]["database"] = "only_a_database"
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": objects,
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
        }
    )
    query = QueryObject.model_validate({"select": {"measures": ["Revenue"]}})
    assert CompilationPipeline().compile(query, model, dialect).sql


def test_a_conformed_fact_of_another_source_is_seen_without_a_filter() -> None:
    """Returns are in the CRM, in a table of the name the shop's orders have:
    both were read from the shop."""
    model = _anchored_model(
        returns=[], others={}, dimensions={}, sources={"Returns": "crm", "Customers": "shop"}
    )
    model.data_objects["Returns"].code = model.data_objects["Orders"].code
    query = QueryObject.model_validate({"select": {"measures": ["Order Refunds"]}})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize("federated", [False, True])
def test_two_first_stages_by_two_roles_of_one_date(federated: bool) -> None:
    """The best day by the facts' own date is 250, by the date through C 300.
    Across sources, both stages were grouped by one of the two: the combine
    step joins a source once, so the two are refused together."""
    model = _yaml_model(
        {
            "version": "1.0",
            **({"settings": {"defaultDataSource": "shop"}} if federated else {}),
            "dataObjects": _objects(
                {
                    "Dates": [],
                    "C": [_join("C", "Dates")],
                    "Fact": [_join("Fact", "Dates"), _join("Fact", "C")],
                },
                {"C": "crm"} if federated else None,
            ),
            "dimensions": {
                f"{via} Date": {
                    "dataObject": "Dates",
                    "column": "Dates Name",
                    "resultType": "string",
                    "via": via,
                }
                for via in ("Fact", "C")
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                f"Best {via}": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": [f"{via} Date"],
                    "aggregation": "max",
                }
                for via in ("Fact", "C")
            },
        }
    )
    shop = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 1, 200), (3, 2, 2, 50))
      t(id, dates_id, c_id, amount);
    """
    crm = "CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);"
    both = ["Best Fact", "Best C"]
    if not federated:
        assert _rows(model, shop + crm, measures=both) == [(250, 300)]
        return
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(
            QueryObject.model_validate({"select": {"measures": both}}), model, "duckdb"
        )
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_JOIN"]
    for name, best in (("Best Fact", 250), ("Best C", 300)):
        alone = {"select": {"measures": [name]}}
        if name == "Best C":
            assert _combined(model, alone, {"shop": shop, "crm": crm}) == [(best,)]
        else:
            assert _rows(model, shop, measures=[name]) == [(best,)]


def test_a_second_repeating_join_behind_a_junction_is_refused() -> None:
    """The bridge tells a sale's copies apart by shop. A tag of the shop, many
    to many, repeats them again: a sale was counted once per tag."""
    model = _model(
        {
            "Fact": (["Amount"], [("Bridge", "many-to-many")]),
            "Bridge": ([], [("Shop", "many-to-one")]),
            "Shop": (["Name"], [("Tag", "many-to-many")]),
            "Tag": (["Name"], []),
        },
        {"Shop": _dim("Shop", "Name"), "Tag": _dim("Tag", "Name")},
    )
    select = {"dimensions": ["Shop"], "measures": ["Revenue"]}
    assert CompilationPipeline().compile(
        QueryObject.model_validate({"select": select}), model, "duckdb"
    )
    with pytest.raises(FanoutError):
        CompilationPipeline().compile(
            QueryObject.model_validate({"select": select, "where": [_is("Tag", "t1")]}),
            model,
            "duckdb",
        )


def test_a_path_of_another_fact_joins_nothing() -> None:
    """The path is the sales' way to Dates. The returns reach Dates through
    Deal, and the sales only from there, backwards: 100 on d1, with the path
    or without. Entering Dates from the sales, the returns were multiplied."""
    model = _model(
        {
            "Fact": (["Amount"], [("Deal", "many-to-one")]),
            "Deal": ([], [("Dates", "one-to-one")]),
            "Sales": ([], [("Deal", "many-to-many"), ("Dates", "many-to-one", "sale_date")]),
            "Dates": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name")},
    )
    setup = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE deal AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE sales AS SELECT * FROM (VALUES (1, 1, 1), (2, 1, 1), (3, 1, 2))
      t(id, deal_id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, deal_id, amount);
    """
    path = [{"source": "Sales", "target": "Dates", "pathName": "sale_date"}]
    for paths in (None, path):
        rows = _rows(model, setup, dimensions=["Date"], paths=paths)
        assert rows == [("d1", 100), ("d2", 200)], paths


def test_a_first_stage_repeating_another_metrics_rows_is_refused() -> None:
    """Best Tag groups by the tags of a sale, many to many. Over two sources
    both metrics read the same rows, so each sale counted once per tag in
    Best Region too."""
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": _objects(
                {
                    "Fact": [_join("Fact", "Region"), _join("Fact", "Tagging", "many-to-many")],
                    "Tagging": [_join("Tagging", "Tag")],
                    "Tag": [],
                    "Region": [],
                },
                {"Region": "crm"},
            ),
            "dimensions": {
                name: {"dataObject": name, "column": f"{name} Name", "resultType": "string"}
                for name in ("Region", "Tag")
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                f"Best {name}": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": [name],
                    "aggregation": "max",
                }
                for name in ("Region", "Tag")
            },
        }
    )
    query = QueryObject.model_validate({"select": {"measures": ["Best Region", "Best Tag"]}})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_METRIC"]


@pytest.mark.parametrize("federated", [False, True])
def test_a_dimension_no_fact_reaches_is_refused_over_two_sources_too(federated: bool) -> None:
    """The date is on neither fact's side. Over two sources the query reached
    the database, which found no such column."""
    model = _anchored_model(
        orders=(_join("Orders", "Dates", path="order_date"),),
        returns=[_join("Returns", "C")],
        others={"Dates": [], "C": []},
        dimensions={"Date": {"dataObject": "Dates"}, "C": {"dataObject": "C"}},
        sources={"C": "crm", "Returns": "crm"} if federated else None,
    )
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["Date"], "measures": ["Ordered", "Refunds"]},
            "where": [_is("C", "c1")],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert {e.code for e in raised.value.errors} == {"UNREACHABLE_REQUIRED_OBJECT"}


# --- Review round 13.


@pytest.mark.parametrize("enforce", ["relevant", "always"])
@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("route", ["via", "path"])
def test_a_static_filter_restricts_the_base_rows_whatever_the_query_names(
    route: str, repeated: bool, enforce: str
) -> None:
    """The model shows dates d1 only. The query reads the returns' date through
    C: the orders, by their own date, stay restricted too, and d2 is not shown."""
    only_d1 = {"dataObject": "Dates", "column": "Dates Name", "operator": "equals", "value": "d1"}
    model = _anchored_model(
        orders=(_join("Orders", "Dates"),),
        returns=[_join("Returns", "C")],
        others={"Dates": [], "C": [_join("C", "Dates", path="" if route == "via" else "c_dates")]},
        dimensions={
            "Date": {"dataObject": "Dates"},
            "Customer": {"dataObject": "Customers"},
            **({"C Date": {"dataObject": "Dates", "via": "C"}} if route == "via" else {}),
        },
        filters=({**only_d1, "enforce": enforce},),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1, 'x'), (2, 'y')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 2, 2, 20))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 1, 200), (3, 1, 2, 400))
      t(id, customers_id, c_id, amount);
    """
    paths = [{"source": "C", "target": "Dates", "pathName": "c_dates"}]
    field = "C Date" if route == "via" else "Date"
    rows = _rows(
        model,
        setup,
        dimensions=["Date", "Customer"],
        where=[_is(field, "d1")] if repeated else [_is("C.C ID", 1)],
        paths=paths if route == "path" else None,
        measures=["Order Refunds"],
    )
    assert rows == [("d1", "x", 110)]


@pytest.mark.parametrize("name", ["Region", "reagg_1", "reagg_1_inner", "leg_0"])
def test_a_source_is_seen_whatever_its_object_is_called(name: str) -> None:
    """D4 of the first-stage test, named as a step the compiler generates."""
    joins = {
        "Fact": [_join("Fact", "D0", "one-to-one"), _join("Fact", "D3", path="fact_d3")],
        "Other": [_join("Other", "D1"), _join("Other", "D3", "one-to-one")],
        "D0": [_join("D0", name, "one-to-one")],
        "D1": [_join("D1", name, "one-to-one")],
        "D3": [],
        name: [],
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": _objects(joins, {name: "crm"}),
            "dimensions": {
                f"{d} Name": {"dataObject": d, "column": f"{d} Name", "resultType": "string"}
                for d in ("D0", "D1")
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                "Best": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": ["D0 Name"],
                    "aggregation": "max",
                }
            },
        }
    )
    query = QueryObject.model_validate(
        {
            "select": {"dimensions": ["D1 Name"], "measures": ["Best"]},
            "usePathNames": [{"source": "Fact", "target": "D3", "pathName": "fact_d3"}],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


TAGGED_SETUP = """
CREATE TABLE country AS SELECT * FROM (VALUES (1, 'c')) t(id, name);
CREATE TABLE tag AS SELECT * FROM (VALUES (1, 't1', 7, 1), (2, 't2', 7, 1), (3, 't3', 8, 1))
  t(id, name, category, country_id);
CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1, 1), (2, 1, 2), (3, 2, 1), (4, 2, 3))
  t(id, fact_id, tag_id);
CREATE TABLE fact AS SELECT * FROM (VALUES (1, 100), (2, 200)) t(id, amount);
"""


@pytest.mark.parametrize(
    ("dimension", "expected"),
    [
        ("Tag", [("t1", 300), ("t2", 100), ("t3", 200)]),
        ("Category", [(7, 300), (8, 200)]),
        ("Country", [("c", 300)]),
    ],
)
def test_behind_a_bridge_each_group_counts_a_row_once(
    dimension: str, expected: list[tuple[Any, ...]]
) -> None:
    """Sale 1 has tags t1 and t2 of one category and country: it is 100 there,
    not 200. Each tag holds the whole sale."""
    joins: dict[str, list[dict[str, Any]]] = {
        "Fact": [],
        "Bridge": [_join("Bridge", "Tag")],
        "Tag": [_join("Tag", "Country")],
        "Country": [],
    }
    objects = _objects(joins)
    objects["Bridge"]["columns"]["Bridge Fact ID"] = {"code": "fact_id", "abstractType": "int"}
    objects["Fact"]["joins"] = [
        {
            "joinType": "many-to-many",
            "joinTo": "Bridge",
            "columnsFrom": ["Fact ID"],
            "columnsTo": ["Bridge Fact ID"],
        }
    ]
    objects["Tag"]["columns"]["Category"] = {"code": "category", "abstractType": "int"}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "dimensions": {
                "Tag": {"dataObject": "Tag", "column": "Tag Name", "resultType": "string"},
                "Category": {"dataObject": "Tag", "column": "Category", "resultType": "int"},
                "Country": {
                    "dataObject": "Country",
                    "column": "Country Name",
                    "resultType": "string",
                },
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
        }
    )
    assert _rows(model, TAGGED_SETUP, dimensions=[dimension]) == expected


def test_a_first_stage_role_beside_a_filter_in_another_role() -> None:
    """Best Sale Day groups by the sale's date, the filter reads the customer's
    registration date. Over two sources the stage was grouped by the latter."""
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": _objects(
                {
                    "Dates": [],
                    "Customers": [_join("Customers", "Dates")],
                    "Fact": [_join("Fact", "Dates"), _join("Fact", "Customers")],
                },
                {"Customers": "crm"},
            ),
            "dimensions": {
                f"{via} Date": {
                    "dataObject": "Dates",
                    "column": "Dates Name",
                    "resultType": "string",
                    "via": via,
                }
                for via in ("Fact", "Customers")
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                "Best Sale Day": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": ["Fact Date"],
                    "aggregation": "max",
                }
            },
        }
    )
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Best Sale Day"]},
            "where": [_is("Customers Date", "d1")],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert {e.code for e in raised.value.errors} <= {
        "AMBIGUOUS_JOIN_PATH",
        "FEDERATION_UNSUPPORTED_JOIN",
    }


def test_a_path_of_another_fact_opens_no_shorter_route() -> None:
    """The returns reach Dates in three joins. The sales' path would make it
    two, over the sales of the deal, joined many to many."""
    model = _model(
        {
            "Fact": (["Amount"], [("Deal", "many-to-one")]),
            "Deal": ([], [("Stage", "many-to-one")]),
            "Stage": ([], [("Step", "many-to-one")]),
            "Step": ([], [("Dates", "many-to-one")]),
            "Sales": ([], [("Deal", "many-to-many"), ("Dates", "many-to-one", "sale_date")]),
            "Dates": (["Name"], []),
        },
        {"Date": _dim("Dates", "Name")},
    )
    setup = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE step AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE stage AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, step_id);
    CREATE TABLE deal AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, stage_id);
    CREATE TABLE sales AS SELECT * FROM (VALUES (1, 1, 2), (2, 2, 1)) t(id, deal_id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, deal_id, amount);
    """
    path = [{"source": "Sales", "target": "Dates", "pathName": "sale_date"}]
    for paths in (None, path):
        rows = _rows(model, setup, dimensions=["Date"], paths=paths)
        assert rows == [("d1", 100), ("d2", 200)], paths


@pytest.mark.parametrize("via", ["Link", "Other"])
def test_a_via_inside_exists_holds_on_the_way_to_the_target_too(via: str) -> None:
    """The subquery goes from Head over Link and Parent to Target. A parent by
    Link is the one it reads, a parent by Other is another row."""
    model = _model(
        {
            "Head": (["Total"], [("Link", "many-to-one")]),
            "Link": ([], [("Parent", "many-to-one")]),
            "Parent": (["Name"], []),
            "Target": ([], [("Parent", "many-to-one"), ("Other", "many-to-one")]),
            "Other": ([], [("Parent", "many-to-one")]),
            "Fact": (["Amount"], []),
        },
        {"Head": _dim("Head", "Total"), "Its Parent": _dim("Parent", "Name", via)},
        {"Total": ("Head", "Total")},
    )
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Target", "filter": [_is("Its Parent", "p1")]},
    }
    query = QueryObject.model_validate({"select": {"measures": ["Total"]}, "where": [exists]})
    if via == "Link":
        assert CompilationPipeline().compile(query, model, "duckdb").sql
        return
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert "AMBIGUOUS_JOIN_PATH" in {e.code for e in raised.value.errors}


def test_a_static_filter_holds_where_the_base_joins_its_table_too() -> None:
    """The query shows the returns' region, which the orders reach through
    the return of their customer's profile, one to one. The model allows the
    north alone: shown, south was there."""
    north = {
        "dataObject": "Region",
        "column": "Region Name",
        "operator": "equals",
        "value": "north",
        "enforce": "always",
    }
    model = _anchored_model(
        orders=(_join("Orders", "Profile", "one-to-one"),),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "Region")],
        others={"Profile": [], "Region": []},
        dimensions={"Region": {"dataObject": "Region"}},
        filters=(north,),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE region AS SELECT * FROM (VALUES (1, 'north'), (2, 'south')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0), (2, 2, 2, 0))
      t(id, customers_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, customers_id, profile_id, region_id, amount);
    """
    rows = _rows(model, setup, dimensions=["Region"], measures=["Order Refunds"])
    assert rows and all(region == "north" for region, _ in rows)


def test_a_query_filter_holds_where_the_base_joins_its_table_too() -> None:
    """As the static filter above: asked for the north, the query showed the
    south as well, which it joins to show the region."""
    model = _anchored_model(
        orders=(_join("Orders", "Profile", "one-to-one"),),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "Region")],
        others={"Profile": [], "Region": []},
        dimensions={"Region": {"dataObject": "Region"}},
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE region AS SELECT * FROM (VALUES (1, 'north'), (2, 'south')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0), (2, 2, 2, 0))
      t(id, customers_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, customers_id, profile_id, region_id, amount);
    """
    rows = _rows(
        model,
        setup,
        dimensions=["Region"],
        where=[_is("Region", "north")],
        measures=["Order Refunds"],
    )
    assert rows == [("north", 100)]


def test_a_path_whose_source_is_behind_its_joined_target_changes_nothing() -> None:
    """D0 is reached only through D1, the path's target. The model filters D0:
    by the path or not, the returns cannot reach it, and say so."""
    flag = {"dataObject": "D0", "column": "Flag", "operator": "equals", "value": 1}
    model = _model(
        {
            "Fact": (["Amount"], [("D1", "one-to-one")]),
            "D0": (["Flag"], [("D1", "one-to-one", "d0_d1")]),
            "D1": (["Name"], []),
        },
        {"D1": _dim("D1", "Name")},
        filters=[flag],
    )
    path = [{"source": "D0", "target": "D1", "pathName": "d0_d1"}]
    warned = []
    for paths in (None, path):
        query: dict[str, Any] = {"select": {"measures": ["Revenue"]}, "where": [_is("D1", "a")]}
        if paths:
            query["usePathNames"] = paths
        compiled = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
        warned.append(sorted(w.code for w in compiled.warnings))
    assert warned[0] == warned[1] == ["STATIC_FILTER_NOT_APPLIED"]


def test_a_role_whose_via_hangs_off_its_own_object_is_refused() -> None:
    """D1 is reached only through D2 and a many-to-many join walked backwards,
    so the sales cannot enter D2 from D1: 'D2 by D1' showed the sales' own D2."""
    model = _model(
        {
            "Fact": (["Amount"], [("D2", "many-to-one")]),
            "D2": (["Name"], [("D4", "one-to-one")]),
            "D1": ([], [("D2", "many-to-one"), ("D4", "many-to-many")]),
            "D4": ([], []),
        },
        {"D2 by D1": _dim("D2", "Name", "D1")},
    )
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["D2 by D1"], "measures": ["Revenue"]}}
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert {e.code for e in raised.value.errors} == {"UNREACHABLE_REQUIRED_OBJECT"}


def test_a_first_stage_repeating_rows_is_refused_beside_a_shorter_join_of_the_query() -> None:
    """Best Tag groups by the tag's region through the sale's tags, many to
    many. The model's filter on Region joins it from the sale directly, and
    the check followed that shorter way and let Best Region repeat rows."""
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": _objects(
                {
                    "Fact": [_join("Fact", "Region"), _join("Fact", "Tagging", "many-to-many")],
                    "Tagging": [_join("Tagging", "Region")],
                    "Region": [_join("Region", "Zone")],
                    "Zone": [],
                },
                {"Zone": "crm"},
            ),
            "filters": [
                {
                    "dataObject": "Region",
                    "column": "Region Name",
                    "operator": "equals",
                    "value": "north",
                    "enforce": "always",
                }
            ],
            "dimensions": {
                "Zone": {"dataObject": "Zone", "column": "Zone Name", "resultType": "string"},
                "Tag Region": {
                    "dataObject": "Region",
                    "column": "Region Name",
                    "resultType": "string",
                    "via": "Tagging",
                },
                "Region": {
                    "dataObject": "Region",
                    "column": "Region Name",
                    "resultType": "string",
                },
            },
            "measures": {
                "Revenue": {
                    "columns": [{"dataObject": "Fact", "column": "Fact Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                }
            },
            "metrics": {
                f"Best {name}": {
                    "type": "reaggregate",
                    "measure": "Revenue",
                    "per": [per],
                    "aggregation": "max",
                }
                for name, per in (("Region", "Region"), ("Tag", "Tag Region"))
            },
        }
    )
    query = QueryObject.model_validate(
        {"select": {"dimensions": ["Zone"], "measures": ["Best Region", "Best Tag"]}}
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert {e.code for e in raised.value.errors} <= {
        "FEDERATION_UNSUPPORTED_METRIC",
        "FEDERATION_UNSUPPORTED_JOIN",
    }


@pytest.mark.parametrize("enforced", [False, True])
def test_a_filter_the_base_applies_holds_in_the_conformed_subquery_too(enforced: bool) -> None:
    """Customer 1 has a return in the north and one in the south. The query
    shows the region, so the orders are filtered where they join it, and the
    returns summed per customer are the north's alone: 100, not 300."""
    north = {
        "dataObject": "Region",
        "column": "Region Name",
        "operator": "equals",
        "value": "north",
        "enforce": "always",
    }
    model = _anchored_model(
        orders=(_join("Orders", "Profile", "one-to-one"),),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "Region")],
        others={"Profile": [], "Region": []},
        dimensions={"Region": {"dataObject": "Region"}},
        filters=(north,) if enforced else (),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE region AS SELECT * FROM (VALUES (1, 'north'), (2, 'south')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0))
      t(id, customers_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
      t(id, customers_id, profile_id, region_id, amount);
    """
    where = () if enforced else (_is("Region", "north"),)
    rows = _rows(model, setup, dimensions=["Region"], where=where, measures=["Order Refunds"])
    assert rows == [("north", 100)]


def _bridged_orders_model() -> SemanticModel:
    """Each order has tags, many to many through Bridge, each tag a country."""
    return _anchored_model(
        returns=[],
        others={
            "Bridge": [_join("Bridge", "Orders", "many-to-many"), _join("Bridge", "Tag")],
            "Tag": [_join("Tag", "Country")],
            "Country": [],
        },
        dimensions={
            "Tag": {"dataObject": "Tag"},
            "Tag Id": {"dataObject": "Tag", "column": "Tag ID", "resultType": "int"},
            "Tag Country": {"dataObject": "Tag", "column": "Tag Country ID", "resultType": "int"},
            "Country": {"dataObject": "Country"},
        },
    )


BRIDGED_ORDERS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE country AS SELECT * FROM (VALUES (1, 'c')) t(id, name);
CREATE TABLE tag AS SELECT * FROM (VALUES (1, 't1', 1), (2, 't2', 1)) t(id, name, country_id);
CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1, 1), (2, 1, 2)) t(id, orders_id, tag_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 30)) t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 300)) t(id, customers_id, amount);
"""


BRIDGED_ORDERS_TWICE = BRIDGED_ORDERS_SETUP.replace("(1, 1, 1), (2, 1, 2)", "(1, 1, 1), (2, 1, 1)")
BRIDGED_ORDERS_UNTAGGED = BRIDGED_ORDERS_SETUP.replace(
    "(1, 1, 1), (2, 1, 2)", "(1, 1, 7), (2, 1, 8)"
)


@pytest.mark.parametrize(
    ("dimension", "setup", "expected"),
    [
        ("Tag Id", BRIDGED_ORDERS_SETUP, [(1, 330), (2, 330)]),
        ("Tag", BRIDGED_ORDERS_SETUP, [("t1", 330), ("t2", 330)]),
        ("Tag Country", BRIDGED_ORDERS_SETUP, [(1, 330)]),
        ("Country", BRIDGED_ORDERS_SETUP, [("c", 330)]),
        ("Tag Id", BRIDGED_ORDERS_TWICE, [(1, 330)]),
        ("Tag Id", BRIDGED_ORDERS_UNTAGGED, [(None, 330)]),
    ],
)
def test_an_anchored_measure_behind_a_bridge_counts_an_order_once_per_group(
    dimension: str, setup: str, expected: list[tuple[Any, ...]]
) -> None:
    """Order 1 is 330, orders and returns, and has two tags. Each group holds
    it once: two tags sharing a country or a country id, two bridge rows
    naming one tag, or two naming tags that do not exist (both NULL). The
    measure is deduplicated on its anchor, the order, which these joins
    repeat; it read the returns per customer beside them and was counted
    twice (660), or refused."""
    rows = _rows(_bridged_orders_model(), setup, dimensions=[dimension], measures=["Order Refunds"])
    assert rows == expected


@pytest.mark.parametrize("grouping", ["rollup", "cube"])
def test_an_anchored_measure_behind_a_bridge_counts_an_order_once_per_subtotal(
    grouping: str,
) -> None:
    """A subtotal by the country alone holds both tags of order 1: still 330,
    as the orders' own amount is still 30, at every level."""
    query = QueryObject.model_validate(
        {
            "select": {
                "dimensions": ["Country", "Tag Id"],
                "measures": ["Order Refunds", "Ordered"],
            },
            "grouping": grouping,
        }
    )
    sql = CompilationPipeline().compile(query, _bridged_orders_model(), "duckdb").sql
    con = duckdb.connect()
    con.execute(BRIDGED_ORDERS_SETUP)
    rows = con.execute(sql).fetchall()
    assert len(rows) == (4 if grouping == "rollup" else 6)
    assert {(row[2], row[3]) for row in rows} == {(330, 30)}


@pytest.mark.parametrize("with_date", [False, True])
def test_a_path_of_another_fact_moves_no_static_filter(with_date: bool) -> None:
    """The model keeps d1, the date of deal 1, so tag1 with 100. The sales'
    path is no way to Dates for the facts, which reach the sales only many to
    many: followed by the static filter, it read the sales' date, d1 for deal
    2, and showed tag2 with 200."""
    on_d1 = {
        "dataObject": "Dates",
        "column": "Name",
        "operator": "equals",
        "value": "d1",
        "enforce": "always",
    }
    model = _model(
        {
            "Fact": (["Amount"], [("Deal", "many-to-one")]),
            "Deal": ([], [("Stage", "many-to-one")]),
            "Stage": ([], [("Dates", "many-to-one")]),
            "Tag": (["Name"], []),
            "Sales": (
                [],
                [
                    ("Deal", "many-to-many"),
                    ("Tag", "many-to-one"),
                    ("Dates", "many-to-one", "sale_date"),
                ],
            ),
            "Dates": (["Name"], []),
        },
        {"Tag": _dim("Tag", "Name"), "Date": _dim("Dates", "Name")},
        filters=[on_d1],
    )
    setup = """
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE stage AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE deal AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, stage_id);
    CREATE TABLE tag AS SELECT * FROM (VALUES (1, 'tag1'), (2, 'tag2')) t(id, name);
    CREATE TABLE sales AS SELECT * FROM (VALUES (1, 1, 1, 2), (2, 2, 2, 1))
      t(id, deal_id, tag_id, dates_id);
    CREATE TABLE fact AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200)) t(id, deal_id, amount);
    """
    dimensions = ["Tag", "Date"] if with_date else ["Tag"]
    expected = [("tag1", "d1", 100)] if with_date else [("tag1", 100)]
    path = [{"source": "Sales", "target": "Dates", "pathName": "sale_date"}]
    for paths in (None, path):
        assert _rows(model, setup, dimensions=dimensions, paths=paths) == expected, paths


def test_a_selected_role_only_the_conformed_fact_reaches_groups_its_rows() -> None:
    """Grouped by the returns' date, through C, which the orders reach by
    their profile's return, one to one: 200 on d1, 100 on d2. The orders, both
    on d1, joined Dates themselves and showed 300 on d1."""
    model = _anchored_model(
        orders=(_join("Orders", "Dates"), _join("Orders", "Profile", "one-to-one")),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "C")],
        others={"Dates": [], "Profile": [], "C": [_join("C", "Dates")]},
        dimensions={
            "Order Date": {"dataObject": "Dates", "via": "Orders"},
            "C Date": {"dataObject": "Dates", "via": "C"},
        },
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2), (2, 1)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 0), (2, 2, 1, 2, 0))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 2, 2, 2, 200))
      t(id, customers_id, profile_id, c_id, amount);
    """
    rows = _rows(model, setup, dimensions=["C Date"], measures=["Order Refunds"])
    assert rows == [("d1", 200), ("d2", 100)]


def test_a_role_inside_exists_whose_via_hangs_off_its_own_object_is_refused() -> None:
    """As in the outer query: D1 is reached only through D2, so the subquery
    cannot enter D2 from D1, and read the target's own D2."""
    model = _model(
        {
            "Head": (["Total"], []),
            "Target": ([], [("Head", "many-to-one"), ("D2", "many-to-one")]),
            "D2": (["Name"], [("D4", "one-to-one")]),
            "D1": ([], [("D2", "many-to-one"), ("D4", "many-to-many")]),
            "D4": ([], []),
            "Fact": (["Amount"], []),
        },
        {"Head": _dim("Head", "Total"), "D2 by D1": _dim("D2", "Name", "D1")},
        {"Total": ("Head", "Total")},
    )
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Target", "filter": [_is("D2 by D1", "x")]},
    }
    query = QueryObject.model_validate({"select": {"measures": ["Total"]}, "where": [exists]})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert {e.code for e in raised.value.errors} == {"UNREACHABLE_REQUIRED_OBJECT"}


@pytest.mark.parametrize("d3_first", [False, True])
def test_a_filter_inside_exists_nearest_through_the_subject_is_refused(d3_first: bool) -> None:
    """D3 is nearest through Head, the subject, which the subquery cannot
    join. Filtered after D0 it was read through the sales instead, in another
    role than the outer query reads it, and before D0 it was refused."""
    model = _model(
        {
            "Head": (["Total"], []),
            "Target": ([], [("Head", "many-to-one"), ("D0", "many-to-one")]),
            "D0": (["Name"], []),
            "Sales": ([], [("D0", "one-to-one"), ("D3", "many-to-many")]),
            "D3": (["Name"], [("Head", "one-to-one")]),
            "Fact": (["Amount"], []),
        },
        {
            "Head": _dim("Head", "Total"),
            "D0 Name": _dim("D0", "Name"),
            "D3 Name": _dim("D3", "Name"),
        },
        {"Total": ("Head", "Total")},
    )
    filters = [_is("D0 Name", "x"), _is("D3 Name", "y")]
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Target", "filter": filters[::-1] if d3_first else filters},
    }
    query = QueryObject.model_validate({"select": {"measures": ["Total"]}, "where": [exists]})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["SUBQUERY_FILTER_OBJECT_NOT_JOINABLE"]


def test_a_filter_only_another_facts_path_reaches_is_refused() -> None:
    """The model's filter on D0 joins it, many to many walked backwards, and
    the path from D0 is how D2 is reached. The path is another fact's, so
    the query cannot reach D2 and says so: over two sources the plan
    crashed on it."""
    on_d0 = {
        "dataObject": "D0",
        "column": "Name",
        "operator": "equals",
        "value": "y",
        "enforce": "always",
    }
    raw: dict[str, Any] = {
        "version": "1.0",
        "settings": {"defaultDataSource": "shop"},
        "dataObjects": _objects(
            {
                "Sales": [_join("Sales", "D1"), _join("Sales", "D4")],
                "D0": [_join("D0", "D1", "many-to-many"), _join("D0", "D2", path="d0_d2")],
                "D1": [],
                "D2": [],
                "D4": [],
            },
            {"D4": "crm"},
        ),
        "filters": [on_d0 | {"column": "D0 Name"}],
        "dimensions": {
            label: {"dataObject": obj, "column": f"{obj} Name", "resultType": "string"}
            for label, obj in (("D2 Name", "D2"), ("D4 Name", "D4"))
        },
        "measures": {
            "Revenue": {
                "columns": [{"dataObject": "Sales", "column": "Sales Amount"}],
                "aggregation": "sum",
                "resultType": "int",
            }
        },
        "metrics": {
            "Best": {
                "type": "reaggregate",
                "measure": "Revenue",
                "per": ["D4 Name"],
                "aggregation": "max",
            }
        },
    }
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Best"]},
            "where": [_is("D2 Name", "x")],
            "usePathNames": [{"source": "D0", "target": "D2", "pathName": "d0_d2"}],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, _yaml_model(raw), "duckdb")
    assert "UNREACHABLE_FILTER_OBJECT" in {e.code for e in raised.value.errors}


@pytest.mark.parametrize("enforced", [False, True])
def test_a_selected_role_only_the_conformed_fact_reaches_filters_that_fact_too(
    enforced: bool,
) -> None:
    """Customer 1 has a return through C on d1 and one on d2. Grouped by the
    returns' date and filtered to d1, the subquery sums the d1 return alone:
    100. Selected, the role was the base's only, and the subquery summed both:
    300."""
    on_d1 = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "operator": "equals",
        "value": "d1",
        "enforce": "always",
    }
    model = _anchored_model(
        orders=(_join("Orders", "Dates"), _join("Orders", "Profile", "one-to-one")),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "C")],
        others={"Dates": [], "Profile": [], "C": [_join("C", "Dates")]},
        dimensions={
            "Order Date": {"dataObject": "Dates", "via": "Orders"},
            "C Date": {"dataObject": "Dates", "via": "C"},
        },
        filters=(on_d1,) if enforced else (),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 0))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
      t(id, customers_id, profile_id, c_id, amount);
    """
    where = () if enforced else (_is("C Date", "d1"),)
    if not enforced:
        assert _rows(model, setup, where=where, measures=["Order Refunds"]) == [(100,)]
    rows = _rows(model, setup, dimensions=["C Date"], where=where, measures=["Order Refunds"])
    assert rows == [("d1", 100)]


@pytest.mark.parametrize("dates_first", [False, True])
def test_enforced_filters_inside_exists_join_the_same_way_in_either_order(
    dates_first: bool,
) -> None:
    """Inside the subquery, Dates is as near through Head, the subject, as
    through C (and X, one to one walked backwards), and the target's own way
    wins: through the subject, which the subquery cannot join. Joined one
    filter at a time, C first made the C way win, and Dates first refused."""
    on_dates = {"dataObject": "Dates", "column": "Name", "operator": "equals", "value": "d1"}
    on_c = {"dataObject": "C", "column": "Flag", "operator": "equals", "value": 1}
    filters = [
        f | {"enforce": "always"} for f in ([on_dates, on_c] if dates_first else [on_c, on_dates])
    ]
    model = _model(
        {
            "Head": (["Total"], [("Dates", "many-to-one"), ("B", "many-to-one")]),
            "Target": (["Code"], [("Head", "many-to-one"), ("B", "many-to-one")]),
            "B": ([], [("C", "many-to-one")]),
            "C": (["Flag"], []),
            "X": ([], [("C", "one-to-one"), ("Dates", "many-to-one")]),
            "Dates": (["Name"], []),
            "Fact": (["Amount"], []),
        },
        {"Head": _dim("Head", "Total"), "Code": _dim("Target", "Code")},
        {"Total": ("Head", "Total")},
        filters=filters,
    )
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Target", "filter": [_is("Code", 1)]},
    }
    query = QueryObject.model_validate({"select": {"measures": ["Total"]}, "where": [exists]})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["STATIC_FILTER_UNREACHABLE"]


def test_a_static_filter_holds_on_a_table_the_conformed_subquery_passes() -> None:
    """The model keeps January's d1. The query asks for the returns' month,
    through C and Dates, February: the subquery joins Dates on the way, and
    without the model's filter there it summed the February return (210 for
    10)."""
    january = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "operator": "equals",
        "value": "d1",
        "enforce": "always",
    }
    model = _anchored_model(
        orders=(_join("Orders", "Dates"),),
        returns=[_join("Returns", "C")],
        others={"Dates": [_join("Dates", "Months")], "Months": [], "C": [_join("C", "Dates")]},
        dimensions={"C Month": {"dataObject": "Months", "via": "C"}},
        filters=(january,),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE months AS SELECT * FROM (VALUES (1, 'jan'), (2, 'feb')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1', 1), (2, 'd2', 2)) t(id, name, months_id);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 200)) t(id, customers_id, c_id, amount);
    """
    rows = _rows(model, setup, where=[_is("C Month", "feb")], measures=["Order Refunds"])
    assert rows == [(10,)]


def _tagged_customers_model() -> SemanticModel:
    """Customers have tags through Bridge. ``Customer Net`` reads the orders
    and the returns per customer, anchored there, ``Customer Total`` the same
    with the anchor inferred."""
    measure = {
        "aggregation": "sum",
        "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
        "resultType": "int",
    }
    return _anchored_model(
        returns=[],
        others={
            "Bridge": [_join("Bridge", "Customers", "many-to-many"), _join("Bridge", "Tag")],
            "Tag": [],
        },
        dimensions={"Tag Id": {"dataObject": "Tag", "column": "Tag ID", "resultType": "int"}},
        measures={"Customer Net": measure | {"anchor": "Customers"}, "Customer Total": measure},
    )


TAGGED_CUSTOMERS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE tag AS SELECT * FROM (VALUES (1, 't1'), (2, 't2')) t(id, name);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 30)) t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 300)) t(id, customers_id, amount);
"""


@pytest.mark.parametrize("measure", ["Customer Net", "Customer Total"])
def test_an_anchor_on_a_shared_key_is_checked_for_fanout(measure: str) -> None:
    """Customer 1 is 330 and has tags t1 and t2, t1 named twice: by the tag it
    is 330 each, deduplicated on the customer the bridge repeats. Filtered by
    the tag alone, no group tells the bridge's rows apart: refused, where the
    customer was counted once per bridge row (660)."""
    setup = TAGGED_CUSTOMERS_SETUP + (
        "CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1, 1), (2, 1, 1), (3, 1, 2))"
        " t(id, customers_id, tag_id);"
    )
    model = _tagged_customers_model()
    assert _rows(model, setup, dimensions=["Tag Id"], measures=[measure]) == [(1, 330), (2, 330)]
    with pytest.raises(FanoutError):
        _rows(model, setup, measures=[measure], where=[_is("Tag Id", 1)])


def test_an_enforced_filter_only_the_subject_reaches_is_refused_once() -> None:
    """Inside the subquery Dates is reached only through Head, the subject:
    the model's filter on it is refused once, where the plan of all filters
    and the filter on its own both reported it."""
    on_dates = {
        "dataObject": "Dates",
        "column": "Name",
        "operator": "equals",
        "value": "d1",
        "enforce": "always",
    }
    model = _model(
        {
            "Head": (["Total"], [("Dates", "many-to-one")]),
            "Target": (["Code"], [("Head", "many-to-one")]),
            "Dates": (["Name"], []),
            "Fact": (["Amount"], []),
        },
        {"Head": _dim("Head", "Total"), "Code": _dim("Target", "Code")},
        {"Total": ("Head", "Total")},
        filters=[on_dates],
    )
    exists = {
        "field": "Head",
        "op": "exists",
        "subquery": {"dataObject": "Target", "filter": [_is("Code", 1)]},
    }
    query = QueryObject.model_validate({"select": {"measures": ["Total"]}, "where": [exists]})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["STATIC_FILTER_UNREACHABLE"]


def _monthly_returns_model(statics: tuple[dict[str, Any], ...]) -> SemanticModel:
    """The returns reach their month through C and Dates; the orders reach
    the returns' C by their profile, one to one, and have a date of their
    own."""
    return _anchored_model(
        orders=(_join("Orders", "Dates"), _join("Orders", "Profile", "one-to-one")),
        returns=[_join("Returns", "Profile", "one-to-one"), _join("Returns", "C")],
        others={
            "Dates": [_join("Dates", "Months")],
            "Months": [],
            "Profile": [],
            "C": [_join("C", "Dates")],
        },
        dimensions={"C Month": {"dataObject": "Months", "via": "C"}},
        filters=statics,
    )


def _always(obj: str, value: str) -> dict[str, Any]:
    return {
        "dataObject": obj,
        "column": f"{obj} Name",
        "operator": "equals",
        "value": value,
        "enforce": "always",
    }


MONTHLY_RETURNS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE months AS SELECT * FROM (VALUES (1, 'jan'), (2, 'feb')) t(id, name);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1', 1), (2, 'd2', 2), (3, 'd3', 1))
  t(id, name, months_id);
CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 3)) t(id, dates_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10))
  t(id, customers_id, dates_id, profile_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, profile_id, c_id, amount);
"""


@pytest.mark.parametrize("grouped", [False, True])
def test_a_static_filter_repeated_by_the_query_holds_in_the_conformed_subquery(
    grouped: bool,
) -> None:
    """The model keeps d1; the query repeats it and asks for the returns'
    January. The return on d3, also January, is out: 110. Written apart, the
    query's copy took the static filter's place and left the subquery (310)."""
    model = _monthly_returns_model((_always("Dates", "d1"),))
    filters = [_is("C Month", "jan"), _is("Dates.Dates Name", "d1")]
    where = [{"logic": "and", "filters": filters}] if grouped else filters
    assert _rows(model, MONTHLY_RETURNS_SETUP, where=where, measures=["Order Refunds"]) == [(110,)]


def test_static_filters_on_a_table_and_its_parent_both_hold_in_the_subquery() -> None:
    """The model keeps January and d1. Grouped by the returns' month, through
    C, the subquery applied January alone, joined Dates for it, and counted
    the return on d3 (310 for 110)."""
    model = _monthly_returns_model((_always("Dates", "d1"), _always("Months", "jan")))
    rows = _rows(model, MONTHLY_RETURNS_SETUP, dimensions=["C Month"], measures=["Order Refunds"])
    assert rows == [("jan", 110)]


def test_an_always_true_static_filter_changes_nothing() -> None:
    """The model keeps d1. Grouped by the returns' month, through C, the
    subquery joined Dates only for another filter: without one it counted the
    return on d3 (310), with an always-true one on Months it did not (110).
    Each conformed subquery applies every static filter its fact reaches."""
    everything = {
        "dataObject": "Months",
        "column": "Months ID",
        "operator": "is_not_null",
        "enforce": "always",
    }
    for statics in ((_always("Dates", "d1"),), (_always("Dates", "d1"), everything)):
        model = _monthly_returns_model(statics)
        rows = _rows(
            model, MONTHLY_RETURNS_SETUP, dimensions=["C Month"], measures=["Order Refunds"]
        )
        assert rows == [("jan", 110)], statics


def _big_refunds_model() -> SemanticModel:
    """The bridged orders, with anchored measures reading only large returns,
    and each tag's share."""
    measure = {
        "aggregation": "sum",
        "anchor": "Orders",
        "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
        "resultType": "int",
    }

    def where(obj: str, column: str, operator: str, value: Any) -> dict[str, Any]:
        kind = "int" if isinstance(value, int) else "string"
        return {
            "column": {"dataObject": obj, "column": column},
            "operator": operator,
            "values": [{"dataType": kind, f"value{kind.capitalize()}": value}],
        }

    to_bridge = {
        "joinType": "many-to-many",
        "joinTo": "Bridge",
        "columnsFrom": ["Orders ID"],
        "columnsTo": ["Bridge Orders ID"],
    }
    return _anchored_model(
        orders=(to_bridge,),
        returns=[],
        others={
            "Bridge": [_join("Bridge", "Tag")],
            "Tag": [_join("Tag", "Country")],
            "Country": [],
        },
        columns={"Bridge": {"Bridge Orders ID": {"code": "orders_id", "abstractType": "int"}}},
        dimensions={
            "Tag Id": {"dataObject": "Tag", "column": "Tag ID", "resultType": "int"},
            "Country": {"dataObject": "Country"},
        },
        measures={
            "Big Refunds": measure | {"filters": [where("Returns", "Returns Amount", "gt", 100)]},
            "T1 Refunds": measure | {"filters": [where("Tag", "Tag Name", "equals", "t1")]},
            "T2 Refunds": measure | {"filters": [where("Tag", "Tag Name", "equals", "t2")]},
        },
        metrics={"Big Refunds Twice": {"type": "derived", "expression": "{[Big Refunds]} * 2"}},
    )


@pytest.mark.parametrize(
    ("measure", "expected"),
    [("Big Refunds", [(1, 330), (2, 330)]), ("Big Refunds Twice", [(1, 660), (2, 660)])],
)
def test_an_anchored_measure_with_filters_is_deduplicated_on_its_anchor(
    measure: str, expected: list[tuple[Any, ...]]
) -> None:
    """The filter on the returns is applied inside their subquery: the
    deduplicated rows applied it again, naming a table they do not read."""
    rows = _rows(
        _big_refunds_model(), BRIDGED_ORDERS_SETUP, dimensions=["Tag Id"], measures=[measure]
    )
    assert rows == expected


def test_an_independent_measure_changes_no_filtered_anchored_measure() -> None:
    """Order 1 has tags t1 and t2 of one country: each tag's share of it is
    330. Beside the returns' own sum, in a union of facts, the first copy of
    the order was counted for both, and it carries only t1 (NULL for t2)."""
    alone = _rows(
        _big_refunds_model(),
        BRIDGED_ORDERS_SETUP,
        dimensions=["Country"],
        measures=["T1 Refunds", "T2 Refunds"],
    )
    assert alone == [("c", 330, 330)]
    together = _rows(
        _big_refunds_model(),
        BRIDGED_ORDERS_SETUP,
        dimensions=["Country"],
        measures=["T1 Refunds", "T2 Refunds", "Refunds"],
    )
    assert [row[:3] for row in together if row[0] == "c"] == [("c", 330, 330)]


def test_a_static_filter_on_a_computed_column_joins_what_it_reads_in_the_subquery() -> None:
    """The model keeps the dates of policy p1, a column of Dates computed from
    Policy: d1 only. The returns reach Dates through C, and Policy beyond: the
    one on d3 (p2) is out, 110. Needing Policy, the subquery left the filter
    out (310)."""
    policy = {
        "dataObject": "Dates",
        "column": "Policy Label",
        "operator": "equals",
        "value": "p1",
        "enforce": "always",
    }
    model = _anchored_model(
        orders=(_join("Orders", "Dates"),),
        returns=[_join("Returns", "C")],
        others={"Dates": [_join("Dates", "Policy")], "Policy": [], "C": [_join("C", "Dates")]},
        columns={
            "Dates": {
                "Policy Label": {"expression": "{[Policy].[Policy Name]}", "abstractType": "string"}
            }
        },
        dimensions={"C Date": {"dataObject": "Dates", "via": "C"}},
        filters=(policy,),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE policy AS SELECT * FROM (VALUES (1, 'p1'), (2, 'p2')) t(id, name);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1', 1), (3, 'd3', 2)) t(id, name, policy_id);
    CREATE TABLE c AS SELECT * FROM (VALUES (1, 1), (2, 3)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, c_id, amount);
    """
    assert _rows(model, setup, measures=["Order Refunds"]) == [(110,)]
    rows = _rows(model, setup, where=[_is("C Date", "d1")], measures=["Order Refunds"])
    assert rows == [(110,)]


def _profile_model(
    returns: list[dict[str, Any]],
    others: dict[str, list[dict[str, Any]]],
    static: dict[str, Any],
    dimensions: dict[str, dict[str, Any]] | None = None,
) -> SemanticModel:
    """The orders and the returns share Profile, which S joins one-to-one; S
    has a T. The returns reach T on a way of their own too."""
    return _anchored_model(
        orders=(_join("Orders", "Profile"),),
        returns=returns,
        others={
            "Profile": [],
            "S": [_join("S", "Profile", "one-to-one"), _join("S", "T")],
            "T": [],
            **others,
        },
        dimensions={"T": {"dataObject": "T"}, **(dimensions or {})},
        filters=(static,),
    )


def test_a_static_filter_holds_where_the_subquery_walks_a_one_to_one_backwards() -> None:
    """The model keeps S's w1. The returns reach T through A, B and E, or,
    nearer, through Profile and S, walking S's one-to-one join backwards: the
    subquery reads S, so the model's filter holds there. Reached against the
    joins' direction only, it was left out and the return of w2 counted (310
    for 110)."""
    model = _profile_model(
        returns=[_join("Returns", "Profile"), _join("Returns", "A")],
        others={"A": [_join("A", "B")], "B": [_join("B", "E")], "E": [_join("E", "T")]},
        static=_always("S", "w1"),
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE s AS SELECT * FROM (VALUES (1, 'w1', 1, 1), (2, 'w2', 2, 1))
      t(id, name, profile_id, t_id);
    CREATE TABLE t AS SELECT * FROM (VALUES (1, 't1')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, profile_id, amount);
    """
    assert _rows(model, setup, where=[_is("T", "t1")], measures=["Order Refunds"]) == [(110,)]


FAR_PROFILE_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE profile AS SELECT * FROM (VALUES (1, 'p1'), (2, 'p2')) t(id, name);
CREATE TABLE p0 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, profile_id);
CREATE TABLE s AS SELECT * FROM (VALUES (1, 1, 2), (2, 2, 1)) t(id, profile_id, t_id);
CREATE TABLE t AS SELECT * FROM (VALUES (1, 't1'), (2, 't2')) t(id, name);
CREATE TABLE e AS SELECT * FROM (VALUES (1, 'e1', 1), (2, 'e2', 2)) t(id, name, f_id);
CREATE TABLE f AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, t_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
  t(id, customers_id, profile_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, p0_id, e_id, amount);
"""


@pytest.mark.parametrize(
    "where",
    [
        [_is("T", "t1")],
        [_is("T", "t1"), _is("Profile.Profile Name", "p1")],
        [{"logic": "and", "filters": [_is("T", "t1"), _is("Profile.Profile Name", "p1")]}],
        [_is("T", "t1"), _is("Profile.Profile Name", "p1"), _is("E", "e1")],
        [
            {"logic": "and", "filters": [_is("T", "t1"), _is("E", "e1")]},
            _is("Profile.Profile Name", "p1"),
        ],
    ],
    ids=["alone", "repeated", "grouped", "three", "three-grouped"],
)
def test_a_static_filter_the_query_repeats_moves_no_route_in_the_subquery(
    where: list[dict[str, Any]],
) -> None:
    """The model keeps profile p1. The returns reach T through E and F;
    through S, from Profile, it is nearer only once Profile is a table the
    query names. Repeated by the query, the model's filter took the query's
    place in the subquery and moved T there: the return of t1 was lost (10
    for 110). It is joined after the rest, as the static filter it is."""
    model = _profile_model(
        returns=[_join("Returns", "P0"), _join("Returns", "E")],
        others={"P0": [_join("P0", "Profile")], "E": [_join("E", "F")], "F": [_join("F", "T")]},
        static=_always("Profile", "p1"),
        dimensions={"E": {"dataObject": "E"}},
    )
    assert _rows(model, FAR_PROFILE_SETUP, where=where, measures=["Order Refunds"]) == [(110,)]


def _labelled_returns_model(
    *, far: bool, orders_owner: bool, filters: list[dict[str, Any]]
) -> SemanticModel:
    """The returns' labels name an owner, the orders too where
    *orders_owner*; the returns reach an owner through X and Y as well where
    *far*, a longer way than the unnest."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers")]
            + ([_join("Orders", "Owners")] if orders_owner else []),
            "Returns": [_join("Returns", "Customers")] + ([_join("Returns", "X")] if far else []),
            "Owners": [],
            **({"X": [_join("X", "Y")], "Y": [_join("Y", "Owners")]} if far else {}),
        }
    )
    objects["Labels"] = {
        "nestedIn": {"dataObject": "Returns", "column": "Labels"},
        "columns": {"Labels Owners ID": {"code": "Owner", "abstractType": "int"}},
        "joins": [_join("Labels", "Owners")],
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": filters,
            "measures": {
                "Order Refunds": {
                    "aggregation": "sum",
                    "anchor": "Orders",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )
    assert SemanticValidator().validate(model) == []
    return model


LABELLED_RETURNS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE owners AS SELECT * FROM (VALUES (1, 'x')) t(id, name);
CREATE TABLE x AS SELECT * FROM (VALUES (1, 1)) t(id, y_id);
CREATE TABLE y AS SELECT * FROM (VALUES (1, 1)) t(id, owners_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
  t(id, customers_id, owners_id, amount);
CREATE TABLE returns
  (id INT, customers_id INT, x_id INT, amount INT, Labels STRUCT("Owner" INT)[]);
INSERT INTO returns VALUES (1, 1, 1, 100, [{'Owner': 1}, {'Owner': 1}]);
"""


@pytest.mark.parametrize("far", [False, True], ids=["unnest-only", "unnest-nearer"])
def test_a_static_filter_beyond_an_unnest_counts_no_return_twice(far: bool) -> None:
    """The orders and the returns' labels name an owner; the model keeps
    owner x. The subquery reached Owners by unnesting the labels, a row per
    label, and summed the return once per label of x (210 for 110). An
    unnest is no join that keeps a row one each. The returns may reach their
    owner through X and Y too: the subquery still takes the nearer unnest, so
    the route it takes decides, not one it could."""
    model = _labelled_returns_model(far=far, orders_owner=True, filters=[_relevant("Owners", "x")])
    assert _rows(model, LABELLED_RETURNS_SETUP, measures=["Order Refunds"]) == [(110,)]


def _compiled(model: SemanticModel, where: list[dict[str, Any]], *measures: str) -> Any:
    query = QueryObject.model_validate({"select": {"measures": list(measures)}, "where": where})
    return CompilationPipeline().compile(query, model, "duckdb")


@pytest.mark.parametrize("kind", ["relevant", "always", "query"])
def test_a_filter_only_the_subquery_reads_through_an_unnest_is_refused(kind: str) -> None:
    """The orders name no owner: a filter on Owners is the returns' alone,
    applied in their subquery, whose nearest way there unnests the labels.
    It summed the return once per label of x (210 for 110), as on main. The
    subquery cannot count each return once there, so it refuses the query
    (``FANOUT``), as it refuses a join repeating the returns' rows."""
    filters = {"relevant": [_relevant("Owners", "x")], "always": [_always("Owners", "x")]}
    model = _labelled_returns_model(far=True, orders_owner=False, filters=filters.get(kind, []))
    where = [_is("Owners.Owners Name", "x")] if kind == "query" else []
    with pytest.raises(FanoutError):
        _compiled(model, where, "Order Refunds")


def _tag_label_model() -> SemanticModel:
    """The bridged orders, with a column of Orders computed from its tag's
    name, and anchored measures filtered on it."""
    measure = {
        "aggregation": "sum",
        "anchor": "Orders",
        "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
        "resultType": "int",
    }

    def tagged(*names: str) -> dict[str, Any]:
        values = [{"dataType": "string", "valueString": name} for name in names]
        return {
            "column": {"dataObject": "Orders", "column": "Orders Tag"},
            "operator": "inlist",
            "values": values,
        }

    to_bridge = {
        "joinType": "many-to-many",
        "joinTo": "Bridge",
        "columnsFrom": ["Orders ID"],
        "columnsTo": ["Bridge Orders ID"],
    }
    return _anchored_model(
        orders=(to_bridge,),
        returns=[],
        others={
            "Bridge": [_join("Bridge", "Tag")],
            "Tag": [_join("Tag", "Country")],
            "Country": [],
        },
        columns={
            "Bridge": {"Bridge Orders ID": {"code": "orders_id", "abstractType": "int"}},
            "Orders": {
                "Orders Tag": {"expression": "{[Tag].[Tag Name]}", "abstractType": "string"}
            },
        },
        dimensions={"Country": {"dataObject": "Country"}},
        measures={
            "T1 Refunds": measure | {"filters": [tagged("t1")]},
            "T2 Refunds": measure | {"filters": [tagged("t2")]},
            "Tagged Refunds": measure | {"filters": [tagged("t1", "t2")]},
        },
    )


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Tagged Refunds"], ("c", 330)),
        (["T1 Refunds", "T2 Refunds"], ("c", 330, 330)),
        (["T1 Refunds", "T2 Refunds", "Refunds"], ("c", 330, 330, None)),
    ],
)
def test_a_measure_filter_on_a_computed_column_is_applied_before_deduplicating(
    measures: list[str], expected: tuple[Any, ...]
) -> None:
    """Order 1 has tags t1 and t2 of one country. The filter reads Orders' own
    column, computed from the tag's name: it reads Tag, so it is applied to
    the rows before they are deduplicated, as a filter on Tag is. Applied
    after, the tag's name kept a row per tag (660 for 330), and in a union of
    facts the first copy of the order counted for both (NULL for t2)."""
    rows = _rows(
        _tag_label_model(), BRIDGED_ORDERS_SETUP, dimensions=["Country"], measures=measures
    )
    assert [row for row in rows if row[0] == "c"] == [expected]


def _relevant(obj: str, value: str) -> dict[str, Any]:
    return {key: item for key, item in _always(obj, value).items() if key != "enforce"}


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("t_first", [False, True])
def test_a_static_filter_holds_where_another_one_walks_a_one_to_one_backwards(
    enforced: bool, t_first: bool
) -> None:
    """The model keeps S's w1 and T's t1; the orders reach both themselves.
    The returns reach T through A, B and E, or, nearer, through Profile and S,
    walking S's one-to-one join backwards: joining T for its static filter,
    the subquery reads S, so S's filter holds there too. Decided before T's
    filter was added, S's was left out and the return of w2 counted (310 for
    110)."""
    statics = [_always("S", "w1"), _always("T", "t1") if enforced else _relevant("T", "t1")]
    model = _anchored_model(
        orders=(_join("Orders", "Profile"), _join("Orders", "T")),
        returns=[_join("Returns", "Profile"), _join("Returns", "A")],
        others={
            "Profile": [],
            "S": [_join("S", "Profile", "one-to-one"), _join("S", "T")],
            "T": [],
            "A": [_join("A", "B")],
            "B": [_join("B", "E")],
            "E": [_join("E", "T")],
        },
        dimensions={"T": {"dataObject": "T"}},
        filters=tuple(reversed(statics) if t_first else statics),
    )
    assert SemanticValidator().validate(model) == []
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE s AS SELECT * FROM (VALUES (1, 'w1', 1, 1), (2, 'w2', 2, 1))
      t(id, name, profile_id, t_id);
    CREATE TABLE t AS SELECT * FROM (VALUES (1, 't1')) t(id, name);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 1)) t(id, b_id);
    CREATE TABLE b AS SELECT * FROM (VALUES (1, 1)) t(id, e_id);
    CREATE TABLE e AS SELECT * FROM (VALUES (1, 1)) t(id, t_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10))
      t(id, customers_id, profile_id, t_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 1, 200))
      t(id, customers_id, profile_id, a_id, amount);
    """
    assert _rows(model, setup, measures=["Order Refunds"]) == [(110,)]
    assert _rows(model, setup, where=[_is("T", "t1")], measures=["Order Refunds"]) == [(110,)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize(
    "where",
    [
        [_is("T", "t1")],
        [_is("T", "t1"), _is("Profile.Profile Name", "p1")],
        [_is("Profile.Profile Name", "p1"), _is("T", "t1")],
        [{"logic": "and", "filters": [_is("T", "t1"), _is("Profile.Profile Name", "p1")]}],
    ],
    ids=["alone", "repeated", "repeated-first", "grouped"],
)
def test_a_static_filter_only_the_conformed_fact_reaches_moves_no_route_when_repeated(
    where: list[dict[str, Any]], enforced: bool
) -> None:
    """As in ``test_a_static_filter_the_query_repeats_moves_no_route_in_the_
    subquery``, but the orders do not reach Profile: the model's filter is
    the returns' alone, moved into their subquery with the query's filters.
    Repeated by the query, it went there as a query filter and moved T's
    route through S (10 for 110). It goes as the static filter it repeats."""
    static = _always("Profile", "p1") if enforced else _relevant("Profile", "p1")
    model = _anchored_model(
        orders=(),
        returns=[_join("Returns", "P0"), _join("Returns", "E")],
        others={
            "P0": [_join("P0", "Profile")],
            "Profile": [],
            "S": [_join("S", "Profile", "one-to-one"), _join("S", "T")],
            "T": [],
            "E": [_join("E", "F")],
            "F": [_join("F", "T")],
        },
        dimensions={"T": {"dataObject": "T"}},
        filters=(static,),
    )
    assert _rows(model, FAR_PROFILE_SETUP, where=where, measures=["Order Refunds"]) == [(110,)]


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("always_first", [False, True])
def test_the_enforced_one_of_two_alike_static_filters_holds_whichever_comes_first(
    repeated: bool, always_first: bool
) -> None:
    """The model keeps the dates of d1 and policy p1, a column of Dates
    computed from Policy, twice: applied where relevant and enforced. The
    returns reach Dates through C, not Policy, so the subquery cannot apply
    it and the enforced one refuses the query. Repeated by the query, it was
    applied as the first one the model lists: listed first, the relevant one
    let the query run without it (310)."""
    relevant = {
        "dataObject": "Dates",
        "column": "Policy Label",
        "operator": "equals",
        "value": "d1p1",
    }
    statics = [relevant, {**relevant, "enforce": "always"}]
    model = _anchored_model(
        orders=(_join("Orders", "Dates"), _join("Orders", "Policy")),
        returns=[_join("Returns", "C")],
        others={"Dates": [], "Policy": [], "C": [_join("C", "Dates")]},
        columns={
            "Dates": {
                "Policy Label": {
                    "expression": "{[Dates].[Dates Name]} || {[Policy].[Policy Name]}",
                    "abstractType": "string",
                }
            }
        },
        dimensions={"C Date": {"dataObject": "Dates", "via": "C"}},
        filters=tuple(reversed(statics) if always_first else statics),
    )
    where = [_is("Dates.Policy Label", "d1p1")] if repeated else []
    with pytest.raises(ResolutionError) as raised:
        _compiled(model, where, "Order Refunds")
    assert "STATIC_FILTER_UNREACHABLE" in [e.code for e in raised.value.errors]


def _tagged_returns_model(statics: list[dict[str, Any]]) -> SemanticModel:
    """The returns reach their owner through W, walking the owner's one-to-one
    join to W backwards, and their tags through R1, R2 and R3 or, nearer, by
    unnesting their labels; a tag names an owner too. The orders reach their
    tag and its owner."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Tags")],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "W"),
                _join("Returns", "R1"),
            ],
            "W": [],
            "Owners": [_join("Owners", "W", "one-to-one")],
            "Tags": [_join("Tags", "Owners")],
            "R1": [_join("R1", "R2")],
            "R2": [_join("R2", "R3")],
            "R3": [_join("R3", "Tags")],
        }
    )
    objects["Return Labels"] = {
        "nestedIn": {"dataObject": "Returns", "column": "Labels"},
        "columns": {"Return Labels Tags ID": {"code": "Tag", "abstractType": "int"}},
        "joins": [_join("Return Labels", "Tags")],
    }
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": statics,
            "measures": {
                "Order Refunds": {
                    "aggregation": "sum",
                    "anchor": "Orders",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )


TAGGED_RETURNS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE w AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE owners AS SELECT * FROM (VALUES (1, 'x', 1), (2, 'y', 2)) t(id, name, w_id);
CREATE TABLE tags AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, owners_id);
CREATE TABLE r1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, r2_id);
CREATE TABLE r2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, r3_id);
CREATE TABLE r3 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, tags_id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
  t(id, customers_id, tags_id, amount);
CREATE TABLE returns
  (id INT, customers_id INT, w_id INT, r1_id INT, amount INT, Labels STRUCT("Tag" INT)[]);
INSERT INTO returns VALUES (1, 1, 1, 1, 100, [{'Tag': 1}]), (2, 1, 2, 2, 200, [{'Tag': 2}]);
"""


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize(
    "tagged", ["none", "after", "before", "repeated"], ids=lambda tagged: f"tags-{tagged}"
)
def test_a_static_filter_left_out_with_another_ones_route_is_tried_again(
    tagged: str, enforced: bool
) -> None:
    """The model keeps owner x; the return of y is out, 110. An always-true
    filter on Tags is nearest through the labels' unnest, and Owners is
    nearest from Tags then: the subquery left both out, its rows repeated,
    and counted the return of y (310). Without the one on Tags, the owner's
    is applied through W, one row each, and holds."""
    owner = _always("Owners", "x") if enforced else _relevant("Owners", "x")
    every_tag = {
        "dataObject": "Tags",
        "column": "Tags ID",
        "operator": "is_not_null",
        "enforce": "always",
    }
    statics = {
        "none": [owner],
        "after": [owner, every_tag],
        "before": [every_tag, owner],
        "repeated": [owner, every_tag],
    }[tagged]
    where = [_is("Owners.Owners Name", "x")] if tagged == "repeated" else []
    model = _tagged_returns_model(statics)
    rows = _rows(model, TAGGED_RETURNS_SETUP, where=where, measures=["Order Refunds"])
    assert rows == [(110,)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("orders_reach", [True, False], ids=["orders-reach", "returns-only"])
@pytest.mark.parametrize(
    "where",
    [
        [_is("T", "t1")],
        [_is("T", "t1"), {"field": "Profile.Profile Name", "op": "notblank"}],
        [{"field": "Profile.Profile Name", "op": "notblank"}, _is("T", "t1")],
        [
            {
                "logic": "and",
                "filters": [_is("T", "t1"), {"field": "Profile.Profile Name", "op": "notblank"}],
            }
        ],
    ],
    ids=["alone", "repeated", "repeated-first", "grouped"],
)
def test_a_notblank_static_filter_moves_no_route_when_repeated(
    where: list[dict[str, Any]], orders_reach: bool, enforced: bool
) -> None:
    """As in ``test_a_static_filter_only_the_conformed_fact_reaches_moves_no_
    route_when_repeated``, with a ``notblank`` filter on Profile: profile 2's
    name is blank. It is two conditions, and the query's copy was split
    before it was found to repeat the model's: it went into the subquery as
    two query filters and moved T's route through S (10 for 110)."""
    static: dict[str, Any] = {
        "dataObject": "Profile",
        "column": "Profile Name",
        "operator": "notblank",
    }
    if enforced:
        static["enforce"] = "always"
    model = _anchored_model(
        orders=(_join("Orders", "Profile"),) if orders_reach else (),
        returns=[_join("Returns", "P0"), _join("Returns", "E")],
        others={
            "P0": [_join("P0", "Profile")],
            "Profile": [],
            "S": [_join("S", "Profile", "one-to-one"), _join("S", "T")],
            "T": [],
            "E": [_join("E", "F")],
            "F": [_join("F", "T")],
        },
        dimensions={"T": {"dataObject": "T"}},
        filters=(static,),
    )
    setup = FAR_PROFILE_SETUP.replace("(2, 'p2')) t(id, name)", "(2, '')) t(id, name)")
    assert _rows(model, setup, where=where, measures=["Order Refunds"]) == [(110,)]


def _refunds_per(anchor: str) -> dict[str, Any]:
    return {
        "aggregation": "sum",
        "anchor": anchor,
        "expression": f"{{[{anchor}].[{anchor} Amount]}} + {{[Returns].[Returns Amount]}}",
        "resultType": "int",
    }


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Order Refunds"], [(110,)]),
        (["Shipment Refunds"], [(120,)]),
        (["Order Refunds", "Shipment Refunds"], [(110, 120)]),
        (["Shipment Refunds", "Order Refunds"], [(120, 110)]),
    ],
    ids=["orders", "shipments", "both", "both-reversed"],
)
def test_a_static_filter_holds_in_each_anchored_measures_subquery_together(
    measures: list[str], expected: list[tuple[int, ...]], repeated: bool, enforced: bool
) -> None:
    """The model keeps owner x; the orders and the returns reach an owner,
    the shipments do not. Asked together, the anchored measures are a union
    of the orders and the shipments: the filter is kept for the orders' leg
    and applied inside the shipments' subquery alone, and the orders'
    subquery summed the return of y as well (310 for 110)."""
    objects = _objects(
        {
            "Customers": [],
            "Owners": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Owners")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Owners")],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Owners", "x") if enforced else _relevant("Owners", "x")],
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Shipment Refunds": _refunds_per("Shipments"),
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE owners AS SELECT * FROM (VALUES (1, 'x'), (2, 'y')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, owners_id, amount);
    CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20)) t(id, customers_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, owners_id, amount);
    """
    where = [_is("Owners.Owners Name", "x")] if repeated else []
    assert _rows(model, setup, where=where, measures=measures) == expected


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize(
    "order",
    list(permutations(("dim", "ti", "owner"))),
    ids=lambda order: ",".join(order),
)
def test_a_static_filter_taken_out_with_another_ones_route_is_tried_again(
    order: tuple[str, ...], enforced: bool
) -> None:
    """The model keeps owner x, and every Dim and every Ti. The returns reach
    Ti through P1 and P2; from Dim, through A, the unnest of its items is
    nearer. Owners is nearest from Ti, and through W otherwise, walking the
    owner's one-to-one join backwards. Each filter alone holds one row each;
    added together, Ti is reached through Dim's items and Owners through Ti,
    and both filters were taken out for good: the return of y counted (310
    for 110). Tried again against Dim's filter, the owner's holds."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "Dim"),
                _join("Orders", "Ti"),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "W"),
                _join("Returns", "P1"),
                _join("Returns", "A"),
            ],
            "W": [],
            "Owners": [_join("Owners", "W", "one-to-one")],
            "Ti": [_join("Ti", "Owners")],
            "P1": [_join("P1", "P2")],
            "P2": [_join("P2", "Ti")],
            "A": [_join("A", "Dim")],
            "Dim": [],
        }
    )
    objects["Dim Items"] = {
        "nestedIn": {"dataObject": "Dim", "column": "Items"},
        "columns": {"Dim Items Ti ID": {"code": "Ti", "abstractType": "int"}},
        "joins": [_join("Dim Items", "Ti")],
    }
    every = {"operator": "is_not_null", "enforce": "always"}
    filters = {
        "dim": {"dataObject": "Dim", "column": "Dim ID", **every},
        "ti": {"dataObject": "Ti", "column": "Ti ID", **every},
        "owner": _always("Owners", "x") if enforced else _relevant("Owners", "x"),
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [filters[name] for name in order],
            "measures": {"Order Refunds": _refunds_per("Orders")},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE w AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE owners AS SELECT * FROM (VALUES (1, 'x', 1), (2, 'y', 2)) t(id, name, w_id);
    CREATE TABLE ti AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, owners_id);
    CREATE TABLE p1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, p2_id);
    CREATE TABLE p2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, ti_id);
    CREATE TABLE a AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dim_id);
    CREATE TABLE dim (id INT, Items STRUCT("Ti" INT)[]);
    INSERT INTO dim VALUES (1, [{'Ti': 1}, {'Ti': 1}]), (2, [{'Ti': 2}, {'Ti': 2}]);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10))
      t(id, customers_id, dim_id, ti_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 1, 100), (2, 1, 2, 2, 2, 200))
      t(id, customers_id, w_id, p1_id, a_id, amount);
    """
    assert _rows(model, setup, measures=["Order Refunds"]) == [(110,)]


def _static_filters_applied(
    tables: list[str],
    beneath: Callable[[str, set[str]], bool],
    monkeypatch: pytest.MonkeyPatch,
) -> set[str]:
    """The tables of the static filters a conformed subquery applies, one
    filter per table in *tables*' order, planned by a stand-in: a filter's
    table is reached one row each unless *beneath* says the other tables
    joined lead its route through an unnest."""

    def joined_once(
        ctx: Any, graph: Any, key: tuple[str, str], filters: list[ResolvedFilter]
    ) -> set[str]:
        ctx.result.conformed_filters[key] = filters
        joined = {str(wf.expression.table) for wf in filters}
        return {key[1]} | {table for table in joined if not beneath(table, joined)}

    monkeypatch.setattr(QueryResolver, "_joined_once", staticmethod(joined_once))
    ctx = SimpleNamespace(
        conformed_reach={"Order Refunds": {"Returns": set(tables)}},
        result=SimpleNamespace(conformed_filters={}, warnings=[]),
        errors=[],
    )
    graph = SimpleNamespace(own_reach=lambda fact, one_each=False: set(tables))
    statics = [
        (ResolvedFilter(ColumnRef("id", table), static=True, enforced=True), frozenset[str]())
        for table in tables
    ]
    QueryResolver._static_filters_in_conformed_facts(ctx, graph, statics)  # type: ignore[arg-type]
    assert ctx.errors == []
    applied = ctx.result.conformed_filters.get(("Order Refunds", "Returns"), [])
    return {str(wf.expression.table) for wf in applied}


def _two_route_changes(table: str, joined: set[str]) -> bool:
    """K1 pulls C1 through an unnest, and K2 pulls C2; C2 and K2 have a way
    there without one only from K1. D is reached from C1 or C2 where they
    are joined, and repeats their rows then."""
    if table == "C1":
        return "K1" in joined
    if table == "C2":
        return "K1" not in joined or "K2" in joined
    if table == "K2":
        return "K1" not in joined
    if table == "D":
        return any(
            source in joined and _two_route_changes(source, joined) for source in ("C1", "C2")
        )
    return False


@pytest.mark.parametrize("tables", list(permutations(["K1", "C1", "D", "C2", "K2"])), ids=",".join)
def test_a_static_filter_taken_out_twice_is_tried_again(
    tables: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each alone, K1, C1 and D hold one row each; added together, K1 pulls
    C1 and D with it. Against K1, C2 and K2 hold too; added with D, K2 pulls
    C2 and D with it. D was then taken out a second time and stayed out,
    though against K1 and K2 it holds: it is tried again as long as the
    filters added and those they join differ."""
    assert _static_filters_applied(tables, _two_route_changes, monkeypatch) == {"K1", "K2", "D"}


@pytest.mark.parametrize("tables", [["X", "Y"], ["Y", "X"]], ids=",".join)
def test_two_static_filters_pulling_each_other_are_both_left_out(
    tables: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each holds alone, and joined together each leads the other's route
    through an unnest. Added together a second time, both stay out, so the
    subquery is planned once."""
    pulled = _static_filters_applied(
        tables, lambda _table, joined: joined == {"X", "Y"}, monkeypatch
    )
    assert pulled == set()


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("by_return_date", [False, True], ids=["unfiltered", "return-date"])
@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Order Refunds"], [(110,)]),
        (["Shipment Refunds"], [(120,)]),
        (["Order Refunds", "Shipment Refunds"], [(110, 120)]),
    ],
    ids=["orders", "shipments", "both"],
)
def test_a_static_filter_holds_on_the_anchors_leg_whatever_role_the_query_filters(
    measures: list[str], expected: list[tuple[int, ...]], by_return_date: bool, enforced: bool
) -> None:
    """The model keeps d1; the orders and the returns have a date, the
    shipments none. Asked together, the anchored measures are a union of the
    orders and the shipments. Filtered by the returns' date, the static
    filter was read in that role, as the returns' alone: the orders' leg left
    it out and counted the order on d2 (360 for 110). It reads its table in
    whatever role the plan joins it, so the orders' leg applies it to their
    own date."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": {
                "Return Date": {
                    "dataObject": "Dates",
                    "column": "Dates Name",
                    "via": "Returns",
                    "resultType": "string",
                }
            },
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Shipment Refunds": _refunds_per("Shipments"),
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 1, 2, 150))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20)) t(id, customers_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, dates_id, amount);
    """
    where = [_is("Return Date", "d1")] if by_return_date else []
    assert _rows(model, setup, where=where, measures=measures) == expected


_DATE_ROLES = {
    "Order Date": {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "Orders",
        "resultType": "string",
    },
    "Return Date": {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "Returns",
        "resultType": "string",
    },
}


def _dated_objects(*, shipments: bool) -> dict[str, Any]:
    """The orders and the returns each have a date and a customer; the
    shipments, where there are any, a customer only."""
    return _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            **({"Shipments": [_join("Shipments", "Customers")]} if shipments else {}),
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )


DATED_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 1, 2, 50))
  t(id, customers_id, dates_id, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20)) t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
  t(id, customers_id, dates_id, amount);
"""


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("role", [None, "Return Date", "Order Date"])
def test_a_static_filter_holds_in_each_conformed_fact_whichever_role_the_query_filters(
    role: str | None, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer, both conformed. Filtered by one fact's date, the static
    filter was read in that role, as that fact's alone, and the other fact's
    subquery left it out: by the returns' date the order on d2 counted (160
    for 110), by the orders' the return on d2 (310)."""
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": _dated_objects(shipments=False),
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": _DATE_ROLES,
            "measures": {
                "Customer Net": {
                    "aggregation": "sum",
                    "anchor": "Customers",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )
    where = [_is(role, "d1")] if role else []
    assert _rows(model, DATED_SETUP, where=where, measures=["Customer Net"]) == [(110,)]


@pytest.mark.parametrize(
    ("static", "role", "expected"),
    [
        ("always", "Return Date", (10, 120)),
        ("always", "Order Date", (10, 120)),
        ("relevant", "Return Date", (10, 120)),
        ("relevant", "Order Date", (10, 120)),
        (None, "Return Date", (60, 120)),
        (None, "Order Date", (10, 320)),
    ],
)
def test_a_union_leg_applies_a_date_its_own_fact_reaches_whichever_role_the_query_filters(
    static: str | None, role: str, expected: tuple[int, int]
) -> None:
    """``Ordered`` sums the orders, ``Shipment Refunds`` the shipments and,
    conformed, the returns: a union of the orders and the shipments. The
    orders' leg reaches Dates. An enforced static filter on it was refused
    once the query filtered the returns' date, as if the orders could not
    reach it; filtered by the orders' date, the query was refused, though the
    orders' leg applies that filter and the shipments' is computed without it
    (``FILTER_NOT_APPLIED``)."""
    filters = {"always": [_always("Dates", "d1")], "relevant": [_relevant("Dates", "d1")]}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": _dated_objects(shipments=True),
            "filters": filters.get(str(static), []),
            "dimensions": _DATE_ROLES,
            "measures": {
                "Ordered": {
                    "columns": [{"dataObject": "Orders", "column": "Orders Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                },
                "Shipment Refunds": _refunds_per("Shipments"),
            },
        }
    )
    where = [_is(role, "d1")]
    measures = ["Ordered", "Shipment Refunds"]
    assert _rows(model, DATED_SETUP, where=where, measures=measures) == [expected]
    codes = [w.code for w in _compiled(model, where, "Ordered", "Shipment Refunds").warnings]
    assert "FILTER_NOT_APPLIED" in codes


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("role", [None, "Return Date", "Order Date"])
def test_each_conformed_fact_reads_its_own_date_for_a_static_filter_beside_a_role(
    role: str | None, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer, and the two share a profile, one to one. The order on d1
    and the return on d1 count: 410. Filtered by the returns' date, the
    orders' subquery took that way to Dates too, through the shared profile,
    and kept the order whose profile's return is on d1 (450); by the orders'
    date, the returns' subquery read the orders' date (210)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "Dates"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Dates"),
                _join("Returns", "Profile", "one-to-one"),
            ],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": _DATE_ROLES,
            "measures": {
                "Customer Net": {
                    "aggregation": "sum",
                    "anchor": "Customers",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10), (2, 1, 2, 2, 50))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 200), (2, 1, 1, 2, 400))
      t(id, customers_id, dates_id, profile_id, amount);
    """
    where = [_is(role, "d1")] if role else []
    assert _rows(model, setup, where=where, measures=["Customer Net"]) == [(410,)]


@pytest.mark.parametrize(
    "measures",
    [["Order Refunds"], ["Shipment Refunds"], ["Order Refunds", "Shipment Refunds"]],
    ids=["orders", "shipments", "both"],
)
def test_a_filter_reading_a_conformed_fact_and_the_anchors_side_is_refused_in_a_union(
    measures: list[str],
) -> None:
    """``Returns Amount = 100 OR Customers ID = 999`` reads the returns,
    which each anchored measure reaches only as per-customer totals, and the
    customers beside them: it is refused for either measure. Asked together,
    each leg was taken to read it natively, the returns being among the
    measure's sources, and it was left out of both: every return counted
    (310 and 320, with ``FILTER_NOT_APPLIED``). A leg reads its anchor's
    tables."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Shipment Refunds": _refunds_per("Shipments"),
            },
        }
    )
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    with pytest.raises(ResolutionError) as raised:
        _compiled(model, [{"logic": "or", "filters": either}], *measures)
    assert [e.code for e in raised.value.errors] == ["FILTER_ON_CONFORMED_OBJECT"]


def _secondary(source: str, target: str, path: str, column: str) -> dict[str, Any]:
    """A secondary join from *source* to *target*, named *path*, on *column*."""
    return {
        "joinType": "many-to-one",
        "joinTo": target,
        "columnsFrom": [column],
        "columnsTo": [f"{target} ID"],
        "secondary": True,
        "pathName": path,
    }


def _with_dated_path(objects: dict[str, Any], source: str, path: str, code: str) -> None:
    """Give *source* a second date, joined to Dates by the path *path*."""
    column = f"{source} {path} ID"
    objects[source]["columns"][column] = {"code": code, "abstractType": "int"}
    objects[source]["joins"].append(_secondary(source, "Dates", path, column))


_SHIP_PATH = {"source": "Returns", "target": "Dates", "pathName": "p_ship"}
_EXTRA_PATH = {"source": "Extras", "target": "Dates", "pathName": "p_ext"}


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize(
    "paths",
    [[_SHIP_PATH], [_SHIP_PATH, _EXTRA_PATH], [_EXTRA_PATH, _SHIP_PATH]],
    ids=["ship", "ship-extras", "extras-ship"],
)
def test_a_path_of_another_fact_moves_no_static_filter_in_a_subquery_with_several_named(
    paths: list[dict[str, str]], enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer, the two sharing a profile one to one, and the query names
    the returns' ship date. The order on d1 and the return shipped on d1
    count: 210. With a second path to Dates named, from Extras, the paths
    were one waypoint of two sources, kept whole: the orders' subquery took
    the returns' through the profile and kept the order whose profile's
    return shipped on d1 (250). Each source is kept or not on its own."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "Extras": [],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "Dates"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Dates"),
                _join("Returns", "Profile", "one-to-one"),
            ],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    _with_dated_path(objects, "Extras", "p_ext", "ext_date")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {
                "Customer Net": {
                    "aggregation": "sum",
                    "anchor": "Customers",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE extras AS SELECT * FROM (VALUES (1, 1)) t(id, ext_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 1, 200), (2, 1, 1, 2, 2, 400))
      t(id, customers_id, dates_id, ship_id, profile_id, amount);
    """
    assert _rows(model, setup, measures=["Customer Net"], paths=paths) == [(210,)]


@pytest.mark.parametrize("measure", ["Refunds", "Order Refunds"])
@pytest.mark.parametrize("with_extras", [False, True], ids=["extension", "extension-extras"])
def test_a_path_named_from_a_one_to_one_extension_of_the_conformed_fact_is_taken(
    measure: str, with_extras: bool
) -> None:
    """Each return has an extension, one to one, with a date of its own,
    joined by the path the query names. Filtered to d1 that way, the return
    of 200 counts, as ``Refunds`` on the returns shows. The anchored measure
    took the extension for another fact's, walked backwards to, and read the
    returns' own date (100), unless another path was named too."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Extras": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
            "ReturnExt": [_join("ReturnExt", "Returns", "one-to-one")],
        }
    )
    _with_dated_path(objects, "ReturnExt", "p_rx", "ext_date")
    _with_dated_path(objects, "Extras", "p_ext", "ext_date")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Refunds": {
                    "columns": [{"dataObject": "Returns", "column": "Returns Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                },
                "Order Refunds": _refunds_per("Orders"),
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE extras AS SELECT * FROM (VALUES (1, 1)) t(id, ext_date);
    CREATE TABLE returnext AS SELECT * FROM (VALUES (1, 1, 2), (2, 2, 1))
      t(id, returns_id, ext_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 0)) t(id, customers_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, dates_id, amount);
    """
    paths = [{"source": "ReturnExt", "target": "Dates", "pathName": "p_rx"}]
    paths += [_EXTRA_PATH] if with_extras else []
    where = [_is("Dates.Dates Name", "d1")]
    assert _rows(model, setup, where=where, measures=[measure], paths=paths) == [(200,)]


@pytest.mark.parametrize("enforced", [False, True], ids=["query-filter", "static-filter"])
@pytest.mark.parametrize(
    "beside", [None, "Refunds", "Eligible Refunds"], ids=["alone", "refunds", "eligible"]
)
def test_a_table_a_measure_filter_reads_is_no_fact_for_another_measures_named_path(
    beside: str | None, enforced: bool
) -> None:
    """Each return's eligibility has a date of its own, joined by the path
    the query names; filtered to d1 that way, the return of 200 counts.
    ``Eligible Refunds`` filters the returns by their eligibility. Asked
    beside it, the anchored measure took Eligibility, a table only that
    filter reads, for another fact, dropped the path and read the returns'
    own date (100 for 200)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Eligibility": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Dates"),
                _join("Returns", "Eligibility"),
            ],
        }
    )
    _with_dated_path(objects, "Eligibility", "p_el", "elig_date")
    refunds = {
        "columns": [{"dataObject": "Returns", "column": "Returns Amount"}],
        "aggregation": "sum",
        "resultType": "int",
    }
    eligible = {
        "column": {"dataObject": "Eligibility", "column": "Eligibility Name"},
        "operator": "equals",
        "values": [{"dataType": "string", "valueString": "yes"}],
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1")] if enforced else [],
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Refunds": refunds,
                "Eligible Refunds": {**refunds, "filters": [eligible]},
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE eligibility AS SELECT * FROM (VALUES (1, 'yes', 2), (2, 'yes', 1))
      t(id, name, elig_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 0)) t(id, customers_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
      t(id, customers_id, dates_id, eligibility_id, amount);
    """
    measures = ["Order Refunds", *([beside] if beside else [])]
    paths = [{"source": "Eligibility", "target": "Dates", "pathName": "p_el"}]
    where = [] if enforced else [_is("Dates.Dates Name", "d1")]
    rows = _rows(model, setup, where=where, measures=measures, paths=paths)
    assert rows == [(200,) * len(measures)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("ship", [False, True], ids=["no-path", "ship-path"])
def test_another_facts_named_join_is_no_shorter_way_for_a_subquery(
    ship: bool, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer, the two sharing a profile one to one. The orders reach
    their date through O1, O2 and O3; the returns through R1 and R2, or,
    named by the query, by their ship date directly, the same date. That
    join made the way through the profile and Returns the orders' nearest,
    and their subquery kept the order whose profile's return is on d1 (250
    for 210). It is the returns' join, not there for the orders to take."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "O1": [_join("O1", "O2")],
            "O2": [_join("O2", "O3")],
            "O3": [_join("O3", "Dates")],
            "R1": [_join("R1", "R2")],
            "R2": [_join("R2", "Dates")],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "O1"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "R1"),
                _join("Returns", "Profile", "one-to-one"),
            ],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {
                "Customer Net": {
                    "aggregation": "sum",
                    "anchor": "Customers",
                    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
                    "resultType": "int",
                }
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE o1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o2_id);
    CREATE TABLE o2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o3_id);
    CREATE TABLE o3 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE r1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, r2_id);
    CREATE TABLE r2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, o1_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 1, 200), (2, 1, 2, 2, 2, 400))
      t(id, customers_id, r1_id, ship_id, profile_id, amount);
    """
    paths = [_SHIP_PATH] if ship else []
    assert _rows(model, setup, measures=["Customer Net"], paths=paths) == [(210,)]


def _eligible_returns_model(
    *, returns_date: bool, beside: dict[str, Any], enforced: bool
) -> SemanticModel:
    """The returns' eligibility has a date of its own, joined by the path
    ``p_el``; the returns have one too where *returns_date*. ``Order Refunds``
    conforms the returns; *beside* adds measures."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Eligibility": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [
                _join("Returns", "Customers"),
                *([_join("Returns", "Dates")] if returns_date else []),
                _join("Returns", "Eligibility"),
            ],
        }
    )
    _with_dated_path(objects, "Eligibility", "p_el", "elig_date")
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1")] if enforced else [],
            "measures": {"Order Refunds": _refunds_per("Orders"), **beside},
        }
    )


ELIGIBLE_RETURNS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE eligibility AS SELECT * FROM (VALUES (1, 'yes', 2), (2, 'yes', 1))
  t(id, name, elig_date);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 0)) t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, dates_id, eligibility_id, amount);
"""
_ELIGIBILITY_PATH = [{"source": "Eligibility", "target": "Dates", "pathName": "p_el"}]


@pytest.mark.parametrize("enforced", [False, True], ids=["query-filter", "static-filter"])
@pytest.mark.parametrize("counted", [False, True], ids=["alone", "eligibility-counted"])
def test_a_named_route_through_a_table_another_measure_counts_stays_the_subquerys(
    counted: bool, enforced: bool
) -> None:
    """The returns reach Dates only through their eligibility, by the path
    the query names; on d1 that way, the return of 200 counts. Counted by
    ``Eligibility Count`` beside, Eligibility was taken for another fact: the
    subquery dropped the path but kept the filter on Dates, which it no
    longer joined (a binder error). The returns join it forwards, as a lookup
    of their own."""
    model = _eligible_returns_model(returns_date=False, beside={}, enforced=enforced)
    measures = ["Order Refunds", *(["Eligibility Count"] if counted else [])]
    where = [] if enforced else [_is("Dates.Dates Name", "d1")]
    rows = _rows(
        model, ELIGIBLE_RETURNS_SETUP, where=where, measures=measures, paths=_ELIGIBILITY_PATH
    )
    assert rows == [(200, 1) if counted else (200,)]


_REFUNDS = {
    "columns": [{"dataObject": "Returns", "column": "Returns Amount"}],
    "aggregation": "sum",
    "resultType": "int",
}
_ELIGIBLE_BY_FILTER = {
    **_REFUNDS,
    "filters": [
        {
            "column": {"dataObject": "Eligibility", "column": "Eligibility Name"},
            "operator": "equals",
            "values": [{"dataType": "string", "valueString": "yes"}],
        }
    ],
}
_ELIGIBLE_BY_CASE = {
    "expression": (
        "CASE WHEN {[Eligibility].[Eligibility Name]} = 'yes' "
        "THEN {[Returns].[Returns Amount]} ELSE 0 END"
    ),
    "aggregation": "sum",
    "resultType": "int",
}


@pytest.mark.parametrize("enforced", [False, True], ids=["query-filter", "static-filter"])
@pytest.mark.parametrize("first", [True, False], ids=["anchored-first", "eligible-first"])
@pytest.mark.parametrize(
    "eligible", [_ELIGIBLE_BY_FILTER, _ELIGIBLE_BY_CASE], ids=["by-filter", "by-case"]
)
def test_a_lookup_a_measures_case_reads_is_no_fact_for_another_measures_path(
    eligible: dict[str, Any], first: bool, enforced: bool
) -> None:
    """``Eligible Refunds`` reads the returns' eligibility, in its filters or
    in a ``CASE``. Read in the ``CASE``, Eligibility was taken for a fact the
    measure aggregates, and the anchored measure beside dropped the path
    named from it and read the returns' own date (100 for 200). A measure
    aggregates the objects none of the others it reads joins to: the
    returns."""
    model = _eligible_returns_model(
        returns_date=True, beside={"Eligible Refunds": eligible}, enforced=enforced
    )
    measures = ["Order Refunds", "Eligible Refunds"]
    measures = measures if first else measures[::-1]
    where = [] if enforced else [_is("Dates.Dates Name", "d1")]
    rows = _rows(
        model, ELIGIBLE_RETURNS_SETUP, where=where, measures=measures, paths=_ELIGIBILITY_PATH
    )
    assert rows == [(200, 200)]


_CUSTOMER_NET = {
    "aggregation": "sum",
    "anchor": "Customers",
    "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
    "resultType": "int",
}


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("named", [None, "via", "path"])
def test_a_static_filter_reads_no_fact_a_mapping_leads_to(
    named: str | None, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer. The orders have a profile, one to one, and a mapping, one
    to one onto profiles, names a return. Filtered by the returns' date, or
    with their ship date named, the orders' subquery walked the mapping
    backwards from the profile and on to Returns, and read the returns' date
    for its static filter (250 for 210): only the last step was looked at,
    and it led forwards. A route that walked a join backwards ends at another
    fact."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "Dates"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Mapping": [_join("Mapping", "Profile", "one-to-one"), _join("Mapping", "Returns")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    if named == "path":
        _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    roles = {"Return Date": _DATE_ROLES["Return Date"]} if named == "via" else {}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": roles,
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE mapping AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, profile_id, returns_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 200), (2, 1, 2, 2, 400))
      t(id, customers_id, dates_id, ship_id, amount);
    """
    where = [_is("Return Date", "d1")] if named == "via" else []
    paths = [_SHIP_PATH] if named == "path" else []
    assert _rows(model, setup, where=where, measures=["Customer Net"], paths=paths) == [(210,)]


@pytest.mark.parametrize("enforced", [False, True], ids=["query-filter", "static-filter"])
@pytest.mark.parametrize("beside", [None, "count", "filter", "case"])
def test_a_one_to_one_extension_another_measure_counts_stays_the_facts_own(
    beside: str | None, enforced: bool
) -> None:
    """Each return's eligibility joins it one to one and has a date of its
    own, joined by the path the query names; on d1 that way, the return of
    200 counts. Counted by ``Eligibility Count``, or read in a ``CASE`` of
    ``Eligible Refunds``, the eligibility was another fact to the anchored
    measure's subquery, which dropped the path and read the returns' own date
    (100 for 200). An extension of the fact is its own."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
            "Eligibility": [_join("Eligibility", "Returns", "one-to-one")],
        }
    )
    _with_dated_path(objects, "Eligibility", "p_el", "elig_date")
    eligible = {"filter": _ELIGIBLE_BY_FILTER, "case": _ELIGIBLE_BY_CASE}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1")] if enforced else [],
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                **({"Eligible Refunds": eligible[beside]} if beside in eligible else {}),
            },
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE eligibility AS SELECT * FROM (VALUES (1, 'yes', 1, 2), (2, 'yes', 2, 1))
      t(id, name, returns_id, elig_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 0)) t(id, customers_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, dates_id, amount);
    """
    second = {
        "count": "Eligibility Count",
        "filter": "Eligible Refunds",
        "case": "Eligible Refunds",
    }
    measures = ["Order Refunds", *([second[beside]] if beside else [])]
    where = [] if enforced else [_is("Dates.Dates Name", "d1")]
    rows = _rows(model, setup, where=where, measures=measures, paths=_ELIGIBILITY_PATH)
    assert rows == [{None: (200,), "count": (200, 1)}.get(beside, (200, 200))]


@pytest.mark.parametrize("enforced", [True, False])
def test_a_subquery_takes_no_nearer_way_through_another_fact(enforced: bool) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer, the two sharing a profile one to one. The orders reach
    their date through O1, O2 and O3; the returns theirs directly. With no
    role or path named, the way through the profile and Returns was the
    orders' nearest, and their subquery kept the order whose profile's
    return is on d1 (250 for 210). It joins only what the orders reach on
    their own."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "O1": [_join("O1", "O2")],
            "O2": [_join("O2", "O3")],
            "O3": [_join("O3", "Dates")],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "O1"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Dates"),
                _join("Returns", "Profile", "one-to-one"),
            ],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE o1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o2_id);
    CREATE TABLE o2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o3_id);
    CREATE TABLE o3 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, o1_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 200), (2, 1, 2, 2, 400))
      t(id, customers_id, dates_id, profile_id, amount);
    """
    assert _rows(model, setup, measures=["Customer Net"]) == [(210,)]


def _refunds_anchored_at(anchor: str) -> dict[str, Any]:
    return {
        "aggregation": "sum",
        "anchor": anchor,
        "expression": "{[Orders].[Orders Amount]} + {[Returns].[Returns Amount]}",
        "resultType": "int",
    }


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("anchor", ["Orders", "Customers"])
@pytest.mark.parametrize("by_order_date", [False, True], ids=["unfiltered", "order-date"])
def test_a_role_a_fact_reaches_only_through_an_unnest_is_not_its_own(
    by_order_date: bool, anchor: str, enforced: bool
) -> None:
    """The model keeps d1. The orders reach their date through OrderDay; the
    returns have a date of their own, and their labels, an array, name an
    OrderDay. Filtered by the orders' date, the returns' subquery took that
    role, through the unnest, as its own: its static filter then read the
    date there, a row per label, and was left to the anchor's rows (310 for
    110), or, anchored at the customers, refused (``FANOUT``). A role is a
    fact's own only by joins that keep its rows one each."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "OrderDay": [_join("OrderDay", "Dates")],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "OrderDay")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    objects["Return Labels"] = {
        "nestedIn": {"dataObject": "Returns", "column": "Labels"},
        "columns": {"Return Labels OrderDay ID": {"code": "Od", "abstractType": "int"}},
        "joins": [_join("Return Labels", "OrderDay")],
    }
    order_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "OrderDay",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": {"Order Date": order_date},
            "measures": {"Net": _refunds_anchored_at(anchor)},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orderday AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, orderday_id, amount);
    CREATE TABLE returns
      (id INT, customers_id INT, dates_id INT, amount INT, Labels STRUCT("Od" INT)[]);
    INSERT INTO returns VALUES (1, 1, 1, 100, [{'Od': 1}]), (2, 1, 2, 200, [{'Od': 1}]);
    """
    where = [_is("Order Date", "d1")] if by_order_date else []
    assert _rows(model, setup, where=where, measures=["Net"]) == [(110,)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("counted", [False, True], ids=["alone", "details-counted"])
@pytest.mark.parametrize("named", [None, "via", "path"])
def test_another_facts_lookup_reached_through_a_shared_table_is_not_a_subquerys(
    named: str | None, counted: bool, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer. The orders have a date and a profile, one to one; the
    returns' date is their details', and the details map onto profiles one
    to one. Filtered by the returns' date or with its path named, the orders'
    subquery walked the details backwards from the profile and read the
    returns' date for its static filter (250 for 210), unless ``Details
    Count`` made the details a fact. A route that walked a join backwards
    enters no other fact's lookup either."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "Dates"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Details": [_join("Details", "Profile", "one-to-one"), _join("Details", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Details")],
        }
    )
    if named == "path":
        _with_dated_path(objects, "Details", "p_ship", "ship_id")
    return_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "Details",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": {"Return Date": return_date} if named == "via" else {},
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE details AS SELECT * FROM (VALUES (1, 1, 1, 1), (2, 2, 2, 2))
      t(id, profile_id, dates_id, ship_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, dates_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 200), (2, 1, 2, 400))
      t(id, customers_id, details_id, amount);
    """
    where = [_is("Return Date", "d1")] if named == "via" else []
    paths = [{"source": "Details", "target": "Dates", "pathName": "p_ship"}]
    measures = ["Customer Net", *(["Details Count"] if counted else [])]
    rows = _rows(
        model, setup, where=where, measures=measures, paths=paths if named == "path" else []
    )
    assert rows == [(210, 1) if counted else (210,)]


@pytest.mark.parametrize("measure", ["Refunds", "Order Refunds"])
@pytest.mark.parametrize("named", ["path", "via"])
def test_a_filter_through_the_conformed_facts_extension_is_placed_in_its_subquery(
    named: str, measure: str
) -> None:
    """The orders and the returns each have a date; each return's extension,
    one to one, has one of its own, which the query filters to d1 by a named
    path or a role: the return of 200 counts, as ``Refunds`` shows. Placing
    the filter, the anchored measure took the extension for no table of the
    returns' and applied it to the orders (300), or found the role
    unreachable (``UNREACHABLE_REQUIRED_OBJECT``)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
            "ReturnExt": [_join("ReturnExt", "Returns", "one-to-one")],
        }
    )
    if named == "path":
        _with_dated_path(objects, "ReturnExt", "p_rx", "ext_date")
    else:
        objects["ReturnExt"]["columns"]["ReturnExt Dates ID"] = {
            "code": "ext_date",
            "abstractType": "int",
        }
        objects["ReturnExt"]["joins"].append(_join("ReturnExt", "Dates"))
    ext_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "ReturnExt",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "dimensions": {"Ext Date": ext_date} if named == "via" else {},
            "measures": {"Order Refunds": _refunds_per("Orders"), "Refunds": _REFUNDS},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE returnext AS SELECT * FROM (VALUES (1, 1, 2), (2, 2, 1))
      t(id, returns_id, ext_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 0))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, dates_id, amount);
    """
    if named == "via":
        where, paths = [_is("Ext Date", "d1")], []
    else:
        where = [_is("Dates.Dates Name", "d1")]
        paths = [{"source": "ReturnExt", "target": "Dates", "pathName": "p_rx"}]
    assert _rows(model, setup, where=where, measures=[measure], paths=paths) == [(200,)]


@pytest.mark.parametrize("kind", ["query", "always", "relevant"])
@pytest.mark.parametrize("by_date", [False, True], ids=["total", "by-date"])
def test_a_date_both_facts_reach_through_extensions_filters_the_anchor_too(
    by_date: bool, kind: str
) -> None:
    """The orders and the returns each reach their date through an extension,
    one to one. Filtered to d1, the order on d1 and its customer's return on
    d1 count: 110. The anchor's extension was not counted as the anchor's, so
    Dates looked like the returns' alone and the filter left the orders
    unfiltered (160); grouped by the date, it held."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers")],
            "OrderExt": [_join("OrderExt", "Orders", "one-to-one"), _join("OrderExt", "Dates")],
            "Returns": [_join("Returns", "Customers")],
            "ReturnExt": [
                _join("ReturnExt", "Returns", "one-to-one"),
                _join("ReturnExt", "Dates"),
            ],
        }
    )
    statics = {"always": [_always("Dates", "d1")], "relevant": [_relevant("Dates", "d1")]}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": statics.get(kind, []),
            "dimensions": {
                "Date": {"dataObject": "Dates", "column": "Dates Name", "resultType": "string"}
            },
            "measures": {"Order Refunds": _refunds_per("Orders")},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 10), (2, 2, 50))
      t(id, customers_id, amount);
    CREATE TABLE orderext AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, orders_id, dates_id);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200))
      t(id, customers_id, amount);
    CREATE TABLE returnext AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, returns_id, dates_id);
    """
    where = [_is("Dates.Dates Name", "d1")] if kind == "query" else []
    dims = ["Date"] if by_date else []
    rows = _rows(model, setup, where=where, measures=["Order Refunds"], dimensions=dims)
    assert rows == ([("d1", 110)] if by_date else [(110,)])


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("named", [None, "via", "path"])
def test_another_facts_role_through_a_bridge_is_not_the_subquerys(
    named: str | None, enforced: bool
) -> None:
    """The model keeps d1. The orders reach their date through OrderDay; the
    returns have one of their own, and reach an OrderDay too, through a
    many-to-many bridge. Filtered by the orders' date, or with its path
    named, the returns' subquery took that role through the bridge, which
    repeats their rows, and its static filter was left to the anchor's rows
    (310 for 110)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "OrderDay": [_join("OrderDay", "Dates")],
            "Bridge": [_join("Bridge", "OrderDay")],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "OrderDay")],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Dates"),
                _join("Returns", "Bridge", "many-to-many"),
            ],
        }
    )
    if named == "path":
        _with_dated_path(objects, "OrderDay", "p_od", "od_date")
    order_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "OrderDay",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": {"Order Date": order_date} if named == "via" else {},
            "measures": {"Order Refunds": _refunds_per("Orders")},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orderday AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2)) t(id, dates_id, od_date);
    CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1), (1, 1)) t(id, orderday_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, orderday_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 1, 200))
      t(id, customers_id, dates_id, bridge_id, amount);
    """
    where = [_is("Order Date", "d1")] if named == "via" else []
    paths = [{"source": "OrderDay", "target": "Dates", "pathName": "p_od"}]
    rows = _rows(
        model,
        setup,
        where=where,
        measures=["Order Refunds"],
        paths=paths if named == "path" else [],
    )
    assert rows == [(110,)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("anchor", ["Orders", "Customers"])
def test_a_static_filter_holds_on_the_date_of_the_conformed_facts_extension(
    anchor: str, enforced: bool
) -> None:
    """The model keeps d1. The orders have a date; the returns' date is their
    extension's, one to one. Anchored at the orders, the returns' subquery
    looked for the static filter's table by forward joins only, found none
    and summed every return (310 for 110), where anchored at the customers it
    held."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers")],
            "ReturnExt": [
                _join("ReturnExt", "Returns", "one-to-one"),
                _join("ReturnExt", "Dates"),
            ],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {"Net": _refunds_anchored_at(anchor)},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 100), (2, 1, 200))
      t(id, customers_id, amount);
    CREATE TABLE returnext AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, returns_id, dates_id);
    """
    assert _rows(model, setup, measures=["Net"]) == [(110,)]


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("counted", [False, True], ids=["alone", "details-counted"])
def test_another_facts_extension_is_no_nearer_way_for_a_subquery(
    counted: bool, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer. The orders reach their date through O1, O2 and O3, and have
    a profile, one to one; the returns' details, one to one onto both the
    returns and the profiles, hold the returns' date. The way through the
    profile and the details was the orders' nearest, and their subquery kept
    the order whose profile's return is on d1 (250 for 210), unless
    ``Details Count`` made the details a fact."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "O1": [_join("O1", "O2")],
            "O2": [_join("O2", "O3")],
            "O3": [_join("O3", "Dates")],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "O1"),
                _join("Orders", "Profile", "one-to-one"),
            ],
            "Details": [
                _join("Details", "Profile", "one-to-one"),
                _join("Details", "Returns", "one-to-one"),
                _join("Details", "Dates"),
            ],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE o1 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o2_id);
    CREATE TABLE o2 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, o3_id);
    CREATE TABLE o3 AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, dates_id);
    CREATE TABLE details AS SELECT * FROM (VALUES (1, 1, 1, 1), (2, 2, 2, 2))
      t(id, profile_id, returns_id, dates_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 2, 10), (2, 1, 2, 1, 50))
      t(id, customers_id, o1_id, profile_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 200), (2, 1, 400))
      t(id, customers_id, amount);
    """
    measures = ["Customer Net", *(["Details Count"] if counted else [])]
    assert _rows(model, setup, measures=measures) == [(210, 1) if counted else (210,)]


@pytest.mark.parametrize("kind", ["query", "measure", "always", "relevant"])
def test_a_filter_on_a_fact_joined_one_to_one_to_the_anchor_holds_in_its_subquery(
    kind: str,
) -> None:
    """``Customer Net`` sums the orders and the returns per customer; each
    customer has one order, one to one. Filtered to order o1, the orders'
    subquery keeps it, and both customers' returns count: 310. The orders
    were taken for an extension of the anchor, the filter was applied to the
    customers, and customer 2's return dropped out (110)."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers", "one-to-one")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    on_o1 = {"dataObject": "Orders", "column": "Orders Name", "operator": "equals", "value": "o1"}
    measure = dict(_CUSTOMER_NET)
    if kind == "measure":
        measure["filters"] = [
            {
                "column": {"dataObject": "Orders", "column": "Orders Name"},
                "operator": "equals",
                "values": [{"dataType": "string", "valueString": "o1"}],
            }
        ]
    statics = {"always": [{**on_o1, "enforce": "always"}], "relevant": [on_o1]}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": statics.get(kind, []),
            "measures": {"Customer Net": measure},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 'o1', 10), (2, 2, 'o2', 0))
      t(id, customers_id, name, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 100), (2, 2, 200))
      t(id, customers_id, amount);
    """
    where = [_is("Orders.Orders Name", "o1")] if kind == "query" else []
    assert _rows(model, setup, where=where, measures=["Customer Net"]) == [(310,)]


@pytest.mark.parametrize("enforced", [True, False])
def test_a_static_filter_reaches_subqueries_of_facts_joined_one_to_one_to_the_anchor(
    enforced: bool,
) -> None:
    """The model keeps d1; each customer has one order and one return, both
    one to one, the return on d2. With nothing only a conformed fact reaches,
    the static filters were not taken into the subqueries, and the return
    counted (110 for 10)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers", "one-to-one"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers", "one-to-one"), _join("Returns", "Dates")],
        }
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 100))
      t(id, customers_id, dates_id, amount);
    """
    assert _rows(model, setup, measures=["Customer Net"]) == [(10,)]


def _bridged_order_days(
    *, returns_date: bool, order_day_date: bool, path: bool = True
) -> dict[str, Any]:
    """The orders reach their date through OrderDay, by a join or only by the
    path ``p_od`` (declared where *path*); the returns reach an OrderDay
    through a many-to-many bridge, and have a date of their own where
    *returns_date*."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "OrderDay": [_join("OrderDay", "Dates")] if order_day_date else [],
            "Bridge": [_join("Bridge", "OrderDay")],
            "Orders": [
                _join("Orders", "Customers"),
                _join("Orders", "OrderDay"),
                *([] if order_day_date else [_join("Orders", "Dates")]),
            ],
            "Returns": [
                _join("Returns", "Customers"),
                *([_join("Returns", "Dates")] if returns_date else []),
                _join("Returns", "Bridge", "many-to-many"),
            ],
        }
    )
    if path:
        _with_dated_path(objects, "OrderDay", "p_od", "od_date")
    return objects


_ORDER_DAY_PATH = [{"source": "OrderDay", "target": "Dates", "pathName": "p_od"}]


@pytest.mark.parametrize("named", ["via", "path"])
def test_an_order_date_filter_through_a_bridge_stays_out_of_the_returns_subquery(
    named: str,
) -> None:
    """``Customer Net`` sums the orders and the returns per customer. Filtered
    by the orders' date, through OrderDay, the order on d1 and every return
    count: 310. The returns reach an OrderDay too, through a bridge: the
    filter was placed in their subquery, whose plan does not take that way,
    and it read their own date there (110)."""
    objects = _bridged_order_days(returns_date=True, order_day_date=True, path=named == "path")
    order_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "OrderDay",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "dimensions": {"Order Date": order_date} if named == "via" else {},
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orderday AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2)) t(id, dates_id, od_date);
    CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1)) t(id, orderday_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, orderday_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 1, 200))
      t(id, customers_id, dates_id, bridge_id, amount);
    """
    if named == "via":
        where, paths = [_is("Order Date", "d1")], []
    else:
        where, paths = [_is("Dates.Dates Name", "d1")], _ORDER_DAY_PATH
    assert _rows(model, setup, where=where, measures=["Customer Net"], paths=paths) == [(310,)]


@pytest.mark.parametrize("kind", ["query", "always", "relevant"])
def test_a_filter_a_subquery_reaches_only_by_another_facts_path_is_not_placed_there(
    kind: str,
) -> None:
    """``Customer Net`` sums the orders and the returns per customer. The
    returns reach Dates only through a bridge, an OrderDay and the orders'
    named path from it. A filter on Dates was placed in their subquery, whose
    plan leaves that path out, and the SQL read a table it never joined (a
    binder error). It is placed where the plan joins its table: the orders'
    subquery. A static filter the returns cannot apply is refused where
    enforced, else named (``STATIC_FILTER_NOT_APPLIED``)."""
    objects = _bridged_order_days(returns_date=False, order_day_date=False)
    statics = {"always": [_always("Dates", "d1")], "relevant": [_relevant("Dates", "d1")]}
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": statics.get(kind, []),
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orderday AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, od_date);
    CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1)) t(id, orderday_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10))
      t(id, customers_id, orderday_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 1, 200))
      t(id, customers_id, bridge_id, amount);
    """
    where = [_is("Dates.Dates Name", "d1")] if kind == "query" else []
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Customer Net"]},
            "where": where,
            "usePathNames": _ORDER_DAY_PATH,
        }
    )
    if kind == "always":
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(query, model, "duckdb")
        assert [e.code for e in raised.value.errors] == ["STATIC_FILTER_UNREACHABLE"]
        return
    result = CompilationPipeline().compile(query, model, "duckdb")
    if kind == "relevant":
        assert "STATIC_FILTER_NOT_APPLIED" in [w.code for w in result.warnings]
    con = duckdb.connect()
    con.execute(setup)
    assert con.execute(result.sql).fetchall() == [(310,)]


def test_a_measure_filter_a_subquery_reaches_only_by_another_facts_path_is_refused() -> None:
    """``Customer Net`` keeps the dates of d1 by its own filter. The returns
    reach Dates only through a bridge, an OrderDay and the orders' named path
    from it. The filter was placed in their subquery, whose plan leaves that
    path out, and the SQL read a table it never joined (a binder error)."""
    objects = _bridged_order_days(returns_date=False, order_day_date=False)
    on_d1 = {
        "column": {"dataObject": "Dates", "column": "Dates Name"},
        "operator": "equals",
        "values": [{"dataType": "string", "valueString": "d1"}],
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {"Customer Net": {**_CUSTOMER_NET, "filters": [on_d1]}},
        }
    )
    query = QueryObject.model_validate(
        {"select": {"measures": ["Customer Net"]}, "usePathNames": _ORDER_DAY_PATH}
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["UNREACHABLE_FILTER_OBJECT"]


@pytest.mark.parametrize("anchor", ["Customers", "Orders"])
def test_an_unrelated_named_path_beside_a_facts_own_changes_nothing(anchor: str) -> None:
    """The query names the returns' ship date, and filters Dates to d1. A
    second path to Dates, from Extras, which nothing joins, made the
    waypoint one of two sources, which was taken for no conformed fact's:
    the filter moved, and the totals changed (110 or 310 for 160 or 260)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Extras": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    _with_dated_path(objects, "Extras", "p_ext", "ext_date")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {"Net": _refunds_anchored_at(anchor)},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE extras AS SELECT * FROM (VALUES (1, 1)) t(id, ext_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 1, 2, 50))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 100), (2, 1, 1, 2, 200))
      t(id, customers_id, dates_id, ship_id, amount);
    """
    where = [_is("Dates.Dates Name", "d1")]
    answers = [
        _rows(model, setup, where=where, measures=["Net"], paths=paths)
        for paths in ([_SHIP_PATH], [_SHIP_PATH, _EXTRA_PATH], [_EXTRA_PATH, _SHIP_PATH])
    ]
    assert answers[1:] == answers[:1] * 2
    assert answers[0] == ([(160,)] if anchor == "Customers" else [(260,)])


@pytest.mark.parametrize("enforced", [True, False])
@pytest.mark.parametrize("named", ["via", "path"])
def test_a_static_filter_repeated_in_another_facts_role_holds_on_the_facts_own_date(
    named: str, enforced: bool
) -> None:
    """The model keeps d1; ``Customer Net`` sums the orders and the returns
    per customer. The query filters the orders' date, through OrderDay, and
    repeats the model's d1. The returns reach an OrderDay through a bridge,
    not a role of theirs: the repeated filter, taken in that role, made the
    static filter look unreachable for them (``STATIC_FILTER_UNREACHABLE``,
    or a ``STATIC_FILTER_NOT_APPLIED`` warning), though their subquery
    applies it to their own date."""
    objects = _bridged_order_days(returns_date=True, order_day_date=True, path=named == "path")
    order_date = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "via": "OrderDay",
        "resultType": "string",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_always("Dates", "d1") if enforced else _relevant("Dates", "d1")],
            "dimensions": {"Order Date": order_date} if named == "via" else {},
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orderday AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2)) t(id, dates_id, od_date);
    CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1)) t(id, orderday_id);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10))
      t(id, customers_id, orderday_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 1, 200))
      t(id, customers_id, dates_id, bridge_id, amount);
    """
    repeat = [_is("Dates.Dates Name", "d1")]
    where = [_is("Order Date", "d1"), *repeat] if named == "via" else repeat
    paths = _ORDER_DAY_PATH if named == "path" else []
    query = QueryObject.model_validate(
        {"select": {"measures": ["Customer Net"]}, "where": where, "usePathNames": paths}
    )
    result = CompilationPipeline().compile(query, model, "duckdb")
    assert "STATIC_FILTER_NOT_APPLIED" not in [w.code for w in result.warnings]
    con = duckdb.connect()
    con.execute(setup)
    assert con.execute(result.sql).fetchall() == [(110,)]


@pytest.mark.parametrize("grouped", [False, True], ids=["filtered", "grouped"])
def test_named_paths_on_both_facts_each_read_their_own(grouped: bool) -> None:
    """The orders and the returns each have a second date, and the query
    names both paths to it. Read as the returns' role alone, the filter left
    the orders unfiltered (260); taken for neither's, it filtered the orders
    alone (310). Each fact reads its own path: the order and the return on
    'ok' count, 110."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    _with_dated_path(objects, "Orders", "p_o", "od")
    _with_dated_path(objects, "Returns", "p_r", "rd")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "dimensions": {
                "Date": {"dataObject": "Dates", "column": "Dates Name", "resultType": "string"}
            },
            "measures": {"Net": _refunds_anchored_at("Orders")},
        }
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'ok'), (2, 'bad')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 2, 1, 10), (2, 1, 1, 2, 50))
      t(id, customers_id, dates_id, od, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 100), (2, 1, 1, 2, 200))
      t(id, customers_id, dates_id, rd, amount);
    """
    paths = [
        {"source": "Orders", "target": "Dates", "pathName": "p_o"},
        {"source": "Returns", "target": "Dates", "pathName": "p_r"},
    ]
    if grouped:
        rows = _rows(model, setup, measures=["Net"], dimensions=["Date"], paths=paths)
        assert rows == [("bad", 350), ("ok", 310)]
    else:
        where = [_is("Date", "ok")]
        assert _rows(model, setup, where=where, measures=["Net"], paths=paths) == [(110,)]


@pytest.mark.parametrize("ship_first", [True, False])
def test_two_named_paths_of_one_conformed_fact_are_a_tie(ship_first: bool) -> None:
    """The returns reach a second date by their ship path, and a third by
    their extension's; the orders have a date of their own. Each path named
    alone gives its answer; named together, the filter fell back to the
    orders and returned neither (310). Two of the returns' own are a tie."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
            "ReturnExt": [_join("ReturnExt", "Returns", "one-to-one")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    _with_dated_path(objects, "ReturnExt", "p_rx", "ext_date")
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {"Net": _refunds_anchored_at("Orders")},
        }
    )
    ship = _SHIP_PATH
    extension = {"source": "ReturnExt", "target": "Dates", "pathName": "p_rx"}
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Net"]},
            "where": [_is("Dates.Dates Name", "d1")],
            "usePathNames": [ship, extension] if ship_first else [extension, ship],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == ["AMBIGUOUS_JOIN_PATH"]


@pytest.mark.parametrize(
    ("kind", "code"),
    [
        ("query", "FILTER_ON_CONFORMED_OBJECT"),
        ("measure", "UNREACHABLE_FILTER_OBJECT"),
        ("always", "STATIC_FILTER_UNREACHABLE"),
    ],
)
def test_a_filter_through_a_path_its_plan_drops_is_refused_not_written(
    kind: str, code: str
) -> None:
    """Eligibility joins a return one to one only by a secondary join, which
    the query names. From the returns, it is reached only through that join's
    own target, so their subquery's plan drops it, as a plan from the returns
    does; the filter on Eligibility was placed there all the same, and the
    SQL read a table it never joined (a binder error)."""
    objects = _objects(
        {
            "Customers": [],
            "Eligibility": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    objects["Eligibility"]["columns"]["Eligibility Returns ID"] = {
        "code": "returns_id",
        "abstractType": "int",
    }
    objects["Eligibility"]["joins"].append(
        {
            "joinType": "one-to-one",
            "joinTo": "Returns",
            "columnsFrom": ["Eligibility Returns ID"],
            "columnsTo": ["Returns ID"],
            "secondary": True,
            "pathName": "p_el",
        }
    )
    on_yes = {
        "dataObject": "Eligibility",
        "column": "Eligibility Name",
        "operator": "equals",
        "value": "yes",
    }
    measure = _refunds_per("Orders")
    if kind == "measure":
        measure["filters"] = [
            {
                "column": {"dataObject": "Eligibility", "column": "Eligibility Name"},
                "operator": "equals",
                "values": [{"dataType": "string", "valueString": "yes"}],
            }
        ]
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [{**on_yes, "enforce": "always"}] if kind == "always" else [],
            "measures": {"Order Refunds": measure},
        }
    )
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Order Refunds"]},
            "where": [_is("Eligibility.Eligibility Name", "yes")] if kind == "query" else [],
            "usePathNames": [{"source": "Eligibility", "target": "Returns", "pathName": "p_el"}],
        }
    )
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(query, model, "duckdb")
    assert [e.code for e in raised.value.errors] == [code]


def _outcome(model: SemanticModel, setup: str, query: dict[str, Any]) -> Any:
    """The rows a query returns, or the codes it is refused with."""
    try:
        result = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    except ResolutionError as refused:
        return [e.code for e in refused.errors]
    con = duckdb.connect()
    con.execute(setup)
    return con.execute(result.sql).fetchall()


@pytest.mark.parametrize(
    ("anchor", "shared", "expected"),
    [
        ("Customers", True, [(110,)]),
        ("Orders", True, [(110,)]),
        ("Customers", False, ["AMBIGUOUS_JOIN_PATH"]),
        ("Orders", False, ["AMBIGUOUS_JOIN_PATH"]),
    ],
)
def test_a_lookups_name_decides_no_route(anchor: str, shared: bool, expected: Any) -> None:
    """The returns name their ship path to Dates; a lookup they reach through
    a many-to-many bridge names one too, and the orders reach it as well where
    *shared*. Of the two sources, the alphabetically first was taken for the
    returns' role, so renaming the lookup alone, from Fulfillment to
    Shipping, changed the totals (310 or 160 for 110). The routes each
    subquery takes decide: the orders read their lookup's path, the returns
    their own, whatever the anchor; one only the returns reach is a tie of
    theirs, refused whatever it is called, as a query on the returns refuses
    it."""
    outcomes = []
    for name in ("Fulfillment", "Shipping"):
        objects = _objects(
            {
                "Customers": [],
                "Dates": [],
                name: [],
                "Bridge": [_join("Bridge", name)],
                "Orders": [
                    _join("Orders", "Customers"),
                    _join("Orders", "Dates"),
                    *([_join("Orders", name)] if shared else []),
                ],
                "Returns": [
                    _join("Returns", "Customers"),
                    _join("Returns", "Dates"),
                    _join("Returns", "Bridge", "many-to-many"),
                ],
            }
        )
        _with_dated_path(objects, "Returns", "p_ship", "ship_id")
        _with_dated_path(objects, name, "p_l", "l_date")
        model = _yaml_model(
            {
                "version": "1.0",
                "dataObjects": objects,
                "measures": {"Net": _refunds_anchored_at(anchor)},
            }
        )
        low = name.lower()
        orders = (
            "(VALUES (1, 1, 1, 1, 10), (2, 1, 2, 2, 50))"
            f" t(id, customers_id, dates_id, {low}_id, amount)"
            if shared
            else "(VALUES (1, 1, 1, 10), (2, 1, 2, 50)) t(id, customers_id, dates_id, amount)"
        )
        setup = f"""
        CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
        CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
        CREATE TABLE {low} AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, l_date);
        CREATE TABLE bridge AS SELECT * FROM (VALUES (1, 1)) t(id, {low}_id);
        CREATE TABLE orders AS SELECT * FROM {orders};
        CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 1, 100), (2, 1, 2, 2, 1, 200))
          t(id, customers_id, dates_id, ship_id, bridge_id, amount);
        """
        query = {
            "select": {"measures": ["Net"]},
            "where": [_is("Dates.Dates Name", "d1")],
            "usePathNames": [_SHIP_PATH, {"source": name, "target": "Dates", "pathName": "p_l"}],
        }
        outcomes.append(_outcome(model, setup, query))
    assert outcomes == [expected] * 2


def test_an_unrelated_path_beside_a_fact_joined_one_to_one_to_the_anchor_changes_nothing() -> None:
    """``Customer Net`` sums the orders and the returns per customer, each
    customer one return, one to one. The query names the returns' ship date.
    A second path to Dates from Extras, which nothing joins, took the returns
    for the customers' own extension and moved the filter (110 for 160)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Extras": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers", "one-to-one"), _join("Returns", "Dates")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    _with_dated_path(objects, "Extras", "p_ext", "ext_date")
    model = _yaml_model(
        {"version": "1.0", "dataObjects": objects, "measures": {"Customer Net": _CUSTOMER_NET}}
    )
    setup = """
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE extras AS SELECT * FROM (VALUES (1, 1)) t(id, ext_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 2, 2, 50))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 100), (2, 2, 1, 2, 200))
      t(id, customers_id, dates_id, ship_id, amount);
    """
    where = [_is("Dates.Dates Name", "d1")]
    for paths in ([_SHIP_PATH], [_SHIP_PATH, _EXTRA_PATH], [_EXTRA_PATH, _SHIP_PATH]):
        rows = _rows(model, setup, where=where, measures=["Customer Net"], paths=paths)
        assert rows == [(160,)], paths


@pytest.mark.parametrize("name", ["Eligibility", "ZEligibility"])
def test_a_path_the_plan_drops_decides_nothing_by_its_name(name: str) -> None:
    """The query names the returns' ship date, and a date of an extension of
    theirs joined only by a secondary join, which their plan drops: it is
    reached only through that join's own target. The dropped source still
    counted, and its name decided whether the filter was refused or placed
    (``FILTER_ON_CONFORMED_OBJECT`` for 160)."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            name: [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Dates")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    objects[name]["columns"][f"{name} Returns ID"] = {"code": "returns_id", "abstractType": "int"}
    objects[name]["joins"].append(
        {
            "joinType": "one-to-one",
            "joinTo": "Returns",
            "columnsFrom": [f"{name} Returns ID"],
            "columnsTo": ["Returns ID"],
            "secondary": True,
            "pathName": "p_x",
        }
    )
    _with_dated_path(objects, name, "p_xd", "x_date")
    model = _yaml_model(
        {"version": "1.0", "dataObjects": objects, "measures": {"Customer Net": _CUSTOMER_NET}}
    )
    setup = f"""
    CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE {name.lower()} AS SELECT * FROM (VALUES (1, 1, 1)) t(id, returns_id, x_date);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 2, 2, 50))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 100), (2, 2, 1, 2, 200))
      t(id, customers_id, dates_id, ship_id, amount);
    """
    paths = [
        _SHIP_PATH,
        {"source": name, "target": "Returns", "pathName": "p_x"},
        {"source": name, "target": "Dates", "pathName": "p_xd"},
    ]
    where = [_is("Dates.Dates Name", "d1")]
    assert _rows(model, setup, where=where, measures=["Customer Net"], paths=paths) == [(160,)]


def _dated_customer_facts() -> dict[str, Any]:
    """The customers have a date of their own; the orders and the returns
    each have a second one, by a named path, and share a profile with a date
    named by a path too; a return's extension, one to one, has one more."""
    objects = _objects(
        {
            "Customers": [_join("Customers", "Dates")],
            "Dates": [],
            "Extras": [],
            "Profile": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Profile")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Profile")],
            "ReturnExt": [_join("ReturnExt", "Returns", "one-to-one")],
        }
    )
    for source, path, code in (
        ("Orders", "p_o", "od"),
        ("Returns", "p_r", "rd"),
        ("ReturnExt", "p_x", "x_date"),
        ("Profile", "p_prof", "pdate"),
        ("Extras", "p_ext", "ext_date"),
    ):
        _with_dated_path(objects, source, path, code)
    return objects


DATED_CUSTOMER_FACTS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1, 1)) t(id, dates_id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE extras AS SELECT * FROM (VALUES (1, 1)) t(id, ext_date);
CREATE TABLE profile AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, pdate);
CREATE TABLE returnext AS SELECT * FROM (VALUES (1, 1, 2), (2, 2, 1)) t(id, returns_id, x_date);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10), (2, 1, 2, 2, 2000))
  t(id, customers_id, od, profile_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, rd, profile_id, amount);
"""


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["p_prof"], [(110,)]),
        (["p_prof", "p_ext"], [(110,)]),
        (["p_ext", "p_prof"], [(110,)]),
        (["p_o", "p_r"], [(110,)]),
        (["p_r", "p_o"], [(110,)]),
        (["p_o", "p_r", "p_x"], ["AMBIGUOUS_JOIN_PATH"]),
        (["p_x", "p_o", "p_r"], ["AMBIGUOUS_JOIN_PATH"]),
    ],
    ids=lambda case: (
        "+".join(case)
        if isinstance(case, list) and isinstance(case[0], str) and case[0].startswith("p_")
        else None
    ),
)
def test_named_paths_of_several_conformed_facts_each_filter_their_own(
    paths: list[str], expected: Any
) -> None:
    """``Customer Net`` sums the orders and the returns per customer, whose
    own date the query does not name. With paths named that two conformed
    facts take (their shared profile's, beside an unrelated one, or each its
    own), the filter was taken for no fact's role and moved to the customers,
    leaving both subqueries unfiltered (2310 for 110); with a third, the
    returns' second, their tie went unnoticed. Each fact reads the paths it
    takes, and two of one fact's are a tie."""
    sources = {
        "p_o": "Orders",
        "p_r": "Returns",
        "p_x": "ReturnExt",
        "p_prof": "Profile",
        "p_ext": "Extras",
    }
    model = _yaml_model(
        {
            "version": "1.0",
            "dataObjects": _dated_customer_facts(),
            "measures": {"Customer Net": _CUSTOMER_NET},
        }
    )
    query = {
        "select": {"measures": ["Customer Net"]},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": [
            {"source": sources[path], "target": "Dates", "pathName": path} for path in paths
        ],
    }
    assert _outcome(model, DATED_CUSTOMER_FACTS_SETUP, query) == expected


def _eligible_orders(*, orders_dated: bool = False, **measures: Any) -> SemanticModel:
    """The orders and the returns of a customer, the returns with a ship date
    by the path p_ship; Eligibility, joined to the orders only by the
    secondary one-to-one join p_e, has a date by the path p_ed. Where
    *orders_dated*, the orders have a date of their own."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Eligibility": [],
            "Orders": [
                _join("Orders", "Customers"),
                *([_join("Orders", "Dates")] if orders_dated else []),
            ],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    objects["Eligibility"]["columns"]["Eligibility Orders ID"] = {
        "code": "orders_id",
        "abstractType": "int",
    }
    objects["Eligibility"]["joins"].append(
        {
            "joinType": "one-to-one",
            "joinTo": "Orders",
            "columnsFrom": ["Eligibility Orders ID"],
            "columnsTo": ["Orders ID"],
            "secondary": True,
            "pathName": "p_e",
        }
    )
    _with_dated_path(objects, "Eligibility", "p_ed", "e_date")
    return _yaml_model({"version": "1.0", "dataObjects": objects, "measures": measures})


def _eligible_orders_setup(*, orders_dated: bool = False) -> str:
    orders = (
        "(VALUES (1, 1, 1, 10), (2, 1, 2, 50)) t(id, customers_id, dates_id, amount)"
        if orders_dated
        else "(VALUES (1, 1, 10), (2, 1, 50)) t(id, customers_id, amount)"
    )
    return f"""
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE eligibility AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, orders_id, e_date);
    CREATE TABLE orders AS SELECT * FROM {orders};
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, ship_id, amount);
    """


_ELIGIBLE_ORDERS_PATHS = [
    _SHIP_PATH,
    {"source": "Eligibility", "target": "Orders", "pathName": "p_e"},
    {"source": "Eligibility", "target": "Dates", "pathName": "p_ed"},
]


def test_a_path_the_anchors_plan_drops_moves_no_filter_onto_it() -> None:
    """The query names the returns' ship date, and a date of Eligibility,
    joined to the orders, the anchor, only by a secondary one-to-one join,
    which the orders' plan drops: it is reached only through that join's own
    target. Counted for the orders all the same, it took the filter onto
    them (110 for 260): the returns are filtered, the orders not."""
    model = _eligible_orders(Net=_refunds_anchored_at("Orders"))
    where = [_is("Dates.Dates Name", "d1")]
    rows = _rows(
        model,
        _eligible_orders_setup(),
        where=where,
        measures=["Net"],
        paths=_ELIGIBLE_ORDERS_PATHS,
    )
    assert rows == [(260,)]


def _three_facts_model() -> SemanticModel:
    """The orders, the shipments and the returns of a customer, each with a
    second date by a path of its own; the orders and the returns share a
    profile, whose date is named by a path too."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Profile": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Profile")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Profile")],
        }
    )
    for source, path, code in (
        ("Orders", "p_o", "od"),
        ("Returns", "p_r", "rd"),
        ("Shipments", "p_s", "sd"),
        ("Profile", "p_prof", "pdate"),
    ):
        _with_dated_path(objects, source, path, code)
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Customer Total": _CUSTOMER_NET,
                "Shipped": {
                    "columns": [{"dataObject": "Shipments", "column": "Shipments Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                },
            },
        }
    )


THREE_FACTS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE profile AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, pdate);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 1, 10), (2, 1, 2, 2, 50))
  t(id, customers_id, od, profile_id, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 1, 20), (2, 1, 2, 70))
  t(id, customers_id, sd, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, rd, profile_id, amount);
"""


def _paths_to_dates(*names: str) -> list[dict[str, str]]:
    sources = {"p_o": "Orders", "p_r": "Returns", "p_s": "Shipments", "p_prof": "Profile"}
    return [{"source": sources[name], "target": "Dates", "pathName": name} for name in names]


def _three_facts_outcome(measures: list[str], paths: list[dict[str, str]]) -> Any:
    query = {
        "select": {"measures": measures},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": paths,
    }
    return _outcome(_three_facts_model(), THREE_FACTS_SETUP, query)


@pytest.mark.parametrize("named", [("p_o", "p_r"), ("p_o", "p_r", "p_s")], ids="+".join)
@pytest.mark.parametrize(
    "measures",
    [["Order Refunds", "Customer Total"], ["Customer Total", "Order Refunds"]],
    ids=["refunds-first", "total-first"],
)
def test_an_anchored_measure_keeps_its_filter_beside_another(
    measures: list[str], named: tuple[str, ...]
) -> None:
    """The query names each fact's own date path. ``Order Refunds`` and
    ``Customer Total`` are 110 each alone. Asked together, a union of the
    orders and the customers, the filter went into the orders' subquery for
    the returns but not on the orders' own leg, through their path: the
    order on d2 counted (260 for 110)."""
    for alone in measures:
        assert _three_facts_outcome([alone], _paths_to_dates(*named)) == [(110,)]
    assert _three_facts_outcome(measures, _paths_to_dates(*named)) == [(110, 110)]


def test_a_union_legs_own_named_path_holds_beside_an_anchored_measure() -> None:
    """``Shipped`` sums the shipments, 20 on d1 by their own path. Beside
    ``Customer Total``, its leg was checked against the paths the conformed
    facts take only, and computed without the filter (90, with a
    ``FILTER_NOT_APPLIED`` warning)."""
    paths = _paths_to_dates("p_o", "p_r", "p_s")
    assert _three_facts_outcome(["Shipped"], paths) == [(20,)]
    model = _three_facts_model()
    query = QueryObject.model_validate(
        {
            "select": {"measures": ["Shipped", "Customer Total"]},
            "where": [_is("Dates.Dates Name", "d1")],
            "usePathNames": paths,
        }
    )
    result = CompilationPipeline().compile(query, model, "duckdb")
    assert "FILTER_NOT_APPLIED" not in [w.code for w in result.warnings]
    con = duckdb.connect()
    con.execute(THREE_FACTS_SETUP)
    assert con.execute(result.sql).fetchall() == [(20, 110)]


@pytest.mark.parametrize("named", [("p_r", "p_prof"), ("p_prof", "p_r")], ids="+".join)
@pytest.mark.parametrize("measure", ["Order Refunds", "Customer Total"])
def test_a_shared_lookups_path_beside_a_facts_own_is_a_tie(
    measure: str, named: tuple[str, ...]
) -> None:
    """The query names the returns' own date path and their profile's, which
    the orders share. Both are ways the returns' subquery takes: a tie. With
    the orders as the anchor, the shared profile was taken for no way of the
    returns', and they were left unfiltered (310)."""
    assert _three_facts_outcome([measure], _paths_to_dates(*named)) == ["AMBIGUOUS_JOIN_PATH"]


@pytest.mark.parametrize("named", [("p_prof",), ("p_prof", "p_s"), ("p_s", "p_prof")], ids="+".join)
def test_a_shared_lookups_path_alone_is_the_anchors(named: tuple[str, ...]) -> None:
    """The query names the date path of the profile the orders, the anchor of
    ``Order Refunds``, share with the returns. It is the anchor's role, as a
    filter on the profile itself is: the orders are filtered, the returns'
    per-customer total not (310). An unused shipment path beside it, or
    ``Customer Total`` beside it, whose anchor reaches no profile, took the
    profile's path for the returns' own (110)."""
    profile_named = [_is("Profile.Profile Name", "d1")]
    setup = THREE_FACTS_SETUP.replace(
        "(VALUES (1, 1), (2, 2)) t(id, pdate)",
        "(VALUES (1, 1, 'd1'), (2, 2, 'd2')) t(id, pdate, name)",
    )
    query = {"select": {"measures": ["Order Refunds"]}, "where": profile_named}
    assert _outcome(_three_facts_model(), setup, query) == [(310,)]
    paths = _paths_to_dates(*named)
    assert _three_facts_outcome(["Order Refunds"], paths) == [(310,)]
    assert _three_facts_outcome(["Customer Total"], paths) == [(110,)]
    assert _three_facts_outcome(["Order Refunds", "Customer Total"], paths) == [(310, 110)]
    assert _three_facts_outcome(["Customer Total", "Order Refunds"], paths) == [(110, 310)]


_REFUNDS = {
    "columns": [{"dataObject": "Returns", "column": "Returns Amount"}],
    "aggregation": "sum",
    "resultType": "int",
}


def _warned_rows(model: SemanticModel, setup: str, query: dict[str, Any]) -> Any:
    """The rows a query returns, with the codes of the filters it warns of."""
    result = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    con = duckdb.connect()
    con.execute(setup)
    warned = sorted({w.code for w in result.warnings} & {"FILTER_NOT_APPLIED"})
    return con.execute(result.sql).fetchall(), warned


@pytest.mark.parametrize("orders_dated", [False, True], ids=["undated", "orders-dated"])
@pytest.mark.parametrize(
    "measures", [["Order Refunds", "Refunds"], ["Refunds", "Order Refunds"]], ids=["first", "last"]
)
def test_a_union_leg_takes_no_path_its_plan_drops(measures: list[str], orders_dated: bool) -> None:
    """The query names the returns' ship date and Eligibility's date, which
    the orders' plan drops (``test_a_path_the_anchors_plan_drops_moves_no_filter_onto_it``):
    ``Order Refunds`` is 260 alone, its orders unfiltered. Beside ``Refunds``,
    a union, the orders' leg counted the dropped path as its own and read the
    filter itself: on the orders' own date where they have one (110), else
    with a false ``FILTER_NOT_APPLIED`` warning."""
    model = _eligible_orders(
        orders_dated=orders_dated, **{"Order Refunds": _refunds_per("Orders"), "Refunds": _REFUNDS}
    )
    setup = _eligible_orders_setup(orders_dated=orders_dated)
    query = {
        "select": {"measures": ["Order Refunds"]},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": _ELIGIBLE_ORDERS_PATHS,
    }
    assert _warned_rows(model, setup, query) == ([(260,)], [])
    totals = {"Order Refunds": 260, "Refunds": 100}
    query["select"] = {"measures": measures}
    assert _warned_rows(model, setup, query) == ([tuple(totals[m] for m in measures)], [])


def _returns_one_to_one(*, customers_dated: bool = False, enforced: bool = False) -> SemanticModel:
    """``Customer Total`` sums the orders and the returns per customer, each
    customer one return, one to one; the returns have a ship date by the path
    p_ship. Where *customers_dated*, the customers have a date of their own;
    where *enforced*, the model keeps d1."""
    objects = _objects(
        {
            "Customers": [_join("Customers", "Dates")] if customers_dated else [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            "Returns": [_join("Returns", "Customers", "one-to-one"), _join("Returns", "Dates")],
        }
    )
    _with_dated_path(objects, "Returns", "p_ship", "ship_id")
    keep_d1 = {
        "dataObject": "Dates",
        "column": "Dates Name",
        "operator": "equals",
        "value": "d1",
        "enforce": "always",
    }
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [keep_d1] if enforced else [],
            "measures": {"Customer Total": _CUSTOMER_NET, "Refunds": _REFUNDS},
        }
    )


def _returns_one_to_one_setup(*, customers_dated: bool = False) -> str:
    customers = (
        "(VALUES (1, 1), (2, 2)) t(id, dates_id)" if customers_dated else "(VALUES (1), (2)) t(id)"
    )
    return f"""
    CREATE TABLE customers AS SELECT * FROM {customers};
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 2, 2, 50))
      t(id, customers_id, dates_id, amount);
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 2, 1, 100), (2, 2, 1, 2, 200))
      t(id, customers_id, dates_id, ship_id, amount);
    """


@pytest.mark.parametrize("customers_dated", [False, True], ids=["undated", "customers-dated"])
@pytest.mark.parametrize(
    "measures",
    [["Customer Total", "Refunds"], ["Refunds", "Customer Total"]],
    ids=["first", "last"],
)
def test_a_union_leg_reads_no_filter_through_a_fact_joined_one_to_one(
    measures: list[str], customers_dated: bool
) -> None:
    """The query names the returns' ship date. ``Customer Total`` is 160
    alone: its subquery on the returns, joined to the customers one to one,
    applies the filter, the orders' does not. Beside ``Refunds``, the
    customers' leg counted the returns as its own extension and read the
    filter itself: on the customers' own date where they have one (110),
    else with a false ``FILTER_NOT_APPLIED`` warning."""
    model = _returns_one_to_one(customers_dated=customers_dated)
    setup = _returns_one_to_one_setup(customers_dated=customers_dated)
    query = {
        "select": {"measures": ["Customer Total"]},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": [_SHIP_PATH],
    }
    assert _warned_rows(model, setup, query) == ([(160,)], [])
    totals = {"Customer Total": 160, "Refunds": 100}
    query["select"] = {"measures": measures}
    assert _warned_rows(model, setup, query) == ([tuple(totals[m] for m in measures)], [])


@pytest.mark.parametrize(
    "measures", [["Customer Total"], ["Customer Total", "Refunds"], ["Refunds", "Customer Total"]]
)
def test_an_enforced_filter_holds_beside_a_fact_joined_one_to_one(measures: list[str]) -> None:
    """The model keeps d1; no path is named. ``Customer Total`` is 210: the
    order and the return on d1. Beside ``Refunds``, the customers' leg
    counted the returns, joined one to one, as its own, and was refused for
    a date it cannot join (``STATIC_FILTER_UNREACHABLE``)."""
    model = _returns_one_to_one(enforced=True)
    totals = {"Customer Total": 210, "Refunds": 200}
    query = {"select": {"measures": measures}}
    expected = [tuple(totals[m] for m in measures)]
    assert _outcome(model, _returns_one_to_one_setup(), query) == expected


def _returns_profile(*, eligibility: bool, orders_dated: bool) -> SemanticModel:
    """``Order Refunds`` sums the orders and the returns per customer; the
    returns have a profile, with a date by the path p_prof. Where
    *eligibility*, an Eligibility joins the profile and, by the secondary
    one-to-one join p_e, the orders; where *orders_dated*, the orders have a
    date of their own."""
    joins: dict[str, list[dict[str, Any]]] = {
        "Customers": [],
        "Dates": [],
        "Profile": [],
        "Orders": [
            _join("Orders", "Customers"),
            *([_join("Orders", "Dates")] if orders_dated else []),
        ],
        "Returns": [_join("Returns", "Customers"), _join("Returns", "Profile")],
    }
    if eligibility:
        joins["Eligibility"] = [_join("Eligibility", "Profile")]
    objects = _objects(joins)
    _with_dated_path(objects, "Profile", "p_prof", "pdate")
    if eligibility:
        objects["Eligibility"]["columns"]["Eligibility Orders ID"] = {
            "code": "orders_id",
            "abstractType": "int",
        }
        objects["Eligibility"]["joins"].append(
            {
                "joinType": "one-to-one",
                "joinTo": "Orders",
                "columnsFrom": ["Eligibility Orders ID"],
                "columnsTo": ["Orders ID"],
                "secondary": True,
                "pathName": "p_e",
            }
        )
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {"Order Refunds": _refunds_per("Orders"), "Refunds": _REFUNDS},
        }
    )


def _returns_profile_setup(*, orders_dated: bool) -> str:
    orders = (
        "(VALUES (1, 1, 1, 10), (2, 1, 2, 50)) t(id, customers_id, dates_id, amount)"
        if orders_dated
        else "(VALUES (1, 1, 10), (2, 1, 50)) t(id, customers_id, amount)"
    )
    return f"""
    CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
    CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
    CREATE TABLE profile AS SELECT * FROM (VALUES (1, 1), (2, 2)) t(id, pdate);
    CREATE TABLE eligibility AS SELECT * FROM (VALUES (1, 1, 1), (2, 2, 2))
      t(id, orders_id, profile_id);
    CREATE TABLE orders AS SELECT * FROM {orders};
    CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
      t(id, customers_id, profile_id, amount);
    """


@pytest.mark.parametrize("orders_dated", [False, True], ids=["undated", "orders-dated"])
@pytest.mark.parametrize(
    "measures", [["Order Refunds"], ["Order Refunds", "Refunds"], ["Refunds", "Order Refunds"]]
)
def test_a_path_back_into_the_anchor_shares_no_lookup(
    measures: list[str], orders_dated: bool
) -> None:
    """The query names the date path of the returns' profile: the returns are
    filtered, the orders, which reach no profile, not (260). Eligibility
    joins the profile and the orders, by a secondary join the orders' plan
    drops: it leads back into the orders. Named too, it still counted as the
    orders' way to the profile, which became a lookup they share: the returns
    went unfiltered (310), or the filter was refused
    (``UNREACHABLE_FILTER_OBJECT``) where the orders have no date."""
    totals = {"Order Refunds": 260, "Refunds": 100}
    expected = [tuple(totals[m] for m in measures)]
    profile = {"source": "Profile", "target": "Dates", "pathName": "p_prof"}
    back = {"source": "Eligibility", "target": "Orders", "pathName": "p_e"}
    setup = _returns_profile_setup(orders_dated=orders_dated)
    for eligibility, paths in ((False, [profile]), (True, [profile]), (True, [profile, back])):
        model = _returns_profile(eligibility=eligibility, orders_dated=orders_dated)
        query = {
            "select": {"measures": measures},
            "where": [_is("Dates.Dates Name", "d1")],
            "usePathNames": paths,
        }
        assert _outcome(model, setup, query) == expected, (eligibility, paths)


def _unapplied_rows(model: SemanticModel, setup: str, query: dict[str, Any]) -> Any:
    """The rows a query returns, with the measures it names as computed
    without a filter (``FILTER_NOT_APPLIED``)."""
    result = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    con = duckdb.connect()
    con.execute(setup)
    named = {
        measure
        for w in result.warnings
        if w.code == "FILTER_NOT_APPLIED"
        for measure in query["select"]["measures"]
        if f"'{measure}'" in w.message
    }
    return con.execute(result.sql).fetchall(), named


@pytest.mark.parametrize("dated", [False, True], ids=["undated", "anchor-dated"])
@pytest.mark.parametrize(
    ("fixture", "measures", "expected"),
    [
        ("eligible", ["Order Refunds", "Orders Count"], (260, 2)),
        ("eligible", ["Orders Count", "Order Refunds", "Refunds"], (2, 260, 100)),
        ("eligible", ["Order Refunds", "Refunds", "Orders Count"], (260, 100, 2)),
        ("one-to-one", ["Customer Total", "Customers Count"], (160, 2)),
        ("one-to-one", ["Customers Count", "Customer Total", "Refunds"], (2, 160, 100)),
        ("one-to-one", ["Customer Total", "Refunds", "Customers Count"], (160, 100, 2)),
        ("one-to-one", ["Customer Total", "Customers Count", "Returns Count"], (160, 2, 1)),
    ],
)
def test_a_count_on_an_anchored_measures_leg_changes_no_total(
    fixture: str, measures: list[str], expected: tuple[int, ...], dated: bool
) -> None:
    """``Order Refunds`` is 260 and ``Customer Total`` 160, their subqueries
    alone filtered (``test_a_union_leg_takes_no_path_its_plan_drops``,
    ``test_a_union_leg_reads_no_filter_through_a_fact_joined_one_to_one``).
    A count of their anchor shares their union leg. The leg applied the
    filter for the count, on the anchor's own date, and so to the anchored
    measure too (110), whenever another fact's leg read it. A leg reads a
    filter only where every measure on it does: the count is computed
    without it, and named (``FILTER_NOT_APPLIED``)."""
    if fixture == "eligible":
        model = _eligible_orders(
            orders_dated=dated, **{"Order Refunds": _refunds_per("Orders"), "Refunds": _REFUNDS}
        )
        setup = _eligible_orders_setup(orders_dated=dated)
        paths = _ELIGIBLE_ORDERS_PATHS
    else:
        model = _returns_one_to_one(customers_dated=dated)
        setup = _returns_one_to_one_setup(customers_dated=dated)
        paths = [_SHIP_PATH]
    query = {
        "select": {"measures": measures},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": paths,
    }
    counts = {m for m in measures if m.endswith(" Count") and m != "Returns Count"}
    assert _unapplied_rows(model, setup, query) == ([expected], counts)


def _profile_count_model(*, static: bool = False) -> SemanticModel:
    """``Customer Total`` sums the orders and the returns per customer; each
    return has a profile and a status. ``Profile Count``
    is the profiles' synthesized count. Where *static*, the model keeps the
    status ok where relevant."""
    objects = _objects(
        {
            "Customers": [],
            "Profile": [],
            "Statuses": [],
            "Orders": [_join("Orders", "Customers")],
            "Returns": [
                _join("Returns", "Customers"),
                _join("Returns", "Profile"),
                _join("Returns", "Statuses"),
            ],
        }
    )
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "filters": [_relevant("Statuses", "ok")] if static else [],
            "dimensions": {
                "Status": {
                    "dataObject": "Statuses",
                    "column": "Statuses Name",
                    "resultType": "string",
                }
            },
            "measures": {"Customer Total": _CUSTOMER_NET, "Refunds": _REFUNDS},
        }
    )


_PROFILE_COUNT_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE statuses AS SELECT * FROM (VALUES (1, 'ok'), (2, 'bad')) t(id, name);
CREATE TABLE profile AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 10), (2, 1, 50)) t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 1, 100), (2, 1, 2, 2, 200))
  t(id, customers_id, profile_id, statuses_id, amount);
"""


@pytest.mark.parametrize("static", [False, True], ids=["query", "static"])
@pytest.mark.parametrize(
    "measures",
    [
        ["Profile Count", "Refunds"],
        ["Profile Count", "Refunds", "Customer Total"],
        ["Customer Total", "Profile Count"],
    ],
)
def test_a_count_whose_union_part_joins_the_filter_keeps_it(
    measures: list[str], static: bool
) -> None:
    """Filtered to the status ok, the profiles' count is 1: its part of the
    union is rooted at the returns, which join the profile and the status.
    Beside ``Customer Total``, the count was taken for computed without the
    filter, by what the profile alone reaches, and its part skipped it (2,
    with ``FILTER_NOT_APPLIED``); grouped by status, a bad row came back."""
    totals = {"Profile Count": 1, "Refunds": 100, "Customer Total": 160}
    query: dict[str, Any] = {"select": {"measures": measures}}
    if not static:
        query["where"] = [_is("Status", "ok")]
    model = _profile_count_model(static=static)
    expected = [tuple(totals[m] for m in measures)]
    assert _unapplied_rows(model, _PROFILE_COUNT_SETUP, query) == (expected, set())


def test_a_count_whose_union_part_joins_the_filter_shows_no_other_group() -> None:
    """Grouped by status, filtered to ok, beside ``Customer Total``, which
    reaches no status (a padded row): no bad row."""
    query = {
        "select": {
            "dimensions": ["Status"],
            "measures": ["Profile Count", "Refunds", "Customer Total"],
        },
        "where": [_is("Status", "ok")],
    }
    rows = _outcome(_profile_count_model(), _PROFILE_COUNT_SETUP, query)
    assert sorted(rows, key=str) == [("ok", 1, 100, None), (None, 0, None, 160)]


def _shipped_beside_customer_total() -> SemanticModel:
    """The orders and the returns each have a date by a path of their own;
    the shipments join Dates directly. ``Shipped`` and ``Ordered`` sum the
    shipments and the orders, ``Customer Total`` the orders and the returns
    per customer."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers")],
            "Shipments": [_join("Shipments", "Customers"), _join("Shipments", "Dates")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    _with_dated_path(objects, "Orders", "p_o", "od")
    _with_dated_path(objects, "Returns", "p_r", "rd")
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Customer Total": _CUSTOMER_NET,
                "Shipped": {
                    "columns": [{"dataObject": "Shipments", "column": "Shipments Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                },
                "Ordered": {
                    "columns": [{"dataObject": "Orders", "column": "Orders Amount"}],
                    "aggregation": "sum",
                    "resultType": "int",
                },
            },
        }
    )


_SHIPPED_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 1, 10), (2, 1, 2, 50))
  t(id, customers_id, od, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 1, 20), (2, 1, 2, 70))
  t(id, customers_id, dates_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
  t(id, customers_id, rd, amount);
"""


@pytest.mark.parametrize(
    ("named", "totals"),
    [
        (("p_o", "p_r"), {"Ordered": 10, "Customer Total": 110}),
        (("p_o",), {"Ordered": 10, "Customer Total": 310}),
    ],
    ids=lambda case: "+".join(case) if isinstance(case, tuple) else None,
)
@pytest.mark.parametrize(
    "measures",
    [["Shipped", "Ordered", "Customer Total"], ["Shipped", "Customer Total"]],
    ids=["three", "two"],
)
def test_a_fact_joining_the_date_itself_keeps_its_filter_beside_an_anchored_measure(
    measures: list[str], named: tuple[str, ...], totals: dict[str, int]
) -> None:
    """The query names the orders' and the returns' date paths; the
    shipments reach Dates by their own join, as ``Shipped`` alone does (20).
    Beside ``Customer Total``, the shipments were taken for computed without
    the filter, the paths named being others', and their part skipped it
    (90, with ``FILTER_NOT_APPLIED``)."""
    paths = [
        {"source": {"p_o": "Orders", "p_r": "Returns"}[n], "target": "Dates", "pathName": n}
        for n in named
    ]
    query = {
        "select": {"measures": measures},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": paths,
    }
    expected = [tuple({"Shipped": 20, **totals}[m] for m in measures)]
    assert _unapplied_rows(_shipped_beside_customer_total(), _SHIPPED_SETUP, query) == (
        expected,
        set(),
    )


def _two_dated_anchors(shipments: str) -> SemanticModel:
    """``Order Refunds`` and ``Shipment Refunds`` sum the orders, or the
    shipments, with the returns per customer. The orders and the shipments
    join Dates and have a second date by a path; the returns have one by a
    path. The shipments are called *shipments*: their table, columns and
    joins stay the same."""
    objects = _objects(
        {
            "Customers": [],
            "Dates": [],
            "Orders": [_join("Orders", "Customers"), _join("Orders", "Dates")],
            shipments: [_join(shipments, "Customers"), _join(shipments, "Dates")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    objects[shipments]["code"] = "shipments"
    _with_dated_path(objects, "Orders", "p_o", "od")
    _with_dated_path(objects, shipments, "p_s", "sd")
    _with_dated_path(objects, "Returns", "p_r", "rd")
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Shipment Refunds": _refunds_per(shipments),
            },
        }
    )


_TWO_DATED_ANCHORS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE dates AS SELECT * FROM (VALUES (1, 'd1'), (2, 'd2')) t(id, name);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 2, 1, 10), (2, 1, 1, 2, 50))
  t(id, customers_id, dates_id, od, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 1, 2, 20), (2, 1, 2, 1, 70))
  t(id, customers_id, dates_id, sd, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 1, 2, 200))
  t(id, customers_id, rd, amount);
"""


@pytest.mark.parametrize("shipments", ["Shipments", "Deliveries"])
@pytest.mark.parametrize(
    "measures",
    [
        ["Order Refunds"],
        ["Shipment Refunds"],
        ["Order Refunds", "Shipment Refunds"],
        ["Shipment Refunds", "Order Refunds"],
    ],
)
def test_a_union_part_reads_paths_named_from_several_objects_by_its_own_plan(
    measures: list[str], shipments: str
) -> None:
    """The query names the orders' and the returns' date paths. The orders
    read theirs (110); the shipments read neither, so only their returns are
    filtered (290), as ``Shipment Refunds`` alone is. Together, the query's
    one base decided for both parts: the orders, which take a named path,
    filtered the shipments on their own date (120); renamed Deliveries, first
    by name, the base took none (290)."""
    paths = [
        {"source": "Orders", "target": "Dates", "pathName": "p_o"},
        {"source": "Returns", "target": "Dates", "pathName": "p_r"},
    ]
    query = {
        "select": {"measures": measures},
        "where": [_is("Dates.Dates Name", "d1")],
        "usePathNames": paths,
    }
    totals = {"Order Refunds": 110, "Shipment Refunds": 290}
    expected = [tuple(totals[m] for m in measures)]
    assert _outcome(_two_dated_anchors(shipments), _TWO_DATED_ANCHORS_SETUP, query) == expected


@pytest.mark.parametrize("repeated", [False, True], ids=["model", "repeated"])
@pytest.mark.parametrize(
    ("customers_dated", "expected"),
    [(False, ["STATIC_FILTER_UNREACHABLE"]), (True, [(10, 1, 200)])],
    ids=["undated", "customers-dated"],
)
def test_an_enforced_filter_the_query_repeats_stays_enforced_in_a_union(
    customers_dated: bool, expected: Any, repeated: bool
) -> None:
    """The model keeps d1, enforced. ``Customer Total`` reads it inside its
    subqueries, beside ``Customers Count`` on the same union part, which
    therefore skips it: the count cannot apply it, and the query is refused.
    Repeated in the query, the filter was the query's and the count was
    computed without it, with a warning (2). Where the customers have a date
    of their own, their part applies it."""
    model = _returns_one_to_one(customers_dated=customers_dated, enforced=True)
    query: dict[str, Any] = {
        "select": {"measures": ["Customer Total", "Customers Count", "Refunds"]}
    }
    if repeated:
        query["where"] = [_is("Dates.Dates Name", "d1")]
    setup = _returns_one_to_one_setup(customers_dated=customers_dated)
    assert _outcome(model, setup, query) == expected


def _summed(obj: str, mode: str | None = None) -> dict[str, Any]:
    """The sum of *obj*'s amounts, in filter context *mode* where given."""
    measure: dict[str, Any] = {
        "columns": [{"dataObject": obj, "column": f"{obj} Amount"}],
        "aggregation": "sum",
        "resultType": "int",
    }
    if mode:
        measure["filterContext"] = {"mode": mode}
    return measure


def _either_model() -> SemanticModel:
    """The orders, the shipments and the returns of a customer, with the
    anchored measures of the orders and of the shipments and the plain sums
    of the shipments and of the returns, also in a FIXED and a RELATIVE
    filter context."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers")],
        }
    )
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Shipment Refunds": _refunds_per("Shipments"),
                "Shipped": _summed("Shipments"),
                "Shipped Fixed": _summed("Shipments", "FIXED"),
                "Refunds": _REFUNDS,
                "Refunds Fixed": _summed("Returns", "FIXED"),
                "Refunds Relative": _summed("Returns", "RELATIVE"),
            },
        }
    )


_EITHER_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1)) t(id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 10), (2, 1, 50)) t(id, customers_id, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20), (2, 1, 70))
  t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 100), (2, 1, 200)) t(id, customers_id, amount);
"""


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Order Refunds"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Order Refunds", "Shipped"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Shipped", "Order Refunds"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Order Refunds", "Shipment Refunds"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Order Refunds", "Refunds"], [(660, 100)]),
    ],
)
def test_a_filter_no_part_of_a_union_applies_is_refused_whatever_is_added(
    measures: list[str], expected: Any
) -> None:
    """``Returns Amount = 100 OR Customers ID = 999`` reads the returns,
    which ``Order Refunds`` reads only as per-customer totals, and the
    customers beside them: it is refused. Beside ``Shipped``, whose part
    cannot join the returns either, it was left to that part and applied
    nowhere (660 and 90, no WHERE). Beside ``Refunds``, whose part reads it,
    it is applied there, and ``Order Refunds`` is named
    (``FILTER_NOT_APPLIED``)."""
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    query = {"select": {"measures": measures}, "where": [{"logic": "or", "filters": either}]}
    assert _outcome(_either_model(), _EITHER_SETUP, query) == expected


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Order Refunds"], [(260,)]),
        (["Order Refunds", "Shipped Fixed"], [(260, 90)]),
        (["Shipped Fixed", "Order Refunds"], [(90, 260)]),
        (["Order Refunds", "Refunds Fixed"], [(260, 300)]),
        (["Order Refunds", "Refunds Relative"], [(260, 100)]),
    ],
)
def test_a_filter_read_inside_a_subquery_stays_there_beside_a_measure_computed_apart(
    measures: list[str], expected: Any
) -> None:
    """``Returns Amount = 100`` is applied inside the returns' subquery of
    ``Order Refunds`` (260). A measure in a filter context of its own is
    computed apart: FIXED leaves the filter out, RELATIVE applies it in its
    own scan. Beside one, the union is one star, which applied the filter to
    the orders as well: a binder error on Returns, which the star never
    joins."""
    query = {"select": {"measures": measures}, "where": [_is("Returns.Returns Amount", 100)]}
    assert _outcome(_either_model(), _EITHER_SETUP, query) == expected


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Order Refunds", "Refunds Fixed"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Order Refunds", "Shipped", "Refunds Fixed"], ["FILTER_ON_CONFORMED_OBJECT"]),
        (["Order Refunds", "Shipped", "Refunds Relative"], [(660, 90, 100)]),
    ],
)
def test_a_filter_no_part_applies_is_refused_beside_a_fixed_measure(
    measures: list[str], expected: Any
) -> None:
    """``Returns Amount = 100 OR Customers ID = 999`` is refused for
    ``Order Refunds`` (``test_a_filter_no_part_of_a_union_applies_is_refused_whatever_is_added``).
    ``Refunds Fixed`` reads the returns too, but its FIXED filter context
    leaves the query's filters out: it was taken for applying the filter,
    which nothing applied (660, 90, 300). ``Refunds Relative`` applies it in
    its own scan, and the others are named."""
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    query = {"select": {"measures": measures}, "where": [{"logic": "or", "filters": either}]}
    assert _outcome(_either_model(), _EITHER_SETUP, query) == expected


_RETURN_OVER_150 = {
    "column": {"dataObject": "Returns", "column": "Returns Amount"},
    "operator": "gt",
    "values": [{"dataType": "int", "valueInt": 150}],
}


_SEGMENTED = {
    "column": {"dataObject": "Segments", "column": "Segments Amount"},
    "operator": "gt",
    "values": [{"dataType": "int", "valueInt": 0}],
}


_NO_RETURN_ROW = {"column": {"dataObject": "Returns", "column": "Returns ID"}, "operator": "notset"}


def _customer_facts_model(
    *,
    return_shipments: bool = False,
    orders_source: str | None = None,
    customers_source: str | None = None,
    shipments_source: str | None = None,
    shipment_lookups: bool = False,
    customer_lookups: bool = False,
    signup_dates: bool = False,
    segments_required: bool = False,
) -> SemanticModel:
    """The orders, the shipments and the returns of four customers, the
    customer as a dimension; measures in a filter context of their own beside
    the anchored ``Order Refunds``. Where *return_shipments*, each return
    belongs to a shipment, one to one; with *orders_source* (*customers_source*,
    *shipments_source*), the orders (the customers, the shipments) are on that
    data source and the rest on ``shop``; the shipments' counts ``Or Seven``
    report 7 over no rows;
    ``Every Customer`` (``Every Shipper``) counts the customers ordering
    (shipping) over every customer; with *shipment_lookups*
    (*customer_lookups*), the shipments (the customers) also join a region
    and a carrier (a segment and a tier), which no query reads, the segment
    by a required join where *segments_required* (``_SEGMENTS_SETUP``). With
    *signup_dates*, each customer has a signup date (``_SIGNUP_SETUP``), a
    dimension, and the orders a lag and a running total along it, and a
    lag of their largest order per customer, each lag also inside a derived
    metric."""
    returns = [_join("Returns", "Customers")]
    if return_shipments:
        returns.append(_join("Returns", "Shipments", "one-to-one"))
    shipments = [_join("Shipments", "Customers")]
    if shipment_lookups:
        shipments += [_join("Shipments", "Regions"), _join("Shipments", "Carriers")]
    customers = (
        [_join("Customers", "Segments"), _join("Customers", "Tiers")] if customer_lookups else []
    )
    if customers and segments_required:
        customers[0]["required"] = True
    objects = _objects(
        {
            "Customers": customers,
            "Orders": [_join("Orders", "Customers")],
            "Shipments": shipments,
            "Returns": returns,
            **({"Regions": [], "Carriers": []} if shipment_lookups else {}),
            **({"Segments": [], "Tiers": []} if customer_lookups else {}),
        },
        {
            name: source
            for name, source in (
                ("Orders", orders_source),
                ("Customers", customers_source),
                ("Shipments", shipments_source),
            )
            if source
        }
        or None,
    )
    if signup_dates:
        signup = {"code": "signup", "abstractType": "date"}
        objects["Customers"]["columns"]["Customers Signup"] = signup
    along = {"measure": "Ordered", "timeDimension": "Signup Date"}
    order_refunds_fixed = {**_refunds_per("Orders"), "filterContext": {"mode": "FIXED"}}
    refunds_excluding = {
        **_summed("Returns"),
        "filterContext": {"mode": "RELATIVE", "exclude": ["Returns.Returns Amount"]},
    }
    return _yaml_model(
        {
            "version": "1.0",
            **(
                {"settings": {"defaultDataSource": "shop"}}
                if orders_source or customers_source or shipments_source
                else {}
            ),
            "dataObjects": objects,
            "dimensions": {
                "Customer": {
                    "dataObject": "Customers",
                    "column": "Customers ID",
                    "resultType": "int",
                },
                "Order ID": {"dataObject": "Orders", "column": "Orders ID", "resultType": "int"},
                "Return ID": {"dataObject": "Returns", "column": "Returns ID", "resultType": "int"},
                "Shipment ID": {
                    "dataObject": "Shipments",
                    "column": "Shipments ID",
                    "resultType": "int",
                },
                **(
                    {
                        "Signup Date": {
                            "dataObject": "Customers",
                            "column": "Customers Signup",
                            "resultType": "date",
                        }
                    }
                    if signup_dates
                    else {}
                ),
            },
            "metrics": {
                "Largest Shipment": {
                    "type": "reaggregate",
                    "measure": "Shipped",
                    "per": ["Shipment ID"],
                    "aggregation": "max",
                },
                "Most Big Returns": {
                    "type": "reaggregate",
                    "measure": "Big Returns Count",
                    "per": ["Return ID"],
                    "aggregation": "max",
                },
                **{
                    f"Most {measure}": {
                        "type": "reaggregate",
                        "measure": measure,
                        "per": ["Customer"],
                        "aggregation": "sum",
                    }
                    for measure in ("Refunds Excluding", "Refunds Of Customers")
                },
                **{
                    f"Refunds Where {measure} Over 250": {
                        "type": "reaggregate",
                        "measure": "Refunds",
                        "per": ["Customer"],
                        "aggregation": "sum",
                        "having": [{"field": measure, "op": "gt", "value": 250}],
                    }
                    for measure in ("Refunds Excluding", "Refunds Of Customers")
                },
                "Double Fixed": {"type": "derived", "expression": "{[Shipped Fixed]} * 2"},
                "Largest Shipment Plus Customers": {
                    "type": "derived",
                    "expression": "{[Largest Shipment]} + {[Customer Total Fixed]}",
                },
                "Largest Shipment Per Return": {
                    "type": "reaggregate",
                    "measure": "Shipped",
                    "per": ["Return ID"],
                    "aggregation": "max",
                },
                "Most Big Returns Per Customer": {
                    "type": "reaggregate",
                    "measure": "Most Big Returns",
                    "per": ["Customer"],
                    "aggregation": "max",
                },
                "Most Big Returns Again": {
                    "type": "derived",
                    "expression": "{[Most Big Returns]} + 0",
                },
                **{
                    name: {
                        "type": "reaggregate",
                        "measure": measure,
                        "per": ["Customer"],
                        "aggregation": "count",
                        "population": "dimension",
                    }
                    for name, measure in (
                        ("Every Customer", "Ordered"),
                        ("Every Shipper", "Shipped"),
                    )
                },
                **(
                    {
                        "Prior Ordered": {
                            "type": "window",
                            "windowFunction": "lag",
                            "offset": 1,
                            **along,
                        },
                        "Running Ordered": {"type": "cumulative", **along},
                        "Best Ordered": {
                            "type": "reaggregate",
                            "measure": "Ordered",
                            "per": ["Customer"],
                            "aggregation": "max",
                        },
                        "Previous Best": {
                            "type": "window",
                            "windowFunction": "lag",
                            "offset": 1,
                            "measure": "Best Ordered",
                            "timeDimension": "Signup Date",
                        },
                        "Adjusted Prior": {
                            "type": "derived",
                            "expression": "{[Previous Best]} + 1",
                        },
                        "Prior Ordered Plus One": {
                            "type": "derived",
                            "expression": "{[Prior Ordered]} + 1",
                        },
                        "Average Ordered Or Zero": {
                            "type": "cumulative",
                            "measure": "Ordered Or Zero",
                            "cumulativeType": "avg",
                            "timeDimension": "Signup Date",
                        },
                        "Recent Ordered Or Zero": {
                            "type": "cumulative",
                            "measure": "Ordered Or Zero",
                            "window": 1,
                            "timeDimension": "Signup Date",
                        },
                        **{
                            name: {
                                "type": "cumulative",
                                "measure": "Orders Count",
                                "timeDimension": "Signup Date",
                                **frame,
                            }
                            for name, frame in (
                                ("Running Orders Count", {}),
                                ("Recent Orders Count", {"window": 1}),
                            )
                        },
                    }
                    if signup_dates
                    else {}
                ),
                "All Shipments": {
                    "type": "reaggregate",
                    "measure": "Shipments Or Seven",
                    "per": ["Customer"],
                    "aggregation": "sum",
                    "population": "dimension",
                },
                "Peak Shipments": {
                    "type": "reaggregate",
                    "measure": "Shipments Or Seven",
                    "per": ["Customer"],
                    "aggregation": "max",
                },
                "Most Shipped To A Buyer": {
                    "type": "reaggregate",
                    "measure": "Shipped",
                    "per": ["Customer"],
                    "aggregation": "max",
                    "having": [{"field": "Ordered", "op": "gt", "value": 0}],
                },
            },
            "measures": {
                "Refunds": _summed("Returns"),
                "Ordered Or Zero": {**_summed("Orders"), "defaultValue": 0},
                "Shipped Relative": _summed("Shipments", "RELATIVE"),
                "Customer Total Fixed": _summed("Customers", "FIXED"),
                "Customer Total Fixed Or Zero": {
                    **_summed("Customers", "FIXED"),
                    "defaultValue": 0,
                },
                "Shipped Relative Or Zero": {**_summed("Shipments", "RELATIVE"), "defaultValue": 0},
                **{
                    name: {
                        "columns": [{"dataObject": "Shipments", "column": "Shipments ID"}],
                        "aggregation": aggregation,
                        "resultType": "int",
                        "defaultValue": 7,
                        **context,
                    }
                    for name, aggregation, context in (
                        ("Shipments Or Seven", "count", {}),
                        (
                            "Distinct Shipments Or Seven",
                            "count_distinct",
                            {"filterContext": {"mode": "RELATIVE"}},
                        ),
                    )
                },
                "Shipped Total Or Zero": {
                    **_summed("Shipments", "RELATIVE"),
                    "defaultValue": 0,
                    "total": True,
                },
                "Shipped Grain Or Zero": {
                    **_summed("Shipments", "RELATIVE"),
                    "defaultValue": 0,
                    "grain": {"mode": "FIXED"},
                },
                **(
                    {
                        "Segmented Total Relative": {
                            **_summed("Customers", "RELATIVE"),
                            "filters": [_SEGMENTED],
                        },
                        "Segmented Total By Customer": {
                            **_summed("Customers", "RELATIVE"),
                            "filters": [_SEGMENTED],
                            "grain": {"mode": "FIXED", "keepOnly": ["Customer"]},
                        },
                    }
                    if customer_lookups
                    else {}
                ),
                "Customer Total Relative": _summed("Customers", "RELATIVE"),
                "Customer Total Of All": {**_summed("Customers", "FIXED"), "total": True},
                "Refunds Without Order": {
                    **_summed("Returns"),
                    "grain": {"mode": "RELATIVE", "exclude": ["Order ID"]},
                },
                "Customer Total Without Order": {
                    **_summed("Customers", "FIXED"),
                    "grain": {"mode": "RELATIVE", "exclude": ["Order ID"]},
                },
                "Shipped Unreturned": {**_summed("Shipments"), "filters": [_NO_RETURN_ROW]},
                "Big Returns Count": {
                    "expression": "1",
                    "aggregation": "sum",
                    "resultType": "int",
                    "filters": [_RETURN_OVER_150],
                },
                **{
                    f"Big Returns Count {mode.title()}": {
                        "expression": "1",
                        "aggregation": "sum",
                        "resultType": "int",
                        "filters": [_RETURN_OVER_150],
                        "filterContext": {"mode": mode},
                    }
                    for mode in ("FIXED", "RELATIVE")
                },
                **{
                    name: {
                        "expression": "1",
                        "aggregation": "sum",
                        "resultType": "int",
                        "filters": [
                            {
                                "column": {"dataObject": "Customers", "column": "Customers ID"},
                                "operator": "set",
                            }
                        ],
                        **context,
                    }
                    for name, context in (
                        ("Customers Counted", {}),
                        ("Customers Counted Fixed", {"filterContext": {"mode": "FIXED"}}),
                    )
                },
                "Shipped Unreturned Expression": {
                    "expression": "{[Shipments].[Shipments Amount]}",
                    "aggregation": "sum",
                    "resultType": "int",
                    "filters": [_NO_RETURN_ROW],
                },
                **{
                    f"Shipped Weighted {mode.title()}": {
                        "expression": (
                            "{[Shipments].[Shipments Amount]} * {[Customers].[Customers Amount]}"
                        ),
                        "aggregation": "sum",
                        "resultType": "int",
                        "filterContext": {"mode": mode},
                    }
                    for mode in ("FIXED", "RELATIVE")
                },
                "Order Refunds": _refunds_per("Orders"),
                "Order Refunds Fixed": order_refunds_fixed,
                "Ordered": _summed("Orders"),
                "Shipped": _summed("Shipments"),
                "Shipped Fixed": _summed("Shipments", "FIXED"),
                "Refunds Fixed": _summed("Returns", "FIXED"),
                "Refunds Relative": _summed("Returns", "RELATIVE"),
                "Refunds Excluding": refunds_excluding,
                "Refunds Excluding Orders": {
                    **_summed("Returns"),
                    "filterContext": {"mode": "RELATIVE", "exclude": ["Orders.Orders Amount"]},
                },
                "Refunds Of Customers": {
                    **_summed("Returns"),
                    "filterContext": {"mode": "RELATIVE", "keepOnly": ["Customers.Customers ID"]},
                },
                "Order Refunds Relative": {
                    **_refunds_per("Orders"),
                    "filterContext": {"mode": "RELATIVE"},
                },
                "Shipment Refunds Fixed": {
                    **_refunds_per("Shipments"),
                    "filterContext": {"mode": "FIXED"},
                },
                "Shipped Big Returns": {**_summed("Shipments"), "filters": [_RETURN_OVER_150]},
            },
        }
    )


_CUSTOMER_FACTS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1, 2), (2, 2), (3, 2), (4, 2)) t(id, amount);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 10), (2, 2, 50)) t(id, customers_id, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20), (2, 4, 70), (3, 1, 5))
  t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 3, NULL, 400), (3, 4, 2, 100))
  t(id, customers_id, shipments_id, amount);
"""
# The customers signed up one a month, January to April: customer 3, of
# March, has a return alone.
_SIGNUP_SETUP = _CUSTOMER_FACTS_SETUP.replace(
    "(VALUES (1, 2), (2, 2), (3, 2), (4, 2)) t(id, amount)",
    "(VALUES (1, 2, DATE '2024-01-10'), (2, 2, DATE '2024-02-10'), (3, 2, DATE '2024-03-10'),"
    " (4, 2, DATE '2024-04-10')) t(id, amount, signup)",
)
# The customers with a segment and a tier each, customer 4 without a segment.
_SEGMENTS_SETUP = _CUSTOMER_FACTS_SETUP.replace(
    "(VALUES (1, 2), (2, 2), (3, 2), (4, 2)) t(id, amount);",
    "(VALUES (1, 2, 1, 1), (2, 2, 1, 1), (3, 2, 1, 1), (4, 2, NULL, 1))"
    " t(id, amount, segments_id, tiers_id);\n"
    "CREATE TABLE segments AS SELECT * FROM (VALUES (1, 's', 5)) t(id, name, amount);\n"
    "CREATE TABLE tiers AS SELECT * FROM (VALUES (1, 't', 7)) t(id, name, amount);",
)


@pytest.mark.parametrize("apart", ["Refunds Fixed", "Refunds Excluding"])
def test_a_measure_whose_context_drops_a_filter_shows_only_the_groups_it_admits(
    apart: str,
) -> None:
    """Grouped by customer, ``Returns Amount = 100``: ``Order Refunds``
    shows customers 1 and 2, a returns' measure whose filter context leaves
    the filter out of its value customers 1 and 4, those with a return of
    100. Together, the union's part carrying the returns' groups was left
    without the filter, and customer 3, whose one return is 400, came back."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Order Refunds", apart]},
        "where": [_is("Returns.Returns Amount", 100)],
    }
    rows = _outcome(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query)
    assert sorted(rows, key=str) == [(1, 110, 100), (2, 50, None), (4, None, 100)]


@pytest.mark.parametrize(
    "measures",
    [
        ["Order Refunds Fixed", "Ordered", "Shipped Fixed"],
        ["Shipped Fixed", "Ordered", "Order Refunds Fixed"],
    ],
)
def test_a_filter_no_measure_applies_is_refused_where_one_star_is_left(
    measures: list[str],
) -> None:
    """``Returns Amount = 100 OR Customers ID = 999``: ``Ordered`` cannot
    join the returns, and the two others are computed apart, in a FIXED
    filter context. What is left of the union is one star on the orders,
    which applied the filter anyway: a binder error on Returns."""
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    query = {"select": {"measures": measures}, "where": [{"logic": "or", "filters": either}]}
    outcome = _outcome(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query)
    assert outcome == ["FILTER_ON_CONFORMED_OBJECT"]


def test_anchored_measures_computed_apart_show_their_anchors_groups() -> None:
    """Grouped by customer, ``Returns Amount = 100``: ``Order Refunds
    Relative`` shows the customers with orders, ``Shipment Refunds Fixed``
    those with shipments, each anchor's rows, the returns being read per
    customer. Together, the union's part carrying their groups was rooted
    at the returns and filtered: customer 2, whose return is not 100, was
    lost, and customer 3, with a return alone, came in."""
    measures = ["Order Refunds Relative", "Shipment Refunds Fixed"]

    def by_customer(selected: list[str]) -> dict[Any, list[Any]]:
        query = {
            "select": {"dimensions": ["Customer"], "measures": selected},
            "where": [_is("Returns.Returns Amount", 100)],
        }
        rows = _outcome(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query)
        return {row[0]: list(row[1:]) for row in rows}

    alone = [by_customer([m]) for m in measures]
    customers = sorted(set(alone[0]) | set(alone[1]))
    assert customers == [1, 2, 4]
    together = {c: [a.get(c, [None])[0] for a in alone] for c in customers}
    assert by_customer(measures) == together


@pytest.mark.parametrize(
    ("amount", "customer", "shipped", "count"),
    [(100, 999, 90, 2), (400, 999, None, 0), (999, 1, 25, 2)],
)
@pytest.mark.parametrize("big", [False, True], ids=["plain", "with-condition"])
def test_a_union_part_reads_its_facts_one_to_one_extension_at_its_grain(
    big: bool, amount: int, customer: int, shipped: int | None, count: int
) -> None:
    """Each return belongs to a shipment, one to one: the shipments reach the
    returns by walking that join backwards. ``Returns Amount = a OR
    Customers ID = c``: the shipments' part was rooted at the returns, whose
    rows are not the shipments': a return without a shipment was counted,
    a shipment without a return lost (NULL / 1 for NULL / 0, 20 / 1 for
    25 / 2), or the query was refused. It is rooted at the shipments and
    joins their return, one each, also where a measure's own condition reads
    the returns."""
    either = [_is("Returns.Returns Amount", amount), _is("Customers.Customers ID", customer)]
    measures = ["Order Refunds Fixed", "Shipped", "Shipments Count"]
    if big:
        measures.append("Shipped Big Returns")
    query = {"select": {"measures": measures}, "where": [{"logic": "or", "filters": either}]}
    model = _customer_facts_model(return_shipments=True)
    rows = _outcome(model, _CUSTOMER_FACTS_SETUP, query)
    assert [row[1:3] for row in rows] == [(shipped, count)]


@pytest.mark.parametrize(
    "measures",
    [
        ["Order Refunds Fixed", "Ordered", "Refunds Relative"],
        ["Refunds Relative", "Ordered", "Order Refunds Fixed"],
    ],
)
def test_one_star_skips_a_filter_it_does_not_join(measures: list[str]) -> None:
    """``Returns Amount = 100 OR Customers ID = 999``: ``Refunds Relative``
    applies it in its own scan (200). What is left of the union is one star
    on the orders, which applied it too: a binder error on Returns. It
    skips it, and ``Ordered`` is named."""
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    query = {"select": {"measures": measures}, "where": [{"logic": "or", "filters": either}]}
    totals = {"Order Refunds Fixed": 160, "Ordered": 60, "Refunds Relative": 200}
    expected = [tuple(totals[m] for m in measures)]
    assert _unapplied_rows(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query) == (
        expected,
        {"Ordered"},
    )


@pytest.mark.parametrize("grouped", [False, True], ids=["apart", "and-group"])
def test_one_star_applies_each_condition_it_joins(grouped: bool) -> None:
    """``Returns Amount = 100`` and ``Customers ID = 1``: ``Refunds
    Relative`` applies both in its own scan (100); the star left for
    ``Ordered`` joins the customers but not the returns, so it applies the
    customer's condition (10) and names ``Ordered`` for the other. Written
    as one AND group, the star skipped both (60)."""
    conditions = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 1)]
    where = [{"logic": "and", "filters": conditions}] if grouped else conditions
    query = {"select": {"measures": ["Ordered", "Refunds Relative"]}, "where": where}
    rows = _unapplied_rows(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query)
    assert rows == ([(10, 100)], {"Ordered"})


@pytest.mark.parametrize(
    ("measures", "where", "expected"),
    [
        (["Order Refunds Fixed", "Shipments Count", "Refunds Relative"], "either", (160, 3, 200)),
        (["Order Refunds Fixed", "Shipped", "Refunds Relative"], "either", (160, 95, 200)),
        (["Refunds Fixed", "Shipments Count"], None, (600, 3)),
        (["Refunds Fixed", "Shipped"], None, (600, 95)),
    ],
)
def test_the_one_part_left_is_planned_on_its_own_fact(
    measures: list[str], where: str | None, expected: tuple[int, ...]
) -> None:
    """Every measure but the shipments' is computed apart, in a filter
    context of its own: one part of the union is left. It was planned as a
    star on the query's base, the orders or the returns, which counted
    their rows for the shipments (2 or 3 for 3) or named a table it never
    joined (a binder error). It is planned at the shipments' rows."""
    either = [_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 999)]
    query: dict[str, Any] = {"select": {"measures": measures}}
    if where:
        query["where"] = [{"logic": "or", "filters": either}]
    assert _outcome(_customer_facts_model(), _CUSTOMER_FACTS_SETUP, query) == [expected]


def _shipment_returns_model() -> SemanticModel:
    """Each return belongs to a shipment, one to one, every shipment with
    its return; the return as a dimension. ``Shipped Big Returns`` sums the
    shipments whose return is over 150."""
    objects = _objects(
        {
            "Customers": [],
            "Orders": [_join("Orders", "Customers")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Customers"), _join("Returns", "Shipments", "one-to-one")],
        }
    )
    objects["Shipments"]["columns"]["Shipments Return Ref"] = {
        "code": "return_ref",
        "abstractType": "int",
        "expression": "{[Returns].[Returns ID]}",
    }
    return _yaml_model(
        {
            "version": "1.0",
            "dataObjects": objects,
            "dimensions": {
                "Return ID": {"dataObject": "Returns", "column": "Returns ID", "resultType": "int"},
                "Shipment Return": {
                    "dataObject": "Shipments",
                    "column": "Shipments Return Ref",
                    "resultType": "int",
                },
            },
            "measures": {
                "Order Refunds": _refunds_per("Orders"),
                "Ordered": _summed("Orders"),
                "Shipped": _summed("Shipments"),
                "Refunds": _REFUNDS,
                "Shipped Big Returns": {**_summed("Shipments"), "filters": [_RETURN_OVER_150]},
            },
        }
    )


_SHIPMENT_RETURNS_SETUP = """
CREATE TABLE customers AS SELECT * FROM (VALUES (1), (2)) t(id);
CREATE TABLE orders AS SELECT * FROM (VALUES (1, 1, 10), (2, 2, 50)) t(id, customers_id, amount);
CREATE TABLE shipments AS SELECT * FROM (VALUES (1, 1, 20), (2, 2, 70))
  t(id, customers_id, amount);
CREATE TABLE returns AS SELECT * FROM (VALUES (1, 1, 1, 100), (2, 2, 2, 200))
  t(id, customers_id, shipments_id, amount);
"""

_EVERY_RETURN = [{"field": "Returns.Returns Amount", "op": "gt", "value": 0}]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            {"dimensions": ["Return ID"], "measures": ["Shipped", "Ordered", "Refunds"]},
            [(1, 20, None, 100), (2, 70, None, 200), (None, None, 60, None)],
        ),
        ({"measures": ["Order Refunds", "Shipped Big Returns"]}, [(360, 70)]),
    ],
    ids=["grouped-by-return", "measure-reads-returns"],
)
def test_a_filter_matching_every_row_changes_no_part_of_a_union(
    query: dict[str, Any], expected: list[tuple[Any, ...]]
) -> None:
    """``Returns Amount > 0`` matches every return. The shipments' part of
    the union is rooted at the returns where it needs them on its own: to
    group by the return, or for its measure's condition on the returns.
    Taking the filter's tables out of what the part needs took those out
    too: the shipments lost their return (90 on no return), and the
    measure's condition named a table the part never joined (a binder
    error)."""
    unfiltered = _outcome(_shipment_returns_model(), _SHIPMENT_RETURNS_SETUP, {"select": query})
    filtered = _outcome(
        _shipment_returns_model(),
        _SHIPMENT_RETURNS_SETUP,
        {"select": query, "where": _EVERY_RETURN},
    )
    assert sorted(unfiltered, key=str) == sorted(expected, key=str)
    assert sorted(filtered, key=str) == sorted(expected, key=str)


def test_a_computed_dimension_reading_a_facts_extension_joins_it() -> None:
    """``Shipment Return`` is a column of the shipments computed from their
    return's ID, one to one. Grouped by it, the shipments' part of the union
    named the returns without joining them (a binder error); it groups as by
    ``Return ID``."""
    measures = ["Shipped", "Ordered", "Refunds"]

    def grouped(dimension: str) -> Any:
        query = {"select": {"dimensions": [dimension], "measures": measures}}
        rows = _outcome(_shipment_returns_model(), _SHIPMENT_RETURNS_SETUP, query)
        return sorted(rows, key=str)

    assert grouped("Shipment Return") == grouped("Return ID")


@pytest.mark.parametrize("orders_first", [False, True], ids=["returns-first", "orders-first"])
def test_a_filter_the_shipments_cannot_join_leaves_their_measure_its_returns(
    orders_first: bool,
) -> None:
    """``Returns Amount > 0 AND Orders Amount > 0``: the orders' condition
    moved the shipments' part to the customers, the common root of all it
    read, where the returns its measure's condition reads were never joined
    (a binder error). It stays on the shipments, joins their return, and
    skips the orders' condition, named."""
    conditions = [
        {"field": "Returns.Returns Amount", "op": "gt", "value": 0},
        {"field": "Orders.Orders Amount", "op": "gt", "value": 0},
    ]
    if orders_first:
        conditions.reverse()
    query = {
        "select": {"measures": ["Order Refunds", "Shipped Big Returns"]},
        "where": [{"logic": "and", "filters": conditions}],
    }
    rows = _unapplied_rows(_shipment_returns_model(), _SHIPMENT_RETURNS_SETUP, query)
    assert rows == ([(360, 70)], {"Shipped Big Returns"})


def _shipped_or(amount: int, customer: int) -> dict[str, Any]:
    """``Returns Amount = amount OR Customers ID = customer``."""
    either = [_is("Returns.Returns Amount", amount), _is("Customers.Customers ID", customer)]
    return {"logic": "or", "filters": either}


@pytest.mark.parametrize(
    ("amount", "customer", "shipped", "count"), [(400, 999, None, 0), (999, 1, 25, 2)]
)
@pytest.mark.parametrize("big", [False, True], ids=["plain", "with-condition"])
def test_a_query_on_one_fact_reads_its_extension_at_its_grain(
    big: bool, amount: int, customer: int, shipped: int | None, count: int
) -> None:
    """Each return belongs to a shipment, one to one. ``Shipped`` and
    ``Shipments Count`` under ``Returns Amount = a OR Customers ID = c`` were
    rooted at the returns: a return without a shipment was counted and a
    shipment without a return lost (NULL / 1 for NULL / 0, 20 / 1 for
    25 / 2), as also where a measure's own condition reads the returns. They
    are rooted at the shipments, as the shipments' part of a union is."""
    measures = ["Shipped", "Shipments Count"] + (["Shipped Big Returns"] if big else [])
    query = {"select": {"measures": measures}, "where": [_shipped_or(amount, customer)]}
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert [row[:2] for row in rows] == [(shipped, count)]


def test_a_shipments_measure_reading_its_return_is_not_refused() -> None:
    """``Shipped Big Returns`` reads the returns in its own condition: beside
    ``Shipped``, the query was rooted at the returns and refused, with no
    filter at all (``FILTER_ADMITS_ROWS_WITHOUT``)."""
    query = {"select": {"measures": ["Shipped", "Shipments Count", "Shipped Big Returns"]}}
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert rows == [(95, 3, None)]


@pytest.mark.parametrize(
    ("amount", "customer", "shipped", "count"), [(400, 999, None, 0), (999, 1, 25, 2)]
)
@pytest.mark.parametrize("orders_condition", [True, False], ids=["orders-amount", "alone"])
@pytest.mark.parametrize("big", [False, True], ids=["plain", "with-condition"])
def test_a_union_part_over_two_sources_reads_its_facts_extension_as_on_one(
    big: bool,
    orders_condition: bool,
    amount: int,
    customer: int,
    shipped: int | None,
    count: int,
) -> None:
    """The orders on another data source: the shipments' part, planned as a
    query on the shipments alone, was rooted at the returns (NULL / 1 for
    NULL / 0, 20 / 1 for 25 / 2), or the query refused for a lead one
    database no longer takes (``FEDERATION_UNSUPPORTED_QUERY``). Without
    a measure reading the returns, it was refused on one source too
    (``UNREACHABLE_FILTER_OBJECT``). Both return what one source does."""
    measures = ["Ordered", "Shipped", "Shipments Count"] + (["Shipped Big Returns"] if big else [])
    where: list[dict[str, Any]] = [_shipped_or(amount, customer)]
    if orders_condition:
        where.append({"field": "Orders.Orders Amount", "op": "gt", "value": 0})
    query = {"select": {"measures": measures}, "where": where}
    expected = [(60, shipped, count, None)] if big else [(60, shipped, count)]
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        (None, (95, 3, 600)),
        (_is("Returns.Returns Amount", 400), (None, 0, 400)),
        (_shipped_or(400, 999), (None, 0, 400)),
        (_shipped_or(999, 1), (25, 2, 100)),
    ],
    ids=["unfiltered", "return-400", "either-400", "either-customer-1"],
)
@pytest.mark.parametrize("refunds", ["Refunds", "Refunds Relative"])
def test_measures_of_a_fact_and_its_extension_count_their_own_rows(
    refunds: str, where: dict[str, Any] | None, expected: tuple[Any, ...]
) -> None:
    """The shipments' and the returns' measures: one star on the returns
    counted a return without a shipment as a shipment (1 for 0) and lost a
    shipment without a return, or refused the query unfiltered
    (``FILTER_ADMITS_ROWS_WITHOUT``); beside ``Ordered``, the union counted
    each on its own rows. Each is a part of a union, with or without it."""
    measures = ["Shipped", "Shipments Count", refunds]
    model = _customer_facts_model(return_shipments=True)
    for selected, row in ((measures, expected), (["Ordered", *measures], (60, *expected))):
        query: dict[str, Any] = {"select": {"measures": selected}}
        if where:
            query["where"] = [where]
        assert _outcome(model, _CUSTOMER_FACTS_SETUP, query) == [row]


@pytest.mark.parametrize("filtered", [False, True])
def test_every_part_groups_by_what_a_one_to_one_reached_backwards_reaches(
    filtered: bool,
) -> None:
    """The record of each profile, reached by walking its one-to-one join
    backwards: Revenue and Refunds each grouped by it, and both filtered by
    it, were answered; both grouped by it were refused
    (``UNREACHABLE_REQUIRED_OBJECT``)."""
    query: dict[str, Any] = {
        "select": {"dimensions": ["Record Name"], "measures": ["Revenue", "Refunds"]}
    }
    if filtered:
        query["where"] = [_is("Record Name", "r")]
    rows = sorted(_outcome(_record_model(), RECORD_SETUP, query))
    assert rows == ([("r", 100, 10)] if filtered else [("r", 100, 10), ("s", 200, 20)])


_NO_RETURN = {"field": "Return ID", "op": "notset"}


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        (None, [(1, 20, 100), (2, None, 400), (3, 70, 100), (None, 5, None)]),
        (_NO_RETURN, [(None, 5, None)]),
    ],
    ids=["unfiltered", "no-return"],
)
@pytest.mark.parametrize("shipped", ["Shipped Fixed", "Shipped Relative", "Shipped"])
def test_a_measure_computed_apart_keeps_its_facts_rows_without_an_extension(
    shipped: str, where: dict[str, Any] | None, expected: list[tuple[Any, ...]]
) -> None:
    """Grouped by the return, beside ``Refunds``: the part of the union
    carrying the groups of a shipments' measure in a filter context of its
    own was rooted at the returns, the common root of the shipments and the
    return, so shipment 3, which has no return, was lost (``[]`` for
    ``Return ID`` notset). It stays on the shipments, as ``Shipped``'s does."""
    query: dict[str, Any] = {
        "select": {"dimensions": ["Return ID"], "measures": [shipped, "Refunds"]}
    }
    if where:
        query["where"] = [where]
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert sorted(rows, key=str) == sorted(expected, key=str)


@pytest.mark.parametrize("with_shipped", [False, True])
def test_a_reaggregate_metric_is_of_its_measures_fact(with_shipped: bool) -> None:
    """``Largest Shipment`` reaggregates ``Shipped`` per shipment. Beside
    ``Refunds``, by customer, for the shipments without a return: the
    metric's measure was not counted as one of the query's facts, the query
    was one star on the returns, and customer 1's shipment 3 was lost
    (``[]``); adding ``Shipped`` brought it back."""
    measures = ["Largest Shipment", "Refunds"] + (["Shipped"] if with_shipped else [])
    query = {
        "select": {"dimensions": ["Customer"], "measures": measures},
        "where": [{"field": "Returns.Returns ID", "op": "notset"}],
    }
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert rows == ([(1, 5, None, 5)] if with_shipped else [(1, 5, None)])


@pytest.mark.parametrize(
    "measures",
    [
        ["Shipped Unreturned", "Shipped Unreturned Expression", "Refunds Fixed"],
        ["Shipped Unreturned Expression", "Refunds"],
    ],
)
def test_a_measure_written_as_an_expression_is_of_the_fact_its_value_reads(
    measures: list[str],
) -> None:
    """The shipments' sum without a return, declared by ``columns:`` and by
    ``expression:``, each with its own filter on the returns. Beside a
    returns' measure, the expression's part of the union was decided by
    what its resolved expression reads, its filter included, and rooted at
    the returns: NULL for the 5 of the shipment without a return."""
    query = {"select": {"measures": measures}}
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert rows == [(5, 5, 600) if len(measures) == 3 else (5, 600)]


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        (None, [(1, 40, 100), (2, None, 400), (3, 140, 100), (None, 10, None)]),
        (_NO_RETURN, [(None, 10, None)]),
    ],
    ids=["unfiltered", "no-return"],
)
@pytest.mark.parametrize("mode", ["Fixed", "Relative"])
def test_a_measure_computed_apart_reading_a_lookup_keeps_its_facts_rows(
    mode: str, where: dict[str, Any] | None, expected: list[tuple[Any, ...]]
) -> None:
    """Each shipment's amount times its customer's rate, in a filter context
    of its own, grouped by the return beside ``Refunds``: it reads two
    objects, so the part carrying its groups was still rooted at the
    returns, and shipment 3, without a return, was lost."""
    measures = [f"Shipped Weighted {mode}", "Refunds"]
    query: dict[str, Any] = {"select": {"dimensions": ["Return ID"], "measures": measures}}
    if where:
        query["where"] = [where]
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert sorted(rows, key=str) == sorted(expected, key=str)


@pytest.mark.parametrize(("amount", "customer", "expected"), [(999, 1, 25), (400, 999, None)])
def test_a_reaggregate_metrics_having_brings_no_fact_into_the_query(
    amount: int, customer: int, expected: int | None
) -> None:
    """The most shipped to one customer, among those who ordered (``having
    Ordered > 0``), under ``Returns Amount = a OR Customers ID = c``. The
    orders its first stage reads were counted among the query's facts, and
    the query was refused (``FILTER_ADMITS_ROWS_WITHOUT``)."""
    query = {
        "select": {"measures": ["Most Shipped To A Buyer"]},
        "where": [_shipped_or(amount, customer)],
    }
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert rows == [(expected,)]


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Customers Counted", "Ordered", "Shipped"], (4, 60, 95)),
        (["Big Returns Count", "Ordered"], (1, 60)),
    ],
)
def test_a_count_of_the_rows_a_filter_keeps_is_of_the_filters_object(
    measures: list[str], expected: tuple[int, ...]
) -> None:
    """``expression: "1"`` with a filter on the customers (or the returns)
    counts that object's rows. Keyed by what its value reads, nothing, it
    went to the base's part and counted the orders (2 for 4)."""
    query = {"select": {"measures": measures}}
    rows = _outcome(_customer_facts_model(return_shipments=True), _CUSTOMER_FACTS_SETUP, query)
    assert rows == [expected]


@pytest.mark.parametrize(
    ("shipped", "dimensions", "expected"),
    [
        ("Shipped Relative", [], [(5, None, 60)]),
        ("Shipped Relative", ["Customer"], [(1, 5, None, 10), (2, None, None, 50)]),
        ("Shipped Fixed", [], [(95, None, 60)]),
        ("Shipped Fixed", ["Customer"], [(1, 25, None, 10), (2, None, None, 50)]),
    ],
)
def test_a_measure_computed_apart_over_two_sources_is_on_its_own_facts_rows(
    shipped: str, dimensions: list[str], expected: list[tuple[Any, ...]]
) -> None:
    """The orders on another data source, ``Return ID`` notset. The
    shipments' measure in a filter context of its own was computed in the
    returns' part, which reaches the shipments: no return passes the filter,
    so the part was left out and the shipments' value with it (NULL for
    5), or, by customer, the part grouping the shipments was refused
    (``UNREACHABLE_FILTER_OBJECT``). It is computed in the shipments' own
    part, as one database scans the shipments."""
    measures = [shipped, "Refunds", "Ordered"]
    query = {
        "select": {"dimensions": dimensions, "measures": measures},
        "where": [_NO_RETURN],
    }
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


@pytest.mark.parametrize(
    ("dimensions", "where", "expected"),
    [
        ([], [_NO_RETURN], [(5, 60)]),
        (["Return ID"], [], [(1, 20, None), (3, 70, None), (None, 5, 60)]),
    ],
    ids=["filtered", "grouped"],
)
def test_a_reaggregate_metric_over_two_sources_reads_its_facts_extension(
    dimensions: list[str], where: list[dict[str, Any]], expected: list[tuple[Any, ...]]
) -> None:
    """``Largest Shipment`` beside ``Ordered``, the orders on another data
    source, filtered or grouped by the return each shipment has, one to
    one: its first stage was checked against what the shipments reach by
    declared joins only, and refused (``FEDERATION_UNSUPPORTED_QUERY``)."""
    query = {
        "select": {"dimensions": dimensions, "measures": ["Largest Shipment", "Ordered"]},
        "where": where,
    }
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


@pytest.mark.parametrize(
    ("measures", "where", "expected"),
    [
        (
            ["Shipped", "Shipped Fixed", "Ordered"],
            {"field": "Shipments.Shipments Amount", "op": "equals", "value": 999},
            (None, 95, 60),
        ),
        (
            ["Refunds Fixed", "Refunds", "Ordered"],
            {"field": "Returns.Returns Amount", "op": "equals", "value": 999},
            (600, None, 60),
        ),
        (["Shipped Fixed", "Refunds", "Ordered"], _shipped_or(400, 999), (95, 400, 60)),
        (["Shipped Weighted Fixed", "Shipped", "Ordered"], _shipped_or(400, 999), (190, None, 60)),
    ],
    ids=["shipments-none", "returns-none", "shipments-none-returns-some", "weighted"],
)
def test_a_part_without_rows_keeps_what_it_computes_apart(
    measures: list[str], where: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    """Issue #975. The orders on another data source, a filter no row of a
    fact passes: that fact's part, grouping by no dimension, was left out
    of the union for want of rows, and the value it computes apart in a
    ``FIXED`` filter context, which no filter changes, with it (NULL for
    95). One database shows it."""
    query = {"select": {"measures": measures}, "where": [where]}
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == [expected]
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == [expected]


@pytest.mark.parametrize("lookups", [False, True], ids=["plain", "unused-joins"])
@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Shipped", "Big Returns Count"], (95, 1)),
        (["Shipments Count", "Big Returns Count"], (3, 1)),
    ],
)
def test_a_count_of_filtered_rows_is_of_its_filters_object_whatever_else_joins(
    lookups: bool, measures: list[str], expected: tuple[int, ...]
) -> None:
    """``expression: "1"`` counts the returns over 150; the one there is has
    no shipment. With two joins the query never reads added to the
    shipments, they outnumbered the returns' and became the base: the count,
    whose value reads no column, was taken for none of the query's facts,
    the returns for an extension only its filter reads, and the return
    without a shipment was lost (NULL for 1)."""
    model = _customer_facts_model(return_shipments=True, shipment_lookups=lookups)
    query = {"select": {"measures": measures}}
    assert _outcome(model, _CUSTOMER_FACTS_SETUP, query) == [expected]


@pytest.mark.parametrize(
    ("dimensions", "expected"),
    [
        (["Customer"], [(1, None, 10), (2, None, 50), (3, 1, None), (4, None, None)]),
        ([], [(1, 60)]),
    ],
    ids=["by-customer", "total"],
)
@pytest.mark.parametrize("mode", ["Fixed", "Relative"])
def test_a_count_of_filtered_rows_in_a_filter_context_over_two_sources(
    mode: str, dimensions: list[str], expected: list[tuple[Any, ...]]
) -> None:
    """The returns over 150 counted by ``expression: "1"`` in a filter
    context of its own, beside the orders on another data source. Its value
    reads no column, so the part computing it was looked for among those
    reaching nothing in particular: by customer, the planning recursed
    without end; in total it was refused (``FEDERATION_UNSUPPORTED_JOIN``)."""
    query = {
        "select": {"dimensions": dimensions, "measures": [f"Big Returns Count {mode}", "Ordered"]}
    }
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


_NO_SHIPMENT_PASSES = {"field": "Shipments.Shipments Amount", "op": "equals", "value": 999}


@pytest.mark.parametrize(
    ("measures", "where", "expected"),
    [
        (["Shipped Fixed", "Ordered"], _NO_SHIPMENT_PASSES, (95, 60)),
        (["Shipped Fixed", "Ordered"], None, (95, 60)),
        (["Shipped Relative", "Ordered"], _NO_SHIPMENT_PASSES, (None, 60)),
        (["Refunds Fixed", "Ordered"], None, (600, 60)),
    ],
    ids=["fixed-none-pass", "fixed", "relative-none-pass", "returns-fixed"],
)
def test_a_measure_computed_apart_beside_one_fact_of_another_source(
    measures: list[str], where: dict[str, Any] | None, expected: tuple[Any, ...]
) -> None:
    """Issue #975 too. With no dimensions, a measure computed apart in a
    filter context of its own has no part of the union of its own; the
    orders' alone were counted, on one data source, and the query was
    refused (``FEDERATION_MULTI_FACT``). Its fact is counted, and gets a
    part of its own."""
    query: dict[str, Any] = {"select": {"measures": measures}}
    if where:
        query["where"] = [where]
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == [expected]
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == [expected]


@pytest.mark.parametrize(
    ("measures", "expected"),
    [
        (["Ordered", "Customer Total Fixed"], (60, 8)),
        (["Ordered", "Customer Total Relative"], (60, 8)),
        (["Ordered", "Customer Total Relative", "Shipped Fixed"], (60, 8, 95)),
        (["Ordered", "Shipped Fixed", "Customer Total Relative"], (60, 95, 8)),
    ],
)
def test_a_measure_computed_apart_is_planned_on_its_own_data_source(
    measures: list[str], expected: tuple[int, ...]
) -> None:
    """The orders on one data source, the customers (with two lookups no
    query reads) on another. A customers' measure in a filter context of
    its own was given the orders' part, which reaches the customers by its
    join, but runs on the orders' database: the part, reading both
    sources, was planned as a query over two sources again and again
    (``RecursionError``). It is computed in a part on the customers' own
    source, whatever the measures are called."""
    query = {"select": {"measures": measures}}
    one = _customer_facts_model(return_shipments=True, customer_lookups=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == [expected]
    two = _customer_facts_model(return_shipments=True, customer_lookups=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == [expected]


@pytest.mark.parametrize("lookups", [False, True], ids=["plain", "unused-joins"])
def test_a_reaggregated_count_of_filtered_rows_keeps_its_rows(lookups: bool) -> None:
    """``Most Big Returns`` reaggregates the count of returns over 150 per
    return, by customer, beside ``Shipped``. With two joins the query never
    reads added to the shipments, the metric's measure, whose value reads
    no column, was taken for none of the facts, and customer 3's return,
    which has no shipment, was lost; beside ``Refunds`` it was back."""
    model = _customer_facts_model(return_shipments=True, shipment_lookups=lookups)
    query = {"select": {"dimensions": ["Customer"], "measures": ["Most Big Returns", "Shipped"]}}
    rows = _outcome(model, _CUSTOMER_FACTS_SETUP, query)
    assert sorted(rows, key=str) == [(1, None, 25), (3, 1, None), (4, None, 70)]


_BY_ORDER = [
    (1, 1, 10, None, 2),
    (2, 2, 50, None, 2),
    (None, 1, None, 25, None),
    (None, 4, None, 70, 2),
]


@pytest.mark.parametrize(
    ("dimensions", "measures", "one_database"),
    [
        (["Order ID", "Customer"], ["Ordered", "Shipped", "Customer Total Fixed"], _BY_ORDER),
        (["Order ID", "Customer"], ["Ordered", "Shipped", "Customer Total Relative"], _BY_ORDER),
        (
            ["Order ID", "Customer"],
            ["Ordered", "Shipped", "Customer Total Of All"],
            [
                (1, 1, 10, None, 8),
                (2, 2, 50, None, 8),
                (None, 1, None, 25, 8),
                (None, 4, None, 70, 8),
            ],
        ),
        (
            ["Order ID", "Customer"],
            ["Ordered", "Shipped", "Customer Total Without Order"],
            [
                (1, 1, 10, None, 2),
                (2, 2, 50, None, 2),
                (None, 1, None, 25, 2),
                (None, 4, None, 70, 2),
            ],
        ),
        (
            ["Shipment ID", "Customer"],
            ["Ordered", "Shipped", "Customer Total Of All"],
            [
                (1, 1, None, 20, 8),
                (2, 4, None, 70, 8),
                (3, 1, None, 5, 8),
                (None, 1, 10, None, 8),
                (None, 2, 50, None, 8),
            ],
        ),
    ],
    ids=[
        "fixed-by-order",
        "relative-by-order",
        "total-by-order",
        "grain-without-order",
        "total-by-shipment",
    ],
)
def test_a_measure_computed_apart_by_dimensions_its_part_does_not_reach_is_refused(
    dimensions: list[str], measures: list[str], one_database: list[tuple[Any, ...]]
) -> None:
    """The orders on another data source. One database computes the
    customers' total by every dimension of the query, and joins it to each
    group on all of them. By order and customer, the customers' part reaches
    no order: it computed the total by customer alone, on four rows without
    an order, the orders' two left without it; its scan reads the orders
    and the customers, of two sources. The part adds its rows to the union
    whatever the measure's ``total`` or ``grain``: a total of all customers,
    or one per customer, came back on rows without an order too. Refused."""
    query = {"select": {"dimensions": dimensions, "measures": measures}}
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == one_database
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert "only some of the query's dimensions" in raised.value.errors[0].message


@pytest.mark.parametrize(
    ("beside", "one_database"),
    [
        (
            "Refunds",
            [
                (1, 1, None, 100, 2),
                (2, 4, None, 100, 2),
                (3, 1, None, None, 2),
                (None, 1, 10, None, None),
                (None, 2, 50, None, 2),
                (None, 3, None, 400, 2),
            ],
        ),
        (
            "Shipped Unreturned",
            [
                (1, 1, None, None, 2),
                (2, 4, None, None, 2),
                (3, 1, None, 5, 2),
                (None, 1, 10, None, None),
                (None, 2, 50, None, 2),
            ],
        ),
    ],
)
def test_a_measure_computed_apart_by_dimensions_of_one_source_is_its_scan(
    beside: str, one_database: list[tuple[Any, ...]]
) -> None:
    """The orders on another data source, by shipment and customer. One
    database computes the customers' total from the shipments, beside the
    customers without a shipment, and joins it to each group on both
    dimensions, adding none. All it reads is on the shop: a part of values
    computes it so, and gives it to the groups the other parts hold. In the
    returns' part, shipment 3, which has no return, was left without it; in
    the shipments' part customer 3, who has no shipment, came back as a row
    of its own; then both were refused."""
    query = {
        "select": {
            "dimensions": ["Shipment ID", "Customer"],
            "measures": ["Ordered", beside, "Customer Total Fixed"],
        }
    }
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == one_database
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == one_database


_BY_SHIPMENT_AND_CUSTOMER = ["Shipment ID", "Customer"]


@pytest.mark.parametrize(
    "measures",
    [
        ["Customer Total Fixed"],
        ["Segmented Total Relative"],
        ["Customer Total Fixed", "Segmented Total Relative"],
    ],
)
def test_measures_of_other_filter_contexts_are_scanned_apart(measures: list[str]) -> None:
    """The customers join their segment by a required join; customer 4 has
    none. A customers' measure filtered on the segment, in a relative
    context, reads it, and its scan keeps the customers with a segment. One
    database scans a fixed total of all customers apart, by its own context,
    and so does a part of values: in one scan with the other, customer 4's
    total was NULL, though each alone was right."""
    query = {
        "select": {
            "dimensions": _BY_SHIPMENT_AND_CUSTOMER,
            "measures": ["Ordered", "Refunds", *measures],
        }
    }
    kw = {"return_shipments": True, "customer_lookups": True, "segments_required": True}
    one = _customer_facts_model(**kw)
    expected = sorted(_outcome(one, _SEGMENTS_SETUP, query), key=str)
    two = _customer_facts_model(**kw, orders_source="crm")
    sources = {"shop": _SEGMENTS_SETUP, "crm": _SEGMENTS_SETUP}
    assert _combined(two, query, sources) == expected
    if "Customer Total Fixed" in measures:
        # Customer 4's shipment 2, with its fixed total.
        assert any(row[:5] == (2, 4, None, 100, 2) for row in expected)


def test_a_group_a_scan_has_none_for_takes_no_default() -> None:
    """The customers' fixed total, 0 where no customer adds to it, by
    shipment and customer, with the orders on another source. One database
    joins its scan to the groups: the group of customer 1's order, of no
    shipment, is no group of the scan, and reads NULL. The combine step gave
    it the measure's default, and a filter on 0 kept it."""
    query: dict[str, Any] = {
        "select": {
            "dimensions": _BY_SHIPMENT_AND_CUSTOMER,
            "measures": ["Ordered", "Refunds", "Customer Total Fixed Or Zero"],
        }
    }
    one = _customer_facts_model(return_shipments=True)
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    assert (None, 1, 10, None, None) in expected
    assert _combined(two, query, sources) == expected
    zero = {**query, "having": [{"field": "Customer Total Fixed Or Zero", "op": "=", "value": 0}]}
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, zero) == []
    assert _combined(two, zero, sources) == []


def test_a_scan_whose_context_drops_a_static_filter_is_refused() -> None:
    """A static filter keeps the shipments of 70. One database resolves the
    customers' fixed total's scan with it, so no customer without a shipment
    is a group of it, and drops it only then: customer 2's total is NULL. A
    part of values planned without the filter read customer 2's total, 2.
    Refused, as before such parts."""
    query = {
        "select": {
            "dimensions": _BY_SHIPMENT_AND_CUSTOMER,
            "measures": ["Ordered", "Refunds", "Customer Total Fixed"],
        }
    }
    big = ModelFilter(
        data_object="Shipments", column="Shipments Amount", operator="equals", value=70
    )
    one = _customer_facts_model(return_shipments=True)
    one = one.model_copy(update={"filters": [big]})
    assert (None, 2, 50, None, None) in _outcome(one, _CUSTOMER_FACTS_SETUP, query)
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    two = two.model_copy(update={"filters": [big]})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize("measure", ["Shipped Total Or Zero", "Shipped Grain Or Zero"])
def test_a_total_or_grain_in_a_filter_context_keeps_its_default(measure: str) -> None:
    """The shipments' total of all customers, or at no grain, 0 where no
    shipment adds to it, beside the orders on another source, under a filter
    no shipment passes. One database gives each customer with an order the
    default, and a filter on 0 keeps both: the combine step gives it too. A
    group only a part of values scanning a measure apart has no value for
    reads NULL, as on one database; a total and a grain are no such part."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", measure]},
        "where": [_is("Shipments.Shipments Amount", 1000)],
        "having": [{"field": measure, "op": "=", "value": 0}],
    }
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query)) == [(1, 10, 0), (2, 50, 0)]
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == [(1, 10, 0), (2, 50, 0)]


def test_a_filled_period_keeps_a_filter_context_measures_default() -> None:
    """By signup month, filled: March, of no order and no shipment, reads the
    shipments' relative total's default, 0, on one database. A part scanning
    the measure apart would give it NULL there, as a group its scan has
    none for: under ``fill`` the measure is computed as before."""
    query = {
        "select": {
            "dimensions": ["Signup Date:month"],
            "measures": ["Ordered", "Shipped Relative Or Zero"],
        },
        "fill": True,
    }
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    expected = sorted(_outcome(one, _SIGNUP_SETUP, query), key=str)
    assert (date(2024, 3, 1), None, 0) in expected
    two = _customer_facts_model(return_shipments=True, signup_dates=True, orders_source="crm")
    sources = {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}
    assert _combined(two, query, sources) == expected


def test_a_measure_of_no_columns_is_not_scanned_apart() -> None:
    """A fixed count of customers written as ``1`` under a filter, beside a
    fixed count of big returns written so too, by shipment and customer. One
    database scans the two together, by their context and their (no)
    columns, whatever their facts; a part of values scans one fact. Not
    scanned apart: refused, as before such parts."""
    query = {
        "select": {
            "dimensions": _BY_SHIPMENT_AND_CUSTOMER,
            "measures": [
                "Ordered",
                "Refunds",
                "Customers Counted Fixed",
                "Big Returns Count Fixed",
            ],
        }
    }
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


def test_a_part_carrying_groups_alone_reports_no_filter() -> None:
    """The orders on another source, by customer, with the shipments' fixed
    total, under a filter on the orders. The total is scanned apart, and the
    shipments' part carrying its groups alone, which cannot apply the
    filter, has no measure to name: one database reports nothing, and the
    warning named none."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped Fixed"]},
        "where": [_is("Orders.Orders ID", 1)],
    }
    one = _customer_facts_model(return_shipments=True)
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    compiled = CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    single = CompilationPipeline().compile(QueryObject.model_validate(query), one, "duckdb")
    assert [w.message for w in compiled.warnings] == [w.message for w in single.warnings] == []
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    assert _combined(two, query, sources) == expected


def test_a_scan_one_database_shares_with_a_measure_of_another_grain_spec_is_not_apart() -> None:
    """By customer, the customers' relative total beside a relative total of
    the customers with a segment, whose grain keeps the customer: the query's
    grain. One database scans the two together, with the segment's required
    join, and customer 4, without a segment, reads NULL for both. The second,
    with a grain, is not scanned apart, so neither is the first: alone, it
    read 2 for customer 4, which a filter above 0 kept."""
    query: dict[str, Any] = {
        "select": {
            "dimensions": ["Customer"],
            "measures": [
                "Customer Total Relative",
                "Segmented Total By Customer",
                "Ordered",
                "Refunds",
            ],
        }
    }
    kw = {"return_shipments": True, "customer_lookups": True, "segments_required": True}
    one = _customer_facts_model(**kw)
    two = _customer_facts_model(**kw, orders_source="crm")
    sources = {"shop": _SEGMENTS_SETUP, "crm": _SEGMENTS_SETUP}
    rows = sorted(_outcome(one, _SEGMENTS_SETUP, query), key=str)
    assert (4, None, None, None, 100) in rows
    assert _combined(two, query, sources) == rows
    above = {**query, "having": [{"field": "Customer Total Relative", "op": ">", "value": 0}]}
    assert _combined(two, above, sources) == [row for row in rows if row[0] != 4]


def test_a_scan_a_sort_key_shares_is_not_apart() -> None:
    """By customer, with a relative total of the customers with a segment,
    sorted by the customers' relative total, which the query does not
    select. One database's sort query scans the two together, with the
    segment's required join: customer 4 has no sort key, and customer 3 comes
    first. Scanned apart, the selected measure left the sort key a part of
    its own, where customer 4 read 2 and came first."""
    query = {
        "select": {
            "dimensions": ["Customer"],
            "measures": ["Ordered", "Refunds", "Segmented Total Relative"],
        },
        "orderBy": [
            {"field": "Customer Total Relative", "direction": "desc"},
            {"field": "Customer", "direction": "desc"},
        ],
        "limit": 1,
    }
    kw = {"return_shipments": True, "customer_lookups": True, "segments_required": True}
    one = _customer_facts_model(**kw)
    two = _customer_facts_model(**kw, orders_source="crm")
    sources = {"shop": _SEGMENTS_SETUP, "crm": _SEGMENTS_SETUP}
    assert _outcome(one, _SEGMENTS_SETUP, query) == [(3, None, 400, 2)]
    assert _combined(two, query, sources, sort=False) == [(3, None, 400, 2)]


@pytest.mark.parametrize(
    ("measures", "key"),
    [
        (["Ordered", "Shipped Relative Or Zero"], None),
        (["Shipped Relative Or Zero"], None),
        (["Ordered", "Shipped Total Or Zero"], None),
        (["Ordered", "Shipped Grain Or Zero"], None),
        (["Ordered", "Shipped"], "Shipped Total Or Zero"),
    ],
)
def test_a_member_only_the_population_adds_is_refused_where_the_parts_cannot_tell_it(
    measures: list[str], key: str | None
) -> None:
    """By customer, the customers ordering counted over every customer
    (``population: dimension``), beside a measure of the shipments with a
    filter context and a ``defaultValue``, a ``total`` or a ``grain``. One
    database gives customer 3, a member without orders or shipments, the
    measure's value over no rows, 0, and customer 2, with an order and no
    shipment, the filter context's NULL. The orders on another data source,
    the parts' union cannot tell customer 3's row from a row of the facts:
    it gave the total of all shipments, 95, and customer 2 the default, 0.
    Refused, also where the query only sorts by such a measure: sorted by
    the total, customer 3 came before customer 4 (#978)."""
    query: dict[str, Any] = {
        "select": {"dimensions": ["Customer"], "measures": ["Every Customer", *measures]}
    }
    if key is not None:
        query["orderBy"] = [{"field": key, "direction": "desc"}, {"field": "Customer"}]
    one = _customer_facts_model(return_shipments=True)
    rows = _outcome(one, _CUSTOMER_FACTS_SETUP, query)
    if key is None:
        assert sorted(rows, key=str)[2] == (3, 0, *([None] * (len(measures) - 1)), 0)
    else:
        assert [row[0] for row in rows] == [1, 2, 4, 3]
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert "population: dimension" in raised.value.errors[0].message


def test_a_member_only_the_population_adds_reads_what_the_parts_give_it() -> None:
    """Beside the same population, the shipments' sum, their relative sum
    without a default and their count read on a member's row what they read
    on a row of the facts without shipments: NULL, NULL and 0. The parts
    give it the same, over two data sources too."""
    query = {
        "select": {
            "dimensions": ["Customer"],
            "measures": [
                "Every Customer",
                "Ordered",
                "Shipped",
                "Shipped Relative",
                "Shipments Count",
            ],
        }
    }
    one = _customer_facts_model(return_shipments=True)
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    assert (3, 0, None, None, None, 0) in expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


@pytest.mark.parametrize(
    "measure", ["Shipped Relative Or Zero", "Shipped Total Or Zero", "Shipments Count"]
)
def test_a_member_only_the_population_adds_over_one_fact_is_answered(measure: str) -> None:
    """The customers on another data source than the shipments, by customer,
    the customers shipping counted over every customer beside a measure of
    the shipments. One fact: the combine step computes the population as one
    database does, and gives customers 2 and 3, without shipments, the
    measure's value over no rows, 0, as one database does."""
    query = {"select": {"dimensions": ["Customer"], "measures": ["Every Shipper", measure]}}
    one = _customer_facts_model(return_shipments=True)
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    assert [row[2] for row in expected[1:3]] == [0, 0]
    two = _customer_facts_model(return_shipments=True, customers_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


_SHIPMENT_1 = {"field": "Shipment ID", "op": "equals", "value": 1}


@pytest.mark.parametrize(
    ("measure", "where", "row"),
    [
        ("Shipped Fixed", [_SHIPMENT_1], (4, 0, None, None)),
    ],
)
def test_a_member_row_a_measure_reads_otherwise_is_refused(
    measure: str, where: list[dict[str, Any]], row: tuple[Any, ...]
) -> None:
    """By customer, the customers shipping counted over every customer, beside
    the orders, the shipments on another data source. On a member's row that
    only the population adds, one database gives the shipments' FIXED total
    under a filter on shipment 1 NULL: customer 4 has no such shipment. The
    parts gave the total of customer 4's other shipments, 70, which a sort by
    it put first. Refused (#978)."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Every Shipper", "Ordered", measure]},
        "where": where,
    }
    one = _customer_facts_model(return_shipments=True)
    assert row in _outcome(one, _CUSTOMER_FACTS_SETUP, query)
    two = _customer_facts_model(return_shipments=True, shipments_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert f"'{measure}'" in raised.value.errors[0].message


@pytest.mark.parametrize(
    ("measure", "where"),
    [("Shipped Fixed", []), ("Shipped Relative", [_SHIPMENT_1]), ("Shipments Count", [])],
)
def test_a_member_row_a_measure_reads_alike_is_answered(
    measure: str, where: list[dict[str, Any]]
) -> None:
    """The same, beside the shipments' FIXED total without a filter, their
    relative total under one, which it keeps, and their count: on a member's
    row only the population adds, the parts give them what one database
    does, NULL and 0."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Every Shipper", "Ordered", measure]},
        "where": where,
    }
    one = _customer_facts_model(return_shipments=True)
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    two = _customer_facts_model(return_shipments=True, shipments_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


@pytest.mark.parametrize(
    ("metric", "values"),
    [
        ("Prior Ordered", [None, 10, None, 50]),
        ("Average Ordered Or Zero", [10, 30, 30, 20]),
        ("Recent Ordered Or Zero", [10, 50, None, 0]),
        ("Running Ordered", None),
        ("Running Orders Count", None),
        ("Recent Orders Count", None),
        ("Previous Best", None),
    ],
)
def test_a_metric_across_periods_beside_member_rows(metric: str, values: list[Any] | None) -> None:
    """By signup date, the customers ordering counted over every customer
    beside the shipments, the orders on another data source. One database
    computes the orders' lag, and their running average with a default of
    0, over the rows of the facts and leaves out March, a member's row only
    the population adds: April's lag read February's orders, 50, and the
    average stayed 30 in March. The parts took March as a period of the lag
    (April read NULL), and its 0 into the average (20 in March) and into
    March's sum of one period, NULL on one database, of no rows. Refused,
    with the *values* one database gives. A running total of the orders,
    without a default, adds nothing for March; a running or rolling count of
    them is a count, 0 over no rows on one database too; and a lag of the
    largest order runs over the reaggregate's rows, as on one database: those
    are answered."""
    query = {
        "select": {
            "dimensions": ["Signup Date"],
            "measures": ["Every Customer", "Shipped", metric],
        }
    }
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    expected = sorted(_outcome(one, _SIGNUP_SETUP, query), key=str)
    two = _customer_facts_model(return_shipments=True, signup_dates=True, orders_source="crm")
    if values is None:
        sources = {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}
        assert _combined(two, query, sources) == expected
        return
    assert [row[-1] for row in expected] == values
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize(
    ("dimensions", "measures", "source"),
    [
        ([], ["All Shipments"], "shipments"),
        ([], ["All Shipments", "Ordered"], "shipments"),
        (["Customer"], ["Every Shipper", "Shipments Or Seven"], "customers"),
        (["Customer"], ["Every Shipper", "Distinct Shipments Or Seven"], "customers"),
        (["Customer"], ["Every Shipper", "Ordered", "Shipments Or Seven"], "shipments"),
    ],
)
def test_a_population_beside_a_count_with_a_default_is_refused(
    dimensions: list[str], measures: list[str], source: str
) -> None:
    """The shipments' count, or distinct count, with a ``defaultValue`` of 7,
    beside a metric over every customer (``population: dimension``). One
    database gives a customer without shipments the default: summed over
    every customer, 17 in all, and 7 on the row of customer 3, which only
    the population adds. The combined legs count 0: 3 in all, and 0 on that
    row. Refused, with the customers or the shipments on another data
    source, over one fact or several (#978)."""
    query = {"select": {"dimensions": dimensions, "measures": measures}}
    one = _customer_facts_model(return_shipments=True)
    rows = _outcome(one, _CUSTOMER_FACTS_SETUP, query)
    if dimensions:
        assert [row[-1] for row in rows if row[0] == 3] == [7]
    else:
        assert rows[0][0] == 17
    two = _customer_facts_model(return_shipments=True, **{f"{source}_source": "crm"})
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_METRIC"]


@pytest.mark.parametrize("source", ["customers", "shipments"])
@pytest.mark.parametrize("measure", ["Shipments Or Seven", "Distinct Shipments Or Seven"])
@pytest.mark.parametrize("empty", [False, True])
def test_a_count_with_a_default_beside_a_population_without_dimensions_is_answered(
    source: str, measure: str, empty: bool
) -> None:
    """Without dimensions, the customers shipping counted over every customer
    add no row: the shipments' count with a ``defaultValue`` of 7 beside them
    reads the query's one row, 3 shipments, or 0 without any, as on one
    database. Answered, with the customers or the shipments on another data
    source."""
    query = {"select": {"measures": ["Every Shipper", measure]}}
    setup = _CUSTOMER_FACTS_SETUP + ("DELETE FROM shipments;\n" if empty else "")
    one = _customer_facts_model(return_shipments=True)
    expected = _outcome(one, setup, query)
    assert expected == [(0, 0)] if empty else expected == [(2, 3)]
    two = _customer_facts_model(return_shipments=True, **{f"{source}_source": "crm"})
    assert _combined(two, query, {"shop": setup, "crm": setup}) == expected


@pytest.mark.parametrize("source", ["customers", "shipments"])
def test_a_count_with_a_default_another_reaggregate_reads_is_answered(source: str) -> None:
    """By signup date, the customers shipping counted over every customer,
    beside the most shipments of a customer, a reaggregate of the count with
    a ``defaultValue`` of 7 over the shipments' own groups. That count is
    read before the population adds members, so the months without shipments
    read NULL, as on one database: answered, with the customers or the
    shipments on another data source."""
    query = {
        "select": {
            "dimensions": ["Signup Date"],
            "measures": ["Every Shipper", "Peak Shipments"],
        }
    }
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    expected = sorted(_outcome(one, _SIGNUP_SETUP, query), key=str)
    assert [row[-1] for row in expected] == [2, None, None, 1]
    two = _customer_facts_model(
        return_shipments=True, signup_dates=True, **{f"{source}_source": "crm"}
    )
    assert _combined(two, query, {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}) == expected


def test_a_part_carrying_groups_alone_reports_a_static_filter_for_their_measures() -> None:
    """A static filter on the orders, which the shipments do not reach, by
    customer, with the shipments' relative total scanned apart. One database
    reports it not applied to that total, for the leg carrying its groups;
    so does the part carrying them, which has no measure of its own."""
    query = {"select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped Relative"]}}
    first = ModelFilter(data_object="Orders", column="Orders ID", operator="equals", value=1)
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    two = two.model_copy(update={"filters": [first]})
    compiled = CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [w.code for w in compiled.warnings] == ["STATIC_FILTER_NOT_APPLIED"]
    assert "'Shipped Relative'" in compiled.warnings[0].message


def test_a_formula_over_a_reaggregate_and_a_filter_context_measure_is_refused() -> None:
    """The largest shipment, a reaggregate, plus the customers' fixed total,
    in a filter context of its own, in one formula, by shipment and customer,
    beside the orders on another data source. One database refuses it: the
    formula reads that total at the query grain, before its scan runs. So
    does the combine step, though a part computed the total apart: it gave
    five rows. Side by side, the three are answered on both."""
    formula = {
        "select": {
            "dimensions": ["Shipment ID", "Customer"],
            "measures": ["Ordered", "Largest Shipment Plus Customers"],
        }
    }
    side_by_side = {
        "select": {
            "dimensions": ["Shipment ID", "Customer"],
            "measures": ["Ordered", "Largest Shipment", "Customer Total Fixed"],
        }
    }
    one = _customer_facts_model(return_shipments=True)
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    refused = ["REAGGREGATE_COMBINATION_NOT_SUPPORTED"]
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, formula) == refused
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(formula), two, "duckdb")
    assert [e.code for e in raised.value.errors] == refused
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    expected = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, side_by_side), key=str)
    assert _combined(two, side_by_side, sources) == expected


@pytest.mark.parametrize(
    ("signup_dates", "dimensions", "measures", "key", "code"),
    [
        (
            False,
            ["Shipment ID", "Customer"],
            ["Ordered", "Largest Shipment", "Customer Total Fixed"],
            "Largest Shipment Plus Customers",
            "REAGGREGATE_COMBINATION_NOT_SUPPORTED",
        ),
        (
            True,
            ["Signup Date"],
            ["Ordered", "Shipped"],
            "Prior Ordered Plus One",
            "INCOMPATIBLE_COMBINATION",
        ),
    ],
)
def test_a_sort_key_one_database_refuses_selected_is_refused(
    signup_dates: bool, dimensions: list[str], measures: list[str], key: str, code: str
) -> None:
    """Sorted by a derived metric it does not select, over a reaggregate and
    a measure in a filter context, or over a window metric beside two facts,
    a query over two sources returned rows. One database computes the sort
    key in a query of its own, with it selected, and refuses that query as
    it refuses the metric selected: so does the combine step now."""
    query = {
        "select": {"dimensions": dimensions, "measures": measures},
        "orderBy": [{"field": key, "direction": "desc"}],
        "limit": 1,
    }
    setup = _SIGNUP_SETUP if signup_dates else _CUSTOMER_FACTS_SETUP
    kw = {"return_shipments": True, "signup_dates": signup_dates}
    assert _outcome(_customer_facts_model(**kw), setup, query) == [code]
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(
            QueryObject.model_validate(query),
            _customer_facts_model(**kw, orders_source="crm"),
            "duckdb",
        )
    assert [e.code for e in raised.value.errors] == [code]


def test_a_sort_key_one_database_takes_is_still_answered() -> None:
    """Sorted by the orders' lag along the signup date, which the query does
    not select, beside the orders alone: one database's sort query takes
    it, and the combine step sorts the rows as one database does."""
    query = {
        "select": {"dimensions": ["Signup Date"], "measures": ["Ordered"]},
        "orderBy": [{"field": "Prior Ordered Plus One", "direction": "desc"}],
        "limit": 2,
    }
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    two = _customer_facts_model(return_shipments=True, signup_dates=True, orders_source="crm")
    sources = {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}
    expected = _outcome(one, _SIGNUP_SETUP, query)
    assert len(expected) == 2
    assert _combined(two, query, sources, sort=False) == expected


@pytest.mark.parametrize("measure", ["Customer Total Of All", "Customer Total Without Order"])
def test_a_measure_computed_apart_by_dimensions_its_fact_reaches_is_answered(
    measure: str,
) -> None:
    """The orders on another data source, by customer, which the customers
    reach: a customers' total of all of them, or one per customer, is
    computed over two sources as on one."""
    query = {"select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped", measure]}}
    total = 8 if measure == "Customer Total Of All" else 2
    expected = [
        (1, 10, 25, total),
        (2, 50, None, total),
        (3, None, None, total),
        (4, None, 70, total),
    ]
    one = _customer_facts_model(return_shipments=True)
    assert sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


def _both(*conditions: dict[str, Any]) -> dict[str, Any]:
    """The AND group of *conditions*."""
    return {"logic": "and", "filters": list(conditions)}


@pytest.mark.parametrize(
    ("measure", "where", "expected"),
    [
        (
            "Refunds Excluding",
            _both(_is("Returns.Returns Amount", 100), _is("Customers.Customers ID", 1)),
            [(10, 600)],
        ),
        (
            "Refunds Of Customers",
            _both(_is("Returns.Returns Amount", 400), _is("Customers.Customers ID", 1)),
            [(10, None)],
        ),
        (
            "Refunds Excluding Orders",
            _both(
                {"field": "Orders.Orders Amount", "op": "gt", "value": 0},
                _is("Customers.Customers ID", 1),
            ),
            None,
        ),
    ],
    ids=["excluded-whole", "kept-whole", "dropped-in-part"],
)
def test_a_filter_context_keeps_or_drops_a_filter_group_whole_over_two_sources(
    measure: str, where: dict[str, Any], expected: list[tuple[Any, ...]] | None
) -> None:
    """The orders on another data source. A filter context keeps or drops
    a filter of the query whole, an AND group too: excluding the returns'
    amount drops ``Returns Amount = 100 AND Customer = 1``, all refunds
    (600); keeping the customer keeps ``Returns Amount = 400 AND Customer =
    1``, none. Split into its conditions, the returns' part applied the
    customer alone (100). Of a group whose orders' amount the returns' part
    cannot apply, it would keep the customer, which one database drops
    with the group: refused (``None``)."""
    query = {"select": {"measures": ["Ordered", measure]}, "where": [where]}
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    one = _customer_facts_model(return_shipments=True)
    if expected is None:
        assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == [(10, 600)]
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
        assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
        return
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == expected
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected


_AMOUNT_100 = _is("Returns.Returns Amount", 100)


@pytest.mark.parametrize(
    ("metric", "where", "expected"),
    [
        (
            "Most Refunds Excluding",
            _both(_AMOUNT_100, _is("Shipments.Shipments ID", 1)),
            [(60, 300)],
        ),
        (
            "Most Refunds Of Customers",
            _both(_AMOUNT_100, _is("Customers.Customers ID", 1)),
            [(10, 100)],
        ),
        (
            "Refunds Where Refunds Excluding Over 250",
            _both(_AMOUNT_100, _is("Shipments.Shipments ID", 1)),
            [(60, 100)],
        ),
        (
            "Refunds Where Refunds Of Customers Over 250",
            _both(_AMOUNT_100, _is("Customers.Customers ID", 1)),
            [(10, None)],
        ),
    ],
    ids=["measure-excluding", "measure-keeping", "having-excluding", "having-keeping"],
)
def test_a_reaggregate_over_a_filter_context_keeps_or_drops_a_filter_group_whole(
    metric: str, where: dict[str, Any], expected: list[tuple[Any, ...]]
) -> None:
    """The orders on another data source; customer 1 has a second return,
    of 200. A reaggregate metric's first stage is planned in the returns'
    part, its measure and the measures of its ``having`` under their filter
    contexts, which keep or drop an AND group whole: excluding the returns'
    amount drops ``Returns Amount = 100 AND Shipment = 1``, and customer 1's
    refunds are 300; keeping only the customer keeps ``Returns Amount = 100
    AND Customer = 1``, and they are 100. The part split the group, as no
    measure it selects has a filter context: 100 and 300, and the ``having``
    kept the wrong customers."""
    setup = _CUSTOMER_FACTS_SETUP + "INSERT INTO returns VALUES (4, 1, 3, 200);\n"
    query = {"select": {"measures": ["Ordered", metric]}, "where": [where]}
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, setup, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    assert _combined(two, query, {"shop": setup, "crm": setup}) == expected


_BY_REFUNDS = [(1, 10, 25), (4, None, 70), (2, 50, None)]


@pytest.mark.parametrize("key", ["Refunds", "Most Refunds Excluding"])
@pytest.mark.parametrize(
    ("direction", "limit", "expected"),
    [
        ("desc", None, _BY_REFUNDS),
        ("asc", None, [_BY_REFUNDS[1], _BY_REFUNDS[0], _BY_REFUNDS[2]]),
        ("desc", 2, _BY_REFUNDS[:2]),
    ],
    ids=["desc", "asc", "desc-limit"],
)
def test_a_measure_the_query_only_sorts_by_adds_no_row_over_two_sources(
    key: str, direction: str, limit: int | None, expected: list[tuple[Any, ...]]
) -> None:
    """The orders on another data source; customer 1 has a second return,
    of 200. Ordered and shipped per customer, sorted by the customers'
    refunds, or their sum per customer, neither selected: one database
    joins the query with the key selected to the query's rows, and adds
    none, customer 3's returns without an order or a shipment included.
    Over two sources the returns' refunds were refused, as of a fact no
    selected measure is of, and the metric, in the shipments' part through
    the return each shipment has, brought customer 3 in as a row."""
    setup = _CUSTOMER_FACTS_SETUP + "INSERT INTO returns VALUES (4, 1, 3, 200);\n"
    query: dict[str, Any] = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": key, "direction": direction}],
        **({"limit": limit} if limit else {}),
    }
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, setup, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    assert _combined(two, query, {"shop": setup, "crm": setup}, sort=False) == expected


@pytest.mark.parametrize("key", ["Customers Counted", "Customer Total Fixed"])
def test_a_measure_the_query_only_sorts_by_through_another_fact_is_refused(key: str) -> None:
    """The orders on another data source, by customer and return: one
    database counts the customers through the returns, which reach both
    dimensions, or computes their total from them, as no customers' part
    does. Sorted by one, the query is refused, as when it is selected."""
    query = {
        "select": {"dimensions": ["Customer", "Return ID"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": key, "direction": "desc"}],
    }
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


@pytest.mark.parametrize(
    ("dimensions", "measures", "order", "where", "expected"),
    [
        (
            ["Customer"],
            ["Ordered", "Double Fixed"],
            {"field": "Shipped Fixed", "direction": "desc"},
            [],
            [(4, None, Decimal("140.00")), (1, 10, Decimal("50.00")), (2, 50, None)],
        ),
        (
            ["Customer"],
            ["Ordered", "Shipped"],
            {"field": "Shipped Fixed", "direction": "asc"},
            [_is("Shipments.Shipments Amount", 70)],
            [(1, 10, None), (4, None, 70), (2, 50, None)],
        ),
        ([], ["Ordered", "Shipped"], {"field": "Shipments Count"}, [], [(60, 95)]),
    ],
    ids=["selected-metric-reads-it", "fixed-outside-the-filter", "no-dimensions"],
)
def test_a_measure_the_query_sorts_by_whose_fact_has_a_part_is_computed_there(
    dimensions: list[str],
    measures: list[str],
    order: dict[str, Any],
    where: list[dict[str, Any]],
    expected: list[tuple[Any, ...]],
) -> None:
    """The orders on another data source. A measure the query sorts by, of
    a fact with a part of its own, is computed in that part, as before: a
    component of a selected metric (the shipments' total, doubled) brought
    customer 3, who has no shipment, as a row of a part of values; a
    ``FIXED`` total there, under a filter on the shipments' amount, lost
    customer 1's 25, which the part's other scans keep; and without
    dimensions its matching was empty SQL."""
    query = {
        "select": {"dimensions": dimensions, "measures": measures},
        "orderBy": [order],
        "where": where,
    }
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources, sort=False) == expected


def test_a_metric_the_query_only_sorts_by_over_a_measure_it_selects_nothing_for_is_refused() -> (
    None
):
    """The orders on another data source. A derived metric is computed in
    the combine step from the columns of what it reads: sorted by and not
    selected, twice the shipments' fixed total read a measure the query
    computes for nothing it selects, no column there (an unknown measure).
    Refused: selected, it is computed as such."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": "Double Fixed", "direction": "desc"}],
    }
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert "reads 'Shipped Fixed'" in raised.value.errors[0].message
    assert raised.value.errors[0].hint == "Select 'Double Fixed' to order by it."


@pytest.mark.parametrize("metric", ["Most Big Returns Again", "Every Customer"])
def test_a_metric_the_query_only_sorts_by_over_two_sources_adds_no_row(metric: str) -> None:
    """The orders on another data source, three customers ordered by a
    metric the query does not select. A derived metric over a reaggregate
    one reads it from a part of values of the returns, which gives each
    customer its value, NULL but customer 3's, which no other part holds. A
    reaggregate metric over every customer (``population: dimension``), its
    own fact's or not, is computed in a part of values too: in the orders'
    part, customer 3, without an order, came in, sorted first."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": metric, "direction": "desc"}, {"field": "Customer"}],
        "limit": 3,
    }
    expected = [(1, 10, 25), (2, 50, None), (4, None, 70)]
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources, sort=False) == expected


@pytest.mark.parametrize(
    ("metric", "key"),
    [
        ("Prior Ordered", "Refunds"),
        ("Running Ordered", "Refunds"),
        ("Prior Ordered", "Every Customer"),
    ],
)
def test_a_window_sorted_by_beside_a_sort_key_of_a_part_of_values_is_refused(
    metric: str, key: str
) -> None:
    """The orders on another data source, by signup month, sorted by the
    orders' lag and by the refunds, neither selected. One database computes
    both in one query with them selected, whose union has March, of customer
    3's return alone: April's lag read March, NULL, and February came first.
    The refunds' part of values adds no month, and the lag of April read
    February: April came first. Refused, with a running total too, and
    beside every customer, a member of no other part; the lag alone, or
    selected, sorts as on one database."""
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    two = _customer_facts_model(return_shipments=True, signup_dates=True, orders_source="crm")
    sources = {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}
    query: dict[str, Any] = {
        "select": {"dimensions": ["Signup Date:month"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [
            {"field": metric, "direction": "desc"},
            {"field": key, "direction": "desc"},
            {"field": "Signup Date"},
        ],
        "limit": 1,
    }
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert raised.value.errors[0].hint == f"Select '{metric}' or '{key}' to order by them."
    if (metric, key) == ("Prior Ordered", "Refunds"):
        assert _outcome(one, _SIGNUP_SETUP, query) == [(date(2024, 2, 1), 50, None)]
    for shown in (
        {**query, "orderBy": [query["orderBy"][0], query["orderBy"][2]]},
        {**query, "select": {**query["select"], "measures": ["Ordered", "Shipped", metric]}},
    ):
        expected = _outcome(one, _SIGNUP_SETUP, shown)
        assert _combined(two, shown, sources, sort=False) == expected


@pytest.mark.parametrize("shown", [[], ["Previous Best"]], ids=["alone", "beside_the_lag"])
def test_a_derived_metric_around_a_window_sorted_by_beside_a_sort_key_is_refused(
    shown: list[str],
) -> None:
    """The largest order per customer, by signup month, sorted by one more
    than its lag and by the refunds. The combine step computes the derived
    metric, and the lag in it, over the months the parts hold: April's lag
    read February, not the refunds' March, which one database's sort query
    has. Refused, as sorting by the lag itself is, whether the lag is
    selected or not; sorted by the derived metric alone, as on one database."""
    one = _customer_facts_model(return_shipments=True, signup_dates=True)
    two = _customer_facts_model(return_shipments=True, signup_dates=True, orders_source="crm")
    sources = {"shop": _SIGNUP_SETUP, "crm": _SIGNUP_SETUP}
    by_month = ["Signup Date:month"]
    query: dict[str, Any] = {
        "select": {"dimensions": by_month, "measures": ["Best Ordered", "Shipped", *shown]},
        "orderBy": [
            {"field": "Adjusted Prior", "direction": "desc"},
            {"field": "Refunds", "direction": "desc"},
            {"field": "Signup Date"},
        ],
        "limit": 1,
    }
    assert _outcome(one, _SIGNUP_SETUP, query)[0][:2] == (date(2024, 2, 1), 50)
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
    assert "ordered by metric 'Adjusted Prior' and by 'Refunds'" in raised.value.errors[0].message
    alone = {**query, "orderBy": [query["orderBy"][0], query["orderBy"][2]]}
    assert _combined(two, alone, sources, sort=False) == _outcome(one, _SIGNUP_SETUP, alone)


_CUSTOMER_5 = "INSERT INTO customers VALUES (5, 2);\nINSERT INTO shipments VALUES (4, 5, 600);\n"


@pytest.mark.parametrize(
    ("setup", "measures", "order", "where", "limit", "expected"),
    [
        (
            "",
            ["Ordered", "Refunds"],
            [{"field": "Shipped Fixed"}, {"field": "Customer", "direction": "desc"}],
            [_is("Shipments.Shipments Amount", 70)],
            1,
            [(1, 10, None)],
        ),
        (
            _CUSTOMER_5,
            ["Ordered", "Refunds"],
            [{"field": "Largest Shipment Per Return", "direction": "desc"}, {"field": "Customer"}],
            [],
            None,
            [(4, None, 100), (1, 10, 100), (2, 50, None), (3, None, 400)],
        ),
    ],
    ids=["fixed-of-a-third-fact", "reaggregate-of-another-fact"],
)
def test_a_sort_key_over_two_sources_sorts_as_on_one(
    setup: str,
    measures: list[str],
    order: list[dict[str, Any]],
    where: list[dict[str, Any]],
    limit: int | None,
    expected: list[tuple[Any, ...]],
) -> None:
    """The orders on another data source. The shipments' ``FIXED`` total,
    in a part of values beside the orders and the returns, keeps customer
    1's 25 outside a filter on the shipments' amount, as its scan does on
    one database; a reaggregate of the shipments per return is computed in
    a part of values of its own, not in the returns' part, where customer
    5, with a shipment alone, became a row."""
    data = _CUSTOMER_FACTS_SETUP + setup
    query: dict[str, Any] = {
        "select": {"dimensions": ["Customer"], "measures": measures},
        "orderBy": order,
        "where": where,
        **({"limit": limit} if limit else {}),
    }
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, data, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    assert _combined(two, query, {"shop": data, "crm": data}, sort=False) == expected


def test_a_reaggregate_over_a_reaggregate_only_a_sort_key_reads_adds_no_row() -> None:
    """The orders on another data source. Sorted by the most big returns per
    customer, itself a reaggregate of a reaggregate, the inner one was
    computed in a part of rows, which brought customer 3 in."""
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": "Most Big Returns Per Customer", "direction": "desc"}],
    }
    one = _customer_facts_model(return_shipments=True)
    single = sorted(_outcome(one, _CUSTOMER_FACTS_SETUP, query), key=str)
    assert single == [(1, 10, 25), (2, 50, None), (4, None, 70)]
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == single


def test_a_sort_key_of_a_fact_with_a_part_is_refused_where_selecting_it_is() -> None:
    """The orders on another data source, by customer and order. The
    shipments' FIXED total, sorted by, is refused as when it is selected:
    its filter context groups it by the order, which the shipments do not
    reach (one database refuses it too, and so its error is one database's)."""
    query = {
        "select": {"dimensions": ["Customer", "Order ID"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": "Shipped Fixed", "direction": "desc"}],
    }
    one = _customer_facts_model(return_shipments=True)
    refused = ["UNREACHABLE_REQUIRED_OBJECT"]
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == refused
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == refused


def test_a_federated_result_depends_on_every_table_its_parts_read() -> None:
    """The returns reach their customers through accounts; the orders are on
    another data source. Sorted by the refunds, not selected, the returns'
    part joins the accounts, which the query's resolution does not: the
    result cache depended on the query's tables alone, so a changed account
    left the cached order standing."""
    objects = _objects(
        {
            "Customers": [],
            "Accounts": [_join("Accounts", "Customers")],
            "Orders": [_join("Orders", "Customers")],
            "Shipments": [_join("Shipments", "Customers")],
            "Returns": [_join("Returns", "Accounts")],
        },
        {"Orders": "crm"},
    )
    model = _yaml_model(
        {
            "version": "1.0",
            "settings": {"defaultDataSource": "shop"},
            "dataObjects": objects,
            "dimensions": {
                "Customer": {
                    "dataObject": "Customers",
                    "column": "Customers ID",
                    "resultType": "int",
                }
            },
            "measures": {
                "Ordered": _summed("Orders"),
                "Shipped": _summed("Shipments"),
                "Refunds": _summed("Returns"),
            },
        }
    )
    query = {
        "select": {"dimensions": ["Customer"], "measures": ["Ordered", "Shipped"]},
        "orderBy": [{"field": "Refunds", "direction": "desc"}],
        "limit": 1,
    }
    compiled = CompilationPipeline().compile(QueryObject.model_validate(query), model, "duckdb")
    assert compiled.federation is not None
    read = {t for leg in compiled.federation.legs for t in leg.physical_tables}
    assert "accounts" in {t.rsplit(".", 1)[-1] for t in read}
    assert read <= set(compiled.physical_tables)


def test_a_measure_a_selected_reaggregate_reads_is_a_sort_key_of_its_own() -> None:
    """The orders on another data source; customer 1 has a second return,
    of 200. A reaggregate metric reads its measure in a first stage of its
    own, as no column: sorted by the refunds it reaggregates, the query had
    no column to sort by, and the combine step read a table no part made.
    The refunds are a sort key all the same."""
    setup = _CUSTOMER_FACTS_SETUP + "INSERT INTO returns VALUES (4, 1, 3, 200);\n"
    measures = ["Ordered", "Shipped", "Refunds Where Refunds Excluding Over 250"]
    query = {
        "select": {"dimensions": ["Customer"], "measures": measures},
        "orderBy": [{"field": "Refunds", "direction": "desc"}],
    }
    expected = [(3, None, None, 400), (1, 10, 25, 300), (4, None, 70, None), (2, 50, None, None)]
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, setup, query) == expected
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    assert _combined(two, query, {"shop": setup, "crm": setup}, sort=False) == expected


@pytest.mark.parametrize(
    ("dimensions", "measures", "key"),
    [
        (["Customer", "Order ID"], ["Ordered", "Shipments Count"], "Refunds Without Order"),
        (
            ["Customer", "Order ID", "Shipment ID"],
            ["Ordered", "Shipped"],
            "Customer Total Without Order",
        ),
    ],
    ids=["grain-of-another-fact", "context-grain"],
)
def test_a_sort_key_at_a_grain_of_its_own_and_of_no_selected_fact_is_refused(
    dimensions: list[str], measures: list[str], key: str
) -> None:
    """The orders on another data source. A measure with a ``grain`` gives
    its value to every group sharing it, which a part of values, giving it
    only to the groups it holds, would not: the refunds per customer reached
    no order's row. Of a fact no selected measure is of, it is refused, as
    before such parts."""
    query = {
        "select": {"dimensions": dimensions, "measures": measures},
        "orderBy": [{"field": key, "direction": "desc"}],
    }
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    with pytest.raises(ResolutionError) as raised:
        CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
    assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]


_RETURN_NOT_SET = {"field": "Returns.Returns ID", "op": "notset"}


@pytest.mark.parametrize(
    ("dimensions", "measures", "where", "expected"),
    [
        (
            [],
            ["Customer Total Fixed", "Shipped", "Ordered"],
            _shipped_or(400, 999),
            [(8, None, 60)],
        ),
        (
            ["Customer"],
            ["Shipped", "Customer Total Relative", "Ordered"],
            _is("Customers.Customers ID", 1),
            [(1, 25, 2, 10)],
        ),
        ([], ["Customer Total Relative", "Shipped", "Ordered"], _shipped_or(400, 999), None),
        (
            [],
            ["Customer Total Relative", "Shipped Big Returns", "Ordered"],
            _shipped_or(400, 999),
            None,
        ),
        (["Customer"], ["Shipped", "Customer Total Relative", "Ordered"], _RETURN_NOT_SET, None),
        (["Customer"], ["Shipped", "Customer Total Fixed", "Ordered"], _RETURN_NOT_SET, None),
    ],
    ids=[
        "fixed-total",
        "relative-customer-filter",
        "relative-own-part",
        "relative-shipments-part",
        "relative-by-customer",
        "fixed-groups-by-customer",
    ],
)
def test_a_measure_computed_apart_over_two_sources_applies_what_one_database_does(
    dimensions: list[str],
    measures: list[str],
    where: dict[str, Any],
    expected: list[tuple[Any, ...]] | None,
) -> None:
    """The orders on another data source. A customers' total in a ``FIXED``
    context keeps no filter, and is computed as on one database. In a
    ``RELATIVE`` context it keeps the query's filter, which one database
    applies to the customers' own rows, through their returns (2). In a
    part of its own that reaches no return it read every customer (8); in
    the shipments' part, the customers the shipments passing the filter
    reach (NULL). By customer, the customers' part shows the groups, which
    one database filters by every filter, a ``FIXED`` measure's too: it
    showed customers without an unreturned shipment. Each is refused, where
    the customers' part cannot apply the filter (``None``)."""
    query = {"select": {"dimensions": dimensions, "measures": measures}, "where": [where]}
    two = _customer_facts_model(return_shipments=True, orders_source="crm")
    if expected is None:
        with pytest.raises(ResolutionError) as raised:
            CompilationPipeline().compile(QueryObject.model_validate(query), two, "duckdb")
        assert [e.code for e in raised.value.errors] == ["FEDERATION_UNSUPPORTED_QUERY"]
        return
    one = _customer_facts_model(return_shipments=True)
    assert _outcome(one, _CUSTOMER_FACTS_SETUP, query) == expected
    sources = {"shop": _CUSTOMER_FACTS_SETUP, "crm": _CUSTOMER_FACTS_SETUP}
    assert _combined(two, query, sources) == expected
