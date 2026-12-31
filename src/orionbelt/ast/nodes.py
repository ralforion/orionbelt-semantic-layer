# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Immutable SQL AST nodes. All SQL is generated from these — never string concatenation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


class JoinType(StrEnum):
    LEFT = "LEFT"
    INNER = "INNER"
    RIGHT = "RIGHT"
    FULL = "FULL"
    CROSS = "CROSS"


# Forward-declare the union type; actual definition at module bottom.
# We use strings in annotations and resolve at runtime.


@dataclass(frozen=True)
class Literal:
    """A literal value: number, string, boolean, or NULL.

    ``temporal`` marks text a filter compares with a date or a time, where the
    compiler knows the field is one. The other engines convert such text to
    the field's type themselves; Oracle reads it through the session's date
    format and writes a typed literal instead. Not part of equality, as
    ``ColumnRef.abstract_type`` is not: it says what the value is compared
    with, not what it is.
    """

    value: str | int | float | Decimal | bool | None
    temporal: bool = field(default=False, compare=False, repr=False)

    @classmethod
    def string(cls, v: str) -> Literal:
        return cls(value=v)

    @classmethod
    def number(cls, v: int | float | Decimal) -> Literal:
        return cls(value=v)

    @classmethod
    def null(cls) -> Literal:
        return cls(value=None)

    @classmethod
    def boolean(cls, v: bool) -> Literal:
        return cls(value=v)


@dataclass(frozen=True)
class Star:
    """SELECT * or table.*"""

    table: str | None = None


@dataclass(frozen=True)
class ColumnRef:
    """Reference to a column, optionally qualified by table/alias.

    ``abstract_type`` is the OBML type of the column this names, when the node
    was built somewhere that knew it - the two places that resolve a name against
    the model, ``resolution.make_column_expr`` for the ``columns:`` form and
    ``compiler.expr_parser`` for the ``expression:`` one. A ref invented by a
    planner or a wrapper (a CTE alias, a projected measure) leaves it ``None``,
    because at that point the type genuinely is not known. Carried for the same
    reason :class:`NestedField` carries one: a dialect sometimes has to know
    whether it is looking at a number, and the compiler models no types over
    expression bodies.

    It is **excluded from equality and hashing**. Structural comparison of
    expressions is load-bearing in the planner - ``cfl_projection``,
    ``grain_dedup``, ``filter_wrap``, ``total_wrap`` and the three wrappers all
    compare an expression against a freshly built one - and a ref that came
    through the funnel would otherwise stop matching a hand-built one naming the
    same column. That failure would be silent and would change results, which is
    a worse defect than any this field exists to fix.
    """

    name: str
    table: str | None = None
    abstract_type: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class AliasedExpr:
    """An expression with an alias: expr AS alias."""

    expr: Expr
    alias: str


@dataclass(frozen=True)
class FunctionCall:
    """SQL function call, e.g. SUM(col), DATE_TRUNC('month', col)."""

    name: str
    args: list[Expr] = field(default_factory=list)
    distinct: bool = False
    order_by: list[OrderByItem] = field(default_factory=list)
    separator: str | None = None
    # The fraction of PERCENTILE_CONT / PERCENTILE_DISC. A field of its own, as
    # the separator is, rather than an argument: measure filters wrap every
    # argument, and the multi-fact plan reads a second one as a second column.
    fraction: Decimal | None = None
    # The abstract type the model declares for each column of an aggregate. The
    # expression of a computed one, or of one behind a measure's filter, does not
    # show it, and the multi-fact plan reads it from a union.
    argument_types: list[str | None] = field(default_factory=list)


@dataclass(frozen=True)
class BinaryOp:
    """Binary operation: left op right."""

    left: Expr
    op: str  # +, -, *, /, =, <>, AND, OR, LIKE, etc.
    right: Expr


@dataclass(frozen=True)
class UnaryOp:
    """Unary operation: NOT expr, - expr."""

    op: str
    operand: Expr


