# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""CFL outer-projection / null-padding / measure-ref helpers.

Extracted from ``cfl.py``. Functions that need planner state take the
:class:`~orionbelt.compiler.cfl.CFLPlanner` instance as their first argument
(``planner``); the rest are pure helpers. The planner keeps thin delegators so
its public surface is unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import (
    BinaryOp,
    CaseExpr,
    ColumnRef,
    Exists,
    Expr,
    FunctionCall,
    Literal,
    OrderByItem,
)
from orionbelt.compiler.expr_rewrite import (
    collect_column_refs,
    collect_referenced_tables,
    map_nodes,
)
from orionbelt.compiler.filters import measure_row_objects
from orionbelt.compiler.graph import JoinGraph
from orionbelt.compiler.metric_expansion import (
    exact_components,
    expand_metric_expression,
    metric_leaf_components,
)
from orionbelt.compiler.resolution import (
    ResolutionError,
    ResolvedMeasure,
    ResolvedQuery,
    make_column_expr,
)
from orionbelt.compiler.type_resolver import resolve_measure_data_type
from orionbelt.dialect.base import Dialect
from orionbelt.models.errors import SemanticError
from orionbelt.models.semantic import (
    DataColumnRef,
    DataObjectColumn,
    Measure,
    SemanticModel,
)
from orionbelt.models.types import DecimalType, parse_data_type

if TYPE_CHECKING:
    from orionbelt.compiler.cfl import CFLPlanner


def group_dimensions_into_legs(
    resolved: ResolvedQuery,
    model: SemanticModel,
) -> dict[str, list[ResolvedMeasure]]:
    """Group dimensions into CFL legs for dimension-only queries.

    For each dimension, find the fact/bridge table that can reach it
    via directed join paths, and use that as the leg's key object.
    Returns empty measure lists per leg (dimension-only, no aggregates).
    """
    graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
    legs: dict[str, list[ResolvedMeasure]] = {}
    assigned: set[str] = set()

    # Build a lookup: for each dimension object, which fact tables can reach it?
    dim_objects = {d.object_name for d in resolved.dimensions}
    fact_candidates: list[tuple[str, set[str]]] = []
    for obj_name, obj in model.data_objects.items():
        if not obj.joins:
            continue
        # A leg joins; it does not unnest. A dimension behind a containment
        # edge is out of its reach however ordinary its own join is.
        reachable_dims = dim_objects & (graph.descendants_without_unnest(obj_name) | {obj_name})
        if reachable_dims:
            fact_candidates.append((obj_name, reachable_dims))

    # Greedy: pick fact table covering most unassigned dimensions first
    fact_candidates.sort(key=lambda x: (-len(x[1]), x[0]))
    for fact_obj, reachable in fact_candidates:
        covers = reachable - assigned
        if covers:
            legs[fact_obj] = []
            assigned.update(covers)

    return legs


def is_multi_field(measure: ResolvedMeasure) -> bool:
    """Check if a measure has multiple field args (e.g. COUNT(a, b)).

    Reads :attr:`ResolvedMeasure.aggregate`, not ``expression``: a declared
    ``defaultValue`` wraps the aggregate in a two-argument ``COALESCE``, and
    counting that as a multi-field aggregate spread the default across the
    union legs as a column of its own.
    """
    return isinstance(measure.aggregate, FunctionCall) and len(measure.aggregate.args) > 1


def _source_column(ref: DataColumnRef, model: SemanticModel) -> DataObjectColumn | None:
    obj = model.data_objects.get(ref.view) if ref.view else None
    return obj.columns.get(ref.column) if obj and ref.column else None


def _sort_key_column(measure: ResolvedMeasure, model: SemanticModel) -> DataObjectColumn | None:
    model_measure = model.effective_measures.get(measure.name)
    if model_measure is None or model_measure.within_group is None:
        return None
    return _source_column(model_measure.within_group.column, model)


def resolve_sort_key_type(
    measure: ResolvedMeasure, model: SemanticModel, dialect: Dialect | None = None
) -> str | None:
    """The type of the NULL pads of *measure*'s sort-key column, or ``None`` for
    bare ones.

    Bare wherever the engine gives a union column of leading NULLs the type of
    the leg with a value (``Dialect.untyped_union_nulls_resolve``), since a
    typed pad can only be a guess from the model: cast to it, a DateTime64
    key lost its milliseconds on ClickHouse and a double of 1e-25 its value in
    a decimal, and the winning row changed. The owning leg's key is never
    cast, for the same reason.

    Postgres resolves leading NULLs as text (``UNION types text and bigint
    cannot be matched``), so there the pads are typed as the key aligns: an
    integer key on BIGINT, a fractional one on its declared width or the wide
    decimal, anything else on its own type. Postgres then unifies to the key's
    own type (numeric with numeric is plain numeric; a numeric pad with a
    double is a double), where a FLOAT pad had made an exact decimal key a
    double and tied 9007199254740993 with 9007199254740992.
    """
    if dialect is None or dialect.untyped_union_nulls_resolve:
        return None
    column = _sort_key_column(measure, model)
    if column is None:
        return None
    kind = column.abstract_type.value
    if kind not in _NUMERIC_KINDS:
        return kind
    return _numeric_alignment(kind, column, dialect)


