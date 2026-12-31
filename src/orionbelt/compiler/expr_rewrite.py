# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Structure-preserving rewrites over the SQL expression AST.

Several passes need to walk an arbitrary ``Expr`` and rebuild it with some
leaves replaced: ``grain_dedup`` repoints a measure's column references at a
subquery projection, ``metric_expansion`` swaps a metric's placeholders for the
components they name. Doing that with a partial ``isinstance`` chain is how
references inside a ``CASE`` or a function's ``ORDER BY`` get silently left
behind, so the recursion lives here once, covering every composite node in the
``Expr`` union.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from orionbelt.ast.nodes import (
    AliasedExpr,
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    LikeMatch,
    NestedField,
    OffsetShift,
    OrderByItem,
    PeriodOffset,
    RegexMatch,
    RelativeDateRange,
    UnaryOp,
    UtcMoment,
    UtcPeriod,
    WallClock,
    WindowFunction,
)


def map_nodes(expr: Expr, fn: Callable[[Expr], Expr | None]) -> Expr:
    """Rebuild *expr*, offering every node to *fn* before its children.

    *fn* returns a replacement, which stops the descent there, or ``None`` to
    keep the node and recurse into it. Offering the parent first is what lets a
    caller replace a whole *sub-expression* rather than its leaves: conforming a
    foreign fact has to turn ``qty * price`` into one ``SUM(qty * price)``, not
    into ``SUM(qty) * SUM(price)``, which is a different number.

    Recurses through every composite node in the ``Expr`` union so a measure
    body of any shape (``CASE``, ``CAST``, arithmetic, nested calls, window
    frames) is visited completely. Every rewrite and collection pass is built on
    this one walk, so they cannot disagree about where expressions live.
    """
    replacement = fn(expr)
    if replacement is not None:
        return replacement
    match expr:
        case AliasedExpr(expr=inner, alias=alias):
            return AliasedExpr(expr=map_nodes(inner, fn), alias=alias)
        case FunctionCall(name=name, args=args):
            return FunctionCall(
                name=name,
                args=[map_nodes(a, fn) for a in args],
                distinct=expr.distinct,
                order_by=[
                    OrderByItem(
                        expr=map_nodes(o.expr, fn),
                        desc=o.desc,
                        nulls_last=o.nulls_last,
                    )
                    for o in expr.order_by
                ],
                separator=expr.separator,
                fraction=expr.fraction,
                argument_types=expr.argument_types,
            )
        case BinaryOp(left=left, op=op, right=right):
            return BinaryOp(
                left=map_nodes(left, fn),
                op=op,
                right=map_nodes(right, fn),
            )
        case UnaryOp(op=op, operand=operand):
            return UnaryOp(op=op, operand=map_nodes(operand, fn))
        case IsNull(expr=inner, negated=negated):
            return IsNull(expr=map_nodes(inner, fn), negated=negated)
        case InList(expr=inner, values=values, negated=negated):
            return InList(
                expr=map_nodes(inner, fn),
                values=[map_nodes(v, fn) for v in values],
                negated=negated,
            )
        case CaseExpr(when_clauses=whens, else_clause=else_clause):
            return CaseExpr(
                when_clauses=[(map_nodes(w, fn), map_nodes(t, fn)) for w, t in whens],
                else_clause=(None if else_clause is None else map_nodes(else_clause, fn)),
            )
        case Cast(expr=inner):
            return replace(expr, expr=map_nodes(inner, fn))
        case Between(expr=inner, low=low, high=high, negated=negated):
            return Between(
                expr=map_nodes(inner, fn),
                low=map_nodes(low, fn),
                high=map_nodes(high, fn),
                negated=negated,
            )
        case InTimeZone(expr=inner, zone=zone, from_zone=from_zone):
            return InTimeZone(expr=map_nodes(inner, fn), zone=zone, from_zone=from_zone)
        case WallClock(expr=inner) | PeriodOffset(expr=inner) | UtcMoment(expr=inner):
            return replace(expr, expr=map_nodes(inner, fn))
        case UtcPeriod(utc=utc, clock=clock):
            return replace(expr, utc=map_nodes(utc, fn), clock=map_nodes(clock, fn))
        case OffsetShift(value=value, utc=utc, clock=clock):
            return OffsetShift(
                value=map_nodes(value, fn), utc=map_nodes(utc, fn), clock=map_nodes(clock, fn)
            )
        case RegexMatch(column=column, pattern=pattern, negated=negated):
            return RegexMatch(
                column=map_nodes(column, fn),
                pattern=pattern,
                negated=negated,
            )
        case LikeMatch(column=column):
            return LikeMatch(
                column=map_nodes(column, fn),
                pattern=expr.pattern,
                negated=expr.negated,
                case_insensitive=expr.case_insensitive,
            )
        case RelativeDateRange(column=column):
            return replace(expr, column=map_nodes(column, fn))
        case WindowFunction(func_name=func_name, args=args):
            return WindowFunction(
                func_name=func_name,
                args=[map_nodes(a, fn) for a in args],
                partition_by=[map_nodes(p, fn) for p in expr.partition_by],
                order_by=[
                    OrderByItem(
                        expr=map_nodes(o.expr, fn),
                        desc=o.desc,
                        nulls_last=o.nulls_last,
                    )
                    for o in expr.order_by
                ],
                frame=expr.frame,
                distinct=expr.distinct,
            )
        case _:
            # Literal, Star, RawSQL, SubqueryExpr, Exists — no column refs to
            # rewrite at this level.
            return expr