@dataclass(frozen=True)
class IsNull:
    """IS NULL / IS NOT NULL check."""

    expr: Expr
    negated: bool = False  # True = IS NOT NULL


@dataclass(frozen=True)
class InList:
    """expr IN (v1, v2, ...) or NOT IN."""

    expr: Expr
    values: list[Expr] = field(default_factory=list)
    negated: bool = False


@dataclass(frozen=True)
class CaseExpr:
    """CASE WHEN ... THEN ... ELSE ... END."""

    when_clauses: list[tuple[Expr, Expr]] = field(default_factory=list)
    else_clause: Expr | None = None


@dataclass(frozen=True)
class Cast:
    """CAST(expr AS type).

    ``source_exact`` says the value being cast cannot be a float: an aggregate
    that carries its operand's type over a column the model declares with an
    exact width. Only the compiler can know it - the model is where the widths
    are - so it is recorded here rather than inferred at codegen, and only
    ClickHouse reads it. That engine converts through the value's own text to
    round a float exactly, which an exact operand does not need and which is
    most of the length of its generated SQL.

    ``obml_type`` says *type_name* is an OBML type (``timestamp``,
    ``decimal(18, 2)``) rather than an abstract column type, so codegen renders
    it as a dimension's ``resultType`` renders: on ClickHouse an OBML
    ``timestamp`` is ``DateTime64(3)``, an abstract one ``DateTime``. A node
    built before the dialect is known uses it to match the projection it is
    compared with.
    """

    expr: Expr
    type_name: str
    obml_type: bool = False
    #: Excluded from equality and hashing: two casts of the same value to the
    #: same type are the same cast, and this only says how one engine may
    #: render it. The planners match expressions to remap an ORDER BY onto a
    #: projection, and a hint that split those matches would drop the ordering.
    source_exact: bool = field(default=False, compare=False)
    #: Whether the value is tested against the type's range before it is cast,
    #: on an engine whose cast past it returns a wrong number. Only Dremio reads
    #: it (``DremioDialect.cast_to_obml_type``), and only on the casts typing a
    #: measure, metric or formula, not on a cast the compiler builds for its own
    #: arithmetic. Excluded from equality as *source_exact* is, for the same
    #: reason, and carried by a planner that takes a cast off and puts it back.
    range_checked: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class SubqueryExpr:
    """A subquery used as an expression."""

    query: Select


@dataclass(frozen=True)
class Exists:
    """``[NOT ]EXISTS (<subquery>)`` predicate.

    Used by the ``exists`` / ``nonexists`` filter operators.  Codegen is
    portable across all 8 dialects; the only dialect-specific surface is
    identifier quoting inside ``subquery``.
    """

    subquery: Select
    negated: bool = False


@dataclass(frozen=True)
class RandomFraction:
    """A random number in ``[0, 1)``, drawn again for every row.

    Each engine spells it its own way
    (:meth:`~orionbelt.dialect.base.Dialect.random_fraction_sql`); online
    validation's percent sample filters on it.
    """


@dataclass(frozen=True)
class RawSQL:
    """Escape hatch for dialect-specific raw SQL fragments.

    Use sparingly — prefer AST nodes for correctness.
    """

    sql: str


@dataclass(frozen=True)
class Between:
    """expr BETWEEN low AND high."""

    expr: Expr
    low: Expr
    high: Expr
    negated: bool = False