def resolve_null_type_for_field(
    measure: ResolvedMeasure,
    field_idx: int,
    model: SemanticModel,
    dialect: Dialect | None = None,
) -> str | None:
    """Resolve the SQL type for NULL padding in CFL UNION ALL legs.

    Two regimes apply:

    * **Numeric aggregates** (SUM / AVG / MIN / MAX / MEDIAN / etc.) —
      the inner column projection is the *aggregate's input column*, and
      OBSL casts the outer aggregate to the measure's declared
      ``dataType`` (e.g. ``decimal(18, 2)``). Padding with that same
      declared type keeps every CFL leg's column compatible with the
      outer ``SUM``/``AVG`` and avoids ClickHouse's ``Decimal`` +
      ``Float64`` Variant trap (where padding with the column's
      declared OBML ``abstractType: float`` mismatches storage as
      ``Decimal`` and produces ``ILLEGAL_TYPE_OF_ARGUMENT``).

    * **Passthrough aggregates** (COUNT / COUNT_DISTINCT / LISTAGG) — the
      inner column projection is the *raw column itself* (e.g. ``complid``,
      a text ID). The outer ``COUNT(DISTINCT ...)`` happily counts any
      type, but each CFL leg's column must agree on a type for
      ``UNION ALL``. Padding with the declared aggregate output type
      (BIGINT) trips strict-typed engines (Postgres / MySQL / strict
      ClickHouse) when the source column is text. Pad with the
      source column's abstract type instead.

      LISTAGG belongs here for a sharper reason than type-strictness: its
      declared result type resolves to the numeric default, so treating it
      as a numeric aggregate cast the *source* column to it and emitted
      ``CAST("Sales"."product" AS FLOAT)`` over a text column — SQL that
      every engine rejects at execution ("Could not convert string 'widget'
      to FLOAT"). Any LISTAGG in a multi-fact query was broken this way.

    For multi-field measures (e.g. ``COUNT(a, b)``), per-column
    abstract types are used regardless of aggregation kind.
    """
    model_measure = model.effective_measures.get(measure.name)
    if not model_measure:
        return None
    agg = (model_measure.aggregation or "").lower()
    is_passthrough_style = agg in ("count", "count_distinct", "listagg")
    # Multi-field measures: per-column abstract_type for each slot.
    if len(model_measure.columns) > 1:
        if field_idx < len(model_measure.columns):
            ref = model_measure.columns[field_idx]
            obj = model.data_objects.get(ref.view) if ref.view else None
            if obj and ref.column in obj.columns:
                return _raw_column_pad(
                    _argument_kind(measure, field_idx, obj.columns[ref.column]), dialect
                )
        return model_measure.result_type.value
    # A single column the legs project raw: a passthrough's, or one that is
    # not a number at all. A text or temporal value aggregated by min / max /
    # first / last / mode keeps its own type; aligned on the numeric default it
    # was cast to FLOAT, which no engine does to a string or a date.
    if len(model_measure.columns) == 1:
        column = _source_column(model_measure.columns[0], model)
        if column is not None:
            kind = _argument_kind(measure, 0, column)
            if is_passthrough_style or kind not in _NUMERIC_KINDS:
                return _raw_column_pad(kind, dialect)
    # Numeric aggregates: align padding with the outer CAST target.
    if dialect is not None and len(model_measure.columns) <= 1:
        resolved = resolve_measure_data_type(model_measure, model.settings, model)
        if resolved is not None:
            return dialect.render_obml_type(resolved)
    # Fallback to measure result_type.
    return model_measure.result_type.value


def _argument_kind(measure: ResolvedMeasure, index: int, column: DataObjectColumn) -> str:
    """The abstract type of what *measure* aggregates: *column*'s, or ``int`` for a
    boolean the resolver made a number. The union has to keep it one."""
    call = measure.aggregate
    kinds = call.argument_types if isinstance(call, FunctionCall) else []
    return (kinds[index] if index < len(kinds) else None) or column.abstract_type.value


def _raw_column_pad(kind: str, dialect: Dialect | None) -> str:
    """The type of the NULL beside a column of *kind* that its leg projects as it is."""
    return kind if dialect is None else dialect.union_null_type(kind)


#: Abstract types whose legs align on a number: an integer on BIGINT, a
#: fractional one (``float`` or ``decimal``) on its declared or the wide decimal.
_NUMERIC_KINDS = frozenset({"int", "float", "decimal"})


# Scale used to align a numeric aggregate's UNION legs when the model has not
# declared the source column's own scale, leaving 18 integer digits at
# precision 38.
#
# It is a guess, and unavoidably so: ``abstractType: float`` says nothing about
# a DECIMAL(38, 15) column behind it, and every fixed width is wrong for some
# source. A first cut used 12 and lost anything past twelve places, measured on
# Postgres, DuckDB, ClickHouse and Snowflake alike. 20 carries realistic money
# and rate columns exactly. A model that declares ``sqlPrecision``/``sqlScale``
# is taken at its word and needs no guess at all, which is the only exact
# answer available without introspecting the warehouse.
_ALIGNMENT_SCALE = 20
_ALIGNMENT_PRECISION = 38


# These project the raw column rather than a value to be combined, so their
# alignment is the column's own type.
_RAW_COLUMN_AGGREGATIONS = frozenset({"count", "count_distinct", "listagg"})


def _alignment_source(
    measure: ResolvedMeasure, model_measure: Measure, model: SemanticModel
) -> tuple[str | None, DataObjectColumn | None]:
    """The numeric kind a measure's legs carry, and its source column if any.

    One place decides this for **both** shapes a measure can take. Keeping the
    ``columns:`` and ``expression:`` cases in separate branches is what caused
    this function to be wrong three times in a row, each time for expression
    measures and each time in a different clause: they were missed by the
    accumulating widening, then by an attempt to leave the union untyped, then
    by the integer alignment. They project a pre-aggregation value exactly as a
    column measure does, so they belong on the same path.

    Returns ``("int" | "float", column | None)``, or ``(None, None)`` when the
    measure's legs should keep whatever :func:`resolve_null_type_for_field`
    gives them.
    """
    if len(model_measure.columns) > 1:
        # A multi-field aggregate pads per slot; each slot keeps its own type.
        return None, None
    if not model_measure.columns:
        # An expression has no source column, so its kind is the declared
        # resultType.
        kind = model_measure.result_type.value
        return (kind if kind in _NUMERIC_KINDS else None), None
    ref = model_measure.columns[0]
    obj = model.data_objects.get(ref.view) if ref.view else None
    column = obj.columns.get(ref.column) if obj and ref.column else None
    if column is None:
        return None, None
    kind = _argument_kind(measure, 0, column)
    return (kind if kind in _NUMERIC_KINDS else None), column


