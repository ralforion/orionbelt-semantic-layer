# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Arrow schema a model *declares* for a query's result.

Separate from what a warehouse happens to return. An engine answers in the
types it has, and those are not always the ones the model named: MySQL has no
boolean, so a declared one arrives as ``int64`` 1; Dremio returns ``date`` as
``date64[ms]`` where the other seven give ``date32[day]``; ClickHouse has no
naive ``DateTime``, so a declared wall clock arrives zoned. Reconciling those
against the declaration is what keeps a column's type a property of the model
rather than of whichever engine is behind it today.

This lived in ``ob_flight`` and so applied only to Flight, which is why REST
and pgwire still hand the driver's type straight through. It is model
knowledge, not transport knowledge, so it belongs here and the driver imports
it - the direction a driver depending on core should run.

pyarrow is imported inside the functions rather than at module scope: it is an
extra rather than a core dependency, and importing this module must not be the
thing that decides whether a deployment has it. See
``db_executor.ensure_arrow`` for who guarantees it is loaded.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Arrow's widest ``decimal128`` / ``decimal256`` precision. A declared width
#: past the latter is one OBML permits and Arrow cannot hold.
DECIMAL128_MAX_PRECISION = 38
DECIMAL256_MAX_PRECISION = 76

#: Aggregations the compiler types structurally as ``bigint``, whatever the
#: model's numeric default says. Mirrors ``compiler.type_resolver``.
_COUNT_AGGREGATIONS = frozenset({"COUNT", "COUNT_DISTINCT"})


@functools.cache
def _obml_type_map() -> dict[str, Any]:
    """OBML abstract type -> Arrow type. Covers the full ``DataType`` enum.

    ``int`` maps to ``int64`` rather than ``int32``: OBML's ``int`` is 64-bit,
    and the probe measures engines against that.
    """
    import pyarrow as pa

    return {
        "string": pa.utf8(),
        "json": pa.utf8(),
        "int": pa.int64(),
        "float": pa.float64(),
        "decimal": pa.decimal128(38, 10),
        "boolean": pa.bool_(),
        "date": pa.date32(),
        "datetime": pa.timestamp("us"),
        "time": pa.utf8(),
        "time_tz": pa.utf8(),
        "timestamp": pa.timestamp("us"),
        "timestamp_tz": pa.timestamp("us", tz="UTC"),
    }


def obml_type_to_arrow(type_name: str | None) -> Any:
    """Map an OBML type name to an Arrow type, defaulting to utf8."""
    import pyarrow as pa

    if not type_name:
        return pa.utf8()
    return _obml_type_map().get(type_name, pa.utf8())


def decimal_arrow_type(precision: int, scale: int, *, exact: bool = False) -> Any:
    """Arrow decimal type wide enough for ``(precision, scale)``.

    Preserves NUMERIC precision that ``float64`` would round away past ~15-16
    significant digits (issue #136). Prefers ``decimal128`` (max precision 38,
    the broadest Arrow-client support - arrow-js, JDBC, ODBC), widens to
    ``decimal256`` (max 76) once precision exceeds 38, and falls back to
    ``float64`` beyond 76 - a width no real NUMERIC column reaches.

    Unless ``exact`` is set the maximum precision of the chosen width is used,
    so a column whose *sampled* rows under-represent its true magnitude cannot
    overflow a later row. ``exact`` keeps the given precision and is used when
    it comes from an authoritative declared type (the DB enforces the bound).
    """
    import pyarrow as pa

    scale = max(0, scale)
    precision = max(precision, scale, 1)
    if precision <= DECIMAL128_MAX_PRECISION:
        return pa.decimal128(precision if exact else DECIMAL128_MAX_PRECISION, scale)
    if precision <= DECIMAL256_MAX_PRECISION:
        return pa.decimal256(precision if exact else DECIMAL256_MAX_PRECISION, scale)
    return pa.float64()


def column_arrow_type(column: Any, type_name: str | None = None) -> Any:
    """The Arrow type a data-object *column* arrives as.

    *type_name* is the OBML type it is read as, the column's own
    ``abstractType`` by default. A ``decimal`` read of a column that declares
    ``sqlPrecision`` and ``sqlScale`` takes that width: the engine returns the
    column at it, and ``decimal128(38, 10)`` cannot hold a scale of 12 - Arrow
    refuses to rescale 0.123456789012, so the stream contradicts the schema
    that advertised it.
    """
    if type_name is None:
        abstract_type = getattr(column, "abstract_type", None)
        type_name = getattr(abstract_type, "value", abstract_type)
    precision = getattr(column, "sql_precision", None)
    scale = getattr(column, "sql_scale", None)
    if type_name == "decimal" and isinstance(precision, int) and isinstance(scale, int):
        from orionbelt.models.types import decimal_width

        return decimal_arrow_type(*decimal_width(precision, scale), exact=True)
    return obml_type_to_arrow(type_name)


