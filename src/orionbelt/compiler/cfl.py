# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""CFL (Composite Fact Layer) planner: conformed dimensions + fact stitching."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace

from orionbelt.ast.builder import QueryBuilder
from orionbelt.ast.nodes import (
    CTE,
    AliasedExpr,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    IsNull,
    Literal,
    OrderByItem,
    Select,
    UnionAll,
    WindowFunction,
)
from orionbelt.compiler import cfl_exclude, cfl_projection
from orionbelt.compiler.anchored import (
    ConformedFact,
    conformed_join_type,
    plan_conformed_facts,
)
from orionbelt.compiler.expr_rewrite import inline_measure_aliases
from orionbelt.compiler.fanout import FanoutError, detect_fanout
from orionbelt.compiler.filter_resolution import (
    ambiguous_leg_route,
    leg_filter_tables,
    report_unapplied_query_filter,
    report_unapplied_static_filter,
)
from orionbelt.compiler.filters import static_filter_unreachable_error
from orionbelt.compiler.grain_dedup import (
    cross_object_gate,
    dedup_identity,
    detect_dedup_measures,
)
from orionbelt.compiler.graph import JoinGraph, JoinStep, Roles, Waypoint
from orionbelt.compiler.resolution import (
    ResolutionError,
    ResolvedDimension,
    ResolvedFilter,
    ResolvedMeasure,
    ResolvedQuery,
    computed_measures,
    dimension_value_type,
    filter_on_conformed_object_error,
    make_column_expr,
    make_dimension_expr,
    union_integer_type,
)
from orionbelt.compiler.star import CflLegInfo, QueryPlan, _nulls_last, grouping_flag_alias
from orionbelt.compiler.type_resolver import (
    cast_measure_to_resolved_type,
    resolve_metric_data_type,
)
from orionbelt.compiler.union_integers import cast_padded_integers
from orionbelt.dialect.base import Dialect, UnsupportedAggregationError
from orionbelt.models.errors import SemanticError
from orionbelt.models.semantic import (
    DataObject,
    SemanticModel,
)
from orionbelt.models.types import parse_data_type
from orionbelt.models.warnings import WarningCode, warning


class WithinGroupNotSupportedInCFLError(UnsupportedAggregationError):
    """Raised when an ordered aggregate's sort key is out of its leg's reach.

    A ``withinGroup`` clause is the aggregate's ``ORDER BY``, and the CFL outer
    query re-aggregates over ``composite_01``. The ordering survives because the
    leg owning the measure projects the sort column as a column of its own
    (:func:`cfl_projection.composite_aliases`), sibling legs NULL-pad it,
    and the rebuilt aggregate orders by that alias.

    That only works where the sort column's object is reachable from the leg's
    own fact. Where it is not - typically a sort key sitting on a *different*
    fact - the leg has nothing to project, and the aggregate would come back in
    an arbitrary order: values right, sequence wrong, which is worse than a
    failure for a measure whose whole point is its sequence. Those refuse.
    """

    def __init__(self, measure_name: str, object_name: str) -> None:
        self.measure_name = measure_name
        self.dialect = "cfl"
        self.aggregation = "listagg"
        Exception.__init__(
            self,
            f"Measure '{measure_name}' is ordered by a column on '{object_name}' "
            f"(withinGroup), but this query combines measures from more than one "
            f"fact table and '{object_name}' is not reachable from the fact that "
            f"owns '{measure_name}', so the multi-fact plan cannot carry the "
            f"ordering column. The result would come back in an arbitrary order. "
            f"Order '{measure_name}' by a column its own fact can reach, or query "
            f"it on its own.",
        )


class UnsupportedAggregationForCFLError(UnsupportedAggregationError):
    """Raised when a multi-column aggregate straddles independent facts.

    Some aggregates read several columns *of one row*: ``corr`` / ``covar_*`` /
    ``regr_*`` correlate a pair, and a multi-column ``count_distinct`` counts
    observed tuples. In a multi-fact plan that is fine as long as one leg owns
    every argument: it projects them as separate columns and the outer query
    rebuilds the aggregate over them.

    It is not fine when the arguments sit on data objects no single leg reaches.
    UNION ALL stacks the facts rather than joining them, so each leg supplies one
    column and NULL-pads the rest, and no row ever carries a complete set. The
    statistics come back NULL having seen no pairs; the tuple count concatenates
    a NULL into every row and returns 0. No outer expression can recover the
    pairing the union destroyed, and a confidently wrong 0 is worse than an
    error, so this refuses.

    Inherits ``UnsupportedAggregationError`` so existing router catch
    sites surface the same 422 response shape. The ``dialect`` slot
    carries the planner identifier (``"cfl"``) rather than a SQL
    dialect — kept for response compatibility.
    """

    def __init__(self, measure_name: str, aggregation: str) -> None:
        self.measure_name = measure_name
        # Skip parent ``__init__`` (which formats a dialect-flavored
        # message) and set the same fields directly with our CFL-specific
        # message so routers and tests still get the structured
        # ``.dialect`` / ``.aggregation`` attributes.
        self.dialect = "cfl"
        self.aggregation = aggregation
        Exception.__init__(
            self,
            f"Measure '{measure_name}' aggregates columns that must be read from "
            f"the same row ({aggregation.upper()}). They sit on data objects that "
            "no single fact table can reach together, and this query stacks "
            "independent facts, so each row can only ever carry one of the "
            "values. Point every argument at columns one fact table can reach, "
            "or combine the facts with a metric over per-fact measures instead "
            "of pairing their rows.",
        )


__all__ = [
    "CFLPlanner",
    "FanoutError",
    "UnsupportedAggregationForCFLError",
    "WithinGroupNotSupportedInCFLError",
]


def _leg_projects(
    dim: ResolvedDimension, reachable: set[str], leg_vias: Mapping[str, Waypoint]
) -> bool:
    """Whether a union leg reaching *reachable* shows *dim*: its object is
    reached, and a role is the one the leg reads its object through
    (*leg_vias*), not another fact's."""
    if dim.object_name not in reachable:
        return False
    if dim.via is None:
        return True
    return dim.via in reachable and leg_vias.get(dim.object_name, dim.via) == dim.via


