"""A period of a timestamp with a zone, given back the offset it starts with.

On Snowflake a ``TIMESTAMP_TZ`` keeps each value's own offset, and is compared
and grouped as a moment: January 1 at ``+01:00`` and at ``+02:00`` are two
values, so a year over Berlin's timestamps came back as two rows, and a filter
on it read its date in the session's zone and dropped one of them. The query
therefore computes, compares and groups the clock time a period starts at
(:class:`~orionbelt.ast.nodes.WallClock`), and only its final columns turn that
into the timestamp with a zone the model declares.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from orionbelt.ast.nodes import AliasedExpr, Expr, PeriodOffset, Select
from orionbelt.compiler.resolution import period_is_wall_clock, query_timezone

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
    if not dialect.offset_is_the_values_own:
        return ast
    periods = {
        dim.coalesce_alias or dim.name
        for dim in resolved.dimensions
        if dim.grain is not None
        and period_is_wall_clock(model, model.dimensions[dim.dimension], dim.grain)
    }
    if not periods:
        return ast
    zone = query_timezone(model)

    def restored(column: Expr) -> Expr:
        if isinstance(column, AliasedExpr) and column.alias in periods:
            return replace(column, expr=PeriodOffset(expr=column.expr, zone=zone))
        return column

    return replace(ast, columns=[restored(column) for column in ast.columns])
