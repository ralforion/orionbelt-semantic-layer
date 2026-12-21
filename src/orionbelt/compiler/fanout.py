# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Fanout detection: identifies join paths that cause row multiplication."""

from __future__ import annotations

from typing import Any

from orionbelt.compiler.graph import JoinStep, joined_beneath
from orionbelt.compiler.metric_expansion import metric_leaf_measure_names
from orionbelt.compiler.resolution import ResolvedQuery
from orionbelt.models.errors import SemanticError
from orionbelt.models.expressions import find_qualified_refs
from orionbelt.models.semantic import Cardinality, SemanticModel
from orionbelt.models.warnings import WarningCode, warning


class FanoutError(Exception):
    """Raised when a join path causes row multiplication (fanout) for a measure.

    Carries one :class:`SemanticError` per refused measure, like
    ``ResolutionError``, so every surface can report a stable ``code`` with its
    ``hint`` and ``context``. Subclasses set their own class-level ``code``.
    """

    code = "FANOUT"

    def __init__(
        self,
        message: str = "",
        *,
        errors: list[SemanticError] | None = None,
        hint: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        if errors is None:
            errors = [SemanticError(code=self.code, message=message, hint=hint, context=context)]
        self.errors = errors
        self.message = "; ".join(e.message for e in errors)
        super().__init__(self.message)


def _step_causes_fanout(step: JoinStep) -> bool:
    """Check whether a single join step causes fanout.

    - many-to-many: always fanout
    - many-to-one + reversed (traversed as one-to-many): fanout
    - one-to-one: never fanout
    - many-to-one (forward): never fanout
    - an unnest: multiplies its parent, but not here — see below
    """
    if step.nested:
        # An unnest does multiply rows, and the multiplied side is the parent.
        # It is not reported here because it is not a refusal: the parent's
        # measures are deduplicated by ``grain_dedup`` in a CTE of their own,
        # which is the same answer a forward many-to-one already gets. What
        # this function reports is row multiplication nothing downstream can
        # repair.
        return False
    if step.cardinality == Cardinality.MANY_TO_MANY:
        return True
    return step.cardinality == Cardinality.MANY_TO_ONE and step.reversed


def _reject_sibling_unnests(resolved: ResolvedQuery, model: SemanticModel) -> None:
    """Refuse a measure on a nested object when a second one is also unnested.

    Two laterals off the same parent are a genuine cross product of two child
    grains: measured against 14,673 demo charges, grouping by label value *and*
    credit type overstates total spend by 3.33x, and every cell is wrong. Each
    nested object's elements are repeated once per element of the other, and
    nothing can deduplicate them — a nested object has no key, by design.

    Only a *measure* on a nested object is refused. Dimensions from two of them
    are safe here for the same reason the refusal is needed: it is the parent's
    identity that the deduplicating CTE keys on, and that identity is unaffected
    by how many arrays multiplied it, so a parent-side measure grouped by both
    stays correct.

    One leg per nested object, unioned, is what this becomes: per-group values
    are then exact, though they still overlap, because a charge belongs to every
    group its arrays put it in. Refusing is what the compiler does until that
    exists, since the alternative is a number wrong by a factor that varies with
    how many elements each array carries.
    """
    unnested = sorted({step.to_object for step in resolved.join_steps if step.nested})
    if len(unnested) < 2:
        return
    effective = model.effective_measures
    on_nested = sorted(
        {
            name
            for name in _measures_to_check(resolved)
            if (m := effective.get(name)) is not None
            and not m.allow_fan_out
            and m.source_objects & set(unnested)
        }
    )
    if not on_nested:
        return
    listed = ", ".join(f"'{name}'" for name in on_nested)
    objects = ", ".join(f"'{name}'" for name in unnested)
    raise FanoutError(
        errors=[
            SemanticError(
                code="NESTED_FANOUT",
                message=(
                    f"Measure(s) {listed} are sourced from a nested data object, and this "
                    f"query unnests {objects} together. Each one's elements are repeated "
                    f"once per element of the other, and a nested object has no key to "
                    f"deduplicate them by — its rows exist only inside its parent's. Query "
                    f"one nested object at a time, or set allowFanOut: true if the "
                    f"multiplication is intended."
                ),
                context={"measures": on_nested, "nestedObjects": unnested},
            )
        ]
    )


def _measures_to_check(resolved: ResolvedQuery) -> list[str]:
    """Every measure the query evaluates: selected ones and metric leaves.

    Deduplicated, order preserved, because a metric and a selected measure can
    name the same leaf and reporting it twice reads as two problems.
    """
    names: list[str] = []
    for m in resolved.measures:
        if m.component_measures:
            names.extend(metric_leaf_measure_names(m, resolved.metric_components))
        else:
            names.append(m.name)
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return unique


_ADDITIVE_AGGREGATIONS = frozenset({"sum", "count", "count_distinct"})


def _fanout_resolved_by_group_by(
    step: JoinStep,
    multiplied_object: str,
    dim_objects: set[str],
    join_steps: list[JoinStep],
    deduplicated: bool,
    keyed: set[str],
    model: SemanticModel,
) -> str | None:
    """Check if a fanout-causing step is resolved by GROUP BY dimensions.

    A reversed many-to-one join through a **junction/bridge table** is
    harmless when dimensions from the "other side" of the junction are
    in the query's GROUP BY: each group holds the base rows that belong
    to it, and :mod:`~orionbelt.compiler.grain_dedup` aggregates each of
    them once per group.

    Example: ``Movies ← Movie Directors → Directors`` — the reversed
    join ``Movies ← Movie Directors`` multiplies movie rows by the
    number of directors, and grouping by ``Director`` counts the movies
    of each.

    The check identifies junction tables by what the query joined *through*
    the "new" table (the one causing multiplication): the objects its rows
    name by a join.  If any of those "other side" objects have a
    dimension in the GROUP BY, the fanout is resolved.  An object the model
    reaches from the bridge but the query joined another way (a channel
    joined to the fact directly) says nothing about the bridge's copies.

    Returns the junction table name if resolved, ``None`` otherwise.
    """
    # The "new" table being joined (causes multiplication of the base)
    new_table = step.from_object if step.reversed else step.to_object

    # "Other side" = the objects the junction's own rows name by a join (a
    # movie's director), and what these lead to (the director's country).  Not
    # an object one row per junction row, as the junction's own columns do not
    # count either.  Two junction rows of one base row can share a group there,
    # two directors of one country: a measure ``grain_dedup`` aggregates once
    # per group (*deduplicated*) is right all the same.  Another one only where
    # the group tells the junction's rows apart: by the key of what they name
    # (*keyed*, every primary key column grouped), not by another of its
    # columns, which two directors can share; and only where the junction's
    # rows are one per pair, its primary key within the columns of its two
    # joins: two rows naming one movie and one director are counted twice.
    named = {
        s.to_object
        for s in join_steps
        if s.from_object == new_table and not s.reversed and s.cardinality != Cardinality.ONE_TO_ONE
    } - {multiplied_object, new_table}
    if deduplicated:
        onward = [
            s for s in join_steps if not s.reversed or s.cardinality == Cardinality.ONE_TO_ONE
        ]
        other_sides: set[str] = set().union(*(joined_beneath(onward, name) for name in named))
        grouped = (other_sides - {multiplied_object, new_table}) & dim_objects
    else:
        junction = model.data_objects.get(new_table)
        key = {c for c, col in junction.columns.items() if col.primary_key} if junction else set()
        to_base = set(step.from_columns if step.from_object == new_table else step.to_columns)
        grouped = {
            s.to_object
            for s in join_steps
            if s.from_object == new_table
            and s.to_object in named & keyed
            and key
            and key <= to_base | set(s.from_columns)
        }
    return new_table if grouped else None


def _alike(name: str, join_steps: list[JoinStep]) -> set[str]:
    """*name* and what the query joins to it one-to-one."""
    return joined_beneath([s for s in join_steps if s.cardinality == Cardinality.ONE_TO_ONE], name)


def detect_fanout(resolved: ResolvedQuery, model: SemanticModel) -> None:
    """Check all measures for fanout and raise ``FanoutError`` if detected.

    For each measure (and each metric component), skip if
    ``allow_fan_out=True`` on the model measure.  Walk
    ``resolved.join_steps`` — if any step causes fanout for that
    measure's source object, collect an error.

    **Junction table exception:** when a reversed many-to-one step goes
    through a bridge/junction table that connects the measure's source
    to a dimension table, and that dimension is in the query's GROUP BY,
    the fanout is harmless and is allowed without error.
    """
    if not resolved.join_steps:
        return

    _reject_sibling_unnests(resolved, model)

    errors: list[SemanticError] = []

    # Dimension objects in the query (these become GROUP BY columns)
    dim_objects = {d.object_name for d in resolved.dimensions}
    joined = {resolved.base_object} | {step.reached for step in resolved.join_steps}
    # Objects the query groups by every primary key column of, at no grain.
    grouped_columns: dict[str, set[str]] = {}
    for d in resolved.dimensions:
        if d.grain is None:
            grouped_columns.setdefault(d.object_name, set()).add(d.column_name)
    keyed = {
        name
        for name, columns in grouped_columns.items()
        if name in model.data_objects
        and (key := {c for c, col in model.data_objects[name].columns.items() if col.primary_key})
        and key <= columns
    }

    # Direct measures plus metric components, followed through nested derived
    # metrics — those inline into the same expression, so their leaves face the
    # same replicating join.
    unique_measures = _measures_to_check(resolved)

    # Build global column lookup for expression-based measures
    global_columns: dict[str, str] = {}
    for obj_name, obj in model.data_objects.items():
        for col_name in obj.columns:
            global_columns[col_name] = obj_name

    effective_measures = model.effective_measures
    for measure_name in unique_measures:
        model_measure = effective_measures.get(measure_name)
        if model_measure is None:
            continue
        if model_measure.allow_fan_out:
            continue

        # Determine which data objects this measure references
        source_objects: set[str] = set()
        for cref in model_measure.columns:
            if cref.view:
                source_objects.add(cref.view)
        if model_measure.expression:
            col_refs = find_qualified_refs(model_measure.expression)
            for obj_name, _col_name in col_refs:
                source_objects.add(obj_name)

        # An anchored measure is evaluated per row of its anchor, a shared key
        # included (per customer), whose rows a join repeats as a fact's.
        if anchor := resolved.anchored_measures.get(measure_name):
            source_objects.add(anchor)

        if not source_objects:
            continue
        # ``grain_dedup`` counts a row once per group when it reads every
        # column the measure does, on the query's joins: an anchored measure
        # reads a conformed fact's beside them.
        deduplicated = source_objects <= joined

        # Check each join step for fanout
        for step in resolved.join_steps:
            if _step_causes_fanout(step):
                # Determine which side gets row multiplication.
                # When reversed, from_object/to_object represent the
                # declared direction (swapped); the actual traversal
                # origin (whose rows get multiplied) is to_object.
                multiplied_object = step.to_object if step.reversed else step.from_object
                repeated = _repeated_with(step, resolved, model, dim_objects)
                if source_objects & ({multiplied_object} | repeated):
                    # Check if the junction table pattern resolves the fanout
                    junction = _fanout_resolved_by_group_by(
                        step,
                        multiplied_object,
                        dim_objects,
                        resolved.join_steps,
                        deduplicated,
                        keyed,
                        model,
                    )
                    if junction is not None:
                        # Warn for additive aggregations: grand totals may
                        # be inflated because each fact row contributes to
                        # multiple (dimension1, dimension2, ...) groups.
                        agg = model_measure.aggregation.lower()
                        if agg in _ADDITIVE_AGGREGATIONS:
                            resolved.warnings.append(
                                warning(
                                    code=WarningCode.FAN_TRAP_RISK,
                                    message=(
                                        f"Measure '{measure_name}' ({agg.upper()}): "
                                        f"cross-join through '{junction}' — per-group "
                                        f"values are correct but grand totals may be "
                                        f"inflated"
                                    ),
                                    hint=(
                                        "Add the junction-table dimension to the GROUP BY, "
                                        "or use the Composite Fact Layer pattern."
                                    ),
                                    context={
                                        "measure": measure_name,
                                        "aggregation": agg.upper(),
                                        "junction": junction,
                                    },
                                )
                            )
                        continue

                    forcing = _dimensions_behind(step, resolved)
                    named = "the dimensions that force that join"
                    if forcing:
                        named += " (" + ", ".join(f"'{d}'" for d in forcing) + ")"
                    errors.append(
                        SemanticError(
                            code=FanoutError.code,
                            message=(
                                f"Measure '{measure_name}' would be inflated by the selected "
                                f"dimensions: reaching them requires a one-to-many join (from "
                                f"'{step.from_object}' to '{step.to_object}') that duplicates "
                                "its rows, so its totals would be overcounted. "
                                f"Remove '{measure_name}' or {named}, or set allowFanOut: "
                                "true on the measure if the duplication is intended."
                            ),
                            context={
                                "measure": measure_name,
                                "fromObject": step.from_object,
                                "toObject": step.to_object,
                                "dimensions": forcing,
                            },
                        )
                    )

    if errors:
        raise FanoutError(errors=errors)


def _repeated_with(
    step: JoinStep, resolved: ResolvedQuery, model: SemanticModel, dim_objects: set[str]
) -> set[str]:
    """The objects whose rows ``step`` repeats besides its own origin.

    The step multiplies the rows that lead to it: the base's, and with them
    those of every object joined to the base one-to-one, on the way to the
    step or beside it (a profile one row per sale). In ``Fact -> Account
    -> Bridge`` (many-to-many) the bridge repeats each Account row, and so
    each Fact row joined to it, though the step starts from Account. An
    object reached by a forward many-to-one on the way is replicated already
    and its measures deduplicated (``grain_dedup``), so it is not counted. A
    step after one that multiplies rows already multiplies them again, but for
    a bridge's own join to what the query groups by (``Movies <- Movie
    Directors -> Directors``, both many-to-many), which tells its rows apart.
    A way across two data sources is left to the federation planner, which
    refuses it in its own words.
    """
    origin = step.to_object if step.reversed else step.from_object

    def source(name: str) -> str | None:
        # As ``federation.source_name`` reads it: a nested object's is its root's.
        if name not in model.data_objects:
            return None
        root = model.data_objects[model.unnest_root(name)]
        default = model.settings.default_data_source if model.settings else None
        return root.data_source or default

    into: dict[str, JoinStep] = {}
    for other in resolved.join_steps:
        into.setdefault(other.reached, other)
    chain = [origin]
    while chain[-1] in into and chain[-1] != resolved.base_object and len(chain) <= len(into):
        parent = into[chain[-1]]
        if (
            _step_causes_fanout(parent)
            and chain[-1] == origin
            and not step.reversed
            and _alike(step.reached, resolved.join_steps) & dim_objects
        ):
            return set()
        chain.append(parent.to_object if parent.reversed else parent.from_object)
    if len({source(name) for name in (*chain, step.from_object, step.to_object)}) > 1:
        return set()
    if chain[-1] != resolved.base_object:
        return set()
    # The base and everything joined to it one-to-one, a sibling of the way
    # to the step included, except what the step itself brings in.
    behind = {step.reached}
    for other in resolved.join_steps:
        if (other.to_object if other.reversed else other.from_object) in behind:
            behind.add(other.reached)
    repeated = {resolved.base_object}
    grew = True
    while grew:
        grew = False
        for other in resolved.join_steps:
            origin_of = other.to_object if other.reversed else other.from_object
            if (
                other.cardinality == Cardinality.ONE_TO_ONE
                and origin_of in repeated
                and other.reached not in repeated
                and other.reached not in behind
            ):
                repeated.add(other.reached)
                grew = True
    return repeated - {origin}


def _dimensions_behind(step: JoinStep, resolved: ResolvedQuery) -> list[str]:
    """Selected dimensions the query can only reach through ``step``.

    Join steps are ordered from the base object outward, so one pass collects
    every object joined in after ``step`` from the side it brings in.
    """
    behind = {step.from_object if step.reversed else step.to_object}
    for other in resolved.join_steps:
        origin = other.to_object if other.reversed else other.from_object
        if origin in behind:
            behind.add(other.from_object if other.reversed else other.to_object)
    return [d.name for d in resolved.dimensions if d.object_name in behind]
