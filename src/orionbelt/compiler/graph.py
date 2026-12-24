# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Join graph: data objects as nodes, joins as edges. Uses networkx for path resolution."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import islice

import networkx as nx

from orionbelt.ast.nodes import BinaryOp, ColumnRef, Expr
from orionbelt.ast.nodes import JoinType as ASTJoinType
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import UsePathName
from orionbelt.models.semantic import Cardinality, DataObject, SemanticModel


class Roles(frozenset[str]):
    """The ``via``s of several selected roles of one data object.

    A plan reads the one it reaches, its own fact's where it reaches more:
    each fact shows its own role. Paths named to one target from several
    objects are a plain ``frozenset``, with no such preference: two of them
    a plan reaches are a tie however the plan starts.
    """


class Named(str):
    """The object a query names a path from, as a waypoint.

    The path is the query's where its plan reaches that object on its own: not
    only through the target, nor by a many-to-many join walked backwards. Such
    an entry is about another fact (the sales' date, in a query on the returns)
    and would join its rows in. A dimension's ``via`` is a plain ``str``.
    """


#: How a target is entered: through one object, or, where a query names paths
#: to it from several (a ``frozenset``) or selects several of its roles
#: (:class:`Roles`), through whichever of them a plan reaches
#: (:meth:`JoinGraph.find_join_path`).
Waypoint = str | frozenset[str]


@dataclass
class JoinStep:
    """A single step in a resolved join path."""

    from_object: str
    to_object: str
    from_columns: list[str]
    to_columns: list[str]
    join_type: ASTJoinType
    cardinality: Cardinality
    reversed: bool = False
    nested: bool = False
    """``to_object`` is unnested from an array column on ``from_object``.

    Not a join at all: there is no key and no predicate, because the elements
    were inside the parent's row before any SQL ran. The step is still a step
    because everything downstream - path finding, fanout, the planner's join
    loop - reasons about the query as a walk over the graph, and containment is
    an edge of that walk however it is rendered.
    """

    @property
    def reached(self) -> str:
        """The object this step arrives at: ``to_object``, or for a step walked
        against its declared direction, ``from_object``."""
        return self.from_object if self.reversed else self.to_object

    @property
    def keeps_rows(self) -> bool:
        """Whether each row the step is walked from meets at most one row: not
        an unnest (a row per array element), a many-to-many join, or a
        many-to-one walked backwards."""
        if self.nested or self.cardinality == Cardinality.MANY_TO_MANY:
            return False
        return not (self.reversed and self.cardinality == Cardinality.MANY_TO_ONE)


def _join_type_for(edge_data: dict[str, object]) -> ASTJoinType:
    """LEFT unless the join declares the match mandatory.

    ``required: true`` says a row without a match on the other side is
    meaningless, which is what an INNER JOIN encodes. Everything else keeps the
    LEFT default, where an unmatched row survives with NULLs.
    """
    return ASTJoinType.INNER if edge_data.get("required") else ASTJoinType.LEFT


def path_overrides(use_path_names: list[UsePathName] | None) -> dict[tuple[str, str], str]:
    """``(source, target)`` to the secondary ``pathName`` the query selected.

    Shared with :meth:`~orionbelt.models.semantic.SemanticModel.effective_joins`
    so graph traversal and anything else reading join columns agree on which
    joins a query is actually using.
    """
    return {(upn.source, upn.target): upn.path_name for upn in use_path_names or ()}


# Graphs built inside a ``reuse_join_graphs()`` block, keyed by model identity
# and the effective path overrides. A graph keeps its model alive, so an ``id``
# is never reused by another model while the block lasts.
_GraphKey = tuple[int, frozenset[tuple[tuple[str, str], str]]]
_join_graph_scope: ContextVar[dict[_GraphKey, JoinGraph] | None] = ContextVar(
    "join_graph_scope", default=None
)


@contextmanager
def reuse_join_graphs() -> Iterator[None]:
    """Build each distinct join graph once for the duration of the block.

    One compilation asks for the same graph several times (resolution, fanout
    detection, planning). Inside this block :meth:`JoinGraph.of` returns the
    graph already built for the same model instance and the same effective
    ``(source, target) -> pathName`` overrides. A graph is read-only once
    built. The block is context-local (thread and task safe) and nothing
    outlives it; a nested block reuses the outer one.
    """
    if _join_graph_scope.get() is not None:
        yield
        return
    token = _join_graph_scope.set({})
    try:
        yield
    finally:
        _join_graph_scope.reset(token)