def resolve_union_alignment_type(
    measure: ResolvedMeasure,
    model: SemanticModel,
    dialect: Dialect | None = None,
) -> str | None:
    """The type every UNION leg agrees on for *measure*'s column.

    Distinct from :func:`resolve_null_type_for_field`, and the distinction is
    the whole point. That one answers "what type does the *result* have", which
    is right for the outer ``CAST(SUM(...) AS ...)`` and wrong here: the legs
    carry **pre-aggregation rows**, so aligning them on the declared output
    type rounds every row before the aggregate sees it. A measure declared
    ``decimal(18, 2)`` over a six-decimal column lost up to 0.005 per row.

    The alignment has to be a single concrete type. A strict engine will not
    union columns whose types disagree - ClickHouse produces
    ``Variant(Decimal, Float64)`` and refuses to ``SUM`` it - and leaving both
    sides untyped instead was measured to break two more: Postgres resolves a
    column whose first occurrences are untyped NULLs as text, and DuckDB
    unifies to the pad's type rather than the column's. So the only question is
    the width.

    **Fractional sources** align on a wide decimal. **Integer sources** align
    on the 64-bit integer instead: an integer has no fractional digits to lose,
    a ``DECIMAL(38, 20)`` leaves only 18 integer digits where a BIGINT needs
    19, and ``abstractType: int`` renders as a 32-bit ``INTEGER`` that a BIGINT
    column overflows on its own.

    ``COUNT`` and ``LISTAGG`` project the raw column, whose own type is already
    the alignment, and text or temporal sources keep theirs for the same
    reason.
    """
    model_measure = model.effective_measures.get(measure.name)
    if not model_measure or dialect is None:
        return resolve_null_type_for_field(measure, 0, model, dialect)
    if (model_measure.aggregation or "").lower() in _RAW_COLUMN_AGGREGATIONS:
        return resolve_null_type_for_field(measure, 0, model, dialect)

    kind, column = _alignment_source(measure, model_measure, model)
    if kind is None:
        return resolve_null_type_for_field(measure, 0, model, dialect)
    return _numeric_alignment(kind, column, dialect)


def _numeric_alignment(kind: str, column: DataObjectColumn | None, dialect: Dialect) -> str:
    """BIGINT for an integer source; for a fractional one, its declared width or
    the wide decimal of :func:`_fallback_alignment`."""
    if kind == "int":
        return dialect.render_obml_type(parse_data_type("bigint"))

    # A model that declares the source column's own width is taken at its word,
    # but only when it declares **both** halves of it. sqlPrecision and sqlScale
    # are independently optional, so defaulting a missing scale to 0 turned
    # sqlPrecision: 18 over a DECIMAL(18, 6) source into DECIMAL(18, 0) and
    # rounded every row before the aggregate - the original defect, reached
    # through a different door. A precision alone says nothing about scale, so
    # it is not enough to narrow on.
    if column is not None and column.sql_precision is not None and column.sql_scale is not None:
        precision, scale = column.sql_precision, column.sql_scale
    else:
        precision, scale = _fallback_alignment(dialect)
    return dialect.render_obml_type(DecimalType(precision=precision, scale=scale))


def _fallback_alignment(dialect: Dialect) -> tuple[int, int]:
    """The guessed width, widened to whatever the engine can express.

    38 leaves 18 integer digits at scale 20, which is enough for an engine that
    unifies the union itself: nothing is cast there, so nothing can overflow,
    and the pad's width does not constrain the column beside it - measured, a
    ``numeric(38, 20)`` pad on Postgres resolves the column to plain
    ``numeric`` and carries a 21-integer-digit value through.

    An engine that cannot unify has its owning leg cast to this type, and there
    the same width is a hazard: measured on ClickHouse, casting a
    21-integer-digit value to ``Decimal(38, 20)`` returns 955136920807833575.50
    rather than raising. Its own maximum is 76, which leaves 56 integer digits
    and puts the overflow out of reach of any source a model does not declare.

    Widened only for those engines, not as a general rule. Postgres reports a
    maximum of 131072 and would take the pad with it, which it will not accept
    in a type declaration at all.
    """
    if dialect.unions_resolve_leg_types:
        return _ALIGNMENT_PRECISION, _ALIGNMENT_SCALE
    return max(_ALIGNMENT_PRECISION, dialect.max_decimal_precision), _ALIGNMENT_SCALE