@dataclass(frozen=True)
class Unnest:
    """A parent's array column, unnested into rows beside it.

    Not a :class:`Join`, because the engines do not agree that it is one. It is
    a comma-lateral on BigQuery, DuckDB, Postgres and Snowflake, a ``LATERAL
    VIEW`` on Databricks, an ``ARRAY JOIN`` on ClickHouse, and a ``JSON_TABLE``
    on MySQL - four different clause shapes, only some of which take an ``ON``.
    ``compile_join`` renders ``<type> JOIN <source> ON <expr>`` and cannot spell
    the rest, so this is its own node with its own per-dialect renderer.

    There is no join predicate for the same reason there is no join key: the
    correlation is containment. Each output row pairs one parent row with one
    element of that parent's own array.
    """

    parent_alias: str
    column: str
    """The parent's array column. Dotted for an array inside a struct."""
    alias: str
    """Alias the unnested element is addressed by."""
    columns: tuple[tuple[str, str], ...] = ()
    """``(code, abstract_type)`` per child column. Only MySQL needs them: its
    ``JSON_TABLE`` declares the shape it is extracting rather than inferring it,
    and maps each abstract type to its SQL type when rendering. Abstract rather
    than SQL so a fragment built without a dialect - an ``EXISTS`` body,
    resolved before one is chosen - is still complete.
    """
    outer: bool = True
    """Keep a parent row whose array is empty. The default, because a charge
    with no labels still contributes its cost to an unfiltered total - measured,
    61% of the rows in a real billing export carry none.
    """


@dataclass(frozen=True)
class NestedField:
    """A column of an unnested element, addressed the way its dialect wants.

    Not a :class:`ColumnRef`, because the engines do not agree that it is one.
    ``L."Key"`` reads the field on six of the seven that unnest, but Snowflake's
    ``FLATTEN`` hands back a row whose ``value`` column holds the element as a
    VARIANT, so there the same reference is ``L.value:"Key"::string`` - measured,
    the column form does not compile at all.

    The node carries the *abstract* type rather than a rendered one so it stays
    dialect-free: only the VARIANT dialect needs a type here, and only it knows
    how to spell one.
    """

    alias: str
    """The unnest's alias - the element, or the row holding it."""
    field: str
    """The element field's physical name (``DataObjectColumn.code``)."""
    abstract_type: str | None = None
    """The column's ``abstractType``, as its OBML spelling."""


@dataclass(frozen=True)
class RegexMatch:
    """Regex match predicate. Each dialect renders its native syntax.

    Postgres uses the ``~`` / ``!~`` operators; Snowflake / BigQuery /
    Dremio / DuckDB use ``REGEXP_LIKE`` (or ``REGEXP_CONTAINS``);
    MySQL / Databricks use ``REGEXP`` / ``RLIKE``; ClickHouse uses ``match``.
    """

    column: Expr
    pattern: str
    negated: bool = False


@dataclass(frozen=True)
class LikeMatch:
    """``[NOT] [I]LIKE`` predicate. Each dialect renders its native syntax.

    A backslash in *pattern* escapes ``%``, ``_`` and itself, as in Postgres
    and as OBSQL parses a pattern; each dialect says so in its own terms (see
    ``Dialect.like_needs_escape_clause``).

    Case-insensitive: Postgres / Snowflake / DuckDB / Databricks / ClickHouse
    use ``ILIKE``; Dremio has only the ``ILIKE(value, pattern, escape)``
    function; BigQuery and MySQL have neither and compare ``LOWER`` of both
    sides.
    """

    column: Expr
    pattern: str
    negated: bool = False
    case_insensitive: bool = False


@dataclass(frozen=True)
class InTimeZone:
    """Read *expr* as wall clock in *zone*. Each dialect renders its own form.

    ``AT TIME ZONE`` on DuckDB and Postgres, ``toTimeZone`` on ClickHouse,
    ``CONVERT_TIMEZONE`` on Snowflake and Dremio, ``CONVERT_TZ`` on MySQL,
    ``DATETIME(x, zone)`` on BigQuery, ``convert_timezone`` on Databricks.

    ``from_zone`` is set when the value carries no zone of its own: a naive
    timestamp only means something once the model says which zone it was
    written in. An engine converting an already-aware value needs no such
    hint, and giving it one would convert twice - measured on MySQL, where
    applying the same conversion twice moves 00:30 to 02:30.
    """

    expr: Expr
    zone: str
    from_zone: str | None = None