def dimension_arrow_type(dimension: Any, model: Any) -> Any:
    """The Arrow type a *dimension* arrives as: its ``resultType``, at the
    declared width of the column it reads (see :func:`column_arrow_type`)."""
    type_name = getattr(getattr(dimension, "result_type", None), "value", None) or "string"
    data_object = getattr(model, "data_objects", {}).get(getattr(dimension, "view", None))
    column = data_object.columns.get(dimension.column) if data_object is not None else None
    return column_arrow_type(column, type_name)


def numeric_result_arrow_type(item: Any, model: Any) -> Any | None:
    """A governed metric's declared DECIMAL as an exact Arrow decimal.

    A measure is typed by :func:`measure_arrow_type`, which reads the same
    declarations and the column the measure aggregates.

    The precision/scale come from the model's declared ``dataType`` (e.g.
    ``decimal(18, 2)``), falling back to the model-level
    ``defaultNumericDataType`` - the same source of truth the pgwire NUMERIC
    surface uses (issue #116). Returns ``None`` when the item has no declared
    decimal type, so the caller falls back to ``result_type``.
    """
    from orionbelt.service.db_executor import parse_decimal_type

    if item is None:
        # An unknown label has no declared width, and falling through to the
        # model default gave it one: a measure the caller could not resolve was
        # advertised as a governed decimal. ``declared_result_schema`` reached
        # here for every synthesized count, which it looked up in
        # ``model.measures`` rather than ``effective_measures``.
        return None
    settings = getattr(model, "settings", None)
    declared = getattr(item, "data_type", None)
    if not declared:
        aggregation = str(getattr(item, "aggregation", "") or "").upper()
        if aggregation in _COUNT_AGGREGATIONS:
            # A count is an integer, and the compiler says so: `type_resolver`
            # infers ``bigint`` for COUNT before any default applies. Letting
            # the model-level ``defaultNumericDataType`` reach it advertised a
            # count as ``decimal(18, 2)`` - contradicting the column the query
            # actually returns, on both the result and the parameter schema.
            return None
        declared = getattr(settings, "default_numeric_data_type", None) if settings else None
    if not declared:
        return None
    parsed = parse_decimal_type(declared)
    if parsed is None:
        return None
    precision, scale = parsed
    return decimal_arrow_type(precision, scale, exact=True)


#: Arrow type of each non-decimal ``dataType``. ``integer`` is 32 bits on the
#: engines that have it and 64 on the rest, so it is advertised as the wider.
_DATA_TYPE_ARROW_NAMES = {
    "bigint": "int",
    "integer": "int",
    "double": "float",
    "date": "date",
    "timestamp": "timestamp",
    "time": "time",
    "string": "string",
    "boolean": "boolean",
}


def measure_arrow_type(measure: Any, model: Any) -> Any:
    """The Arrow type a *measure*'s column arrives as.

    The type the compiler casts the result to, when it casts: an explicit
    ``dataType`` of any kind, or ``defaultNumericDataType`` where it applies
    (:func:`~orionbelt.compiler.type_resolver.governed_measure_data_type`).
    Otherwise its ``resultType``, and a ``min``, ``max`` or other aggregate
    returning one of its column's values at that column's declared width
    and its ``defaultValue``
    (:func:`~orionbelt.compiler.type_resolver.passthrough_decimal_width`):
    ``decimal128(38, 10)`` cannot hold a value of scale 12.
    """
    from orionbelt.compiler.type_resolver import (
        governed_measure_data_type,
        passthrough_decimal_width,
    )
    from orionbelt.models.types import DecimalType, parse_data_type

    settings = getattr(model, "settings", None)
    governed = governed_measure_data_type(measure, settings, model)
    if governed is not None:
        parsed = parse_data_type(governed)
        if isinstance(parsed, DecimalType):
            return decimal_arrow_type(parsed.precision, parsed.scale, exact=True)
        return obml_type_to_arrow(_DATA_TYPE_ARROW_NAMES[parsed.name])
    type_name = measure.result_type.value
    width = passthrough_decimal_width(measure, model)
    if type_name == "decimal" and width is not None:
        return decimal_arrow_type(*width, exact=True)
    return obml_type_to_arrow(type_name)


def dimension_label_and_declaration(entry: Any, model: Any) -> tuple[str | None, Any]:
    """The column a selected dimension produces, and the model's declaration.

    Both have to be read the way the compiler reads them, or the schema names
    columns the result does not have:

    * ``"At:day"`` is a grain request. The compiler resolves it through
      :meth:`DimensionRef.parse` and projects ``AS "At"``, so the entry is
      neither the label nor the lookup key - taking it for both named ``At:day``
      as a string beside a result carrying a timestamp called ``At``.
    * a coalesce entry names its output in ``as`` and its inputs in
      ``coalesce``. The alias is the label, and the type is its members', which
      the model requires to agree; looking the alias up in ``model.dimensions``
      finds nothing and called a timestamp a string.
    """
    from orionbelt.models.query import DimensionRef

    if isinstance(entry, str):
        name = DimensionRef.parse(entry).name
        return name, model.dimensions.get(name)
    label = getattr(entry, "alias", None)
    if label is None:
        return None, None
    for member in getattr(entry, "coalesce", None) or []:
        declared = model.dimensions.get(member)
        if declared is not None:
            return label, declared
    return label, None


