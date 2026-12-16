# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Dremio dialect implementation."""

from __future__ import annotations

import dataclasses
import re
from decimal import Context, Decimal, InvalidOperation, localcontext
from textwrap import indent

from orionbelt.ast.nodes import (
    AliasedExpr,
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    InList,
    IsNull,
    Literal,
    Moment,
    OrderByItem,
    Select,
    Unnest,
    UtcMoment,
)
from orionbelt.dialect.base import (
    Dialect,
    DialectCapabilities,
    UnsupportedAggregationError,
    UnsupportedNestedAccessError,
    _dremio_access,
    _dremio_row_type,
    _json_path_of,
)
from orionbelt.dialect.number_rows import digits_below, numbers_by_thousands
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

_DECIMAL_TYPE = re.compile(r"^DECIMAL\(\s*(\d+)\s*,\s*(\d+)\s*\)$", re.IGNORECASE)

#: What a decimal cast fails with past its type (:meth:`DremioDialect._compile_checked_cast`).
_PAST_DECIMAL = "OBSL: a value past {type}"

#: Digits of the context a literal is tested in: past any decimal type's 38 and
#: its places, and any literal's of a model.
_WIDE_CONTEXT = 200

#: The largest bound written as a plain literal: Dremio refuses a numeric
#: literal past a 64-bit integer ("Numeric literal ... out of range").
_LITERAL_BOUND = 2**63 - 1

#: The units ``DATE_TRUNC`` rounds up before 1970 (:func:`_floor_sql`).
_FIXED_UNITS = frozenset({"second", "minute", "hour", "day"})

#: The days from 0001-01-01 to 1970-01-01: a value moved forward by them is
#: in 1970 or later from the year 1 on (:func:`_floor_sql`).
_DAYS_TO_1970 = 719162


def _floor_sql(unit: str, value_sql: str) -> str:
    """*value_sql* floored to the start of its *unit*, before 1970 as after.

    Dremio's ``DATE_TRUNC`` of a second, a minute, an hour or a day rounds a
    time before 1970 up to the next one, as if it cut the milliseconds since
    1970 toward zero. Measured on 26.0 over a column: New York's 1969-12-31
    20:00 fell on 1970-01-01, 1969-04-27 01:30 in the hour of 02:00, and
    1969-12-31 18:59:59.999 in the second of 19:00. The day of the same time
    written as a literal was right, and so were a week, a month, a quarter and
    a year.

    So the value is moved past 1970 by whole days, truncated there, and moved
    back by the same days: a day is a whole number of each unit, so the start
    of the unit moves with it. Measured right from 0001-01-01 to 9999-12-31.
    Two other things ``DATE_TRUNC`` did are kept. Dremio still reads the
    truncation of a column as a range of it, so a filter on a day or an hour
    skips the files and partitions it did before: a cast to a date and back
    was right but read all of them. And the value keeps its type: a date stays
    a date, which a ``DATE`` column is compared with without a cast, and a
    time stays a time.
    """
    if unit not in _FIXED_UNITS:
        return f"DATE_TRUNC('{unit}', {value_sql})"
    shifted = f"TIMESTAMPADD(DAY, {_DAYS_TO_1970}, {value_sql})"
    return f"TIMESTAMPADD(DAY, -{_DAYS_TO_1970}, DATE_TRUNC('{unit}', {shifted}))"


def _is_latin1(value: str) -> bool:
    """Whether Dremio can type *value* as a plain literal: ISO-8859-1 only."""
    return all(ord(char) <= 0xFF for char in value)


class UnsupportedSeparatorError(UnsupportedAggregationError):
    """A LISTAGG separator Dremio cannot write: one that is not ASCII.

    A domain error rather than a wrong or unreadable result, so routers surface
    the same 422 as every other unsupported-aggregation case.
    """

    def __init__(self, separator: str) -> None:
        self.dialect = "dremio"
        self.aggregation = "listagg"
        Exception.__init__(
            self,
            f"Dialect 'dremio' cannot write the LISTAGG separator {separator!r}: "
            f"it holds a character outside ASCII, and Dremio cuts such a "
            f"separator short. Use an ASCII separator, or query it on another "
            f"dialect.",
        )


def _fits(literal: Literal, obml_type: DecimalType) -> bool:
    """Whether *literal* needs no test before a cast to *obml_type*.

    A NULL, or text that is no number, cannot overflow the type (text that is
    no number fails the cast on its own). A number, or text of one, needs none
    when, rounded half up to the type's places as a cast rounds it, it is
    short of the type's bound: 99.995 rounds to 100.00, past ``decimal(4, 2)``.
    In a context wide enough for any such type: Python's default 28 digits
    cannot hold 0.5 at 38 places.
    """
    value = literal.value
    if isinstance(value, bool):
        return False
    with localcontext(Context(prec=_WIDE_CONTEXT)):
        try:
            number = Decimal(value.strip() if isinstance(value, str) else str(value))
        except InvalidOperation:
            return True
        if value is None or not number.is_finite():
            return value is None
        bound = Decimal(10) ** (obml_type.precision - obml_type.scale)
        return abs(number) < bound - Decimal(5).scaleb(-obml_type.scale - 1)