class JoinGraph:
    """Graph of data objects (nodes) and relationships (edges) for join path resolution."""

    @classmethod
    def of(
        cls,
        model: SemanticModel,
        use_path_names: list[UsePathName] | None = None,
    ) -> JoinGraph:
        """The join graph for *model* and *use_path_names*.

        Inside a :func:`reuse_join_graphs` block an identical graph is reused;
        outside one this is the same as the constructor.
        """
        scope = _join_graph_scope.get()
        if scope is None:
            return cls(model, use_path_names)
        key = (id(model), frozenset(path_overrides(use_path_names).items()))
        graph = scope.get(key)
        if graph is None or graph._model is not model:
            graph = cls(model, use_path_names)
            scope[key] = graph
        return graph

    def __init__(
        self,
        model: SemanticModel,
        use_path_names: list[UsePathName] | None = None,
    ) -> None:
        self._graph: nx.Graph[str] = nx.Graph()
        self._directed: nx.DiGraph[str] = nx.DiGraph()
        # Path-finding graph: many-to-one is forward-only (would cause fanout
        # in reverse); one-to-one and many-to-many are bidirectional.
        self._traversable: nx.DiGraph[str] = nx.DiGraph()
        self._model = model
        self._use_path_names = list(use_path_names or [])
        #: The objects a plan on this graph may join (``within``); ``None``: all.
        self._within: frozenset[str] | None = None
        self._build(model, use_path_names)

    def _build(
        self,
        model: SemanticModel,
        use_path_names: list[UsePathName] | None = None,
    ) -> None:
        """Build the graph from the semantic model.

        Secondary joins are only included when their pathName is requested
        via *use_path_names*.  When a secondary override is active for a
        ``(source, target)`` pair, the primary join for that pair is excluded.
        """
        for name in model.data_objects:
            self._graph.add_node(name)
            self._directed.add_node(name)
            self._traversable.add_node(name)

        active_overrides = path_overrides(use_path_names)

        for obj_name, obj in model.data_objects.items():
            for join in obj.joins:
                if join.join_to not in model.data_objects:
                    continue
                # A nested object's declared join to its own parent is the
                # ``code`` fallback's join, not a second route: containment
                # already connects the two, and adding both would put a cycle
                # between them. Its columns are folded onto the nested edge
                # below, which is where the fallback reads them from.
                if obj.nested_in is not None and join.join_to == obj.nested_in.data_object:
                    continue
                pair = (obj_name, join.join_to)

                if join.secondary:
                    # Only include if this secondary join's pathName is active
                    if pair in active_overrides and active_overrides[pair] == join.path_name:
                        self._add_edge(obj_name, join)
                else:
                    # Primary join: skip if an active override exists for this pair
                    if pair not in active_overrides:
                        self._add_edge(obj_name, join)

        for obj_name, obj in model.data_objects.items():
            if obj.nested_in is not None and obj.nested_in.data_object in model.data_objects:
                self._add_nested_edge(obj_name, obj)

    def _add_edge(self, obj_name: str, join: object) -> None:
        """Add an edge to the undirected, directed, and traversable graphs.

        The traversable graph is used by :meth:`find_join_path` to enforce
        the rule "many-to-one is never bidirectional": walking such a join
        backwards would multiply rows of the source table, so only forward
        traversal is allowed.  One-to-one and many-to-many joins remain
        bidirectional in the traversable graph.
        """
        from orionbelt.models.semantic import DataObjectJoin

        assert isinstance(join, DataObjectJoin)
        self._graph.add_edge(
            obj_name,
            join.join_to,
            columns_from=join.columns_from,
            columns_to=join.columns_to,
            cardinality=join.join_type,
            source_object=obj_name,
            required=join.required,
        )
        self._directed.add_edge(
            obj_name,
            join.join_to,
            columns_from=join.columns_from,
            columns_to=join.columns_to,
            cardinality=join.join_type,
        )
        self._traversable.add_edge(obj_name, join.join_to)
        if join.join_type != Cardinality.MANY_TO_ONE:
            # Safe to walk backwards: row count is preserved.
            self._traversable.add_edge(join.join_to, obj_name)

    def _add_nested_edge(self, obj_name: str, obj: DataObject) -> None:
        """Add the edge a ``nestedIn`` object declares by containment.

        Oriented **parent to child**, which is the opposite of how the object
        reads: the child is the many side, but only the parent can put it in
        scope, so the parent is what the walk starts from and what
        :meth:`find_common_root` has to answer. Traversal is one-way for the
        same reason - there is nothing to reach by leaving a nested object that
        its parent does not already reach.

        The edge is many-to-one *declared child to parent*, so walking it in the
        direction stored here multiplies the parent's rows. That is exactly what
        an unnest does, and ``nested`` is what tells fanout detection and the
        planner so, since neither the cardinality nor ``reversed`` can say it:
        the multiplication comes out of the FROM clause rather than a predicate.

        ``columns_from`` / ``columns_to`` are the *fallback* join's, oriented
        parent-first to match the edge. They are empty unless the object also
        declares ``code`` and a join to its parent, and are read only where the
        dialect cannot unnest.
        """
        source = obj.nested_in
        if source is None:
            return
        parent = source.data_object
        fallback = next((j for j in obj.joins if j.join_to == parent), None)
        columns_from = list(fallback.columns_to) if fallback else []
        columns_to = list(fallback.columns_from) if fallback else []
        self._graph.add_edge(
            parent,
            obj_name,
            columns_from=columns_from,
            columns_to=columns_to,
            cardinality=Cardinality.MANY_TO_ONE,
            source_object=parent,
            # An empty array keeps its parent row, which is a LEFT join: a
            # charge carrying no labels still contributes its cost to an
            # unfiltered total, and 61% of the rows in a real billing export
            # carry none.
            required=False,
            nested=True,
        )
        self._directed.add_edge(
            parent,
            obj_name,
            columns_from=columns_from,
            columns_to=columns_to,
            cardinality=Cardinality.MANY_TO_ONE,
            nested=True,
        )
        self._traversable.add_edge(parent, obj_name)

    def _unnest_root(self, name: str) -> str:
        """The nearest ancestor of *name* a FROM clause can name.

        Delegates to the model, which is where the same question is asked from
        query resolution - a nested object must not be picked as a base object
        either, and the two answers have to be the same one.
        """
        return self._model.unnest_root(name)

    def descendants(self, node: str) -> set[str]:
        """Return all nodes reachable from *node* via directed join paths."""
        if node not in self._directed:
            return set()
        return nx.descendants(self._directed, node)

    def descendants_without_fanout(self, node: str, *, through_unnest: bool = True) -> set[str]:
        """Reachable from *node* along joins that keep its rows one each.

        Many-to-one and one-to-one joins: each row of *node* meets at most one
        row of what they reach. A many-to-many join is directed in the graph
        too, but it multiplies the rows it is walked from. So does an unnest,
        a row per array element: ``through_unnest=False`` leaves it out too.
        """
        if node not in self._directed:
            return set()
        reached: set[str] = set()
        frontier = [node]
        while frontier:
            current = frontier.pop()
            for successor in self._directed.successors(current):
                if successor in reached:
                    continue
                edge = self._directed.edges[current, successor]
                if edge.get("cardinality") == Cardinality.MANY_TO_MANY:
                    continue
                if edge.get("nested") and not through_unnest:
                    continue
                reached.add(successor)
                frontier.append(successor)
        return reached

    def leg_reach(self, node: str) -> set[str]:
        """What a union leg on *node* reaches at *node*'s grain: along its joins
        forward, not through an unnest, and from anything reached so, along a
        one-to-one join walked backwards (the return of each shipment, the
        record of each profile), which neither repeats nor loses a row."""
        if node not in self._directed:
            return {node}
        reached = {node}
        frontier = [node]
        while frontier:
            current = frontier.pop()
            steps = [
                successor
                for successor in self._directed.successors(current)
                if not self._directed.edges[current, successor].get("nested")
            ] + [
                predecessor
                for predecessor in self._directed.predecessors(current)
                if self._directed.edges[predecessor, current].get("cardinality")
                == Cardinality.ONE_TO_ONE
                and not self._directed.edges[predecessor, current].get("nested")
            ]
            for step in steps:
                if step not in reached:
                    reached.add(step)
                    frontier.append(step)
        return reached

    def with_paths_from(self, sources: set[str]) -> JoinGraph:
        """This graph with only the named paths whose source is one of
        *sources*: another's secondary join is not there to take."""
        kept = [entry for entry in self._use_path_names if entry.source in sources]
        if len(kept) == len(self._use_path_names):
            return self
        return self._kept_within(JoinGraph.of(self._model, kept))

    def within(self, objects: set[str]) -> JoinGraph:
        """This graph with only *objects*: a plan on it joins nothing else,
        whichever way would be nearer."""
        view = copy.copy(self)
        view._within = frozenset(objects) & (self._within or frozenset(objects))
        view._graph = self._graph.subgraph(view._within)
        view._directed = self._directed.subgraph(view._within)
        view._traversable = self._traversable.subgraph(view._within)
        return view

    def _kept_within(self, graph: JoinGraph) -> JoinGraph:
        """*graph*, rebuilt from this one, held to the same objects."""
        return graph if self._within is None else graph.within(set(self._within))

    def own_reach(
        self, fact: str, *, one_each: bool = False, avoid: Iterable[str] = ()
    ) -> set[str]:
        """*fact*, its one-to-one extensions (an object joining it one to one,
        walked backwards from it, and theirs) and what these join forwards,
        not through an unnest: what *fact*'s own rows read. With *one_each*,
        not through a many-to-many join either, which repeats them: a role or
        a path named through one of these is *fact*'s. Never into *avoid*:
        another fact, also one joined to *fact* one to one."""
        return self._reached(
            fact,
            frozenset(avoid) - {fact},
            through_unnest=False,
            through_bridges=not one_each,
            detours=False,
            avoid=True,
        )

    def reached_on_its_own(self, fact: str, facts: Iterable[str]) -> set[str]:
        """What a plan from *fact* may join: its ``own_reach``, what an unnest
        leads to from there, and what a route walking another join backwards
        (from a table *fact* shares with others) reaches, short of each other
        of *facts* and what one of them joins forwards: from a profile the
        orders share with the returns, neither the returns, nor a lookup or an
        extension of theirs, nor a fact a mapping leads to are the orders'."""
        others = set(facts) - {fact}
        stop = others.union(
            *(self.own_reach(other, avoid=set(facts) - {other}) for other in others)
        )
        return self._reached(
            fact, frozenset(stop), through_unnest=True, through_bridges=True, detours=True
        )

    def _reached(
        self,
        fact: str,
        stop: frozenset[str],
        *,
        through_unnest: bool,
        through_bridges: bool,
        detours: bool,
        avoid: bool = False,
    ) -> set[str]:
        """The walk behind ``own_reach`` and ``reached_on_its_own``.

        Each object is reached at best 0 as *fact* or an extension of it, 1 by
        joins forwards from there, or 2 by a route that walked another join
        backwards, which *detours* allows short of *stop*; with *avoid*, no
        way enters *stop*. A better way in reaches at least what a worse one
        does.
        """
        best = {fact: 0}
        frontier = [fact] if fact in self._traversable else []
        while frontier:
            here = frontier.pop()
            way = best[here]
            for there in self._traversable.successors(here):
                if self._directed.has_edge(here, there):
                    edge = self._directed.edges[here, there]
                    if not through_unnest and edge.get("nested"):
                        continue
                    if not through_bridges and edge["cardinality"] == Cardinality.MANY_TO_MANY:
                        continue
                    step = 2 if way == 2 else 1
                elif way == 0 and (
                    self._directed.edges[there, here].get("cardinality") == Cardinality.ONE_TO_ONE
                ):
                    step = 0
                else:
                    step = 2
                if step == 2 and (not detours or there in stop) or avoid and there in stop:
                    continue
                if best.get(there, 3) <= step:
                    continue
                best[there] = step
                frontier.append(there)
        return set(best)

    def descendants_without_unnest(self, node: str) -> set[str]:
        """Reachable from *node* without crossing a containment edge.

        What a plan that can only emit **joins** can reach. A CFL leg is one:
        it builds a single-fact star out of tables, and an unnest is not a table
        it can put in a FROM clause. So a nested object is out of reach there,
        and so is anything reachable only *through* one - a dimension a nested
        fact joins onward to is behind an unnest however ordinary its own join
        is, and routing a leg through it produced a join with no columns.
        """
        if node not in self._directed:
            return set()
        reached: set[str] = set()
        frontier = [node]
        while frontier:
            current = frontier.pop()
            for successor in self._directed.successors(current):
                if successor in reached:
                    continue
                if self._directed.edges[current, successor].get("nested"):
                    continue
                reached.add(successor)
                frontier.append(successor)
        return reached

    def find_common_root(self, required_objects: set[str]) -> str:
        """Find the common root for a set of required objects.

        The join graph is a DAG (joins define direction: source → joinTo).
        The common root is the **deepest** node that can reach ALL
        *required_objects* via directed join paths.  "Deepest" = smallest
        descendant set (most specific ancestor, closest to the required nodes).

        In ``returns → sales → customer``, with required ``{customer, item}``,
        the common root is ``sales`` (it can reach both).  With required
        ``{customer, item, returns}``, the common root is ``returns`` (the
        only node that can reach all three).
        """
        required = required_objects & set(self._directed.nodes)
        if len(required) <= 1:
            return self._unnest_root(next(iter(sorted(required)))) if required else ""

        # Find all nodes that can reach ALL required nodes via directed paths
        candidates: list[tuple[str, int]] = []
        for node in self._directed.nodes:
            reachable = nx.descendants(self._directed, node) | {node}
            if required <= reachable:
                candidates.append((node, len(reachable)))

        if not candidates:
            # Fallback: no single directed ancestor covers all —
            # use undirected shortest-path center
            return self._find_center_undirected(required)

        # Pick the deepest ancestor: smallest reachable set that still covers all
        candidates.sort(key=lambda x: (x[1], x[0]))
        return self._unnest_root(candidates[0][0])

    def minimal_roots(self, required_objects: set[str]) -> list[str]:
        """Every node joining to all *required_objects*, except through another one.

        Where ``find_common_root`` picks one ancestor, this returns each that
        holds its own combinations of the required objects. In ``orders ->
        customers``, ``orders -> products``, ``returns -> customers`` and
        ``returns -> products``, with required ``{customers, products}``, both
        facts are returned: the pairs ordered and the pairs returned differ, and
        neither name decides between them. A node reaching another candidate is
        left out, since its rows reach the required objects through that one.

        Joins only, no unnest: each root is the FROM of a leg (see
        ``descendants_without_unnest``), so none is returned where a root is
        a nested object, which only an unnest reaches, and the query keeps the
        single base that unnests it. Sorted by name, for a stable plan.
        """
        required = required_objects & set(self._directed.nodes)
        if len(required) <= 1:
            return []
        reach = {node: self.descendants_without_unnest(node) | {node} for node in self._directed}
        covering = [node for node, reached in reach.items() if required <= reached]
        roots = sorted(
            node
            for node in covering
            if not any(other != node and other in reach[node] for other in covering)
        )
        if any(self._unnest_root(root) != root for root in roots):
            return []
        return roots

    def _find_center_undirected(self, required: set[str]) -> str:
        """Fallback: center of the Steiner tree in the undirected graph."""
        nodes = sorted(required)
        if len(nodes) <= 1:
            return nodes[0] if nodes else ""

        steiner: set[str] = set()
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                try:
                    path: list[str] = nx.shortest_path(self._graph, nodes[i], nodes[j])
                    steiner.update(path)
                except nx.NetworkXNoPath:
                    pass

        if not steiner:
            return self._unnest_root(nodes[0])

        # ``nodes`` can span disconnected components — the pairwise loop above
        # simply skips those pairs, so a Steiner node need not reach every
        # required node. Score an unreachable target as worse than any real
        # distance instead of letting ``shortest_path_length`` raise.
        unreachable = len(self._graph.nodes) + 1

        def _eccentricity(node: str) -> int:
            worst: int = 0
            for target in nodes:
                try:
                    # Unweighted graph, so the hop count is always integral;
                    # the stub types it as float to cover weighted callers.
                    worst = max(worst, int(nx.shortest_path_length(self._graph, node, target)))
                except nx.NetworkXNoPath:
                    worst = max(worst, unreachable)
            return worst

        best: str = nodes[0]
        best_max: int = unreachable + 1
        for node in sorted(steiner):
            max_dist = _eccentricity(node)
            if max_dist < best_max:
                best_max = max_dist
                best = node
        return self._unnest_root(best)

    def _hops_from(self, origin: str | None, node: str) -> int:
        """Hops from *origin* to *node* in the traversable graph.

        ``0`` when they are the same or no origin was given, and a value larger
        than any real path when *node* is out of reach — so an unreachable
        source sorts last rather than raising.
        """
        if origin is None or origin == node:
            return 0
        try:
            return int(nx.shortest_path_length(self._traversable, origin, node))
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return len(self._traversable) + 1

    def role_candidates(
        self,
        from_objects: set[str],
        to_object: str,
        prefer_from: str | None = None,
    ) -> list[list[str]]:
        """The equally-good ways to reach *to_object*, one path each.

        A data object joined by more than one of the objects already in the
        query is reachable by more than one *role* — ``date_dim`` as the sold
        date and as the returned date, ``warehouse`` as the sale's and as the
        inventory's. Which role a plain reference means is a question the model
        cannot answer, so the caller has to know when there is a real choice.

        Candidates are ranked by path length first, then by how far the source
        sits from *prefer_from* (the query's base object). That makes the
        answer both deterministic and principled: the base is what the query is
        anchored on, so the role reached from it directly beats one reached
        through another fact. Ranking by nothing, as this did before, left the
        choice to set iteration order — the same query then compiled to a
        different role from run to run, since string hashing is randomised per
        process.

        Returns the paths tied at the best rank, one per *last* join into
        *to_object*. Where that join is the same for all, the routes that
        part before it: ``Months`` through ``Dates``, entered from ``A`` or
        from ``P``, are two roles, though both arrive by ``Dates``' month
        key. One element means the choice is clear; more than one means it is
        genuinely ambiguous and only the query can resolve it.
        """
        ranked: list[tuple[tuple[int, int, str], list[str]]] = []
        for source in sorted(from_objects):
            if source not in self._traversable or to_object not in self._traversable:
                continue
            lengths = nx.single_source_shortest_path_length(self._traversable, source)
            distance = lengths.get(to_object)
            if distance is None:
                continue
            # Every predecessor sitting one hop closer to the source is the
            # last edge of some shortest path, so one traversal yields them
            # all. Enumerating the paths instead would need a cap, and a cap
            # applied before the last edges are told apart can hide one behind
            # many routes that share another. Per last edge, two ways into it
            # already decide that the choice is not clear.
            for entry in sorted(self._traversable.predecessors(to_object)):
                if lengths.get(entry) != distance - 1:
                    continue
                prefixes = (
                    islice(nx.all_shortest_paths(self._traversable, source, entry), 2)
                    if entry != source
                    else [[source]]
                )
                for prefix in prefixes:
                    candidate = [*prefix, to_object]
                    rank = (len(candidate), self._hops_from(prefer_from, source), source)
                    ranked.append((rank, candidate))
        if not ranked:
            return []

        best = min(rank for rank, _ in ranked)[:2]
        tied = [candidate for rank, candidate in sorted(ranked) if rank[:2] == best]
        by_entry: dict[tuple[str, ...], list[str]] = {}
        for candidate in tied:
            by_entry.setdefault(tuple(candidate[-2:]), candidate)
        return list(by_entry.values()) if len(by_entry) > 1 else tied

    def planned_from(
        self, starts: set[str], via_constraints: Mapping[str, Waypoint]
    ) -> tuple[JoinGraph, Mapping[str, Waypoint]]:
        """The graph and the ways a plan from *starts* takes: without the named
        paths about another fact than *starts* (``_paths_apart``), as if they
        were not named, until none is left."""
        graph, ways = self, via_constraints
        while foreign := graph._paths_apart(starts, ways):
            apart = {(entry.source, entry.target) for entry in foreign}
            graph = graph._kept_within(
                JoinGraph.of(graph._model, [p for p in graph._use_path_names if p not in foreign])
            )
            ways = _without_paths(ways, apart)
        return graph, ways

    def _paths_apart(
        self, starts: set[str], via_constraints: Mapping[str, Waypoint]
    ) -> list[UsePathName]:
        """The paths the query names that are about another fact than *starts*:
        a plan from there meets their source, but not on its own."""
        reached = set(starts).union(
            *(nx.descendants(self._traversable, o) for o in starts if o in self._traversable)
        )
        return [
            entry
            for entry in self._use_path_names
            if entry.source in reached
            # Its target already joined is no way to it either.
            and not self._reaches(starts - {entry.target}, entry.source, entry.target)
            # A dimension's own ``via`` through the same join is a demand for it.
            and (
                isinstance(way := via_constraints.get(entry.target), (Named, type(None)))
                or way != entry.source
            )
        ]

    def _reaches(self, starts: set[str], source: str, target: str) -> bool:
        """Whether a plan from *starts* reaches *source*, a path's, on its own:
        not through *target*, nor by a many-to-many join walked backwards."""
        seen = {start for start in starts if start in self._traversable}
        pending = list(seen)
        while pending:
            here = pending.pop()
            for there in self._traversable.successors(here):
                edge = self._graph.edges[here, there]
                backwards = edge.get("source_object", here) != here
                if (
                    there in seen
                    or there == target
                    or (backwards and edge["cardinality"] == Cardinality.MANY_TO_MANY)
                ):
                    continue
                seen.add(there)
                pending.append(there)
        return source in seen

    def find_join_path(
        self,
        from_objects: set[str],
        to_objects: set[str],
        via_constraints: Mapping[str, Waypoint] | None = None,
        prefer_from: str | None = None,
        ambiguous: dict[str, list[list[str]]] | None = None,
        after: set[str] | None = None,
    ) -> list[JoinStep]:
        """Find a minimal join path connecting all required data objects.

        Each target is reached from the nearest of the objects this call names
        (*from_objects* and the other targets), ranked by
        :meth:`role_candidates`: the shortest route, then the source closest
        to the base. So the route to an object never depends on the order the
        targets come in, or on their names: a filter naming ``C`` and one
        naming ``Dates`` reach ``Dates`` the same way whichever comes first.

        *via_constraints* maps ``target → via``: for constrained targets, only
        the ``via`` object is used as the source so the path is forced through it.
        A set of objects (paths named to the target from several) is decided
        here, per plan: the one this plan reaches, and two it reaches are a tie,
        recorded in *ambiguous* like any other.
        *prefer_from* is the query's base object, which breaks ties in favour of
        the role it reaches directly.

        A path is still produced when several roles tie, because most callers
        only need *a* join. Pass *ambiguous* to learn about it: each target that
        tied is recorded there with the routes it tied between, so a caller that
        must not guess — query resolution — can refuse instead.

        *after* are targets too, joined once the others are and from them: what
        only the model's static filters read, which moves no route of what the
        query names itself.
        """
        # Which named paths are another fact's is the plan's to say, from where
        # it starts: the base, not a fact it has joined since, whose path the
        # base had no way to take.
        start = {prefer_from} if prefer_from in from_objects else from_objects
        free_of_apart, ways = self.planned_from(start, via_constraints or {})
        if free_of_apart is not self:
            # Planned as if it were not named: its join is no way in here either.
            return free_of_apart.find_join_path(
                from_objects, to_objects, ways or None, prefer_from, ambiguous, after
            )
        if after and (later := after - from_objects):
            first = self.find_join_path(
                from_objects, to_objects - later, via_constraints, prefer_from, ambiguous
            )
            joined = from_objects | {step.reached for step in first}
            if len(from_objects) == 1:
                prefer_from = prefer_from or next(iter(from_objects))
            return first + [
                step
                for step in self.find_join_path(
                    joined, joined | later, via_constraints, prefer_from, ambiguous
                )
                if step.reached not in joined
            ]
        steps: list[JoinStep] = []
        visited_edges: set[tuple[str, str]] = set()

        # A single starting object *is* the anchor — that is how the planner
        # calls this, from the query's base. Without it the tie-break falls
        # back to the source name, which is deterministic but arbitrary: it
        # bound a date filter to whichever fact sorted first.
        anchor = prefer_from or (next(iter(from_objects)) if len(from_objects) == 1 else None)

        # A target nothing given reaches is left out, as is a route from it.
        reached = set(from_objects).union(
            *(nx.descendants(self._traversable, o) for o in from_objects if o in self._traversable)
        )
        via: dict[str, str] = {}
        undecided: dict[str, list[str]] = {}
        for target, given in (via_constraints or {}).items():
            if isinstance(given, str):
                via[target] = given
                continue
            usable = sorted(source for source in given if source in reached)
            own = [source for source in usable if source in from_objects]
            if len(usable) == 1:
                via[target] = usable[0]
            elif isinstance(given, Roles) and len(own) == 1:
                # The plan's own start: a fact reads its own role.
                via[target] = own[0]
            elif usable:
                undecided[target] = usable
        wanted = set(to_objects)
        while True:
            # Via waypoints are targets too: their constrained targets are
            # reached from them. A waypoint whose own way in is fixed brings
            # its waypoint in turn (C -> Dates -> Months, both named).
            planned = set(wanted) - set(from_objects)
            frontier = list(planned)
            while frontier:
                way = via.get(frontier.pop())
                if way is not None and way not in planned and way not in from_objects:
                    planned.add(way)
                    frontier.append(way)
            targets = sorted(t for t in planned if t in reached)
            named = set(from_objects) | set(targets)
            pinned = {t for t in targets if t in via and via[t] in named}
            routes: dict[str, list[str]] = {}
            ties: dict[str, list[list[str]]] = {}
            for target in targets:
                sources = named - {target}
                if target in pinned:
                    sources = {via[target]}
                candidates = self.role_candidates(sources, target, prefer_from=anchor)
                if len(candidates) > 1:
                    ties[target] = candidates
                if candidates:
                    routes[target] = candidates[0]
            order = self._join_order(routes, set(from_objects), pinned, anchor, ties)
            # A route passing through an object whose way in is fixed (a
            # ``usePathNames`` target the query does not name itself) enters it
            # by that way too: the object joins the plan, and routes beyond it
            # start there. Grouping by a month read through a named date path
            # reads the same date whether or not the date is selected. A route
            # a cycle falls back on counts too.
            # Every candidate of a tie too, and every shortest way into the
            # same final join: which of them came first follows the object
            # names, and a role is one final join however it was reached.
            candidates_seen = [*order, *(path for tied in ties.values() for path in tied)]
            passed = {
                node
                for path in candidates_seen
                for node in self._on_same_role_routes(path)
                if (node in via or node in undecided) and node not in named and node in reached
            }
            if not passed:
                break
            wanted |= passed
        if ambiguous is not None:
            ambiguous.update(ties)
            # A target named from several objects this plan reaches.
            for target, usable in undecided.items():
                if target in named:
                    ambiguous[target] = [[source, target] for source in usable]

        for best_path in order:
            for i in range(len(best_path) - 1):
                edge = (best_path[i], best_path[i + 1])
                rev_edge = (best_path[i + 1], best_path[i])
                if edge in visited_edges or rev_edge in visited_edges:
                    continue
                visited_edges.add(edge)

                edge_data = self._graph.edges[edge]
                source_object = edge_data.get("source_object", edge[0])

                if source_object == edge[0]:
                    step = JoinStep(
                        from_object=edge[0],
                        to_object=edge[1],
                        from_columns=edge_data["columns_from"],
                        to_columns=edge_data["columns_to"],
                        join_type=_join_type_for(edge_data),
                        cardinality=edge_data["cardinality"],
                        nested=bool(edge_data.get("nested")),
                    )
                else:
                    # Path traverses the edge against its declared direction.
                    # ``JoinStep`` keeps from/to in *declared* order — ``edge[1]``
                    # is the object that declares the join, so it keeps
                    # ``columns_from`` — and records the real traversal
                    # direction in ``reversed``.
                    step = JoinStep(
                        from_object=edge[1],
                        to_object=edge[0],
                        from_columns=edge_data["columns_from"],
                        to_columns=edge_data["columns_to"],
                        join_type=_join_type_for(edge_data),
                        cardinality=edge_data["cardinality"],
                        reversed=True,
                        nested=bool(edge_data.get("nested")),
                    )
                steps.append(step)

        return steps

    def _on_same_role_routes(self, path: list[str]) -> set[str]:
        """The objects inside any shortest route from *path*'s start to its
        end that enters the end by the same final join: *path* is one such
        route, the one ``networkx`` happened to return.

        Found by distances, not by listing the routes, of which there can be
        any number: an object is on one when its distance from the start and
        its distance to the final join's other end add up to the shortest.
        """
        if len(path) < 3:
            return set()
        start, entry = path[0], path[-2]
        from_start = nx.single_source_shortest_path_length(self._traversable, start)
        to_entry = nx.single_source_shortest_path_length(
            self._traversable.reverse(copy=False), entry
        )
        shortest = from_start[entry]
        return {
            node
            for node, distance in from_start.items()
            if node != start and node in to_entry and distance + to_entry[node] == shortest
        }

    def _join_order(
        self,
        routes: dict[str, list[str]],
        joined: set[str],
        pinned: set[str],
        anchor: str | None,
        ties: dict[str, list[list[str]]],
    ) -> list[list[str]]:
        """*routes* in the order they can be joined: each once the object it
        starts from is joined.

        Only joins walkable both ways can make two targets each other's
        nearest; such a cycle is broken from what is already joined
        (:meth:`_break_cycle`), and a tie found there is added to *ties*.
        """
        pending = dict(routes)
        order: list[list[str]] = []
        while pending:
            ready = sorted(t for t, path in pending.items() if path[0] in joined)
            if not ready:
                ready = self._break_cycle(pending, joined, pinned, anchor, ties)
                if not ready:
                    break
            for target in ready:
                order.append(pending.pop(target))
                joined.add(target)
        return order

    def _break_cycle(
        self,
        routes: dict[str, list[str]],
        joined: set[str],
        pinned: set[str],
        anchor: str | None,
        ties: dict[str, list[list[str]]],
    ) -> list[str]:
        """Re-route the members of a cycle of *routes* that are best reached
        from *joined*, and return them.

        A member is a target whose route starts at another member. A target
        whose route a waypoint fixes (*pinned*) keeps it. Of the others, the
        ones whose route from *joined* ranks best, as :meth:`role_candidates`
        ranks (shortest, then the source nearest *anchor*), are re-routed: all
        of them on a tie, so the object names never decide. A member whose
        route from *joined* ties between roles is recorded in *ties*, as a
        target that ties is. Nothing to re-route returns an empty list.
        """
        members: set[str] = set()
        for start in routes:
            chain: list[str] = []
            node = start
            while node in routes and node not in chain:
                chain.append(node)
                node = routes[node][0]
            if node in chain:
                members.update(chain[chain.index(node) :])
        ranked: list[tuple[tuple[int, int], str, list[list[str]]]] = []
        for member in members - pinned:
            fallback = self.role_candidates(joined, member, prefer_from=anchor)
            if fallback:
                path = fallback[0]
                ranked.append(((len(path), self._hops_from(anchor, path[0])), member, fallback))
        if not ranked:
            return []
        best = min(rank for rank, _, _ in ranked)
        rerouted = sorted(member for rank, member, _ in ranked if rank == best)
        for rank, member, fallback in ranked:
            if rank == best:
                routes[member] = fallback[0]
                if len(fallback) > 1:
                    ties[member] = fallback
        return rerouted

    def find_join_path_undirected(
        self,
        from_object: str,
        to_object: str,
    ) -> list[JoinStep]:
        """Find a join path ignoring cardinality direction.

        Unlike :meth:`find_join_path` (which forbids walking many-to-one
        joins backwards to prevent fanout in the outer query), this walker
        considers the join graph as undirected.  It's intended for
        correlated subqueries — EXISTS / NOT EXISTS — where row counts on
        the outer side are unaffected by how many rows the subquery scans.

        Each emitted :class:`JoinStep` is oriented so ``from_object`` is the
        step's predecessor on the path and ``to_object`` is its successor;
        ``from_columns`` / ``to_columns`` are swapped when the underlying
        join edge is traversed against its declared direction.
        """
        if from_object == to_object:
            return []
        if from_object not in self._graph or to_object not in self._graph:
            return []
        try:
            path: list[str] = nx.shortest_path(self._graph, from_object, to_object)
        except nx.NetworkXNoPath:
            return []

        steps: list[JoinStep] = []
        for i in range(len(path) - 1):
            pred, succ = path[i], path[i + 1]
            edge_data = self._graph.edges[(pred, succ)]
            source_object = edge_data.get("source_object", pred)
            if source_object == pred:
                from_cols = edge_data["columns_from"]
                to_cols = edge_data["columns_to"]
                reversed_ = False
            else:
                from_cols = edge_data["columns_to"]
                to_cols = edge_data["columns_from"]
                reversed_ = True
            steps.append(
                JoinStep(
                    from_object=pred,
                    to_object=succ,
                    from_columns=from_cols,
                    to_columns=to_cols,
                    join_type=_join_type_for(edge_data),
                    cardinality=edge_data["cardinality"],
                    reversed=reversed_,
                    nested=bool(edge_data.get("nested")),
                )
            )
        return steps

    def build_join_condition(self, step: JoinStep) -> Expr:
        """Build the ON clause expression for a join step.

        Routes both sides through ``make_column_expr`` so a computed
        join key (``expression:`` instead of ``code:`` on the column)
        inlines its template body. Without this, a join on a computed
        key would render ``"obj"."" = "other"."key"`` and the database
        would error on the zero-length identifier.

        The model's query time zone is deliberately *not* applied here. A join
        asks whether two rows belong together, which no calendar changes: both
        sides would convert identically and the answer would be the same, at
        the cost of wrapping a join key in a function, which is how an index or
        a partition stops being used. Conversion exists so that bucketing and
        display happen in the model's frame, and an ON clause is neither.
        """
        from orionbelt.compiler.resolution import make_column_expr

        conditions: list[Expr] = []
        for from_c, to_c in zip(step.from_columns, step.to_columns, strict=True):
            from_obj = self._model.data_objects.get(step.from_object)
            to_obj = self._model.data_objects.get(step.to_object)
            if from_obj and from_c in from_obj.columns:
                left_expr: Expr = make_column_expr(
                    self._model, step.from_object, from_c, in_query_timezone=False
                )
            else:
                left_expr = ColumnRef(name=from_c, table=step.from_object)
            if to_obj and to_c in to_obj.columns:
                right_expr: Expr = make_column_expr(
                    self._model, step.to_object, to_c, in_query_timezone=False
                )
            else:
                right_expr = ColumnRef(name=to_c, table=step.to_object)
            conditions.append(BinaryOp(left=left_expr, op="=", right=right_expr))

        if not conditions:
            msg = f"Join from '{step.from_object}' to '{step.to_object}' has no join columns"
            raise ValueError(msg)
        result: Expr = conditions[0]
        for cond in conditions[1:]:
            result = BinaryOp(left=result, op="AND", right=cond)
        return result

    def detect_cycles(self) -> list[list[str]]:
        """Detect cyclic join paths."""
        try:
            cycles = list(nx.simple_cycles(self._directed))
            return cycles
        except nx.NetworkXError:
            return []

    def validate_deterministic(self) -> list[SemanticError]:
        """Ensure join paths are deterministic (no ambiguity)."""
        errors: list[SemanticError] = []
        # Check for multiple edges between the same pair of nodes
        for u, v in self._graph.edges():
            if self._graph.number_of_edges(u, v) > 1:
                errors.append(
                    SemanticError(
                        code="AMBIGUOUS_JOIN",
                        message=f"Multiple join paths between '{u}' and '{v}'",
                        path=f"dataObjects.{u}.joins",
                        hint=(
                            "Keep one primary join; mark each other one secondary: true "
                            "with a pathName unique for this pair."
                        ),
                        context={"from": u, "to": v},
                    )
                )
        return errors