def resolve_owning_leg_cast_type(
    measure: ResolvedMeasure,
    model: SemanticModel,
    dialect: Dialect | None = None,
) -> str | None:
    """The cast for the leg that *owns* a measure, or ``None`` to leave it be.

    The NULL pads always carry a type; this side usually should not. Where the
    engine resolves a union's legs to a common type, a typed pad beside an
    uncast column settles it already, and casting here can only lose: to the
    declared output type it rounded pre-aggregation rows (#305), and to a fixed
    wide decimal it overflowed values the source held legally, since
    ``DECIMAL(38, 20)`` keeps just 18 integer digits (#311).

    ``unions_resolve_leg_types`` is the measured limit of that. It holds on
    Postgres, which widens the column to plain ``numeric``, and on DuckDB. It
    does not hold on ClickHouse, which builds ``Variant(Decimal, Float64)`` and
    refuses to ``SUM`` it - so #313 left four CFL queries unrunnable there for
    a month, and the compile-only snapshots could not see it because the SQL is
    well formed (#339). That engine gets the cast, and its alignment carries
    the headroom to make it safe; see :func:`_fallback_alignment`.

    The cast is kept everywhere when the alignment is a **conversion** rather
    than a widening. ``LISTAGG`` over an integer column aligns the pads on
    text, and an uncast integer leg meeting a text pad is a union Postgres
    refuses outright. Those measures are exactly the ones
    :func:`resolve_union_alignment_type` answers from the column's own type, so
    the rule is: cast when the alignment is not the numeric widening, or when
    the engine will not settle the union on its own.
    """
    model_measure = model.effective_measures.get(measure.name)
    if (
        model_measure is not None
        and dialect is not None
        and dialect.unions_resolve_leg_types
        and (model_measure.aggregation or "").lower() not in _RAW_COLUMN_AGGREGATIONS
        and _alignment_source(measure, model_measure, model)[0] is not None
    ):
        return None
    if model_measure is not None and dialect is not None and len(model_measure.columns) == 1:
        column = _source_column(model_measure.columns[0], model)
        kind = _argument_kind(measure, 0, column) if column else None
        if kind is not None and dialect.union_null_type(kind) != kind:
            return None  # the NULL takes the column's type, and is not one to cast to
    return resolve_union_alignment_type(measure, model, dialect)


def outer_aggregation(measure: ResolvedMeasure) -> tuple[str, bool]:
    """The SQL aggregate name and ``DISTINCT`` flag to re-apply outside the union.

    ``COUNT_DISTINCT`` is one OBML aggregation but two SQL knobs, and a measure
    can also carry ``DISTINCT`` on the resolved call itself.
    """
    agg = measure.aggregation.upper()
    distinct = False
    if agg == "COUNT_DISTINCT":
        agg = "COUNT"
        distinct = True
    if isinstance(measure.aggregate, FunctionCall) and measure.aggregate.distinct:
        distinct = True
    return agg, distinct


def build_outer_aggregate(
    measure: ResolvedMeasure,
    cte_name: str,
    wg_aliases: Mapping[str, str],
) -> FunctionCall:
    """Rebuild a single-column measure's aggregate over the composite CTE.

    The legs project the aggregate's *input*, so the outer query re-applies the
    aggregation. Everything the aggregate carries besides its argument has to be
    reapplied here too, or it is silently lost: ``DISTINCT``, the LISTAGG
    ``separator`` (which otherwise falls back to ``","``, dropping a declared
    ``delimiter``), and a ``withinGroup`` ordering, which reads the sort key the
    legs carried through the union under the alias *wg_aliases* assigned it (see
    :func:`composite_aliases`).

    Reached through :func:`build_outer_measure_expr`, which routes multi-field
    measures elsewhere — the single ``args`` entry below is the measure's own
    composite column, which only a single-column measure has.
    """
    agg, distinct = outer_aggregation(measure)
    source = measure.aggregate if isinstance(measure.aggregate, FunctionCall) else None
    kinds = source.argument_types if source is not None else []
    value = ColumnRef(name=measure.name, table=cte_name, abstract_type=kinds[0] if kinds else None)
    order_by: list[OrderByItem] = []
    if source is not None and source.order_by:
        # A self-ordering aggregate orders by the very column it aggregates.
        # Point the outer ORDER BY at the measure's own column rather than a
        # separate sort-key column: ClickHouse and Databricks cannot express
        # cross-column ordering and compare the two renderings textually, so a
        # distinct sort-key alias would make them reject an aggregate they
        # support perfectly well on the single-fact path.
        order_by = [
            OrderByItem(
                expr=(
                    value
                    if is_self_ordered(measure)
                    else ColumnRef(name=wg_aliases[measure.name], table=cte_name)
                ),
                desc=source.order_by[0].desc,
            )
        ]
    return FunctionCall(
        name=agg,
        args=[value],
        distinct=distinct,
        order_by=order_by,
        separator=source.separator if source is not None else None,
        fraction=source.fraction if source is not None else None,
    )


def is_self_ordered(measure: ResolvedMeasure) -> bool:
    """Whether an ordered aggregate sorts by the same column it aggregates.

    ``LISTAGG(x) WITHIN GROUP (ORDER BY x)`` needs no separate sort-key column
    in the union: the value column already carries it. Dialects that can only
    express self-ordering (ClickHouse's ``arraySort``, Databricks' ``sort_array``)
    depend on this, since they compare the aggregate's argument and its order
    key by rendered SQL.

    Reads the aggregate rather than ``expression``: a declared default wraps it
    in a ``COALESCE`` that carries no ``ORDER BY``, which reads as unordered.
    """
    source = measure.aggregate
    if not isinstance(source, FunctionCall) or not source.order_by or not source.args:
        return False
    return source.order_by[0].expr == source.args[0]


def within_group_item(measure: ResolvedMeasure) -> OrderByItem | None:
    """The sort key a leg must carry for *measure*, or ``None`` if it need not.

    Read off the resolved expression rather than the model, so the sort column
    arrives already resolved to a column expression.

    A self-ordering aggregate returns ``None``: it sorts by the column it
    already projects as the measure's value, so a separate column would be
    redundant — and on ClickHouse / Databricks actively harmful, since they can
    only express ordering by the aggregated column itself.

    Reads the aggregate for the reason :func:`is_self_ordered` does: behind a
    declared default the sort key is invisible, and no leg carries it while
    :func:`build_outer_aggregate` still asks for its alias.
    """
    expr = measure.aggregate
    if isinstance(expr, FunctionCall) and expr.order_by and not is_self_ordered(measure):
        return expr.order_by[0]
    return None


