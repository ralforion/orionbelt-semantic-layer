# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The abstract type an expression has, where the expression shows it."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from orionbelt.ast.nodes import (
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Exists,
    Expr,
    FunctionCall,
    InList,
    InTimeZone,
    IsNull,
    LikeMatch,
    Literal,
    NestedField,
    RegexMatch,
    UnaryOp,
)
from orionbelt.models.functions import lookup_function
from orionbelt.models.semantic import DataType

_ABSTRACT_TYPES = frozenset(kind.value for kind in DataType)
_NUMBERS = frozenset({"int", "float", "decimal"})
_ARITHMETIC = frozenset({"+", "-", "*", "/", "%"})
#: Functions whose first argument alone is a value they return.
_FIRST_VALUE = frozenset({"nullif"})


def expression_kind(expr: Expr) -> str | None:
    """The abstract type of *expr*, or ``None`` where it does not show one."""
    match expr:
        case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
            return kind
        case Literal(value=value):
            return _literal_kind(value)
        case Cast(type_name=name):
            return name if name in _ABSTRACT_TYPES else None
        case CaseExpr(when_clauses=whens, else_clause=otherwise):
            values = [then for _, then in whens]
            return _first_kind([*values, *([otherwise] if otherwise else [])])
        case UnaryOp(op=op, operand=operand):
            return "boolean" if op.upper() == "NOT" else expression_kind(operand)
        case BinaryOp(left=left, op=op, right=right):
            return _operator_kind(op.strip(), left, right)
        case IsNull() | InList() | Between() | LikeMatch() | RegexMatch() | Exists():
            return "boolean"
        case InTimeZone():
            return "timestamp"
        case FunctionCall(name=name, args=args):
            return _function_kind(name, args)
    return None


def _first_kind(values: Iterable[Expr]) -> str | None:
    return next((kind for kind in map(expression_kind, values) if kind is not None), None)


def _literal_kind(value: str | int | float | Decimal | bool | None) -> str | None:
    match value:
        case None:
            return None
        case bool():
            return "boolean"
        case int():
            return "int"
        case str():
            return "string"
    return "decimal"


def _operator_kind(op: str, left: Expr, right: Expr) -> str | None:
    if op == "||":
        return "string"
    if op not in _ARITHMETIC:
        return "boolean"
    kinds = {expression_kind(left), expression_kind(right)}
    # A date less a date, or a number of days, is one thing here and another there.
    return "decimal" if kinds & _NUMBERS and not kinds - _NUMBERS - {None} else None


def _cast_kind(target: Expr) -> str | None:
    """The kind of the type a ``cast`` names, as ``'decimal(18, 2)'``."""
    if not (isinstance(target, Literal) and isinstance(target.value, str)):
        return None
    name = target.value.split("(")[0].strip().lower()
    name = {"integer": "int", "bigint": "int", "double": "float"}.get(name, name)
    return name if name in _ABSTRACT_TYPES else None


def _function_kind(name: str, args: list[Expr]) -> str | None:
    spec = lookup_function(name)
    if spec is None:
        return None
    if spec.name == "cast":
        return _cast_kind(args[1]) if len(args) > 1 else None
    if spec.result_type == "numeric":
        return "decimal"
    if spec.result_type == "argument":
        return _first_kind(args[:1] if spec.name in _FIRST_VALUE else args)
    return spec.result_type if spec.result_type in _ABSTRACT_TYPES else None
