# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""SQL Server dialect implementation, SQL Server 2022 and Azure SQL Database.

Probed on SQL Server 2022 (16.0, compatibility level 160;
``design/PLAN_MSSQL_Dialect.md``, section 0a). 2022 is the floor: ``DATETRUNC``,
``GENERATE_SERIES``, ``GREATEST`` and ``IS NOT DISTINCT FROM`` arrive in it. What
sets it apart from the other engines:

* no boolean type: a condition is written as 1, 0 or NULL where a value stands
  (:attr:`Dialect.has_boolean_values`);
* no ``LIMIT``: ``TOP (n)``, or ``OFFSET ... FETCH`` after an ``ORDER BY``; and no
  ``ORDER BY`` in a CTE or a derived table without one of them;
* no ``NULLS FIRST`` / ``NULLS LAST``: NULL is the smallest value, and any other
  place takes a sort key of its own (:meth:`MSSQLDialect._order_keys`);
* no constant in a ``GROUP BY``;
* a decimal quotient keeps 6 places at the widths a sum has, and cuts the rest:
  ``/`` divides in ``FLOAT``, and an average is taken a place past its result;
* a text compared with a ``datetime`` is read by the login's language:
  :class:`TypedTemporalLiterals`;
* text is compared by its column's collation, which by default ignores case, and
  always ignores trailing spaces. A pattern and the catalog's text functions
  match case, as on every other engine.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from typing import Any