@dataclass(frozen=True)
class CompositeAliases:
    """Names for the composite CTE's *internal* columns, none of them user-facing.

    ``multi_field`` maps a multi-field measure to one column name per argument
    (the legs project the arguments separately; the outer query concatenates
    them). ``within_group`` maps an ordered aggregate to the column carrying its
    sort key. ``first_flags`` maps a measure deduplicated inside the union
    (``ResolvedQuery.leg_dedup_targets``) to the column flagging the first row
    of each row of its object per group.
    """

    multi_field: dict[str, list[str]]
    within_group: dict[str, str]
    first_flags: dict[str, str]


def composite_aliases(resolved: ResolvedQuery) -> CompositeAliases:
    """Allocate the composite CTE's internal column names, collision-free.

    ``<measure>__f0`` and ``<measure>__wg`` are the natural names, but neither is
    a safe one: both are legal measure / dimension / metric names in their own
    right, and a model that declares one has it share a composite column with the
    planner's internal one — the user's values in one leg, an aggregate argument
    or a sort key in another. The outer query then aggregates the two together,
    so a ``SUM`` returns a number nobody asked for and an ordering reads garbage.

    Each name is therefore allocated against the ones the composite already
    carries — dimensions, coalesce aliases, measure names, and every internal
    name handed out before it — growing a trailing ``_`` until it is free.

    Pure in *resolved*, and allocating in sorted-name order, so every call site
    (leg projection, sibling NULL-padding, outer re-aggregation) derives the same
    names without threading state between them.
    """
    by_name: dict[str, ResolvedMeasure] = {}
    for measure in (*resolved.measures, *resolved.metric_components.values()):
        by_name.setdefault(measure.name, measure)
    taken = {dim.name for dim in resolved.dimensions} | set(resolved.coalesce_aliases)
    taken.update(by_name)

    def allocate(candidate: str) -> str:
        while candidate in taken:
            candidate += "_"
        taken.add(candidate)
        return candidate

    multi_field: dict[str, list[str]] = {}
    within_group: dict[str, str] = {}
    for name in sorted(by_name):
        measure = by_name[name]
        if is_multi_field(measure):
            aggregate = measure.aggregate
            assert isinstance(aggregate, FunctionCall)
            multi_field[name] = [allocate(f"{name}__f{i}") for i in range(len(aggregate.args))]
        if within_group_item(measure) is not None:
            within_group[name] = allocate(f"{name}__wg")
    # After the others, so a plan that has not found its deduplicated measures
    # yet allocates every other name the same.
    first_flags = {name: allocate(f"{name}__first") for name in sorted(resolved.leg_dedup_targets)}
    return CompositeAliases(
        multi_field=multi_field, within_group=within_group, first_flags=first_flags
    )


def unwrap_aggregation(measure: ResolvedMeasure) -> Expr:
    """Extract the inner expression from an aggregated measure.

    For FunctionCall(SUM, [inner]) → returns inner.
    Falls back to the full expression if not a FunctionCall.
    """
    aggregate = measure.aggregate
    if isinstance(aggregate, FunctionCall) and aggregate.args:
        return aggregate.args[0]
    return aggregate


def build_outer_metric_expr(
    planner: CFLPlanner,
    metric: ResolvedMeasure,
    resolved: ResolvedQuery,
    cte_name: str,
    model: SemanticModel,
    dialect: Dialect | None,
) -> Expr:
    """Build the outer query expression for a metric.

    Walks the metric's AST tree and replaces each ColumnRef(measure_name)
    with ``AGG("cte_name"."measure_name")`` using the component measure's
    aggregation. The CTE qualification matters: when the outer SELECT
    also aliases its column ``measure_name`` to ``AGG(...)``, ClickHouse
    resolves a bare ``"measure_name"`` to the sibling alias (the
    aggregate itself) and rejects the resulting nested aggregate as
    ``ILLEGAL_AGGREGATION``. Qualifying with the CTE name forces the
    inner ref to resolve to the raw CTE column.
    """
    return planner._substitute_outer_refs(metric.expression, resolved, cte_name, model, dialect)


def substitute_outer_refs(
    planner: CFLPlanner,
    expr: Expr,
    resolved: ResolvedQuery,
    cte_name: str,
    model: SemanticModel,
    dialect: Dialect | None,
) -> Expr:
    """Substitute a metric's component refs with outer aggregations.

    Every reference in the formula becomes ``AGG("cte"."component")`` over the
    UNION ALL composite, wherever it sits in the expression — inside a function
    call (``... / NULLIF(other, 0)``), a ``CASE``, or a nested derived metric,
    whose own formula is expanded here rather than left as a bare label that
    would bind against a column no leg projects. A measure is read as exactly
    as its own column, without its cast (:func:`exact_components`).
    """

    aliases = composite_aliases(resolved)

    def value_of(comp: ResolvedMeasure) -> Expr:
        return build_outer_measure_expr(comp, cte_name, aliases)

    return expand_metric_expression(
        expr, resolved.metric_components, exact_components(model, dialect, value_of)
    )


def collect_table_refs(expr: Expr, tables: set[str]) -> None:
    """Collect the data object every column reference in *expr* belongs to.

    Delegates to the complete AST walk in :mod:`expr_rewrite` rather than
    enumerating node types here. The hand-rolled version this replaces covered
    only a handful of nodes and silently returned nothing for the rest, so a
    computed column expanding to ``CASE`` or ``CAST`` contributed no tables:
    the leg then projected ``CASE WHEN "Reason"."severity" > 2 ...`` over a
    FROM that never joined ``Reason``. It also skipped an aggregate's
    ``order_by``, which a ``withinGroup`` sort key lives in.

    A column of a nested data object is a ``NestedField`` rather than a
    ``ColumnRef``, and counts here for the same reason: a walk blind to it
    reports no objects at all and the leg drops the predicate instead of
    refusing to build it.
    """
    collect_referenced_tables(expr, tables)


