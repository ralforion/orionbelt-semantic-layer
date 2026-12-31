# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Phase 1: Resolve semantic references to physical expressions."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import TYPE_CHECKING, NamedTuple

from orionbelt.ast.nodes import (
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InTimeZone,
    Literal,
    NestedField,
    OrderByItem,
    Select,
    UnaryOp,
    UtcPeriod,
    WallClock,
)
from orionbelt.compiler import (
    filter_resolution,
    metric_resolution,
    raw_resolution,
)
from orionbelt.compiler.expr_parser import (
    as_a_date,
    parse_expression,
    tokenize_measure_expression,
)
from orionbelt.compiler.expr_rewrite import collect_referenced_tables, map_nodes
from orionbelt.compiler.filters import (
    build_measure_filter_condition,
    collect_measure_filter_objects,
    measure_row_objects,
    static_filter_unreachable_error,
)
from orionbelt.compiler.graph import (
    JoinGraph,
    JoinStep,
    Named,
    Roles,
    Waypoint,
    joined_beneath,
    path_overrides,
    path_waypoints,
    query_route,
)
from orionbelt.compiler.null_rejection import can_hold_without
from orionbelt.compiler.type_resolver import (
    SOLE_REFERENCE,
    combined_average,
    combined_average_counts,
    combined_variance,
    combined_variance_columns,
    partial_square,
    passthrough_source_column,
    resolve_measure_data_type,
)
from orionbelt.models.errors import SemanticError
from orionbelt.models.expressions import (
    find_measure_refs,
    find_qualified_refs,
    substitute_placeholders,
)
from orionbelt.models.query import (
    CoalesceDimension,
    DimensionRef,
    Grouping,
    NullsPosition,
    QueryFilter,
    QueryFilterGroup,
    QueryFilterItem,
    QueryObject,
    UsePathName,
)
from orionbelt.models.semantic import (
    CASTABLE_TEMPORAL_TYPES,
    DATE_BEARING_TYPES,
    NUMBER_TYPES,
    SUB_DAY_GRAINS,
    AggregationType,
    CumulativeAggType,
    DataObject,
    DataObjectColumn,
    DataType,
    Dimension,
    FilterContext,
    GrainMode,
    GrainOverride,
    GrainToDate,
    Measure,
    MeasureFilterItem,
    Metric,
    MetricType,
    ModelFilter,
    ModelSettings,
    PeriodOverPeriodComparison,
    ReaggregateAggType,
    RepeatedDSTHour,
    SemanticModel,
    TimeGrain,
    WindowFunctionKind,
    WindowSpan,
    changes_offset_within,
    grain_derives,
    held_grain_cost,
    query_zone,
    result_type_holds_grain,
)
from orionbelt.models.suggestions import (
    artefact_kind,
    dimension_names,
    measure_names,
    suggest_names,
)
from orionbelt.models.types import (
    DecimalType,
    SimpleType,
    decimal_width,
    names_a_number,
    parse_data_type,
)
from orionbelt.models.warnings import WarningCode, warning

if TYPE_CHECKING:
    from orionbelt.compiler.span_window import SpanRows
    from orionbelt.dialect.base import Dialect


#: The aggregates that take the value at the least / greatest ordering key.
_ORDERED_VALUE_CALLS = frozenset({"FIRST", "LAST"})


def _with_percentile(measure: Measure, func: FunctionCall) -> FunctionCall:
    """*func* carrying a percentile measure's fraction."""
    if measure.percentile is None:
        return func
    return replace(func, fraction=Decimal(str(measure.percentile)))


def parse_column_expression(
    column: DataObjectColumn,
    obj: DataObject,
    model: SemanticModel,
) -> Expr:
    """Parse a computed column's ``expression`` into an AST.

    ``{name}`` placeholders are substituted with ``{[obj.name].[name]}`` so the
    measure-expression tokenizer resolves them to physical, table-qualified
    column refs.

    Raises whatever the tokenizer or parser raises. Shared with
    ``parser.validator``, which asks the same question at model load: a check
    that parsed the body its own way could answer differently from the compiler
    that has to build it, and then the load-time answer would mean nothing.
    """
    return parse_expression(
        tokenize_measure_expression(qualified_column_expression(column, obj), model)
    )


def qualified_column_expression(column: DataObjectColumn, obj: DataObject) -> str:
    """A computed column's body with each ``{name}`` as ``{[obj.name].[name]}``."""

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1).strip()
        if name in obj.columns:
            return f"{{[{obj.name}].[{name}]}}"
        return match.group(0)

    return substitute_placeholders(column.expression or "", _sub)


def _build_computed_column_expr(
    column: DataObjectColumn,
    obj: DataObject,
    model: SemanticModel,
    *,
    in_query_timezone: bool = True,
) -> Expr:
    """The AST a computed column stands for, in the query's time zone.

    A body that does not parse is an error rather than a fallback. There used
    to be one - a reference to the column's own ``code``, which a computed
    column does not have, so it emitted the *display name* as though it were a
    physical column. The model loaded, the query compiled, ``sql_valid`` came
    back true, and the database rejected a statement naming an object that only
    exists in the model (#359). A metric whose formula does not parse has always
    been refused with ``INVALID_METRIC_EXPRESSION``; this is the same answer for
    the other declaration form.
    """
    try:
        parsed = parse_column_expression(column, obj, model)
    except Exception as exc:
        raise ResolutionError(
            [
                SemanticError(
                    code="INVALID_COLUMN_EXPRESSION",
                    message=(
                        f"Computed column '{column.name}' in data object "
                        f"'{obj.name}' has invalid expression: {exc}"
                    ),
                    path=f"dataObjects.{obj.name}.columns.{column.name}.expression",
                )
            ]
        ) from exc
    parsed = _as_declared_date(parsed, column)
    # A join key opts out of the timezone conversion for the same reason a plain
    # one does, and it has to be threaded this far: a computed key converted
    # while the plain key it is compared against is not would be an asymmetric
    # comparison, and that changes which rows join rather than merely costing an
    # index.
    if not in_query_timezone:
        return parsed
    return apply_query_timezone(parsed, model)


def _as_declared_date(parsed: Expr, column: DataObjectColumn) -> Expr:
    """A computed column's body, typed as a date when the column declares one.

    ``date_trunc`` and ``date_add`` return whatever the engine makes of them:
    over a DATE, a timestamp on DuckDB, a timestamptz on PostgreSQL (in the
    session's zone), a DATETIME from BigQuery's ``date_add`` and a TIMESTAMP
    from Databricks' ``date_trunc``, where the other engines keep the date. So
    ``abstractType: date`` described the column on four engines and not on the
    other four. The same cast a grained dimension gets keeps the declaration
    (see :func:`make_dimension_expr`); a body that is already a date needs
    none (:func:`~orionbelt.compiler.expr_parser.as_a_date`). A measure or a
    computed column naming this one in its expression inlines the body and
    gets the same cast, so ``max`` reads the day either way.

    Only a date. A cast to a declared ``timestamp`` would fix a precision the
    body has its own: ClickHouse's ``DateTime64(3)`` merged ``.123456`` and
    ``.123789`` into one group, and MySQL's ``DATETIME`` keeps no fraction at
    all. A date has none to lose, and the target is wide enough on every
    engine for every date it holds.
    """
    return as_a_date(parsed) if column.abstract_type == DataType.DATE else parsed


def _reads_a_number(measure: Measure, model: SemanticModel) -> bool:
    """Whether this measure's value is read as a number.

    ``None`` means the measure passes its value through and emits no cast, so
    a boolean has nothing to arrive at.
    """
    declared = resolve_measure_data_type(measure, model.settings, model)
    if declared is None:
        return False
    return isinstance(declared, DecimalType) or declared.name in ("integer", "bigint", "double")


def _column_type(expr: Expr) -> str | None:
    """The abstract type of *expr* where it is a column by itself."""
    return expr.abstract_type if isinstance(expr, ColumnRef | NestedField) else None


def _flag_as_number(expr: Expr) -> Expr:
    """Read *expr* as a number when it is itself a boolean column.

    Only for a measure whose output is a number. An engine that carries a type
    through an aggregate then hands a boolean to whatever the measure declares:
    ``MAX(flag)`` declared decimal reached ClickHouse's decimal conversion as
    'true' and raised, where ``SUM`` of the same column had always been a
    number and worked.

    **The value being aggregated, not every boolean inside it.** Rewriting each
    reference reached the ones a measure uses as a *predicate*, and a predicate
    is not read as a number: ``CASE WHEN {Flag} THEN {Amt} ELSE 0 END`` became
    ``CASE WHEN CAST(flag AS INTEGER)``, which PostgreSQL refuses outright
    ("argument of CASE/WHEN must be type boolean") and BigQuery with it. The
    same reference reached through a computed column's body, so a measure could
    break without naming a boolean at all.

    Keyed on the type the reference carries, which both spellings of a measure
    populate -- ``make_column_expr`` for ``columns:`` and the tokenizer for
    ``expression:`` -- so one rule serves either. Anything larger than a bare
    reference is left alone: its own shape decides what its parts mean, and
    this cannot read that.

    **A computed boolean column is the known gap, and it is older than this.**
    ``{expression: "{Amt} > 0", abstractType: boolean}`` inlines to the
    comparison itself, which carries no declared type, so a measure summing it
    emits ``SUM("ev"."amt" > 0)`` -- rejected by PostgreSQL, whose ``sum`` has
    no boolean overload, and by BigQuery. That is what ``main`` emits for the
    same model today, in both measure spellings: this rule leaves it exactly
    where it found it while fixing the bare-column case beside it. Closing it
    means carrying a declared type onto an inlined body, which is the same
    threading ``cast_to_obml_type`` wants and a piece of work in its own right.
    """
    # ColumnRef and NestedField are the two nodes that carry a declared type;
    # a field of an unnested element is as much a source as a column is.
    # Equality, not identity: the node carries the value as a plain string
    # where the model carries the enum, and ``is`` quietly matched neither.
    if isinstance(expr, ColumnRef | NestedField) and expr.abstract_type == DataType.BOOLEAN:
        return Cast(expr=expr, type_name="int")
    return expr


def make_dimension_expr(
    model: SemanticModel,
    dim: ResolvedDimension,
    dialect: Dialect | None = None,
    column: Expr | None = None,
) -> Expr:
    """The expression a dimension is projected and grouped by.

    :func:`make_column_expr`, plus the time grain when the dimension declares
    one, plus the cast that keeps the model's word: a dimension declaring
    ``resultType: date`` kept that type until a ``timeGrain`` was added, and
    then it became whatever the engine's truncation returns. That is not the
    same thing on every engine - ``DATE`` on ClickHouse, ``TIMESTAMP`` on
    DuckDB, ``timestamptz`` on PostgreSQL, whose ``date_trunc`` resolves to the
    timestamptz overload and hands back a value that carries the session's zone,
    so which month a row belongs to depended on who ran the query (#369).

    Only a *temporal* declaration is cast, which is the case that was measured
    and the one the grain can change. A dimension declaring ``resultType:
    string`` over a grain is asking for a label - MySQL's month grain is a
    ``DATE_FORMAT``, a string by construction - and casting that to ``CHAR``
    would add a cast that says nothing. ``timestamp_tz`` and ``time_tz`` are
    left alone too: OBML has no cast target for either, and inventing one would
    be a guess rather than the declaration.

    Every planner and wrapper renders a dimension through here, so the SELECT
    and the GROUP BY cannot drift apart, which is what eight copies of these
    three lines were free to do.

    *column* stands in for the dimension's column, to project another value
    (a filter's bound, say) the way the dimension projects its own.
    """
    col = (
        column if column is not None else make_column_expr(model, dim.object_name, dim.column_name)
    )
    if dialect is None:
        return col
    declared = model.dimensions.get(dim.dimension)
    if told_apart(model, dim):
        return utc_period(col, query_timezone(model) or "UTC", dim.grain)
    if not dim.grain:
        return _the_time_itself(model, declared, col, dialect)
    wall_clock = declared is not None and period_is_wall_clock(model, declared)
    if wall_clock:
        col = WallClock(expr=col, zone=query_timezone(model))
    col = dialect.render_time_grain(col, dim.grain)
    if declared is None or declared.result_type not in CASTABLE_TEMPORAL_TYPES:
        return col
    return dialect.cast_to_obml_type(col, parse_data_type(declared.result_type.value))


def _the_time_itself(
    model: SemanticModel, declared: Dimension | None, col: Expr, dialect: Dialect
) -> Expr:
    """*col*, a time without a grain, as a dimension *declared* so projects it.

    Grouped by its clock time, where the engine shows it with its offset too:
    the hour the clocks go back over shows each of its times once, as it shows
    itself once.
    """
    zone = query_timezone(model)
    if (
        declared is not None
        and period_is_wall_clock(model, declared)
        and dialect.shows_period_offset(None, zone)
    ):
        return WallClock(expr=col, zone=zone)
    return col


def column_as_dimension(model: SemanticModel, object_name: str, column_label: str) -> Dimension:
    """The column as a dimension without a grain, of the column's own type: what a
    raw field (``select.fields``) of it is projected and shown as."""
    column = model.data_objects[object_name].columns[column_label]
    return Dimension(
        name=f"{object_name}.{column_label}",
        view=object_name,
        column=column_label,
        result_type=column.abstract_type,
    )


def raw_field_keeps_times_apart(model: SemanticModel, object_name: str, column_label: str) -> bool:
    """Whether a raw field (``select.fields``) of the column tells apart the two
    times the clocks show twice (``repeatedDSTHour: separate``), as a dimension
    over it does (:func:`keeps_times_apart`)."""
    return keeps_times_apart(model, column_as_dimension(model, object_name, column_label), None)


def make_raw_field_expr(
    model: SemanticModel, object_name: str, column_label: str, dialect: Dialect | None = None
) -> Expr:
    """The column a raw field (``select.fields``) projects.

    A time is projected as a dimension without a grain over its column is
    (:func:`make_dimension_expr`), so ``repeatedDSTHour`` decides the hour the
    clocks go back over for its rows as for its groups: with ``separate`` each
    row shows its own moment, with ``merge`` the two 02:30s one moment. A raw
    field read only its clock time, which ClickHouse showed with its offset, so
    there each row kept its moment and elsewhere both had one, whatever the
    setting.
    """
    col = make_column_expr(model, object_name, column_label)
    if dialect is None:
        return col
    if raw_field_keeps_times_apart(model, object_name, column_label):
        return utc_period(col, query_timezone(model) or "UTC", None)
    return _the_time_itself(
        model, column_as_dimension(model, object_name, column_label), col, dialect
    )


def dimension_value_type(model: SemanticModel, dim: ResolvedDimension) -> str | None:
    """The type of the value *dim* is projected as (:func:`make_dimension_expr`),
    for a NULL that stands in for it in another leg of a union.

    Where its column is a clock time (:func:`_is_a_clock_time`) and the
    dimension casts it to no type of its own, the time itself, or a period, the
    clock time it starts at, is a ``timestamp``. BigQuery takes no union of a
    ``TIMESTAMP`` NULL with a ``DATETIME`` period, PostgreSQL none of a
    ``VARCHAR`` NULL with a ``timestamp``, and Databricks reads a
    ``TIMESTAMP_NTZ`` beside a ``TIMESTAMP`` NULL as a moment in its session's
    zone.

    Otherwise the type its form tells (:func:`join_key_type`): the type it is
    cast to, or its column's, a date column's period being a date. Not the type
    the dimension declares, which a ``resultType`` left out makes ``string``: a
    ``VARCHAR`` NULL beside a date column's ``DATE`` is refused by PostgreSQL,
    Oracle and BigQuery, and is a ``Variant`` on ClickHouse, which it does not
    group by; so is a ``DATE`` NULL beside dates written as text. Where the form
    tells none, a computed column's expression, the type the column declares it
    returns: ``{Code} + 1`` is a number, whatever its dimension says, and a
    ``VARCHAR`` NULL is refused beside it. A decimal is ``decimal(p, s)`` of the
    width its column declares (:func:`_declared_decimal`); of no declared width,
    the type the dimension declares, since a NULL of a guessed width changes
    the values beside it. Of a period of an expression, the type the dimension
    declares: a computed column whose result is no clock
    time, ``TIMESTAMP_SECONDS({Epoch})`` or
    ``TIMESTAMP(date_trunc('day', {At}), 'Europe/Berlin')`` declared
    ``timestamp_tz``, keeps the type it declares.
    """
    declared = model.dimensions.get(dim.dimension)
    if declared is None:
        return None
    if told_apart(model, dim):
        return DataType.TIMESTAMP.value  # the UTC time (:class:`UtcPeriod`)
    if (
        (dim.grain is None or declared.result_type not in CASTABLE_TEMPORAL_TYPES)
        and declared.view in model.data_objects
        and declared.column in model.data_objects[declared.view].columns
        and _is_a_clock_time(make_column_expr(model, declared.view, declared.column))
    ):
        return DataType.TIMESTAMP.value
    known = join_key_type(model, dim)
    obj = model.data_objects.get(declared.view)
    column = obj.columns.get(declared.column) if obj is not None else None
    if known is None and dim.grain is None and column is not None:
        known = column.abstract_type.value
    if known == DataType.DECIMAL.value:
        # A decimal's type is its width too. Beside a NULL of another width
        # Databricks cut a DECIMAL(38, 18) key's scale to fit 38 digits, and
        # two keys became one group. The width is known only where the column
        # declares both sqlPrecision and sqlScale.
        return _declared_decimal(column) or declared.result_type.value
    return known or declared.result_type.value


def _declared_decimal(column: DataObjectColumn | None) -> str | None:
    """``decimal(p, s)`` of the width *column* declares, ``None`` unless it
    declares both ``sqlPrecision`` and ``sqlScale``: :func:`decimal_width`'s,
    which holds a negative scale (``NUMERIC(2, -3)``) and a scale beyond the
    precision (``NUMERIC(3, 5)``) in a width every engine takes."""
    if column is None or column.sql_precision is None or column.sql_scale is None:
        return None
    precision, scale = decimal_width(column.sql_precision, column.sql_scale)
    return f"decimal({precision}, {scale})"


def union_integer_type(
    model: SemanticModel, dim: ResolvedDimension, dialect: Dialect | None
) -> str | None:
    """The type both sides of a ``UNION ALL`` cast *dim* to, where it is an
    integer (:func:`dimension_value_type`) and *dialect* needs one
    (:meth:`~orionbelt.dialect.base.Dialect.union_integer_type`): its value in
    the leg that projects it, and the NULL standing in for it in another."""
    declared = model.dimensions.get(dim.dimension)
    if dialect is None or declared is None:
        return None
    if dimension_value_type(model, dim) != DataType.INT.value:
        return None
    obj = model.data_objects.get(declared.view)
    column = obj.columns.get(declared.column) if obj is not None else None
    return dialect.union_integer_type(_integer_digits(column))


def column_union_integer_type(
    column: DataObjectColumn | None, dialect: Dialect | None
) -> str | None:
    """:func:`union_integer_type` of a column a leg projects as it is (raw rows)."""
    if dialect is None or column is None or column.abstract_type is not DataType.INT:
        return None
    return dialect.union_integer_type(_integer_digits(column))


def _integer_digits(column: DataObjectColumn | None) -> int | None:
    """The integer digits of the width *column* declares, ``None`` without a
    ``sqlPrecision``: of :func:`decimal_width`'s width, so ``NUMBER(2, -3)``,
    which holds 12000, has five."""
    if column is None or column.sql_precision is None:
        return None
    precision, scale = decimal_width(column.sql_precision, column.sql_scale or 0)
    return max(precision - scale, 1)


#: The OBML types of a time, whose period (:func:`join_key_type`) is a time too.
_TEMPORAL_KINDS = frozenset(
    t.value
    for t in (
        DataType.DATE,
        DataType.TIMESTAMP,
        DataType.TIMESTAMP_TZ,
        DataType.TIME,
        DataType.TIME_TZ,
    )
)


def join_key_type(model: SemanticModel, dim: ResolvedDimension) -> str | None:
    """The OBML type of the value *dim* is projected as (:func:`make_dimension_expr`)
    by its form, for a join on it whose engine writes it by the type
    (:meth:`~orionbelt.dialect.base.Dialect.null_safe_equal`): the type it is
    cast to, the UTC time a period told apart is, or the type of the column it
    reads, a time column's period being a time too. ``None`` where the form does
    not tell: a computed column's expression, a period of a column that is no
    time.

    Not the type the dimension declares where nothing is cast to it: a
    ``resultType`` defaults to ``string``, and a date column's dimension that
    leaves it out still projects the date.
    """
    declared = model.dimensions.get(dim.dimension)
    if declared is None:
        return None
    if told_apart(model, dim):
        return DataType.TIMESTAMP.value  # the UTC time (:class:`UtcPeriod`)
    if dim.grain and declared.result_type in CASTABLE_TEMPORAL_TYPES:
        return declared.result_type.value
    try:
        column = make_column_expr(model, declared.view, declared.column)
    except ResolutionError:  # a computed column whose body does not parse
        return None
    match column:
        case ColumnRef(abstract_type=str() as stored):
            kind = stored
        case Cast(type_name=type_name):
            kind = type_name
        case _:
            return None
    if dim.grain and kind not in _TEMPORAL_KINDS:
        return None
    return kind


def join_key_types(
    model: SemanticModel | None, dimensions: Iterable[ResolvedDimension]
) -> dict[str, str]:
    """:func:`join_key_type` of each of *dimensions* it tells, by the names a CTE
    gives the dimension: its own, and the alias a coalesce group projects it
    under. Empty without a model."""
    types: dict[str, str] = {}
    if model is None:
        return types
    for dim in dimensions:
        key_type = join_key_type(model, dim)
        if key_type is None:
            continue
        for name in (dim.name, dim.coalesce_alias):
            if name:
                types.setdefault(name, key_type)
    return types


def is_date_column(model: SemanticModel, object_name: str | None, column_label: str | None) -> bool:
    """Whether :func:`make_column_expr` reads *column_label* of *object_name* as a
    date by its form: a :class:`ColumnRef` of a column stored as one, or the cast
    a computed column declaring one is given (:func:`_as_declared_date`).

    A field of a nested object is not one by its form, whatever it declares.
    """
    try:
        expr = make_column_expr(model, object_name or "", column_label or "")
    except ResolutionError:  # a computed column whose body does not parse
        return False
    if isinstance(expr, ColumnRef):
        return expr.abstract_type == DataType.DATE
    return isinstance(expr, Cast) and expr.type_name == DataType.DATE.value


def projected_as_a_date(model: SemanticModel, dim: Dimension, grain: TimeGrain | None) -> bool:
    """Whether :func:`make_dimension_expr` projects *dim* at *grain* as a date.

    It does where *dim* declares ``resultType: date`` and has a grain, whose
    period is cast to that date, or reads a date column (:func:`is_date_column`).
    Without a grain, a timestamp column the dimension calls a date is projected
    and grouped as its time on every engine: two times of one day are two rows.
    """
    if dim.result_type is not DataType.DATE:
        return False
    if grain is not None:
        return not keeps_times_apart(model, dim, grain)
    return is_date_column(model, dim.view, dim.column)


#: The functions whose result is one of their arguments, or one truncated or moved
#: on, by the argument positions that can be it (``None``: every one): a clock
#: time when those are.
_PASSING_ON: dict[str, tuple[int, ...] | None] = {
    "coalesce": None,
    "ifnull": None,
    "nvl": None,
    "greatest": None,
    "least": None,
    "nullif": (0,),
    "date_trunc": (1,),
    "date_add": (2,),
}


def _is_a_clock_time(expr: Expr) -> bool:
    """Whether *expr*'s result is a time without an offset, by what produces it.

    A time converted to the query's zone, or a column stored without one, is;
    so is what passes such times on (:data:`_PASSING_ON`, a ``CASE`` whose
    every result is one). Any other function's result is not known here, even
    of a clock time: ``TIMESTAMP(x, zone)`` makes a moment of one.
    """
    match expr:
        case InTimeZone():
            return True
        case WallClock(expr=inner):
            return _is_a_clock_time(inner)
        case ColumnRef(abstract_type=abstract_type):
            return abstract_type == DataType.TIMESTAMP.value
        case FunctionCall(name=name, args=args) if name.lower() in _PASSING_ON:
            positions = _PASSING_ON[name.lower()]
            results = args if positions is None else [args[i] for i in positions if i < len(args)]
            return _all_clock_times(results)
        case CaseExpr(when_clauses=whens, else_clause=otherwise):
            return _all_clock_times([*(then for _, then in whens), otherwise])
    return False


def _all_clock_times(results: Sequence[Expr | None]) -> bool:
    """Whether every one of *results* that is not NULL is a clock time, and one is."""
    values = [r for r in results if r is not None and not _is_null(r)]
    return bool(values) and all(_is_a_clock_time(r) for r in values)


def _is_null(expr: Expr) -> bool:
    return isinstance(expr, Literal) and expr.value is None


def make_period_expr(model: SemanticModel, dim: Dimension, grain: TimeGrain) -> Expr:
    """The period *dim*'s column falls in at *grain*, typed as *dim* shows it.

    What a ``where`` filter on a grained dimension compares, so that ``Order
    Month = 2025-01-01`` finds January and ``Order Month >= 2025-01-15`` starts
    in February: the period, not the date inside it. Built from the portable
    ``date_trunc`` rather than :func:`make_dimension_expr`, because it is
    resolved before a dialect is known, and stays typed nodes (a week too) for
    the passes that rewrite a filter's columns. A ``having`` filter compares
    the same, which is what the rows are grouped by.
    """
    column = make_column_expr(model, dim.view, dim.column)
    if period_is_wall_clock(model, dim):
        column = WallClock(expr=column, zone=query_timezone(model))
    period: Expr = FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])
    if dim.result_type in CASTABLE_TEMPORAL_TYPES:
        return Cast(expr=period, type_name=dim.result_type.value, obml_type=True)
    return period


def make_filter_subject_expr(model: SemanticModel, dim: Dimension) -> Expr:
    """What a filter on the dimension *dim* compares: its period when it has a
    grain, its column otherwise.

    Every filter path that names a dimension goes through here - ``where``,
    a ``filterContext.include`` item, the body of an ``exists`` filter, a
    ``having`` filter - so ``Order Month = 2025-01-01`` finds January wherever
    it is written.
    """
    if dim.time_grain is None:
        return make_filter_column_expr(model, dim.view, dim.column)
    return make_period_expr(model, dim, dim.time_grain)


def make_filter_column_expr(model: SemanticModel, object_name: str, column_label: str) -> Expr:
    """What a filter on a column compares: the column, and of a timestamp with a
    zone its clock time in the model's query zone, as the filter's value is one."""
    column = make_column_expr(model, object_name, column_label)
    if not compares_wall_clock(model, object_name, column_label):
        return column
    return WallClock(expr=column, zone=query_timezone(model))


def query_timezone(model: SemanticModel) -> str | None:
    """The zone the model's timestamps are read in, if it states one.

    A compiled query's model always does (:func:`in_query_zone`); a federated
    combine step's does not, its legs having read the timestamps in it.
    """
    return model.settings.query_timezone if model.settings is not None else None


def in_query_zone(model: SemanticModel, requested: str | None = None) -> SemanticModel:
    """*model*, with the zone a query on it is in as its ``queryTimezone``.

    That zone (:func:`~orionbelt.models.semantic.query_zone`) is the request's,
    the model's ``queryTimezone``, its ``defaultTimezone``, else UTC, so every
    timestamp with a zone is converted to it in the SQL.
    """
    zone = query_zone(model.settings, requested)
    settings = model.settings or ModelSettings()
    if settings.query_timezone == zone:
        return model
    return model.model_copy(
        update={"settings": settings.model_copy(update={"query_timezone": zone})}
    )