def dimension_labels(entries: Any, model: Any) -> list[tuple[str | None, Any]]:
    """:func:`dimension_label_and_declaration` for each of a query's *entries*.

    A dimension selected at a second grain is a column of its own, labelled
    as the compiler labels it (``At:month`` beside ``At:year``, see
    :func:`orionbelt.compiler.resolution.grain_column`).
    """
    from orionbelt.compiler.resolution import column_name
    from orionbelt.models.query import DimensionRef

    out: list[tuple[str | None, Any]] = []
    earlier: list[tuple[str, Any]] = []
    for entry in entries or []:
        label, declared = dimension_label_and_declaration(entry, model)
        if isinstance(entry, str) and label is not None:
            grain = DimensionRef.parse(entry).grain or getattr(declared, "time_grain", None)
            dimension = label
            label = column_name(dimension, grain, earlier)
            earlier.append((dimension, grain))
        out.append((label, declared))
    return out


def raw_field_arrow_type(reference: str, model: Any) -> Any:
    """The Arrow type of a raw ``"<DataObject>"."<Column>"`` projection.

    Raw mode names a physical column, and the data object that owns it
    declares an ``abstractType`` - so this is a lookup, not an inference.
    Falls back to utf8 when the reference does not resolve, which keeps a
    field in the schema for every projected column: a short schema would be
    contradicted by the stream just as an empty one is.
    """
    obj_name, _, column_name = reference.partition(".")
    data_object = getattr(model, "data_objects", {}).get(obj_name)
    if data_object is None:
        return obml_type_to_arrow(None)
    column = data_object.columns.get(column_name)
    if column is None:
        return obml_type_to_arrow(None)
    return column_arrow_type(column)


_raw_field_arrow_type = raw_field_arrow_type


def raw_field_labels(query: Any, dialect: str | None = None) -> list[tuple[str, str]]:
    """Each raw field of *query* (``select.fields``), its reference beside the
    name its column has in the result.

    The name *dialect* gives it, the dialect the query's SQL is written in
    (``CompilationResult.dialect``): ``Events__At`` for ``Events.At`` on BigQuery,
    which takes no dot in a column's name
    (:meth:`~orionbelt.dialect.base.Dialect.raw_field_names`). Without
    *dialect*, the reference itself.
    """
    refs = [str(entry) for entry in getattr(getattr(query, "select", None), "fields", None) or []]
    if dialect is None or not refs:
        return [(ref, ref) for ref in refs]
    from orionbelt.dialect import DialectRegistry

    names = DialectRegistry.get(dialect).raw_field_names(refs)
    return list(zip(refs, names, strict=True))


#: Field metadata marking a column a query returns as the UTC time of each
#: moment where it returns no zone (:func:`utc_time_labels`).
UTC_TIMES = b"obsl.utc_times"


class DeclaredTypes(dict[str, Any]):
    """Column label -> the Arrow type declared for it (:func:`declared_arrow_types`),
    with the model and query it was declared for: which columns arrive as UTC
    times depends on the zone the query is in (:meth:`utc_times`), the request's
    *zone* where the reader is told none. *dialect* names the query's raw fields
    (:func:`raw_field_labels`)."""

    def __init__(
        self,
        types: dict[str, Any] | None = None,
        model: Any = None,
        query: Any = None,
        zone: str | None = None,
        dialect: str | None = None,
    ) -> None:
        super().__init__(types or {})
        self._model = model
        self._query = query
        self._zone = zone
        self._dialect = dialect

    def utc_times(self, zone: str | None) -> frozenset[str]:
        """The columns whose values arrive as UTC times where they arrive without
        a zone, the query in *zone*, else in the one it was declared for
        (:func:`utc_time_labels`)."""
        if self._model is None:
            return frozenset()
        return utc_time_labels(self._model, self._query, zone or self._zone, self._dialect)

    def days(self) -> frozenset[str]:
        """The columns declared a date whose SQL makes each value a day
        (:func:`day_labels`)."""
        if self._model is None:
            return frozenset()
        return day_labels(self._model, self._query, self._dialect)


