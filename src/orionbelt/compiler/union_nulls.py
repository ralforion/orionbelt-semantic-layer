# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Bare NULLs at the head of a ``UNION ALL`` column, given the type of its values.

Postgres types a union two branches at a time, and two bare NULLs are text: a
third branch with a number is refused (``UNION types text and integer cannot be
matched``). The model cannot name the type: a column it declares a string may be
a ``uuid``, and an expression has the type the engine gives it.

So the first branch reads its NULL from the value itself, in a subquery without
rows: ``(SELECT "F"."x" FROM f AS "F" WHERE FALSE)``. That is a NULL of exactly
the value's type, and the subquery is never run.
"""

from __future__ import annotations

from dataclasses import replace

from orionbelt.ast.nodes import AliasedExpr, Expr, Literal, Select, SubqueryExpr


def type_leading_nulls(branches: list[Select]) -> list[Select]:
    """*branches* of a ``UNION ALL``, the first one's NULL typed in each column
    where the second has a bare one too and a later branch has the value."""
    if len(branches) < 3:
        return branches
    first, second, *later = branches
    columns = [
        _typed(column, later) if _is_bare(column) and _is_bare(beside) else column
        for column, beside in zip(first.columns, second.columns, strict=True)
    ]
    return [replace(first, columns=columns), second, *later]


def _typed(null: Expr, branches: list[Select]) -> Expr:
    assert isinstance(null, AliasedExpr)
    for branch in branches:
        for column in branch.columns:
            if isinstance(column, AliasedExpr) and column.alias == null.alias:
                if _is_bare(column):
                    break
                no_rows = replace(branch, columns=[column.expr], where=Literal.boolean(False))
                return replace(null, expr=SubqueryExpr(query=no_rows))
    return null


def _is_bare(column: Expr) -> bool:
    return isinstance(column, AliasedExpr) and column.expr == Literal.null()