@dataclass(frozen=True)
class WallClock:
    """The date and time *expr*, a timestamp with a zone, shows on its clock.

    What a filter compares and a period truncates, so that midnight is one
    midnight whatever offset a value carries, and the hour the clocks go back
    over is one hour. Snowflake and ClickHouse render it: a ``TIMESTAMP_TZ``,
    and a ``DateTime64`` read in a zone, compare as the moment they are, where
    the other engines' time read in a zone is its clock time already.

    A filter's value is one only where it names an offset of its own and the query
    has no zone: it is the clock time of that moment in the session's. In a query
    zone it is a :class:`MomentClock`.
    """

    expr: Expr
    zone: str | None = None


@dataclass(frozen=True)
class Moment:
    """A filter's value that names an offset (``2024-03-31T22:00:00Z``), compared
    with a timestamp column as it is stored.

    *clock* is its date and time, *offset* what it adds to UTC (``+00:00``).
    *stored_in* is the zone a column without one was written in: the clock time
    there is compared with it.
    """

    clock: str
    offset: str
    stored_in: str | None = None


@dataclass(frozen=True)
class MomentClock:
    """The clock time a :class:`Moment` has in *zone*, compared with a period, or a
    time shown, which is one: in SQL, so that every engine shows what it compares.

    *naive* where the period is declared a timestamp without a zone.
    """

    moment: Moment
    zone: str
    naive: bool = False


@dataclass(frozen=True)
class PeriodOffset:
    """*expr*, the clock time a period starts at, with the offset it has in *zone*.

    Put on the final columns only, once the rows are grouped: every period has
    one offset then, and a query inside compares clock times. In the session's
    zone where *zone* is unset. *time_of_day* where the period is an hour, a
    minute or a second, which starts at that time and not at midnight.
    *fraction* where it is the time itself, a column shown without a grain,
    which keeps its fraction of a second.
    """

    expr: Expr
    zone: str | None = None
    time_of_day: bool = False
    fraction: bool = False


@dataclass(frozen=True)
class UtcPeriod:
    """The UTC time a time with a zone is, or the one its period at *grain* (an
    hour, a minute or a second) starts at, where the model keeps the two times its
    zone's clocks show twice apart (``repeatedDSTHour: separate``).

    *utc* is the time read in UTC and *clock* the same time read in the query's
    zone, both clock times (:class:`WallClock`). A period starts at its clock
    time's truncation moved back by the time's own offset, *clock* less *utc*: the
    hour the clocks go back over is two hours. The query groups, compares and
    steps by this UTC time, which no clock change touches; only the final columns
    show it in the query's zone (:class:`UtcMoment`).
    """

    utc: Expr
    clock: Expr
    grain: str | None = None


@dataclass(frozen=True)
class OffsetShift:
    """*value*, a clock time, moved back by the offset *clock* is ahead of *utc*,
    the same time read in UTC: the UTC time of *value* at that offset."""

    value: Expr
    utc: Expr
    clock: Expr


@dataclass(frozen=True)
class UtcMoment:
    """*expr*, a UTC time (:class:`UtcPeriod`), as the moment it is, shown in
    *zone* where the engine has a type that holds one. Put on the final columns."""

    expr: Expr
    zone: str


@dataclass(frozen=True)
class RelativeDateRange:
    """Relative date range predicate on a column (half-open interval)."""

    column: Expr
    unit: str  # day, week, month, quarter, year
    count: int
    direction: str  # past or future
    include_current: bool = True
    calendar: bool = False
    """Whole calendar periods (this quarter, the last full month) rather than
    ``count`` units back from today."""
    to_date: bool = False
    """The current calendar period up to today (year to date); ``calendar`` only."""
    zone: str | None = None
    """Set where *column* is a timestamp column as stored and the range's dates are
    the clock's in this zone: it is compared with the moments they start at there
    (:mod:`orionbelt.compiler.filter_moments`)."""
    stored_in: str | None = None
    """With *zone*, the zone a column stored without one was written in."""
    grain: str | None = None
    """With *zone*, the period the filter's subject is (a month, a fiscal quarter):
    each date is moved to the first start of one on or after it."""


