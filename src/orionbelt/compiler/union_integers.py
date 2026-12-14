# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Integers that a ``UNION ALL`` would widen, cast alike in every branch.

A branch that has no value for a column has a NULL in its place: the other
fact's dimension in a query of two facts, a field of the other fact in raw
rows, a rolled-up dimension in a grouping set's branch. Oracle keeps a
``NUMBER``'s precision through the union only where every branch is the same
``NUMBER(p, s)``; beside a NULL of another type, or an untyped one, the column
is a ``NUMBER`` without a precision, which python-oracledb reads as a double:
9007199254740993 arrived as 9007199254740992.0.

Only a column that some branch pads is cast. Where every branch has the value,
the union keeps its type, and a cast to a guessed width would only cut it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from orionbelt.ast.nodes import AliasedExpr, Cast, Expr, Literal, Select


def cast_padded_integers(branches: list[Select], types: Mapping[str, str]) -> list[Select]:
    """*branches* of a ``UNION ALL``, each column of *types* that some branch
    pads with a NULL cast to its type in every branch.

    *types* is by column alias: the type the dialect casts an integer to
    (:func:`~orionbelt.compiler.resolution.union_integer_type`), empty where
    the dialect needs none.
    """
    padded = {
        alias for alias in types if any(_is_null(_column(branch, alias)) for branch in branches)
    }
    if not padded:
        return branches
    return [
        replace(
            branch,
            columns=[
                _cast(column, types[column.alias])
                if isinstance(column, AliasedExpr) and column.alias in padded
                else column
                for column in branch.columns
            ],
        )
        for branch in branches
    ]


def _column(branch: Select, alias: str) -> Expr | None:
    return next(
        (c.expr for c in branch.columns if isinstance(c, AliasedExpr) and c.alias == alias),
        None,
    )


def _is_null(expr: Expr | None) -> bool:
    match expr:
        case Literal(value=None) | Cast(expr=Literal(value=None)):
            return True
    return False


def _cast(column: AliasedExpr, type_name: str) -> AliasedExpr:
    """The value cast, or a NULL of the type alone, not a cast of its cast."""
    value = Literal.null() if _is_null(column.expr) else column.expr
    return replace(column, expr=Cast(expr=value, type_name=type_name))