def _guarded_by_flags(node: Select) -> Select:
    """*node*, a rollup or cube, each column of a grouping key NULL where its
    ``GROUPING()`` flag rolls the key up, as the rollup returns it.

    A key that is an unqualified column is qualified with the one relation
    *node* reads: Dremio reads such a key's name in the ``GROUP BY`` as the
    column's alias, and refuses the ``GROUPING()`` it then holds.
    """
    relation = None
    if node.from_ is not None and not node.joins:
        source = node.from_.source
        relation = node.from_.alias or (source if isinstance(source, str) else None)

    def qualified(key: Expr) -> Expr:
        if relation is not None and isinstance(key, ColumnRef) and key.table is None:
            return dataclasses.replace(key, table=relation)
        return key

    keys = [(key, qualified(key)) for key in node.group_by]

    def key_of(expr: Expr) -> Expr | None:
        return next((own for key, own in keys if key == expr), None)

    columns: list[Expr] = []
    for column in node.columns:
        if isinstance(column, AliasedExpr) and (key := key_of(column.expr)) is not None:
            kept = BinaryOp(
                left=FunctionCall(name="GROUPING", args=[key]), op="=", right=Literal.number(0)
            )
            column = AliasedExpr(expr=CaseExpr(when_clauses=[(kept, key)]), alias=column.alias)
        elif (
            isinstance(column, AliasedExpr)
            and isinstance(column.expr, FunctionCall)
            and column.expr.name == "GROUPING"
        ):
            args = [key_of(arg) or arg for arg in column.expr.args]
            column = AliasedExpr(
                expr=dataclasses.replace(column.expr, args=args), alias=column.alias
            )
        columns.append(column)
    return dataclasses.replace(node, columns=columns, group_by=[own for _, own in keys])