def map_column_refs(expr: Expr, fn: Callable[[ColumnRef], Expr]) -> Expr:
    """Rebuild *expr*, passing every ``ColumnRef`` through *fn*.

    A specialisation of :func:`map_nodes` that only intercepts leaves.
    """
    return map_nodes(expr, lambda node: fn(node) if isinstance(node, ColumnRef) else None)


def inline_measure_aliases(expr: Expr, measure_exprs: dict[str, Expr]) -> Expr:
    """Replace each unqualified ``ColumnRef`` naming a measure with its aggregate.

    For ``HAVING``, which cannot see SELECT aliases on Postgres. Every
    predicate node counts: an earlier ``BinaryOp`` / ``FunctionCall`` chain
    left ``HAVING "First Country" LIKE 'U%'`` as an alias once LIKE became
    its own node, and missed ``IS NULL``, ``IN`` and ``BETWEEN`` all along.
    """
    return map_column_refs(
        expr, lambda ref: measure_exprs.get(ref.name, ref) if ref.table is None else ref
    )


def rewrite_column_refs(expr: Expr, mapping: dict[tuple[str, str | None], ColumnRef]) -> Expr:
    """Rebuild *expr* with every mapped ``ColumnRef`` replaced."""
    return map_column_refs(expr, lambda ref: mapping.get((ref.name, ref.table), ref))


def collect_referenced_tables(expr: Expr, tables: set[str]) -> None:
    """Every data object *expr* names, however its columns are spelled.

    A ``ColumnRef`` carries its object in ``table``; a column of a **nested**
    data object is a :class:`NestedField` carrying it in ``alias``, because the
    engines do not agree that an element field is a column. A walk that knows
    only the first reports *no* objects for the second, which downstream reads
    as "this expression needs nothing joined" - and a CFL leg then drops the
    predicate that named it rather than failing to build it.

    Kept beside the rewrites rather than in a planner so both planners and every
    future caller ask the same question once.
    """

    def visit(node: Expr) -> Expr | None:
        if isinstance(node, ColumnRef):
            if node.table:
                tables.add(node.table)
        elif isinstance(node, NestedField):
            tables.add(node.alias)
        return None

    map_nodes(expr, visit)


def collect_column_refs(expr: Expr, found: list[ColumnRef]) -> None:
    """Append every distinct ``ColumnRef`` in *expr* to *found*, in first-seen order."""
    seen = {(ref.name, ref.table) for ref in found}

    def visit(ref: ColumnRef) -> Expr:
        key = (ref.name, ref.table)
        if key not in seen:
            seen.add(key)
            found.append(ref)
        return ref

    map_column_refs(expr, visit)


def filter_arguments(call: FunctionCall, condition: Expr) -> FunctionCall:
    """*call* over its arguments where *condition* holds, and NULL elsewhere.

    ``DISTINCT`` orders by what it aggregates alone, so a distinct call ordered by
    its own argument is ordered by the filtered one. The rows left out are NULL,
    which an ordered aggregate skips: the order of the others is the same.
    """
    filtered: list[Expr] = [CaseExpr(when_clauses=[(condition, arg)]) for arg in call.args]
    order_by = call.order_by
    if call.distinct:
        order_by = [
            replace(o, expr=filtered[0]) if call.args and o.expr == call.args[0] else o
            for o in order_by
        ]
    return replace(call, args=filtered, order_by=order_by)