def collect_correlated_tables(expr: Expr, tables: set[str]) -> None:
    """Collect the *outer* tables an ``EXISTS`` body correlates to.

    The AST walk stops at an ``Exists`` — its body is a whole ``Select``, not
    an expression to rewrite — so the correlation predicate is invisible to
    :func:`collect_table_refs`. A CFL leg still has to join what that
    predicate names: the body is emitted inside the leg's ``WHERE``, and a leg
    that never joined the outer table binds nothing at all.

    Only the outer side counts. Everything the body's own ``FROM``/``JOIN``
    introduces is bound within the subquery, so those aliases are subtracted
    rather than dragged into the leg.
    """

    def visit(node: Expr) -> Expr | None:
        if not isinstance(node, Exists):
            return None
        select = node.subquery
        bound = {select.from_.alias} if select.from_ and select.from_.alias else set()
        bound.update(join.alias for join in select.joins if join.alias)
        refs: list[ColumnRef] = []
        if select.where is not None:
            collect_column_refs(select.where, refs)
        tables.update(ref.table for ref in refs if ref.table and ref.table not in bound)
        return None

    map_nodes(expr, visit)


def remap_cfl_order_by(expr: Expr, resolved: ResolvedQuery, model: SemanticModel) -> Expr:
    """Remap ORDER BY expressions to use CTE aliases for the outer query.

    In CFL, the outer query selects from the composite CTE — original
    table-qualified refs are out of scope.  Remap dimension and measure
    expressions to their CTE alias names. Matches by structural equality
    with each dimension's column expression so computed columns (where
    the source AST is an inlined expression, not a bare ColumnRef) also
    remap correctly.
    """
    for dim in resolved.dimensions:
        if expr == make_column_expr(model, dim.object_name, dim.column_name):
            return ColumnRef(name=dim.name)
    # Measure: match by identity (same expression object)
    for meas in resolved.measures:
        if expr is meas.expression:
            return ColumnRef(name=meas.name)
    # Numeric position — pass through
    return expr


def build_outer_multi_field_aggregate(
    measure: ResolvedMeasure,
    field_aliases: Sequence[str],
    cte_name: str,
) -> Expr:
    """Rebuild an aggregate of several columns over the composite CTE.

    The legs project each argument as a column of its own (*field_aliases*, in
    argument order, from :func:`composite_aliases`), so the aggregate is
    re-applied to those columns, and the dialect renders it as it renders the
    single-fact one: how a tuple is counted, or ``CORR`` read, is decided there
    and nowhere else. Each column is qualified with *cte_name* so it resolves to
    the CTE's rather than any sibling SELECT alias.

    Rows the sibling legs contribute carry NULL in every argument, and an
    aggregate of several columns leaves out a row where one is NULL. What is left
    is exactly the row set the single-fact plan aggregates.

    Valid only where one leg owns every argument of a two-column statistic;
    :class:`~orionbelt.compiler.cfl.UnsupportedAggregationForCFLError` refuses
    the rest before they get here, since no row would carry a complete pair.
    """
    assert isinstance(measure.aggregate, FunctionCall)
    agg, distinct = outer_aggregation(measure)
    kinds = measure.aggregate.argument_types
    types = kinds or [None] * len(field_aliases)
    return FunctionCall(
        name=agg,
        args=[
            ColumnRef(name=alias, table=cte_name, abstract_type=kind)
            for alias, kind in zip(field_aliases, types, strict=True)
        ],
        distinct=distinct,
        argument_types=kinds,
    )


def multi_field_arguments(
    measure: ResolvedMeasure, dialect: Dialect | None
) -> list[tuple[Expr, bool]]:
    """What the legs project for the arguments of an aggregate of several columns,
    and whether it is converted to text: a field of a counted tuple as the dialect
    compares it, which any union takes too, and any other argument as it is."""
    call = measure.aggregate
    assert isinstance(call, FunctionCall)
    if dialect is None or call.name != "COUNT" or not call.argument_types:
        return [(argument, False) for argument in call.args]
    fields = [
        dialect.tuple_field(argument, kind)
        for argument, kind in zip(call.args, call.argument_types, strict=True)
    ]
    return [(field, field is not own) for field, own in zip(fields, call.args, strict=True)]


def build_outer_measure_expr(
    measure: ResolvedMeasure,
    cte_name: str,
    aliases: CompositeAliases,
) -> Expr:
    """Re-aggregate *measure* over the composite CTE, however its legs projected it.

    Which composite columns a measure occupies depends on its shape: a
    multi-field aggregate is spread over one column per argument and has to be
    rebuilt over them, while everything else re-aggregates its single
    column. Only :func:`composite_aliases` knows the column names, so the choice
    belongs here rather than at each call site.

    The direct-measure projection and the metric substitution both come through
    here. The metric path used to call :func:`build_outer_aggregate`
    unconditionally, which reads ``"composite_01"."<measure>"`` — a column no leg
    projects for a multi-field measure, so a metric as ordinary as
    ``{[Return Pairs]}`` over a two-column ``count_distinct`` compiled to SQL the
    database rejected outright.
    """
    if is_multi_field(measure):
        rebuilt: Expr = build_outer_multi_field_aggregate(
            measure, aliases.multi_field[measure.name], cte_name
        )
    else:
        rebuilt = build_outer_aggregate(measure, cte_name, aliases.within_group)
        flag = aliases.first_flags.get(measure.name)
        if flag is not None:
            # A row of a replicated object counts once per group: its leg
            # flagged the first of its rows, and every other one reads NULL,
            # which the aggregate skips. The whole input, so a ``COUNT(1)``
            # counts object rows rather than union rows.
            first = BinaryOp(ColumnRef(name=flag, table=cte_name), "=", Literal.number(1))
            rebuilt = replace(
                rebuilt, args=[CaseExpr(when_clauses=[(first, arg)]) for arg in rebuilt.args]
            )
    # The legs carried the aggregate's input; the default belongs on the value
    # this rebuild produces, which is what the query finally reports.
    return measure.with_default(rebuilt)