def has_a_zone(model: SemanticModel, object_name: str, column_label: str) -> bool:
    """Whether the column is declared a timestamp with a zone."""
    obj = model.data_objects.get(object_name)
    column = obj.columns.get(column_label) if obj is not None else None
    return column is not None and column.abstract_type is DataType.TIMESTAMP_TZ


def zone_read_in(model: SemanticModel, object_name: str, column_label: str) -> str | None:
    """The zone the column, or one its expression reads, is converted to, if it is."""
    zones: list[str] = []

    def collect(node: Expr) -> Expr | None:
        if isinstance(node, InTimeZone):
            zones.append(node.zone)
        return None

    if (obj := model.data_objects.get(object_name)) is not None and column_label in obj.columns:
        map_nodes(make_column_expr(model, object_name, column_label), collect)
    return zones[0] if zones else None


def measure_reads(measure: Measure) -> list[tuple[str, str]]:
    """The columns a measure's value reads: its own, and those its expression names."""
    read = [(c.view, c.column) for c in measure.columns if c.view and c.column]
    return read + find_qualified_refs(measure.expression or "")


def measure_holds_times(model: SemanticModel, measure: Measure) -> bool:
    """Whether a measure's values are times: declared so, or those of a time
    column it returns as they are (``MAX`` of one, declared ``string``).

    Not one that only reads a time, as a ``CASE`` on it that returns text.
    """
    if measure.result_type in DATE_BEARING_TYPES:
        return True
    column = passthrough_source_column(measure, model)
    return column is not None and column.abstract_type in DATE_BEARING_TYPES


def measure_holds_dates(model: SemanticModel, name: str) -> bool:
    """Whether a measure's values are dates: cast to them by its ``dataType``,
    else its column's, where it returns them as they are, else as it declares.
    A date has no time of day to read in a zone.
    """
    measure = model.effective_measures.get(name)
    if measure is None:
        return False
    if measure.data_type:
        return parse_data_type(measure.data_type) == SimpleType(name="date")
    column = passthrough_source_column(measure, model)
    values = column.abstract_type if column is not None else measure.result_type
    return values == DataType.DATE


#: What a metric returns of its base measure's values, so a date stays one: the
#: aggregations and window functions that return one of them, and a period's
#: previous value.
_VALUE_OF_BASE: dict[MetricType, frozenset[str]] = {
    MetricType.CUMULATIVE: frozenset({CumulativeAggType.MIN, CumulativeAggType.MAX}),
    MetricType.REAGGREGATE: frozenset(
        {
            ReaggregateAggType.MIN,
            ReaggregateAggType.MAX,
            ReaggregateAggType.FIRST,
            ReaggregateAggType.LAST,
            ReaggregateAggType.PERCENTILE_DISC,
        }
    ),
    MetricType.WINDOW: frozenset(
        {
            WindowFunctionKind.LAG,
            WindowFunctionKind.LEAD,
            WindowFunctionKind.FIRST_VALUE,
            WindowFunctionKind.LAST_VALUE,
            WindowFunctionKind.MIN,
            WindowFunctionKind.MAX,
        }
    ),
}


def compares_as_time(model: SemanticModel, name: str, _seen: frozenset[str] = frozenset()) -> bool:
    """Whether a filter on a measure or a metric compares a date or a time.

    Its values are dates or times, which its ``dataType``, where it has one,
    keeps. A metric without one returns its base measure's values where it
    returns one of them (``_VALUE_OF_BASE``, a period's ``previousValue``).
    """
    measure = model.effective_measures.get(name)
    metric = model.metrics.get(name) if measure is None else None
    declared = measure.data_type if measure is not None else metric.data_type if metric else None
    if declared:
        parsed = parse_data_type(declared)
        return isinstance(parsed, SimpleType) and parsed.name in {
            kind.value for kind in DATE_BEARING_TYPES
        }
    if measure is not None:
        return measure_holds_times(model, measure)
    base = _base_of(metric) if metric is not None else None
    return base is not None and base not in _seen and compares_as_time(model, base, _seen | {name})


def compares_as_number(
    model: SemanticModel, name: str, _seen: frozenset[str] = frozenset()
) -> bool:
    """Whether a filter on a measure or a metric compares a number.

    Its values are numbers where its ``dataType`` says so, where it has one;
    else a measure's where its type is one and its values are no times. A
    metric computes a number of its own unless it returns its base's values
    (:func:`_base_of`), or is only a reference to another measure or metric.
    """
    measure = model.effective_measures.get(name)
    metric = model.metrics.get(name) if measure is None else None
    declared = measure.data_type if measure is not None else metric.data_type if metric else None
    if declared:
        return names_a_number(parse_data_type(declared))
    if measure is not None:
        return measure.result_type in NUMBER_TYPES and not measure_holds_times(model, measure)
    if metric is None:
        return False
    sole = SOLE_REFERENCE.fullmatch(metric.expression or "")
    derived = metric.type is MetricType.DERIVED and metric.period_over_period is None
    base = _base_of(metric) or (sole.group(1) if sole and derived else None)
    if base is None:
        return True
    return base not in _seen and compares_as_number(model, base, _seen | {name})


def _base_of(metric: Metric) -> str | None:
    """The measure or metric whose values *metric* returns, if it returns one of them."""
    if metric.period_over_period is not None:
        if metric.period_over_period.comparison is not PeriodOverPeriodComparison.PREVIOUS_VALUE:
            return None
        sole = SOLE_REFERENCE.fullmatch(metric.expression or "")
        return sole.group(1) if sole else None
    function = {
        MetricType.CUMULATIVE: metric.cumulative_type,
        MetricType.REAGGREGATE: metric.aggregation,
        MetricType.WINDOW: metric.window_function,
    }.get(metric.type)
    if function is None or function not in _VALUE_OF_BASE[metric.type]:
        return None
    return metric.measure


def measure_zone(model: SemanticModel, name: str) -> str | None:
    """The zone the clock times of a measure are in: the latest order's, say.

    ``MAX`` of a time read in Berlin is a clock time there.
    """
    measure = model.effective_measures.get(name)
    if measure is None or not measure_holds_times(model, measure):
        return None
    zones = (zone_read_in(model, obj, column) for obj, column in measure_reads(measure))
    return next((zone for zone in zones if zone is not None), None)


def compares_wall_clock(model: SemanticModel, object_name: str, column_label: str) -> bool:
    """Whether a filter on the column compares its clock time in the query zone.

    Without a query zone a value is compared as the moment it is, and so is a
    federated leg's key, which is read in the zone it is stored in.
    """
    return (
        query_timezone(model) is not None
        and (object_name, column_label) not in _own_zone.get()
        and has_a_zone(model, object_name, column_label)
    )


def period_is_wall_clock(model: SemanticModel, dim: Dimension) -> bool:
    """Whether *dim*'s periods are the clock times they start at.

    Of a column with a zone, at every grain, where the dimension declares no
    date or plain timestamp, which are a clock time already. The hour the
    clocks go back over is one hour, as midnight is one midnight.
    """
    return dim.result_type not in CASTABLE_TEMPORAL_TYPES and has_a_zone(
        model, dim.view, dim.column
    )


#: The functions that choose one of their arguments, by the argument positions
#: that can be it (``None``: every one), whatever zone those are read in. Not
#: those that truncate one or move it on: their result is none of the moments.
_CHOOSING: dict[str, tuple[int, ...] | None] = {
    name: positions
    for name, positions in _PASSING_ON.items()
    if name not in ("date_trunc", "date_add")
}


def keeps_times_apart(model: SemanticModel, dim: Dimension, grain: TimeGrain | None) -> bool:
    """Whether *dim* at *grain* tells apart the two times the clocks show twice.

    Where the model says so (``repeatedDSTHour: separate``) and a query zone is
    set, of a ``timestamp_tz`` without a grain or by the hour, a minute or a
    second, whose column is stored with a zone or chooses between such columns
    (``COALESCE``, ``CASE``, ``GREATEST`` ...): those are the moments they were.
    Another expression's result is a clock time in the query's zone already, its
    two 02:30s one value, so it is grouped by its clock time as in ``merge``. So
    is a period in a zone that changes its offset within one
    (:func:`~orionbelt.models.semantic.changes_offset_within`): its UTC start
    would be no time of its own.
    """
    settings = model.settings
    if (
        settings is None
        or settings.repeated_dst_hour is not RepeatedDSTHour.SEPARATE
        or settings.query_timezone is None
        or (grain is not None and grain not in SUB_DAY_GRAINS)
        or (grain is not None and changes_offset_within(settings.query_timezone, grain))
        or not period_is_wall_clock(model, dim)
    ):
        return False
    return _told_apart(make_column_expr(model, dim.view, dim.column))


def _told_apart(expr: Expr) -> bool:
    """Whether *expr*'s result is one of the moments its columns stored with a zone
    hold (:func:`keeps_times_apart`)."""
    match expr:
        case InTimeZone(from_zone=None):
            return True
        case FunctionCall(name=name, args=args) if name.lower() in _CHOOSING:
            positions = _CHOOSING[name.lower()]
            results = args if positions is None else [args[i] for i in positions if i < len(args)]
            return _all_told_apart(results)
        case CaseExpr(when_clauses=whens, else_clause=otherwise):
            return _all_told_apart([*(then for _, then in whens), otherwise])
    return False


def _all_told_apart(results: Sequence[Expr | None]) -> bool:
    values = [r for r in results if r is not None and not _is_null(r)]
    return bool(values) and all(_told_apart(r) for r in values)


#: The choosing functions that choose by NULL alone, which no zone changes.
_BY_NULL = frozenset({"coalesce", "ifnull", "nvl"})


def utc_period(col: Expr, zone: str, grain: TimeGrain | None) -> UtcPeriod:
    """*col*, a time read in *zone*, as the UTC time it is, or the one its period
    at *grain* starts at (:class:`UtcPeriod`): the column it results in is read in
    UTC instead (:func:`_read_in_utc`), and in *zone* for the clock time a period
    is truncated by."""
    return UtcPeriod(
        utc=WallClock(expr=_read_in_utc(col), zone="UTC"),
        clock=WallClock(expr=col, zone=zone),
        grain=grain.value if grain is not None else None,
    )


def _read_in_utc(expr: Expr) -> Expr:
    """*expr*, which keeps the two times apart (:func:`_told_apart`), as the time it
    results in read in UTC.

    Only what it can result in is read in UTC. What it chooses by still reads its
    times in the query's zone, so the setting changes how a time is grouped,
    never which time it is: a ``CASE`` keeps its conditions as written (the hour
    of ``{At}`` is its hour in the query's zone), and ``GREATEST``, ``LEAST`` and
    ``NULLIF`` choose as they did, the UTC time then being the chosen argument's.
    """
    match expr:
        case InTimeZone(from_zone=None):
            return replace(expr, zone="UTC")
        case FunctionCall(name=name, args=args) if name.lower() in _BY_NULL:
            return replace(expr, args=[_read_in_utc(arg) for arg in args])
        case FunctionCall(name=name, args=args) if name.lower() in _CHOOSING:
            positions = _CHOOSING[name.lower()] or range(len(args))
            chosen = [args[i] for i in positions if i < len(args) and not _is_null(args[i])]
            return CaseExpr(
                when_clauses=[
                    (BinaryOp(left=expr, op="=", right=arg), _read_in_utc(arg)) for arg in chosen
                ]
            )
        case CaseExpr(when_clauses=whens, else_clause=otherwise):
            return CaseExpr(
                when_clauses=[(when, _read_in_utc(then)) for when, then in whens],
                else_clause=None if otherwise is None else _read_in_utc(otherwise),
            )
    return expr  # a NULL among the results


def clock_of_utc(value: Expr, zone: str) -> Expr:
    """*value*, a UTC time (:class:`UtcPeriod`), as the clock time it is in *zone*:
    what a value without an offset, or a calendar period, is compared with."""
    return WallClock(expr=InTimeZone(expr=value, zone=zone, from_zone="UTC"), zone=zone)


def told_apart(model: SemanticModel, dim: ResolvedDimension) -> bool:
    """Whether the query groups *dim* by the UTC time of each of its times
    (:func:`keeps_times_apart`), with the other members of its coalesce group."""
    declared = model.dimensions.get(dim.dimension)
    return (
        declared is not None
        and not dim.by_clock_time
        and keeps_times_apart(model, declared, dim.grain)
    )


def coalesce_keeps_times_apart(model: SemanticModel, members: Sequence[str]) -> bool:
    """Whether every one of *members*, the dimensions a coalesce group selects
    (``At`` or ``At:hour``), keeps the two times apart (:func:`keeps_times_apart`).

    The group does only together: one grouped by its clock time would put clock
    times beside UTC times in the one column, and 03:00 in Berlin beside 01:00
    UTC is two rows of the same hour.
    """
    for member in members:
        try:
            ref = DimensionRef.parse(member)
        except ValueError:  # an unknown grain, which the query is refused for
            return False
        declared = model.dimensions.get(ref.name)
        if declared is None or not keeps_times_apart(
            model, declared, ref.grain or declared.time_grain
        ):
            return False
    return True


def apart_period(model: SemanticModel, dim: Dimension) -> UtcPeriod | None:
    """What *dim* is grouped by at its own grain, where it keeps the times the
    clocks show twice apart (:func:`keeps_times_apart`): the UTC time of each."""
    zone = query_timezone(model)
    if zone is None or not keeps_times_apart(model, dim, dim.time_grain):
        return None
    return utc_period(make_column_expr(model, dim.view, dim.column), zone, dim.time_grain)


