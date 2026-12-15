# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A period of a timestamp with a zone, given back the offset it starts with.

On Snowflake a ``TIMESTAMP_TZ`` keeps each value's own offset, and is compared
and grouped as a moment: January 1 at ``+01:00`` and at ``+02:00`` are two
values, so a year over Berlin's timestamps came back as two rows, and a filter
on it read its date in the session's zone and dropped one of them. ClickHouse's
time read in a zone is a moment too, so the hour the clocks go back over was two
hours there. On both, each time in that hour was two rows of the column itself.
The query therefore computes, compares and groups the clock time a period starts
at, or the time itself (:class:`~orionbelt.ast.nodes.WallClock`), and only its
final columns turn that into the timestamp with a zone the model declares.

Where the model keeps those two times apart (``repeatedDSTHour: separate``), the
query groups by the UTC time instead (:class:`~orionbelt.ast.nodes.UtcPeriod`),
on every engine, and its final columns show it as the moment it is
(:class:`~orionbelt.ast.nodes.UtcMoment`).
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import AliasedExpr, Expr, PeriodOffset, Select, UtcMoment
from orionbelt.compiler.resolution import (
    column_as_dimension,
    period_is_wall_clock,
    query_timezone,
    raw_field_keeps_times_apart,
    told_apart,
)
from orionbelt.models.semantic import SUB_DAY_GRAINS, TimeGrain

if TYPE_CHECKING:
    from orionbelt.compiler.resolution import ResolvedQuery
    from orionbelt.dialect.base import Dialect
    from orionbelt.models.semantic import SemanticModel


def with_period_offsets(
    ast: Select, resolved: ResolvedQuery, model: SemanticModel, dialect: Dialect
) -> Select:
    """*ast* with its periods of a timestamp with a zone as such timestamps again.

    The rows are grouped by the time without an offset, and sort as it does.
    """
    zone = query_timezone(model)
    apart = {
        dim.coalesce_alias or dim.name for dim in resolved.dimensions if told_apart(model, dim)
    }
    periods: dict[str, TimeGrain | None] = {
        dim.coalesce_alias or dim.name: dim.grain
        for dim in resolved.dimensions
        if dim.dimension in model.dimensions
        and dialect.shows_period_offset(dim.grain, zone)
        and period_is_wall_clock(model, model.dimensions[dim.dimension])
    }
    # A raw field's time is shown as a dimension without a grain over its column
    # is (:func:`~orionbelt.compiler.resolution.make_raw_field_expr`), under the
    # name its column has in the SQL.
    fields = resolved.fields
    for field, name in zip(fields, dialect.raw_field_names([f.alias for f in fields]), strict=True):
        if raw_field_keeps_times_apart(model, field.object_name, field.column_name):
            apart.add(name)
        elif dialect.shows_period_offset(None, zone) and period_is_wall_clock(
            model, column_as_dimension(model, field.object_name, field.column_name)
        ):
            periods[name] = None
    if not periods and not apart:
        return ast

    def restored(column: Expr) -> Expr:
        if isinstance(column, AliasedExpr) and column.alias in apart:
            assert zone is not None, "kept apart only in a query zone"
            return replace(column, expr=UtcMoment(expr=column.expr, zone=zone))
        if isinstance(column, AliasedExpr) and column.alias in periods:
            grain = periods[column.alias]
            offset = PeriodOffset(
                expr=column.expr,
                zone=zone,
                time_of_day=grain is None or grain in SUB_DAY_GRAINS,
                fraction=grain is None,
            )
            return replace(column, expr=offset)
        return column

    return replace(ast, columns=[restored(column) for column in ast.columns])