class CFLPlanner:
    """Plans Composite Fact Layer queries: conformed dimensions + fact stitching.

    Uses a UNION ALL strategy:
    1. Each fact leg SELECTs conformed dimensions + its own measures (NULL for others)
    2. UNION ALL combines the legs into a single CTE
    3. Outer query aggregates over the union, grouping by conformed dimensions
    """

    def plan(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None = None,
        union_by_name: bool = False,
        dialect: Dialect | None = None,
    ) -> QueryPlan:
        """Plan a CFL query."""
        self._validate_fanout(resolved, model)

        # dimensionsExclude: EXCEPT-based anti-join pattern
        if resolved.dimensions_exclude:
            return self._plan_dimensions_exclude(resolved, model, qualify_table, dialect)

        # Group measures by their source object
        measures_by_object, cross_fact = self._group_measures_by_object(resolved, model)

        # Dimension-only CFL: no measures but dimensions on independent branches,
        # or several roots joining them, each a leg of its own.
        if not measures_by_object and not cross_fact and resolved.requires_cfl:
            measures_by_object = (
                {root: [] for root in resolved.dimension_roots}
                if resolved.dimension_roots
                else self._group_dimensions_into_legs(resolved, model)
            )

        # A dimension no leg can reach is projected by none of them, and the
        # union then has no such column for the outer SELECT to group on. Under
        # ``UNION ALL BY NAME`` that is not even a NULL pad - the padding fills
        # a column *some* leg supplies, and this one has no supplier at all - so
        # the query compiled to SQL naming a column that does not exist.
        self._reject_unreachable_dimensions(measures_by_object, resolved, model)

        # The star plans the conformed joins of every anchored measure in the
        # query against its base, a measure computed apart (filterContext)
        # included, so it serves only when every anchor is that base. With two
        # anchors, the one leg left is planned by the union at its own rows; the
        # star joined the other anchor's conformed facts on a table it never had.
        # With no leg left, every measure is computed apart and the main query
        # is the one the filterContext wrapper drops, so the star stands in.
        # The one leg left is a star only on the base: another fact's (the
        # shipments', beside a measure computed apart on the orders) is
        # planned by the union at its own rows, where the star counted the
        # base's.
        anchors = set(resolved.anchored_measures.values())
        if (
            len(measures_by_object) <= 1
            and not cross_fact
            and (
                not measures_by_object
                or anchors | set(measures_by_object) <= {resolved.base_object}
            )
        ):
            # Single fact — delegate to star schema. Resolution let this query
            # past the reachability check because it looked multi-fact, and a
            # star has to serve every dimension from one root, so check now
            # that the leg left standing can.
            from orionbelt.compiler.star import StarSchemaPlanner

            measures = next(iter(measures_by_object.values()), [])
            return StarSchemaPlanner().plan(
                resolved,
                model,
                qualify_table=qualify_table,
                dialect=dialect,
                where_filters=self._star_leg_filters(resolved, model, measures),
            )

        # Every multi-column aggregate reads its arguments from one row: a
        # two-column statistic (CORR/COVAR_*/REGR_*) correlates a pair, a
        # multi-column COUNT DISTINCT counts observed tuples. A leg that owns
        # all the arguments carries them as separate columns and the outer
        # query rebuilds the aggregate over them, so a multi-fact query costs
        # such a measure nothing.
        #
        # What none of them survives is having their arguments on data objects
        # no single leg reaches — the definition of ``cross_fact``. UNION ALL
        # stacks facts rather than joining them, so each leg supplies one
        # column and NULL-pads the rest, and no row ever carries a complete
        # set. The statistics then return NULL over zero pairs, and the tuple
        # count concatenates a NULL into every row and returns 0 — a wrong
        # answer rather than a failure, which is the reason to refuse here
        # rather than let it compile.
        #
        # Metric components count: a metric is planned by inlining its
        # components' aggregates, so ``{[Cross Corr]}`` reaches the same
        # rebuild — it just used to arrive there without passing the guard.
        cross_fact_names = {m.name for m in cross_fact} if cross_fact else set()
        for measure in (*resolved.measures, *resolved.metric_components.values()):
            if measure.name in cross_fact_names and self._is_multi_field(measure):
                agg = measure.aggregation.lower() if measure.aggregation else ""
                raise UnsupportedAggregationForCFLError(measure.name, agg)

        # Ordered aggregates now carry their sort key through the union as a
        # column of its own, so the outer re-aggregation can order by it. That
        # only works where the leg owning the measure can actually reach the
        # sort column's object — otherwise the leg has nothing to project, and
        # the aggregate would come back in an arbitrary order. Refuse those.
        #
        # A cross-fact measure has no single owning leg, so an ordering on one
        # is refused outright. Metric components are covered because they are
        # planned into legs like any other measure.
        self._validate_ordered_aggregates(resolved, model, measures_by_object, cross_fact)

        # Multi-fact: UNION ALL strategy
        return self._plan_union_all(
            resolved,
            model,
            measures_by_object,
            cross_fact,
            qualify_table=qualify_table,
            union_by_name=union_by_name,
            dialect=dialect,
        )

    def _validate_ordered_aggregates(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        measures_by_object: dict[str, list[ResolvedMeasure]],
        cross_fact: list[ResolvedMeasure] | None,
    ) -> None:
        """Refuse ordered aggregates whose sort key their own leg cannot reach."""
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
        owner: dict[str, str] = {}
        for obj_name, measures in measures_by_object.items():
            for measure in measures:
                owner[measure.name] = obj_name

        candidates = list(measures_by_object.values())
        if cross_fact:
            candidates.append(cross_fact)
        for measures in candidates:
            for measure in measures:
                item = self._within_group_item(measure)
                if item is None:
                    continue
                sort_objects: set[str] = set()
                cfl_projection.collect_table_refs(item.expr, sort_objects)
                if not sort_objects:
                    continue
                leg_object = owner.get(measure.name)
                reachable: set[str] = (
                    graph.descendants_without_unnest(leg_object) | {leg_object}
                    if leg_object is not None
                    else set()
                )
                unreachable = sort_objects - reachable
                if unreachable:
                    raise WithinGroupNotSupportedInCFLError(measure.name, sorted(unreachable)[0])

    def _validate_fanout(self, resolved: ResolvedQuery, model: SemanticModel) -> None:
        """Validate that grain is compatible and no fanout will occur."""
        errors: list[str] = []

        for dim in resolved.dimensions:
            if dim.object_name not in model.data_objects:
                errors.append(
                    f"Dimension '{dim.name}' references unknown data object '{dim.object_name}'"
                )

        if errors:
            raise FanoutError("; ".join(errors))

    def _group_measures_by_object(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
    ) -> tuple[dict[str, list[ResolvedMeasure]], list[ResolvedMeasure]]:
        """Group measures by their primary source object."""
        return cfl_projection.group_measures_by_object(self, resolved, model)

    @staticmethod
    def _reject_unreachable_dimensions(
        measures_by_object: dict[str, list[ResolvedMeasure]],
        resolved: ResolvedQuery,
        model: SemanticModel,
    ) -> None:
        """Refuse a dimension **no** leg can produce.

        A query looks multi-fact while its measures span facts, and resolution
        skips the reachability check on that basis - the union answers it, each
        leg projecting the dimensions it reaches and NULL-padding the rest. That
        only works while some leg reaches it. One that none does is projected by
        none of them, so there is no column in the union for the outer SELECT to
        name, and where the legs collapse to one the star this delegates to
        would project a column from a table it does not select from. The same
        refusal resolution would have raised.

        Reachability is measured without crossing a containment edge: a leg is
        built out of tables and has no unnest to reach a nested object with, nor
        anything sitting behind one. It is what the leg reaches at its fact's
        grain, also along a one-to-one join walked backwards (the record of
        each profile), as the leg joins it.
        """
        roots = set(measures_by_object) or {resolved.base_object}
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
        reachable = {
            name
            for root in roots
            for name in (
                graph.descendants_without_unnest(root)
                | cfl_projection.fact_reach(graph, root, resolved)
            )
        }
        root = sorted(roots)[0]
        unreachable = sorted(
            {dim.object_name for dim in resolved.dimensions if dim.object_name not in reachable}
        )
        if not unreachable:
            return
        raise ResolutionError(
            [
                SemanticError(
                    code="UNREACHABLE_REQUIRED_OBJECT",
                    message=(
                        f"Data object '{name}' is required by the query but cannot be "
                        f"reached from base '{root}' via directed joins. Many-to-one joins "
                        f"are forward-only; reverse traversal would inflate row counts. Add "
                        f"an explicit join from '{root}' (or an intermediate object) to "
                        f"'{name}', or split the query so each fact is queried "
                        f"independently."
                    ),
                    path="select",
                )
                for name in unreachable
            ]
        )

    @staticmethod
    def _reject_unprojected_via_dimensions(
        resolved: ResolvedQuery,
        projected: set[str],
        measures_by_object: dict[str, list[ResolvedMeasure]],
    ) -> None:
        """Refuse a dimension read ``via`` an object that no leg reached.

        A leg projects such a dimension only when it reaches the ``via`` object
        as well as the dimension's own, and pads it otherwise. Padded by every
        leg, it has no value in the union: under ``UNION ALL BY NAME`` there is
        no such column for the outer SELECT to name, and elsewhere every row is
        grouped under NULL. Checked against what the legs projected, because a
        leg may start from a common ancestor of its fact that reaches more than
        the fact does (``_reject_unreachable_dimensions`` covers a dimension
        whose own object no leg reaches).
        """
        unrouted = {
            dim.dimension: dim.via
            for dim in resolved.dimensions
            if dim.via is not None and dim.name not in projected
        }
        if not unrouted:
            return
        facts = ", ".join(f"'{name}'" for name in sorted(measures_by_object))
        raise ResolutionError(
            [
                SemanticError(
                    code="UNREACHABLE_REQUIRED_OBJECT",
                    message=(
                        f"Dimension '{name}' is read via '{via}', which none of the "
                        f"query's facts ({facts}) reaches via directed joins, so no part "
                        f"of the query can group by it."
                    ),
                    path="select.dimensions",
                    hint=(
                        f"Add a measure whose fact reaches '{via}', or use a dimension "
                        f"read via one of the query's facts."
                    ),
                )
                for name, via in sorted(unrouted.items())
            ]
        )

    @staticmethod
    def _refuse_role_read_otherwise(
        roles: set[tuple[str, str]], leg_vias: Mapping[str, Waypoint], leg: str
    ) -> None:
        """Refuse a role condition on a table the leg joins in another role.

        The leg joins each table once: reading ``Dates`` as the sale's date
        (its own role, selected), it cannot test the store's date on the same
        join, and the predicate compared the sale's date instead.
        """
        for role_object, via in sorted(roles):
            read_as = leg_vias.get(role_object)
            if isinstance(read_as, str) and read_as != via:
                raise ResolutionError(
                    [
                        ambiguous_leg_route(
                            role_object, [[read_as, role_object], [via, role_object]], leg
                        )
                    ]
                )

    def _collect_leg_condition_tables(self, condition: Expr, tables: set[str]) -> None:
        """The tables one filter condition reads in a leg, a correlated EXISTS
        body's included."""
        self._collect_table_refs(condition, tables)
        cfl_projection.collect_correlated_tables(condition, tables)

    @staticmethod
    def _skip_static_filter_outside_leg(
        wf: ResolvedFilter,
        missing: set[str],
        measures: list[ResolvedMeasure],
        resolved: ResolvedQuery,
    ) -> None:
        """Skip a static filter one union leg cannot reach, or refuse an enforced one."""
        unreachable = ", ".join(sorted(missing))
        label = f"static filter on '{unreachable}'"
        names = ", ".join(f"'{m.name}'" for m in measures)
        where = f"the fact behind {names}"
        if wf.enforced:
            raise ResolutionError([static_filter_unreachable_error(label, unreachable, where)])
        report_unapplied_static_filter([], resolved.warnings, None, unreachable, names)

    @staticmethod
    def _leg_bases(model: SemanticModel, measures: list[ResolvedMeasure]) -> set[str]:
        """The model measures a leg holding *measures* computes."""
        return computed_measures(
            model, (name for m in measures for name in (m.component_measures or [m.name]))
        )

    def _star_leg_filters(
        self, resolved: ResolvedQuery, model: SemanticModel, measures: list[ResolvedMeasure]
    ) -> list[ResolvedFilter]:
        """The query's filters the star applies, standing in for the one leg
        left, which holds *measures*: not one a leg skips (``conformed_for``,
        ``unapplied_for``), its other measures named. With no leg left, every
        measure is computed apart and reads the query's filters in its own
        scan: the star applies none an anchored measure reads inside its
        subqueries, whose tables it never joins. One kept for the legs alone
        (``unplaced_reads``) is refused: the star is the anchor's, which joins
        nothing such a filter reads. One reading a table the star does not
        join is skipped, as by a leg that cannot reach it, and its measures
        named: a measure computed apart applies it in its own scan."""
        leg_bases = self._leg_bases(model, measures)
        star_objects = {resolved.base_object} | {
            obj for step in resolved.join_steps for obj in (step.from_object, step.to_object)
        }
        applied: list[ResolvedFilter] = []
        for wf in resolved.where_filters:
            skipped = (
                leg_bases & (wf.conformed_for | wf.unapplied_for) if leg_bases else wf.conformed_for
            )
            if wf.unplaced_reads:
                raise ResolutionError([filter_on_conformed_object_error(wf.unplaced_reads)])
            if skipped:
                self._skip_unapplied_filter(wf, measures, model, resolved)
                continue
            # Each condition on its own, as a leg applies them: the star joins
            # the tables of some, and an AND group is no different from its
            # conditions written apart.
            missing: set[str] = set()
            for condition, roles in wf.role_conditions():
                reads = {via for _, via in roles}
                self._collect_table_refs(condition, reads)
                cfl_projection.collect_correlated_tables(condition, reads)
                if reads <= star_objects:
                    applied.append(
                        replace(
                            wf,
                            expression=condition,
                            conjunct_roles=(frozenset(roles),) if wf.conjunct_roles else (),
                        )
                    )
                else:
                    missing |= reads - star_objects
            if missing:
                self._skip_filter_out_of_reach(wf, missing, measures, model, resolved)
        return applied

    def _skip_filter_out_of_reach(
        self,
        wf: ResolvedFilter,
        missing: set[str],
        measures: list[ResolvedMeasure],
        model: SemanticModel,
        resolved: ResolvedQuery,
    ) -> None:
        """Compute a leg holding *measures* without *wf*, which reads *missing*
        it does not join: a static or enforced filter is skipped or refused,
        a query filter names the measures not reading it in a subquery."""
        if wf.static or wf.enforced:
            self._skip_static_filter_outside_leg(wf, missing, measures, resolved)
            return
        unfiltered = [
            m
            for m in measures
            if not computed_measures(model, m.component_measures or [m.name]) <= wf.conformed_for
        ]
        if unfiltered:
            self._skip_filter_outside_leg(missing, unfiltered, resolved)

    def _skip_unapplied_filter(
        self,
        wf: ResolvedFilter,
        measures: list[ResolvedMeasure],
        model: SemanticModel,
        resolved: ResolvedQuery,
    ) -> None:
        """Name the measures of a leg that skips *wf*: all but those reading it
        inside their conformed subqueries (``conformed_for``)."""
        unapplied = [
            m
            for m in measures
            if not computed_measures(model, m.component_measures or [m.name]) <= wf.conformed_for
        ]
        if not unapplied:
            return
        tables: set[str] = set()
        self._collect_table_refs(wf.expression, tables)
        # A query repeating an enforced static filter keeps it enforced.
        if wf.static or wf.enforced:
            self._skip_static_filter_outside_leg(wf, tables, unapplied, resolved)
        else:
            self._skip_filter_outside_leg(tables, unapplied, resolved)

    @staticmethod
    def _skip_filter_outside_leg(
        missing: set[str], measures: list[ResolvedMeasure], resolved: ResolvedQuery
    ) -> None:
        """Compute a leg without a query filter it cannot reach, and say so.

        Its measures are what that fact holds: refusing the query, or blanking
        them, would hide values the other legs' filter has no bearing on.
        """
        names = ", ".join(f"'{m.name}'" for m in measures)
        report_unapplied_query_filter(resolved.warnings, ", ".join(sorted(missing)), names)

    @staticmethod
    def _report_dimensions_outside_leg(
        unreached: list[ResolvedDimension],
        measures: list[ResolvedMeasure],
        resolved: ResolvedQuery,
    ) -> None:
        """Say that a leg's measures are not split by dimensions its fact cannot reach.

        The leg NULL-pads those dimensions, so every value of its measures lands
        in the one row where they are NULL. The total still adds up, but a reader
        of the grouped rows would take the 0 or NULL in every other row for an
        answer about that group.
        """
        if not unreached:
            return
        dims = ", ".join(f"'{dim.name}'" for dim in unreached)
        objects = ", ".join(f"'{name}'" for name in sorted({d.object_name for d in unreached}))
        names = ", ".join(f"'{m.name}'" for m in measures)
        its, them = ("its", "it") if len(measures) == 1 else ("their", "them")
        verb = "is" if len(unreached) == 1 else "are"
        resolved.warnings.append(
            warning(
                code=WarningCode.DIMENSION_NOT_APPLIED,
                message=(
                    f"{names} cannot be grouped by {dims}: {its} fact cannot reach "
                    f"{objects}, so all {its} values are in the row where {dims} {verb} "
                    f"NULL. The query's other columns are grouped."
                ),
                path="select.dimensions",
                hint=(
                    f"Join {its} fact to {objects} in the model, or query {them} without {dims}."
                ),
                context={
                    "measures": [m.name for m in measures],
                    "dimensions": [dim.name for dim in unreached],
                },
            )
        )

    @staticmethod
    def _group_dimensions_into_legs(
        resolved: ResolvedQuery,
        model: SemanticModel,
    ) -> dict[str, list[ResolvedMeasure]]:
        """Group dimensions into CFL legs for dimension-only queries."""
        return cfl_projection.group_dimensions_into_legs(resolved, model)

    @staticmethod
    def _is_multi_field(measure: ResolvedMeasure) -> bool:
        """Check if a measure has multiple field args (e.g. COUNT(a, b))."""
        return cfl_projection.is_multi_field(measure)

    @staticmethod
    def _resolve_union_alignment_type(
        measure: ResolvedMeasure,
        model: SemanticModel,
        dialect: Dialect | None = None,
    ) -> str | None:
        """The type every UNION leg agrees on for *measure*'s column."""
        return cfl_projection.resolve_union_alignment_type(measure, model, dialect)

    def _resolve_owning_leg_cast_type(
        self,
        measure: ResolvedMeasure,
        model: SemanticModel,
        dialect: Dialect | None = None,
    ) -> str | None:
        return cfl_projection.resolve_owning_leg_cast_type(measure, model, dialect)

    @staticmethod
    def _resolve_null_type_for_field(
        measure: ResolvedMeasure,
        field_idx: int,
        model: SemanticModel,
        dialect: Dialect | None = None,
    ) -> str | None:
        """Resolve the SQL type for NULL padding in CFL UNION ALL legs."""
        return cfl_projection.resolve_null_type_for_field(measure, field_idx, model, dialect)

    @staticmethod
    def _unwrap_aggregation(measure: ResolvedMeasure) -> Expr:
        """Extract the inner expression from an aggregated measure."""
        return cfl_projection.unwrap_aggregation(measure)

    def _build_outer_metric_expr(
        self,
        metric: ResolvedMeasure,
        resolved: ResolvedQuery,
        cte_name: str,
        model: SemanticModel,
        dialect: Dialect | None,
    ) -> Expr:
        """Build the outer query expression for a metric."""
        return cfl_projection.build_outer_metric_expr(
            self, metric, resolved, cte_name, model, dialect
        )

    def _substitute_outer_refs(
        self,
        expr: Expr,
        resolved: ResolvedQuery,
        cte_name: str,
        model: SemanticModel,
        dialect: Dialect | None,
    ) -> Expr:
        """Recursively substitute measure refs with outer aggregations."""
        return cfl_projection.substitute_outer_refs(self, expr, resolved, cte_name, model, dialect)

    @staticmethod
    def _collect_table_refs(expr: Expr, tables: set[str]) -> None:
        """Recursively collect table names from ColumnRef nodes."""
        cfl_projection.collect_table_refs(expr, tables)

    @staticmethod
    def _leg_projects_argument(
        measure: ResolvedMeasure,
        arg: Expr,
        obj_name: str,
        this_measure_names: set[str],
    ) -> bool:
        """Whether this leg supplies *arg* of a multi-field measure, or NULL-pads it.

        A leg that **owns** the measure projects every argument, full stop.
        Grouping already put the measure here because one root reaches all the
        objects its arguments read (``_single_leg_root``), and this leg is that
        root, so a joined column (``corr(Returns.Qty, Calendar.Month)``), a
        computed column expanding to one, and a computed column that reads no
        column at all (``One: {expression: '1'}``) are each as projectable here
        as a bare own-table reference. Nothing else projects them, so any test
        this applies can only take an argument away from the one leg that could
        have supplied it.

        Two narrower rules were tried and both lost arguments this way. Matching
        a bare ``ColumnRef`` on this exact object dropped joined and computed
        columns; also demanding the argument reference *some* table dropped
        constant expressions, whose reference set is empty. In both cases the
        owning leg NULL-padded its own measure's argument, so the tuple count
        counted a column of NULLs and returned 0, and a two-column statistic -
        NULL unless every argument is present - returned NULL, on the dialects
        that pad explicitly; the ones using ``UNION ALL BY NAME`` failed to bind
        instead. A wrong number is the worse half of that.

        A **cross-fact** measure is the other case: no single leg reaches all its
        arguments, so each leg takes the ones rooted in its own fact and the rest
        are padded. A conformed dimension is reachable from every leg, so the
        stricter own-object rule is what keeps two legs from both claiming it.
        """
        if measure.name in this_measure_names:
            return True
        return isinstance(arg, ColumnRef) and arg.table == obj_name

    @staticmethod
    def _within_group_item(measure: ResolvedMeasure) -> OrderByItem | None:
        """The sort key a leg must carry, or ``None`` if it need not carry one."""
        return cfl_projection.within_group_item(measure)

    @staticmethod
    def _remap_cfl_order_by(expr: Expr, resolved: ResolvedQuery, model: SemanticModel) -> Expr:
        """Remap ORDER BY expressions to use CTE aliases for the outer query."""
        return cfl_projection.remap_cfl_order_by(expr, resolved, model)

    def _plan_union_all(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        measures_by_object: dict[str, list[ResolvedMeasure]],
        cross_fact: list[ResolvedMeasure] | None = None,
        qualify_table: Callable[[DataObject], str] | None = None,
        union_by_name: bool = False,
        dialect: Dialect | None = None,
    ) -> QueryPlan:
        """UNION ALL strategy: stack fact legs with NULL padding, aggregate outside.

        When *union_by_name* is True (DuckDB, Snowflake) each leg only emits
        the columns it actually has — the database fills missing columns with
        NULL automatically via ``UNION ALL BY NAME``.
        """
        graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)

        def qualify(obj: DataObject) -> str:
            return qualify_table(obj) if qualify_table else obj.qualified_code

        # Internal composite columns (multi-field arguments, ordered-aggregate
        # sort keys), allocated once so the legs that project them, the legs
        # that NULL-pad them and the outer re-aggregation all agree — and so
        # none of them shadows a column the composite already carries under a
        # user-facing name.
        aliases = cfl_projection.composite_aliases(resolved)

        # Anchored measures are conformed the same way the star planner does
        # it, but the subqueries are joined inside the leg that owns the
        # measure rather than into one shared FROM.
        conformed_facts, conformed_exprs = plan_conformed_facts(resolved, model, qualify)
        facts_by_measure: dict[str, list[ConformedFact]] = {}
        for fact in conformed_facts:
            facts_by_measure.setdefault(fact.measure_name, []).append(fact)

        # Collect all measures across all objects + cross-fact measures
        all_measures: list[ResolvedMeasure] = []
        for measures in measures_by_object.values():
            all_measures.extend(measures)
        if cross_fact:
            all_measures.extend(cross_fact)

        # Data objects each WHERE filter reads — a leg applying it must join
        # these tables so the predicate is valid.
        filter_reads: list[tuple[ResolvedFilter, set[str]]] = []
        for wf in resolved.where_filters:
            reads: set[str] = set()
            self._collect_table_refs(wf.expression, reads)
            # An EXISTS body correlates to an outer table, which the walk above
            # cannot see: the body is a Select, not an expression. Each leg
            # emits that body in its own WHERE, so each leg has to join it.
            cfl_projection.collect_correlated_tables(wf.expression, reads)
            # A role (``via``) is read only where its waypoint is: a leg that
            # cannot reach Purchases does not apply a Purchase Channel filter to
            # its own channel, and one that can joins Purchases for it.
            reads |= wf.waypoints
            filter_reads.append((wf, reads))

        # Build one SELECT per fact object group.
        # Each leg computes its own LCA (least common ancestor) as the lead
        # table — the graph-central node that can reach all dimension objects
        # and the measure's source object with minimal hops.
        union_legs: list[Select] = []
        leg_infos: list[CflLegInfo] = []
        # The filters some leg applies whole.
        applied: list[ResolvedFilter] = []
        # Measures a leg's own joins replicate the object of, with the leg and
        # the leg's view of the query (its joins) that found them.
        leg_dedup: dict[str, tuple[str, int, ResolvedQuery]] = {}
        # Dimensions some leg projects a value for, rather than padding.
        projected: set[str] = set()
        for obj_name, measures in measures_by_object.items():
            leg_builder = QueryBuilder()
            this_measure_names = {m.name for m in measures}
            # The leg's measures as the base measures they compute, for a
            # filter its anchored measures read in their conformed subqueries:
            # the leg neither applies it nor joins what it reads, so it stays
            # rooted at its anchor. Joining Orders for an Orders filter rooted
            # a per-customer leg at Orders.
            leg_bases = self._leg_bases(model, measures)
            # The filterContext measures whose groups the leg carries: its rows
            # are their groups, filtered as their own query filters them.
            carried = self._leg_bases(
                model,
                cfl_projection.filter_context_measures_of_leg(self, resolved, model, obj_name),
            )
            # The leg is one SELECT for every measure on it, so it filters
            # their rows alike: where one of them reads a filter only inside its
            # subquery, or is computed without it, the leg skips it, and names
            # the others (``_skip_unapplied_filter``).
            leg_filters: list[tuple[ResolvedFilter, set[str]]] = []
            for wf, reads in filter_reads:
                if (leg_bases | carried) & (wf.conformed_for | wf.unapplied_for):
                    self._skip_unapplied_filter(wf, measures, model, resolved)
                else:
                    leg_filters.append((wf, reads))
            filter_objects: set[str] = set().union(*(reads for _, reads in leg_filters))

            # Compute reachability from this leg's fact object upfront.
            # Deliberately not ``descendants``: a leg is a star built out of
            # tables and cannot carry an unnest, so a nested object and anything
            # behind one are out of its reach however ordinary their own joins.
            # The fact's one-to-one extensions, walked backwards (the return of
            # each shipment), and what they reach are its own too: joined from
            # the fact, as a star on it joins them, they neither repeat nor lose
            # a fact row. Rooted at the extension instead, a shipment without a
            # return was lost and a return without a shipment counted.
            fact_reach = cfl_projection.fact_reach(graph, obj_name, resolved)
            reachable = fact_reach

            # Collect table references from this leg's own-measure
            # expressions. A measure like ``Electronics Sales`` is
            # defined as ``SUM(CASE WHEN Products.productcat = …
            # THEN Sales.salesamount END)`` — the CASE condition
            # references Products, which must be joined into this
            # leg's FROM. Without this, the generated SQL emits
            # ``"Products"."productcat"`` against a FROM clause that
            # only has Sales + Clients, and the database raises
            # "missing FROM-clause entry for table Products".
            measure_expr_objects: set[str] = set()
            for m in measures:
                self._collect_table_refs(m.expression, measure_expr_objects)
            # A conformed fact is reached by a GROUP BY subquery joined below,
            # not by a join from this leg's lead, so it must not become a join
            # requirement: doing so would join the raw fact and fan the leg out.
            for m in measures:
                for fact in facts_by_measure.get(m.name, ()):
                    measure_expr_objects.discard(fact.object_name)
            if cross_fact:
                for m in cross_fact:
                    if m.name in this_measure_names:
                        self._collect_table_refs(m.expression, measure_expr_objects)

            # A leg's FROM is its *lead*, not its key: the common root of the
            # key and what that key reaches. Where the key is a measure's source
            # on the one side of a join - ``Products``, reaching nothing - the
            # lead is the ``Sales`` that reaches both, and dimensions the lead
            # can produce were being NULL-padded on the grounds that the key
            # could not. Every row of the leg then collapsed into one NULL
            # group. Widen the reachability to the lead where a lead covering
            # the query's dimensions exists at all; where none does, the facts
            # really are independent and the padding below is right.
            # Widened only for what the fact itself does not reach, and never
            # onto one of its extensions, whose rows are not the fact's.
            wanted = (
                {dim.object_name for dim in resolved.dimensions}
                | {obj_name}
                | filter_objects
                | measure_expr_objects
            )
            widened = False
            if not wanted <= fact_reach:
                wide_lead = graph.find_common_root(wanted)
                wide_reach = (
                    graph.descendants_without_unnest(wide_lead) | {wide_lead}
                    if wide_lead
                    else set()
                )
                # A leg kept for an anchor runs on that anchor's rows and is
                # never widened: what it cannot reach from there (a filter on a
                # fact one of its measures conforms, while a plain measure
                # beside it cannot apply it) is skipped and named below, as on
                # any leg. Widened, the leg was rooted at that fact and repeated
                # the anchor's rows.
                anchored_leg = obj_name in set(resolved.anchored_measures.values())
                extension = wide_lead in fact_reach - graph.descendants(obj_name)
                if wide_lead and obj_name in wide_reach and not anchored_leg and not extension:
                    reachable = wide_reach
                    widened = True

            # Roles of one object selected several times: the leg reads the one
            # it reaches, and where it reaches more, its own fact's (each fact
            # shows its own role and pads the others). Two others reached are a
            # tie the leg's routing refuses.
            leg_vias: dict[str, Waypoint] = dict(resolved.via_constraints)
            for role_object, way in resolved.via_constraints.items():
                if isinstance(way, frozenset):
                    usable = sorted(v for v in way if v in reachable)
                    if len(usable) == 1:
                        leg_vias[role_object] = usable[0]
                    elif isinstance(way, Roles) and obj_name in usable:
                        leg_vias[role_object] = obj_name
                    elif isinstance(way, Roles) and len(usable) > 1:
                        # Two roles reached, neither the fact's own: which one
                        # this leg shows is not the compiler's call, and
                        # padding both hid the question.
                        raise ResolutionError(
                            [
                                ambiguous_leg_route(
                                    role_object,
                                    [[via, role_object] for via in usable],
                                    obj_name,
                                )
                            ]
                        )

            # SELECT conformed dimensions — only emit real column refs for
            # dimensions reachable from this leg's fact AND whose `via:`
            # waypoint (if any) is also reachable from this leg's fact.
            # Role-playing dimensions tied to a different fact via `via:`
            # are NULL-padded so each leg only projects the values that
            # belong to its own fact.
            if measures:
                # A role (``via:``) belongs to one fact by design, and the other
                # legs pad it on purpose, so only a plain dimension is reported.
                self._report_dimensions_outside_leg(
                    [
                        dim
                        for dim in resolved.dimensions
                        if dim.via is None and dim.object_name not in reachable
                    ],
                    measures,
                    resolved,
                )
            for dim in resolved.dimensions:
                if _leg_projects(dim, reachable, leg_vias):
                    col: Expr = make_dimension_expr(model, dim, dialect)
                    leg_builder.select(AliasedExpr(expr=col, alias=dim.name))
                    projected.add(dim.name)
                elif not union_by_name:
                    dim_type = dimension_value_type(model, dim)
                    col = (
                        Cast(Literal.null(), type_name=_spelled(dim_type, dialect))
                        if dim_type
                        else Literal.null()
                    )
                    leg_builder.select(AliasedExpr(expr=col, alias=dim.name))

            # SELECT this fact's measures (raw expressions, no aggregation).
            # When union_by_name is True, skip NULL padding for other facts'
            # measures — the database fills them automatically.
            for m in all_measures:
                if self._is_multi_field(m):
                    # The aggregate, not the expression: a declared default
                    # wraps it in a COALESCE whose second argument is the
                    # default itself, which is not one of the aggregate's.
                    assert isinstance(m.aggregate, FunctionCall)
                    fields = cfl_projection.multi_field_arguments(m, dialect)
                    for i, arg in enumerate(m.aggregate.args):
                        alias = aliases.multi_field[m.name][i]
                        field, as_text = fields[i]
                        if self._leg_projects_argument(m, arg, obj_name, this_measure_names):
                            leg_builder.select(AliasedExpr(expr=field, alias=alias))
                        elif not union_by_name:
                            null_type = (
                                "string"
                                if as_text
                                else self._resolve_null_type_for_field(m, i, model, dialect)
                            )
                            null_expr: Expr = (
                                Cast(Literal.null(), type_name=null_type)
                                if null_type
                                else Literal.null()
                            )
                            leg_builder.select(AliasedExpr(expr=null_expr, alias=alias))
                elif m.name in this_measure_names:
                    own_expr: Expr = self._unwrap_aggregation(
                        replace(m, expression=conformed_exprs[m.name])
                        if m.name in conformed_exprs
                        else m
                    )
                    # Whether this leg casts the measure it owns belongs to
                    # ``resolve_owning_leg_cast_type``, which states the rule
                    # and the measurements behind it. Deliberately not restated
                    # here: this spot carried a second copy, it went stale when
                    # #313 changed the rule, and the copy still read as
                    # authoritative while ClickHouse could not run a CFL query
                    # at all (#339). One statement, in the function that
                    # decides.
                    own_type_name = self._resolve_owning_leg_cast_type(m, model, dialect)
                    if own_type_name:
                        own_expr = Cast(expr=own_expr, type_name=own_type_name)
                    leg_builder.select(AliasedExpr(expr=own_expr, alias=m.name))
                    # An ordered aggregate's sort key rides along as its own
                    # column so the outer re-aggregation can order by it.
                    wg_item = self._within_group_item(m)
                    if wg_item is not None:
                        leg_builder.select(
                            AliasedExpr(expr=wg_item.expr, alias=aliases.within_group[m.name])
                        )
                elif not union_by_name:
                    model_measure = model.measures.get(m.name)
                    null_type_name = self._resolve_union_alignment_type(m, model, dialect)
                    if null_type_name is None and model_measure:
                        null_type_name = model_measure.result_type.value
                    null_expr = (
                        Cast(Literal.null(), type_name=null_type_name)
                        if null_type_name
                        else Literal.null()
                    )
                    leg_builder.select(AliasedExpr(expr=null_expr, alias=m.name))
                    # Pad the sort-key column too, so every leg agrees on the
                    # union's column list.
                    if self._within_group_item(m) is not None:
                        key_type = cfl_projection.resolve_sort_key_type(m, model, dialect)
                        key_pad: Expr = (
                            Cast(Literal.null(), type_name=key_type) if key_type else Literal.null()
                        )
                        leg_builder.select(
                            AliasedExpr(expr=key_pad, alias=aliases.within_group[m.name])
                        )

            # Determine the common root for this leg:
            # the deepest directed ancestor that can reach all dimension
            # objects, measure's source object, filter-referenced objects,
            # and any objects referenced by this leg's measure expressions.
            # Only include dimensions reachable from this leg's fact object.
            # A role whose ``via`` the leg cannot reach is padded above, so it
            # joins nothing: a ``required`` join to its table would drop rows.
            leg_dims = [
                dim for dim in resolved.dimensions if _leg_projects(dim, reachable, leg_vias)
            ]
            leg_required = {dim.object_name for dim in leg_dims}
            # A computed dimension inlines its expression, and the objects it
            # reads have to be joined too, or the leg names an alias its FROM
            # chain never binds.
            leg_required.update(
                obj
                for dim in leg_dims
                for obj in model.column_reference_objects(dim.object_name, dim.column_name)
                if obj in reachable
            )
            leg_required.add(obj_name)
            # Only the tables of filter conditions this leg applies: a nested one
            # it never can - the leg has no unnest to reach it with - and one
            # whose tables or role it cannot reach is skipped below, so it must
            # join nothing (a ``required`` join would drop the leg's rows).
            leg_required |= leg_filter_tables(
                (wf for wf, _ in leg_filters if not wf.static),
                reachable,
                self._collect_leg_condition_tables,
            )
            # Include objects referenced by measure expressions, but only
            # those reachable from this leg's fact — cross-fact filter
            # tables would otherwise pull unrelated facts into the leg.
            leg_required.update(measure_expr_objects & reachable)
            static_only = (
                leg_filter_tables(
                    (wf for wf, _ in leg_filters if wf.static),
                    reachable,
                    self._collect_leg_condition_tables,
                )
                - leg_required
            )
            leg_required |= static_only
            # An extension it needs is joined from the fact, which stays the
            # lead: the common root of the two is the extension.
            through_extension = not widened and bool(
                leg_required - graph.descendants_without_unnest(obj_name) - {obj_name}
            )
            lead = obj_name if through_extension else graph.find_common_root(leg_required)
            lead_obj = model.data_objects.get(lead)

            # FROM: the lead (LCA) table
            if lead_obj:
                leg_builder.from_(qualify(lead_obj), alias=lead)

            # Conformed facts for the anchored measures this leg owns: one row
            # per shared key, so many-to-one and no fanout onto the leg's grain.
            for m in measures:
                for fact in facts_by_measure.get(m.name, ()):
                    leg_builder.join(
                        table=fact.select,
                        on=fact.on,
                        join_type=conformed_join_type(),
                        alias=fact.alias,
                    )

            # JOINs: all required objects reachable from the lead
            join_targets = leg_required - {lead}
            steps: list[JoinStep] = []
            if join_targets:
                ties: dict[str, list[list[str]]] = {}
                steps = graph.find_join_path(
                    {lead},
                    leg_required,
                    via_constraints=leg_vias or None,
                    ambiguous=ties,
                    after=static_only,
                )
                if ties:
                    raise ResolutionError(
                        [
                            ambiguous_leg_route(name, routes, lead)
                            for name, routes in sorted(ties.items())
                        ]
                    )
                # Dedupe by alias so a dim reachable through multiple
                # paths within one leg emits only one JOIN — postgres
                # rejects "table specified more than once" when two
                # role-played dims resolve to the same target object.
                joined_aliases: set[str] = {lead}
                for step in steps:
                    if step.reached in joined_aliases:
                        continue
                    target_object = model.data_objects.get(step.reached)
                    if target_object:
                        on_expr = graph.build_join_condition(step)
                        leg_builder.join(
                            table=qualify(target_object),
                            on=on_expr,
                            join_type=step.join_type,
                            alias=step.reached,
                        )
                        joined_aliases.add(step.reached)

            # The leg reads its lead and every table on its joins, a bridge on
            # the way included, and the result cache is invalidated by them.
            reads = {lead}.union(*((s.from_object, s.to_object) for s in steps))
            resolved.subquery_objects |= reads
            resolved.leg_objects |= reads

            # A measure sourced from an object this leg's own joins replicate
            # would be summed once per row of the many side. Resolution cannot
            # see that: its join steps are the base object's, and the step that
            # replicates lives inside a leg. The legs project the values to
            # aggregate rather than aggregating them, so the leg flags the
            # first row of each object row per group instead, below.
            leg_view = replace(resolved, join_steps=steps, base_object=lead, measures=measures)
            # A join that multiplies the leg's fact (a named path through a
            # many-to-many bridge) is refused here as in a plan with one fact,
            # rather than summing every fact row once per bridge row.
            # The dimensions the leg projects only: one it pads (another fact's)
            # is not in its GROUP BY, so it cannot make a bridge a junction.
            detect_fanout(replace(leg_view, dimensions=leg_dims), model)
            found = detect_dedup_measures(leg_view, model)
            for name, object_name in {**found.measures, **found.components}.items():
                leg_dedup[name] = (object_name, len(union_legs), leg_view)

            # Capture leg info for explain
            leg_join_strs = (
                [f"{s.from_object} → {s.to_object}" for s in steps] if join_targets else []
            )
            if lead == obj_name:
                leg_reason = (
                    f'"{lead}" is the measure source — '
                    f"all required dimension objects are reachable from it"
                )
            else:
                leg_reason = (
                    f'"{lead}" is the deepest common root that can reach '
                    f'measure source "{obj_name}" and all reachable dimension objects'
                )
            leg_infos.append(
                CflLegInfo(
                    measure_source=obj_name,
                    common_root=lead,
                    reason=leg_reason,
                    measures=[m.name for m in measures],
                    joins=leg_join_strs,
                    join_steps=list(steps) if join_targets else [],
                )
            )

            # Apply WHERE filters to each leg that reaches what they read. A
            # leg that cannot reach a query filter computes its measures
            # without it and the query names them (``FILTER_NOT_APPLIED``):
            # they are what that fact holds. A static filter applies where
            # relevant, so the leg skips it and says so; one declared
            # ``enforce: always`` refuses the query.
            leg_objects = leg_required | {lead}
            for wf, _reads in leg_filters:
                missing: set[str] = set()
                # The roles a condition tests too: a leg without the waypoint
                # reads the table in another role.
                for condition, roles in wf.role_conditions():
                    condition_objects = {via for _, via in roles}
                    self._collect_table_refs(condition, condition_objects)
                    cfl_projection.collect_correlated_tables(condition, condition_objects)
                    if condition_objects <= leg_objects:
                        self._refuse_role_read_otherwise(roles, leg_vias, obj_name)
                        leg_builder.where(condition)
                    else:
                        missing |= condition_objects - leg_objects
                if not missing:
                    # A leg of no measure carries groups only.
                    if measures:
                        applied.append(wf)
                    continue
                # Enforcement first: a query repeating an enforced static
                # filter makes it the query's, and it stays enforced.
                if wf.static or wf.enforced:
                    # A leg kept for a filterContext measure's dimensions is
                    # named after that measure.
                    named = measures or cfl_projection.filter_context_measures_of_leg(
                        self, resolved, model, obj_name
                    )
                    self._skip_static_filter_outside_leg(wf, missing, named, resolved)
                    continue
                # An anchored measure reading the filter in its conformed
                # subquery is filtered; only the others are named.
                unfiltered = [
                    m
                    for m in measures
                    if not computed_measures(model, m.component_measures or [m.name])
                    <= wf.conformed_for
                ]
                if unfiltered:
                    self._skip_filter_outside_leg(missing, unfiltered, resolved)

            union_legs.append(leg_builder.build())

        # A filter no conformed subquery applies, kept for the parts whose own
        # plans decide: one of them has to apply it.
        for wf, _reads in filter_reads:
            if wf.unplaced_reads and not any(wf is done for done in applied):
                raise ResolutionError([filter_on_conformed_object_error(wf.unplaced_reads)])

        self._reject_unprojected_via_dimensions(resolved, projected, measures_by_object)

        if leg_dedup:
            union_legs, aliases = self._flag_first_object_rows(
                resolved, model, union_legs, leg_dedup, all_measures, union_by_name, dialect
            )

        # Create the UNION ALL CTE
        cte_name = "composite_01"
        # An integer the union would widen beside another leg's NULL is cast
        # alike in every leg.
        union_legs = cast_padded_integers(
            union_legs,
            {
                dim.name: as_integer
                for dim in resolved.dimensions
                if (as_integer := union_integer_type(model, dim, dialect)) is not None
            },
        )
        union_cte = CTE(name=cte_name, query=UnionAll(queries=union_legs))
        # All ColumnRefs that resolve to raw CTE columns inside outer-query
        # aggregate functions are qualified with *cte_name*. ClickHouse otherwise
        # resolves bare identifiers to sibling SELECT aliases first — when those
        # aliases are themselves aggregates (the case for measures and metrics
        # in the outer SELECT), it rejects the resulting nested aggregate as
        # ``ILLEGAL_AGGREGATION``. The qualification is harmless on dialects
        # that resolve column-first.

        # Build outer query: aggregate over the composite CTE
        outer_builder = QueryBuilder()

        # SELECT dimensions.  Coalesce groups emit COALESCE(d1, d2, ...) once
        # under the alias; plain dims keep their original column reference.
        emitted_coalesce_aliases: set[str] = set()
        coalesce_groups: dict[str, list[str]] = {}
        for d in resolved.dimensions:
            if d.coalesce_alias:
                coalesce_groups.setdefault(d.coalesce_alias, []).append(d.name)
        for dim in resolved.dimensions:
            if dim.coalesce_alias:
                if dim.coalesce_alias in emitted_coalesce_aliases:
                    continue
                emitted_coalesce_aliases.add(dim.coalesce_alias)
                outer_builder.select(
                    AliasedExpr(
                        expr=FunctionCall(
                            name="COALESCE",
                            args=[
                                ColumnRef(name=member)
                                for member in coalesce_groups[dim.coalesce_alias]
                            ],
                        ),
                        alias=dim.coalesce_alias,
                    )
                )
            else:
                outer_builder.select(
                    AliasedExpr(
                        expr=ColumnRef(name=dim.name),
                        alias=dim.name,
                    )
                )

        # SELECT aggregated measures and metrics
        # First, aggregate every measure from the UNION ALL legs. This
        # includes component measures pulled in only to feed a metric
        # (e.g. Total Returns / Total Purchases behind Return Rate /
        # Gross Margin). We still compute their aggregate expression and
        # record it in ``outer_measure_exprs`` so HAVING can reference any
        # measure, but we only PROJECT the measures the caller actually
        # requested — otherwise the result carries extra columns the
        # consumer never asked for, which Postgres-federation clients
        # (Dremio) reject as an unexpected dataset shape.
        settings = model.settings
        requested_measure_names = {rm.name for rm in resolved.measures}
        seen_measure_names: set[str] = set()
        outer_measure_exprs: dict[str, Expr] = {}
        for m in all_measures:
            seen_measure_names.add(m.name)
            # Shared with the metric projection so the two cannot drift: this
            # picks the rebuild that matches how the legs projected the measure
            # (concatenated argument columns, or its own single column) and
            # reapplies DISTINCT, the LISTAGG separator and any withinGroup
            # ordering over the sort key the legs carried.
            agg_expr: Expr = cfl_projection.build_outer_measure_expr(m, cte_name, aliases)
            # Apply CAST for resolved data_type (effective_measures so
            # multi-fact synthesized counts get the same integer CAST as
            # declared count measures).
            model_measure = model.effective_measures.get(m.name)
            if model_measure and dialect:
                # Same path as the star planner. Here the argument is the union
                # column rather than the source, which is still the right thing
                # to average: the legs project pre-aggregation rows.
                agg_expr = cast_measure_to_resolved_type(
                    agg_expr, model_measure, settings, dialect, model
                )
            if m.name in requested_measure_names:
                outer_builder.select(AliasedExpr(expr=agg_expr, alias=m.name))
            outer_measure_exprs[m.name] = agg_expr

        # Then, add metric expressions that combine component measures
        for m in resolved.measures:
            if m.component_measures and m.name not in seen_measure_names:
                metric_expr: Expr = self._build_outer_metric_expr(
                    m, resolved, cte_name, model, dialect
                )
                metric = model.metrics.get(m.name)
                if metric and dialect:
                    resolved_type = resolve_metric_data_type(metric, settings)
                    if resolved_type:
                        metric_expr = dialect.cast_to_obml_type(metric_expr, resolved_type)
                outer_builder.select(AliasedExpr(expr=metric_expr, alias=m.name))
                outer_measure_exprs[m.name] = metric_expr

        # Recorded for the wrappers that run after planning. Each of them
        # re-projects some measure's aggregate into a CTE of its own, and every
        # such CTE selects from the composite below - where the fact tables the
        # resolved expressions name are not in scope, so rebuilding from those
        # produces SQL that does not bind.
        resolved.projected_expressions = dict(outer_measure_exprs)
        resolved.composite_cte = cte_name

        outer_builder.from_(cte_name, alias=cte_name)

        # GROUP BY dimensions.  Coalesce groups group by the COALESCE expression
        # itself (most dialects accept either the alias or the expression; the
        # expression is portable across all eight supported dialects). Each
        # group's key, by the alias the query returns it under.
        group_keys: dict[str, Expr] = {}
        for dim in resolved.dimensions:
            alias = dim.coalesce_alias or dim.name
            if alias in group_keys:
                continue
            group_keys[alias] = (
                FunctionCall(
                    name="COALESCE",
                    args=[ColumnRef(name=member) for member in coalesce_groups[alias]],
                )
                if dim.coalesce_alias
                else ColumnRef(name=dim.name)
            )
            outer_builder.group_by(group_keys[alias])

        # GROUPING() flag columns + grouping modifier (rollup/cube) — outer query only
        # so subtotal rows compose correctly over the unioned facts (the
        # individual UNION ALL legs stay at detail grain). A flag reads its
        # group's key, as ``star.py``'s do: PostgreSQL, DuckDB and MySQL refuse
        # a coalesced dimension's alias there, and Dremio reads the alias as
        # the column it names, which returns the key through its flag.
        if resolved.grouping is not None and resolved.dimensions:
            outer_builder.grouping(resolved.grouping.value)
            for alias, key in group_keys.items():
                flag_col = FunctionCall(name="GROUPING", args=[key])
                outer_builder.select(AliasedExpr(expr=flag_col, alias=grouping_flag_alias(alias)))

        # HAVING — expand alias references to actual CAST'd aggregate expressions.
        # A predicate on a measure a later wrapper finishes with a window
        # function is withheld, exactly as ``star.py`` withholds it: only the
        # pre-window aggregate exists here, so evaluating it would filter the
        # wrong value, and ``PASS_HAVING_WINDOW`` applies it over the windowed
        # rows instead. CFL is picked by the planner before any pass runs, so
        # the window pass lands on ``composite_01`` just as it lands on a
        # wrapper's CTE - this is the multi-fact half of the same rule.
        from orionbelt.compiler.having_hoist import windowed_aliases

        deferred = windowed_aliases(resolved)
        for hf in resolved.having_filters:
            if hf.referenced_fields & deferred:
                continue
            outer_builder.having(inline_measure_aliases(hf.expression, outer_measure_exprs))

        # ORDER BY and LIMIT — remap to CTE aliases. The default sort names the
        # columns this query returns, a coalesce group's alias, and the passes
        # wrapping it read the same list.
        if resolved.default_order:
            resolved.order_by_exprs = resolved.default_order_by(coalesced=True)
        for expr, desc, nulls in resolved.order_by_exprs:
            outer_builder.order_by(
                self._remap_cfl_order_by(expr, resolved, model),
                desc=desc,
                nulls_last=_nulls_last(nulls),
            )
        if resolved.limit is not None:
            outer_builder.limit(resolved.limit)
        if resolved.offset is not None:
            outer_builder.offset(resolved.offset)

        outer_select = outer_builder.build()

        # Attach CTE
        final = Select(
            columns=outer_select.columns,
            from_=outer_select.from_,
            joins=outer_select.joins,
            where=outer_select.where,
            group_by=outer_select.group_by,
            having=outer_select.having,
            order_by=outer_select.order_by,
            limit=outer_select.limit,
            offset=outer_select.offset,
            ctes=[union_cte],
            grouping=outer_select.grouping,
        )

        return QueryPlan(ast=final, cfl_legs=leg_infos)

    def _flag_first_object_rows(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        union_legs: list[Select],
        leg_dedup: dict[str, tuple[str, int, ResolvedQuery]],
        all_measures: list[ResolvedMeasure],
        union_by_name: bool,
        dialect: Dialect | None,
    ) -> tuple[list[Select], cfl_projection.CompositeAliases]:
        """Flag, in each leg, the first row of each row of a replicated object.

        The leg owning a deduplicated measure projects
        ``ROW_NUMBER() OVER (PARTITION BY <dimensions>, <object key>) = 1`` for
        it, where the key is present: a base row the join found no object row
        for is not one of the object's rows. Every other leg pads the column.
        The outer aggregate then reads its input only on flagged rows (see
        :func:`cfl_projection.build_outer_measure_expr`), so each object row
        counts once per group - the rows the grain dedup pass keeps with a
        DISTINCT in a single-fact plan.

        A multi-field measure spreads its arguments over several union columns
        and is refused rather than flagged, and so is any coarser grain the
        outer query combines the groups into: a total, a grain override or a
        rollup would add up groups that share an object row.
        """
        by_name = {m.name: m for m in (*all_measures, *resolved.metric_components.values())}
        multi_field = sorted(
            n for n in leg_dedup if n in by_name and self._is_multi_field(by_name[n])
        )
        if multi_field:
            listed = ", ".join(f"'{name}'" for name in multi_field)
            raise ResolutionError(
                [
                    SemanticError(
                        code="INCOMPATIBLE_COMBINATION",
                        message=(
                            f"Measure(s) {listed} are sourced from an object whose rows this "
                            f"query's joins replicate, so they must be aggregated over "
                            f"deduplicated rows. They aggregate several columns, which a "
                            f"query spanning facts that cannot be joined carries through "
                            f"its UNION ALL separately, so their rows cannot be flagged."
                        ),
                        path="select.measures",
                        hint=(
                            "Query the measure without the measures from the other fact, or "
                            "set allowFanOut: true to aggregate the duplicated rows as-is."
                        ),
                        context={"measures": multi_field},
                    )
                ]
            )

        coarser = sorted(
            n for n in leg_dedup if n in by_name and (by_name[n].total or by_name[n].grain_override)
        )
        combined: str | None = None
        if coarser:
            combined = "A total or grain override"
        elif resolved.grouping is not None:
            combined = resolved.grouping.value.upper()
        if combined is not None:
            listed = ", ".join(f"'{name}'" for name in coarser or sorted(leg_dedup))
            raise ResolutionError(
                [
                    SemanticError(
                        code="INCOMPATIBLE_COMBINATION",
                        message=(
                            f"Measure(s) {listed} are sourced from an object whose rows this "
                            f"query's joins replicate, and a query spanning facts that cannot "
                            f"be joined deduplicates them per group of its own grain. "
                            f"{combined} combines those groups, which share object rows, "
                            f"so they would be counted again."
                        ),
                        path="select.measures",
                        hint=(
                            "Query the measure without the measures from the other fact, or "
                            "at the query's own grain."
                        ),
                        context={"measures": coarser or sorted(leg_dedup)},
                    )
                ]
            )

        resolved.leg_dedup_targets = {name: entry[0] for name, entry in leg_dedup.items()}
        aliases = cfl_projection.composite_aliases(resolved)
        legs = list(union_legs)
        for name in sorted(leg_dedup):
            object_name, owner, leg_view = leg_dedup[name]
            keys: list[Expr] = [
                make_column_expr(model, object_name, key)
                for key in dedup_identity(object_name, [name], leg_view, model)
            ]
            present: Expr | None = None
            for key in keys:
                not_null = IsNull(expr=key, negated=True)
                present = not_null if present is None else BinaryOp(present, "AND", not_null)
            assert present is not None
            # The first copy the measure's own filter admits: copies of one
            # row differ in what the repeating join brings (a tag), and the
            # first may be one the filter drops.
            gate = cross_object_gate(name, object_name, model, resolved)
            if gate is not None:
                present = BinaryOp(present, "AND", gate)
            for idx, leg in enumerate(legs):
                if idx == owner:
                    dims = self._leg_grouping(resolved, leg)
                    flag: Expr = CaseExpr(
                        when_clauses=[
                            (
                                present,
                                WindowFunction(
                                    func_name="ROW_NUMBER",
                                    partition_by=[*dims, *keys, *([gate] if gate else [])],
                                    order_by=[OrderByItem(expr=key) for key in keys],
                                ),
                            )
                        ]
                    )
                elif union_by_name:
                    continue
                else:
                    flag = Cast(Literal.null(), type_name="int")
                legs[idx] = replace(
                    leg,
                    columns=[*leg.columns, AliasedExpr(expr=flag, alias=aliases.first_flags[name])],
                )
        return legs, aliases

    @staticmethod
    def _leg_grouping(resolved: ResolvedQuery, leg: Select) -> list[Expr]:
        """The outer query's grouping, as *leg* projects it.

        One expression per output group: a coalesced dimension groups by
        ``COALESCE`` of its members, so two members collapsing into one output
        value are one group here too. A member the leg does not project (under
        ``UNION ALL BY NAME``) is NULL, which ``COALESCE`` skips anyway.
        """
        projected = {col.alias: col.expr for col in leg.columns if isinstance(col, AliasedExpr)}
        grouping: list[Expr] = []
        seen: set[str] = set()
        for dim in resolved.dimensions:
            key = dim.coalesce_alias or dim.name
            if key in seen:
                continue
            seen.add(key)
            members = [
                projected[d.name]
                for d in resolved.dimensions
                if (d.coalesce_alias or d.name) == key and d.name in projected
            ]
            if len(members) > 1:
                grouping.append(FunctionCall(name="COALESCE", args=members))
            elif members:
                grouping.append(members[0])
        return grouping

    # -- dimensionsExclude: EXCEPT-based anti-join ----------------------------

    def _plan_dimensions_exclude(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None = None,
        dialect: Dialect | None = None,
    ) -> QueryPlan:
        """Plan a dimensionsExclude query using EXCEPT pattern."""
        return cfl_exclude.plan_dimensions_exclude(self, resolved, model, qualify_table, dialect)

    @staticmethod
    def _partition_dimensions(
        resolved: ResolvedQuery,
        graph: JoinGraph,
    ) -> list[list[ResolvedDimension]]:
        """Partition dimensions into groups on independent branches."""
        return cfl_exclude.partition_dimensions(resolved, graph)

    @staticmethod
    def _build_group_distinct_select(
        dims: list[ResolvedDimension],
        model: SemanticModel,
        graph: JoinGraph,
        qualify: Callable[[DataObject], str],
        via_constraints: Mapping[str, Waypoint] | None = None,
        dialect: Dialect | None = None,
        enforced: Sequence[ResolvedFilter] = (),
    ) -> Select:
        """Build SELECT DISTINCT (via GROUP BY) for a group of dimensions."""
        return cfl_exclude.build_group_distinct_select(
            dims,
            model,
            graph,
            qualify,
            via_constraints=via_constraints,
            dialect=dialect,
            enforced=enforced,
        )

    def _build_existing_pairs_select(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        graph: JoinGraph,
        qualify: Callable[[DataObject], str],
        dialect: Dialect | None = None,
        root: str | None = None,
    ) -> Select:
        """Build SELECT for existing dimension combinations via fact-table joins."""
        return cfl_exclude.build_existing_pairs_select(
            self, resolved, model, graph, qualify, dialect, root
        )


def _spelled(type_name: str, dialect: Dialect | None) -> str:
    """*type_name* as *dialect* spells it where it has a width, ``decimal(p, s)``
    (:func:`dimension_value_type`): BigQuery's ``NUMERIC`` holds 9 places, a
    wider one is a ``BIGNUMERIC``. Other names the dialect resolves itself."""
    if dialect is None or not type_name.startswith("decimal("):
        return type_name
    return dialect.render_obml_type(parse_data_type(type_name))