def day_labels(model: Any, query: Any = None, dialect: str | None = None) -> frozenset[str]:
    """The columns of *query*, else of *model*, declared a ``date`` whose SQL
    makes each value a day. A raw field's is named as *dialect* names it
    (:func:`raw_field_labels`).

    A dimension with a grain, whose period is cast to its date, or over a date
    column, stored or computed
    (:func:`~orionbelt.compiler.resolution.projected_as_a_date`), and a coalesce
    of such dimensions; a raw field of a date column; a measure cast to a
    ``dataType: date``, or a ``min``, ``max`` or other aggregate returning one of
    a date column's values (:func:`~orionbelt.compiler.type_resolver.value_source`).

    An engine whose dates arrive as timestamps (Oracle) has these read back as
    dates by their type alone. Any other declared date is a time the SQL keeps:
    a timestamp column the model calls a date, without a grain, is grouped by
    its time on every engine, and cast afterwards two of its times on one day
    were two rows of one label.
    """
    from orionbelt.compiler.resolution import is_date_column, projected_as_a_date
    from orionbelt.compiler.type_resolver import value_source
    from orionbelt.models.query import DimensionRef
    from orionbelt.models.semantic import DataType
    from orionbelt.models.types import SimpleType, parse_data_type

    def is_a_day(member: str) -> bool:
        try:
            ref = DimensionRef.parse(member)
        except ValueError:  # an unknown grain, which the query is refused for
            return False
        declared = model.dimensions.get(ref.name)
        grain = ref.grain or getattr(declared, "time_grain", None)
        return declared is not None and projected_as_a_date(model, declared, grain)

    def is_a_day_measure(measure: Any) -> bool:
        if measure.data_type:  # the result is cast to it
            cast = parse_data_type(measure.data_type)
            return isinstance(cast, SimpleType) and cast.name == DataType.DATE.value
        source = value_source(measure)
        return (
            measure.result_type is DataType.DATE
            and source is not None
            and is_date_column(model, *source)
        )

    labels = {label for label in model.dimensions if is_a_day(label)}
    labels.update(
        label for label, measure in model.effective_measures.items() if is_a_day_measure(measure)
    )
    select = getattr(query, "select", None)
    for ref, name in raw_field_labels(query, dialect):
        obj_name, _, column_name = ref.partition(".")
        if is_date_column(model, obj_name, column_name):
            labels.add(name)
    entries = getattr(select, "dimensions", None) or []
    for entry, (label, _) in zip(entries, dimension_labels(entries, model), strict=True):
        if label is None:
            continue
        members = [entry] if isinstance(entry, str) else getattr(entry, "coalesce", None) or []
        if members and all(is_a_day(member) for member in members):
            labels.add(label)
        else:
            labels.discard(label)
    return frozenset(labels)


def utc_time_labels(
    model: Any, query: Any, zone: str | None = None, dialect: str | None = None
) -> frozenset[str]:
    """The columns of *query* that keep apart the two times the clocks show twice
    (``repeatedDSTHour: separate``), the query in *zone*, the request's, or else
    the model's own: whether a period is kept apart depends on the zone it is in.
    A raw field (``select.fields``) of such a time is one, under the name
    *dialect* gives its column (:func:`raw_field_labels`).

    The query groups each by the UTC time of its moment and shows it as that
    moment, where the engine has a type that holds one. MySQL and Dremio have
    none, and BigQuery groups a value only as it is selected, so there the column
    is the UTC time itself, without a zone: it is read as UTC's, never as a clock
    time in the query's zone.
    """
    from orionbelt.compiler.resolution import (
        coalesce_keeps_times_apart,
        in_query_zone,
        keeps_times_apart,
        raw_field_keeps_times_apart,
    )
    from orionbelt.models.query import DimensionRef
    from orionbelt.models.semantic import RepeatedDSTHour

    select = getattr(query, "select", None)
    entries = getattr(select, "dimensions", None) or []
    fields = raw_field_labels(query, dialect)
    settings = getattr(model, "settings", None)
    if getattr(settings, "repeated_dst_hour", None) != RepeatedDSTHour.SEPARATE:
        return frozenset()
    if not entries and not fields:
        return frozenset()
    zoned = in_query_zone(model, zone)
    labels: set[str] = set()
    for ref, name in fields:
        obj_name, _, column_name = (part.strip() for part in ref.partition("."))
        obj = zoned.data_objects.get(obj_name)
        if (
            obj is not None
            and column_name in obj.columns
            and raw_field_keeps_times_apart(zoned, obj_name, column_name)
        ):
            labels.add(name)
    for entry, (label, declared) in zip(entries, dimension_labels(entries, model), strict=True):
        if label is None or declared is None:
            continue
        if not isinstance(entry, str):
            if coalesce_keeps_times_apart(zoned, entry.coalesce):
                labels.add(label)
            continue
        grain = DimensionRef.parse(entry).grain or getattr(declared, "time_grain", None)
        if keeps_times_apart(zoned, declared, grain):
            labels.add(label)
    return frozenset(labels)