from orionbelt.ast.nodes import (
    AliasedExpr,
    Between,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    From,
    FunctionCall,
    InList,
    Literal,
    Moment,
    NestedField,
    OrderByItem,
    RawSQL,
    Select,
    SubqueryExpr,
    UnaryOp,
    Unnest,
    UtcMoment,
    WindowFrame,
    WindowFunction,
)
from orionbelt.dialect.base import (
    Dialect,
    DialectCapabilities,
    IncompatibleListaggOrdersError,
    UnsupportedAggregationError,
    UnsupportedArgumentError,
    UnsupportedFunctionError,
    UnsupportedGroupingError,
    UnsupportedTimeZoneError,
    _json_path_of,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.dialect.temporal_literals import (
    COMPARISONS,
    DATE_LITERAL_RE,
    PASSING_FUNCTIONS,
    TEMPORAL_TYPES,
    TIMESTAMP_LITERAL_RE,
    TypedTemporalLiterals,
    value_arguments,
)
from orionbelt.dialect.windows_zones import WINDOWS_ZONES
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

#: Compares character codes, so it tells case and accents apart.
_BINARY = "COLLATE Latin1_General_100_BIN2"

#: What an unbounded ``SUBSTRING`` asks for: the longest text there is.
_MAX_LENGTH = 2_147_483_647

#: The keys of the largest cube: 4,096 grouping sets are the most a query has
#: (error 10703), and no plan is found for twice as many in parts of 1,024.
_MAX_CUBE_KEYS = 12

#: Units a ``date`` has none of: SQL Server refuses to cut, move or read one by them.
_CLOCK_UNITS = frozenset({"hour", "minute", "second"})

#: The most characters ``CHARINDEX`` looks for (error 8152).
_LONGEST_NEEDLE = 4000

#: The most characters of SQL one function call becomes. A function that reads an
#: argument several times writes it as often, and in each other they multiply.
_LONGEST_CALL = 100_000

#: The last field ``split_part`` returns: it finds each one before it.
_LAST_FIELD = 100

#: Catalog functions SQL Server computes in ``FLOAT``.
_FLOAT_FUNCTIONS = frozenset({"sqrt", "ln", "exp", "power", "log", "to_number"})

#: Functions that return a ``FLOAT`` for one.
_NUMBER_FUNCTIONS = frozenset(
    {"sum", "avg", "abs", "round", "floor", "ceil", "trunc", "mod", "div", "sign"}
)

#: Aggregates by the name SQL Server gives them.
_AGGREGATE_NAMES = {"COUNT": "COUNT_BIG", "ANY_VALUE": "MAX"}

#: The abstract types whose values are numbers here.
_NUMBER_TYPES = frozenset({"int", "float", "decimal", "boolean"})

#: The aggregates that refuse a ``BIT`` (error 8117).
_NO_BIT = frozenset(
    {
        "SUM",
        "AVG",
        "MIN",
        "MAX",
        "ANY_VALUE",
        "STDDEV",
        "STDDEV_SAMP",
        "STDDEV_POP",
        "VARIANCE",
        "VAR_SAMP",
        "VAR_POP",
    }
)


def _json_member(name: str) -> str:
    """One member of a JSON path, quoted and escaped for JSON."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _is_null(expr: Expr) -> bool:
    return isinstance(expr, Literal) and expr.value is None


def _case_values(case: CaseExpr) -> list[Expr]:
    """What *case* may return."""
    values = [then for _, then in case.when_clauses]
    return values if case.else_clause is None else [*values, case.else_clause]


def _utf16_length(text: str) -> int:
    """The length of *text* as SQL Server counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _reads_a_column(node: object) -> bool:
    """Whether *node* reads a column, or SQL text that may: anything else is a
    constant, which a ``GROUP BY`` refuses (error 164)."""
    if isinstance(node, (ColumnRef, NestedField, RawSQL, SubqueryExpr)):
        return True
    if isinstance(node, (list, tuple)):
        return any(_reads_a_column(item) for item in node)
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return any(_reads_a_column(getattr(node, f.name)) for f in dataclasses.fields(node))
    return False


def _calls(node: object) -> Iterator[FunctionCall]:
    """The function calls in *node*, those of a nested query left out."""
    if isinstance(node, FunctionCall):
        yield node
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _calls(item)
    elif dataclasses.is_dataclass(node) and not isinstance(node, Select):
        for f in dataclasses.fields(node):
            yield from _calls(getattr(node, f.name))


def _with_values(node: Any, values: dict[str, Expr]) -> Any:
    """*node* with each output column it names replaced by that column's expression."""
    if isinstance(node, ColumnRef) and node.table is None and node.name in values:
        return values[node.name]
    if isinstance(node, (list, tuple)):
        return type(node)([_with_values(item, values) for item in node])
    if not dataclasses.is_dataclass(node) or isinstance(node, (type, Select)):
        return node
    return replace(
        node,
        **{
            f.name: _with_values(getattr(node, f.name), values)
            for f in dataclasses.fields(node)
            if f.init
        },
    )


#: The end of the series a date spine takes its periods from, as many as
#: ``DATEDIFF`` counts.
_MOST_PERIODS = 2_147_483_646


@DialectRegistry.register
class MSSQLDialect(TypedTemporalLiterals):
    """SQL Server 2022 and Azure SQL Database."""

    has_boolean_values = False
    booleans_as_integers = True
    nulls_last_ascending = False
    nulls_last_descending = True
    like_needs_escape_clause = True
    key_injection_max_keys = 10_000
    #: Compiling a list takes longer the longer it is: over 5 million rows of 1
    #: million keys, 1,000 keys take 0.19 s, 2,000 0.27 s, 3,000 0.97 s and 10,000
    #: 1.9 s, where reading every key takes 0.96 s.
    key_list_max_keys = 2_000
    #: 60,000 are refused (error 8623).
    max_in_list_values = 20_000
    #: 5 million groups by key in 6.5 s, joining a map in 0.13-0.85 s.
    pushes_key_maps = True
    #: ``OPENJSON`` is a syntax error below compatibility level 130, which a
    #: database keeps when its server is upgraded.
    key_map_probe = (
        "SELECT CASE WHEN compatibility_level >= 130 THEN 1 ELSE 0 END AS [joins_key_maps] "
        "FROM sys.databases WHERE database_id = DB_ID()"
    )
    #: ``AVG`` of an integer is an integer, of a decimal cut at 6 places.
    avg_rounds_exact_input = True

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "BIGINT",
        "integer": "INT",
        "double": "FLOAT",
        "date": "DATE",
        "timestamp": "DATETIME2",
        "time": "TIME",
        "string": "NVARCHAR(MAX)",
        "boolean": "BIT",
    }

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "NVARCHAR(MAX)",
        "json": "NVARCHAR(MAX)",
        "int": "INT",
        "float": "FLOAT",
        "decimal": "DECIMAL(38, 10)",
        "date": "DATE",
        "time": "TIME",
        "time_tz": "TIME",
        "timestamp": "DATETIME2",
        "timestamp_tz": "DATETIME2",
        "boolean": "BIT",
    }

    _STORED_TYPE_MAP = {"timestamp_tz": "DATETIMEOFFSET"}

    def __init__(self) -> None:
        super().__init__()
        #: The query being compiled; any other ``Select`` is nested in it.
        self._statement: Select | None = None

    @property
    def name(self) -> str:
        return "mssql"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=False,
            supports_window_filters=False,
            supports_ilike=False,
            unsupported_aggregations=[
                # PERCENTILE_CONT is a window function only, and there is no
                # aggregate that takes an order but STRING_AGG.
                "median",
                "percentile_cont",
                "percentile_disc",
                "mode",
                "first",
                "last",
                "corr",
                "covar_pop",
                "covar_samp",
                "regr_slope",
                "regr_intercept",
                "measure",
            ],
        )

    def quote_identifier(self, name: str) -> str:
        """Brackets, which hold whatever the session's ``QUOTED_IDENTIFIER`` is;
        ``sqlcmd`` turns it off, and ``"name"`` is then a string."""
        return f"[{name.replace(']', ']]')}]"

    def quote_string_literal(self, value: str) -> str:
        """``N'...'`` where *value* is not ASCII, which a plain literal would lose
        (``'日'`` is ``'?'``). An ASCII one stays plain: compared with a
        ``varchar`` column, ``N''`` converts the column, and no index serves it."""
        quoted = self._quoted(value)
        return quoted if value.isascii() else f"N{quoted}"

    def _quoted(self, value: str) -> str:
        """*value* in quotes. A backslash before a line break continues the string
        on the next line, and both are gone: they are written twice. Before a
        carriage return alone, only the backslash is."""
        value = re.sub(r"\\(\r\n|\n)", r"\\\\\1\1", value)
        value = re.sub(r"\\(\r)(?!\n)", r"\\\\\1", value)
        return Dialect.quote_string_literal(self, value)

    # -- the statement -------------------------------------------------------

    def compile(self, ast: Select) -> str:
        self._statement = ast
        try:
            return super().compile(ast)
        finally:
            self._statement = None

    def compile_select(self, node: Select) -> str:
        """A nested query without its order, where it keeps every row: it has no
        effect there, and SQL Server refuses it (error 1033)."""
        nested = self._statement is not None and node is not self._statement
        if nested and node.order_by and node.limit is None and node.offset is None:
            node = replace(node, order_by=[])
        return super().compile_select(node)

    def compile_group_by(self, group_by: list[Expr], grouping: str | None) -> str:
        """Without the constants (:func:`_reads_a_column`), whose groups are the
        same without them. A key repeated in a rollup is a level of its own, so
        a rollup or a cube keeps all of them."""
        if grouping == "cube" and len(group_by) > _MAX_CUBE_KEYS:
            raise UnsupportedGroupingError(
                dialect=self.name, grouping=f"cube of more than {_MAX_CUBE_KEYS} dimensions"
            )
        if grouping is None:
            group_by = [key for key in group_by if _reads_a_column(key)]
        return super().compile_group_by(group_by, grouping) if group_by else ""

    def group_by_keys(self, keys: list[tuple[int, str]]) -> str:
        """The expressions: a position is a constant to SQL Server."""
        return ", ".join(sql for _, sql in keys)

    def _check_listagg_orders(self, node: Select) -> None:
        """Refuse lists in orders that no one sort gives: a ``SELECT`` sorts its
        rows once for all of them (error 8711). An order may continue another."""
        orders = {
            tuple(map(self.compile_order_by, call.order_by))
            for call in _calls([node.columns, node.having, node.order_by])
            if call.name.upper() == "LISTAGG"
        }
        longest = max(orders, key=len, default=())
        if any(order != longest[: len(order)] for order in orders):
            raise IncompatibleListaggOrdersError(self.name)

    def _select_sql(self, node: Select, group_by: str) -> str:
        self._check_listagg_orders(node)
        if node.distinct and any(map(self._needs_null_key, node.order_by)):
            return self._distinct_then_ordered(node)
        having = self.compile_condition(node.having) if node.having else ""
        if node.group_by and not group_by:
            # Grouped by constants alone: no rows make no group, where an
            # aggregate without a GROUP BY returns one row.
            some = "COUNT_BIG(*) > 0"
            having = f"({having}) AND {some}" if having else some

        head = "SELECT DISTINCT" if node.distinct else "SELECT"
        offset = node.offset or 0
        if node.limit is not None and (not offset or node.limit == 0):
            head += f" TOP ({node.limit})"
            offset = 0
        parts = [self._compile_with(node)] if node.ctes else []
        columns = ", ".join(self.compile_expr(c) for c in node.columns) or "*"
        parts.append(f"{head} {columns}")
        if node.from_:
            parts.append(f"FROM {self.compile_from(node.from_)}")
        for join in node.joins:
            if isinstance(join, Unnest):
                parts.append(self.render_unnest(join))
            else:
                parts.append(self.compile_join(join))
        if node.where:
            parts.append(f"WHERE {self.compile_condition(node.where)}")
        if group_by:
            parts.append(group_by)
        if having:
            parts.append(f"HAVING {having}")
        order = self._order_keys(node)
        if offset and not order:
            # OFFSET is part of an ORDER BY, and a DISTINCT query sorts by what
            # it selects alone.
            order = ["1" if node.distinct else "(SELECT NULL)"]
        if order:
            parts.append(f"ORDER BY {', '.join(order)}")
        if offset:
            parts.extend(self.limit_clauses(node.limit, offset))
        return "\n".join(parts)

    def limit_clauses(self, limit: int | None, offset: int | None) -> list[str]:
        """``OFFSET n ROWS FETCH NEXT m ROWS ONLY``, after an ``ORDER BY``. A
        ``Select`` without an offset takes ``TOP`` (:meth:`_select_sql`)."""
        if limit is None and offset is None:
            return []
        clauses = [f"OFFSET {offset or 0} ROWS"]
        if limit is not None:
            clauses.append(f"FETCH NEXT {limit} ROWS ONLY")
        return clauses

    # -- order ---------------------------------------------------------------

    @staticmethod
    def _needs_null_key(item: OrderByItem) -> bool:
        """Whether NULL goes where SQL Server does not put it: it is the smallest
        value, first ascending and last descending."""
        return item.nulls_last is not None and item.nulls_last != item.desc

    def compile_order_by(self, node: OrderByItem) -> str:
        value = self.compile_expr(node.expr)
        key = f"{value} {'DESC' if node.desc else 'ASC'}"
        if not self._needs_null_key(node):
            return key
        last, first = ("1", "0") if node.nulls_last else ("0", "1")
        return f"CASE WHEN {value} IS NULL THEN {last} ELSE {first} END, {key}"

    def _order_keys(self, node: Select) -> list[str]:
        """The keys of *node*'s ``ORDER BY``.

        An output column is sorted by its name, but no expression may read one
        ("Invalid column name"): there it is written out. A key is named once, as
        SQL Server refuses a second (error 169).
        """
        shown = [c for c in node.columns if isinstance(c, AliasedExpr)]
        values = {c.alias: c.expr for c in shown}
        keys: dict[str, str] = {}
        for item in node.order_by:
            named = item.expr
            position = named.value if isinstance(named, Literal) else None
            if isinstance(position, int) and 0 < position <= len(shown) == len(node.columns):
                named = ColumnRef(name=shown[position - 1].alias)
            if isinstance(named, ColumnRef) and named.table is None and named.name in values:
                value = values[named.name]
                if self._needs_null_key(item) and _reads_a_column(value):
                    item = replace(item, expr=value)
                else:  # a constant or a count has no NULL to place
                    item = replace(item, expr=named, nulls_last=None)
            else:
                item = replace(item, expr=_with_values(named, values))
            keys.setdefault(self.compile_expr(item.expr), self.compile_order_by(item))
        return list(keys.values())

    def _distinct_then_ordered(self, node: Select) -> str:
        """``SELECT DISTINCT`` sorts by what it selects, and a key for NULL is
        not: the distinct rows are sorted by an outer query."""
        names = [c.alias for c in node.columns if isinstance(c, AliasedExpr)]
        rows = replace(node, ctes=[], order_by=[], limit=None, offset=None)
        outer = Select(
            columns=[AliasedExpr(expr=ColumnRef(name=name), alias=name) for name in names],
            from_=From(source=rows, alias="__distinct"),
            order_by=node.order_by,
            limit=node.limit,
            offset=node.offset,
            ctes=node.ctes,
        )
        return self._select_sql(outer, "")

    # -- expressions ---------------------------------------------------------

    def _map_function_name(self, name: str) -> str:
        return _AGGREGATE_NAMES.get(name.upper(), name)

    def compile_expr(self, expr: Expr, _parent_prec: int = 0, *, _written: bool = False) -> str:
        match expr:
            case Between():
                expr = replace(
                    expr,
                    low=self._as_compared(expr.low, expr.expr),
                    high=self._as_compared(expr.high, expr.expr),
                )
            case CaseExpr(when_clauses=whens, else_clause=otherwise):
                if all(_is_null(then) for _, then in whens) and (
                    otherwise is None or _is_null(otherwise)
                ):
                    return "NULL"  # a CASE of NULLs has no type (error 8133)
            case FunctionCall(name=name, args=[arg]):
                args = [self._aggregated(name, arg)]
                expr = replace(expr, name=self._map_function_name(name), args=args)
            case WindowFunction(func_name=name, args=args):
                name = self._map_function_name(name)
                if len(args) == 1:
                    args = [self._aggregated(expr.func_name, args[0])]
                expr = replace(expr, func_name=self._STATISTIC_NAMES.get(name, name), args=args)
        return super().compile_expr(expr, _parent_prec, _written=_written)

    def _aggregated(self, name: str, arg: Expr) -> Expr:
        """*arg* as the aggregate *name* takes it: a ``BIT`` as an integer, and an
        integer averaged as a decimal, whose average is not cut to a whole number.
        ``+ 0.0`` keeps a decimal's places and leaves a float one."""
        name = name.upper()
        if name in _NO_BIT and self._is_bit(arg):
            arg = Cast(expr=arg, type_name="INT")
        if name == "AVG" and not self._is_float(arg):
            exact = isinstance(arg, Cast) and arg.type_name.upper().startswith("DECIMAL")
            if not exact:
                arg = BinaryOp(left=arg, op="+", right=Literal(value=0.0))
        return arg

    def _is_bit(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a ``BIT``: a ``CASE`` or a ``COALESCE`` is
        one where each of its values is, a measure's filter included."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind == "boolean"
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper() == "BIT"
            case CaseExpr():
                values = _case_values(expr)
            case FunctionCall(name=name, args=args) if name.lower() in PASSING_FUNCTIONS:
                values = value_arguments(name.lower(), args)
            case _:
                return False
        values = [value for value in values if not _is_null(value)]
        return bool(values) and all(map(self._is_bit, values))

    def _is_float(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a ``FLOAT``."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind == "float"
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper() == "FLOAT"
            case BinaryOp(left=left, op=op, right=right):
                if op.strip() == "/":
                    return True
                return op.strip() in ("+", "-", "*") and (
                    self._is_float(left) or self._is_float(right)
                )
            case UnaryOp(op="-", operand=operand):
                return self._is_float(operand)
            case CaseExpr():
                return any(map(self._is_float, _case_values(expr)))
            case FunctionCall(name=name, args=args):
                name = name.lower()
                if name in _FLOAT_FUNCTIONS:
                    return True
                return name in PASSING_FUNCTIONS | _NUMBER_FUNCTIONS and any(
                    map(self._is_float, value_arguments(name, args))
                )
        return False

    def _compile_in_list(self, node: InList, _parent_prec: int) -> str:
        node = replace(node, values=[self._as_compared(v, node.expr) for v in node.values])
        return super()._compile_in_list(node, _parent_prec)

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        operator = op.strip()
        if operator == "||":
            return self._render_concat([*self._concatenated(left), right])
        if operator in COMPARISONS:
            left, right = self._as_compared(left, right), self._as_compared(right, left)
        if operator == "/" and self._is_moment_quotient(left, right):
            # Of a multiple of its divisor, exact in decimals.
            return f"{self.compile_expr(left)} / {self.compile_expr(right)}"
        return super()._compile_binary_op(left, op, right)

    @staticmethod
    def _concatenated(expr: Expr) -> list[Expr]:
        """The operands of a chain of ``||`` that ends at *expr*."""
        operands: list[Expr] = []
        while isinstance(expr, BinaryOp) and expr.op.strip() == "||":
            operands.append(expr.right)
            expr = expr.left
        return [expr, *reversed(operands)]

    def null_safe_equal(self, left: Expr, right: Expr, value_type: str | None = None) -> Expr:
        """``IS NOT DISTINCT FROM``, which a hash join matches on; it does not on
        the ``OR`` the condition is spelled with."""
        return BinaryOp(left=left, op="IS NOT DISTINCT FROM", right=right)

    def null_safe_equal_sql(
        self, left_sql: str, right_sql: str, value_type: str | None = None
    ) -> str:
        return f"({left_sql} IS NOT DISTINCT FROM {right_sql})"

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def _compile_cast(self, inner: Expr, type_name: str, *, source_exact: bool = False) -> str:
        resolved = self._resolve_type_name(type_name)
        if resolved.upper() == "NVARCHAR(MAX)":
            # A NULL that fills a union's column takes the other side's type.
            # NVARCHAR would widen a VARCHAR column, whose collation then
            # compares otherwise ('ss' and 'ß').
            return "CAST(NULL AS VARCHAR(MAX))" if _is_null(inner) else self._text(inner)
        return f"CAST({self.compile_expr(inner)} AS {resolved})"

    # -- numbers -------------------------------------------------------------

    def promote_dividend(self, dividend_sql: str) -> str:
        """A division in ``FLOAT``. SQL Server gives the quotient of two sums 6
        places, whatever theirs, and cuts the rest: 2 / 3 of ``DECIMAL(38, 2)`` is
        0.666666. Two integers divide to an integer."""
        return f"CAST({dividend_sql} AS FLOAT)"

    def guard_zero_divisor(self, right: Expr | None, right_sql: str) -> str:
        """``NULLIF`` refuses a written NULL, which has no type (error 4151)."""
        if right is not None and _is_null(right):
            return "CAST(NULL AS FLOAT)"
        return super().guard_zero_divisor(right, right_sql)

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """``AVG`` of the integers as decimals: exact, and cut, not rounded, a place
        past the result, where it rounds as the whole average does."""
        return self._cut_average(arg, obml_type, 0)

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """As :meth:`exact_integer_avg`, for a result of 6 places or more: ``AVG``
        of a decimal keeps the decimal's places, and 6 at least."""
        if source_type is None or not isinstance(obml_type, DecimalType):
            return None
        if obml_type.scale < max(source_type.scale, 6):
            return None
        return self._cut_average(arg, obml_type, source_type.scale)

    def _cut_average(self, arg: Expr, obml_type: OBMLType, scale: int) -> Expr | None:
        if not isinstance(obml_type, DecimalType):
            return None
        widest = self._MAX_DECIMAL_PRECISION - self._SUM_HEADROOM_DIGITS
        places = max(min(obml_type.scale + 1, widest), scale)
        decimal = DecimalType(precision=self._MAX_DECIMAL_PRECISION, scale=places)
        return FunctionCall(
            name="AVG", args=[Cast(expr=arg, type_name=self.render_obml_type(decimal))]
        )

    def exact_integer_sum(self, arg: Expr) -> Expr | None:
        """``SUM`` of an ``INT`` is an ``INT``, which overflows (error 8115)."""
        return self._sum_over_widened_argument(arg)

    _STATISTIC_NAMES: dict[str, str] = {
        "STDDEV": "STDEV",
        "STDDEV_SAMP": "STDEV",
        "STDDEV_POP": "STDEVP",
        "VARIANCE": "VAR",
        "VAR_SAMP": "VAR",
        "VAR_POP": "VARP",
    }

    # ``NUMERIC`` is ``DECIMAL``, which every other cast is written with, so a
    # quotient of the exact moments is known by it.
    _MOMENTS_INTEGER = "NUMERIC(38, 0)"
    _MOMENTS_COUNT = "NUMERIC(19, 0)"
    _MOMENTS_DOUBLE = "FLOAT"
    #: A product of more than 38 digits keeps at most 6 places. One past 38
    #: digits is refused, and so is a sum (error 8115).
    _EXACT_SQUARE = ("DECIMAL(38, {scale})", 3)
    #: A sum past 38 digits is refused, whichever branch the CASE takes.
    _MOMENTS_ROW_DIGITS = 13

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """A spread from exact moments: ``STDEV`` works in ``FLOAT``, and can be 0
        for 10^9 + 0 to 9. A group with a value of more digits than
        :attr:`_MOMENTS_ROW_DIGITS` keeps ``STDEV``."""
        if len(aggregate.args) != 1:
            return None
        return self._statistic_from_moments(aggregate, scales)

    def key_map(self, key: str, ordinal: str, pairs: Sequence[tuple[int, int]]) -> str:
        """A JSON text, read by ``OPENJSON``: rows of ``VALUES`` are parsed one by
        one, and 10,000 of them joined in 1.5 s, against 0.18 s."""
        bounds = -(2**63), 2**63 - 1
        fits = all(bounds[0] <= k <= bounds[1] for k, _ in pairs)
        key_type = "BIGINT" if fits else "DECIMAL(38, 0)"
        rows = ",".join(f"[{k},{n}]" for k, n in pairs)
        columns = (
            f"{self.quote_identifier(key)} {key_type} '$[0]', "
            f"{self.quote_identifier(ordinal)} INT '$[1]'"
        )
        return f"(SELECT * FROM OPENJSON(N'[{rows}]') WITH ({columns}))"

    def _is_moment_quotient(self, left: Expr, right: Expr) -> bool:
        return (
            isinstance(left, Cast)
            and isinstance(right, Cast)
            and left.type_name == self._MOMENTS_INTEGER
            and right.type_name == self._MOMENTS_COUNT
        )

    def _render_round(self, args: list[Expr]) -> str:
        """``ROUND`` keeps its argument's type, which may not hold the result:
        9.5 as ``DECIMAL(2, 1)`` overflows. ``+ 0.0`` adds a digit."""
        value = self.compile_expr(args[0], _parent_prec=self._PREC_ADD)
        if not self._is_float(args[0]):
            value = f"{value} + 0.0"
        places = self.compile_expr(args[1]) if len(args) > 1 else "0"
        return f"ROUND({value}, {places})"

    def _render_trunc(self, args: list[Expr]) -> str:
        places = self.compile_expr(args[1]) if len(args) > 1 else "0"
        return f"ROUND({self.compile_expr(args[0])}, {places}, 1)"

    def _render_div(self, args: list[Expr]) -> str:
        """Two integers divide to an integer; the rest of any other quotient is cut."""
        return f"ROUND({self._render_div_operator(args, '/')}, 0, 1)"

    def _render_mod(self, args: list[Expr]) -> str:
        """``%``, which takes no ``FLOAT`` (error 402)."""
        if not any(map(self._is_float, args)):
            return self._render_div_operator(args, "%")
        a, b = (self.compile_expr(arg, _parent_prec=self._PREC_MUL + 1) for arg in args)
        return f"({a} - {b} * ROUND({a} / {b}, 0, 1))"

    def _render_log(self, args: list[Expr]) -> str:
        """The base second."""
        return f"LOG({self.compile_expr(args[1])}, {self.compile_expr(args[0])})"

    def _render_function(self, name: str, args: list[Expr]) -> str:
        rendered = self._function_sql(name, args)
        self._check_size(name, len(rendered))
        return rendered

    def _function_sql(self, name: str, args: list[Expr]) -> str:
        match name:
            case "mod":
                return self._render_mod(args)
            case "ln":
                return f"LOG({self.compile_expr(args[0])})"
            case "ceil":
                return f"CEILING({self.compile_expr(args[0])})"
            case "power":
                # Of the base's type: POWER(2, 0.5) is 1.
                base = self.compile_expr(args[0])
                return f"POWER(CAST({base} AS FLOAT), {self.compile_expr(args[1])})"
            case "coalesce" if all(map(_is_null, args)):
                return "(NULL)"  # error 4127
            case "nullif" if _is_null(args[0]):
                return "(NULL)"  # error 4151
            case "replace":
                return self._render_replace(args)
            case "lpad" | "rpad":
                return self._render_pad(name, args)
        return super()._render_function(name, args)

    def _check_size(self, name: str, size: int) -> None:
        """Refuse a call that becomes more SQL than the server should be given."""
        if size > _LONGEST_CALL:
            reason = (
                f"becomes more than {_LONGEST_CALL:,} characters of SQL here. "
                f"Nest fewer functions in each other, or compute a part of it in a view."
            )
            raise UnsupportedArgumentError(self.name, name, reason)

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """``GREATEST`` and ``LEAST`` leave NULL out."""
        return self._render_null_guard(self._render_named_function(name, args), args)

    # -- text ----------------------------------------------------------------

    def _text(self, value: Expr) -> str:
        """*value* as text. A plain ``CAST`` writes a ``FLOAT`` with 6 digits and a
        ``datetime`` as ``Aug 15 2026``: style 3 writes every digit, 121 ISO. It
        refuses ``-0``. The 0 is a ``BIT``, which leaves the number its type: a
        ``DECIMAL`` may be declared a float."""
        if self._is_float(value):
            number = self.compile_expr(value, _parent_prec=self._PREC_ADD)
            number = f"CASE WHEN {number} = 0 THEN CAST(0 AS BIT) ELSE {number} END"
            return f"CONVERT(NVARCHAR(MAX), {number}, 3)"
        rendered = self.compile_expr(value)
        if self._is_temporal(value):
            return f"CONVERT(NVARCHAR(MAX), {rendered}, 121)"
        return f"CAST({rendered} AS NVARCHAR(MAX))"

    def _exactly(self, value: Expr) -> str:
        """*value* as a text looked for in another, matching case. Converted to
        ``NVARCHAR`` first: a collation of its own would read a ``VARCHAR`` in
        another code page. To ``MAX``: ``CHARINDEX`` refuses a text of more than
        4,000 characters (error 8152), where a shorter type cuts it."""
        if isinstance(value, Literal) and isinstance(value.value, str):
            return f"N{self._quoted(value.value)} {_BINARY}"
        return f"CAST({self.compile_expr(value)} AS NVARCHAR(MAX)) {_BINARY}"

    def _render_concat(self, args: list[Expr]) -> str:
        """``CONCAT``, which reads NULL as no text, so it is tested for. It cuts its
        result at 4,000 characters unless an argument is a ``MAX`` type: the first
        that is not written out."""
        written = [isinstance(a, Literal) for a in args]
        longest = written.index(False) if False in written else 0
        # RawSQL: the argument as text, which this dialect just rendered.
        parts = [
            RawSQL(sql=self._text(a))
            if i == longest or self._is_float(a) or self._is_temporal(a)
            else a
            for i, a in enumerate(args)
        ]
        return self._render_null_guard(self._render_named_function("concat", parts), args)

    def _render_length(self, args: list[Expr]) -> str:
        """``LEN`` leaves trailing spaces out."""
        return f"(LEN({self._text(args[0])} + 'x') - 1)"

    def _render_substring(self, args: list[Expr]) -> str:
        """The length is not optional."""
        if len(args) == 2:
            start = args[1]
            written = start.value if isinstance(start, Literal) else None
            if not (isinstance(written, int) and written < 0):
                args = [*args, Literal.number(_MAX_LENGTH)]
        return super()._render_substring(args)

    def _is_empty(self, value: Expr) -> str | None:
        """The test for a needle of no characters, which ``CHARINDEX`` never
        finds; ``None`` for a written one that has some."""
        if isinstance(value, Literal) and value.value:
            return None
        return f"DATALENGTH({self.compile_expr(value)}) = 0"

    def _render_position(self, args: list[Expr]) -> str:
        """``CHARINDEX``. The server refuses a longer text read from a column."""
        if self._is_written(args[0]) and not self._is_short(args[0]):
            reason = f"looks for a text of {_LONGEST_NEEDLE} characters at most."
            raise UnsupportedArgumentError(self.name, "position", reason)
        found = f"CHARINDEX({self._exactly(args[0])}, {self.compile_expr(args[1])})"
        empty = self._is_empty(args[0])
        if empty is None:
            return found
        haystack = self.compile_expr(args[1], _parent_prec=self._PREC_CMP + 1)
        return f"CASE WHEN {empty} AND {haystack} IS NOT NULL THEN 1 ELSE {found} END"

    def _render_starts_with(self, args: list[Expr]) -> str:
        """By position: ``=`` leaves trailing spaces out."""
        text, prefix = args
        if not self._is_short(prefix):
            return self._is_at_the_end("LEFT", text, prefix)
        return f"({self._render_position([prefix, text])} = 1)"

    def _render_ends_with(self, args: list[Expr]) -> str:
        """As :meth:`_render_starts_with`, both read backwards."""
        text, suffix = args
        if not self._is_short(suffix):
            return self._is_at_the_end("RIGHT", text, suffix)
        haystack = self.compile_expr(text)
        return f"(CHARINDEX(REVERSE({self._exactly(suffix)}), REVERSE({haystack})) = 1)"

    @staticmethod
    def _is_written(value: Expr) -> bool:
        """Whether *value* is a text written out, and not an empty one."""
        return isinstance(value, Literal) and isinstance(value.value, str) and value.value != ""

    def _is_short(self, value: Expr) -> bool:
        """Whether *value* is a written text that ``CHARINDEX`` takes."""
        return (
            self._is_written(value)
            and isinstance(value, Literal)
            and _utf16_length(str(value.value)) <= _LONGEST_NEEDLE
        )

    def _is_at_the_end(self, side: str, text: Expr, part: Expr) -> str:
        """Whether *text* has *part*, of any length, at its ``LEFT`` or ``RIGHT``.
        ``=`` leaves trailing spaces out, so each side gets an ``x``."""
        own = f"{self._text(text)} {_BINARY}"
        wanted = f"{self._text(part)} {_BINARY}"
        length = f"LEN({wanted} + N'x') - 1"
        return f"({side}({own}, {length}) + N'x' = {wanted} + N'x')"

    def _render_replace(self, args: list[Expr]) -> str:
        """Matching case. The result takes the database's collation again."""
        old, new = (self.compile_expr(a) for a in args[1:])
        replaced = f"REPLACE({self._text(args[0])} {_BINARY}, {old}, {new})"
        return self._render_infix(f"{replaced} COLLATE DATABASE_DEFAULT")

    def _render_pad(self, name: str, args: list[Expr]) -> str:
        text, fill = self._text(args[0]), self._text(args[2])
        n = self.compile_expr(args[1], _parent_prec=self._PREC_ADD)
        length = self._render_length(args[:1])
        padding = f"LEFT(REPLICATE({fill}, {n}), {n} - {length})"
        padded = f"{padding} + {text}" if name == "lpad" else f"{text} + {padding}"
        return f"CASE WHEN {length} >= {n} THEN LEFT({text}, {n}) ELSE {padded} END"

    def _render_split_part(self, args: list[Expr]) -> str:
        """The text between two delimiters, each found from the end of the one
        before it. ``STRING_SPLIT`` splits on one character only, and as a subquery
        it stands in no aggregate.

        The text is searched with delimiters added, so there is always a next one.
        A character the delimiter does not have stands before them: the end of the
        text and the start of an added delimiter make none.
        """
        text, delimiter, n = args
        if not (
            isinstance(delimiter, Literal)
            and self._is_short(delimiter)
            and isinstance(n, Literal)
            and isinstance(n.value, int)
        ):
            reason = "takes a delimiter and a field number that are written out, not computed."
            raise UnsupportedArgumentError(self.name, "split_part", reason)
        if n.value > _LAST_FIELD:
            reason = f"returns one of the first {_LAST_FIELD} fields."
            raise UnsupportedArgumentError(self.name, "split_part", reason)
        written = str(delimiter.value)
        own = f"{self._text(text)} {_BINARY}"
        apart = next(c for c in map(chr, range(33, 0x3000)) if c not in written)
        added = f"REPLICATE(CAST(N{self._quoted(written)} AS NVARCHAR(MAX)), {n.value})"
        searched = f"{own} + N{self._quoted(apart)} + {added}"
        self._check_size("split_part", 3 * n.value * len(searched))
        start = "1"
        for _ in range(n.value - 1):
            found = f"CHARINDEX({self._exactly(delimiter)}, {searched}, {start})"
            start = f"{found} + {_utf16_length(written)}"
        end = f"CHARINDEX({self._exactly(delimiter)}, {searched}, {start})"
        length = f"GREATEST(LEAST({end}, LEN({own} + N'x')) - ({start}), 0)"
        return self._render_infix(f"SUBSTRING({own}, {start}, {length}) COLLATE DATABASE_DEFAULT")

    def _render_json_value(self, args: list[Expr]) -> str:
        """``JSON_VALUE``: NULL for an object, an array and a missing path, and for
        a value of more than 4,000 characters."""
        path = self._quote_text(_json_path_of(args[1]))
        return f"JSON_VALUE({self.compile_expr(args[0])}, {path})"

    def _render_to_number(self, args: list[Expr]) -> str:
        """There are no regular expressions: what ``TRY_CAST`` reads and is no
        decimal numeral has a character none has (``1d5``), or no digit (``''``,
        which is 0)."""
        text = f"TRIM({self._text(args[0])})"
        digit = f"{text} LIKE N'%[0-9]%' {_BINARY}"
        other = f"{text} NOT LIKE N'%[^0-9eE.+-]%' {_BINARY}"
        return f"CASE WHEN {digit} AND {other} THEN TRY_CAST({text} AS FLOAT) END"

    def _pattern(self, pattern: str) -> str:
        r"""*pattern* as a literal that matches case, its ``[`` escaped: it opens a
        set of characters here, and nowhere else. A ``\[`` is one already."""
        escaped = re.sub(r"\\.|\[", lambda m: r"\[" if m[0] == "[" else m[0], pattern, flags=re.S)
        return f"N{self._quoted(escaped)}"

    def compile_like_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """The collation on the pattern, which the comparison then follows; on the
        column, it would read a ``VARCHAR`` in another code page."""
        text = self.compile_expr(column, _parent_prec=self._PREC_CMP)
        op = "NOT LIKE" if negated else "LIKE"
        return f"{text} {op} {self._pattern(pattern)} {_BINARY}{self._like_escape_sql()}"

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        text = f"LOWER({self.compile_expr(column)})"
        op = "NOT LIKE" if negated else "LIKE"
        return f"{text} {op} LOWER({self._pattern(pattern)}) {_BINARY}{self._like_escape_sql()}"

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """SQL Server 2022 has no regular expressions."""
        raise UnsupportedFunctionError(self.name, "regex")

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """``STRING_AGG`` over ``NVARCHAR(MAX)``: any other result ends at 8,000
        bytes (error 9829). It takes no ``DISTINCT``."""
        if distinct:
            raise UnsupportedAggregationError(self.name, "listagg distinct")
        sep = self.quote_string_literal("," if separator is None else separator)
        result = f"STRING_AGG({self._text(args[0])}, {sep})"
        if order_by:
            keys = ", ".join(self.compile_order_by(o) for o in order_by)
            result += f" WITHIN GROUP (ORDER BY {keys})"
        return result

    def value_in_leg(self, call: FunctionCall, value: Expr) -> Expr:
        """A listed expression's ``FLOAT`` or time, which :meth:`_text` knows by how
        it is computed, and not as a column of the union."""
        if call.name != "LISTAGG" or any(call.argument_types):
            return value
        written = self._is_float(value) or self._is_temporal(value)
        return Cast(expr=value, type_name="string") if written else value

    def _tuple_key(self, args: list[Expr], kinds: list[str | None]) -> str:
        """The tuple of *args* as one text, equal to another where each field is by
        the column's own collation: ``'a'``, ``'A'`` and ``'a '`` are one value.
        ``|0`` stands between two fields. Joined by ``+``: ``CONCAT`` takes 254
        arguments (error 189)."""
        return " + '|0' + ".join(map(self._key_field, args, kinds))

    def _key_field(self, value: Expr, kind: str | None) -> str:
        """*value*, of the abstract type *kind*, as a text that is the same for
        equal values, and holds no ``|0``.

        A number is written in two styles, as its SQL type may be another than the
        model says: 3 keeps every digit of a ``FLOAT``, and 2 the four places of a
        ``MONEY``. A ``FLOAT`` can be ``-0``, which is 0.

        A text keeps its collation, and loses the spaces at its end, which count
        once more follows. No length stands before it: equal texts differ in theirs
        (``'ss'`` and ``'ß'``). A ``|``, or what the collation takes for one,
        becomes ``|1``.

        The ``CHECKSUM``, the same for texts the column calls equal, tells apart
        those only ``NVARCHAR`` does: a ``VARCHAR`` in a tuple with one becomes
        ``NVARCHAR``, where ``'ss'`` equals ``'ß'`` whatever the column says.
        """
        rendered = self.compile_expr(value, _parent_prec=self._PREC_ADD)
        if kind in _NUMBER_TYPES or self._is_float(value):
            styles = ", ' ', ".join(f"CONVERT(VARCHAR(MAX), {rendered}, {n})" for n in (2, 3))
            return f"CASE WHEN {rendered} = 0 THEN '0' ELSE CONCAT({styles}) END"
        if kind == "timestamp_tz" or self._is_zoned(value):
            return f"CONVERT(VARCHAR(MAX), SWITCHOFFSET({rendered}, 0), 121)"
        if kind in TEMPORAL_TYPES or self._is_temporal(value):
            return f"CONVERT(VARCHAR(MAX), {rendered}, 121)"
        text = f"CONCAT({rendered}, CAST('' AS VARCHAR(MAX)))"
        return f"CONCAT(CHECKSUM({text}), ':', REPLACE(RTRIM({text}), '|', '|1'))"

    def equality_key(
        self, column: Expr, abstract_type: str, *, counted: bool
    ) -> tuple[Expr, str] | None:
        """A string as one of the values its collation calls equal, the same for
        all of them, as MySQL's: ``'a'``, ``'A'`` and ``'a '`` are one value here
        and three in DuckDB, which combines a federated query."""
        if abstract_type != "string":
            return None
        value = self.compile_expr(column)
        keys = [f"CAST({value} AS NVARCHAR(MAX)) {_BINARY}", f"DATALENGTH({value})"]
        # RawSQL: the column just rendered, under a binary collation, and its length.
        return (
            WindowFunction(
                func_name="FIRST_VALUE",
                args=[column],
                partition_by=[column],
                order_by=[OrderByItem(expr=RawSQL(sql=key)) for key in keys],
                # A RANGE frame, the default, sorts by 900 bytes at most.
                frame=WindowFrame(mode="ROWS", start="UNBOUNDED PRECEDING", end="CURRENT ROW"),
            ),
            abstract_type,
        )

    def match_key(self, column: Expr, abstract_type: str) -> Expr | None:
        """A string key without the spaces at its end, which ``=`` ignores, and in
        upper case where its collation ignores case.

        SQL Server has no function for the key a collation compares by. Measured
        over every character of eight collations, this one is the same for no two
        that ``=`` tells apart (but two of ``Turkish_CI_AS`` in a ``VARCHAR``), and
        differs for some it calls equal: a full-width or raised character and the
        plain one, and accents where the collation ignores them.
        """
        if abstract_type != "string":
            return None
        key = FunctionCall(name="RTRIM", args=[column])
        upper = FunctionCall(name="UPPER", args=[key])
        lower = FunctionCall(name="LOWER", args=[key])
        ignores_case = BinaryOp(left=lower, op="=", right=upper)
        return CaseExpr(when_clauses=[(ignores_case, upper)], else_clause=key)

    # -- nested arrays -------------------------------------------------------

    def render_unnest(self, node: Unnest) -> str:
        """``OPENJSON``: an array is a JSON text here."""
        first, *rest = node.column.split(".")
        source = f"{self.quote_identifier(node.parent_alias)}.{self.quote_identifier(first)}"
        if rest:
            inner = "$" + "".join(f".{_json_member(segment)}" for segment in rest)
            source += f", {self._quote_text(inner)}"
        columns = ", ".join(
            f"{self.quote_identifier(code)} {self.nested_column_type(abstract)} "
            f"{self._quote_text('$.' + _json_member(code))}"
            for code, abstract in node.columns
        )
        shape = columns or "[value] NVARCHAR(MAX) '$'"
        apply = "OUTER APPLY" if node.outer else "CROSS APPLY"
        return f"{apply} OPENJSON({source}) WITH ({shape}) AS {self.quote_identifier(node.alias)}"

    # -- dates and times -----------------------------------------------------

    def _moment(self, value: Expr, unit: str) -> str:
        """*value* for a function that reads its *unit*: a text as the date or time
        it is (:meth:`_as_compared`), and a day, which has no clock, as its
        midnight where the unit is an hour or shorter."""
        if isinstance(value, Literal) and isinstance(value.value, str):
            text = value.value.strip()
            if DATE_LITERAL_RE.match(text):
                value = Cast(expr=value, type_name="date")
            elif TIMESTAMP_LITERAL_RE.match(text):
                value = Cast(expr=value, type_name="timestamp")
        rendered = self.compile_expr(value)
        if unit in _CLOCK_UNITS and self._is_day(value):
            return f"CAST({rendered} AS DATETIME2)"
        return rendered

    def _is_day(self, expr: Expr) -> bool:
        """Whether *expr* is known to be a ``DATE``."""
        match expr:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind == "date"
            case Cast(type_name=type_name):
                return self._resolve_type_name(type_name).upper() == "DATE"
            case FunctionCall(name=name, args=args):
                name = name.lower()
                if name in ("last_day", "current_date"):
                    return True
                if name in ("date_trunc", "date_add") and args:
                    unit = args[0].value if isinstance(args[0], Literal) else None
                    return unit not in _CLOCK_UNITS and self._is_day(args[-1])
                return name in PASSING_FUNCTIONS and any(
                    map(self._is_day, value_arguments(name, args))
                )
        return False

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        return self._render_date_trunc_sql(self._moment(value, unit), unit)

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        """``DATETRUNC``. ``week`` starts on the session's ``DATEFIRST``,
        ``iso_week`` on Monday."""
        return f"DATETRUNC({'iso_week' if grain == 'week' else grain}, {column_sql})"

    def _render_week_start_sunday(self, value: Expr) -> str:
        next_day = f"DATEADD(day, 1, {self._moment(value, 'week')})"
        return f"DATEADD(day, -1, DATETRUNC(iso_week, {next_day}))"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        return f"DATEADD({unit}, {self.compile_expr(count)}, {self._moment(value, unit)})"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        return f"DATEADD({unit}, {count}, {date_sql})"

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """``DATEDIFF_BIG`` counts the boundaries between its ends, as the catalog
        does. A week never comes here (:meth:`_render_week_diff`)."""
        return f"DATEDIFF_BIG({unit}, {self._moment(start, 'day')}, {self._moment(end, 'day')})"

    def _render_extract(self, unit: str, value: Expr) -> str:
        if unit == "day_of_week":
            return self._render_iso_day_of_week(value)
        part = "iso_week" if unit == "week" else unit
        return f"DATEPART({part}, {self._moment(value, unit)})"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """``weekday`` counts from the session's first day, ``@@DATEFIRST``."""
        weekday = f"DATEPART(weekday, {self._moment(value, 'day')})"
        return f"(({weekday} + @@DATEFIRST + 5) % 7 + 1)"

    def _render_last_day(self, value: Expr) -> str:
        return f"EOMONTH({self._moment(value, 'day')})"

    def current_date_sql(self) -> str:
        return "CAST(SYSDATETIME() AS DATE)"

    def _render_current_date(self) -> str:
        return self.current_date_sql()

    def _render_session_timestamp(self) -> str:
        return "SYSDATETIME()"

    def random_fraction_sql(self) -> str:
        """``RAND()`` answers once for the whole statement, ``NEWID()`` per row."""
        return "(ABS(CAST(CHECKSUM(NEWID()) AS BIGINT)) % 1000000 / 1000000.0)"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        """``GENERATE_SERIES`` of the periods between the two, which start at one;
        it is empty for a NULL. ``DATEDIFF`` counts boundaries: from March 1st back
        to February 1st is no quarter, so the order is tested too.

        ``TOP`` of a fixed series, which is read no further, rather than a series
        that ends at the last period: of that, compatibility level 170 (Azure SQL,
        SQL Server 2025) expects one row, and joins what the periods are joined to
        by computing it again for each."""
        between = f"DATEDIFF({'day' if grain == 'week' else grain}, {min_date}, {max_date})"
        if grain == "week":
            between += " / 7"
        period = f"DATEADD({grain}, value, {min_date})"
        prev = self.date_add_sql(period, offset_grain, offset)
        return (
            f"SELECT {period} AS spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM (SELECT TOP (CASE WHEN {min_date} <= {max_date} THEN {between} + 1 ELSE 0 END)\n"
            f"             value\n"
            f"      FROM GENERATE_SERIES(0, {_MOST_PERIODS}, 1)\n"
            f"      ORDER BY value) AS {self.quote_identifier('series')}"
        )

    # -- time zones ----------------------------------------------------------

    def _quote_zone(self, zone: str) -> str:
        """The Windows name of *zone* (``W. Europe Standard Time``), the only one
        SQL Server knows a zone by."""
        windows = WINDOWS_ZONES.get(zone)
        if windows is None:
            raise UnsupportedTimeZoneError(self.name, zone)
        return self.quote_string_literal(windows)

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """The clock time in *zone*: ``AT TIME ZONE`` returns it with its offset."""
        return f"CAST({value_sql} AT TIME ZONE {self._quote_zone(zone)} AS DATETIME2)"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        rendered = self.compile_expr(value, _parent_prec=self._PREC_CMP + 1)
        if from_zone is not None:
            rendered = f"{rendered} AT TIME ZONE {self._quote_zone(from_zone)}"
        return self._render_clock_in(rendered, zone)

    def _render_today_in_zone(self, zone: str) -> str:
        return f"CAST({self._render_now_in_zone(zone)} AS DATE)"

    def _render_now_in_zone(self, zone: str) -> str:
        return self._render_clock_in("SYSDATETIMEOFFSET()", zone)

    def _render_moment_value(self, moment: Moment) -> str:
        return f"CAST({self._moment_text(moment)} AS DATETIMEOFFSET)"

    def render_utc_moment(self, node: UtcMoment) -> str:
        return f"(CAST({self.compile_expr(node.expr)} AS DATETIME2) AT TIME ZONE 'UTC')"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """Two times have no difference here but a count of a unit."""
        seconds = f"DATEDIFF(second, {clock}, {utc})"
        return f"DATEADD(second, {seconds}, CAST({value} AS DATETIME2))"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """The first moment of the day. A midnight the clocks repeat is read as the
        first, and one they skip as the moment they go on from."""
        return f"(CAST({day_sql} AS DATETIME2) AT TIME ZONE {self._quote_zone(zone)})"
