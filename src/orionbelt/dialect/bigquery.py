# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""BigQuery dialect implementation."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from orionbelt.ast.nodes import (
    CaseExpr,
    Cast,
    ColumnRef,
    Except,
    Expr,
    FunctionCall,
    IsNull,
    Literal,
    Moment,
    NestedField,
    OrderByItem,
    RawSQL,
    UtcMoment,
)
from orionbelt.dialect.base import (
    AmbiguousTableReferenceError,
    Dialect,
    DialectCapabilities,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

# BigQuery NUMERIC is (38, 9); anything wider needs BIGNUMERIC.
_NUMERIC_MAX_SCALE = 9
# NUMERIC is (38, 9), so 29 integer digits - BigQuery states the rule as
# ``P <= S + 29``.
_NUMERIC_MAX_INTEGER_DIGITS = 29


#: Operators whose answer is NULL when either operand is: ``x = NULL`` is
#: NULL for every ``x``, so it is written as a NULL of the operator's type.
_COMPARISONS = frozenset({"=", "<>", "!=", "<", "<=", ">", ">=", "LIKE", "NOT LIKE"})
#: Arithmetic keeps its other operand's type, so its NULL operand is typed
#: rather than folded: ``INT64`` coerces up to every numeric type.
_ARITHMETIC = frozenset({"+", "-", "*", "/"})


def _is_null(expr: Expr) -> bool:
    return isinstance(expr, Literal) and expr.value is None


#: A NULL with a type, which BigQuery takes where it refuses a bare one.
_NULL_BOOL = Cast(expr=Literal(value=None), type_name="boolean")
_NULL_INT = Cast(expr=Literal(value=None), type_name="int")


def _is_json(value: Expr | None) -> bool:
    """Whether *value* is a ``JSON`` column, a measure's filter around it included."""
    match value:
        case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
            return kind == "json"
        case CaseExpr(when_clauses=whens, else_clause=otherwise):
            return any(_is_json(then) for _, then in whens) or _is_json(otherwise)
    return False


@DialectRegistry.register
class BigQueryDialect(Dialect):
    """BigQuery dialect — backtick identifiers, STRUCT/ARRAY support, SAFE functions."""

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        """BigQuery refuses a literal NULL operand of an operator: ``1 = NULL``
        is an error ("Operands of = cannot be literal NULL"), where every other
        engine answers NULL. A comparison (``LIKE`` included) with one is NULL
        whatever the other side, so it is written as that NULL, typed, and
        reading the other side; arithmetic types its NULL operand and keeps the
        other's type. A typed NULL is accepted anywhere
        a value is. (``||`` and ``%`` are ``CONCAT`` and ``MOD`` here,
        functions, which take a literal NULL.)"""
        if not (_is_null(left) or _is_null(right)):
            return super()._compile_binary_op(left, op, right)
        symbol = op.strip().upper()
        if symbol in _COMPARISONS:
            other = right if _is_null(left) else left
            if _is_null(other):
                return self.compile_expr(_NULL_BOOL)
            # NULL whatever the other side, which is kept all the same: it may
            # hold the query's only aggregate, and without it a metric such as
            # CASE WHEN SUM(x) = NULL ... stopped aggregating.
            return self.compile_expr(CaseExpr(when_clauses=[(IsNull(expr=other), _NULL_BOOL)]))
        if symbol in _ARITHMETIC:
            return super()._compile_binary_op(
                _NULL_INT if _is_null(left) else left, op, _NULL_INT if _is_null(right) else right
            )
        return super()._compile_binary_op(left, op, right)

    def _compile_unary_op(self, op: str, operand: Expr, self_prec: int) -> str:
        """``NOT NULL`` and ``-NULL`` are refused too, and are NULL: typed."""
        if _is_null(operand):
            return self.compile_expr(_NULL_BOOL if op.strip().upper() == "NOT" else _NULL_INT)
        return super()._compile_unary_op(op, operand, self_prec)

    #: BigQuery spells the safe cast ``SAFE_CAST``; the behaviour is TRY_CAST's,
    #: measured on the same cases.
    _TRY_CAST_FN = "SAFE_CAST"

    #: "At most 4096 grouping sets are allowed": a cube of 12 dimensions, probed.
    _MAX_GROUPING_SETS = 4096

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "INT64",
        "integer": "INT64",
        "double": "FLOAT64",
        "date": "DATE",
        # DATETIME, not TIMESTAMP. OBML's cast vocabulary has one timestamp and
        # it is the naive one, and BigQuery's TIMESTAMP is an instant: casting
        # to it read the value as UTC and handed back a zoned result, so a
        # dimension declaring ``resultType: timestamp`` carried a zone the model
        # never declared. DATETIME is this engine's wall clock.
        "timestamp": "DATETIME",
        "time": "TIME",
        "string": "STRING",
        "boolean": "BOOL",
    }

    def raw_field_names(self, refs: Sequence[str]) -> list[str]:
        """``Events__Event`` for ``Events.Event``: BigQuery takes no dot in any
        column's name, a result's alias included ('Invalid field name'). The SQL
        names the column so, and OBSL returns it under that name, as the SQL
        does when run on its own.

        Each name is one no other field has. ``Events.a__b`` and ``Events__a.b``
        would both be ``Events__a__b``, and BigQuery refused the two in one
        union ('Column name Events__a__b is ambiguous'); it tells names apart
        without their case, so ``Events.A`` and ``Events.a`` would be one name
        too. A name met again takes the first suffix, ``_2``, ``_3`` and on, that
        names no other field: ``Events__a__b_2``.
        """
        names = [ref.replace(".", "__") for ref in refs]
        taken = {name.casefold() for name in names}
        seen: set[str] = set()
        distinct: list[str] = []
        for name in names:
            if name.casefold() in seen:
                n = 2
                while f"{name}_{n}".casefold() in taken:
                    n += 1
                name = f"{name}_{n}"
                taken.add(name.casefold())
            seen.add(name.casefold())
            distinct.append(name)
        return distinct

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """Casting the input is enough here; the aggregate itself is exact.

        ``AVG(INT64)`` returns FLOAT64 and drifts, but ``AVG`` over a decimal
        type is exact, measured: 1000000000000000002 and ...004 average to
        1000000000000000003 rather than 1e+18. Empty groups still come back
        NULL and a sum past 64 bits is carried fine, both measured, so nothing
        else is needed.

        **Which** decimal type matters. NUMERIC is (38, 9), so it caps the
        quotient at nine decimal places - averaging 1, 2, 2 gives 1.666666667
        where BIGNUMERIC (76, 38) gives 1.66666666666666666666666666666666666667.
        A result asking for more scale than NUMERIC can carry therefore has to
        aggregate in BIGNUMERIC, or the extra digits the caller asked for would
        be zeros.

        This is the cheapest of the three exact routes and, notably, the one
        that does *not* transfer: casting the input leaves DuckDB and
        ClickHouse floating point.

        It is :meth:`_truncated_bignumeric_average`, as a decimal's is.
        """
        return self._truncated_bignumeric_average(arg, obml_type)

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """``AVG`` of a ``NUMERIC`` is exact but rounded at its nine places.

        :meth:`_truncated_bignumeric_average` instead.
        """
        return self._truncated_bignumeric_average(arg, obml_type)

    #: The places a ``NUMERIC`` keeps, and a ``BIGNUMERIC``.
    _NUMERIC_PLACES = 9
    _BIGNUMERIC_PLACES = 38

    def _truncated_bignumeric_average(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """``TRUNC(AVG(CAST(x AS BIGNUMERIC)), P)``, P past the result's places.

        An average rounded at a few places and again by the measure's cast can
        round twice: ``AVG`` of a ``NUMERIC`` rounds at nine places, so 100000
        ones among 20000001 rows averaged 0.004999999750 to 0.005000000, and
        the cast made it 0.01, where 0.00 is right, for an integer column and
        a decimal one alike.

        A ``BIGNUMERIC`` average rounds at 38 places. A column of ``s`` places
        puts a group's average at least 10^-max(s, k + 1) / N from the nearest
        boundary a k-place result rounds at, so that rounding can move it
        across one only past 2 * 10^(37 - max(s, k + 1)) rows: never for an
        ``INT64`` or ``NUMERIC`` column and a ``NUMERIC`` result, and only for
        a ``BIGNUMERIC`` column of more than 19 places within 10^18 rows. It
        is then truncated at ``P``,
        nine places or one past the result's, which keeps every boundary
        (:meth:`Dialect.exact_decimal_avg`): the measure's cast,
        ``ROUND(CAST(x AS NUMERIC), k)``, converts it without rounding and
        rounds it once. Reversing that cast instead would round a ``FLOAT64``
        and turn an ``INT64`` into one. ``BIGNUMERIC`` also has 38 integer
        digits where ``NUMERIC`` has 29.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        places = min(self._BIGNUMERIC_PLACES, max(self._NUMERIC_PLACES, obml_type.scale + 1))
        average = FunctionCall(
            name="AVG",
            args=[
                Cast(
                    expr=arg,
                    type_name=self.render_obml_type(
                        DecimalType(precision=76, scale=self._BIGNUMERIC_PLACES)
                    ),
                )
            ],
        )
        return FunctionCall(name="TRUNC", args=[average, Literal.number(places)])

    def render_obml_type(self, obml_type: OBMLType) -> str:
        if isinstance(obml_type, DecimalType):
            # BigQuery rejects parameterized types in CAST expressions
            # ("Parameterized types are not allowed in CAST expressions"),
            # so emit a bare NUMERIC / BIGNUMERIC and let BigQuery default
            # the precision/scale. The user-specified scale is honoured
            # separately by ``cast_to_obml_type``, which wraps the CAST in
            # ROUND.
            #
            # NUMERIC is (38, 9) and BIGNUMERIC is (76, 38), so *scale* decides
            # as much as precision does: a request for scale 12 came back as
            # NUMERIC and silently dropped the digits, measured on BigQuery as
            # ``CAST(1.000000000004 AS NUMERIC)`` returning 1 where BIGNUMERIC
            # returns the value. A model declaring the usual two decimal places
            # is unaffected.
            #
            # The integer half matters as much: BigQuery documents NUMERIC as
            # ``P <= S + 29``, so it carries 29 integer digits however the
            # precision is spelled. ``decimal(38, 0)`` trips neither of the
            # checks above - precision is not past 38, scale is not past 9 -
            # and needs 38, which NUMERIC refuses outright: measured, a 38-digit
            # value returns "400 numeric out of range" as NUMERIC and comes back
            # intact as BIGNUMERIC.
            integer_digits = obml_type.precision - obml_type.scale
            if obml_type.scale > _NUMERIC_MAX_SCALE or integer_digits > _NUMERIC_MAX_INTEGER_DIGITS:
                return "BIGNUMERIC"
            return "NUMERIC"
        return self._OBML_SIMPLE_TYPE_MAP.get(obml_type.name, obml_type.name.upper())

    def float_partition_key(self, expr: Expr) -> Expr:
        """BigQuery cannot partition a window by FLOAT64; partition by its text.

        ``CAST(FLOAT64 AS STRING)`` is the shortest round-trip form, so distinct
        values stay distinct partitions and equal values share one.
        """
        return Cast(expr=expr, type_name="STRING")

    def cast_to_obml_type(
        self, expr: Expr, obml_type: OBMLType, *, source_exact: bool = False
    ) -> Expr:
        """BigQuery: wrap the CAST with ROUND for DecimalType to enforce the
        OBML-specified scale, since BigQuery's CAST drops the scale parameter.

        *source_exact* is carried onto the node and otherwise unread here: this
        engine's CAST does not truncate a float, so it has nothing to skip.
        """
        cast_expr = Cast(
            expr=expr, type_name=self.render_obml_type(obml_type), source_exact=source_exact
        )
        if isinstance(obml_type, DecimalType):
            return FunctionCall(name="ROUND", args=[cast_expr, Literal.number(obml_type.scale)])
        return cast_expr

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "STRING",
        "json": "JSON",
        "int": "INT64",
        "float": "FLOAT64",
        "decimal": "BIGNUMERIC",
        "date": "DATE",
        "time": "TIME",
        "time_tz": "TIME",
        # ``timestamp`` and ``timestamp_tz`` are two OBML types, and mapping
        # both to the instant made them synonyms on this engine.
        "timestamp": "DATETIME",
        "timestamp_tz": "TIMESTAMP",
        "boolean": "BOOL",
    }

    backslash_escapes_strings = True

    #: Measured over 5 million rows: every key in 19-24 s, most of it fetching
    #: a million rows, 10,000 keys in 1.9-2.3 s, 100,000 in 11-19 s.
    key_injection_max_keys = 10_000
    #: 5 million groups by key in 140 s, most of it fetching them, joining a
    #: map to 10 or 100 groups in 1.5-3.1 s.
    pushes_key_maps = True
    max_statement_bytes = 1024 * 1024
    nulls_last_ascending = False
    nulls_last_descending = True

    @property
    def name(self) -> str:
        return "bigquery"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=True,
            supports_arrays=True,
            supports_window_filters=True,
            supports_ilike=False,
            supports_semi_structured=True,
            supports_group_by_all=True,
            # BigQuery exposes CORR / COVAR_POP / COVAR_SAMP and the variance /
            # stddev family. Linear regression requires ``ML.LINEAR_REG`` or
            # manual COVAR/VAR composition; we don't emulate transparently.
            # ``measure`` is Databricks Metric View specific.
            unsupported_aggregations=["regr_slope", "regr_intercept", "measure"],
        )

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace("`", "\\`")
        return f"`{escaped}`"

    def key_map(self, key: str, ordinal: str, pairs: Sequence[tuple[int, int]]) -> str:
        """The keys unnested, each with the ordinal at its offset: BigQuery has
        no ``VALUES`` relation. Two arrays of integers rather than one of
        structs: as fast to run over 5 million rows, a sixth shorter, and parsed
        in less than half the time by the statement check (``validate_sql``),
        0.19 s against 0.48 s for 10,000 keys."""
        q = self.quote_identifier
        keys = ", ".join(str(k) for k, _ in pairs)
        ordinals = ", ".join(str(n) for _, n in pairs)
        return (
            f"(SELECT {q(key)}, [{ordinals}][OFFSET({q('o')})] AS {q(ordinal)} "
            f"FROM UNNEST([{keys}]) AS {q(key)} WITH OFFSET AS {q('o')})"
        )

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """BigQuery: three-part ``project.dataset.table``.

        An omitted project is dropped rather than backquoted empty, so
        ``dataset.table`` resolves against the connection's default project.
        A project *with* no dataset is refused: ``project.table`` is read as
        ``dataset.table``, which would silently query a different namespace.
        """
        if database and not schema:
            raise AmbiguousTableReferenceError(self.name, database, code)
        parts = [database, schema, code]
        return ".".join(self.quote_identifier(p) for p in parts if p)

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        # BigQuery DATE_TRUNC takes a date-part *keyword* (MONTH, ISOWEEK), not a
        # string literal: DATE_TRUNC(col, 'month') raises "A valid date part name
        # is required". RawSQL: emit the bare keyword (matches render_date_trunc_sql).
        part = "ISOWEEK" if grain == TimeGrain.WEEK else grain.value.upper()
        return FunctionCall(name="DATE_TRUNC", args=[column, RawSQL(sql=part)])

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def _render_position(self, args: list[Expr]) -> str:
        """BigQuery has no ``POSITION`` in either form; ``STRPOS`` is the
        equivalent and takes the haystack first.
        """
        needle = self.compile_expr(args[0])
        haystack = self.compile_expr(args[1])
        return f"STRPOS({haystack}, {needle})"

    def _render_split_part(self, args: list[Expr]) -> str:
        """BigQuery has no ``SPLIT_PART``; ``SPLIT`` returns an array, indexed
        from 0, so the catalog's 1-based *n* becomes ``SAFE_OFFSET(n - 1)``.

        ``SAFE_OFFSET`` yields NULL rather than raising when *n* runs past the
        last field; ``IFNULL`` turns that into the empty string the catalog
        documents.
        """
        haystack = self.compile_expr(args[0])
        delimiter = self.compile_expr(args[1])
        offset = self._zero_based_offset_sql(args[2])
        return f"IFNULL(SPLIT({haystack}, {delimiter})[SAFE_OFFSET({offset})], '')"

    def _zero_based_offset_sql(self, index: Expr) -> str:
        """Render a 1-based index expression as a 0-based one.

        A literal is decremented in place — ``SAFE_OFFSET(1)`` rather than
        ``SAFE_OFFSET(2 - 1)`` — because a constant offset is what the SQL is
        read as; anything else gets the subtraction.
        """
        if isinstance(index, Literal) and type(index.value) is int:
            return str(index.value - 1)
        return f"{self.compile_expr(index, _parent_prec=self._PREC_ADD + 1)} - 1"

    def _render_log(self, args: list[Expr]) -> str:
        """BigQuery's ``LOG`` takes the value first and the base second, the
        opposite of everyone else's. Probe-verified: ``LOG(10, 100)`` is 0.5
        here and 2 on DuckDB, Postgres, MySQL and Snowflake.
        """
        base = self.compile_expr(args[0])
        value = self.compile_expr(args[1])
        return f"LOG({value}, {base})"

    # ``WEEK`` is Sunday-based here and answers 32 where the catalog documents
    # ISO week 33; ``ISOWEEK`` is the Monday-based numbering.
    _SQL_UNITS: dict[str, str] = {
        "year": "YEAR",
        "quarter": "QUARTER",
        "month": "MONTH",
        "week": "ISOWEEK",
        "day": "DAY",
        "hour": "HOUR",
        "minute": "MINUTE",
        "second": "SECOND",
    }

    def _render_today_in_zone(self, zone: str) -> str:
        """BigQuery counts today in a zone itself: ``CURRENT_DATE(zone)``.

        Without one it is the date in the script's ``@@time_zone``, UTC unless
        a script sets it; probed, the zone argument wins over a set one.
        """
        return f"CURRENT_DATE({self._quote_zone(zone)})"

    def _render_session_timestamp(self) -> str:
        """BigQuery: ``CURRENT_DATETIME()``, a ``DATETIME`` (OBML's ``timestamp``)
        in the script's ``@@time_zone``, UTC unless a script sets it."""
        return "CURRENT_DATETIME()"

    def _render_now_in_zone(self, zone: str) -> str:
        """BigQuery reads the clock in a zone itself, as ``CURRENT_DATE(zone)``."""
        return f"CURRENT_DATETIME({self._quote_zone(zone)})"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """BigQuery has no ``AT TIME ZONE`` outside EXTRACT: ``DATETIME(x, zone)``
        reads a TIMESTAMP as wall clock in that zone, which is the same contract
        and composes with every date function unchanged.

        A naive value is a DATETIME here -- the type OBML's ``timestamp`` maps
        to -- and DATETIME has no two-argument signature that takes one:
        probed, ``DATETIME(DATETIME '2026-08-15 13:45:00', 'Europe/Zagreb')``
        is "No matching signature". ``TIMESTAMP(x, from_zone)`` declares the
        wall clock as an instant first, and the pair round-trips: probed,
        ``DATETIME(TIMESTAMP(DATETIME '2026-08-15 13:45:00', 'UTC'),
        'Europe/Zagreb')`` is 15:45.

        The declaration is the two-argument ``TIMESTAMP``'s own precondition,
        so it also rejects a TIMESTAMP outright ("No matching signature"): a
        column declared naive that is really an instant fails loudly instead of
        answering with a wrong number.
        """
        rendered = self.compile_expr(value)
        if from_zone is not None:
            rendered = f"TIMESTAMP({rendered}, {self._quote_zone(from_zone)})"
        return f"DATETIME({rendered}, {self._quote_zone(zone)})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """BigQuery: ``DATETIME_DIFF`` counts the offset's seconds."""
        return f"DATETIME_SUB({value}, INTERVAL DATETIME_DIFF({clock}, {utc}, SECOND) SECOND)"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """The UTC time itself, which the result reads as UTC's
        (:func:`~orionbelt.service.result_schema.utc_moment_labels`) and shows in
        the query's zone. BigQuery groups a selected value only as it is written:
        ``TIMESTAMP(x)`` over a query grouped by ``x`` is "neither grouped nor
        aggregated"."""
        return self.compile_expr(node.expr)

    def _render_moment_value(self, moment: Moment) -> str:
        return f"CAST({self._moment_text(moment)} AS TIMESTAMP)"

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        return f"DATETIME({value_sql}, {self._quote_zone(zone)})"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """``TIMESTAMP(date, zone)``: the moment the clocks jump past a midnight
        they skip, the first of two they show twice."""
        return f"TIMESTAMP({day_sql}, {self._quote_zone(zone)})"

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """BigQuery takes the value first and the unit as a keyword."""
        return f"DATE_TRUNC({self.compile_expr(value)}, {self._SQL_UNITS[unit]})"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """BigQuery is the one engine whose plain ``WEEK`` is already Sunday."""
        return f"DATE_TRUNC({self.compile_expr(value)}, WEEK)"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """``x + INTERVAL n UNIT``: the interval qualifier is a keyword, and
        unlike DATE_ADD this form does not have to know whether *x* is a DATE,
        a DATETIME or a TIMESTAMP.

        BigQuery still refuses a month-or-larger interval on a TIMESTAMP; that
        surfaces as its own error rather than a wrong answer, and casting the
        column to DATE or DATETIME is the fix. A week is ``WEEK`` here:
        ``ISOWEEK``, the numbering DATE_DIFF and EXTRACT take, is no interval
        part ("Invalid interval datetime field ISOWEEK").
        """
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        part = "WEEK" if unit == "week" else self._SQL_UNITS[unit]
        return self._render_infix(
            f"{self.compile_expr(value, _parent_prec=self._PREC_ADD)} + INTERVAL {n} {part}"
        )

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """BigQuery reverses the operands and takes the unit last.

        Both ends are cast to DATETIME. On a TIMESTAMP, DATE_DIFF follows
        TIMESTAMP_DIFF: it rejects MONTH, QUARTER and YEAR, and counts DAY as
        24-hour spans (23:00 to 01:00 the next morning is 0, not 1). A
        ``timestamp_tz`` column, and its ``timeGrain`` bucket, is a TIMESTAMP
        here. The cast reads the instant in UTC, as DATE_TRUNC does, and leaves
        a DATE or a DATETIME as it was.
        """
        return (
            f"DATE_DIFF({self.compile_expr(Cast(expr=end, type_name='DATETIME'))}, "
            f"{self.compile_expr(Cast(expr=start, type_name='DATETIME'))}, "
            f"{self._SQL_UNITS[unit]})"
        )

    def _compile_median(self, args: list[Expr]) -> str:
        """BigQuery: the mean of the middle one or two values of the sorted group.

        BigQuery's exact ``PERCENTILE_CONT`` is a window function only, and
        ``APPROX_QUANTILES`` is approximate (and the lower middle value: 2 for
        1, 2, 10, 20). The sorted ``ARRAY_AGG`` indexed at both middle offsets
        is an ordinary aggregate expression with the exact continuous median;
        an empty or all-NULL group indexes no array and is NULL.

        The midpoint of the two is exact and cannot overflow, whatever the type,
        so it needs no knowledge of the column (a filtered measure's ``CASE`` or
        a multi-fact leg's column carries none):

        - dividing by ``NUMERIC '2'`` keeps an INT64 difference exact as
          NUMERIC, where ``/ 2`` makes it FLOAT64 and loses digits past 2^53;
          NUMERIC and BIGNUMERIC keep their type, FLOAT64 stays FLOAT64;
        - two of opposite signs are ``(lower + upper) / 2``, whose sum fits,
          where the difference of -6e28 and 6e28 overflows NUMERIC;
        - two of the same sign step half their difference, which fits, from
          the value nearer zero towards the other: ``lower + (upper - lower)
          / 2`` when both are positive, ``upper - (upper - lower) / 2`` when
          both are negative. The half rounds away from zero, as the mean does,
          so the result is the mean rounded once (-2e-9 for -2e-9 and -1e-9,
          where stepping up from ``lower`` gives -1e-9); halving each value
          first would turn a NUMERIC 0.000000001 into twice the median.

        The whole expression is parenthesized: it is a sum, and a derived
        metric's ``* 2`` or ``100 -`` must apply to all of it.
        """
        col = args[0] if args else None
        col_sql = self.compile_expr(col) if col is not None else "NULL"
        values = f"ARRAY_AGG({col_sql} IGNORE NULLS ORDER BY {col_sql})"
        lower = f"{values}[SAFE_OFFSET(DIV(COUNT({col_sql}) - 1, 2))]"
        upper = f"{values}[SAFE_OFFSET(DIV(COUNT({col_sql}), 2))]"
        two = "NUMERIC '2'"
        half = f"({upper} - {lower}) / {two}"
        return (
            f"CASE WHEN {upper} < 0 THEN {upper} - {half} "
            f"WHEN {lower} < 0 THEN ({lower} + {upper}) / {two} "
            f"ELSE {lower} + {half} END"
        )

    #: ``NUMERIC`` rounds a product to 9 places and overflows past 29 integer
    #: digits; ``BIGNUMERIC`` keeps 38 places, and a square of any INT64.
    _EXACT_SQUARE = ("BIGNUMERIC", 19)

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """BigQuery: a correlation of a constant column is NULL, not NaN (0 / 0)."""
        call = super()._compile_statistic(name, args, distinct=distinct)
        if name != "CORR":
            return call
        return f"IF(IS_NAN({call}), NULL, {call})"

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """BigQuery: the first of the values ordered by key and value.

        ``FIRST_VALUE`` / ``LAST_VALUE`` are window functions only. A row
        without a key carries a NULL value, which ``IGNORE NULLS`` drops.
        """
        v = self.compile_expr(value)
        k = self.compile_expr(key)
        direction = "DESC" if last else "ASC"
        return (
            f"ARRAY_AGG(IF({k} IS NULL, NULL, {v}) IGNORE NULLS"
            f" ORDER BY {k} {direction}, {v} {direction} LIMIT 1)[SAFE_OFFSET(0)]"
        )

    def _compile_percentile(self, name: str, args: list[Expr], fraction: Decimal) -> str:
        """BigQuery: the percentile read from the sorted values, as the median is.

        ``PERCENTILE_CONT`` and ``PERCENTILE_DISC`` are window functions only.
        Positions are worked out in integers from the fraction ``p / d``.

        - Discrete: the ``ceil(p * n / d)``-th value, in the column's own type.
        - Continuous: the values at offsets ``floor(h)`` and ``ceil(h)`` of
          ``h = p * (n - 1) / d``, ``lower`` and ``upper``, and ``r``, the
          remainder of ``p * (n - 1)``. At a whole position, or between two
          equal values, it is ``lower`` itself. Otherwise each value is split
          into its whole part towards zero and the fraction left, ``upper``
          borrowing one when the fractions' difference would be negative, and
          the result is stepped up from ``lower`` by the whole parts'
          difference times ``r / d`` (each divided by ``10 ** places``:
          exact) plus the fractions' difference times ``r / d``. That last
          product is the one rounding, of a value that is not negative, so it
          rounds up: the step up from ``lower`` rounds a tie towards
          +infinity, the matching step down from ``upper`` towards -infinity.
          Up when that is above zero, down otherwise, rounds every tie away
          from zero, as a mean
          does (-2e-38 for -1.5e-38 in a BIGNUMERIC). No difference of the two
          values is taken, so none overflows: the values are widened with
          ``* BIGNUMERIC '1'``, which makes INT64 and NUMERIC a BIGNUMERIC and
          leaves FLOAT64 one (a CAST would refuse 1e40). Over INT64 and
          NUMERIC values the result is exact, as a BIGNUMERIC; over FLOAT64 a
          FLOAT64.
        """
        col_sql = self.compile_expr(args[0])
        numerator, denominator = self.percentile_ratio(fraction)
        values = f"ARRAY_AGG({col_sql} IGNORE NULLS ORDER BY {col_sql})"
        count = f"COUNT({col_sql})"
        if name == "PERCENTILE_DISC":
            position = f"DIV({numerator} * {count} + {denominator - 1}, {denominator})"
            return f"{values}[SAFE_OFFSET({position} - 1)]"
        scaled = f"{numerator} * ({count} - 1)"
        lower = f"{values}[SAFE_OFFSET(DIV({scaled}, {denominator}))]"
        upper = f"{values}[SAFE_OFFSET(DIV({scaled} + {denominator - 1}, {denominator}))]"
        remainder = f"MOD({scaled}, {denominator})"
        # Widened without a CAST, which refuses a FLOAT64 1e40: INT64 and
        # NUMERIC become BIGNUMERIC, FLOAT64 stays FLOAT64.
        low = f"({lower} * BIGNUMERIC '1')"
        high = f"({upper} * BIGNUMERIC '1')"
        # Each value as its whole part towards zero and the fraction left, of
        # the value's sign. TRUNC cannot overflow, as FLOOR does just above the
        # least BIGNUMERIC, and keeps a tiny FLOAT64 fraction (1 - 2e-300 is
        # 1.0). Of opposite signs the fractions' difference is not negative; of
        # the same sign it is above -1, and when negative upper borrows one,
        # from a whole part then at least lower's.
        borrow = f"IF({high} - TRUNC({high}) < {low} - TRUNC({low}), 1, 0)"
        parts = f"({high} - TRUNC({high}) + {borrow} - ({low} - TRUNC({low})))"
        whole_high = f"((TRUNC({high}) - {borrow}) / {denominator})"
        whole_low = f"(TRUNC({low}) / {denominator})"
        # Of the same sign the whole parts' difference fits, and is taken first:
        # the step is then no larger than the gap, and a FLOAT64 near 1.8e308
        # cannot round past its range (adding a term near 0.3 of it to one near
        # 0.7 did). Of opposite signs each end's own whole part is taken off it
        # first, which moves towards zero, so no partial sum leaves the range.
        # Whole parts over 10 ** places are exact for INT64, NUMERIC and
        # BIGNUMERIC; the fraction's step is the one rounding, of a value >= 0.
        whole_gap = f"((TRUNC({high}) - {borrow} - TRUNC({low})) / {denominator})"
        complement = f"({denominator} - {remainder})"
        rise = f"{parts} * {remainder} / {denominator}"
        fall = f"{parts} * {complement} / {denominator}"
        up_same = f"{low} + {whole_gap} * {remainder} + {rise}"
        down_same = f"{high} - {whole_gap} * {complement} - {fall}"
        up_apart = f"{low} - {whole_low} * {remainder} + {whole_high} * {remainder} + {rise}"
        down_apart = f"{high} - {whole_high} * {complement} + {whole_low} * {complement} - {fall}"
        return (
            f"CASE WHEN {remainder} = 0 OR {lower} = {upper} THEN {lower} "
            f"WHEN {lower} >= 0 OR {upper} <= 0 THEN "
            f"IF({up_same} > 0, {up_same}, {down_same}) "
            f"WHEN {up_apart} > 0 THEN {up_apart} "
            f"ELSE {down_apart} END"
        )

    def _compile_mode(self, args: list[Expr]) -> str:
        """BigQuery: the first value not NULL of ``APPROX_TOP_COUNT(col, 2)``.

        ``APPROX_TOP_COUNT`` counts NULL as a value: over NULL, NULL, NULL, 6
        its most frequent was NULL, where the mode is 6. Of its two most
        frequent, the first that is not NULL is the most frequent value. It
        is approximate, and settles a tie as it pleases: one of the most
        frequent values, measured not always the smallest.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        top = f"APPROX_TOP_COUNT({col_sql}, 2)"
        return f"COALESCE({top}[SAFE_OFFSET(0)].value, {top}[SAFE_OFFSET(1)].value)"

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """BigQuery: STRING_AGG([DISTINCT] col, sep [ORDER BY ...])."""
        sep = separator if separator is not None else ","
        col_sql = self.compile_expr(args[0]) if args else "''"
        distinct_sql = "DISTINCT " if distinct else ""
        escaped_sep = self.quote_string_literal(sep)[1:-1]
        inner = f"{distinct_sql}{col_sql}, '{escaped_sep}'"
        if order_by:
            ob = ", ".join(self.compile_order_by(o) for o in order_by)
            inner += f" ORDER BY {ob}"
        return f"STRING_AGG({inner})"

    def names_grouped_in_having(self, grouped: Expr) -> bool:
        """Any but a plain column: BigQuery matches no expression in ``HAVING``
        with the one grouped by, even written the same, and refuses the column
        inside it as "neither grouped nor aggregated"."""
        return not isinstance(grouped, ColumnRef)

    def tuple_field(self, value: Expr) -> Expr:
        """``JSON`` has no equality, and no cast to a text. ``TO_JSON_STRING`` of
        NULL is ``'null'``."""
        if not _is_json(value):
            return value
        text = FunctionCall(name="TO_JSON_STRING", args=[value])
        return CaseExpr(when_clauses=[(IsNull(expr=value, negated=True), text)])

    def current_date_sql(self) -> str:
        return "CURRENT_DATE()"

    def random_fraction_sql(self) -> str:
        return "RAND()"

    def table_sample_clause(self, percent: float) -> str | None:
        """``TABLESAMPLE SYSTEM``: block sampling, billed for the blocks read.

        Measured on a 7.3 GB column: 72.8 MB for 1 percent, against the full
        7.3 GB for ``LIMIT 1000``. A table smaller than one block comes back
        whole, and a view refuses the clause.
        """
        digits = f"{percent:f}".rstrip("0").rstrip(".")
        return f"TABLESAMPLE SYSTEM ({digits} PERCENT)"

    def table_sample_refused(self, error: str) -> bool:
        return "TABLESAMPLE SYSTEM can only be applied directly to base tables" in error

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        unit_sql = unit.upper()
        return f"DATE_ADD({date_sql}, INTERVAL {count} {unit_sql})"

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        """``+ INTERVAL``, which takes a ``DATETIME`` and a ``TIMESTAMP`` alike.

        Except for a month and longer, which a ``TIMESTAMP`` refuses: the days
        between the two dates are added instead. Measured on both types, as
        ``DATE_ADD`` refuses a week of a ``TIMESTAMP`` too.
        """
        if unit not in ("month", "quarter", "year"):
            return f"{timestamp_sql} + INTERVAL {count} {unit.upper()}"
        day = f"DATE({timestamp_sql})"
        shifted = self.date_add_sql(day, unit, count)
        return f"{timestamp_sql} + MAKE_INTERVAL(day => DATE_DIFF({shifted}, {day}, DAY))"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        return f"DATE_TRUNC({column_sql}, {grain.upper()})"

    def render_spine_period_sql(self, column_sql: str, grain: str) -> str:
        """Of a date, as a ``TIMESTAMP`` neither compares with one nor takes months,
        and as a date, as adding a fiscal year's months makes a ``DATETIME``."""
        period = self.render_date_trunc_sql(f"CAST({column_sql} AS DATE)", grain)
        return f"CAST({period} AS DATE)"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        unit = grain.upper()
        prev = self.date_add_sql("d", offset_grain, offset)
        # Numbers, in arrays of a thousand: GENERATE_DATE_ARRAY holds 1048575
        # dates. The range is read once, where each further reading of it here
        # costs a stage: a query over a million rows took 2.0 s, and takes 0.7.
        last = f"DATE_DIFF(last_date, first_date, {unit})"
        return (
            f"SELECT d AS spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM (\n"
            f"  SELECT DATE_ADD(first_date, INTERVAL n {unit}) AS d\n"
            f"  FROM (SELECT {min_date} AS first_date, {max_date} AS last_date) AS bounds\n"
            f"  CROSS JOIN UNNEST(GENERATE_ARRAY(0, DIV({last}, 1000))) AS thousand\n"
            f"  CROSS JOIN UNNEST(GENERATE_ARRAY(\n"
            f"    thousand * 1000, LEAST(thousand * 1000 + 999, {last}))) AS n\n"
            # Boundaries between: 0 from a day to an earlier one of its year.
            f"  WHERE first_date <= last_date\n"
            f") AS spine"
        )

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """BigQuery has no ILIKE: compare ``LOWER`` of both sides."""
        return self._compile_lower_like(column, pattern, negated=negated)

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """BigQuery uses ``REGEXP_CONTAINS(col, pattern)``."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        result = f"REGEXP_CONTAINS({col_sql}, {pat_sql})"
        return f"NOT {result}" if negated else result

    def compile_except(self, node: Except) -> str:
        """BigQuery refuses a bare ``EXCEPT``: the standard one is ``EXCEPT DISTINCT``."""
        return (
            self.compile_select(node.left) + "\nEXCEPT DISTINCT\n" + self.compile_select(node.right)
        )

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """BigQuery takes no ISO day-of-week part; its ``DAYOFWEEK`` is Sunday 1."""
        return self._render_sunday_first_as_iso(
            f"EXTRACT(DAYOFWEEK FROM {self.compile_expr(value)})"
        )