def declared_result_schema(
    query: Any, model: Any, zone: str | None = None, dialect: str | None = None
) -> Any:
    """The Arrow schema *model* declares for *query*, without touching a database.

    Reads ``result_type`` from each selected dimension / measure / metric,
    upgrading governed DECIMAL measures and metrics to an exact Arrow decimal
    (issue #136). With *zone*, the zone the query's SQL is in, a
    ``timestamp_tz`` is declared in it (:func:`in_zone`). A column the query
    returns as UTC times where it returns no zone carries :data:`UTC_TIMES`.
    A raw field is named as *dialect*, the one the SQL is written in, names it
    (:func:`raw_field_labels`).
    """
    import pyarrow as pa

    schema = _declared_result_schema(query, model, dialect)
    utc_times = utc_time_labels(model, query, zone, dialect)
    if utc_times:
        fields = [
            f.with_metadata({**(f.metadata or {}), UTC_TIMES: b"true"})
            if f.name in utc_times
            else f
            for f in schema
        ]
        schema = pa.schema(fields, metadata=schema.metadata)
    return schema if zone is None else in_zone(schema, zone)


def in_zone(schema: Any, zone: str) -> Any:
    """*schema* with each timestamp that carries a zone declared in *zone*.

    A query returns a ``timestamp_tz`` as the clock time in the zone written
    into its SQL, so that zone is the one its values are labelled with, on
    Flight as on REST; UTC labelled the clock time 00:30 in Berlin 00:30 UTC.
    """
    import pyarrow as pa

    fields = [
        pa.field(f.name, pa.timestamp(f.type.unit, tz=zone), f.nullable, f.metadata)
        if pa.types.is_timestamp(f.type) and f.type.tz is not None
        else f
        for f in schema
    ]
    return pa.schema(fields, metadata=schema.metadata)


def _declared_result_schema(query: Any, model: Any, dialect: str | None = None) -> Any:
    import pyarrow as pa

    fields: list[Any] = []
    raw_fields = raw_field_labels(query, dialect)
    if raw_fields:
        # Raw mode: the query projects physical columns rather than the
        # dimension/measure layer, so the types come from the data objects
        # that declare them. Falling through to the loops below returned an
        # *empty* schema for these - and an empty schema is not "unknown" to a
        # client, it is a promise of no columns, which Flight then contradicts
        # by streaming one ("endpoint 0 returned inconsistent schema").
        for ref, name in raw_fields:
            fields.append(pa.field(name, _raw_field_arrow_type(ref, model)))
        return pa.schema(fields)

    dims = getattr(query.select, "dimensions", [])
    measures = getattr(query.select, "measures", [])
    for label, dim in dimension_labels(dims, model):
        if label is None:
            continue
        fields.append(pa.field(label, dimension_arrow_type(dim, model)))
    for label in measures:
        # ``effective_measures``, not ``measures``: a synthesized count is a
        # measure a query can select, and looking it up in the declared-only
        # map made it unresolvable - which then took the ``float64`` fallback
        # below, or a governed decimal from an item that was ``None``.
        meas = model.effective_measures.get(label)
        if meas is not None:
            fields.append(pa.field(label, measure_arrow_type(meas, model)))
            continue
        decimal_type = numeric_result_arrow_type(model.metrics.get(label), model)
        fields.append(pa.field(label, decimal_type or pa.float64()))
    if getattr(query, "grouping", None) is not None:
        # GROUPING() flag columns - int64, one per dimension. See
        # PLAN_with_rollup.md §"Output: GROUPING() flag columns".
        for label, _ in dimension_labels(dims, model):
            if label is None:
                continue
            fields.append(pa.field(f"_g_{label}", pa.int64()))
    return pa.schema(fields)


def declared_arrow_types(
    model: Any, query: Any = None, zone: str | None = None, dialect: str | None = None
) -> DeclaredTypes:
    """Column label -> the Arrow type declared for it.

    Keyed by name rather than built from a query, because the surfaces that
    need it have the executor's columns and not always the ``QueryObject``.
    A column absent from the map - a raw ``select.fields`` projection of a
    physical column, a ``GROUPING()`` flag - is one the model makes no claim
    about, and is left alone.

    *query* adds the labels only a query can name. A coalesce entry outputs its
    ``as`` alias, which is not a model dimension, so a model-only map never
    mentions it and a coalesced date or boolean keeps whatever the engine
    returned - this reconciliation's own gap, reappearing for exactly the
    columns a query invents. The alias takes its type from its members, which
    the model requires to agree. *zone*, the request's, decides which columns
    arrive as UTC times where the reader is told no zone (:meth:`DeclaredTypes.
    utc_times`). *dialect*, the one the query's SQL is written in
    (``CompilationResult.dialect``), names its raw fields: ``Events__At`` on
    BigQuery (:func:`raw_field_labels`).
    """
    types = DeclaredTypes(model=model, query=query, zone=zone, dialect=dialect)
    for label, dim in model.dimensions.items():
        types[label] = dimension_arrow_type(dim, model)
    for label, measure in model.effective_measures.items():
        types[label] = measure_arrow_type(measure, model)
    for label, metric in model.metrics.items():
        decimal_type = numeric_result_arrow_type(metric, model)
        if decimal_type is not None:
            types[label] = decimal_type
    if query is not None:
        select = getattr(query, "select", None)
        # A raw projection is its column, typed as its data object declares it,
        # as Flight's schema types it (:func:`declared_result_schema`).
        for ref, name in raw_field_labels(query, dialect):
            types[name] = raw_field_arrow_type(ref, model)
        for label, declared in dimension_labels(getattr(select, "dimensions", None), model):
            if label in model.dimensions:
                continue  # a dimension's own name, already in the model map under it
            if label and declared is not None:
                types[label] = dimension_arrow_type(declared, model)
    return types