def query_route(steps: list[JoinStep], start: str, end: str) -> list[JoinStep] | None:
    """The path from *start* to *end* along the query's join tree *steps*,
    oriented as :meth:`JoinGraph.find_join_path_undirected` orients one (each
    step from its predecessor, columns swapped where it runs against the
    declared join), or ``None`` when the tree does not connect them.
    """
    tree: nx.Graph[str] = nx.Graph()
    declared: dict[frozenset[str], JoinStep] = {}
    for step in steps:
        tree.add_edge(step.from_object, step.to_object)
        declared[frozenset((step.from_object, step.to_object))] = step
    try:
        nodes: list[str] = nx.shortest_path(tree, start, end)
    except (nx.NodeNotFound, nx.NetworkXNoPath):
        return None
    route: list[JoinStep] = []
    for pred, succ in zip(nodes, nodes[1:], strict=False):
        step = declared[frozenset((pred, succ))]
        # ``from_object`` is the side that declares the join, either way.
        forward = step.from_object == pred
        route.append(
            replace(
                step,
                from_object=pred,
                to_object=succ,
                from_columns=step.from_columns if forward else step.to_columns,
                to_columns=step.to_columns if forward else step.from_columns,
                reversed=not forward,
            )
        )
    return route


def path_waypoints(use_path_names: list[UsePathName] | None) -> dict[str, Waypoint]:
    """Each path the query names, as how its target is entered: the source,
    or the set of sources where several objects name one to it."""
    sources: dict[str, set[str]] = {}
    for entry in use_path_names or []:
        sources.setdefault(entry.target, set()).add(entry.source)
    return {
        target: Named(next(iter(named))) if len(named) == 1 else frozenset(named)
        for target, named in sorted(sources.items())
    }