@dataclass(frozen=True)
class WindowFrame:
    """ROWS/RANGE BETWEEN start AND end."""

    mode: str = "ROWS"  # ROWS | RANGE
    start: str = "UNBOUNDED PRECEDING"
    end: str = "CURRENT ROW"


@dataclass(frozen=True)
class WindowFunction:
    """Window function: func(args) OVER ([PARTITION BY ...] [ORDER BY ...] [frame])."""

    func_name: str
    args: list[Expr] = field(default_factory=list)
    partition_by: list[Expr] = field(default_factory=list)
    order_by: list[OrderByItem] = field(default_factory=list)
    frame: WindowFrame | None = None
    distinct: bool = False


# The union of all expression types.
Expr = (
    Literal
    | Star
    | ColumnRef
    | AliasedExpr
    | FunctionCall
    | BinaryOp
    | UnaryOp
    | IsNull
    | InList
    | CaseExpr
    | Cast
    | SubqueryExpr
    | Exists
    | RawSQL
    | RandomFraction
    | Between
    | RegexMatch
    | LikeMatch
    | RelativeDateRange
    | InTimeZone
    | WallClock
    | Moment
    | MomentClock
    | PeriodOffset
    | UtcPeriod
    | OffsetShift
    | UtcMoment
    | WindowFunction
    | NestedField
)


@dataclass(frozen=True)
class From:
    """FROM clause: a table name or subquery with optional alias."""

    source: str | Select
    alias: str | None = None
    sample_percent: float | None = None
    """Read only this percent of the table, in the dialect's
    :meth:`~orionbelt.dialect.base.Dialect.table_sample_clause`."""


@dataclass(frozen=True)
class Join:
    """JOIN clause."""

    join_type: JoinType
    source: str | Select
    alias: str | None = None
    on: Expr | None = None


@dataclass(frozen=True)
class OrderByItem:
    """ORDER BY item with direction."""

    expr: Expr
    desc: bool = False
    nulls_last: bool | None = None


@dataclass(frozen=True)
class CTE:
    """Common Table Expression: WITH name AS (query or UNION ALL)."""

    name: str
    query: Select | UnionAll | Except | RawSQL


@dataclass(frozen=True)
class Select:
    """A complete SELECT statement."""

    columns: list[Expr] = field(default_factory=list)
    from_: From | None = None
    joins: list[Join | Unnest] = field(default_factory=list)
    """Join clauses and unnests, in the order the planner walked the path.

    One list rather than two, because the order between them matters: an unnest
    names its parent, so it has to follow whatever put that parent in scope.
    Keeping them apart would make the planner interleave them again at render
    time, from information it no longer has.
    """
    where: Expr | None = None
    group_by: list[Expr] = field(default_factory=list)
    having: Expr | None = None
    order_by: list[OrderByItem] = field(default_factory=list)
    limit: int | None = None
    offset: int | None = None
    ctes: list[CTE] = field(default_factory=list)
    distinct: bool = False
    grouping: str | None = None
    """Hierarchical grouping modifier: 'rollup' or 'cube'.

    When set, the dialect emits ``GROUP BY ROLLUP(...)`` / ``GROUP BY CUBE(...)``
    (or ClickHouse-style ``GROUP BY ... WITH ROLLUP``) instead of plain
    ``GROUP BY``. The planner is responsible for appending the
    ``GROUPING(dim) AS _g_<dim>`` columns to the SELECT projection."""


@dataclass(frozen=True)
class UnionAll:
    """UNION ALL of multiple SELECT statements."""

    queries: list[Select] = field(default_factory=list)


@dataclass(frozen=True)
class Except:
    """EXCEPT of two SELECT statements: left EXCEPT right."""

    left: Select
    right: Select