def _bool_is_safe(column: Any) -> bool:
    """Whether an integer column holds only 0, 1 and NULL.

    Arrow's ``int -> bool`` cast maps every nonzero to ``True``, so a column
    holding 7 would be asserted ``true`` by a plain cast. That is a judgement
    about data the model did not make: the declaration says the column is a
    boolean, and a 7 says it is not one yet. Reconciling only the values whose
    meaning is unambiguous, and reporting the rest, keeps this a change of
    representation rather than of content.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    if column.null_count == len(column):
        return True
    try:
        distinct = pc.unique(
            column.combine_chunks() if hasattr(column, "combine_chunks") else column
        )
        return all(v.as_py() in (0, 1, None) for v in distinct)
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError, AttributeError):
        return False


def _recoverable(actual: Any, target: Any, a_day: bool = False) -> bool:
    """Whether casting *actual* to *target* recovers the declaration losslessly.

    An allowlist, not a general "types differ" test, and the difference is not
    academic. The general version cast a stored ``decimal128(38, 2)`` down to
    ``float64`` because the measure declares ``resultType: float`` - rounding
    123456789012345678.90 to 1.2345678901234568e+17 on a cache hit. A
    ``resultType`` is a statement about a *family*, not an instruction to
    narrow the engine's answer to the coarsest member of it, and an engine
    returning something more precise than the declaration is not drift.

    So only the cases where an engine could not express the declared type at
    all are reconciled:

    * a declared boolean over an integer - MySQL has no boolean type, so a
      declared one arrives as ``int64``. The caller additionally checks the
      values are 0/1/NULL before trusting it.
    * a declared date over a wider date - Dremio returns ``date64[ms]`` where
      the others give ``date32[day]``, and a date has no sub-day part to
      lose.
    * a declared date over a timestamp without a zone, where the column is
      *a_day*: its engine returns a date as a timestamp (Oracle), and its SQL
      makes each value a midnight (:func:`day_labels`). Decided by the query,
      never by the values: the Postgres wire describes a prepared statement
      from a run without rows, and the type it described has to be the one
      the run with rows sends.
    * a declared decimal over a NUMERIC that arrived as text. ``ob_postgres``
      reads a NUMERIC as the decimal Postgres reports, so the only one that
      still arrives as text is one with no width at all (an unconstrained
      column), and the declaration is the only width there is. The text holds
      every digit, so the cast is exact or fails and is reported.

    Timestamps are deliberately absent. ClickHouse's zoned-for-naive case is
    the same shape but needs the wall clock preserved value by value (#407,
    ``pc.local_timestamp``); a plain cast converts to UTC and moves the clock.
    """
    import pyarrow as pa

    from orionbelt.service.db_executor import is_string_stored_numeric_arrow_type

    if pa.types.is_boolean(target) and pa.types.is_integer(actual):
        return True
    if pa.types.is_decimal(target) and is_string_stored_numeric_arrow_type(actual):
        return True
    if pa.types.is_date(target) and pa.types.is_timestamp(actual) and actual.tz is None:
        return a_day
    return bool(pa.types.is_date(target) and pa.types.is_date(actual))


def _family(arrow_type: Any) -> str | None:
    """The kind of value *arrow_type* holds, as far as :func:`_contradiction`
    tells kinds apart, or ``None`` for one it does not judge."""
    import pyarrow as pa

    try:
        if pa.types.is_boolean(arrow_type):
            return "boolean"
        if (
            pa.types.is_integer(arrow_type)
            or pa.types.is_floating(arrow_type)
            or pa.types.is_decimal(arrow_type)
        ):
            return "number"
        if pa.types.is_date(arrow_type) or pa.types.is_timestamp(arrow_type):
            return "time"
        storage = getattr(arrow_type, "storage_type", arrow_type)
        if pa.types.is_string(storage) or pa.types.is_large_string(storage):
            return "text"
    except (AttributeError, TypeError):
        pass
    return None


def _contradiction(actual: Any, target: Any) -> str | None:
    """Why a column of type *actual* contradicts its declared *target*, or
    ``None`` where it does not.

    Much narrower than "the types differ", which they may: a ``decimal`` where
    a ``float`` is declared is a more precise answer, not drift. A declared
    number, date, timestamp or boolean that arrives as text is the shape every
    case :func:`_recoverable` admits had before it was fixed. One of them, the
    Postgres NUMERIC, reached ``format=arrow`` clients as text from 2.27.0 to
    3.3.0 while the response's own metadata called it a decimal, and nothing
    said so. Reporting the shape is what keeps the next one from going
    unnoticed.
    """
    if _family(actual) != "text" or _family(target) in (None, "text"):
        return None
    return f"declared {target} but the column arrived as text ({actual})"


def reconcile_to_declared(
    table: Any,
    declared: dict[str, Any],
    zone: str | None = None,
    *,
    dates_as_timestamps: bool = False,
) -> tuple[Any, list[tuple[str, str]]]:
    """Cast *table*'s columns to the types *declared* names for them.

    Returns the table and one ``(column, reason)`` pair per column that named a
    reconcilable difference and could not be reconciled anyway, so a surface
    can report what it could not apply instead of silently not applying it -
    Flight's equivalent is silent, and a mismatch there is invisible.

    Only the differences :func:`_recoverable` admits are acted on. A column the
    model does not name, or one whose type differs in a way that is not an
    engine failing to express the declaration, is passed through untouched. It
    is reported, and logged, only where it contradicts the declaration
    (:func:`_contradiction`): a declared number, date or boolean that is text.

    With *zone*, the zone the query's SQL wrote its clock times in, a
    ``timestamp_tz`` that arrives as one is read as its moment there
    (:func:`moments_where_zoned`), as Flight reads it. A cached table was
    read so before it was stored.

    *dates_as_timestamps* says the table came from an engine whose dates
    arrive as timestamps (:attr:`~orionbelt.dialect.base.Dialect.dates_as_timestamps`):
    a column *declared* (a :class:`DeclaredTypes`) makes a day of is read back as
    the date (:meth:`DeclaredTypes.days`).
    """
    import pyarrow as pa

    table = wall_clock_where_naive(midnight_where_a_date(table, declared), declared)
    utc_times = declared.utc_times(zone) if isinstance(declared, DeclaredTypes) else frozenset()
    days = (
        declared.days()
        if dates_as_timestamps and isinstance(declared, DeclaredTypes)
        else frozenset()
    )
    if zone is not None or utc_times:
        table = moments_where_zoned(table, declared, zone, utc_times)
    skipped: list[tuple[str, str]] = []
    fields: list[Any] = []
    changed = False
    for field in table.schema:
        target = declared.get(field.name)
        if target is None or field.type.equals(target):
            fields.append(field)
            continue
        if not _recoverable(field.type, target, field.name in days):
            skipped.extend(contradictions(pa.schema([field]), declared))
            fields.append(field)
            continue
        if (
            pa.types.is_boolean(target)
            and pa.types.is_integer(field.type)
            and not _bool_is_safe(table.column(field.name))
        ):
            skipped.append(
                (
                    field.name,
                    f"declared boolean but the column holds values other than "
                    f"0 and 1; left as {field.type}",
                )
            )
            fields.append(field)
            continue
        fields.append(pa.field(field.name, target))
        changed = True
    if not changed:
        return table, skipped
    try:
        return table.cast(pa.schema(fields)), skipped
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
        # One column's cast failed and Arrow casts a table whole, so fall back
        # to per-column so a single bad column cannot drop every other
        # reconciliation on the result.
        return _reconcile_per_column(table, declared, skipped, str(exc), days)


def contradictions(schema: Any, declared: dict[str, Any]) -> list[tuple[str, str]]:
    """The ``(column, reason)`` pairs of *schema* that contradict *declared* and
    that nothing reconciles (:func:`_contradiction`), logged as found.

    Judged from the types alone, so a caller holding a cached blob it ships
    undecoded reports what :func:`reconcile_to_declared` reported on the miss
    that wrote it: a raw-arrow hit of a model declaring no boolean, date or
    decimal is never decoded (:func:`reconciliation_possible`), and its
    warnings went missing.
    """
    found: list[tuple[str, str]] = []
    for field in schema:
        target = declared.get(field.name)
        if target is None or field.type.equals(target) or _recoverable(field.type, target):
            continue
        reason = _contradiction(field.type, target)
        if reason is not None:
            logger.warning("Column %r was not reconciled: %s", field.name, reason)
            found.append((field.name, reason))
    return found


def wall_clock_where_naive(table: Any, declared: dict[str, Any]) -> Any:
    """*table* with each column declared a ``timestamp`` read as its wall clock.

    A ``timestamp`` is a wall clock and a ``timestamp_tz`` a moment. ClickHouse
    has no ``DateTime`` without a zone, so a declared ``timestamp`` arrives
    labelled with one; read as the moment it names, it is shown in the query's
    zone and its clock moves (22:30 became 00:30 in Berlin). ``local_timestamp``
    keeps the clock it shows, value by value, as Flight streams it.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    for i, field in enumerate(table.schema):
        target = declared.get(field.name)
        if (
            target is not None
            and pa.types.is_timestamp(target)
            and target.tz is None
            and pa.types.is_timestamp(field.type)
            and field.type.tz is not None
        ):
            table = table.set_column(i, field.name, pc.local_timestamp(table.column(i)))
    return table