def effective_anchor(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> str | None:
    """The data object whose grain *measure*'s expression is evaluated at.

    Only a declared ``anchor:`` counts. There is deliberately no default.

    Guessing from the expression was tried and removed. The obvious rule, "the
    leftmost object the expression names", makes a *commutative rewrite* change
    the answer: ``{[Sales].[Qty]} * {[Returns].[Qty]}`` and
    ``{[Returns].[Qty]} * {[Sales].[Qty]}`` are the same product, but anchoring
    on whichever is written first gives ``AVG`` 22 against 29.33, and ``MIN`` 8
    against 6, because the two facts have different row counts per key. No
    modeller expects reordering a product to move a number. ``SUM`` happens to
    be immune - both readings come to ``Σ_key (left total x right total)`` - but
    a rule that is only safe for one aggregate is not a rule.

    Nothing else identifies the anchor either: the two facts are symmetric in
    the expression, and query-dependent choices (the query's base object) would
    make one measure mean different things in different queries. So a measure
    that needs an anchor has to say so, and :func:`unanchored_cross_fact_objects`
    is what refuses the ones that do not.

    Returns ``None`` when a single root reaches everything the measure reads:
    an ordinary join already puts those columns on one row at that root's grain,
    which is what the star planner does anyway.
    """
    return measure.anchor or None


def shared_key_anchor(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> str | None:
    """The object both facts join to, for a cross-fact expression with no ``anchor:``.

    This is the default treatment, and it is deliberately not either fact. Every
    conformed dimension both facts join to is a candidate; the one they both join
    to *directly* is used, and its grain becomes the expression's.

    Choosing the shared key rather than a fact is what makes the default safe to
    apply without asking. It is symmetric, so a commutative rewrite cannot move
    the answer: conforming both sides gives ``AVG`` 44 for
    ``{[Sales].[Qty]} * {[Returns].[Qty]}`` and 44 for the operands swapped,
    where anchoring on whichever fact is written first gives 22 and 29.33.

    ``anchor:`` overrides it, and means something genuinely different: evaluate
    per row of *that fact* rather than per shared key. Both are well defined;
    only one can be picked without being told.

    Empty unless the measure needs it: it has to aggregate an ``expression:``
    reading two or more objects no single join path reaches together.
    Multi-argument aggregates (``corr(a, b)``, a two-column ``count_distinct``)
    are excluded - they read their arguments from one row by definition, and CFL
    refuses those with a message about pairing rather than quietly answering a
    different question.
    """
    candidates = conform_key_candidates(model, measure, use_path_names)
    return candidates[0] if len(candidates) == 1 else None


def needs_conforming(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> bool:
    """Whether *measure* reads facts that no join path reaches together.

    True regardless of whether an ``anchor:`` is declared or a shared key can be
    found, so the caller can tell "does not need a grain" from "needs one and
    cannot have one" - the second has to be refused, and reporting it as the
    first is what let these compile into unbound SQL.
    """
    if measure.expression is None or len(measure.columns) > 1:
        return False
    referenced = measure.referenced_objects
    if len(referenced) < 2:
        return False
    graph = JoinGraph.of(model, use_path_names=use_path_names or None)
    root = graph.find_common_root(set(referenced))
    return not (root and set(referenced) <= (graph.descendants(root) | {root}))


def conform_key_candidates(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> list[str]:
    """Objects that could serve as *measure*'s conform key, in name order.

    Empty when the measure does not need one. Exactly one is the case
    :func:`shared_key_anchor` uses. More than one means the model offers several
    equally valid groupings and the measure has to say which
    (``ANCHOR_REQUIRED_AMBIGUOUS_KEY``).
    """
    if measure.anchor or not needs_conforming(model, measure, use_path_names):
        return []
    return model.common_join_targets(measure.referenced_objects, path_overrides(use_path_names))


def anchored_conformed_objects(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> set[str]:
    """Objects an anchored measure reads that its anchor cannot reach by joins.

    These are the independent facts the anchor exists to bring in: each one is
    aggregated to the key it shares with the anchor and joined on many-to-one,
    rather than stacked into a ``UNION ALL`` leg where its column would never
    share a row with the anchor's.

    Objects the anchor *can* reach are not conformed — an ordinary join already
    puts them on the same row, at the anchor's grain, which is the whole point.
    Returns empty for a measure without ``anchor:``, and for one whose anchor
    reaches everything it reads (the declaration is then a no-op that documents
    intent).

    Shared by resolution, which subtracts these from the join requirements, and
    by the planner, which builds a conformed subquery per object. Deriving it in
    one place keeps the two from disagreeing about which objects those are.
    """
    anchor = effective_anchor(model, measure, use_path_names) or shared_key_anchor(
        model, measure, use_path_names
    )
    if not anchor:
        return set()
    graph = JoinGraph.of(model, use_path_names=use_path_names or None)
    reachable = graph.descendants(anchor) | {anchor}
    # Anchored on a fact, its own columns are read directly and only the other
    # facts conform. Anchored on the shared key, *every* fact conforms - the key
    # object has none of their columns, which is what makes it symmetric.
    return measure.source_objects - reachable


def _has_term_without_anchor(expression: Expr, conformed: set[str]) -> tuple[bool, bool]:
    """Whether *expression*, multiplied out into terms, has one that reads
    *conformed* and nothing else, and whether it has one reading no other
    object at all (a literal counts).

    ``r - S`` has (``S``); ``r * S`` has not; ``(r - S) * 2`` has. A ``CASE``
    has what any of its results has, whatever its conditions read: a measure
    filter gates the term per anchor row, and it still repeats on each one
    passing. A function is one factor, read whole.
    """
    if isinstance(expression, Literal) and expression.value is None:
        return False, False  # adds nothing, however often it is read
    if isinstance(expression, UnaryOp) and expression.op == "-":
        return _has_term_without_anchor(expression.operand, conformed)
    if isinstance(expression, CaseExpr):
        results = [then for _, then in expression.when_clauses]
        if expression.else_clause is not None:
            results.append(expression.else_clause)
        found = [_has_term_without_anchor(result, conformed) for result in results]
        return any(f[0] for f in found), any(f[1] for f in found)
    if isinstance(expression, BinaryOp) and expression.op in ("+", "-", "*"):
        left = _has_term_without_anchor(expression.left, conformed)
        right = _has_term_without_anchor(expression.right, conformed)
        if expression.op == "*":
            return (left[0] and right[1]) or (left[1] and right[0]), left[1] and right[1]
        return left[0] or right[0], left[1] or right[1]
    if isinstance(expression, BinaryOp) and expression.op == "/":
        left = _has_term_without_anchor(expression.left, conformed)
        divisor: set[str] = set()
        collect_referenced_tables(expression.right, divisor)
        if divisor - conformed:
            return False, False
        return left[0] or (left[1] and bool(divisor)), left[1]
    tables: set[str] = set()
    collect_referenced_tables(expression, tables)
    if tables - conformed:
        return False, False
    return bool(tables), True


def conformed_reach(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> dict[str, set[str]]:
    """Per fact an anchored measure conforms, what is reached only through it.

    A filter on those objects chooses the fact's rows, so it is applied inside
    the fact's conformed subquery, before the rows are aggregated to the key
    they share with the anchor: ``Sales.Channel = 'web'`` conforms the web
    sales per date. Objects the anchor reaches itself are left out - a filter
    on them restricts the anchor's rows in the ordinary WHERE. The fact's
    one-to-one extensions are its own (``JoinGraph.own_reach``), as its
    subquery joins them, and the anchor's are the anchor's, but for a
    conformed fact joined to the anchor one to one, which stays a fact.
    """
    conformed = anchored_conformed_objects(model, measure, use_path_names)
    if not conformed:
        return {}
    anchor = effective_anchor(model, measure, use_path_names) or shared_key_anchor(
        model, measure, use_path_names
    )
    graph = JoinGraph.of(model, use_path_names=use_path_names or None)
    anchored: set[str] = set()
    if anchor:
        # By the anchor's own plan: not through a path that plan drops
        # (``JoinGraph.planned_from``), such as a secondary join walked back
        # into the anchor itself.
        plan, _ = graph.planned_from({anchor}, {})
        anchored = plan.descendants(anchor) | plan.own_reach(anchor, avoid=conformed)
    return {fact: graph.own_reach(fact) - anchored for fact in sorted(conformed)}


def computed_measures(model: SemanticModel, names: Iterable[str]) -> set[str]:
    """The model measures behind *names*: a measure is itself, a metric the
    measures it aggregates, through nested metrics (a reaggregate over a
    reaggregate included)."""
    from orionbelt.compiler.composability import metric_leaf_measures

    found: set[str] = set()
    for name in names:
        found |= metric_leaf_measures(model, name) if name in model.metrics else {name}
    return found


def conformed_filter_reads(
    resolved: ResolvedQuery, measure: str, fact: str
) -> tuple[set[str], set[str]]:
    """What the filters applied in *measure*'s conformed subquery on *fact*
    read: the query's and the measure's own, and what only the model's static
    ones do, joined after."""
    named: set[str] = set()
    static: set[str] = set()
    for wf in resolved.conformed_filters.get((measure, fact), []):
        (static if wf.static else named).update(filter_tables(wf.expression))
    for condition in resolved.conformed_measure_filters.get((measure, fact), []):
        named |= filter_tables(condition)
    return named, static - named


def conformed_reads(resolved: ResolvedQuery, model: SemanticModel) -> set[str]:
    """Every object the query's conformed subqueries read: their facts and what
    these join to be filtered, the hops included. The result depends on them,
    and the query itself does not join them. Planned as each subquery is
    (``anchored``)."""
    graph = JoinGraph.of(model, use_path_names=resolved.use_path_names or None)
    reads: set[str] = set()
    conformed = {
        (name, fact)
        for name in resolved.anchored_measures
        if name in model.effective_measures
        for fact in anchored_conformed_objects(
            model, model.effective_measures[name], resolved.use_path_names
        )
    }
    for measure, fact in conformed:
        named, static = conformed_filter_reads(resolved, measure, fact)
        reads |= {fact} | named | static
        for step in conformed_join_steps(resolved, graph, measure, fact):
            reads |= {step.from_object, step.to_object}
    return reads


def aggregated_facts(model: SemanticModel, graph: JoinGraph, name: str) -> set[str]:
    """The facts measure or metric *name* aggregates: of the data objects its
    columns and expression read, those no other of them joins to. The returns,
    not a lookup a ``CASE`` reads through them; both the anchor and a fact it
    conforms, neither joining the other. Never a table only its filters read.
    """
    measure = model.effective_measures.get(name)
    if measure is not None:
        objects = {ref.view for ref in measure.columns if ref.view}
        if measure.expression:
            objects |= {obj for obj, _ in find_qualified_refs(measure.expression)}
        return {
            obj
            for obj in objects
            if not any(obj in graph.descendants_without_unnest(other) for other in objects - {obj})
        }
    metric = model.metrics.get(name)
    if metric is None:
        return set()
    if metric.measure and metric.type in (
        MetricType.CUMULATIVE,
        MetricType.WINDOW,
        MetricType.REAGGREGATE,
    ):
        return aggregated_facts(model, graph, metric.measure)
    refs = find_measure_refs(metric.expression or "")
    return set().union(*(aggregated_facts(model, graph, ref) for ref in refs))


def conformed_join_steps(
    resolved: ResolvedQuery,
    graph: JoinGraph,
    measure: str,
    fact: str,
    ambiguous: dict[str, list[list[str]]] | None = None,
) -> list[JoinStep]:
    """The joins *measure*'s conformed subquery on *fact* makes for its
    filters: by the routes the query names, the model's static filters after
    the rest (``conformed_filter_reads``). The subquery joins only what *fact*
    reaches on its own (``JoinGraph.reached_on_its_own``), and takes a way or
    a path the query names only through what it reaches one row each
    (``JoinGraph.own_reach``) or through a bridge to what no other fact
    reaches, not through an unnest nor another fact's (the returns' date, through Returns, from a
    profile they share with the orders). So in the orders' subquery a static
    filter on Dates reads the orders' date, though the query filters the
    returns', or the returns' way there is shorter. Of a path named to one
    object from several, each source is kept or not on its own."""
    named, static = conformed_filter_reads(resolved, measure, fact)
    routes = subquery_routes(resolved, graph, fact)
    return routes.graph.find_join_path(
        {fact},
        {fact} | named | static,
        via_constraints=routes.ways or None,
        ambiguous=ambiguous,
        after=static,
    )


def _sources(way: Waypoint | None) -> set[str]:
    """The objects *way* names: itself, or each of a set."""
    if way is None:
        return set()
    return {way} if isinstance(way, str) else set(way)


def filter_on_conformed_object_error(objects: Iterable[str]) -> SemanticError:
    """A filter reading *objects*, which an anchored measure reaches only as
    per-key totals, beside objects outside them: no subquery or plan can
    apply it."""
    listed = ", ".join(f"'{name}'" for name in sorted(objects))
    return SemanticError(
        code="FILTER_ON_CONFORMED_OBJECT",
        message=(
            f"A filter reads {listed}, which an anchored measure reaches only "
            f"by aggregating it to a shared key, together with data objects "
            f"outside it. Such a filter is applied before the aggregation, "
            f"inside the conformed subquery, so it can read only what that "
            f"subquery reads. This covers the query's own filters and the "
            f"model's static ones alike."
        ),
        path="where",
        hint=(f"Split the condition: one on {listed} alone, and one on the anchor's side."),
    )


def measure_filter_unreachable_error(measure: str, fact: str, objects: set[str]) -> SemanticError:
    """A measure's own filter its conformed subquery on *fact* cannot join:
    the fact reaches *objects* only by another fact's way (a role, a named
    path or a bridge of that fact's)."""
    listed = ", ".join(f"'{name}'" for name in sorted(objects))
    return SemanticError(
        code="UNREACHABLE_FILTER_OBJECT",
        message=(
            f"A filter of measure '{measure}' reads {listed}, which its subquery on "
            f"'{fact}' reaches only by another fact's way. Computing the measure without "
            f"it would count rows the filter excludes."
        ),
        path=f"measures.{measure}.filters",
        hint=(
            f"Declare a join from '{fact}' towards {listed}, or name a path '{fact}' "
            f"reaches on its own."
        ),
    )


class SubqueryRoutes(NamedTuple):
    """How a conformed subquery on one fact is planned (``subquery_routes``)."""

    #: The graph it plans on: what its fact reaches on its own, with only the
    #: named paths from what it owns.
    graph: JoinGraph
    #: What a role or a path named through is the fact's.
    owned: set[str]
    #: The query's ways it takes: those through what it owns.
    ways: dict[str, Waypoint]
    #: What its plan can join: a filter placed in it reads only these.
    reached: set[str]


def subquery_routes(resolved: ResolvedQuery, graph: JoinGraph, fact: str) -> SubqueryRoutes:
    """The routes of a conformed subquery on *fact*, for its join plan and for
    placing filters in it alike, so a filter is placed only where the plan
    joins what it reads, in the role it names.

    It joins what *fact* reaches on its own (``JoinGraph.reached_on_its_own``),
    and owns a role or a path named through what it reaches one row each
    (``JoinGraph.own_reach``), or through a bridge to what no other fact
    reaches: the returns' bridged path is theirs, the orders' date through a
    bridge is not. Another fact's named paths are not in its graph."""
    facts = resolved.fact_objects | {resolved.base_object}
    joinable = graph.reached_on_its_own(fact, facts)
    others = set().union(
        *(graph.own_reach(other, avoid=facts - {other}) for other in facts - {fact})
    )
    owned = (graph.own_reach(fact, one_each=True) | (graph.own_reach(fact) - others)) & joinable
    ways: dict[str, Waypoint] = {}
    for name, way in resolved.via_constraints.items():
        if isinstance(way, str):
            if way in owned:
                ways[name] = way
        elif kept := [source for source in way if source in owned]:
            ways[name] = type(way)(kept)
    # As its plan will: without a named path it reaches only through the
    # path's own target (``JoinGraph.planned_from``), so what a filter is
    # placed by is what the plan joins, and a source that path led to is no
    # way of its own any more.
    plan, planned_ways = graph.with_paths_from(owned).within(joinable).planned_from({fact}, ways)
    reached = plan.reached_on_its_own(fact, facts)
    kept_ways: dict[str, Waypoint] = {}
    for name, way in planned_ways.items():
        if isinstance(way, str):
            if way in reached:
                kept_ways[name] = way
        elif kept := [source for source in way if source in reached]:
            kept_ways[name] = type(way)(kept)
    return SubqueryRoutes(plan, owned & reached, kept_ways, reached)


def filter_tables(expression: Expr) -> set[str]:
    """The tables a filter reads, an ``EXISTS`` body's outer correlation
    included: its subquery is emitted where the filter is, so it has to be
    where the table it correlates to is."""
    from orionbelt.compiler.cfl_projection import collect_correlated_tables

    tables: set[str] = set()
    collect_referenced_tables(expression, tables)
    collect_correlated_tables(expression, tables)
    return tables


def split_conformed_filters(
    model: SemanticModel,
    measure: Measure,
    use_path_names: list[UsePathName] | None = None,
) -> tuple[dict[str, list[MeasureFilterItem]], list[MeasureFilterItem]]:
    """A measure's ``filters:`` that read only what one conformed fact reaches,
    by fact, and the rest. The first are applied in that fact's subquery."""
    reach = conformed_reach(model, measure, use_path_names)
    pushed: dict[str, list[MeasureFilterItem]] = {}
    kept: list[MeasureFilterItem] = []
    for item in measure.filters:
        objects: set[str] = set()
        collect_measure_filter_objects(item, objects)
        # Every fact reaching what it reads: a dimension two conformed facts
        # both join restricts both, as it would restrict two facts in a union.
        facts = [f for f, reached in reach.items() if objects and objects <= reached]
        if not facts:
            kept.append(item)
        for fact in facts:
            pushed.setdefault(fact, []).append(item)
    return pushed, kept


_own_zone: ContextVar[frozenset[tuple[str, str]]] = ContextVar("own_zone", default=frozenset())


@contextmanager
def columns_in_own_zone(columns: Iterable[tuple[str, str]]) -> Iterator[None]:
    """Read each ``(data object, column)`` in its own time while the block runs.

    A federated fact leg returns the key a ``first`` or ``last`` measure is
    ordered by as a column of its own, and the combine step orders by it.
    One database orders by the key in the column's own time, not the query's
    (:meth:`QueryResolver._within_group_order`): two instants an hour apart
    are one wall-clock time in the hour a zone falls back, so read in the
    query's time they would tie. The leg's column is read as that key is.
    """
    token = _own_zone.set(frozenset(columns))
    try:
        yield
    finally:
        _own_zone.reset(token)


class LegZone:
    """The zone a federated leg reads its timestamps without a zone in.

    ``zone`` is the query's, the model's ``queryTimezone`` as a compiled query
    has it (:func:`in_query_zone`). ``source`` looks up the zone the
    leg's data source runs its sessions in, which a naive timestamp it returns
    is in: once, and only when the leg reads one. ``None`` from it is a zone
    not known, and the leg returns such timestamps as its source does;
    ``unknown`` says it did.
    """

    def __init__(self, zone: str, source: Callable[[], str | None]) -> None:
        self.zone = zone
        self._source = source
        self._source_zone: str | None = None
        self._looked_up = False
        self.unknown = False

    def read(self, ref: Expr) -> Expr:
        """*ref*, a timestamp without a zone, read in the query's zone."""
        if not self._looked_up:
            self._source_zone = self._source()
            self._looked_up = True
        if self._source_zone is None:
            self.unknown = True
            return ref
        if self._source_zone == self.zone:
            return ref
        return InTimeZone(expr=ref, zone=self.zone, from_zone=self._source_zone)


_leg_zone: ContextVar[LegZone | None] = ContextVar("leg_zone", default=None)


@contextmanager
def timestamps_in_zone(zone: LegZone | None) -> Iterator[None]:
    """Read each timestamp without a zone in *zone*'s query zone while the block runs.

    A federated leg's naive timestamps are in its data source's session
    zone, and two sources' sessions may run in different ones. Each leg
    converts them at the column, as ``queryTimezone`` does from the model's
    ``defaultTimezone`` (and not where the model says that zone, which every
    leg reads them in already), so a grain, a filter and the combine step see
    one zone.
    """
    token = _leg_zone.set(zone)
    try:
        yield
    finally:
        _leg_zone.reset(token)


_after_join: ContextVar[frozenset[str]] = ContextVar("after_join", default=frozenset())


@contextmanager
def static_filters_after_join(objects: Iterable[str]) -> Iterator[None]:
    """Leave the static filters on *objects* out of the query while the block runs.

    A federated dimension leg returns the column a static filter on its
    objects reads, and the combine step applies the filter to the joined
    rows, as one database applies it to a left-joined object. An ``exists``
    subquery the leg runs still applies the enforced ones in its body
    (:func:`~orionbelt.compiler.filters.build_exists_filter_expr`), as one
    database does: there the outer query's filter does not reach its rows.
    """
    token = _after_join.set(frozenset(objects))
    try:
        yield
    finally:
        _after_join.reset(token)


#: A key map: its key column, its ordinal column, and its ``(key, ordinal)`` rows.
KeyMapRows = tuple[str, str, tuple[tuple[int, int], ...]]

_key_maps: ContextVar[dict[str, KeyMapRows] | None] = ContextVar("key_maps", default=None)


@contextmanager
def tables_as_key_maps(maps: dict[str, KeyMapRows]) -> Iterator[None]:
    """Read each data object named in *maps* as its rows of literals while the block runs.

    A federated fact leg joins a map of a dimension leg's keys, which has no
    table: a data object of the leg's model stands for it, and its table is
    the rows the dialect writes (:meth:`Dialect.key_map`).
    """
    token = _key_maps.set(maps)
    try:
        yield
    finally:
        _key_maps.reset(token)


def key_map_rows(obj: str) -> KeyMapRows | None:
    """The rows *obj* is read as (:func:`tables_as_key_maps`), or ``None`` for its table."""
    maps = _key_maps.get()
    return maps.get(obj) if maps else None


def make_column_expr(
    model: SemanticModel,
    object_name: str,
    column_label: str,
    *,
    in_query_timezone: bool = True,
) -> Expr:
    """Build the AST expression that represents a column reference.

    For plain columns, returns ``ColumnRef(name=col.code, table=object_name)``.
    For computed columns (those with an ``expression``), parses and
    substitutes placeholders so the returned AST already inlines the
    expression. Used by planners and filter resolution alike — the
    single source of truth for "render this column reference as SQL".

    A column of a **nested** object is a :class:`NestedField` rather than a
    ``ColumnRef``, because the engines do not agree that it is one: six read
    ``L."Key"``, Snowflake needs ``L.value:"Key"::string`` and does not compile
    the column form at all. Every caller goes through here, so the accessor is
    chosen once and no planner, filter or wrapper can spell it a different way.
    """
    obj = model.data_objects.get(object_name)
    if obj is None:
        return ColumnRef(name=column_label, table=object_name)
    column = obj.columns.get(column_label)
    if column is None:
        return ColumnRef(name=column_label, table=object_name)
    if (object_name, column_label) in _own_zone.get():
        in_query_timezone = False
    if column.expression:
        return _build_computed_column_expr(column, obj, model, in_query_timezone=in_query_timezone)
    ref: Expr
    if obj.is_nested:
        ref = NestedField(
            alias=object_name,
            field=column.code,
            abstract_type=str(column.abstract_type) if column.abstract_type else None,
        )
    else:
        # Where the ``columns:`` form resolves a name against the model, so
        # where its type is recorded; the expression tokenizer does the same for
        # ``expression:``. Every planner and wrapper comes through here (see
        # this function's docstring), and refs they invent afterwards for CTE
        # aliases carry no type, which is correct: at that point there is
        # nothing to record.
        ref = ColumnRef(
            name=column.code,
            table=object_name,
            abstract_type=str(column.abstract_type) if column.abstract_type else None,
        )
    if not in_query_timezone:
        return ref
    return _in_query_timezone(ref, column, model)


#: Timestamp types carry an instant, so which day or week they fall in depends on
#: the zone they are read in. A DATE has no instant and a TIME no date, so
#: neither has a week to move between.
_CONVERTIBLE_TYPES = frozenset({DataType.TIMESTAMP, DataType.TIMESTAMP_TZ})


def _in_query_timezone(ref: Expr, column: DataObjectColumn, model: SemanticModel) -> Expr:
    """Read a timestamp column in the model's query zone, if it states one.

    A federated leg reads a timestamp without a zone in the query's zone
    from its source's (:func:`timestamps_in_zone`), where the model does not
    say which zone it was written in.

    Attached here, at the column, rather than around the expressions that use
    it: a conversion applied twice moves the value twice (measured on MySQL,
    00:30 becoming 02:30), and an author's own conversion — through the
    function catalog or as opaque vendor SQL the compiler cannot see into —
    would be exactly that second application. Converting at the leaf makes the
    query zone the frame every expression starts from, so an author's
    conversion moves a value within it rather than on top of it.
    """
    leg_zone = _leg_zone.get()
    if leg_zone is not None and column.abstract_type is DataType.TIMESTAMP:
        return leg_zone.read(ref)
    settings = model.settings
    if settings is None or not settings.query_timezone:
        return ref
    if column.abstract_type not in _CONVERTIBLE_TYPES:
        return ref
    # A naive column means nothing until the model says which zone it was
    # written in, which is what ``defaultTimezone`` states. Without that,
    # the engine's own reading is left alone rather than guessed at. Read in
    # the zone it was written in, the SQL leaves it as it is (``InTimeZone``),
    # and a filter value with an offset is read in that zone.
    from_zone = settings.default_timezone if column.abstract_type is DataType.TIMESTAMP else None
    if column.abstract_type is DataType.TIMESTAMP and from_zone is None:
        return ref
    return InTimeZone(expr=ref, zone=settings.query_timezone, from_zone=from_zone)


def apply_query_timezone(expr: Expr, model: SemanticModel) -> Expr:
    """Read every timestamp column *expr* names in the model's query zone.

    ``make_column_expr`` converts a column the moment a dimension or filter
    names one, but an expression body reaches its columns by another road: a
    computed column and a measure expression are parsed from text, and the
    tokenizer resolves ``{[Object].[Column]}`` straight to a physical
    ``ColumnRef``. Without this pass those refs stayed in the warehouse's zone
    while the model's own dimensions moved to the query zone, so the same
    column meant two different instants depending on how it was reached - which
    is exactly the frame the leaf-attachment rule exists to make single.

    A node already converted is returned untouched rather than descended into,
    so applying this twice cannot wrap a column twice.
    """
    settings = model.settings
    if (settings is None or not settings.query_timezone) and _leg_zone.get() is None:
        return expr

    def rewrite(node: Expr) -> Expr | None:
        if isinstance(node, InTimeZone):
            return node
        if isinstance(node, NestedField):
            table, name = node.alias, node.field
        elif isinstance(node, ColumnRef) and node.table is not None:
            table, name = node.table, node.name
        else:
            return None
        obj = model.data_objects.get(table)
        if obj is None:
            return node
        column = next((c for c in obj.columns.values() if c.code == name), None)
        if column is None:
            return node
        return _in_query_timezone(node, column, model)

    return map_nodes(expr, rewrite)


@dataclass
class ResolvedField:
    """A resolved raw-mode field reference: ``DataObject.Column`` → physical column.

    Raw mode (``select.fields``) bypasses the semantic dimension/measure layer
    and projects physical columns directly. The ``alias`` defaults to the
    original ``"DataObject.Column"`` reference so result columns are
    self-describing.
    """

    object_name: str  # logical data object name (table alias)
    column_name: str  # logical column name
    source_column: str  # physical column name in the source table
    alias: str  # output column name (defaults to "object_name.column_name")


@dataclass
class ResolvedDimension:
    """A resolved dimension with its physical column reference."""

    name: str
    object_name: str
    column_name: str
    source_column: str
    grain: TimeGrain | None = None
    via: str | None = None  # Role-playing waypoint (data object the join must traverse)
    coalesce_alias: str | None = None  # Set when this dim is part of a coalesce group
    dimension: str = ""
    """The model dimension; ``name`` is its column's, which differs for the
    second grain of a dimension the query selects twice (``Date:month``)."""
    by_clock_time: bool = False
    """A member of a coalesce group another member of which is grouped by its
    clock time (:func:`coalesce_keeps_times_apart`): so is this one."""

    def __post_init__(self) -> None:
        if not self.dimension:
            self.dimension = self.name


def grain_column(dimension: str, grain: TimeGrain | None) -> str:
    """The column of *dimension* at *grain* when the query has it at another
    grain too: ``Order Date:month``, or ``Order Date:value`` for the column
    itself."""
    return f"{dimension}:{grain.value if grain else 'value'}"


def column_name(
    dimension: str, grain: TimeGrain | None, earlier: list[tuple[str, TimeGrain | None]]
) -> str:
    """The column a query names *dimension* at *grain* after the *earlier*
    (dimension, grain) entries: its own name, or :func:`grain_column` when one
    of them is the same dimension at another grain."""
    if any(d == dimension and g != grain for d, g in earlier):
        return grain_column(dimension, grain)
    return dimension


def dimension_reference(dim: ResolvedDimension) -> str:
    """*dim* as a query names it: ``Order Date:month``, not its column's name,
    which is no reference (``Order Date:value``) or, for the first of two
    grains, names the dimension at its declared grain."""
    return f"{dim.dimension}:{dim.grain.value}" if dim.grain else dim.dimension


@dataclass
class ResolvedMeasure:
    """A resolved measure with its aggregate expression."""

    name: str
    aggregation: str
    expression: Expr
    is_expression: bool = False
    default_value: str | int | float | bool | None = None
    component_measures: list[str] = field(default_factory=list)
    total: bool = False
    # Grain override fields
    grain_override: GrainOverride | None = None
    effective_grain: list[str] | None = None
    # Filter context fields
    filter_context: FilterContext | None = None
    # Cumulative metric fields
    is_cumulative: bool = False
    cumulative_measure: str | None = None
    cumulative_time_dimension: str | None = None
    cumulative_type: CumulativeAggType = CumulativeAggType.SUM
    cumulative_window: int | None = None
    cumulative_grain_to_date: GrainToDate | None = None
    cumulative_window_span: WindowSpan | None = None
    """A rolling window over a span of time, evaluated over the measure's rows
    (``span_window.py``) rather than over the per-period values."""
    cumulative_partition_by: list[str] = field(default_factory=list)
    # Period-over-period metric fields
    is_pop: bool = False
    pop_base_measure: str | None = None
    pop_time_dimension: str | None = None
    pop_grain: TimeGrain | None = None
    pop_offset: int = -1
    pop_offset_grain: TimeGrain | None = None
    pop_comparison: PeriodOverPeriodComparison | None = None
    # Window metric fields (rank / lag / lead / ntile / first_value / last_value)
    is_window: bool = False
    window_function: WindowFunctionKind | None = None
    window_base_measure: str | None = None
    window_time_dimension: str | None = None
    window_partition_by: list[str] = field(default_factory=list)
    window_offset: int | None = None
    window_buckets: int | None = None
    window_order_direction: str = "desc"
    window_default_value: str | int | float | bool | None = None
    window_frame_preceding: int | None = None
    """For an aggregating window metric, the rows before the current one its
    frame reads (``frame.preceding``)."""
    # A window over a reaggregate metric: computed after the reaggregate pass,
    # over its finished rows (``late_window``), not by the window pass.
    window_over_reaggregate: bool = False
    # Likewise a cumulative metric over a reaggregate metric.
    cumulative_over_reaggregate: bool = False
    # A formula over such a window keeps its expression here while its
    # ``expression`` is a placeholder for every pass before the late window
    # pass: a wrapper that rebuilds a column from the resolution (period-over-
    # period, totals) would otherwise read the unfinished reaggregate column.
    deferred_expression: Expr | None = None
    # Reaggregate metric fields: the measure is computed at the query grain plus
    # ``reaggregate_per``, then aggregated again by ``reaggregate_aggregation``
    is_reaggregate: bool = False
    reaggregate_measure: str | None = None
    reaggregate_per: list[str] = field(default_factory=list)
    reaggregate_aggregation: ReaggregateAggType | None = None
    # ``population: dimension``: every member of ``per`` is a group, and with
    # the query's dimensions a row of the query.
    reaggregate_members: bool = False

    @property
    def aggregate(self) -> Expr:
        """The aggregate itself, with any declared empty-set default peeled off.

        ``defaultValue`` presents as ``COALESCE(<aggregate>, <default>)``,
        which is what should be *projected* but not what should be taken
        apart: code reading an aggregate's arguments — a multi-field COUNT
        spread across CFL legs, a two-column statistic — would otherwise count
        the default as an argument, and did, producing a union leg that
        selected a bare ``0`` and an outer query that concatenated it.

        Anything inspecting the shape of the aggregate wants this; anything
        emitting the measure's value wants :attr:`expression`.
        """
        expr = self.expression
        if self.default_value is None:
            return expr
        if (
            isinstance(expr, FunctionCall)
            and expr.name.upper() == "COALESCE"
            and len(expr.args) == 2
        ):
            return expr.args[0]
        return expr

    def with_default(self, expr: Expr) -> Expr:
        """Re-apply the declared default around a rebuilt aggregate."""
        if self.default_value is None:
            return expr
        return FunctionCall(name="COALESCE", args=[expr, Literal(value=self.default_value)])

    @property
    def is_derived_metric(self) -> bool:
        """A metric that is only an expression over other measures.

        The boundary
        :func:`~orionbelt.compiler.metric_expansion.expand_metric_expression`
        recurses through: a derived metric has no wrapper of its own, so its
        placeholders have to be expanded in place. Cumulative, window,
        period-over-period and reaggregate metrics are computed by their wrapper
        and referenced by name instead.
        """
        return bool(self.component_measures) and not (
            self.is_cumulative or self.is_pop or self.is_window or self.is_reaggregate
        )


@dataclass
class ResolvedFilter:
    """A resolved filter with physical expression."""

    expression: Expr
    is_aggregate: bool = False
    referenced_fields: frozenset[str] = field(default_factory=frozenset)
    #: The ``(data object, column)`` a query ``where`` filter tests, when its
    #: subject is a dimension or a qualified column. ``None`` for static model
    #: filters, ``having`` and ``exists``: those are never a time filter that a
    #: cumulative or period-over-period look-back may read past.
    subject: tuple[str, str] | None = None
    #: A static model filter rather than one the query wrote. Static filters
    #: apply where relevant, so a union leg that cannot reach one skips it; a
    #: query filter such a leg cannot reach refuses the query.
    static: bool = False
    #: A static filter declared ``enforce: always``: never skipped, never
    #: dropped by a ``filterContext``; a query or leg that cannot apply it is
    #: refused.
    enforced: bool = False
    #: The anchored measures that read this filter inside a conformed fact's
    #: subquery (``conformed_filters``) rather than in the leg's WHERE.
    conformed_for: frozenset[str] = frozenset()
    #: The anchored measures computed without this filter: their anchor does
    #: not read it in the role the query names, nor their conformed facts. A
    #: union leg holding one of these or of ``conformed_for`` skips it and names
    #: its other measures (``FILTER_NOT_APPLIED``).
    unapplied_for: frozenset[str] = frozenset()
    #: What this filter reads on a conformed fact's side, where no conformed
    #: subquery applies it and no anchor's union part reads it: kept for the
    #: parts whose measures conform no fact, it is refused
    #: (``FILTER_ON_CONFORMED_OBJECT``) unless one of their plans applies it.
    unplaced_reads: frozenset[str] = frozenset()
    #: The roles each condition tests, as ``(data object, via)``, one entry
    #: per condition of :func:`~orionbelt.compiler.filter_resolution.conjuncts`,
    #: in that order; empty when the filter tests no role. Recorded as the
    #: filter is built, not found later by comparing expressions: ``Channel``
    #: and ``Purchase Channel`` render the same predicate, and a ``notblank``
    #: is two conditions.
    conjunct_roles: tuple[frozenset[tuple[str, str]], ...] = ()

    @property
    def waypoints(self) -> set[str]:
        """Every ``via`` this filter's conditions read their tables through."""
        return {via for roles in self.conjunct_roles for _, via in roles}

    def role_conditions(self) -> list[tuple[Expr, set[tuple[str, str]]]]:
        """Each condition the filter ANDs, with the roles it tests."""
        from orionbelt.compiler.filter_resolution import conjuncts

        parts = conjuncts(self.expression)
        if len(self.conjunct_roles) == len(parts):
            return [
                (part, set(roles)) for part, roles in zip(parts, self.conjunct_roles, strict=True)
            ]
        # No role, or an expression rewritten since: every condition keeps
        # every role, so none is applied where its role is not reached.
        every = {role for roles in self.conjunct_roles for role in roles}
        return [(part, set(every)) for part in parts]

    def conditions(self) -> list[tuple[Expr, set[str]]]:
        """Each condition the filter ANDs, with the ``via``s of the roles it
        tests: a union leg applies the conditions whose tables and waypoints
        it reaches."""
        return [(part, {via for _, via in roles}) for part, roles in self.role_conditions()]


@dataclass(frozen=True)
class ChildlessLeg:
    """Rows of *parent* without any *child* row, added beside the plan's own.

    Set when a WHERE on the many side of the measures' object could accept a
    parent row with no child rows (see ``QueryResolver._plan_rows_without_children``).
    *children* are the tables whose columns that WHERE reads as NULL for them.
    """

    parent: str
    child: str
    children: frozenset[str]


@dataclass
class ResolvedQuery:
    """Result of query resolution — ready for SQL planning."""

    dimensions: list[ResolvedDimension] = field(default_factory=list)
    measures: list[ResolvedMeasure] = field(default_factory=list)
    fields: list[ResolvedField] = field(default_factory=list)
    is_raw: bool = False
    distinct: bool = False
    base_object: str = ""
    required_objects: set[str] = field(default_factory=set)
    join_steps: list[JoinStep] = field(default_factory=list)
    where_filters: list[ResolvedFilter] = field(default_factory=list)
    having_filters: list[ResolvedFilter] = field(default_factory=list)
    order_by_exprs: list[tuple[Expr, bool, NullsPosition | None]] = field(default_factory=list)
    default_order: bool = False
    """``order_by_exprs`` is :meth:`default_order_by`, added under a limit,
    rollup or cube where the query has no ``orderBy``: the planner that
    returns a coalesce group as one column sorts by it there."""
    limit: int | None = None
    offset: int | None = None
    warnings: list[SemanticError] = field(default_factory=list)
    requires_cfl: bool = False
    dimension_roots: list[str] = field(default_factory=list)
    """A dimension-only query's roots, one CFL leg each, where several join its
    dimensions (``JoinGraph.minimal_roots``); empty otherwise."""
    measure_source_objects: set[str] = field(default_factory=set)
    metric_components: dict[str, ResolvedMeasure] = field(default_factory=dict)
    use_path_names: list[UsePathName] = field(default_factory=list)
    via_constraints: dict[str, Waypoint] = field(default_factory=dict)
    dimensions_exclude: bool = False
    allow_fan_out: bool = False
    """The query said its joins' row duplication is understood and intended.

    Carried from ``QueryObject.allowFanOut``; silences the fan-out warning for
    a measure mixing base-grain and replicated columns."""
    coalesce_aliases: set[str] = field(default_factory=set)
    grouping: Grouping | None = None
    fill: bool = False
    """Every period of the time-grained dimension is returned (``fill_wrap``)."""
    childless_legs: list[ChildlessLeg] = field(default_factory=list)
    """Parent rows without child rows that the WHERE accepts, added by the
    ``grain_dedup`` pass beside the plan's own (``LEFT JOIN`` semantics)."""
    dedup_measures: dict[str, str] = field(default_factory=dict)
    """Measures that must aggregate over deduplicated rows, mapped to the
    replicated data object they are sourced from.

    Populated after planning by
    :func:`~orionbelt.compiler.grain_dedup.detect_dedup_measures`; consumed by
    the ``grain_dedup`` compiler pass. Empty for every query whose measures all
    sit at (or below) the base object's grain."""

    dedup_components: dict[str, str] = field(default_factory=dict)
    """Metric *component* measures that must aggregate over deduplicated rows.

    Same mapping as :attr:`dedup_measures`, but for measures the query reaches
    only through a metric's expression. The planner inlines a component's
    aggregate into the metric column; the ``grain_dedup`` pass splits those back
    out so the deduplicated ones can be computed in their own CTE and the metric
    recomputed from the results."""

    dedup_grain_components: set[str] = field(default_factory=set)
    """Components of a metric the ``grain_dedup`` pass splits that are *not*
    deduplicated but carry a ``total`` or ``grain`` override.

    Once the metric is split, its components are read from the pass's CTEs,
    where a later wrapper cannot reach the fact tables to compute the override.
    The pass computes these at their own grain instead, over the plan's own
    rows, which a fact-side measure needs no deduplication of."""

    leg_dedup_targets: dict[str, str] = field(default_factory=dict)
    """Measures a multi-fact plan deduplicates inside its union, mapped to the
    replicated object they are sourced from.

    Resolution cannot see these: its join steps are the base object's, and the
    join that replicates lives inside one leg. The CFL planner finds them per
    leg, flags the first row of each object row per group there, and the outer
    aggregate reads its input only on flagged rows (see
    :func:`~orionbelt.compiler.cfl_projection.composite_aliases`)."""

    span_rows: dict[str, SpanRows] = field(default_factory=dict)
    """Span metrics (``windowSpan``) mapped to the rows their windows read.
    Also in :attr:`cumulative_sources`, which marks the metrics a pass adding
    rows has to evaluate; for these it range-joins the rows instead."""

    cumulative_sources: dict[str, str] = field(default_factory=dict)
    """Cumulative metrics the cumulative pass computes, mapped to the CTE its
    windows read: one row per group and period with the metric's base measure,
    over every period the window reads (past a time filter, too).

    ``fill`` evaluates an empty period's value from it, as the window would
    have, had the period had a row."""

    as_of_values: dict[str, str] = field(default_factory=dict)
    """Cumulative metrics evaluated as of one period (their time dimension not
    selected), mapped to the CTE holding their value: one row per group of the
    query, for every group with data in the periods it reads.

    A row a later pass adds (a ``population: dimension`` member) reads its
    value there."""

    composite_cte: str | None = None
    """Name of the UNION ALL composite CTE, when the plan actually built one.

    ``requires_cfl`` says a multi-fact plan was *asked for*; this says one was
    *produced* - the CFL planner delegates back to the star planner whenever the
    measures turn out to reach a single leg. A pass that has to reason about
    what its own CTE can select from wants this one."""

    projected_expressions: dict[str, Expr] = field(default_factory=dict)
    """Measures and metric components, mapped to the expression the plan
    projects them as.

    Set by whichever planner ran, and read by every pass that *re-projects* a
    measure's aggregate into a CTE of its own rather than passing its column
    through. Those passes cannot use the resolved expression: it names the fact
    table the measure was resolved against, and the plan may not select from it.

    The star planner records the anchored measures, whose aggregate reads a
    conformed ``GROUP BY`` subquery in place of the foreign fact; it leaves the
    rest out, since a plain star's CTE reuses the planner's own FROM and joins
    and the resolved expression is exactly right there. The CFL planner records
    *every* measure, because its outer query reads the composite CTE the union
    legs feed and none of the fact tables are in scope at all."""

    lookback_ctes: dict[str, tuple[list[Expr], str]] = field(default_factory=dict)
    """CTEs a pass built as SQL text, mapped to the time filters left out of a
    copy of them and that copy's name.

    Set by the period-over-period pass, read by the cumulative one: a look-back
    takes the time filters out of every ``WHERE`` it can see, and a CTE held as
    text has none it can see. Without its copy, a cumulative metric beside a
    period-over-period one read only the periods shown."""

    reaggregate_components: Select | None = None
    """The plain components of derived metrics over a reaggregate metric, at the
    query grain, taken from the plan before any other wrapper rewrites it.

    Set by the reaggregate components pass, read by the reaggregate pass, which
    runs after every other wrapper: by then the plan's FROM may be a CTE of
    theirs, where a component's aggregate over the fact tables binds to
    nothing."""

    fact_objects: set[str] = field(default_factory=set)
    """The facts the query's measures aggregate (``aggregated_facts``), an
    anchored measure's anchor and the facts it conforms among them: not a
    lookup they read through one, nor a table only their filters read. Each
    reads its own roles."""

    anchored_measures: dict[str, str] = field(default_factory=dict)
    """Measures whose expression is evaluated at a declared object's grain,
    mapped to that anchor object.

    Populated for measures carrying ``anchor:`` that actually read an
    independent fact, i.e. one the anchor cannot reach by joins. Consumed by the
    star planner, which conforms each such fact to the key it shares with the
    anchor and joins it on many-to-one. The conformed objects are deliberately
    absent from :attr:`measure_source_objects` and :attr:`required_objects`:
    they are subquery sources, not join requirements, and counting them would
    flip the query into a CFL plan whose ``UNION ALL`` is exactly what the
    anchor exists to avoid."""

    conformed_filters: dict[tuple[str, str], list[ResolvedFilter]] = field(default_factory=dict)
    """WHERE and static filters applied inside a conformed subquery, keyed by
    (anchored measure, conformed fact): a filter on that fact, or on what only
    it reaches, chooses the fact's rows before they are aggregated to the
    shared key. Kept as resolved filters so a ``filterContext`` can drop them
    as it drops the WHERE's. See :func:`conformed_reach`."""

    conformed_measure_filters: dict[tuple[str, str], list[Expr]] = field(default_factory=dict)
    """The anchored measure's own ``filters:`` on a conformed fact, applied in
    its subquery the same way. Part of the measure: no context drops them."""

    subquery_objects: set[str] = field(default_factory=set)
    leg_objects: set[str] = field(default_factory=set)
    """Every object the legs of a union of facts join, the hops included. Each
    leg plans its own joins, so they are known once the union is planned."""
    """Data objects read outside the outer FROM/JOIN chain.

    A correlated ``EXISTS`` body's own target, the hops its correlation path
    walked through, and anything a subquery filter reached through the join
    graph; and the objects of a query a wrapper plans in its own right, such
    as the periods a cumulative metric is evaluated as of. Deliberately absent
    from :attr:`required_objects` — none of them is in the outer FROM/JOIN
    chain — but the compiled SQL does read them, so the freshness cache has to
    key on them all the same."""

    late_window_inputs: set[str] = field(default_factory=set)
    """Measures and metrics included for a window over a reaggregate metric, or
    a formula reading one, that the query does not select: the window's base,
    the formula's other leaves. The late window pass reads their finished
    columns and leaves them out of the projection."""

    order_only_measures: set[str] = field(default_factory=set)
    """Measures and metrics the ``orderBy`` sorts by that the query does not
    select. Kept out of the plan; the ``order_only`` pass computes them over
    the query's dimensions and sorts the finished rows by them."""
    having_only_measures: set[str] = field(default_factory=set)
    """Measures auto-included by HAVING (not in ``select.measures``).

    Tracked so a future planner pass can optionally drop these from the
    final SELECT projection. Today they appear in output as an extra
    column, which keeps the SQL valid and the user gets a visual hint
    that the HAVING filter referenced an additional measure."""

    @property
    def member_rows(self) -> bool:
        """Whether a ``population: dimension`` metric adds its member groups
        to the query's rows: then a HAVING has to see the final rows."""
        return bool(self.dimensions) and any(
            m.reaggregate_members for m in [*self.measures, *self.metric_components.values()]
        )

    @property
    def dedup_targets(self) -> dict[str, str]:
        """Every measure the ``grain_dedup`` pass rewrites, component or not."""
        return {**self.dedup_measures, **self.dedup_components}

    @property
    def dedup_computed(self) -> set[str]:
        """Every measure whose value the ``grain_dedup`` pass computes: the
        deduplicated ones and :attr:`dedup_grain_components`. A wrapper that
        computes a total or grain override leaves these alone."""
        return set(self.dedup_targets) | self.dedup_grain_components

    def dimension_column(self, name: str) -> str:
        """The column the plan returns dimension *name* as: a coalesce group's
        alias for one of its members, where the plan stacks the facts and
        coalesces them (:attr:`composite_cte`); the dimension's own name
        otherwise, a star returning a group's members."""
        if self.composite_cte is not None:
            for d in self.dimensions:
                if d.name == name and d.coalesce_alias:
                    return d.coalesce_alias
        return name

    @property
    def dimension_columns(self) -> list[str]:
        """The columns the plan returns the dimensions as, in order, a
        coalesce group's alias once (:meth:`dimension_column`)."""
        return list(dict.fromkeys(self.dimension_column(d.name) for d in self.dimensions))

    def default_order_by(
        self, *, coalesced: bool = False
    ) -> list[tuple[Expr, bool, NullsPosition | None]]:
        """The ORDER BY of a query without one under a limit, rollup or cube:
        each dimension's column, ascending, the totals first under rollup or
        cube. *coalesced*, where the plan returns a coalesce group as one
        column, its alias; a star returns its members.
        """
        nulls = NullsPosition.FIRST if self.grouping is not None else None
        names = (
            d.coalesce_alias if coalesced and d.coalesce_alias else d.name for d in self.dimensions
        )
        return [(ColumnRef(name=name), False, nulls) for name in dict.fromkeys(names)]

    @property
    def fact_tables(self) -> list[str]:
        if self.measure_source_objects:
            return sorted(self.measure_source_objects)
        return [self.base_object] if self.base_object else []

    def _components_of(self, measure: ResolvedMeasure) -> list[ResolvedMeasure]:
        """Components a measure reads, following nested derived metrics.

        Imported lazily: ``metric_expansion`` needs ``ResolvedMeasure`` for its
        annotations, so importing it at module scope here would be a cycle.
        """
        from orionbelt.compiler.metric_expansion import metric_leaf_components

        return metric_leaf_components(measure, self.metric_components)

    @property
    def has_totals(self) -> bool:
        """Check if any measure (direct or metric component) uses total or grain override."""
        for m in self.measures:
            if m.total or m.grain_override is not None:
                return True
            for comp in self._components_of(m):
                if comp.total or comp.grain_override is not None:
                    return True
        return False

    @property
    def has_grain_overrides(self) -> bool:
        """Check if any measure (direct or metric component) uses grain override."""
        for m in self.measures:
            if m.grain_override is not None:
                return True
            for comp in self._components_of(m):
                if comp.grain_override is not None:
                    return True
        return False

    @property
    def has_filter_context(self) -> bool:
        """Check if any measure (direct or metric component) has a filter context.

        Components count for the same reason they do in :attr:`has_totals`: a
        metric inlines their aggregates, so a context declared on one is a
        context this query has to honour. ``filter_wrap`` isolates only the
        directly selected ones, which is why a metric over such a component is
        refused in ``compiler.passes`` rather than compiled - reporting False
        here instead would skip the pass and answer the query-filtered number
        under the unfiltered measure's name.
        """
        if any(m.filter_context is not None for m in self.measures):
            return True
        # Every component, not only the leaves a metric inlines:
        # ``metric_leaf_components`` stops at a cumulative / window /
        # period-over-period metric, because that one is computed by its own
        # wrapper rather than substituted into the formula. Its *base measure*
        # is still a measure this query has to compute, and a context declared
        # on it is still one to honour - a derived metric over a window metric
        # over a filter-contexted measure hid one exactly there, and the
        # window's CTE was built under the query's WHERE.
        return any(c.filter_context is not None for c in self.metric_components.values())

    @property
    def has_cumulative(self) -> bool:
        """Check if any selected metric is cumulative, for the cumulative pass:
        one over a reaggregate metric is the late window pass's."""
        return any(m.is_cumulative and not m.cumulative_over_reaggregate for m in self.measures)

    @property
    def has_pop(self) -> bool:
        """Check if any selected metric is period-over-period."""
        return any(m.is_pop for m in self.measures)

    @property
    def has_window(self) -> bool:
        """Check if any selected metric is a window (rank/lag/lead/ntile/...)."""
        return any(m.is_window for m in self.measures)

    @property
    def has_reaggregate(self) -> bool:
        """Whether a reaggregate metric is selected or read through a derived one."""
        return any(m.is_reaggregate for m in self.measures) or any(
            c.is_reaggregate for c in self.metric_components.values()
        )


@dataclass
class _ResolutionContext:
    """Mutable state accumulated during query resolution."""

    model: SemanticModel
    errors: list[SemanticError] = field(default_factory=list)
    global_columns: dict[str, tuple[str, str]] = field(default_factory=dict)
    result: ResolvedQuery = field(default_factory=ResolvedQuery)
    joined_objects: set[str] = field(default_factory=set)
    graph: JoinGraph | None = None
    # Dialect-aware qualifier used by the EXISTS filter operator to render
    # its correlated subquery's FROM clause. ``None`` falls back to
    # ``obj.qualified_code`` (unquoted ``database.schema.code``), which is
    # only safe for engines that tolerate unquoted three-part identifiers
    # (e.g. DuckDB) — production code paths thread the dialect's
    # ``format_table_ref``.
    qualify_table: Callable[[DataObject], str] | None = None
    #: Per anchored measure, :func:`conformed_reach`: the objects a filter may
    #: read to be applied inside that measure's conformed subqueries.
    conformed_reach: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    #: Per data object, the ``via`` of each selected role on it and the
    #: dimensions selecting it: two are two roles of one object, which a plan
    #: with one fact cannot read at once (``_refuse_selected_roles``).
    selected_roles: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    #: The model's static filters, as resolved: a query filter repeating one
    #: is kept in its place, and holds wherever the static one would.
    static_filters: list[ResolvedFilter] = field(default_factory=list)

    def as_static(self, wf: ResolvedFilter) -> ResolvedFilter:
        """The model's static filter *wf* repeats, else *wf*: the whole
        filter, or one of its conditions, as that condition (a ``notblank`` is
        two, and a query's AND group may hold one). Of two alike, the enforced
        one, whichever the model lists first: it holds wherever either would.
        A role filter repeats none: it reads its table in the role it names."""
        if wf.static or wf.conjunct_roles:
            return wf
        alike = [
            replace(sf, expression=wf.expression)
            for sf in self.static_filters
            if wf.expression == sf.expression
            or wf.expression in filter_resolution.conjuncts(sf.expression)
        ]
        return max(alike, key=lambda sf: sf.enforced, default=wf)

    def read_by_conforming(self, name: str) -> bool:
        """Whether *name* is reached only through a fact an anchored measure
        conforms: a filter on it is applied inside that fact's subquery."""
        return any(
            name in objects for facts in self.conformed_reach.values() for objects in facts.values()
        )

    def conformed_role(self, name: str, via: Waypoint | None = None) -> Waypoint | None:
        """The waypoint a filter on *name* is read through, if only a conformed
        fact reaches it: its own *via*, else how the query enters *name* (a
        role it names, or a path to it). The filter is then on that fact's
        side, whether or not the base reaches *name* by a way of its own."""
        way = via or self.result.via_constraints.get(name)
        if isinstance(way, str):
            return way if self.read_by_conforming(way) else None
        if isinstance(way, frozenset) and not isinstance(way, Roles):
            return self._conformed_path_sources(name, way)
        return None

    def _conformed_path_sources(self, name: str, sources: frozenset[str]) -> frozenset[str] | None:
        """Of paths named to *name* from several *sources*, those conformed
        facts read it through: the ones each conformed subquery's routes keep
        (``subquery_routes``), so neither a source's name nor a path a plan
        drops decides. Each fact reads its own; two one fact takes are its
        tie, which its plan refuses. ``None`` where no conformed fact takes
        any: an unrelated path changes nothing."""
        graph = JoinGraph.of(self.model, use_path_names=self.result.use_path_names or None)
        facts = {fact for reach in self.conformed_reach.values() for fact in reach}
        taken: set[str] = set()
        for fact in sorted(facts):
            way = subquery_routes(self.result, graph, fact).ways.get(name)
            taken |= _sources(way) & sources
        return frozenset(taken) or None

    def _base_path_sources(self, sources: frozenset[str]) -> set[str]:
        """Of *sources*, those the base reads by its own plan: what it reaches
        on its own once the paths it does not take are dropped
        (``JoinGraph.planned_from``), never through a conformed fact."""
        base = self.result.base_object
        if not base:
            return set()
        graph = JoinGraph.of(self.model, use_path_names=self.result.use_path_names or None)
        plan, _ = graph.planned_from({base}, self.result.via_constraints)
        facts = {fact for reach in self.conformed_reach.values() for fact in reach}
        return set(sources & (plan.descendants(base) | plan.own_reach(base, avoid=facts)))

    def conformed_alone(self, name: str, via: Waypoint | None = None) -> bool:
        """Whether a filter on *name* (through *via*) is read only in conformed
        facts' roles (``conformed_role``): with paths named from several
        objects, the base reads none of them. Then the base does not join
        *name* for it; otherwise it applies the filter too, in its own."""
        if self.conformed_role(name, via) is None:
            return False
        way = via or self.result.via_constraints.get(name)
        if isinstance(way, frozenset) and not isinstance(way, Roles):
            named = frozenset(way | _sources(self.result.via_constraints.get(name)))
            return not self._base_path_sources(named)
        return True

    def subquerys_role(self, name: str, way: Waypoint | None) -> bool:
        """Whether *way* into *name* is a conformed fact's alone
        (``conformed_alone``), and the query does not select *name* that way.
        A selected role is the base's too: it shows *name* so."""
        if isinstance(way, str):
            return self.conformed_alone(name, way) and way not in self.selected_roles.get(name, {})
        if isinstance(way, frozenset) and not isinstance(way, Roles):
            return self.conformed_alone(name, way)
        return False

    def base_ways(self) -> dict[str, Waypoint] | None:
        """How the plan from the base enters each object: ``via_constraints``
        but for a role only a conformed fact reaches, which is how that fact's
        subquery reads the object, not how the query's own fields do."""
        return {
            name: way
            for name, way in self.result.via_constraints.items()
            if not self.subquerys_role(name, way)
        } or None

    def join(self, steps: list[JoinStep]) -> None:
        """Add *steps* to the query's joins, for the objects not joined yet."""
        for step in steps:
            if step.reached not in self.joined_objects:
                self.result.join_steps.append(step)
                self.joined_objects.add(step.reached)
                self.result.required_objects.add(step.reached)


def _resolve_effective_grain(
    grain: GrainOverride, query_dims: list[ResolvedDimension]
) -> list[str]:
    """The columns a measure's grain override groups by.

    The override names model dimensions, and a dimension the query selects at
    two grains is two columns: excluding it excludes both, keeping or
    including it keeps both. A name the query does not select stays as it is,
    for the caller to refuse.
    """

    def columns(names: list[str]) -> list[str]:
        out: list[str] = []
        for name in names:
            out.extend([d.name for d in query_dims if d.dimension == name] or [name])
        return out

    if grain.mode == GrainMode.FIXED:
        if grain.keep_only:
            return [d.name for d in query_dims if d.dimension in grain.keep_only]
        return columns(grain.include)
    # RELATIVE mode
    result = [d.name for d in query_dims if d.dimension not in grain.exclude]
    result.extend(c for c in columns(grain.include) if c not in result)
    return result


def _extension_reach(graph: JoinGraph, obj: str) -> set[str]:
    """*obj*, its one-to-one extensions (the return of each shipment) and what
    they join forwards, not through a many-to-many join, which repeats its
    rows (``JoinGraph.own_reach``), by the routes a plan from *obj* takes:
    not a named path that plan drops, which it cannot join through."""
    plan, _ = graph.planned_from({obj}, {})
    return plan.own_reach(obj, one_each=True)


class QueryResolver:
    """Resolves a QueryObject + SemanticModel into a ResolvedQuery."""

    def resolve(
        self,
        query: QueryObject,
        model: SemanticModel,
        qualify_table: Callable[[DataObject], str] | None = None,
    ) -> ResolvedQuery:
        ctx = _ResolutionContext(
            model=model,
            result=ResolvedQuery(
                limit=query.limit,
                offset=query.offset,
                use_path_names=list(query.use_path_names),
                allow_fan_out=query.allow_fan_out,
                is_raw=query.select.is_raw,
                distinct=query.select.distinct,
                grouping=query.grouping,
                fill=query.fill,
            ),
            qualify_table=qualify_table,
        )

        # Build global column lookup: col_name → (object_name, source_column)
        for obj_name, obj in model.data_objects.items():
            for col_name, col_obj in obj.columns.items():
                ctx.global_columns[col_name] = (obj_name, col_obj.code)

        if query.select.is_raw:
            # Raw mode: project physical columns, no aggregation.
            for ref in query.select.fields:
                self._resolve_raw_field(ctx, ref)
        else:
            # Aggregate mode (default).
            # 1. Resolve dimensions (string or coalesce group).
            # Coalesce groups expand into their constituent dimensions, each
            # tagged with the same coalesce_alias so the CFL outer wrapper can
            # emit COALESCE(d1, d2, ...) AS <alias>.
            for dim_entry in query.select.dimensions:
                if isinstance(dim_entry, CoalesceDimension):
                    self._resolve_coalesce_dimension(ctx, dim_entry, ctx.result.coalesce_aliases)
                else:
                    self._append_resolved_dimension(ctx, dim_entry)

            # 2. Resolve measures and track their source objects
            selected_measures: set[str] = set()
            for measure_name in query.select.measures:
                # A measure or metric named twice is one column named twice.
                if measure_name in selected_measures:
                    ctx.errors.append(
                        SemanticError(
                            code="DUPLICATE_MEASURE",
                            message=f"'{measure_name}' is selected twice; list each measure once",
                            path="select.measures",
                        )
                    )
                    continue
                selected_measures.add(measure_name)
                resolved_meas = self._resolve_measure(ctx, measure_name)
                if resolved_meas:
                    ctx.result.measures.append(resolved_meas)
                    source_objs = self._get_measure_source_objects(ctx, measure_name)
                    ctx.result.measure_source_objects.update(source_objs)
                    ctx.result.required_objects.update(source_objs)
                    ctx.result.required_objects.update(
                        self._get_measure_join_objects(ctx, measure_name)
                    )

            # 2.5. Auto-include measures referenced by HAVING but not by SELECT.
            # Without this, codegen emits a HAVING clause that references an
            # alias for a column the SELECT doesn't project — every database
            # rejects the SQL with a "must appear in GROUP BY" binder error.
            # Routing this through the regular measure-resolution path also
            # updates ``measure_source_objects`` so the multi-fact CFL trigger
            # below sees the HAVING-only measure's source.
            existing_measure_names = {m.name for m in ctx.result.measures}
            for ref in self._collect_having_measure_refs(query, model):
                if ref in existing_measure_names:
                    continue
                resolved_meas = self._resolve_measure(ctx, ref)
                if resolved_meas is None:
                    continue
                ctx.result.measures.append(resolved_meas)
                ctx.result.having_only_measures.add(ref)
                existing_measure_names.add(ref)
                source_objs = self._get_measure_source_objects(ctx, ref)
                ctx.result.measure_source_objects.update(source_objs)
                ctx.result.required_objects.update(source_objs)
                ctx.result.required_objects.update(self._get_measure_join_objects(ctx, ref))

            # 2.6. A window over a reaggregate metric, and a formula reading one,
            # is computed after the reaggregate pass from finished columns; the
            # ones not selected are included here and dropped from the output
            # by that pass (``late_window``).
            self._include_late_window_inputs(ctx)

        # 3. Determine base object (the one with most joins / most measures).
        # WHERE filters are resolved much later, so the objects they reference
        # are collected up front — the base has to be able to reach them, or
        # the filter is silently dropped as unreachable further down.
        filter_waypoints: dict[str, dict[str, list[str]]] = {}
        where_filter_fields = self._collect_where_filter_objects(query, model, filter_waypoints)
        where_filter_objects = set(where_filter_fields)
        self._route_filtered_roles(ctx, filter_waypoints)
        self._use_path_names_as_waypoints(ctx, query)
        ctx.result.base_object = self._select_base_object(ctx, where_filter_objects)
        if ctx.result.base_object:
            ctx.result.required_objects.add(ctx.result.base_object)

        # An anchored measure pins the base, which bypasses the re-anchoring that
        # normally makes a filter's data object reachable. A predicate on a fact
        # the anchor only reaches by conforming chooses that fact's rows, so it
        # is applied inside the fact's conformed subquery, before the rows are
        # aggregated to the shared key (``_push_filters_into_conformed_facts``).
        # Recorded here, before the filters are resolved, so resolving one does
        # not try to join such an object from the base.
        for name in ctx.result.anchored_measures:
            anchored = model.effective_measures.get(name)
            if anchored is not None:
                ctx.conformed_reach[name] = conformed_reach(
                    model, anchored, ctx.result.use_path_names
                )
                ctx.result.fact_objects.update(
                    ctx.conformed_reach[name], {ctx.result.anchored_measures[name]}
                )
        fact_graph = JoinGraph.of(model, use_path_names=ctx.result.use_path_names or None)
        for resolved_measure in ctx.result.measures:
            ctx.result.fact_objects |= aggregated_facts(model, fact_graph, resolved_measure.name)
        self._warn_repeated_conformed_terms(ctx)

        # Detect multi-fact: CFL is needed only when measure source objects
        # span multiple independent fact tables.
        if len(ctx.result.measure_source_objects) > 1:
            graph = JoinGraph.of(model, use_path_names=query.use_path_names or None)
            base = ctx.result.base_object
            values = self._value_sources(ctx)
            # An object only a measure's condition reads, a one-to-one
            # extension of the base (the return of each shipment), is read at
            # the base's grain: no fact of its own.
            reachable = graph.descendants(base) | (_extension_reach(graph, base) - values)
            # A measure source the base is a one-to-one extension of (the
            # shipments, under a base on their returns) has rows the base has
            # not: a star on the returns lost a shipment without a return and
            # counted a return without a shipment. Each is a fact of its own.
            peers = {
                source
                for source in values - {base}
                if base in _extension_reach(graph, source) - graph.descendants(source)
            }
            unreachable = (ctx.result.measure_source_objects - reachable - {base}) | peers
            if unreachable:
                ctx.result.requires_cfl = True
        # An anchored measure runs on its anchor's own rows, so two anchors are
        # two grains, which one FROM cannot hold: the star rooted at the busier
        # one repeated the other's rows and joined its conformed facts on a table
        # it had not joined yet. Each anchor gets a leg of its own; the union
        # planner keys legs by anchor.
        if len(set(ctx.result.anchored_measures.values())) > 1:
            ctx.result.requires_cfl = True
        self._check_delegated_measure_roots(ctx)

        # Dimension-only queries: when dimensions span independent branches,
        # join through intermediate bridge/fact tables. Where several roots
        # join them (orders and returns both reaching customers and products),
        # each holds its own combinations, and picking one by name answered
        # "ordered pairs" or "returned pairs" depending on what the facts were
        # called. CFL takes a leg from each root and the union of what they
        # hold. With one root, add the intermediate tables from the join steps
        # to required_objects so the star schema planner includes them.
        if not ctx.result.measure_source_objects and ctx.result.dimensions:
            dim_objects = {d.object_name for d in ctx.result.dimensions}
            if not dim_objects <= {ctx.result.base_object}:
                graph = JoinGraph.of(model, use_path_names=query.use_path_names or None)
                # Each leg has to reach a role dimension's waypoint, the objects
                # a computed dimension reads and those the WHERE names, or it
                # would answer without them.
                vias = {d.via for d in ctx.result.dimensions if d.via}
                computed = {
                    obj
                    for d in ctx.result.dimensions
                    for obj in model.column_reference_objects(d.object_name, d.column_name)
                }
                leg_objects = dim_objects | vias | computed | where_filter_objects
                roots = graph.minimal_roots(leg_objects)
                if len(roots) > 1:
                    ctx.result.requires_cfl = True
                    ctx.result.dimension_roots = roots
                    # Every leg's tables are read, and the result cache is
                    # invalidated by the tables in ``required_objects``.
                    for root in roots:
                        ctx.result.required_objects.add(root)
                        for step in graph.find_join_path(
                            {root},
                            leg_objects,
                            via_constraints=ctx.result.via_constraints or None,
                        ):
                            ctx.result.required_objects.add(step.from_object)
                            ctx.result.required_objects.add(step.to_object)
                else:
                    steps = graph.find_join_path(
                        {ctx.result.base_object},
                        dim_objects,
                        via_constraints=ctx.result.via_constraints or None,
                    )
                    for step in steps:
                        ctx.result.required_objects.add(step.from_object)
                        ctx.result.required_objects.add(step.to_object)

        # Raw mode: detect multi-fact (fields span objects unreachable from
        # the base via directed joins). The pipeline rejects this case for
        # now — raw CFL is a planned follow-up.
        if ctx.result.is_raw and ctx.result.base_object:
            field_objects = {f.object_name for f in ctx.result.fields}
            if len(field_objects) > 1:
                graph = JoinGraph.of(model, use_path_names=query.use_path_names or None)
                reachable = graph.descendants(ctx.result.base_object)
                unreachable = field_objects - reachable - {ctx.result.base_object}
                if unreachable:
                    ctx.result.requires_cfl = True

        # Validate dimensionsExclude constraints
        if query.dimensions_exclude:
            if query.select.measures:
                ctx.errors.append(
                    SemanticError(
                        code="DIMENSIONS_EXCLUDE_WITH_MEASURES",
                        message="dimensionsExclude cannot be combined with measures",
                        path="select",
                    )
                )
            elif len(ctx.result.dimensions) < 2:
                ctx.errors.append(
                    SemanticError(
                        code="DIMENSIONS_EXCLUDE_INSUFFICIENT",
                        message="dimensionsExclude requires at least 2 dimensions",
                        path="select.dimensions",
                    )
                )
            else:
                ctx.result.dimensions_exclude = True

        # Every object this *query* names, including the ones only a predicate
        # does. A WHERE filter is resolved much later, so a guard reading
        # ``required_objects`` alone sees none of them - and a filter is exactly
        # how a nested object reaches a query that projects nothing from it.
        #
        # A static model filter is deliberately not counted. It is a property of
        # the model rather than of the query, and one naming an object this plan
        # cannot reach is documented as skipped rather than fatal
        # (``test_unreachable_filter_silently_ignored``). Counting them made a
        # single nested static filter refuse every multi-fact query in the
        # model, including the ones that never go near it.
        self._reject_unsupported_nested_shapes(
            ctx, ctx.result.required_objects | where_filter_objects
        )

        # 4. Validate usePathNames before building join graph
        self._validate_use_path_names(ctx, query.use_path_names)

        self._refuse_selected_roles(ctx)

        # 5. Resolve join paths: one plan for every object the query names,
        # selected or filtered. Each is reached from the nearest of them
        # (``JoinGraph.find_join_path``), so the same filters in another order
        # join the same way and return the same rows.
        ctx.graph = JoinGraph.of(model, use_path_names=query.use_path_names or None)
        filtered = self._filter_objects_to_plan(ctx, where_filter_fields)
        planned = ctx.result.required_objects | filtered
        if ctx.result.base_object and len(planned) > 1:
            ambiguous: dict[str, list[list[str]]] = {}
            ctx.result.join_steps = ctx.graph.find_join_path(
                {ctx.result.base_object},
                planned,
                via_constraints=ctx.base_ways(),
                ambiguous=ambiguous,
            )
            # What a filter joins is read, as a selected field's object is.
            ctx.result.required_objects |= filtered & {
                step.reached for step in ctx.result.join_steps
            }
            # A dimension the query reaches by two equally close routes is two
            # different roles of one data object, and they select different
            # rows. Refused rather than picked — the same stance the filter
            # path takes, since a projected dimension is no more guessable.
            for object_name, routes in sorted(ambiguous.items()):
                way = ctx.result.via_constraints.get(object_name)
                if isinstance(way, frozenset) and len(ctx.selected_roles.get(object_name, {})) > 1:
                    continue  # two selected roles: refused by _refuse_selected_roles
                if isinstance(way, frozenset):
                    # Paths named to it from several objects the query reaches.
                    ctx.errors.append(
                        SemanticError(
                            code="AMBIGUOUS_JOIN_PATH",
                            message=(
                                f"usePathNames names a path to '{object_name}' from "
                                f"{' and '.join(repr(s) for s in sorted(way))}, and this "
                                f"query reaches more than one of them. It joins "
                                f"'{object_name}' once, so it reaches it one way only."
                            ),
                            path="usePathNames",
                            hint=(
                                "Name one path to each data object the query reaches, or "
                                "declare each role as a dimension with 'via' and 'pathName'."
                            ),
                        )
                    )
                    continue
                if object_name in filtered and not any(
                    dim.object_name == object_name for dim in ctx.result.dimensions
                ):
                    ctx.errors.append(
                        filter_resolution.ambiguous_filter_object(
                            where_filter_fields[object_name], object_name, routes
                        )
                    )
                    continue
                names = (
                    ", ".join(
                        f"'{dim.name}'"
                        for dim in ctx.result.dimensions
                        if dim.object_name == object_name
                    )
                    or f"'{object_name}'"
                )
                ctx.errors.append(
                    SemanticError(
                        code="AMBIGUOUS_JOIN_PATH",
                        message=(
                            f"{names} is on '{object_name}', which this query reaches "
                            f"equally well by more than one route "
                            f"({', '.join(f'via {path[-2]!r}' for path in routes)}). "
                            f"Those are different roles of the same data object and "
                            f"they select different rows."
                        ),
                        path="select.dimensions",
                        hint=(
                            "Say which one is meant: declare a data object per role "
                            "over the same table and select from that, or give the "
                            "dimension a 'via:' waypoint naming the object the join "
                            "must traverse."
                        ),
                    )
                )

        # Build set of all objects present in the query's join graph
        if ctx.result.base_object:
            ctx.joined_objects.add(ctx.result.base_object)
        for step in ctx.result.join_steps:
            ctx.joined_objects.add(step.reached)
        # A plan made around a refused tie follows the object names; its roles
        # say nothing more.
        if ctx.result.base_object and not ctx.result.requires_cfl and not ctx.errors:
            self._refuse_roles_not_followed(ctx)

        # Detect required objects that the star-schema planner cannot reach.
        # Many-to-one joins are forward-only (reverse traversal would inflate
        # the base table), so a required object that's only reachable via a
        # reverse m-to-1 hop is unreachable.  Raise a clear error rather than
        # silently producing wrong SQL.  CFL legs are validated separately.
        if ctx.result.base_object and not ctx.result.requires_cfl:
            unreachable = ctx.result.required_objects - ctx.joined_objects
            for unreachable_name in sorted(unreachable):
                ctx.errors.append(
                    SemanticError(
                        code="UNREACHABLE_REQUIRED_OBJECT",
                        message=(
                            f"Data object '{unreachable_name}' is required by the query but "
                            f"cannot be reached from base '{ctx.result.base_object}' via "
                            f"directed joins. Many-to-one joins are forward-only; reverse "
                            f"traversal would inflate row counts. Add an explicit join from "
                            f"'{ctx.result.base_object}' (or an intermediate object) to "
                            f"'{unreachable_name}', or split the query so each fact is "
                            f"queried independently."
                        ),
                        path="select",
                    )
                )

        # 5b. Inject static model filters — always applied as WHERE conditions
        after_join = _after_join.get()
        static_filters = [mf for mf in model.filters if mf.data_object not in after_join]
        filter_resolution.join_static_filter_objects(ctx, static_filters)
        for mf in static_filters:
            static_filter = self._resolve_static_filter(ctx, mf)
            if static_filter:
                ctx.result.where_filters.append(static_filter)
                ctx.static_filters.append(static_filter)
        static_exprs = [sf.expression for sf in ctx.static_filters]

        # 6. Classify filters — a query-time duplicate of a static filter is
        # not added twice, but the one kept now carries the query's demand: a
        # static filter may be skipped where irrelevant, a query filter may not.
        for qfi in query.where:
            resolved_filter = self._resolve_filter_item(ctx, qfi, is_having=False)
            if not resolved_filter:
                continue
            # A role filter is kept beside an identical static one, whose copy
            # reads the table in whatever role the plan joined it, and so is
            # one a conformed subquery applies: it leaves the base's rows to
            # the static filter.
            if (
                resolved_filter.expression not in static_exprs
                or resolved_filter.conjunct_roles
                or any(map(ctx.conformed_role, filter_tables(resolved_filter.expression)))
            ):
                ctx.result.where_filters.append(resolved_filter)
                continue
            ctx.result.where_filters = [
                replace(wf, static=False)
                if wf.static and wf.expression == resolved_filter.expression
                else wf
                for wf in ctx.result.where_filters
            ]

        for qfi in query.having:
            resolved_filter = self._resolve_filter_item(ctx, qfi, is_having=True)
            if resolved_filter:
                ctx.result.having_filters.append(resolved_filter)

        self._push_filters_into_conformed_facts(ctx)
        ctx.result.subquery_objects |= conformed_reads(ctx.result, model)
        self._plan_rows_without_children(ctx)

        # 7. Resolve order by — a dimension or measure in SELECT, or a measure
        # or metric the query does not select.
        select_count = (
            len(ctx.result.dimensions) + len(ctx.result.measures) + len(ctx.result.fields)
        )
        selected = {d.name for d in ctx.result.dimensions} | {m.name for m in ctx.result.measures}
        for ob in query.order_by:
            if self._order_only(ctx, ob.field, selected):
                continue
            expr = self._resolve_order_by_field(ctx, ob.field, select_count)
            if expr:
                ctx.result.order_by_exprs.append((expr, ob.direction == "desc", ob.nulls))

        # 8. ROLLUP / CUBE: backfill NULLS FIRST on any explicit ORDER BY entry
        # that didn't specify a NULLs position. Subtotal and grand-total rows
        # carry NULLs in the rolled-up group-by columns, and BI tools expect
        # those totals at the top of the result — not interleaved with details.
        if ctx.result.grouping is not None and ctx.result.order_by_exprs:
            ctx.result.order_by_exprs = [
                (expr, desc, NullsPosition.FIRST if nulls is None else nulls)
                for expr, desc, nulls in ctx.result.order_by_exprs
            ]

        # 9. Auto-order — when no explicit ORDER BY, append ORDER BY over all
        # SELECT dimensions (or raw fields) under two conditions:
        #   (a) LIMIT is set: cache hashes on compiled SQL; without ORDER BY
        #       ``LIMIT N`` returns any N rows, freezing one arbitrary slice.
        #   (b) ROLLUP / CUBE: subtotal layout is otherwise unpredictable.
        # ROLLUP / CUBE defaults to NULLS FIRST (totals at the top).
        # Aggregate-only queries (no dims, no fields) are already single-row
        # deterministic — skip.
        needs_auto_order = not ctx.result.order_by_exprs and (
            ctx.result.limit is not None or ctx.result.grouping is not None
        )
        if needs_auto_order:
            nulls_default = NullsPosition.FIRST if ctx.result.grouping is not None else None
            if ctx.result.is_raw and ctx.result.fields:
                for f in ctx.result.fields:
                    ctx.result.order_by_exprs.append(
                        (ColumnRef(name=f.alias), False, nulls_default)
                    )
            elif ctx.result.dimensions:
                # Whether a coalesce group is one column is the plan's to say:
                # a CFL query can still be planned as a star.
                ctx.result.order_by_exprs = ctx.result.default_order_by()
                ctx.result.default_order = True

        if query.fill:
            self._check_fill(ctx, query)

        if ctx.errors:
            raise ResolutionError(ctx.errors)

        selected = {d.name for d in ctx.result.dimensions}
        # A cumulative metric only sorted by reads asOf too (``order_only``).
        sorted_cumulative = any(
            (metric := model.metrics.get(name)) is not None
            and metric.type == MetricType.CUMULATIVE
            and metric.time_dimension not in selected
            for name in ctx.result.order_only_measures
        )
        if (
            query.as_of is not None
            and not sorted_cumulative
            and not any(
                m.is_cumulative and m.cumulative_time_dimension not in selected
                for m in ctx.result.measures
            )
        ):
            ctx.result.warnings.append(
                warning(
                    code=WarningCode.CUMULATIVE_CONSTRAINT_VIOLATED,
                    message=(
                        f"asOf {query.as_of.isoformat()} has no effect: it applies to a "
                        f"cumulative metric whose timeDimension the query does not select, "
                        f"and this query has none."
                    ),
                    hint=(
                        "Drop asOf, or drop the time dimension to evaluate the cumulative "
                        "metrics as of that date."
                    ),
                    context={"asOf": query.as_of.isoformat()},
                )
            )

        return ctx.result

    # -- raw mode fields -----------------------------------------------------

    def _resolve_raw_field(self, ctx: _ResolutionContext, ref: str) -> None:
        """Resolve a ``DataObject.Column`` reference for raw-mode projection.

        Errors are accumulated in the resolution context (raised at the end).
        """
        raw_resolution.resolve_raw_field(self, ctx, ref)

    # -- dimensions ----------------------------------------------------------

    def _append_resolved_dimension(
        self,
        ctx: _ResolutionContext,
        dim_str: str,
        coalesce_alias: str | None = None,
    ) -> ResolvedDimension | None:
        """Resolve a single dimension string and append it to the result."""
        try:
            dim_ref = DimensionRef.parse(dim_str)
        except ValueError:
            # Pydantic's "'day_of_week' is not a valid TimeGrain" escaped as an
            # untyped error, naming neither the entry nor the grains there are.
            grain = dim_str.rsplit(":", 1)[1]
            ctx.errors.append(
                SemanticError(
                    code="INVALID_TIME_GRAIN",
                    message=(
                        f"Unknown time grain '{grain}' in '{dim_str}'; use one of "
                        f"{', '.join(g.value for g in TimeGrain)}"
                    ),
                    path="select.dimensions",
                )
            )
            return None
        resolved_dim = self._resolve_dimension(ctx, dim_ref)
        if resolved_dim is None:
            return None
        dim_def = ctx.model.dimensions.get(dim_ref.name)
        if dim_def and dim_def.via:
            resolved_dim.via = dim_def.via
            ctx.result.required_objects.add(dim_def.via)
            roles = ctx.selected_roles.setdefault(resolved_dim.object_name, {})
            roles.setdefault(dim_def.via, []).append(dim_ref.name)
            # Several roles selected (a query over several facts, each its
            # own): each plan takes the one it reaches, not the one selected
            # last (``JoinGraph.find_join_path``).
            vias = sorted(roles)
            ctx.result.via_constraints[resolved_dim.object_name] = (
                vias[0] if len(vias) == 1 else Roles(vias)
            )
        if coalesce_alias is not None:
            resolved_dim.coalesce_alias = coalesce_alias
        else:
            # The same dimension at the same grain twice is one column named
            # twice: a client reading the result by name sees only one of them.
            earlier = next(
                (
                    d
                    for d in ctx.result.dimensions
                    if d.coalesce_alias is None
                    and (d.dimension, d.grain) == (resolved_dim.dimension, resolved_dim.grain)
                ),
                None,
            )
            if earlier is not None:
                ctx.errors.append(
                    SemanticError(
                        code="DUPLICATE_DIMENSION",
                        message=(
                            f"'{dim_str}' selects the same column as "
                            f"'{dimension_reference(earlier)}'; list each dimension once"
                        ),
                        path="select.dimensions",
                    )
                )
                return None
            # The same dimension at a second grain: a column of its own, or
            # every wrapper joining and grouping by name reads the first twice.
            resolved_dim.name = column_name(
                resolved_dim.dimension,
                resolved_dim.grain,
                [(d.dimension, d.grain) for d in ctx.result.dimensions if d.coalesce_alias is None],
            )
        ctx.result.dimensions.append(resolved_dim)
        ctx.result.required_objects.add(resolved_dim.object_name)
        # A computed column may read a column of another data object, which the
        # plan then has to join — the expression is inlined into the SELECT list
        # and would otherwise name an alias nothing in the FROM chain binds.
        ctx.result.required_objects.update(
            ctx.model.column_reference_objects(resolved_dim.object_name, resolved_dim.column_name)
        )
        return resolved_dim

    def _resolve_coalesce_dimension(
        self,
        ctx: _ResolutionContext,
        coalesce: CoalesceDimension,
        seen_aliases: set[str],
    ) -> None:
        """Expand a coalesce group into its constituent resolved dimensions.

        Validates: at least 2 members, alias is unique within the query and
        does not collide with an existing dimension/measure name, all members
        resolve to the same abstract column type.
        """
        alias = coalesce.alias
        if not alias:
            ctx.errors.append(
                SemanticError(
                    code="COALESCE_MISSING_ALIAS",
                    message="Coalesce dimension requires a non-empty 'as' alias",
                    path="select.dimensions",
                )
            )
            return
        if alias in seen_aliases:
            ctx.errors.append(
                SemanticError(
                    code="DUPLICATE_COALESCE_ALIAS",
                    message=f"Duplicate coalesce alias '{alias}' in this query",
                    path="select.dimensions",
                )
            )
            return
        if alias in ctx.model.dimensions or alias in ctx.model.effective_measures:
            ctx.errors.append(
                SemanticError(
                    code="COALESCE_ALIAS_COLLISION",
                    message=(
                        f"Coalesce alias '{alias}' collides with an existing "
                        f"model dimension or measure name"
                    ),
                    path="select.dimensions",
                )
            )
            return
        if len(coalesce.coalesce) < 2:
            ctx.errors.append(
                SemanticError(
                    code="COALESCE_TOO_FEW_MEMBERS",
                    message=(
                        f"Coalesce '{alias}' requires at least 2 dimensions "
                        f"(got {len(coalesce.coalesce)})"
                    ),
                    path="select.dimensions",
                )
            )
            return
        seen_aliases.add(alias)

        # Resolve each member with the alias tag; verify type compatibility.
        member_types: set[str] = set()
        members: list[ResolvedDimension] = []
        for member in coalesce.coalesce:
            resolved = self._append_resolved_dimension(ctx, member, coalesce_alias=alias)
            if resolved:
                members.append(resolved)
                dim_def = ctx.model.dimensions.get(member)
                if dim_def:
                    member_types.add(dim_def.result_type.value)
        if not all(told_apart(ctx.model, resolved) for resolved in members):
            # Together or not at all (coalesce_keeps_times_apart).
            for resolved in members:
                resolved.by_clock_time = True
        if len(member_types) > 1:
            ctx.errors.append(
                SemanticError(
                    code="COALESCE_TYPE_MISMATCH",
                    message=(
                        f"Coalesce '{alias}' members have incompatible result types: "
                        f"{sorted(member_types)}"
                    ),
                    path="select.dimensions",
                )
            )

    def _resolve_dimension(
        self, ctx: _ResolutionContext, ref: DimensionRef
    ) -> ResolvedDimension | None:
        """Resolve a dimension reference to its physical column."""
        dim = ctx.model.dimensions.get(ref.name)
        if dim is None:
            kind = artefact_kind(ctx.model, ref.name)
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_DIMENSION",
                    message=f"Unknown dimension '{ref.name}'",
                    path="select.dimensions",
                    hint=(
                        f"'{ref.name}' is a {kind}: list it under select.measures."
                        if kind in ("measure", "metric")
                        else None
                    ),
                    suggestions=(
                        [] if kind else suggest_names(ref.name, dimension_names(ctx.model))
                    ),
                    context={"dimension": ref.name},
                )
            )
            return None

        obj_name = dim.view
        col_name = dim.column
        obj = ctx.model.data_objects.get(obj_name)
        if obj is None:
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_DATA_OBJECT",
                    message=f"Dimension '{ref.name}' references unknown data object '{obj_name}'",
                )
            )
            return None

        vf = obj.columns.get(col_name)
        source_col = vf.code if vf else col_name

        grain = ref.grain or dim.time_grain
        if grain is not None and not self._grain_fits_the_column(ctx, ref, dim, vf, grain):
            return None
        if grain is not None and not self._grain_survives_the_cast(ctx, ref, dim, grain):
            return None
        if grain is not None and not self._grain_fits_the_values(ctx, ref, dim, vf, grain):
            return None

        return ResolvedDimension(
            name=ref.name,
            object_name=obj_name,
            column_name=col_name,
            source_column=source_col,
            grain=grain,
        )

    @staticmethod
    def _grain_fits_the_column(
        ctx: _ResolutionContext,
        ref: DimensionRef,
        dim: Dimension,
        column: DataObjectColumn | None,
        grain: TimeGrain,
    ) -> bool:
        """Refuse a grain over a column that carries no date to truncate.

        A grain compiles to ``date_trunc(grain, column)``, which the engine
        refuses over text: measured on DuckDB, ``"Name:hour"`` over a string
        column compiled and then died in the binder with "No function matches
        the given name and argument types 'date_trunc(STRING_LITERAL,
        VARCHAR)'". The model validator refuses a declared ``timeGrain`` over
        such a column for exactly that reason, and a query can name a grain the
        model never declared, so the same rule is read here - an error naming
        the dimension and the column beats one naming generated SQL.

        A column the model does not define is left alone: its type is unknown
        here, and the reference itself is reported elsewhere.
        """
        if column is None or column.abstract_type in DATE_BEARING_TYPES:
            return True
        ctx.errors.append(
            SemanticError(
                code="TIME_GRAIN_ON_NON_TEMPORAL",
                message=(
                    f"Dimension '{ref.name}' is asked for at grain '{grain.value}' "
                    f"but underlying column '{dim.view}.{dim.column}' has "
                    f"abstractType '{column.abstract_type.value}'. A time grain "
                    f"requires the column to be date, timestamp, or timestamp_tz. "
                    f"Ask for the dimension without a grain, fix the column's "
                    f"abstractType, or define a computed column with to_date()."
                ),
                path="select.dimensions",
            )
        )
        return False

    @staticmethod
    def _grain_fits_the_values(
        ctx: _ResolutionContext,
        ref: DimensionRef,
        dim: Dimension,
        column: DataObjectColumn | None,
        grain: TimeGrain,
    ) -> bool:
        """Refuse a grain finer than the one the column's values already hold.

        ``date_trunc('day', <month start>)`` is the month start: over a column
        of month starts, ``Order Month:day`` answered one row per month under
        a label that says day, without an error. The model validator holds the
        grains a model names to the same rule (``grain_derives``); a query
        names its own.
        """
        held = column.held_grain if column is not None else None
        if held is None or grain_derives(grain, held, ctx.model.fiscal_start_month):
            return True
        ctx.errors.append(
            SemanticError(
                code="GRAIN_FINER_THAN_DECLARED",
                message=(
                    f"Dimension '{ref.name}' is asked for at grain '{grain.value}' "
                    f"but column '{dim.view}.{dim.column}' holds '{held.value}' "
                    f"values: {held_grain_cost(grain, held)}"
                ),
                path="select.dimensions",
            )
        )
        return False

    @staticmethod
    def _grain_survives_the_cast(
        ctx: _ResolutionContext, ref: DimensionRef, dim: Dimension, grain: TimeGrain
    ) -> bool:
        """Refuse a grain the dimension's declared type cannot hold.

        ``make_dimension_expr`` casts a grained dimension to its declared
        ``resultType``, in the GROUP BY as well as the projection, so a
        declaration narrower than the grain merges buckets and changes the
        measures rather than relabelling the column. The model validator refuses
        that combination at load, but a query writes its own: ``Occurred:hour``
        names a grain the dimension never declared, so a dimension declaring
        ``date`` -- perfectly valid, with no ``timeGrain`` of its own -- answered
        two rows where three were asked for, the two hours of one day summed
        into one. The model is not at fault there and cannot be checked for it;
        the query is, and this is where it is read.

        ``time_tz`` is refused here too, and it is the one case that merges
        nothing: OBML has no cast target for it, so the value is left alone and
        only the label is wrong. Refused all the same, because a grain always
        carries a date and that declaration cannot describe one.
        """
        declared = dim.result_type
        if result_type_holds_grain(grain, declared):
            return True
        keeps = "timestamp" if grain in SUB_DAY_GRAINS else "date or timestamp"
        asked = "asked for at" if ref.grain is not None else "grouped by"
        if declared in CASTABLE_TEMPORAL_TYPES:
            cost = (
                "The cast is applied in the GROUP BY as well, so buckets would "
                "merge and the measures would change without an error."
            )
        else:
            cost = (
                f"A grain always carries a date, and OBML has no cast target for "
                f"'{declared.value}', so the dimension would answer a date-bearing "
                f"value under a label for a time."
            )
        ctx.errors.append(
            SemanticError(
                code="RESULT_TYPE_LOSES_GRAIN",
                message=(
                    f"Dimension '{ref.name}' is {asked} grain '{grain.value}' but "
                    f"declares resultType '{declared.value}', which cannot hold it. "
                    f"{cost} Declare {keeps}, or ask for the grain the type implies."
                ),
                path="select.dimensions",
            )
        )
        return False

    # -- measures & metrics --------------------------------------------------

    def _resolve_measure(self, ctx: _ResolutionContext, name: str) -> ResolvedMeasure | None:
        """Resolve a measure name to its aggregate expression."""
        measure = ctx.model.effective_measures.get(name)
        if measure is None:
            metric = ctx.model.metrics.get(name)
            if metric:
                return self._resolve_metric(ctx, name, metric)
            ctx.errors.append(
                SemanticError(
                    code="UNKNOWN_MEASURE",
                    message=f"Unknown measure '{name}'",
                    path="select.measures",
                    hint=(
                        f"'{name}' is a dimension: list it under select.dimensions."
                        if name in ctx.model.dimensions
                        else None
                    ),
                    suggestions=(
                        []
                        if name in ctx.model.dimensions
                        else suggest_names(name, measure_names(ctx.model))
                    ),
                    context={"measure": name},
                )
            )
            return None

        expr = self._build_measure_expr(ctx, measure)
        grain_override = measure.grain
        effective_grain: list[str] | None = None
        if grain_override is not None:
            query_dim_names = [d.name for d in ctx.result.dimensions]
            effective_grain = _resolve_effective_grain(grain_override, ctx.result.dimensions)
            if effective_grain is not None and not set(effective_grain) <= set(query_dim_names):
                bad = sorted(set(effective_grain) - set(query_dim_names))
                ctx.errors.append(
                    SemanticError(
                        code="GRAIN_NOT_SUBSET",
                        message=(
                            f"Measure '{name}' grain {bad} is not a subset of "
                            f"query dimensions {query_dim_names}. "
                            f"This would cause row multiplication."
                        ),
                        path="select.measures",
                        hint=f"Add {', '.join(repr(d) for d in bad)} to select.dimensions.",
                        context={"measure": name, "missingDimensions": bad},
                    )
                )
        return ResolvedMeasure(
            name=name,
            aggregation=measure.aggregation,
            expression=expr,
            is_expression=measure.expression is not None,
            total=measure.total,
            default_value=measure.default_value,
            grain_override=grain_override,
            effective_grain=effective_grain,
            filter_context=measure.filter_context,
        )

    @staticmethod
    def _check_delegated_measure_roots(ctx: _ResolutionContext) -> None:
        """Refuse a plan that does not read a metric view's measure where it is.

        ``MEASURE(<column>)`` is evaluated by the engine over the metric view in
        the query's FROM, joined to what its dimensions need. A query that reads
        from another data object joins the view to that object's rows, which can
        repeat the view's, and one spanning facts that cannot be joined carries
        each fact's rows through a UNION ALL: neither leaves the view for
        ``MEASURE`` to evaluate.
        """
        for resolved in (*ctx.result.measures, *ctx.result.metric_components.values()):
            if resolved.aggregation != AggregationType.MEASURE:
                continue
            measure = ctx.model.effective_measures.get(resolved.name)
            if measure is None or not measure.columns:
                continue
            home = measure.columns[0].view or ""
            if ctx.result.requires_cfl:
                reason = "this query spans facts that cannot be joined"
            elif ctx.result.base_object != home:
                reason = (
                    f"this query reads from '{ctx.result.base_object}' and joins "
                    f"'{home}' to its rows"
                )
            else:
                continue
            ctx.errors.append(
                SemanticError(
                    code="INCOMPATIBLE_COMBINATION",
                    message=(
                        f"Measure '{resolved.name}' is evaluated by the engine as "
                        f"MEASURE() over the metric view '{home}', which has to be the "
                        f"data object the query reads from, but {reason}."
                    ),
                    path="select.measures",
                    hint=(
                        f"Query '{resolved.name}' with dimensions '{home}' reaches, "
                        f"without measures of other data objects."
                    ),
                    context={"measure": resolved.name, "dataObject": home},
                )
            )

    @staticmethod
    def _delegated_measure_expr(ctx: _ResolutionContext, measure: Measure) -> Expr:
        """``MEASURE(<column>)``, read in the query's zone where that is a timestamp.

        The column is the metric view's measure column, which only ``MEASURE``
        may read: a time zone conversion goes around the call, not inside it.
        """
        if not measure.columns:
            return FunctionCall(name="MEASURE", args=[ColumnRef(name=measure.name, table=None)])
        ref = measure.columns[0]
        view, label = ref.view or "", ref.column or ""
        column = make_column_expr(ctx.model, view, label, in_query_timezone=False)
        call = FunctionCall(name="MEASURE", args=[column])
        obj = ctx.model.data_objects.get(view)
        stored = obj.columns.get(label) if obj else None
        return _in_query_timezone(call, stored, ctx.model) if stored else call

    def _build_measure_expr(self, ctx: _ResolutionContext, measure: Measure) -> Expr:
        """Build the aggregate expression for a measure."""
        # Engine-delegated aggregation (Databricks Metric View): the engine
        # evaluates the metric view's measure column named in ``columns``, else
        # the measure of this measure's name. Dialect support is enforced
        # downstream by ``_check_aggregation_supported``.
        if measure.aggregation == AggregationType.MEASURE:
            return self._delegated_measure_expr(ctx, measure)
        if measure.expression:
            return self._expand_expression(ctx, measure)
        counts = combined_average_counts(measure)
        if counts is not None:
            # A federated combine's average: the legs' summed sums over their
            # summed counts, in one expression wherever the query reads it.
            ref = measure.columns[0]
            view = ref.view or ""
            total = FunctionCall(
                name="SUM", args=[make_column_expr(ctx.model, view, ref.column or "")]
            )
            count = FunctionCall(name="SUM", args=[make_column_expr(ctx.model, view, counts)])
            quotient = combined_average(measure, total, count)
            assert quotient is not None
            return self._apply_measure_default(measure, quotient)
        moments = combined_variance_columns(measure)
        if moments is not None:
            # A federated combine's variance or standard deviation: from the
            # legs' counts, sums and sums of squares, in one expression.
            ref = measure.columns[0]
            view = ref.view or ""
            counts, squares = moments
            variance = combined_variance(
                measure,
                make_column_expr(ctx.model, view, counts),
                make_column_expr(ctx.model, view, ref.column or ""),
                make_column_expr(ctx.model, view, squares),
            )
            return self._apply_measure_default(measure, variance)

        # Build column references for all columns. Routes through
        # ``make_column_expr`` so a measure column that points at a
        # computed (``expression:``) column inlines the template body
        # — without this, ``count_distinct`` over an ``expression:``
        # column would emit ``COUNT(DISTINCT "obj"."")`` (zero-length
        # identifier, DB error).
        # Whether a cast is coming, and whether it is a numeric one. A boolean
        # source only has to become a number when it is about to be read as
        # one; ``None`` here means the measure passes its value through.
        numeric_output = _reads_a_number(measure, ctx.model)

        args: list[Expr] = []
        argument_types: list[str | None] = []
        if measure.columns:
            for ref in measure.columns:
                obj_name = ref.view or ""
                col_name = ref.column or ""
                # A column-less ref (``dataObject`` set, ``column`` empty) anchors the
                # measure on the object without naming a column — used by the
                # synthesized row-count measure to emit ``COUNT(*)`` while still
                # contributing the anchor to source-object resolution.
                if not col_name:
                    continue
                obj = ctx.model.data_objects.get(obj_name)
                if obj and col_name in obj.columns:
                    col_expr = make_column_expr(ctx.model, obj_name, col_name)
                    kind = obj.columns[col_name].abstract_type.value
                    if numeric_output:
                        flagged = _flag_as_number(col_expr)
                        kind = kind if flagged is col_expr else "int"
                        col_expr = flagged
                    args.append(col_expr)
                    argument_types.append(kind)
                else:
                    args.append(ColumnRef(name=col_name, table=obj_name))
                    argument_types.append(None)
        if not args:
            args = [Literal.number(1)]
        # A federated leg's sum of squares squares each value it sums.
        args = [partial_square(measure, arg) for arg in args]

        agg = measure.aggregation.upper()
        distinct = measure.distinct
        if agg == "COUNT_DISTINCT":
            agg = "COUNT"
            distinct = True

        # LISTAGG: attach separator and optional ordering; FIRST / LAST: the key
        separator: str | None = None
        if agg == "LISTAGG":
            separator = measure.delimiter if measure.delimiter is not None else ","
        order_by = self._within_group_order(ctx, measure, agg)

        result = FunctionCall(
            name=agg,
            args=args,
            distinct=distinct,
            order_by=order_by,
            separator=separator,
            argument_types=argument_types,
        )
        return self._apply_measure_default(
            measure, _with_percentile(measure, self._apply_measure_filters(ctx, measure, result))
        )

    def _expand_expression(self, ctx: _ResolutionContext, measure: Measure) -> Expr:
        """Expand a measure expression with ``{[DataObject].[Column]}`` refs into AST."""
        formula = measure.expression or ""
        agg = measure.aggregation.upper()

        tokens = tokenize_measure_expression(formula, ctx.model)
        # The tokenizer resolves {[Object].[Column]} straight to a physical
        # ref, so the query zone has to be applied here as it is for a column
        # a dimension names: otherwise one column means two instants depending
        # on how the query reached it.
        inner = apply_query_timezone(parse_expression(tokens), ctx.model)
        # The same rule the ``columns:`` form gets: two spellings of one
        # measure, so a boolean reaches a numeric output as a number either
        # way. Scoping it to the other branch left this one failing.
        if _reads_a_number(measure, ctx.model):
            inner = _flag_as_number(inner)
        inner = partial_square(measure, inner)

        distinct = measure.distinct
        if agg == "COUNT_DISTINCT":
            agg = "COUNT"
            distinct = True

        result = FunctionCall(
            name=agg,
            args=[inner],
            distinct=distinct,
            # The multi-fact plan carries what a LISTAGG expression reads as text.
            argument_types=[None if agg == "LISTAGG" else _column_type(inner)],
            order_by=(
                self._within_group_order(ctx, measure, agg) if agg in _ORDERED_VALUE_CALLS else []
            ),
        )
        return self._apply_measure_default(
            measure, _with_percentile(measure, self._apply_measure_filters(ctx, measure, result))
        )

    def _include_late_window_inputs(self, ctx: _ResolutionContext) -> None:
        from orionbelt.compiler.late_window import is_late, late_inputs

        components = ctx.result.metric_components
        existing = {m.name for m in ctx.result.measures}
        for measure in list(ctx.result.measures):
            if not is_late(measure, components):
                continue
            for name in late_inputs(measure, components):
                if name in existing:
                    continue
                included = components.get(name) or self._resolve_measure(ctx, name)
                if included is None:
                    continue
                ctx.result.measures.append(included)
                ctx.result.late_window_inputs.add(name)
                existing.add(name)
                if name in ctx.model.effective_measures:
                    source_objs = self._get_measure_source_objects(ctx, name)
                    ctx.result.measure_source_objects.update(source_objs)
                    ctx.result.required_objects.update(source_objs)
                    ctx.result.required_objects.update(self._get_measure_join_objects(ctx, name))

    @staticmethod
    def _within_group_order(
        ctx: _ResolutionContext, measure: Measure, agg: str
    ) -> list[OrderByItem]:
        """The ``withinGroup`` ordering of a LISTAGG, or the key of a FIRST / LAST.

        LISTAGG orders as declared; LAST is the value at the greatest key, so it
        orders descending, FIRST ascending.
        """
        wg = measure.within_group
        if wg is None or (agg != "LISTAGG" and agg not in _ORDERED_VALUE_CALLS):
            return []
        wg_obj_name = wg.column.view or ""
        wg_col_name = wg.column.column or ""
        wg_obj = ctx.model.data_objects.get(wg_obj_name)
        if wg_obj and wg_col_name in wg_obj.columns:
            # A FIRST / LAST key in the column's own time, not the query's: it
            # only orders, and instants order truly where wall-clock times
            # repeat (the hour a zone falls back). A LISTAGG's ordering stays in
            # the query's time, as its value is: a self-ordered one is
            # recognised by the two being the same expression.
            wg_expr: Expr = make_column_expr(
                ctx.model,
                wg_obj_name,
                wg_col_name,
                in_query_timezone=agg not in _ORDERED_VALUE_CALLS,
            )
        else:
            wg_expr = ColumnRef(name=wg_col_name, table=wg_obj_name)
        desc = agg == "LAST" if agg in _ORDERED_VALUE_CALLS else wg.order.upper() == "DESC"
        return [OrderByItem(expr=wg_expr, desc=desc)]

    @staticmethod
    def _apply_measure_default(measure: Measure, expr: Expr) -> Expr:
        """Wrap an aggregate in its declared empty-set value.

        Outside the aggregate rather than inside: ``COALESCE(SUM(x), 0)``
        answers 0 when the aggregate saw nothing, where ``SUM(COALESCE(x, 0))``
        would answer 0 for a row whose value is missing — a different claim.

        Emitted for every dialect, which is the point: an aggregate over an
        empty row set is NULL in standard SQL and 0 on ClickHouse, so a model
        that says what it wants no longer depends on which engine runs it.
        """
        if measure.default_value is None:
            return expr
        return FunctionCall(name="COALESCE", args=[expr, Literal(value=measure.default_value)])

    @staticmethod
    def _apply_measure_filters(
        ctx: _ResolutionContext, measure: Measure, func: FunctionCall
    ) -> FunctionCall:
        """Wrap aggregate args with CASE WHEN if the measure has filters.

        A filter on a fact the measure's anchor conforms is not wrapped: it is
        applied inside that fact's conformed subquery (``conformed_filters``).
        """
        if not measure.filters:
            return func
        pushed, kept = split_conformed_filters(ctx.model, measure, ctx.result.use_path_names)
        for fact, items in pushed.items():
            pushed_condition = build_measure_filter_condition(items, ctx.model, ctx.errors)
            bucket = ctx.result.conformed_measure_filters.setdefault((measure.name, fact), [])
            if pushed_condition is not None and pushed_condition not in bucket:
                bucket.append(pushed_condition)
        if not kept:
            return func
        condition = build_measure_filter_condition(kept, ctx.model, ctx.errors)
        if condition is None:
            return func
        wrapped_args: list[Expr] = [CaseExpr(when_clauses=[(condition, arg)]) for arg in func.args]
        return replace(func, args=wrapped_args)

    def _resolve_metric(
        self, ctx: _ResolutionContext, name: str, metric: Metric
    ) -> ResolvedMeasure | None:
        """Resolve a metric to its combined expression."""
        return metric_resolution.resolve_metric(self, ctx, name, metric)

    def _validate_partition_dimensions(
        self,
        ctx: _ResolutionContext,
        metric_name: str,
        partition_by: list[str],
        path_template: str,
    ) -> bool:
        return metric_resolution.validate_partition_dimensions(
            self, ctx, metric_name, partition_by, path_template
        )

    def _resolve_window_metric(
        self, ctx: _ResolutionContext, name: str, metric: Metric
    ) -> ResolvedMeasure | None:
        """Resolve a window metric (rank/lag/lead/ntile/first_value/last_value)."""
        return metric_resolution.resolve_window_metric(self, ctx, name, metric)

    def _resolve_derived_metric(
        self, ctx: _ResolutionContext, name: str, metric: Metric
    ) -> ResolvedMeasure | None:
        """Resolve a derived metric to its combined expression."""
        return metric_resolution.resolve_derived_metric(self, ctx, name, metric)

    def _resolve_cumulative_metric(
        self, ctx: _ResolutionContext, name: str, metric: Metric
    ) -> ResolvedMeasure | None:
        """Resolve a cumulative metric referencing an existing measure."""
        return metric_resolution.resolve_cumulative_metric(self, ctx, name, metric)

    def _resolve_pop_metric(
        self, ctx: _ResolutionContext, name: str, metric: Metric
    ) -> ResolvedMeasure | None:
        """Resolve a period-over-period metric."""
        return metric_resolution.resolve_pop_metric(self, ctx, name, metric)

    def _order_only(self, ctx: _ResolutionContext, name: str, selected: set[str]) -> bool:
        """Whether the ORDER BY field *name* is a measure or metric not selected.

        "The top three customers by revenue", showing the names: the rows are
        the query's own, so the measure is not added to its plan, where its
        fact would choose the base and drop the customers without revenue. The
        ``order_only`` pass computes it in a query of its own over the same
        dimensions and filters, joins it onto the finished rows and sorts them.
        A dimension is not taken: the query's grain holds no one value of it.
        """
        model = ctx.model
        if ctx.result.is_raw or name in selected or name in ctx.result.coalesce_aliases:
            return False
        if name not in model.effective_measures and name not in model.metrics:
            return False
        if ctx.result.grouping is not None:
            ctx.errors.append(
                SemanticError(
                    code="ORDER_BY_COMBINATION_NOT_SUPPORTED",
                    message=(
                        f"ORDER BY '{name}', which the query does not select, is not "
                        f"supported beside {ctx.result.grouping.value.upper()}: its subtotal "
                        "rows have no value of it to sort by"
                    ),
                    path="orderBy",
                    hint=f"Select '{name}' to sort by it.",
                )
            )
            return True
        ctx.result.order_only_measures.add(name)
        # Read by the sort query, so the result cache depends on its tables.
        ctx.result.subquery_objects.update(self._get_measure_source_objects(ctx, name))
        ctx.result.subquery_objects.update(self._get_measure_join_objects(ctx, name))
        return True

    def _collect_having_measure_refs(self, query: QueryObject, model: SemanticModel) -> list[str]:
        """Collect measure/metric names referenced in any HAVING filter.

        Walks ``query.having`` recursively (each entry is a
        ``QueryFilter`` or a ``QueryFilterGroup``) and returns the
        ordered, de-duplicated list of ``field`` values that name a
        known measure or metric in the model. Order is preserved for
        deterministic resolution; duplicates are dropped on first sight.
        """

        seen: set[str] = set()
        out: list[str] = []
        measure_names = model.effective_measures

        def _visit(item: QueryFilterItem) -> None:
            if isinstance(item, QueryFilterGroup):
                for child in item.filters:
                    _visit(child)
                return
            field = item.field
            if field in seen:
                return
            if field in measure_names or field in model.metrics:
                seen.add(field)
                out.append(field)

        for entry in query.having:
            _visit(entry)
        return out

    def _get_measure_join_objects(self, ctx: _ResolutionContext, name: str) -> set[str]:
        """Objects a measure needs *joined* without being sourced from them.

        A ``withinGroup`` column becomes the aggregate's ``ORDER BY``, so it has
        to resolve — but it contributes no value to the measure. Kept out of
        ``measure_source_objects`` for that reason: that set drives CFL
        detection and the explain output's fact-table list, and a LISTAGG's sort
        column is neither a fact nor a source.

        Without this the object is never joined and the compiler emits SQL that
        binds to nothing:

            SELECT LISTAGG("Products"."id", ',' ORDER BY "Sales"."quantity")
            FROM "products" AS "Products"          -- Sales never joined

        which every engine rejects at execution time.

        A column the measure reads may itself be computed from a column of
        another object, which lands here for the same reason and with the same
        care about ``measure_source_objects``: the object supplies part of an
        expression evaluated per fact row, not a second fact to union.
        """
        result: set[str] = set()

        if name in ctx.model.effective_measures:
            return ctx.model.measure_join_objects(name)

        metric = ctx.model.metrics.get(name)
        if metric is not None:
            if metric.measure:
                result.update(self._get_measure_join_objects(ctx, metric.measure))
            if metric.expression:
                for ref_name in find_measure_refs(metric.expression):
                    result.update(self._get_measure_join_objects(ctx, ref_name))
        return result

    def _push_filters_into_conformed_facts(self, ctx: _ResolutionContext) -> None:
        """Apply a WHERE on a conformed fact inside its conformed subqueries.

        A predicate reading only what one conformed fact reaches
        (``conformed_reach``) chooses that fact's rows: it is moved from the
        WHERE to ``conformed_filters`` for every anchored measure conforming
        the fact, and applied before the rows are aggregated to the shared key.
        In the WHERE it would name a table the plan reads only as a per-key
        total.

        Every measure the query computes has to apply it: an anchored measure
        conforming the fact, or, in a union of facts, one whose own fact
        reaches it (the filter then stays in the WHERE for that leg). A
        measure that can do neither is computed without it, and the query
        names it (``FILTER_NOT_APPLIED``; a static filter
        ``STATIC_FILTER_NOT_APPLIED``, or refused under ``enforce: always``). A
        predicate that
        also reads what the anchor reaches - an OR across both sides - has no
        single place to be applied and is refused (``FILTER_ON_CONFORMED_OBJECT``).
        """
        reach = ctx.conformed_reach
        if not reach:
            return
        # With nothing only a conformed fact reaches (each joins its anchor one
        # to one), the static filters still go into the subqueries below.
        pushable = {name for facts in reach.values() for objs in facts.values() for name in objs}
        computed = self._computed_measure_names(ctx)
        graph = JoinGraph.of(ctx.model, use_path_names=ctx.result.use_path_names or None)
        routes: dict[str, SubqueryRoutes] = {}

        def routes_of(fact: str) -> SubqueryRoutes:
            if fact not in routes:
                routes[fact] = subquery_routes(ctx.result, graph, fact)
            return routes[fact]

        legs: dict[str, list[set[str]]] = {}

        def legs_of(name: str) -> list[set[str]]:
            if name not in legs:
                legs[name] = self._legs_reach(ctx, graph, name)
            return legs[name]

        for (name, fact), conditions in ctx.result.conformed_measure_filters.items():
            measure_reads = set().union(*map(filter_tables, conditions))
            if unreached := measure_reads - routes_of(fact).reached:
                ctx.errors.append(measure_filter_unreachable_error(name, fact, unreached))

        kept: list[ResolvedFilter] = []
        # The model's static filters the anchors apply, as the model declares
        # them (a query filter repeating one counts as that filter), each
        # with the measures that apply it only inside their conformed
        # subqueries: the base applies it for every measure, the legs of a
        # union of facts for the measures they read it natively for.
        statics: list[tuple[ResolvedFilter, frozenset[str]]] = []
        for wf, pushed in self._conditions_per_side(ctx, pushable):
            tables = filter_tables(wf.expression)
            # Read in a role only a conformed fact reaches (the returns' date,
            # where the orders have a date of their own), a table is on that
            # fact's side, whether or not the anchor reaches it too.
            ways = self._conformed_ways(ctx, wf)
            apart = set(ways)
            # A filter holds for every row the query reads: the base's, where
            # the base joins its tables (to show them, or as its own), and the
            # subquery's, where a conformed fact reaches them. Only a role or
            # path the query names for the conformed fact keeps it from the
            # base, and not a static filter's, nor a role the query selects,
            # which the base shows. A union of facts has no one base: each leg
            # joins what it reaches itself.
            shown = not ctx.result.requires_cfl and tables <= ctx.joined_objects
            joined = shown or not tables & pushable
            # Paths named from several objects are read per fact; in a union of
            # facts, by each part's own plan (``_leg_reads``), not by whichever
            # object the query is based on.
            in_union = ctx.result.requires_cfl
            followed = not any(
                (in_union and isinstance(way, frozenset)) or ctx.subquerys_role(name, way)
                for name, way in ways.items()
            )
            on_base = joined and (wf.static or followed)
            if on_base:
                kept.append(wf)
                self._note_static(statics, pushed, frozenset())
                if not apart and not tables & pushable:
                    continue
            facts: dict[str, list[str]] = {}
            missing: list[str] = []
            # Measures whose union leg applies it as well as their subquery.
            on_legs: set[str] = set()
            # Measures conforming no fact, in a union, whose own part's plan
            # decides whether it reads the filter.
            deferred: list[str] = []
            # Measures computed in a scan of their own (``filterContext``),
            # whose plan reads it.
            scans: list[str] = []
            # Subqueries reaching what it reads only by another fact's way.
            blocked: list[str] = []
            # Measures whose filter context leaves it out of their value
            # (``FIXED``), in a union: placed as any other, so the groups they
            # show are those their query alone shows, but they apply it nowhere
            # and are owed it by none. Those its part reads it for (``grouped``)
            # apply it to their groups only.
            dropped = {name for name in computed if in_union and self._context_drops(ctx, name, wf)}
            grouped: list[str] = []
            for name in computed:
                # Every conformed fact reaching it: a dimension both facts join
                # restricts both, whatever they are called.
                # And each role's waypoint: a fact that cannot reach it would
                # read the table in another role.
                # A role named by paths from several objects: each fact reads
                # it through the ones it takes.
                # Its waypoints are the fact's own (``_fact_waypoints``), a
                # lookup the anchor shares too, beside one only the fact
                # reaches: a path the query names from a lookup the anchor
                # shares, alone, is the anchor's, as a filter on that lookup is.
                read_through = {
                    fact: self._fact_waypoints(wf, ways, routes_of(fact).owned, objs)
                    for fact, objs in reach.get(name, {}).items()
                }
                reaching = [
                    fact
                    for fact, objs in reach.get(name, {}).items()
                    if read_through[fact] is not None
                    and tables - apart <= objs
                    and apart <= graph.own_reach(fact)
                ]
                # Placed only where the subquery's plan joins what it reads, in
                # the role it names (``subquery_routes``).
                fitting = [
                    fact
                    for fact in reaching
                    if tables | (read_through[fact] or set()) <= routes_of(fact).reached
                    and wf.waypoints <= routes_of(fact).owned
                ]
                # A static filter takes no role: a subquery reaching its
                # tables applies it, whatever role a query filter repeating it
                # names.
                blocked += [
                    f"the subquery of '{name}' on '{fact}'"
                    for fact, objs in reach.get(name, {}).items()
                    if name not in dropped
                    and tables <= objs
                    and not tables <= routes_of(fact).reached
                ]
                # In a union of facts, the measure's own leg (its anchor)
                # reads it too where it reaches it in a role the query names,
                # one of its own paths among several.
                reaches = ctx.result.requires_cfl and self._leg_reads(
                    legs_of(name), tables | wf.waypoints, ways, ctx.result.via_constraints
                )
                if fitting:
                    facts[name] = fitting
                    if reaches:
                        on_legs.add(name)
                    continue
                if name in dropped:
                    if reaches:
                        grouped.append(name)
                    continue
                if in_union and reaches and self._has_filter_context(ctx, name):
                    scans.append(name)
                    continue
                # The base applies it to its own rows, not to a conformed
                # fact's that it reads. In a union, a measure conforming no fact
                # has a part of its own, which applies it where its plan joins
                # what it reads, or names the measure.
                if not reaches and (not on_base or name in reach and tables & pushable):
                    (missing if reach.get(name) or not in_union else deferred).append(name)
            read = ", ".join(sorted((tables & pushable) | apart))
            # A static filter the anchor does not apply holds in each
            # subquery reading its table: one that reaches it only by another
            # fact's way cannot apply it.
            if blocked and pushed.static and not on_base:
                where = ", ".join(blocked)
                if pushed.enforced:
                    ctx.errors.append(
                        static_filter_unreachable_error(f"static filter on '{read}'", read, where)
                    )
                    continue
                filter_resolution.report_unapplied_static_filter(
                    [], ctx.result.warnings, None, read, where
                )
            # Kept for a union leg that reads it natively, the filter reaches
            # the planner, whose legs name what they skip.
            undecided = set(computed) - set(facts) - set(missing) - set(deferred) - dropped
            native = bool(undecided) or bool(on_legs)
            # A subquery applying it for a measure that reads it.
            applied = bool(set(facts) - dropped)
            # Applied by no subquery and no scan of a measure's own, but owed to
            # a measure, it is kept for the union's parts, and refused unless
            # one of them applies it: what each part joins is its plan's to say.
            unplaced = (
                in_union
                and not applied
                and not scans
                and len(dropped) < len(computed)
                and (not wf.static or wf.enforced)
            )
            legs_decide = native or bool(deferred) or bool(grouped)
            if not applied and not legs_decide and len(dropped) < len(computed):
                if on_base and not missing:
                    continue
                if not wf.static or wf.enforced:
                    self._refuse_filter_on_conformed_object(ctx, (tables & pushable) | apart)
                else:
                    filter_resolution.report_unapplied_static_filter(
                        [], ctx.result.warnings, None, read
                    )
                continue
            if missing:
                names = ", ".join(f"'{name}'" for name in missing)
                if wf.enforced:
                    ctx.errors.append(
                        static_filter_unreachable_error(
                            f"static filter on '{read}'", read, f"the fact behind {names}"
                        )
                    )
                    continue
                if not legs_decide and wf.static:
                    filter_resolution.report_unapplied_static_filter(
                        [], ctx.result.warnings, None, read, names
                    )
                elif not legs_decide:
                    filter_resolution.report_unapplied_query_filter(
                        ctx.result.warnings, read, names
                    )
            # Repeating a static filter, it is applied there as that filter,
            # joined after the rest: the query takes the same routes either way.
            for name, fitting in facts.items():
                for fact in fitting:
                    bucket = ctx.result.conformed_filters.setdefault((name, fact), [])
                    if pushed not in bucket:
                        bucket.append(pushed)
            if not on_base and legs_decide:
                # Measures on a union leg that reaches the filter natively.
                inside = frozenset(facts) - on_legs
                kept.append(
                    replace(
                        wf,
                        conformed_for=inside,
                        unapplied_for=frozenset(missing),
                        unplaced_reads=frozenset((tables & pushable) | apart if unplaced else ()),
                    )
                )
                self._note_static(statics, pushed, inside)
        ctx.result.where_filters = kept
        self._static_filters_in_conformed_facts(ctx, graph, statics)

    @staticmethod
    def _has_filter_context(ctx: _ResolutionContext, name: str) -> bool:
        """Whether measure *name* is computed in a scan of its own
        (``filterContext``), not in a part of the union."""
        measure = ctx.model.effective_measures.get(name)
        return measure is not None and measure.filter_context is not None

    @classmethod
    def _context_drops(cls, ctx: _ResolutionContext, name: str, wf: ResolvedFilter) -> bool:
        """Whether measure *name*'s filter context leaves *wf* out of its scan
        (``FIXED``, ``exclude``, ``keepOnly``): never an enforced filter."""
        from orionbelt.compiler.filter_wrap import kept_by_context

        measure = ctx.model.effective_measures.get(name)
        context = measure.filter_context if measure is not None else None
        if context is None or wf.enforced:
            return False
        return not kept_by_context(context, [wf], lambda f: f.referenced_fields)

    @staticmethod
    def _legs_reach(ctx: _ResolutionContext, graph: JoinGraph, name: str) -> list[set[str]]:
        """What the union leg of measure *name* reaches from each of its own
        objects (``JoinGraph.own_reach``, its one-to-one extensions too), by
        the plan it takes (``JoinGraph.planned_from``: not by a path that plan
        drops): an anchored measure's anchor, else what the measure reads, its
        filters included, as the leg joins them. Never through a fact an
        anchored measure on that object conforms, even one joined to it one to
        one: the leg reads it only as per-key totals, and every measure on the
        object shares the leg's rows, so they read a filter there alike."""
        anchor = ctx.result.anchored_measures.get(name)
        measure = ctx.model.effective_measures.get(name)
        if anchor is not None:
            starts = {anchor}
        else:
            starts = measure.source_objects if measure is not None else set()
            for item in measure.filters if measure is not None else []:
                collect_measure_filter_objects(item, starts)
        reached = []
        for start in sorted(starts):
            conformed = {
                fact
                for measure, at in ctx.result.anchored_measures.items()
                if at == start
                for fact in ctx.conformed_reach.get(measure, {})
            }
            plan, _ = graph.planned_from({start}, ctx.result.via_constraints)
            reached.append(plan.own_reach(start, avoid=conformed))
        return reached

    @staticmethod
    def _leg_reads(
        legs: list[set[str]],
        tables: set[str],
        ways: dict[str, Waypoint],
        via_constraints: Mapping[str, Waypoint],
    ) -> bool:
        """Whether a union leg reaching *legs* (``_legs_reach``) reaches
        *tables*, and each role in *ways* through one of the objects the query
        names for it, its own path among paths several facts take."""

        def reaches(objects: set[str]) -> bool:
            return any(objects <= leg for leg in legs)

        return reaches(tables) and all(
            any(
                reaches({source}) for source in _sources(way) | _sources(via_constraints.get(table))
            )
            for table, way in ways.items()
        )

    @staticmethod
    def _fact_waypoints(
        wf: ResolvedFilter, ways: dict[str, Waypoint], owned: set[str], alone: set[str]
    ) -> set[str] | None:
        """The waypoints a conformed fact owning *owned* reads *wf*'s tables
        through: its own roles' and, of each way the query names, the sources
        it takes; ``None`` where it takes none of one that only it reaches
        (*alone*, its ``conformed_reach``): through a lookup the anchor shares,
        alone, it is the anchor's role."""
        through = set(wf.waypoints)
        for way in ways.values():
            mine = _sources(way) & owned
            if not mine & alone:
                return None
            through |= mine
        return through

    @staticmethod
    def _note_static(
        statics: list[tuple[ResolvedFilter, frozenset[str]]],
        pushed: ResolvedFilter,
        inside: frozenset[str],
    ) -> None:
        """Note *pushed*, if a static filter, as one the anchors of all
        measures but those *inside* apply. Noted twice (two conditions alike,
        or two filters repeating one), an anchor applying either applies it."""
        if not pushed.static:
            return
        for at, (static, before) in enumerate(statics):
            if static == pushed:
                statics[at] = (static, before & inside)
                return
        statics.append((pushed, inside))

    @classmethod
    def _static_filters_in_conformed_facts(
        cls,
        ctx: _ResolutionContext,
        graph: JoinGraph,
        statics: list[tuple[ResolvedFilter, frozenset[str]]],
    ) -> None:
        """Apply the model's static filters a measure's anchor applies too
        (*statics*, each with the measures that apply it only inside their
        subqueries) inside each conformed subquery whose fact reaches their
        tables, joined
        after its other filters, as each fact's part of a union applies them.
        A static filter holds for every row the query reads, whatever else the
        subquery joins: one on Dates restricts the returns it reaches through
        C whether or not the query also filters their month. A query filter
        repeating one is applied here as the static filter it repeats:
        written or not, apart or in an AND group, the query takes the same
        routes.

        Reached one row each, by the fact's own joins (``JoinGraph.own_reach``:
        forwards and its one-to-one extensions, no unnest, no bridge) or by
        the joins the subquery makes, a one-to-one walked backwards included,
        for its other filters, static ones too. Then the
        route the subquery takes decides: one through an unnest or a join
        that repeats rows would count a return once per match. So each filter
        is added where the subquery, applying it with those added so far,
        still reaches every one of their tables one row each, until none
        more is; the rest are left to the anchor's rows, as where the fact
        does not reach their tables. Each is tried again once others are
        added, and again against those that stay where the rows of all
        added together repeat: none is left out for a route another filter
        would have taken. Only where the same filters are added to the same
        ones a second time, those whose rows repeat then stay out, so two
        that repeat each other's rows end. A static filter only the subquery
        applies (one the anchor does not reach) stays whatever its route,
        and the subquery is refused
        (``FANOUT``) there, as a query on the fact is. A plan with two routes
        as near is refused there too, whichever filter came first. One
        reading a table the fact reaches and one it does not (a computed
        column on Dates reading Policy) cannot be applied there: refused when
        enforced, else named (``STATIC_FILTER_NOT_APPLIED``).
        """
        for name in sorted(ctx.conformed_reach):
            anchors = [static for static, inside in statics if name not in inside]
            for fact in sorted(ctx.conformed_reach[name]):
                key = (name, fact)
                given = ctx.result.conformed_filters.get(key, [])
                own = [wf for wf in given if wf not in anchors]
                declared = graph.own_reach(fact, one_each=True)
                reach = declared
                applied: list[ResolvedFilter] = []
                # Each set of filters added, with those they were added to.
                tried: set[tuple[frozenset[int], frozenset[int]]] = set()
                again = False
                pending = list(anchors)
                while True:
                    once = cls._joined_once(ctx, graph, key, own + applied)
                    if once is None:
                        pending = []
                        break
                    reach = declared | once
                    repeating = [wf for wf in applied if not filter_tables(wf.expression) <= once]
                    if repeating:
                        applied = [wf for wf in applied if wf not in repeating]
                        if not again:
                            pending += repeating
                        continue
                    fitting = [
                        wf
                        for wf in pending
                        if (wf in given or filter_tables(wf.expression) <= reach)
                        and cls._held_once(ctx, graph, key, own, [*applied, wf])
                    ]
                    if not fitting:
                        break
                    state = (cls._positions(anchors, applied), cls._positions(anchors, fitting))
                    again = state in tried
                    tried.add(state)
                    applied += fitting
                    pending = [wf for wf in pending if wf not in fitting]
                kept = [wf for wf in given if wf in own or wf in applied]
                kept += [wf for wf in applied if wf not in kept]
                if kept:
                    ctx.result.conformed_filters[key] = kept
                else:
                    ctx.result.conformed_filters.pop(key, None)
                for wf in pending:
                    tables = filter_tables(wf.expression)
                    if wf in given or tables <= reach or not tables & reach:
                        continue
                    read = ", ".join(sorted(tables - reach))
                    if wf.enforced:
                        ctx.errors.append(
                            static_filter_unreachable_error(
                                f"static filter on '{', '.join(sorted(tables & reach))}'",
                                read,
                                f"the subquery of '{name}' on '{fact}'",
                            )
                        )
                    else:
                        filter_resolution.report_unapplied_static_filter(
                            [], ctx.result.warnings, None, read, f"'{name}'"
                        )

    @staticmethod
    def _positions(filters: list[ResolvedFilter], some: list[ResolvedFilter]) -> frozenset[int]:
        """Where each of *some* is in *filters*: a set of them, whatever their
        order."""
        return frozenset(filters.index(wf) for wf in some)

    @staticmethod
    def _joined_once(
        ctx: _ResolutionContext,
        graph: JoinGraph,
        key: tuple[str, str],
        filters: list[ResolvedFilter],
    ) -> set[str] | None:
        """What the conformed subquery *key* (measure, fact) reaches one row
        each, applying *filters* (``joined_beneath``); ``None`` where two of
        its routes are as near."""
        ctx.result.conformed_filters[key] = filters
        ties: dict[str, list[list[str]]] = {}
        steps = conformed_join_steps(ctx.result, graph, *key, ambiguous=ties)
        return None if ties else joined_beneath(steps, key[1], one_each=True)

    @classmethod
    def _held_once(
        cls,
        ctx: _ResolutionContext,
        graph: JoinGraph,
        key: tuple[str, str],
        own: list[ResolvedFilter],
        statics: list[ResolvedFilter],
    ) -> bool:
        """Whether the subquery *key*, applying *own* and then *statics*,
        reaches the tables of every one of *statics* one row each. Two routes
        as near count: the plan is refused for them."""
        once = cls._joined_once(ctx, graph, key, own + statics)
        return once is None or all(filter_tables(wf.expression) <= once for wf in statics)

    @staticmethod
    def _conformed_ways(ctx: _ResolutionContext, wf: ResolvedFilter) -> dict[str, Waypoint]:
        """The tables *wf* reads in a role only a conformed fact reaches, each
        with the waypoint of it. A static filter reads its tables in whatever
        role the plan joins them, not in one the query names: each conformed
        fact reaching them applies it, whichever role the query filters."""
        if wf.static:
            return {}
        own = {obj: via for _, roles in wf.role_conditions() for obj, via in roles}
        ways = {
            name: ctx.conformed_role(name, own.get(name)) for name in filter_tables(wf.expression)
        }
        return {name: way for name, way in ways.items() if way is not None}

    def _conditions_per_side(
        self, ctx: _ResolutionContext, pushable: set[str]
    ) -> list[tuple[ResolvedFilter, ResolvedFilter]]:
        """The WHERE, an AND group reading a conformed fact as its conditions,
        each with the static filter it repeats (``as_static``), split alike.

        Each condition restricts rows on its own, so one on the conformed side
        and one on the anchor's are placed apart, as two filters are. The
        static filter is found before the split, and for each condition after
        it: a query filter repeating a ``notblank`` is two conditions, and
        neither is the filter repeated; an AND group holding one is not
        either, but two of its conditions are that filter's.
        """
        split: list[tuple[ResolvedFilter, ResolvedFilter]] = []
        for wf in ctx.result.where_filters:
            static = ctx.as_static(wf)
            parts = self._conditions_of(wf)
            placed = any(
                self._conformed_ways(ctx, part) or filter_tables(part.expression) & pushable
                for part in parts
            )
            if placed:
                split += [
                    (part, ctx.as_static(condition))
                    for part, condition in zip(parts, self._conditions_of(static), strict=True)
                ]
            else:
                split.append((wf, static))
        return split

    @staticmethod
    def _conditions_of(wf: ResolvedFilter) -> list[ResolvedFilter]:
        """A filter per condition *wf* ANDs, each with the roles it tests."""
        return [
            replace(wf, expression=part, conjunct_roles=(frozenset(roles),) if roles else ())
            for part, roles in wf.role_conditions()
        ]

    @staticmethod
    def _computed_measure_names(ctx: _ResolutionContext) -> list[str]:
        """The model measures the query aggregates, a metric's placeholder
        (reaggregate, cumulative, window, nested) read as the measures under it."""
        names = {
            m.name
            for m in (*ctx.result.measures, *ctx.result.metric_components.values())
            if not m.component_measures
        }
        return sorted(computed_measures(ctx.model, names))

    @staticmethod
    def _refuse_filter_on_conformed_object(ctx: _ResolutionContext, objects: set[str]) -> None:
        ctx.errors.append(filter_on_conformed_object_error(objects))

    @staticmethod
    def _check_fill(ctx: _ResolutionContext, query: QueryObject) -> None:
        """Refuse ``fill`` where it has no single axis, or a feature reads the
        rows before the empty periods are added.

        A window or period-over-period metric and a total are computed over
        the rows the query returns, so an empty period added afterwards would
        show none of their values; ROLLUP / CUBE subtotals and a HAVING would
        have to be evaluated again over it. A cumulative metric is evaluated
        for an empty period by the fill itself, from the periods its window
        reads, unless it is not computed per period of the filled dimension:
        one over another time dimension is evaluated as of a single period,
        and one over a reaggregate metric by a later pass.
        """
        result = ctx.result
        grains = [(d.name, d.grain) for d in result.dimensions if d.grain is not None]
        declared = [ctx.model.dimensions.get(d.dimension) for d in result.dimensions if d.grain]
        coalesced = any(d.grain and d.coalesce_alias for d in result.dimensions)
        if (
            coalesced
            or len(grains) != 1
            or any(
                dim is None or dim.result_type not in (DataType.DATE, DataType.TIMESTAMP)
                for dim in declared
            )
        ):
            ctx.errors.append(
                SemanticError(
                    code="FILL_REQUIRES_ONE_TIME_DIMENSION",
                    message=(
                        f"fill returns every period of the query's time dimension, so the "
                        f"query has to select exactly one dimension at a time grain, with "
                        f"resultType date or timestamp and outside a coalesce group; it "
                        f"selects {len(grains)} at a grain."
                    ),
                    path="fill",
                    hint="Select one time dimension at a grain, such as 'Order Date:month'.",
                )
            )
            return
        name, grain = grains[0]
        if grain in SUB_DAY_GRAINS:
            ctx.errors.append(
                SemanticError(
                    code="FILL_GRAIN_NOT_SUPPORTED",
                    message=(
                        f"fill generates periods of a day or longer; '{name}' is at "
                        f"{grain.value} grain."
                    ),
                    path="fill",
                )
            )
        combined = [
            label
            for label, present in (
                ("ROLLUP / CUBE", result.grouping is not None),
                ("having", bool(query.having)),
                ("a total", result.has_totals),
                (
                    "a cumulative metric over a reaggregate metric",
                    any(m.is_cumulative and m.cumulative_over_reaggregate for m in result.measures),
                ),
                (
                    f"a cumulative metric over a time dimension other than '{name}'",
                    any(
                        m.is_cumulative and m.cumulative_time_dimension != name
                        for m in result.measures
                    ),
                ),
                ("a period-over-period metric", result.has_pop),
                ("a window metric", result.has_window),
            )
            if present
        ]
        if combined:
            ctx.errors.append(
                SemanticError(
                    code="FILL_COMBINATION_NOT_SUPPORTED",
                    message=(
                        f"fill adds the empty periods after the query's rows are computed, "
                        f"which {', '.join(combined)} would have to read: it is not supported "
                        f"together with them."
                    ),
                    path="fill",
                )
            )

    @staticmethod
    def _warn_repeated_conformed_terms(ctx: _ResolutionContext) -> None:
        """Warn where a summed term reads only a fact conformed to a peer anchor.

        Anchored on a fact, a conformed value is its key's total, read once per
        anchor row. In a product with an anchor column that is right:
        ``SUM(r * S)`` is ``R * S`` per key. A term without one is added once
        per anchor row: ``SUM(r - S)`` is ``R - n * S``, and a key without
        anchor rows loses it. Anchored on the shared key itself there is one
        row per key, so nothing repeats.
        """
        overrides = path_overrides(ctx.result.use_path_names)
        resolved = {
            m.name: m for m in (*ctx.result.measures, *ctx.result.metric_components.values())
        }
        for name, anchor in ctx.result.anchored_measures.items():
            measure = ctx.model.effective_measures.get(name)
            resolved_measure = resolved.get(name)
            if measure is None or resolved_measure is None or measure.aggregation != "sum":
                continue
            repeated = [
                fact
                for fact in ctx.conformed_reach.get(name, {})
                if all(j.join_to != anchor for j in ctx.model.effective_joins(fact, overrides))
            ]
            conformed = {obj for fact in repeated for obj in ctx.conformed_reach[name][fact]}
            # The SUM may be wrapped: ``defaultValue`` renders COALESCE(SUM(...), 0).
            summed: list[Expr] = []

            def collect_sums(node: Expr, summed: list[Expr] = summed) -> Expr | None:
                if isinstance(node, FunctionCall) and node.name == "SUM":
                    summed.extend(node.args)
                    return node
                return None

            map_nodes(resolved_measure.expression, collect_sums)
            if not conformed or not any(
                _has_term_without_anchor(arg, conformed)[0] for arg in summed
            ):
                continue
            facts = ", ".join(f"'{fact}'" for fact in repeated)
            ctx.result.warnings.append(
                warning(
                    code=WarningCode.FAN_TRAP_RISK,
                    message=(
                        f"Measure '{name}' sums a term that reads only {facts}, conformed "
                        f"to the key it shares with its anchor '{anchor}'. That term is "
                        f"the key's total and is added once per '{anchor}' row: counted "
                        f"several times for a key with several, and not at all for a key "
                        f"with none."
                    ),
                    hint=(
                        f"Remove anchor: to conform both facts to the data object they "
                        f"share, or compute the term in a measure of its own on {facts} "
                        f"and combine the two with a metric."
                    ),
                    context={"measure": name, "anchor": anchor, "conformed": repeated},
                )
            )

    def _record_anchor(
        self,
        ctx: _ResolutionContext,
        name: str,
        measure: Measure,
        result: set[str],
    ) -> None:
        """Settle the grain a cross-fact measure is evaluated at, or refuse.

        A declared ``anchor:`` settles it. Otherwise the facts must share
        exactly one directly-joined object: several are several different
        answers, and the measure has to say which it means.
        """
        conformed = measure.source_objects
        anchor = effective_anchor(ctx.model, measure, ctx.result.use_path_names)
        if anchor is None:
            candidates = conform_key_candidates(ctx.model, measure, ctx.result.use_path_names)
            if len(candidates) != 1:
                ctx.errors.append(
                    SemanticError(
                        code="ANCHOR_REQUIRED_AMBIGUOUS_KEY",
                        message=(
                            f"Measure '{name}' reads {', '.join(sorted(conformed))}, which no "
                            f"join path reaches together, so each has to be aggregated to a key "
                            f"they share. "
                            + (
                                f"They share {', '.join(candidates)}, and conforming at each "
                                f"gives a different answer."
                                if candidates
                                else "They share no directly joined data object."
                            )
                        ),
                        path=f"measures.{name}",
                        hint=(
                            "Set anchor: on the measure to the data object whose grain the "
                            "expression should be evaluated at - one of the facts it reads, or "
                            "a data object all of them join to."
                            if candidates
                            else "Join the data objects to a common one, or read them in "
                            "separate measures and combine those with a metric."
                        ),
                    )
                )
                return
            anchor = candidates[0]
            ctx.result.warnings.append(
                warning(
                    code=WarningCode.CONFORMED_GRAIN_ASSUMED,
                    message=(
                        f"Measure '{name}' reads {', '.join(sorted(conformed))}, which no join "
                        f"path reaches together. Each was aggregated to '{anchor}', the only "
                        f"data object they both join to, and the expression evaluated once per "
                        f"'{anchor}' row."
                    ),
                    hint=(
                        "Set anchor: to evaluate per row of one of the facts instead, which "
                        "changes AVG / MIN / MAX, and a SUM with a term reading one fact alone."
                    ),
                    context={"measure": name, "conformedAt": anchor},
                )
            )

        ctx.result.anchored_measures[name] = anchor
        # Only the objects actually conformed leave the join requirements. An
        # object the anchor *can* reach is read directly, by an ordinary join,
        # so dropping it here left the expression naming a table the plan no
        # longer joined - visible only when nothing else in the query happened
        # to require it.
        result -= anchored_conformed_objects(ctx.model, measure, ctx.result.use_path_names)
        # So are the objects its pushed filters read: they are joined inside
        # the conformed subquery.
        # The conformed facts, and what the pushed filters join, are read in
        # subqueries: still tables the result depends on.
        conformed = anchored_conformed_objects(ctx.model, measure, ctx.result.use_path_names)
        ctx.result.subquery_objects.update(conformed)
        pushed, _ = split_conformed_filters(ctx.model, measure, ctx.result.use_path_names)
        reach = conformed_reach(ctx.model, measure, ctx.result.use_path_names)
        for fact in pushed:
            result -= reach[fact]
        result.add(anchor)

    def _get_measure_source_objects(self, ctx: _ResolutionContext, name: str) -> set[str]:
        """Extract all source data objects for a measure or metric."""
        result: set[str] = set()

        measure = ctx.model.effective_measures.get(name)
        if measure:
            for cref in measure.columns:
                if cref.view:
                    result.add(cref.view)
            if measure.expression:
                for obj_name, _col_name in find_qualified_refs(measure.expression):
                    result.add(obj_name)
            for fi in measure.filters:
                collect_measure_filter_objects(fi, result)
            # An anchored measure's independent facts are conformed into
            # subqueries by the planner, not joined. Reporting them here would
            # add them to the join requirements and, worse, make the multi-fact
            # check below flip the query into a CFL plan - whose UNION ALL puts
            # the two facts' columns on different rows, which is the exact
            # arrangement the anchor exists to avoid.
            # Gated on "needs a grain" rather than "has one": a measure that
            # needs one and cannot be given one has to be refused, and treating
            # that as "needs nothing" is what let it through to a CFL leg that
            # projected no such column.
            if needs_conforming(ctx.model, measure, ctx.result.use_path_names):
                self._record_anchor(ctx, name, measure, result)
            return result

        metric = ctx.model.metrics.get(name)
        if metric:
            if (
                metric.type in (MetricType.CUMULATIVE, MetricType.WINDOW, MetricType.REAGGREGATE)
                and metric.measure
            ):
                # Measure-based metric: source objects come from the referenced measure
                result.update(self._get_measure_source_objects(ctx, metric.measure))
            elif metric.expression:
                # Derived or PoP metric: parse expression for measure references
                measure_refs = find_measure_refs(metric.expression)
                for ref_name in measure_refs:
                    result.update(self._get_measure_source_objects(ctx, ref_name))

        return result

    # -- base object selection -----------------------------------------------

    @staticmethod
    def _collect_where_filter_objects(
        query: QueryObject,
        model: SemanticModel,
        waypoints: dict[str, dict[str, list[str]]] | None = None,
    ) -> dict[str, list[str]]:
        """Data objects the query's WHERE clause references, each with the
        fields that name it, in the order written.

        A filtered dimension with a ``via`` names its waypoint too, and the
        waypoint is recorded in *waypoints*: object → via → the fields naming it.

        Walks ``query.where`` recursively; each ``field`` is either a dimension
        name or a qualified ``DataObject.Column``. Measure names are skipped —
        those are HAVING predicates, evaluated after aggregation rather than
        joined into the FROM.

        ``EXISTS`` / ``NONEXISTS`` targets are skipped too: they compile to a
        correlated subquery, not a join, so they place no reachability demand on
        the base object.

        A predicate on a computed column demands whatever objects its expression
        reads as well — the predicate is only as reachable as the columns it
        compares.
        """
        found: dict[str, list[str]] = {}

        def add(objects: set[str] | list[str], field: str) -> None:
            for name in objects:
                fields = found.setdefault(name, [])
                if field not in fields:
                    fields.append(field)

        measure_names = model.effective_measures

        def visit(item: QueryFilterItem) -> None:
            if isinstance(item, QueryFilterGroup):
                for child in item.filters:
                    visit(child)
                return
            field = item.field
            if not field or field in measure_names or field in model.metrics:
                return
            dimension = model.dimensions.get(field)
            if dimension is not None:
                if dimension.view:
                    add([dimension.view], field)
                    add(model.column_reference_objects(dimension.view, dimension.column), field)
                    if dimension.via:
                        add([dimension.via], field)
                        if waypoints is not None:
                            vias = waypoints.setdefault(dimension.view, {})
                            vias.setdefault(dimension.via, []).append(field)
                return
            if "." in field:
                object_name, _, column_name = field.partition(".")
                object_name, column_name = object_name.strip(), column_name.strip()
                if object_name in model.data_objects:
                    add([object_name], field)
                    add(model.column_reference_objects(object_name, column_name), field)

        for entry in query.where:
            visit(entry)
        return found

    @staticmethod
    def _reanchor_if_unreachable(
        ctx: _ResolutionContext, best: str, filter_objects: set[str]
    ) -> str:
        """Re-anchor the base when the chosen measure source cannot reach the query.

        Anchoring on a measure's own source object is right whenever that object
        is the fact table. It is wrong when the measure lives on a *dimension*
        table: joins are declared many-to-one and traversed forward-only, so a
        base of ``Customers`` can reach nothing, and a query grouping
        ``Avg Customer Age`` by ``Category`` fails with
        ``UNREACHABLE_REQUIRED_OBJECT`` even though ``Sales`` joins to both.

        Such a query is not multi-fact — it is single-fact viewed from the wrong
        end. Re-anchoring on the common root that reaches every required object
        makes it plan as an ordinary star; the measure then sits on the replicated
        side of a forward join, where ``compiler.grain_dedup`` aggregates it over
        deduplicated rows.

        Deliberately narrow, so this can only turn an error into a result and
        never re-plan a query that already works:

        * With **one** measure source object, with several the chosen base
          reaches (Customers and the Regions it joins: one fact seen from
          its dimension end, as much as a single source is), or with several
          when the query's WHERE names an object the chosen base cannot reach.
          Otherwise multi-fact queries keep their existing base so CFL
          detection (which runs on it straight after) is untouched. With several sources and an
          unreachable filter object the existing base had no right answer: the
          filter was dropped, and a count of customers ``WHERE status = 'ok'``
          counted every customer. Rooted where the filter's rows are, it counts
          the customers that have such an order, as the single-source case
          already does.
        * Only when that base genuinely cannot reach the rest — the case that
          errors today.
        * Only when a common root actually exists; otherwise the original base
          is returned and the existing error still fires.

        *filter_objects* are the data objects the query's WHERE clause names.
        They are not in ``required_objects`` yet — filters resolve much later —
        but the base still has to reach them: a WHERE on an unreachable object
        is silently dropped downstream, which would answer a different question
        than the one asked. Static model filters are deliberately excluded; those
        are declared "apply where relevant", so they must not drag the base
        towards a table the query never mentioned.
        """
        graph = JoinGraph.of(ctx.model, use_path_names=ctx.result.use_path_names or None)
        sources = ctx.result.measure_source_objects
        # What a star on the base joins: also its one-to-one extensions (the
        # return of each shipment) and what they join (``_extension_reach``),
        # which neither repeat nor lose a row of the base. Re-anchored at the
        # returns, a shipment without a return was lost and a return without
        # a shipment counted.
        reached = graph.descendants(best) | _extension_reach(graph, best)
        # Measure sources the base reaches without multiplying its rows are one
        # fact, as a single source is, unless the star on the root they are
        # re-anchored on would lose their rows without children.
        one_fact = sources - {best} <= graph.descendants_without_fanout(
            best
        ) and QueryResolver._keeps_childless_parents(ctx, None)
        if not one_fact and filter_objects - {best} <= reached:
            return best

        wanted = ctx.result.required_objects | sources | filter_objects
        remaining = wanted - {best}
        if not remaining:
            return best
        if remaining <= reached:
            return best

        root = graph.find_common_root(wanted | {best})
        if not root:
            return best
        # ``find_common_root`` falls back to a Steiner centre when no single
        # ancestor covers everything, so its answer is a best effort rather than
        # a guarantee. Re-anchor only on a root that genuinely reaches the whole
        # query; otherwise keep the original base and let the existing
        # unreachable error or filter skip stand.
        if wanted <= graph.descendants(root) | {root}:
            return root
        return best

    @staticmethod
    def _value_sources(ctx: _ResolutionContext) -> set[str]:
        """The objects the measures' values come from: one only a measure
        filter reads is no source of a row, unless the value reads no column
        (``expression: "1"``), whose rows are those its filter keeps
        (``measure_row_objects``). A reaggregate metric's are its measure's,
        at the bottom of its stages; the measures of its ``having`` are its
        first stage's, a query of its own, not the query's."""
        names = [m.name for m in ctx.result.measures] + list(ctx.result.metric_components)
        sources: set[str] = set()
        for name in names:
            measure = ctx.model.effective_measures.get(name)
            if measure is None and (reaggregated := ctx.model.reaggregated_measure(name)):
                measure = reaggregated[1]
            if measure is not None:
                sources |= measure_row_objects(measure)
        return sources

    @staticmethod
    def _keeps_childless_parents(ctx: _ResolutionContext, base: str | None) -> bool:
        """Whether a star on *base* keeps the other measure sources' rows
        without children: under ROLLUP / CUBE, for one such source only (see
        :meth:`_childless_obstacle`). *base* ``None`` is an object that is no
        measure source."""
        others = ctx.result.measure_source_objects - {base}
        return ctx.result.grouping is None or len(others) <= 1

    @staticmethod
    def _parent_of(ctx: _ResolutionContext, name: str, reached: set[str]) -> str | None:
        """The object a measure's values come from, when that is one object the
        base reaches: a measure read through the base's rows. Not a measure
        that reads the base itself (``Orders.Amount * Customers.Credit`` is
        evaluated per order row), and not the objects only its filter reads."""
        measure = ctx.model.effective_measures.get(name)
        if measure is None:
            return None
        sources = measure.source_objects
        if len(sources) != 1:
            return None
        source = next(iter(sources))
        return source if source in reached else None

    @staticmethod
    def _reads_beyond(ctx: _ResolutionContext, name: str) -> bool:
        """Whether a measure's filter reads an object besides its source."""
        measure = ctx.model.effective_measures.get(name)
        if measure is None or not measure.filters:
            return False
        objects: set[str] = set()
        for item in measure.filters:
            collect_measure_filter_objects(item, objects)
        return bool(objects - measure.source_objects)

    def _plan_parents_without_children(
        self, ctx: _ResolutionContext, required: frozenset[str] = frozenset()
    ) -> None:
        """Add the parents without child rows when no WHERE asks for them.

        A query based on the orders reads the customers through their orders,
        so a customer measure beside an order measure lost every customer
        without one: ``Customers Count`` was 3 alone and 2 beside ``Revenue``.
        A measure's value must not depend on what else is selected, so those
        customers are added as a leg of their own, as for a WHERE that admits
        them; grouped by an order column, they are its NULL group.

        A measure filter on the orders is evaluated for them with every order
        column NULL: ``order_id notset`` holds, ``order_id set`` does not. A
        shape the leg cannot express (measures on several such objects,
        ``ROLLUP`` / ``CUBE``, period-over-period, a nested object) keeps the
        plan as it was, unless such a filter can hold for them
        (:mod:`compiler.null_rejection`): that measure would then be answered
        without the only rows it accepts, and is refused
        (``FILTER_ADMITS_ROWS_WITHOUT``) instead.
        """
        base = ctx.result.base_object
        graph = ctx.graph
        if graph is None or (ctx.result.allow_fan_out and not required):
            return
        reached = graph.descendants(base)
        names = [m.name for m in ctx.result.measures] + list(ctx.result.metric_components)
        admitting: dict[str, str] = {}
        for name in names:
            measure = ctx.model.effective_measures.get(name)
            if measure is None or not measure.filters or measure.allow_fan_out:
                continue
            parent = self._parent_of(ctx, name, reached)
            if parent is None:
                continue
            filter_objects: set[str] = set()
            for item in measure.filters:
                collect_measure_filter_objects(item, filter_objects)
            children = filter_objects - graph.descendants(parent) - {parent}
            if not children:
                continue
            gate = build_measure_filter_condition(measure.filters, ctx.model, [])
            if gate is not None and can_hold_without(gate, children):
                admitting[name] = parent

        parents = sorted(
            {parent for name in names if (parent := self._parent_of(ctx, name, reached))} | required
        )
        joined = {base} | {step.reached for step in ctx.result.join_steps}
        legs: list[ChildlessLeg] = []
        for parent in parents:
            needed = sorted(name for name, owner in admitting.items() if owner == parent)
            # A WHERE on what the query joins outside the parent (the sale
            # year) holds for none of these rows, which read it NULL: nothing
            # to add.
            outside = joined - joined_beneath(ctx.result.join_steps, parent)
            if any(not can_hold_without(wf.expression, outside) for wf in ctx.result.where_filters):
                continue
            reason = self._childless_obstacle(
                ctx, parent, parents, names, reached, bool(needed) or parent in required
            )
            if reason is None:
                legs.append(
                    ChildlessLeg(
                        parent=parent,
                        child=base,
                        children=frozenset(
                            {base} | (reached - graph.descendants(parent) - {parent})
                        ),
                    )
                )
            elif parent in required:
                ctx.errors.append(
                    SemanticError(
                        code="FILTER_ADMITS_ROWS_WITHOUT",
                        message=(
                            f"The WHERE can hold for a row of '{parent}' with no '{base}' "
                            f"rows (an OR with another condition, a NOT, or an IS NULL), and "
                            f"such rows cannot be added to this query: {reason}. Answered "
                            f"from the '{base}' rows alone, they would be left out without "
                            f"a word."
                        ),
                        path="where",
                        hint=(
                            "Write the condition as 'exists' / 'nonexists', which tests for "
                            "a matching row and keeps the ones without any."
                        ),
                    )
                )
            elif needed:
                measures = ", ".join(f"'{name}'" for name in needed)
                ctx.errors.append(
                    SemanticError(
                        code="FILTER_ADMITS_ROWS_WITHOUT",
                        message=(
                            f"The filter of {measures} can hold for a row of '{parent}' with "
                            f"no '{base}' rows (an IS NULL, a NOT, or an OR with another "
                            f"condition), and such rows cannot be added to this query: "
                            f"{reason}. Answered from the '{base}' rows alone, they would be "
                            f"left out without a word."
                        ),
                    )
                )
            # Otherwise the plan stays as it was for this parent.
        ctx.result.childless_legs = legs

    def _childless_obstacle(
        self,
        ctx: _ResolutionContext,
        parent: str,
        parents: list[str],
        names: list[str],
        reached: set[str],
        needed: bool,
    ) -> str | None:
        """Why *parent*'s rows without children cannot be added, if they cannot."""
        base = ctx.result.base_object
        graph = ctx.graph
        assert graph is not None
        if len(parents) > 1 and ctx.result.grouping is not None:
            return "measures on several such objects under ROLLUP / CUBE"
        if any(
            ((obj := ctx.model.data_objects.get(name)) is not None and obj.is_nested)
            or ctx.model.unnest_root(name) != name
            for name in (parent, base)
        ) or any(
            # Reached through an array: no table to correlate a NOT EXISTS on.
            ctx.model.unnest_root(name) != name and parent in graph.descendants(name)
            for name in reached
        ):
            return "a nested data object is involved"
        if not needed and any(
            (measure := ctx.model.effective_measures.get(name)) is not None
            and measure.allow_fan_out
            and parent in measure.source_objects
            for name in names
        ):
            # Its rows are read as the joins replicate them, on purpose; the
            # leg is joined to deduplicated rows only.
            return "a measure on it sets allowFanOut"
        if (
            not needed
            and ctx.result.grouping is not None
            and all(
                self._reads_beyond(ctx, name)
                for name in names
                if self._parent_of(ctx, name, reached) == parent
            )
        ):
            # Under ROLLUP / CUBE the groups are read from the parent's
            # unfiltered measures; a measure filtered on another object reads
            # fewer rows and cannot list them.
            return "every measure on it is filtered on another object"
        return None

    def _plan_rows_without_children(self, ctx: _ResolutionContext) -> None:
        """Add the parents without child rows a WHERE accepts, or refuse.

        Measures on the *one* side of a join (customers) with a WHERE on the
        *many* side (orders) are answered from the order rows, the customer
        measures deduplicated. A customer counts only through an order the
        predicate accepts, so one without orders is left out: right for
        ``status = 'ok'``, which no such customer satisfies, and wrong for
        ``tier = 'gold' OR status = 'ok'`` or ``order_id IS NULL``, which one
        does.

        The answer meant is ``customers LEFT JOIN orders WHERE <predicate>``,
        each customer once. Its customers are the ones with an order the
        predicate accepts - the plan as it stands - and the ones without orders
        for which the predicate holds with every order column NULL. When that
        second set can be non-empty (:mod:`compiler.null_rejection`), the plan
        gets a leg for it (:attr:`ResolvedQuery.childless_legs`, one per such
        object, built by
        ``grain_dedup``): the two sets do not overlap, and the new leg never
        joins the orders, so neither multiplies the other.

        A shape the leg cannot express is refused instead
        (``FILTER_ADMITS_ROWS_WITHOUT``): a period-over-period metric, a nested
        object on either side, or measures on several such objects under
        ``ROLLUP`` / ``CUBE``.
        """
        if ctx.result.requires_cfl or ctx.graph is None:
            return
        # One only a measure filter reads is handled with that filter.
        sources = self._value_sources(ctx)
        if not sources:
            return
        read: set[str] = set()
        for wf in ctx.result.where_filters:
            collect_referenced_tables(wf.expression, read)
        # A one-to-one extension of the source (the return of each shipment)
        # is joined at the source's grain, keeping a row without one: no row
        # of the source is missing.
        unreached = {
            source: read - ctx.graph.descendants(source) - _extension_reach(ctx.graph, source)
            for source in sources
        }
        children = set().union(*unreached.values())
        combined: Expr | None = None
        for wf in ctx.result.where_filters:
            combined = (
                wf.expression
                if combined is None
                else BinaryOp(left=combined, op="AND", right=wf.expression)
            )
        if not children or combined is None:
            # No WHERE asks for parents without children; a measure, or its
            # filter, still may.
            self._plan_parents_without_children(ctx)
            return

        base = ctx.result.base_object
        graph = ctx.graph
        where = combined
        # One leg per object the measures read that cannot reach what the WHERE
        # reads, for which the WHERE can hold with those columns NULL: each on
        # its own, since ``Category = games OR Tier = gold`` holds for a
        # customer without orders and for a product never ordered, but not
        # with both sides NULL at once.
        parents = sorted(
            source
            for source, missing in unreached.items()
            if missing and can_hold_without(where, missing)
        )
        if not parents:
            self._plan_parents_without_children(ctx)
            return
        reason: str | None = None
        for parent in parents:
            if len(parents) > 1 and ctx.result.grouping is not None:
                reason = "measures on several such objects under ROLLUP / CUBE"
            elif parent == base or parent not in graph.descendants(base):
                reason = f"'{parent}' is not reached from '{base}'"
            elif any(
                (obj := ctx.model.data_objects.get(name)) is not None and obj.is_nested
                for name in (parent, base)
            ):
                reason = "a nested data object is involved"
            if reason is not None:
                break
        if reason is None:
            # These parents need their rows; every other one the measures read
            # through the base keeps them too, as without a WHERE.
            self._plan_parents_without_children(ctx, required=frozenset(parents))
            return

        objects = ", ".join(f"'{name}'" for name in sorted(children))
        ctx.errors.append(
            SemanticError(
                code="FILTER_ADMITS_ROWS_WITHOUT",
                message=(
                    f"The WHERE can hold for a row with no {objects} rows (an OR with "
                    f"another condition, a NOT, or an IS NULL), and such rows cannot be "
                    f"added to this query: {reason}. Answered from the {objects} rows "
                    f"alone, they would be left out without a word."
                ),
                path="where",
                hint=(
                    f"Write the condition on {objects} as 'exists' / 'nonexists', which "
                    f"tests for a matching row and keeps the ones without any."
                ),
            )
        )

    def _reject_unsupported_nested_shapes(
        self, ctx: _ResolutionContext, touched_objects: set[str]
    ) -> None:
        """Refuse the two nested shapes the planner cannot render yet.

        **A nested object in a union leg.** Each CFL leg picks its own root and
        builds its own FROM, and neither knows how to carry an unnest, so the
        leg would select from a table the object does not have. Two nested
        objects in one query are meant to *become* that union; this is what has
        to land first.

        **A nested object whose parent is itself nested.** An unnest names its
        parent's array column, and where the parent is an element rather than a
        row that reference is not a column at all: Snowflake's ``FLATTEN`` row
        exposes the element under ``value``, so the array is ``p.value:"Parts"``
        and ``p."Parts"`` does not compile, and MySQL's ``JSON_TABLE`` projects
        only the scalar columns it was told to extract, so the array is not
        there to read. Reaching it needs a per-dialect parent-element access
        that is designed and measured on its own; until then the shape is
        refused rather than emitted as SQL two engines reject and five have
        never been asked.

        Both are refused rather than compiled, because the alternative is SQL
        naming a table that does not exist or - worse, and this is what the
        filter case actually did - a plausible number from unfiltered rows.
        """
        multi_fact = ctx.result.requires_cfl or ctx.result.dimensions_exclude
        for name in sorted(touched_objects):
            obj = ctx.model.data_objects.get(name)
            source = obj.nested_in if obj is not None else None
            if source is None:
                continue
            parent = ctx.model.data_objects.get(source.data_object)
            if parent is not None and parent.is_nested:
                ctx.errors.append(
                    SemanticError(
                        code="NESTED_WITHIN_NESTED_UNSUPPORTED",
                        message=(
                            f"Data object '{name}' is nested in '{source.data_object}', which "
                            f"is itself nested. An unnest names its parent's array column, and "
                            f"where the parent is an array element rather than a row, that "
                            f"reference is spelled differently on every engine - so this "
                            f"compiles to SQL some of them reject."
                        ),
                        path=f"dataObjects.{name}.nestedIn",
                        hint=(
                            "Nest the object directly in the table's own object, or read the "
                            "inner array through a flattening view by declaring 'code' "
                            "alongside 'nestedIn'."
                        ),
                    )
                )
                continue
            if multi_fact:
                ctx.errors.append(
                    SemanticError(
                        code="NESTED_OBJECT_IN_MULTI_FACT",
                        message=(
                            f"Data object '{name}' takes its rows by unnesting "
                            f"'{source.data_object}.{source.column}', and this "
                            f"query is planned as a union of independent facts, where each "
                            f"leg selects from a table of its own. A nested object has none."
                        ),
                        path="select",
                        hint=(
                            "Query the nested object with measures from its own parent only, "
                            "or read it through a flattening view by declaring 'code' "
                            "alongside 'nestedIn'."
                        ),
                    )
                )

    def _select_base_object(
        self, ctx: _ResolutionContext, filter_objects: set[str] | None = None
    ) -> str:
        """Select the base (fact) object, which is never a nested one.

        A ``nestedIn`` object has no table: its rows are an array column on its
        parent, reached by an unnest that names the parent. Every route into
        this function can nominate one anyway - it is a measure source like any
        other, and the "prefer the object with the most joins" fallback does not
        look at where rows come from - so the answer is mapped up to the nearest
        ancestor a FROM clause can name, which reaches everything the nested
        object does and more.
        """
        return ctx.model.unnest_root(self._choose_base_object(ctx, filter_objects))

    def _choose_base_object(
        self, ctx: _ResolutionContext, filter_objects: set[str] | None = None
    ) -> str:
        """Prefer measure source objects with the most joins, then the widest reach."""
        # An anchored measure has already been told which grain to run at, and
        # the planner joins its conformed subqueries against that object. Moving
        # the base elsewhere leaves those joins referencing a table no longer in
        # the FROM. Where the anchor cannot reach the query's other objects the
        # query is genuinely unanswerable at that grain, and the reachability
        # check below says so - which is more use than a binder error.
        anchors = set(ctx.result.anchored_measures.values())
        if len(anchors) == 1:
            return next(iter(anchors))

        if ctx.result.measure_source_objects:
            # Among the measure sources, prefer one that can actually reach the
            # others. "Most joins" alone picks the busiest fact, which is not
            # the same thing: a measure reading Sales and Returns, where the
            # declared join runs Returns -> Sales, has to be based on Returns,
            # because Sales reaches Returns only by traversing that join
            # backwards. Basing it on Sales left the join path empty and the SQL
            # said AVG("Sales"."salesamount" * "Returns"."returnquantity") over
            # a FROM with no Returns in it.
            #
            # Where nothing reaches everything the facts are genuinely
            # independent, and the fallback below leaves CFL and the conformed
            # anchor path to deal with them.
            #
            # Only a measure that *by itself* reads several objects constrains
            # the base, because only it needs them on one row. Constraining on
            # the union of every measure's objects instead re-bases ordinary
            # multi-fact queries: two independent measures would base at
            # whichever fact reaches the other, and the reached fact's rows
            # would then repeat once per row of the base. That is the fanout
            # those queries stay on CFL to avoid.
            spanning: set[str] = set()
            for resolved_measure in ctx.result.measures:
                model_measure = ctx.model.effective_measures.get(resolved_measure.name)
                if model_measure is None:
                    continue
                # A measure filter is evaluated on the same row as the value it
                # gates (``CASE WHEN <filter> THEN value END``), so its objects
                # have to be on that row too. Left out, a filter on Orders
                # gating a Customers value based the query on Customers and
                # named "orders" in a FROM that never joins it.
                objects = set(model_measure.source_objects)
                for item in model_measure.filters:
                    collect_measure_filter_objects(item, objects)
                if len(objects) > 1:
                    spanning |= objects

            sources = ctx.result.measure_source_objects
            candidates = sorted(sources)
            graph = JoinGraph.of(ctx.model, use_path_names=ctx.result.use_path_names or None)
            if spanning:
                # A source reaches its one-to-one extensions as well (the
                # return of each shipment, which a shipments measure's
                # condition reads), on its own rows. Of those reaching
                # everything, one a measure's value is read from, whose rows
                # the measure counts: a star on the returns read the
                # shipments' measures from the returns' rows, losing a
                # shipment without a return and counting a return without a
                # shipment.
                candidates = [
                    name
                    for name in candidates
                    if spanning <= graph.descendants(name) | _extension_reach(graph, name)
                ]
                values = self._value_sources(ctx)
                candidates = [name for name in candidates if name in values] or candidates
                if not candidates:
                    # No source reaches the rest, but an object beside them may:
                    # a Customers value gated by a Products filter is on one row
                    # only through the Orders that join both.
                    root = graph.find_common_root(spanning)
                    if root and spanning <= graph.descendants(root) | {root}:
                        return root
                    candidates = sorted(sources)

            # Most joins first; between equals, the one reaching more of the
            # query. Customers and Orders with one join each, under a dimension
            # on Orders: Customers, first by name, cannot reach Orders, and the
            # one join tree was planned as independent facts. Reached without
            # multiplying the candidate's rows, and only where its star keeps
            # the other sources' rows without children. A candidate that
            # reaches some measure source only by multiplying its rows has no
            # reach at all: a star on it fans that measure out, where CFL
            # keeps it whole.
            wanted = ctx.result.required_objects | sources | (filter_objects or set())
            best = ""
            best_rank = (-1, -1)
            for obj_name in candidates:
                obj = ctx.model.data_objects.get(obj_name)
                safe = graph.descendants_without_fanout(obj_name) | {obj_name}
                reach = (
                    len(wanted & safe)
                    if sources <= safe and self._keeps_childless_parents(ctx, obj_name)
                    else 0
                )
                rank = (len(obj.joins) if obj else 0, reach)
                if rank > best_rank:
                    best = obj_name
                    best_rank = rank
            if best:
                return self._reanchor_if_unreachable(ctx, best, filter_objects or set())

        # Dimension-only: use JoinGraph to find the deepest ancestor
        # (possibly an intermediate fact/bridge table) that can reach
        # all required dimension objects via directed join paths.
        # (See ``_reanchor_if_unreachable`` — the same idea, applied when a
        # measure pinned the base to an object that cannot reach the rest.)
        if len(ctx.result.required_objects) > 1:
            graph = JoinGraph.of(ctx.model, use_path_names=ctx.result.use_path_names or None)
            root = graph.find_common_root(ctx.result.required_objects)
            if root:
                return root

        for obj_name in sorted(ctx.result.required_objects):
            obj = ctx.model.data_objects.get(obj_name)
            if obj and obj.joins:
                return obj_name

        if ctx.result.required_objects:
            return next(iter(sorted(ctx.result.required_objects)))
        if ctx.model.data_objects:
            return next(iter(ctx.model.data_objects))
        return ""

    # -- usePathNames validation ---------------------------------------------

    @staticmethod
    def _route_filtered_roles(
        ctx: _ResolutionContext, waypoints: dict[str, dict[str, list[str]]]
    ) -> None:
        """Route each filtered dimension's object through its ``via``.

        The query joins an object once, so its filters and selected fields
        must agree on the role: ``Fact Date`` (via ``Fact``) and ``C Date``
        (via ``C``) on one ``Dates`` would both bind to whichever route won,
        and which one did followed the order of the filters. Two waypoints
        are refused instead, as two equally near routes are.
        """
        for obj_name, vias in waypoints.items():
            # Every role selected on it, not the last one: which came last is
            # the order of the selection, not an answer.
            selected = set(ctx.selected_roles.get(obj_name, {}))
            if len(vias) == 1 and (not selected or set(vias) <= selected):
                if not selected:
                    ctx.result.via_constraints[obj_name] = next(iter(vias))
                continue
            fields = [field for named in vias.values() for field in named]
            roles = sorted({*vias, *selected})
            ctx.errors.append(
                SemanticError(
                    code="AMBIGUOUS_JOIN_PATH",
                    message=(
                        f"Filter field {', '.join(repr(f) for f in fields)} reads "
                        f"'{obj_name}' through "
                        f"{' and '.join(repr(r) for r in roles)}. The query joins "
                        f"'{obj_name}' once, so it can read it in one role only."
                    ),
                    path="where",
                    hint=(
                        "Filter one role per query, or declare each role with 'via' "
                        "and 'pathName' so each joins its own copy of the table."
                    ),
                )
            )

    @staticmethod
    def _refuse_roles_not_followed(ctx: _ResolutionContext) -> None:
        """Refuse a role the plan could not follow: its ``via`` is not on the
        way from the base to its data object.

        The plan reaches the ``via`` only through the object itself (``D2 by
        D1``, where ``D1`` hangs off ``D2``), so it enters the object another
        way, and the dimension showed another role's rows. A role only a
        conformed fact reaches is that fact's subquery's to follow, and a path
        the query names may be another fact's.
        """
        base = ctx.result.base_object
        for name, way in sorted(ctx.result.via_constraints.items()):
            if (
                not isinstance(way, str)
                or isinstance(way, Named)
                or name == base
                or name not in ctx.joined_objects
                or ctx.subquerys_role(name, way)
            ):
                continue
            route = query_route(ctx.result.join_steps, base, name) or []
            if way in {base, *(step.from_object for step in route)}:
                continue
            fields = [
                *(d.name for d in ctx.result.dimensions if d.object_name == name and d.via == way),
                *ctx.selected_roles.get(name, {}).get(way, []),
            ]
            named = ", ".join(f"'{field}'" for field in dict.fromkeys(fields)) or f"'{name}'"
            ctx.errors.append(
                SemanticError(
                    code="UNREACHABLE_REQUIRED_OBJECT",
                    message=(
                        f"{named} reads '{name}' through '{way}', which this query reaches "
                        f"only through '{name}' itself, so it cannot enter '{name}' from there."
                    ),
                    path="select.dimensions",
                    hint=f"Select a measure whose data object reaches '{way}' on its own.",
                )
            )

    @staticmethod
    def _refuse_selected_roles(ctx: _ResolutionContext) -> None:
        """Refuse two selected roles of one object in a plan with one fact.

        ``Fact Date`` (via ``Fact``) and ``C Date`` (via ``C``) on one
        ``Dates``: the plan joins ``Dates`` once, so both columns showed the
        role whose dimension was selected last. A query over several facts
        keeps them: each fact's leg projects the role it reaches and pads the
        other. Declared with ``pathName``, each role is its own object.
        """
        if ctx.result.requires_cfl:
            return
        for obj_name, roles in sorted(ctx.selected_roles.items()):
            if len(roles) < 2:
                continue
            names = ", ".join(repr(name) for named in roles.values() for name in named)
            ctx.errors.append(
                SemanticError(
                    code="AMBIGUOUS_JOIN_PATH",
                    message=(
                        f"{names} read '{obj_name}' through "
                        f"{' and '.join(repr(via) for via in sorted(roles))}. The query "
                        f"joins '{obj_name}' once, so it reads it in one role only."
                    ),
                    path="select.dimensions",
                    hint=(
                        "Select one role per query, or declare each role with 'via' and "
                        "'pathName' so each joins its own copy of the table."
                    ),
                )
            )

    @staticmethod
    def _use_path_names_as_waypoints(ctx: _ResolutionContext, query: QueryObject) -> None:
        """Each ``usePathNames`` entry routes its target through its source.

        Naming the path from ``C`` to ``Dates`` says how this query reaches
        ``Dates``: through ``C``, as a ``via:`` waypoint would, and not through
        another object that also joins it. A dimension's own ``via`` is the
        more specific statement and is kept.

        Paths named to one target from several objects (each fact its own
        shipping date) are kept as a set: each plan, the base's or a union
        leg's, takes the one it reaches, and one reaching two is refused
        (``JoinGraph.find_join_path``). Picking the first listed made the
        answer follow the order of the entries.
        """
        for target, way in path_waypoints(query.use_path_names).items():
            ctx.result.via_constraints.setdefault(target, way)

    @staticmethod
    def _filter_objects_to_plan(
        ctx: _ResolutionContext, filter_fields: dict[str, list[str]]
    ) -> set[str]:
        """The WHERE objects joined in the query's one join plan, of
        *filter_fields*: object → the fields naming it.

        Not one an anchored measure reaches by conforming, nor one only fields
        read in such a fact's role name: their filters are applied inside that
        fact's subquery (``_push_filters_into_conformed_facts``), not on a join
        from the base.
        """
        return {
            name
            for name, fields in filter_fields.items()
            if not ctx.read_by_conforming(name)
            and not all(
                ctx.conformed_alone(name, dim.via if dim is not None else None)
                for dim in map(ctx.model.dimensions.get, fields)
            )
        }

    def _validate_use_path_names(
        self, ctx: _ResolutionContext, use_path_names: list[UsePathName]
    ) -> None:
        """Validate usePathNames references.

        Two path names for one ``(source, target)`` pair are refused: the
        query joins that pair once, and the order of the entries decided
        which one it was.
        """
        named: dict[tuple[str, str], set[str]] = {}
        for upn in use_path_names:
            named.setdefault((upn.source, upn.target), set()).add(upn.path_name)
        for (source, target), paths in sorted(named.items()):
            if len(paths) > 1:
                ctx.errors.append(
                    SemanticError(
                        code="AMBIGUOUS_JOIN_PATH",
                        message=(
                            f"usePathNames names {' and '.join(repr(p) for p in sorted(paths))} "
                            f"for the join from '{source}' to '{target}'. The query joins "
                            f"them once, so it uses one path only."
                        ),
                        path="usePathNames",
                        hint=(
                            "Name one path per pair, or declare each role as a dimension "
                            "with 'via' and 'pathName'."
                        ),
                    )
                )
        for upn in use_path_names:
            if upn.source not in ctx.model.data_objects:
                ctx.errors.append(
                    SemanticError(
                        code="UNKNOWN_DATA_OBJECT",
                        message=f"usePathNames references unknown data object '{upn.source}'",
                        path="usePathNames",
                    )
                )
                continue
            if upn.target not in ctx.model.data_objects:
                ctx.errors.append(
                    SemanticError(
                        code="UNKNOWN_DATA_OBJECT",
                        message=f"usePathNames references unknown data object '{upn.target}'",
                        path="usePathNames",
                    )
                )
                continue
            source_obj = ctx.model.data_objects[upn.source]
            found = any(
                j.join_to == upn.target and j.secondary and j.path_name == upn.path_name
                for j in source_obj.joins
            )
            if not found:
                ctx.errors.append(
                    SemanticError(
                        code="UNKNOWN_PATH_NAME",
                        message=(
                            f"No secondary join with pathName '{upn.path_name}' "
                            f"from '{upn.source}' to '{upn.target}'"
                        ),
                        path="usePathNames",
                    )
                )

    # -- static model filters ------------------------------------------------

    def _resolve_static_filter(
        self, ctx: _ResolutionContext, mf: ModelFilter
    ) -> ResolvedFilter | None:
        """Resolve a static model filter to a physical WHERE expression.

        Silently skips filters on data objects that are unreachable from the
        query's join graph — they are simply irrelevant to the current query.
        """
        return filter_resolution.resolve_static_filter(self, ctx, mf)

    # -- filters -------------------------------------------------------------

    def _resolve_filter_object(
        self,
        ctx: _ResolutionContext,
        obj_name: str,
        filter_path: str,
        _field_label: str,
        *,
        static: bool = False,
    ) -> bool:
        """Ensure *obj_name* is joined; auto-extend if reachable.

        An unreachable object refuses a query filter and skips a static one;
        see ``filter_resolution.resolve_filter_object``.
        """
        return filter_resolution.resolve_filter_object(
            self, ctx, obj_name, filter_path, _field_label, static=static
        )

    def _resolve_filter_item(
        self, ctx: _ResolutionContext, item: QueryFilterItem, *, is_having: bool
    ) -> ResolvedFilter | None:
        """Resolve a filter item (leaf or group) to a physical expression."""
        return filter_resolution.resolve_filter_item(self, ctx, item, is_having=is_having)

    def _resolve_filter_group(
        self, ctx: _ResolutionContext, group: QueryFilterGroup, *, is_having: bool
    ) -> ResolvedFilter | None:
        """Resolve a filter group recursively, combining with AND/OR."""
        return filter_resolution.resolve_filter_group(self, ctx, group, is_having=is_having)

    def _resolve_filter(
        self, ctx: _ResolutionContext, qf: QueryFilter, *, is_having: bool
    ) -> ResolvedFilter | None:
        """Resolve a query filter to a physical expression.

        Filter fields can reference:
        1. A dimension name (e.g. ``"Order Priority"``)
        2. A qualified column ``"DataObject.Column"`` (e.g. ``"Orders.Order Priority"``)
        3. For HAVING filters, a measure name (e.g. ``"Revenue"``)

        If the referenced data object is reachable but not yet joined, the
        join path is auto-extended.
        """
        return filter_resolution.resolve_filter(self, ctx, qf, is_having=is_having)

    # -- order by ------------------------------------------------------------

    def _resolve_order_by_field(
        self, ctx: _ResolutionContext, field_name: str, select_count: int
    ) -> Expr | None:
        """Resolve an order-by field to its expression."""
        return filter_resolution.resolve_order_by_field(self, ctx, field_name, select_count)


class ResolutionError(Exception):
    """Raised when query resolution encounters errors."""

    def __init__(self, errors: list[SemanticError]) -> None:
        self.errors = errors
        messages = "; ".join(e.message for e in errors)
        super().__init__(f"Resolution errors: {messages}")