def _single_leg_root(
    objects: set[str],
    resolved: ResolvedQuery,
    model: SemanticModel,
) -> str | None:
    """The object one leg can be rooted at to cover *objects*, if there is one.

    A measure reading several objects is not automatically cross-fact: when the
    objects are joined — ``{[Sales].[Qty]} * {[Products].[Price]}`` over a
    many-to-one — one leg rooted at the common ancestor reaches them all and
    projects the expression exactly as the star planner would. Only when no
    single root reaches every object are they genuinely independent facts, which
    is the case the caller hands to ``cross_fact``.
    """
    if len(objects) <= 1:
        return next(iter(objects), None)
    graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
    root = graph.find_common_root(objects)
    if not root:
        return None
    # Measured without crossing a containment edge: a leg is a star built out
    # of tables, so an object only an unnest reaches is not one this leg can
    # project - and assigning the expression here anyway put a column in the
    # SELECT whose table the leg never joined.
    if objects <= (graph.descendants_without_unnest(root) | {root}):
        return root
    if objects <= (graph.descendants(root) | {root}):
        # Connected, but only *through* an unnest. Not the cross-fact case the
        # caller handles next - those objects are genuinely independent and each
        # gets a leg of its own, which for these would pair rows that have no
        # key in common. Refused, because the union cannot express a product
        # taken across a containment edge and the alternative was a column no
        # leg projected.
        behind = sorted(objects - (graph.descendants_without_unnest(root) | {root}))
        listed = ", ".join(f"'{name}'" for name in behind)
        raise ResolutionError(
            [
                SemanticError(
                    code="UNREACHABLE_REQUIRED_OBJECT",
                    message=(
                        f"This expression reads {listed}, which '{root}' reaches only by "
                        f"unnesting an array column, and the query is planned as a union of "
                        f"independent facts. A union leg is built out of tables and has no "
                        f"unnest to reach it with."
                    ),
                    path="select.measures",
                    hint=(
                        "Query the measure without the other facts, so it is planned as a "
                        "single star, or read the nested object through a flattening view "
                        "by declaring 'code' alongside 'nestedIn'."
                    ),
                )
            ]
        )
    return None


def fact_reach(graph: JoinGraph, fact: str, resolved: ResolvedQuery) -> set[str]:
    """What a union leg on *fact* reaches at its grain (``JoinGraph.leg_reach``),
    by the plan the leg takes: not a named path that plan drops."""
    plan, _ = graph.planned_from({fact}, resolved.via_constraints)
    return plan.leg_reach(fact)


def _dimension_carrying_leg(
    sources: set[str], resolved: ResolvedQuery, model: SemanticModel
) -> str | None:
    """Where a leg covering *sources* has to be rooted to carry the query grain.

    A leg's FROM is not its key but the common root of that key and whatever
    dimensions the key reaches, so a leg keyed at an object that reaches none of
    them projects nothing at all and degenerates to ``SELECT *``. A measure on
    the *one* side of a join is exactly that case: ``Products`` reaches no
    dimension, and the leg carrying it has to be rooted at the ``Sales`` that
    reaches both. Returns ``None`` when no root reaches a dimension - the leg
    would carry nothing and must not be created.

    The leg on the object *sources* are read from (their common root, as for
    a measure's own leg: the shipments, for their amount times a customer's
    rate) stays on its rows where it reaches the dimensions there
    (``fact_reach``), or where the common root of everything is one of its
    one-to-one extensions, as a measure's own leg does: rooted at the
    returns, the leg carrying the shipments' groups lost a shipment without
    a return.
    """
    graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
    dim_objects = {dim.object_name for dim in resolved.dimensions}
    root = graph.find_common_root(sources | dim_objects) if dim_objects else None
    owner = next(iter(sources)) if len(sources) == 1 else graph.find_common_root(sources)
    if dim_objects and owner and sources <= graph.descendants_without_unnest(owner) | {owner}:
        own = fact_reach(graph, owner, resolved)
        if dim_objects <= own or (root and root in own - graph.descendants(owner)):
            return owner if dim_objects & own else None
    if not root:
        return None
    reachable = graph.descendants_without_unnest(root) | {root}
    return root if dim_objects & reachable else None


def _leg_measure(model: SemanticModel, measure: ResolvedMeasure) -> str:
    """The measure whose leg *measure* belongs to: a reaggregate metric's
    is the measure at the bottom of its stages."""
    if measure.reaggregate_measure:
        base = model.reaggregated_measure(measure.reaggregate_measure)
        if base is not None:
            return base[0]
    return measure.name


def _measure_objects(
    planner: CFLPlanner,
    resolved: ResolvedQuery,
    model: SemanticModel,
    measure: ResolvedMeasure,
) -> set[str]:
    """The data objects a measure reads, declared or referenced.

    A reaggregate metric reads its measure's objects: its placeholder reads no
    column, and its leg is the one that carries the groups that measure's fact
    has. A model measure reads what its value is computed from, whether
    declared by ``columns:`` or by ``expression:``: its own ``filters:`` gate
    its rows and are joined by its leg, not what decides the leg. Read from
    the resolved expression, which holds them, the same shipments' sum
    without a return went to the returns' leg when written as an expression.
    A value that reads no column (``expression: "1"``, a count of the rows
    its filter keeps) is of the objects that filter reads
    (``measure_row_objects``).
    """
    if measure.reaggregate_measure:
        base = model.reaggregated_measure(measure.reaggregate_measure)
        return measure_row_objects(base[1]) if base else set()
    model_measure = model.effective_measures.get(measure.name)
    if model_measure and (rows := measure_row_objects(model_measure)):
        return rows
    objects: set[str] = set()
    planner._collect_table_refs(measure.expression, objects)
    return objects