def _without_paths(
    via_constraints: Mapping[str, Waypoint], apart: set[tuple[str, str]]
) -> dict[str, Waypoint]:
    """*via_constraints* without the ways the paths *apart* (source, target) gave."""
    ways: dict[str, Waypoint] = {}
    for target, way in via_constraints.items():
        if isinstance(way, str):
            if not isinstance(way, Named) or (way, target) not in apart:
                ways[target] = way
            continue
        left = way if isinstance(way, Roles) else {s for s in way if (s, target) not in apart}
        if len(left) == 1 and not isinstance(way, Roles):
            ways[target] = Named(next(iter(left)))
        elif left:
            ways[target] = way if isinstance(way, Roles) else frozenset(left)
    return ways


def joined_beneath(steps: list[JoinStep], root: str, *, one_each: bool = False) -> set[str]:
    """*root* and every object the query's join tree reaches through it.

    Not every object *root* could reach: a role the query bound elsewhere
    (``Dates`` through the sale date, not the return date) is not beneath it.
    With *one_each*, only what is reached one row each: a step that repeats
    rows (``JoinStep.keeps_rows``) leaves out everything behind it.
    """
    beneath = {root}
    grew = True
    while grew:
        grew = False
        for step in steps:
            if one_each and not step.keeps_rows:
                continue
            # As the step was walked: a one-to-one joined against its declared
            # direction reaches its ``from_object``.
            origin = step.to_object if step.reversed else step.from_object
            if origin in beneath and step.reached not in beneath:
                beneath.add(step.reached)
                grew = True
    return beneath