@DialectRegistry.register
class DremioDialect(Dialect):
    """Dremio dialect — reduced function surface, quoting differences."""

    #: Its ``GREATEST`` skips a NULL argument (measured), so a computed
    #: ``substring`` start is tested for NULL first.
    _GREATEST_SKIPS_NULL = True

    like_needs_escape_clause = True

    #: Measured over 5 million rows: every key in 0.40-0.64 s, 1,000 keys in
    #: 0.14-0.36 s, 10,000 in 0.42-0.63 s.
    key_injection_max_keys = 1_000
    #: 5 million groups by key in 2.4 s, joining a map in 0.78-0.95 s.
    pushes_key_maps = True

    @property
    def name(self) -> str:
        return "dremio"

    def compile_select(self, node: Select) -> str:
        """The base SELECT, a rollup's or cube's keys NULL by their ``GROUPING()``.

        Dremio's planner carries a filter's constant through a rollup: under
        ``WHERE region = 'EU'``, a query reading the rolled-up rows, even
        ``SELECT *`` from them, read 'EU' on the grand total, where the rollup
        alone returns NULL; so did a rollup of a CTE the filter is in, the
        union of two facts. A total, a filter context or the facts' rollup
        read the subtotals as the region's rows. Each key's column is returned
        as ``CASE WHEN GROUPING(key) = 0 THEN key END``, which the planner
        does not read as the constant (:func:`_guarded_by_flags`).
        """
        if node.grouping is not None and node.group_by:
            node = _guarded_by_flags(node)
        return super().compile_select(node)

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=False,
            supports_window_filters=False,
            supports_ilike=False,
            # ``FLATTEN`` is a projection function, so the unnest goes in the
            # SELECT list of a derived table rather than in the FROM clause -
            # see :meth:`render_unnest`. The planner reads this and falls back
            # to a nested object's ``code`` where one is declared.
            supports_from_unnest=False,
            # ``measure`` is Databricks Metric View specific.
            unsupported_aggregations=[
                "mode",
                "measure",
                # The value at the greatest / least key. Dremio has no MAX_BY,
                # takes no ORDER BY inside ARRAY_AGG, indexes arrays only by a
                # literal, and its ARRAY_AGG ... WITHIN GROUP returns an empty
                # array for the group whose key is NULL (probed: DE right, the
                # NULL group [], where MAX, ARRAY_AGG, LISTAGG and
                # PERCENTILE_DISC see its rows), which reads as a NULL first /
                # last: a wrong answer rather than an error.
                "first",
                "last",
                # Not in Dremio's grammar: ``CORR (`` and ``REGR_SLOPE (`` are
                # parse errors on 26.0, where COVAR_SAMP and COVAR_POP run.
                "corr",
                "regr_slope",
                "regr_intercept",
            ],
        )

    def render_unnest(self, node: Unnest) -> str:
        """Dremio has no FROM-clause unnest, so this refuses.

        ``FLATTEN`` is a **projection** function: the unnest goes in the SELECT
        list of a derived table, and the fields are read from outside it::

            FROM (SELECT c.id, c.cost, FLATTEN(c.labels) AS l FROM charges c) f

        That restructures the query rather than extending its FROM clause, so it
        belongs with the planner rather than here. Measured to work, including
        the outer form emulated by a UNION ALL of the non-empty flatten and the
        rows whose array is empty.

        Until then a model reaches its data on Dremio through the ``code``
        fallback, which is what the fallback is for.
        """
        raise UnsupportedNestedAccessError(self.name, node.alias)

    def exact_integer_sum(self, arg: Expr) -> Expr | None:
        """``SUM`` over BIGINT accumulates in 64 bits here, and wraps.

        Measured against Dremio OSS: two rows of 9000000000000000000 sum to
        -446744073709551616, a negative total from two positive rows, and
        ``CAST(SUM(qty) AS BIGINT)`` - what OBSL emitted - returns the same,
        because the accumulator has already wrapped by the time the cast runs.
        Casting the argument first returns 18000000000000000000.

        The same overflow ``exact_integer_avg`` below already dodges inside its
        own rewrite, which is where it was first found (#318). It reaches a
        plain ``SUM`` by the same road (#338).
        """
        return self._sum_over_widened_argument(arg)

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """The decimal summed as it is, divided by :meth:`Dialect._truncated_average`.

        Dremio's ``AVG`` of a decimal is a double: 12345678901234.565 came back
        1.2345678901234564E13, and 9999999999999999.99 as 1.0E16, which a
        ``DECIMAL(18, 2)`` cast turned into 0. ``SUM`` of a decimal is exact.
        Past the room the average's integer part has, ``AVG`` is kept, as on
        every engine; here a decimal overflow would return 0, not an error.
        """
        return self._divided_decimal_average(arg, obml_type, source_type)

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """The integer summed as a decimal, divided once (:meth:`Dialect._divided_integer_average`).

        Widened inside the ``SUM``: a 64-bit total wraps silently on Dremio.
        Measured: ``AVG(x)`` returns 1e+18 for an average of
        1000000000000000003, so the rewrite fixes more than the floating-point
        drift it was written for.
        """
        return self._divided_integer_average(arg, obml_type)

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """Dremio: supports multi-level paths via the ``code`` field.

        Dremio namespaces can be arbitrarily deep (Space.Folder.SubFolder.Table).
        When ``database`` and ``schema`` are empty, ``code`` is used as the full
        path (user encodes the complete Dremio path in the OBML ``code`` field).
        Otherwise falls back to the standard 3-part format.
        All components are quoted to prevent SQL injection.

        Unlike the other three-part dialects this does *not* refuse a
        ``database`` with no ``schema``: a Dremio path has no fixed arity, so
        ``"PROD"."sales"`` is a well-formed two-level path naming exactly what
        the model named. Elsewhere the same pair would silently be read as
        ``schema.table`` - see
        :class:`~orionbelt.dialect.base.AmbiguousTableReferenceError`.
        """
        parts = [self.quote_identifier(p) for p in (database, schema) if p]
        if parts:
            return f"{'.'.join(parts)}.{self.quote_identifier(code)}"
        return self.quote_identifier(code)

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def quote_string_literal(self, value: str) -> str:
        """A string outside Latin-1 as ``SUBSTR(_UTF8'...', 1)``, any other as standard SQL.

        Dremio types a plain literal as ISO-8859-1 (Latin-1). Measured on 26.0
        with ``'İstanbul'``: as a value of its own - a SELECT item, a CASE
        branch, a COALESCE fallback, a UNION ALL row - the query failed to
        plan. Compared with a column it ran, but the column was cast to UTF-8
        for it, so the filter was not pushed down to the scan.

        ``_UTF8'...'`` (and ``U&'...'``) is the reverse: a value runs, while
        ``=``, ``<>`` and ``LIKE`` against a column fail with "Cannot apply =
        to the two different charsets", and so does any comparison with an
        expression holding one, such as a CASE dimension.

        Through ``SUBSTR``, the whole string has Dremio's own string type:
        measured right in all thirteen of those places, quotes, backslashes,
        control characters, CJK and emoji included. It folds back into a
        constant while planning, so a filter on it is pushed down to the scan
        like any other. A Latin-1 string keeps the plain literal.
        """
        literal = super().quote_string_literal(value)
        return literal if _is_latin1(value) else f"SUBSTR(_UTF8{literal}, 1)"

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        """The catalog's ``date_trunc``, which :meth:`_render_date_trunc` floors."""
        return FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def cast_to_obml_type(
        self, expr: Expr, obml_type: OBMLType, *, source_exact: bool = False
    ) -> Expr:
        """Dremio: a decimal cast fails past its type, rather than returning 0.

        Dremio casts a value past a decimal's integer digits to 0, silently,
        from a decimal, a double, an integer or a string alike: measured,
        12345678901234567.89 as ``DECIMAL(18, 2)`` came back 0.00, and a metric
        of 1.75e21 read 0.00, where PostgreSQL, Snowflake, Databricks,
        ClickHouse and DuckDB raise. So the cast of a measure, a metric or a
        formula is marked to be tested (:meth:`_compile_checked_cast`), at 38
        digits too, which hold no integer digit in ``decimal(38, 38)``. A
        literal that fits once rounded needs no test, nor a cast to
        ``DECIMAL(38, 0)`` of a value that cannot be a float, which no decimal
        can pass.

        Not widened, as MySQL's cast is: past 38 digits Dremio cuts a product's
        or quotient's scale, so ``cast(x, 'decimal(18, 12)') * 1.0`` of 1e-11
        read 0 at 38 digits, and so did a metric doubling a measure read from
        a common table expression. The cast keeps its declared type.
        """
        cast = super().cast_to_obml_type(expr, obml_type, source_exact=source_exact)
        if not isinstance(obml_type, DecimalType) or not isinstance(cast, Cast):
            return cast
        if cast.range_checked:
            return cast
        # The type as Dremio casts to it: ``decimal(40, 2)`` is ``DECIMAL(38, 2)``,
        # 36 integer digits rather than the 38 declared.
        rendered = _DECIMAL_TYPE.match(cast.type_name)
        if rendered is None:
            return cast
        cast_type = DecimalType(precision=int(rendered.group(1)), scale=int(rendered.group(2)))
        if isinstance(cast.expr, Literal) and _fits(cast.expr, cast_type):
            return cast
        whole = cast_type.precision - cast_type.scale == self._MAX_DECIMAL_PRECISION
        if whole and source_exact:
            return cast
        return dataclasses.replace(cast, range_checked=True)

    def _compile_checked_cast(self, inner: Expr, type_name: str) -> str:
        """The cast, failing the query where Dremio reads the value as 0.

        Dremio's executor reads a value past the type as exactly 0, so a cast
        that comes back 0 for a value of at least one unit of the type's last
        place is past the type: a value rounding to 0 is short of half a unit,
        one past the type is past 0.5, and no double rounds across that gap.
        The cast is Dremio's own, so it fits exactly where Dremio holds the
        value, 38 digits included, and the value is compared as a double,
        which holds anything, a double of 1e40 too.

        Dremio's planner casts a constant itself, not as its executor does:
        ``cast(50 * 2, 'decimal(2, 0)')`` folded to 100, which no test reads
        as 0, and the executor returned 0. So the value is also compared with
        the type's bound, rounded to its places at 38 digits, which the
        planner folds exactly. At run time that comparison only ever holds
        past the type: it rounds as the cast does, and past what 38 digits
        hold it reads 0. A type of 38 integer digits has no bound a decimal
        can write, and needs none.

        Past the type the query fails: a string cast to an integer, which
        Dremio raises. The string is the row's own, ``'0'`` within the type:
        Dremio's native projector evaluates both branches of a ``CASE`` for
        every row, so a branch failing on its own failed every query. A NULL
        is past no type, and the cast keeps its type.
        """
        match = _DECIMAL_TYPE.match(self._resolve_type_name(type_name))
        if match is None:
            return self._compile_cast(inner, type_name)
        precision, scale = int(match.group(1)), int(match.group(2))
        cast = Cast(expr=inner, type_name=type_name)
        zeroed = BinaryOp(left=cast, op="=", right=Literal.number(0))
        counted = BinaryOp(
            left=FunctionCall(name="ABS", args=[Cast(expr=inner, type_name="DOUBLE")]),
            op=">=",
            right=Cast(expr=Literal.string(f"{Decimal(1).scaleb(-scale):E}"), type_name="DOUBLE"),
        )
        past: Expr = BinaryOp(left=zeroed, op="AND", right=counted)
        if precision - scale < self._MAX_DECIMAL_PRECISION:
            bound = 10 ** (precision - scale)
            limit: Expr = (
                Literal.number(bound)
                if bound <= _LITERAL_BOUND
                else Cast(expr=Literal.string(str(bound)), type_name="DECIMAL(38, 0)")
            )
            rounded = Cast(expr=inner, type_name=f"DECIMAL(38, {scale})")
            folded = BinaryOp(left=FunctionCall(name="ABS", args=[rounded]), op=">=", right=limit)
            past = BinaryOp(left=past, op="OR", right=folded)
        verdict = CaseExpr(
            when_clauses=[(past, Literal.string(_PAST_DECIMAL.format(type=type_name)))],
            else_clause=Literal.string("0"),
        )
        holds = BinaryOp(left=Cast(expr=verdict, type_name="INT"), op="=", right=Literal.number(0))
        return self.compile_expr(CaseExpr(when_clauses=[(holds, cast)]))

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Dremio has the ``ILIKE(value, pattern, escape)`` function, not the operator.

        The escape argument is the operator's ``ESCAPE`` clause: without it the
        backslash is a literal character here too (measured). The negated call
        binds as ``NOT`` does; see :meth:`like_match_precedence`.
        """
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        esc_sql = self.quote_string_literal("\\")
        call = f"ILIKE({col_sql}, {pat_sql}, {esc_sql})"
        return f"NOT {call}" if negated else call

    def like_match_precedence(self, *, case_insensitive: bool, negated: bool) -> int:
        """``NOT ILIKE(..)`` binds as ``NOT`` does, so it is parenthesized under
        a comparison: ``(NOT ILIKE(..)) IS NULL``, not ``NOT (ILIKE(..) IS NULL)``."""
        if case_insensitive and negated:
            return self._PREC_NOT
        return super().like_match_precedence(case_insensitive=case_insensitive, negated=negated)

    def _render_position(self, args: list[Expr]) -> str:
        """``POSITION``, with an empty needle at 1 as on every other engine.

        Dremio's ``POSITION('' IN 'abc')`` is 0 where the others answer 1. NULL
        stays NULL: a NULL haystack is tested before the empty needle, and a
        NULL needle reaches ``POSITION``, which gives NULL.
        """
        needle = self.compile_expr(args[0])
        haystack = self.compile_expr(args[1])
        return (
            f"(CASE WHEN {haystack} IS NULL THEN NULL"
            f" WHEN CHAR_LENGTH({needle}) = 0 THEN 1"
            f" ELSE POSITION({needle} IN {haystack}) END)"
        )

    def _render_concat(self, args: list[Expr]) -> str:
        """Dremio's ``CONCAT`` ignores NULL arguments, where the catalog says
        NULL propagates.

        The NULL-guard form rather than a ``||`` chain: Dremio documents
        ``CONCAT`` as NULL-ignoring and says nothing about ``||``, and there is
        no Dremio instance in the test matrix to settle it. The guard gives the
        catalog's answer either way.
        """
        return self._render_concat_null_guard(args)

    def _render_today_in_zone(self, zone: str) -> str:
        """Dremio: ``CURRENT_TIMESTAMP`` is UTC's, which the two-argument
        ``CONVERT_TIMEZONE`` reads in *zone*."""
        return f"CAST(CONVERT_TIMEZONE({self._quote_zone(zone)}, CURRENT_TIMESTAMP) AS DATE)"

    def _render_session_timestamp(self) -> str:
        """Dremio: ``CURRENT_TIMESTAMP`` is UTC's wall clock, which is the session's."""
        return "CURRENT_TIMESTAMP"

    def _render_now_in_zone(self, zone: str) -> str:
        """Dremio: UTC's clock read in *zone*, as :meth:`_render_today_in_zone`."""
        return f"CONVERT_TIMEZONE({self._quote_zone(zone)}, CURRENT_TIMESTAMP)"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """Dremio: ``CONVERT_TIMEZONE``, three-argument form when the source
        zone has to be declared, two-argument when the value knows its own.
        """
        rendered = self.compile_expr(value)
        if from_zone is not None:
            return (
                f"CONVERT_TIMEZONE({self._quote_zone(from_zone)}, "
                f"{self._quote_zone(zone)}, {rendered})"
            )
        return f"CONVERT_TIMEZONE({self._quote_zone(zone)}, {rendered})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """Dremio: ``TIMESTAMPDIFF`` counts the offset's seconds."""
        return f"TIMESTAMPADD(SECOND, -TIMESTAMPDIFF(SECOND, {utc}, {clock}), {value})"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """Dremio's ``TIMESTAMP`` holds no zone: the UTC time itself, which the
        result reads as UTC's (:func:`~orionbelt.service.result_schema.
        utc_moment_labels`) and shows in the query's zone."""
        return self.compile_expr(node.expr)

    #: Probed: a fraction of more digits is "Invalid millis for timestamp value".
    _MOMENT_DIGITS = 3

    def _compile_in_list(self, node: InList, _parent_prec: int) -> str:
        """``NOT IN`` of a computed value as a ``CASE`` that leaves NULL as NULL.

        Dremio's planner takes a period (``DATE_TRUNC``, and the fiscal and
        pre-1970 floors around it) for never NULL: ``NOT IN`` a list of dates
        none of which a period starts at it makes ``TRUE``, and a row without a
        time passed it (measured: 10 rows where 9 hold). The ``CASE`` is the same
        three-valued answer, which the planner keeps. Not in ``HAVING``, where
        it still kept the group without a time. A column is left as it is.
        """
        if not node.negated or isinstance(node.expr, ColumnRef):
            return super()._compile_in_list(node, _parent_prec)
        missing = self.compile_expr(IsNull(expr=node.expr))
        compared = super()._compile_in_list(node, 0)
        return f"CASE WHEN {missing} THEN NULL ELSE {compared} END"

    def _render_moment_value(self, moment: Moment) -> str:
        """In UTC, the zone of every Dremio timestamp, which keeps none of its own."""
        return self._render_moment_in(moment, "UTC")

    def _render_moment_in(self, moment: Moment, zone: str) -> str:
        """From its own offset: a string with one is no timestamp."""
        clock = f"CAST({self.quote_string_literal(self._moment_time(moment))} AS TIMESTAMP)"
        source = self._quote_zone(moment.offset)
        return f"CONVERT_TIMEZONE({source}, {self._quote_zone(zone)}, {clock})"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """In UTC, the zone of every Dremio timestamp: the moment the clocks jump
        past a midnight they skip, the first of two they show twice."""
        return self._render_date_moment_in(day_sql, zone, "UTC")

    def _render_date_moment_in(self, day_sql: str, zone: str, stored_in: str) -> str:
        source, target = self._quote_zone(zone), self._quote_zone(stored_in)
        return f"CONVERT_TIMEZONE({source}, {target}, CAST({day_sql} AS TIMESTAMP))"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """Dremio's ``DAYOFWEEK`` numbers Sunday as 1, so the offset is one
        less, applied with the TIMESTAMPADD this dialect already uses for date
        arithmetic.

        Stepping back from the start of the day rather than from the value:
        subtracting days from a timestamp keeps its time, and the start of a
        week is midnight. The day is :func:`_floor_sql`'s: with
        ``DATE_TRUNC('day', ...)``, a time before 1970 was in a week that
        began on a Monday.
        """
        rendered = self.compile_expr(value)
        return f"TIMESTAMPADD(DAY, -(DAYOFWEEK({rendered}) - 1), {_floor_sql('day', rendered)})"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """Dremio: ``TIMESTAMPADD(UNIT, n, x)``, which is already how the
        relative-date filters render here, and which takes QUARTER and WEEK
        that its interval qualifiers reject.
        """
        return (
            f"TIMESTAMPADD({unit.upper()}, {self.compile_expr(count)}, {self.compile_expr(value)})"
        )

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """Dremio: ``TIMESTAMPDIFF(UNIT, start, end)``.

        Whether it counts boundaries or complete units is not something this
        repo can run and check, so both ends are truncated to the unit first,
        which makes the two readings identical.
        """
        return (
            f"TIMESTAMPDIFF({unit.upper()}, "
            f"{self._render_date_trunc(unit, start)}, "
            f"{self._render_date_trunc(unit, end)})"
        )

    def _render_trunc(self, args: list[Expr]) -> str:
        """Dremio spells it ``TRUNCATE`` and documents it as truncating toward
        zero; it has no ``TRUNC``.
        """
        value = self.compile_expr(args[0])
        digits = self.compile_expr(args[1]) if len(args) > 1 else "0"
        return f"TRUNCATE({value}, {digits})"

    def promote_dividend(self, dividend_sql: str) -> str:
        """Every integer division truncates: ``SUM`` of an integer stays
        BIGINT, so a count, a sum or a ratio of them over an integer came
        back 0.

        No arithmetic leaves every type alone: Dremio sizes a decimal result
        by Arrow's rules, which take scale away once precision passes 38, so
        ``DECIMAL(38, 12) * 1.0`` is ``DECIMAL(38, 10)`` and 1e-11 becomes 0.
        ``COALESCE`` with a ``DECIMAL(1, 1)`` NULL only unifies types: an
        integer becomes an exact ``DECIMAL(20, 1)`` at most, a decimal keeps
        its precision and scale, and a double stays a double. The NULL has no
        integer digit, so a ``DECIMAL(38, 38)`` is not made to find room for
        one (a ``DECIMAL(1, 0)`` NULL took 1e-38 to 0); a ``DECIMAL(38, 0)``
        keeps its integer digits, the NULL's one decimal giving way instead.
        """
        return f"COALESCE({dividend_sql}, CAST(NULL AS DECIMAL(1, 1)))"

    def _render_div(self, args: list[Expr]) -> str:
        """Dremio has no integer-division function or operator.

        ``7 / 2`` is an integer division there, and one that truncates, so
        the dividend is promoted first: the quotient is then exact, and
        truncated once, toward zero, by ``SIGN * FLOOR(ABS)``. That is still a
        DECIMAL, which ``TIMESTAMPADD`` refuses as an amount (a week difference
        is a ``div``), so it is cast to the catalog's integer.
        """
        left = self.promote_dividend(self.compile_expr(args[0]))
        right = self.compile_expr(args[1], _parent_prec=self._PREC_MUL + 1)
        quotient = f"({left} / {right})"
        return f"CAST(SIGN({quotient}) * FLOOR(ABS({quotient})) AS BIGINT)"

    def _render_log(self, args: list[Expr]) -> str:
        """Dremio's ``LOG`` accepts a base, but its reference does not state
        which argument carries it, and there is no Dremio in the execution
        matrix to settle it. The base change through ``LOG10`` depends on no
        argument order at all.
        """
        base = self.compile_expr(args[0])
        value = self.compile_expr(args[1])
        return self._render_infix(f"LOG10({value}) / LOG10({base})")

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """Dremio's NULL handling in ``GREATEST`` / ``LEAST`` is unverified
        here, and its ``CONCAT`` already skips NULLs, so the guard applies the
        catalog's rule without depending on which behaviour it has.
        """
        return self._render_null_guard(self._render_named_function(name, args), args)

    def _compile_median(self, args: list[Expr]) -> str:
        """Dremio: MEDIAN over the values as doubles.

        ``MEDIAN`` of a DECIMAL loses small values: the median of
        0.000000001 in a DECIMAL(20, 9) came back as 0.0. As a double it is
        the continuous median every engine answers.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"MEDIAN(CAST({col_sql} AS DOUBLE))"

    #: A product of more than 38 digits keeps at most 6 places, as Spark's
    #: does: 0.000001 squared in DECIMAL(38, 6) came back 0.000000. A narrower
    #: operand keeps them, but a value past its width casts to 0 here,
    #: silently (DECIMAL(18, 6) of 1234567890123456.5 was 0.000000), so a
    #: square keeps 38 digits and 3 places at most.
    _EXACT_SQUARE = ("DECIMAL(38, {scale})", 3)

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """Every statistic from exact moments (:meth:`Dialect._statistic_from_moments`).

        Dremio's ``VARIANCE``, ``STDDEV``, ``COVAR_SAMP`` and ``COVAR_POP``
        subtract sums of squares and products as doubles, so they cancel on
        values far from zero, integers and decimals alike. The variance of
        10^9 + 0..9 is 9.1666...; Dremio answered 0, and 2.5e14 for
        10^15 + 0..9, and for 10^17 + 0..9 a negative variance and a NaN
        deviation. A covariance of 18.5 there came back 142.2.
        """
        return self._statistic_from_moments(aggregate, scales)

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """Dremio: a covariance over too few pairs is NULL.

        Dremio answered NaN for ``COVAR_SAMP`` over one pair, and 0 for
        ``COVAR_POP`` over none. The sample covariance divides by one less
        than the pairs and the population one by the pairs, as the variances
        do, which Dremio already answers NULL for.
        """
        call = super()._compile_statistic(name, args, distinct=distinct)
        fewest = {"COVAR_SAMP": 2, "COVAR_POP": 1}.get(name)
        if fewest is None or distinct:
            return call
        x, y = (self.compile_expr(a) for a in args)
        pairs = f"COUNT(CASE WHEN {x} IS NOT NULL AND {y} IS NOT NULL THEN 1 END)"
        return f"CASE WHEN {pairs} >= {fewest} THEN {call} END"

    _percentile_cont_over_doubles = True

    def _compile_mode(self, args: list[Expr]) -> str:
        """Dremio does not support MODE aggregation."""
        raise UnsupportedAggregationError("dremio", "mode")

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """Refuses a separator that is not ASCII, which Dremio cuts short.

        Dremio writes as many UTF-8 bytes of the separator as it has
        characters. Measured on 26.0 over ``a``, ``b``, ``c``, plain,
        ``_UTF8`` or ``U&`` alike: ``' · '`` joined them as ``a ·b ·c``,
        ``'ÿÿ'`` as ``aÿbÿc``, and ``'é'`` and ``' → '`` left half a
        character, bytes that are not UTF-8. The ``SUBSTR`` form
        :meth:`quote_string_literal` gives other text is refused here: the
        separator must be a constant.
        """
        if separator is not None and not separator.isascii():
            raise UnsupportedSeparatorError(separator)
        return super()._compile_listagg(args, distinct, order_by, separator)

    def current_date_sql(self) -> str:
        return "CURRENT_DATE"

    def random_fraction_sql(self) -> str:
        return "RANDOM()"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        # TIMESTAMPADD (not DATE_ADD + INTERVAL) because Dremio/Calcite interval
        # qualifiers are limited to YEAR/MONTH/DAY/HOUR/MINUTE/SECOND — QUARTER
        # and WEEK are rejected as ``INTERVAL '-1' QUARTER`` but accepted as a
        # TIMESTAMPADD unit. CAST back to DATE to preserve DATE typing (matches
        # the forward spine in render_date_spine_cte_sql).
        return f"CAST(TIMESTAMPADD({unit.upper()}, {count}, {date_sql}) AS DATE)"

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        return f"TIMESTAMPADD({unit.upper()}, {count}, {timestamp_sql})"

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        return _floor_sql(unit, self.compile_expr(value))

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        return _floor_sql(grain, column_sql)

    def render_pop_previous_value_sql(self, prev_sql: str, current_sql: str) -> str:
        # Dremio miscompiles a ``previousValue`` projection that reads *only* the
        # self-joined ``pop_prev`` alias: its executor reads the joined decimal's
        # bytes as the output date column, raising "Value <garbage> for
        # monthOfYear must be in the range [1,12]". Comparisons that also touch
        # ``pop_base`` (ratio/difference/percentChange) plan correctly, so add a
        # value-preserving reference to the base measure (``+ 0 * COALESCE(...)``
        # is always exactly 0 and never NULL-poisons the result).
        return f"{prev_sql} + 0 * COALESCE({current_sql}, 0)"

    def render_spine_period_sql(self, column_sql: str, grain: str) -> str:
        """A date, as the spine's are (:meth:`render_date_spine_cte_sql`).

        Joined with them as the truncation of a timestamp, a period compared
        once for each of two comparisons of one offset failed at run time with
        "Not a valid date value 0.35...", a number read as a date (measured, a
        year by region). A day or longer has no time to lose.
        """
        return f"CAST({self.render_date_trunc_sql(column_sql, grain)} AS DATE)"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        prev = self.date_add_sql("d", offset_grain, offset)
        unit = grain.upper()
        # Digits, as Dremio has neither a series function nor WITH RECURSIVE.
        last = f"TIMESTAMPDIFF({unit}, {min_date}, {max_date})"
        numbers = numbers_by_thousands(last, digits_below)
        return (
            f"SELECT d AS spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM (\n"
            f"  SELECT CAST(TIMESTAMPADD({unit}, n, {min_date}) AS DATE) AS d\n"
            f"  FROM (\n{indent(numbers, '    ')}\n  ) AS nums\n"
            # Whole units: 0 from a year's start to a day in the year before.
            f"  WHERE {min_date} <= {max_date}\n"
            f") AS spine"
        )

    def _render_safe_number_cast(self, trimmed: str) -> str:
        """A plain ``DOUBLE``: this engine has no ``TRY_CAST``.

        Measured on dremio-oss rather than assumed, after the assumption was
        wrong: ``TRY_CAST(x AS DOUBLE)`` does not parse here at all - the
        planner reads ``TRY_CAST(x`` as a call and stops at the ``AS``. Its
        plain ``CAST`` raises on text that is not a number, unlike MySQL's, so
        the test is what turns that into the NULL the entry promises.
        """
        return f"CAST({trimmed} AS DOUBLE)"

    def _render_json_value(self, args: list[Expr]) -> str:
        """``TRY_CONVERT_FROM(x AS ROW(...))`` honours the whole contract.

        Declaring the innermost field as VARCHAR is what does the work: a path
        landing on an object or array will not convert to VARCHAR, and the
        ``TRY_`` form answers NULL rather than failing, which is the catalog's
        object/array rule. A field absent from the document is NULL for the
        same reason. Both measured against a live Dremio OSS container.

        The alternatives do not work. ``CONVERT_FROM(x, 'JSON')`` with field
        access raises "Unable to find the referenced field" for a path that is
        not present, and that is the common case in tag allocation, not an edge
        one; it also returns the struct itself for an object rather than NULL.
        ``TRY_VARIANT_GET`` would be the natural fit and is what Databricks
        uses, but VARIANT is Dremio Cloud only - ``PARSE_JSON`` does not exist
        on Dremio Software, verified as "No match found for function
        signature".

        The ROW type has to be built rather than discovered, which the
        catalog's literal-path rule makes possible.

        Parenthesised because the rendering ends in a field access rather than
        a closing paren, so it is not self-delimiting: the catalog requires
        every entry to drop into a surrounding expression as one operand.
        """
        doc = self.compile_expr(args[0])
        path = _json_path_of(args[1])
        row_type = _dremio_row_type(path, self.quote_identifier)
        access = _dremio_access(path, self.quote_identifier)
        return f"(TRY_CONVERT_FROM({doc} AS {row_type}){access})"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """Dremio's EXTRACT takes no ``ISODOW``; its ``DOW`` is Sunday 1."""
        return self._render_sunday_first_as_iso(f"EXTRACT(DOW FROM {self.compile_expr(value)})")