def _carried_objects(
    planner: CFLPlanner,
    resolved: ResolvedQuery,
    model: SemanticModel,
    measure: ResolvedMeasure,
) -> set[str]:
    """The objects whose leg carries a filterContext measure's groups: an
    anchored measure's anchor, whose rows its groups are, as in its own query
    (the facts it conforms are per-key totals there); else what it reads."""
    anchor = resolved.anchored_measures.get(_leg_measure(model, measure))
    return {anchor} if anchor else _measure_objects(planner, resolved, model, measure)


def filter_context_measures_of_leg(
    planner: CFLPlanner,
    resolved: ResolvedQuery,
    model: SemanticModel,
    leg: str,
) -> list[ResolvedMeasure]:
    """The filterContext measures a leg without measures of its own stands for.

    :func:`group_measures_by_object` keeps such a leg where a filterContext
    measure's leg would have been, to carry its fact's dimensions, the measure
    computed in a scan of its own: these are the measures it keeps it for.
    """
    found: list[ResolvedMeasure] = []
    for measure in resolved.measures:
        for m in [measure, *metric_leaf_components(measure, resolved.metric_components)]:
            if m.filter_context is None or any(f.name == m.name for f in found):
                continue
            objects = _carried_objects(planner, resolved, model, m)
            if _dimension_carrying_leg(objects, resolved, model) == leg:
                found.append(m)
    return found


def group_measures_by_object(
    planner: CFLPlanner,
    resolved: ResolvedQuery,
    model: SemanticModel,
) -> tuple[dict[str, list[ResolvedMeasure]], list[ResolvedMeasure]]:
    """Group measures by their primary source object.

    Returns ``(groups, cross_fact)`` where *cross_fact* contains
    multi-field measures whose fields span multiple objects.
    For metrics, expand their component measures into the grouping
    instead of the metric itself.  Cross-fact measures ensure every
    involved object has a leg, but are not assigned to any single
    group — their individual fields are distributed per-leg by
    ``_plan_union_all``.
    """
    groups: dict[str, list[ResolvedMeasure]] = {}
    cross_fact: list[ResolvedMeasure] = []
    seen: set[str] = set()

    for measure in resolved.measures:
        if measure.filter_context is not None:
            # A filterContext measure never belonged in the union: it reads one
            # fact under its own filters, which is a scan of its own, and
            # ``filter_wrap`` plans it as one. Projected here it got a leg whose
            # rows the query's filters had already been applied to - the
            # opposite of what the field asks for - and its value went into the
            # composite, where the wrapper could not recompute it.
            #
            # A leg still stands where this measure's own leg would have, with
            # no measure of its own: the union is what makes a dimension only
            # that branch reaches available at all, NULL-padded in the others,
            # and dropping it left the query unable to group by one.
            leg = _dimension_carrying_leg(
                _carried_objects(planner, resolved, model, measure), resolved, model
            )
            if leg is not None:
                groups.setdefault(leg, [])
            continue
        if measure.component_measures:
            # Metric: add each component measure to its source object, following
            # nested derived metrics — those are expanded into the same formula,
            # so it is their leaves that need a leg.
            for comp in metric_leaf_components(measure, resolved.metric_components):
                if comp.name in seen:
                    continue
                seen.add(comp.name)
                if comp.filter_context is not None:
                    leg = _dimension_carrying_leg(
                        _carried_objects(planner, resolved, model, comp), resolved, model
                    )
                    if leg is not None:
                        groups.setdefault(leg, [])
                    continue
                # A measure declared as an expression rather than ``columns:``
                # reads the objects in its aggregate's own table references.
                # Falling back to the base object put the component in the
                # wrong leg, which then projected a column its FROM has not
                # joined.
                comp_objects = _measure_objects(planner, resolved, model, comp)
                # An anchored component belongs to its anchor's leg, exactly
                # as a directly selected anchored measure does. A metric reaches
                # the planner only through its components, so routing the direct
                # branch alone left this one classified cross-fact and projected
                # by no leg.
                comp_anchor = resolved.anchored_measures.get(_leg_measure(model, comp))
                if comp_anchor:
                    groups.setdefault(comp_anchor, []).append(comp)
                    continue
                root = _single_leg_root(comp_objects, resolved, model)
                if root is None:
                    # Reads facts no single leg reaches — same treatment as a
                    # cross-fact direct measure: give every object a leg and let
                    # ``_plan_union_all`` distribute the fields.
                    cross_fact.append(comp)
                    for obj in comp_objects:
                        groups.setdefault(obj, [])
                    continue
                groups.setdefault(root or resolved.base_object, []).append(comp)
        else:
            if measure.name in seen:
                continue
            seen.add(measure.name)
            # A reaggregate metric belongs to its measure's leg.
            source = _leg_measure(model, measure)
            if source not in model.effective_measures:
                groups.setdefault(resolved.base_object, []).append(measure)
                continue

            field_objects = _measure_objects(planner, resolved, model, measure)
            # An anchored measure belongs to its anchor's leg. Its other facts
            # are conformed into subqueries joined inside that leg, so they are
            # not legs of their own and the measure is not cross-fact: one leg
            # projects the whole expression.
            anchor = resolved.anchored_measures.get(source)
            if anchor:
                groups.setdefault(anchor, []).append(measure)
                continue
            root = _single_leg_root(field_objects, resolved, model) if field_objects else None
            if field_objects and root is None:
                # Cross-fact multi-field measure: ensure each
                # involved object has a leg, but don't assign
                # the measure to any single group.
                cross_fact.append(measure)
                for obj in field_objects:
                    groups.setdefault(obj, [])
            else:
                groups.setdefault(root or resolved.base_object, []).append(measure)

    return groups, cross_fact