def midnight_where_a_date(table: Any, declared: dict[str, Any]) -> Any:
    """*table* with each column declared a timestamp that arrives as a date read
    as the clock time its midnight is.

    MySQL and ClickHouse return a day of a ``timestamp_tz`` as a ``DATE``, so
    REST showed ``2024-04-01`` where the other engines answer
    ``2024-04-01T00:00:00+02:00``. As a clock time it is labelled with the
    query's zone like theirs, and Flight reads it so already.
    """
    import pyarrow as pa

    for i, field in enumerate(table.schema):
        target = declared.get(field.name)
        if target is not None and pa.types.is_timestamp(target) and pa.types.is_date(field.type):
            midnight = table.column(i).cast(pa.timestamp(target.unit))
            table = table.set_column(i, field.name, midnight)
    return table


def moments_where_zoned(
    table: Any,
    declared: dict[str, Any],
    zone: str | None = None,
    utc_times: frozenset[str] = frozenset(),
) -> Any:
    """*table* with each column declared a ``timestamp_tz`` that arrives as a
    clock time, or as a date, read as the moment it is in *zone*, else in the
    zone its declaration names. A column of *utc_times* arrives as the UTC time
    of each moment (:func:`utc_time_labels`), which is read as UTC's: no clock
    shows one time twice there.

    A query's SQL writes a ``timestamp_tz`` as its clock time in the query's
    zone, and most engines return that clock time without the zone. A time the
    clocks show twice is the first of its moments, and a period start they
    skip (Santiago's midnight on 2024-09-08) the moment they jump, 01:00-03:00.
    Labelled as a clock time, that skipped 00:00 took the offset from before
    the jump, -04:00: the same moment, named apart from Flight's, and a cached
    result answered as whichever surface had written it.

    A column that arrives as moments (the two times the clocks show twice kept
    apart, ``repeatedDSTHour: separate``), or as UTC times, is labelled with that
    zone too, as Flight's declared schema labels it (:func:`in_zone`): it came
    in the engine's session zone, UTC on PostgreSQL and the machine's own on
    DuckDB. The moments stay what they are.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    for i, field in enumerate(table.schema):
        target = declared.get(field.name)
        if target is None or not pa.types.is_timestamp(target) or target.tz is None:
            continue
        column = table.column(i)
        if pa.types.is_date(column.type):
            column = column.cast(pa.timestamp(target.unit))
        if not pa.types.is_timestamp(column.type):
            continue
        shown = zone or target.tz
        if column.type.tz is None:
            read_in = "UTC" if field.name in utc_times else shown
            column = pc.assume_timezone(column, read_in, ambiguous="earliest", nonexistent="latest")
        if column.type.tz != shown:
            column = column.cast(pa.timestamp(column.type.unit, tz=shown))
        table = table.set_column(i, field.name, column)
    return table


def _reconcile_per_column(
    table: Any,
    declared: dict[str, Any],
    skipped: list[tuple[str, str]],
    whole_error: str,
    days: frozenset[str] = frozenset(),
) -> tuple[Any, list[tuple[str, str]]]:
    """Cast column by column, keeping the ones that work."""
    import pyarrow as pa

    already = {name for name, _ in skipped}
    columns: list[Any] = []
    fields: list[Any] = []
    for field in table.schema:
        column = table.column(field.name)
        target = declared.get(field.name)
        if (
            target is None
            or field.type.equals(target)
            or field.name in already
            or not _recoverable(field.type, target, field.name in days)
        ):
            columns.append(column)
            fields.append(field)
            continue
        try:
            columns.append(column.cast(target))
            fields.append(pa.field(field.name, target))
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
            reason = f"cannot cast {field.type} to {target}"
            logger.warning("Column %r was not reconciled: %s", field.name, reason)
            skipped.append((field.name, reason))
            columns.append(column)
            fields.append(field)
    return pa.Table.from_arrays(columns, schema=pa.schema(fields)), skipped


def reconciliation_possible(declared: dict[str, Any]) -> bool:
    """Whether any declared type is one :func:`_recoverable` could act on.

    Answered from the declaration alone, without looking at data, so a caller
    holding an undecoded blob can decide whether it is safe to pass through.
    That matters because the cache is shared: an entry written by a surface
    that does not reconcile - pgwire passes no declared types - is stored in
    the engine's types, and shipping it verbatim to a client whose sidecar
    says ``boolean`` hands over data that contradicts its own metadata.

    Conservative in the useful direction: it says "possible" for any model that
    declares a boolean, a date or a decimal, whether or not the engine got them
    wrong. The cost of a false positive is one decode; the cost of a false
    negative is a wrong answer - for a decimal, the text a NUMERIC without a
    width arrives as from pgwire, which does not reconcile, served to a REST
    Arrow client whose metadata says decimal. A declared ``timestamp`` is not
    among them: every surface stores the wall clock
    :func:`wall_clock_where_naive` reads, and entries written before it miss
    under the cache's ``KEY_VERSION`` 6.
    """
    import pyarrow as pa

    return any(
        pa.types.is_boolean(t) or pa.types.is_date(t) or pa.types.is_decimal(t)
        for t in declared.values()
    )
