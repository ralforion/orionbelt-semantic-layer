# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Databricks SQL dialect implementation."""

from __future__ import annotations

from decimal import Decimal

from orionbelt.ast.nodes import (
    Cast,
    Expr,
    FunctionCall,
    Literal,
    Moment,
    OrderByItem,
    Unnest,
    UtcMoment,
)
from orionbelt.dialect.base import (
    CrossColumnOrderNotSupportedError,
    Dialect,
    DialectCapabilities,
    _json_path_of,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType


@DialectRegistry.register
class DatabricksDialect(Dialect):
    """Databricks SQL dialect — Spark SQL semantics, backtick identifiers."""

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "BIGINT",
        "integer": "INT",
        "double": "DOUBLE",
        "date": "DATE",
        # TIMESTAMP_NTZ, not TIMESTAMP. OBML's cast vocabulary has one timestamp
        # and it is the naive one; this engine's TIMESTAMP is an instant read in
        # the session zone, so casting to it attached a zone the model never
        # declared.
        "timestamp": "TIMESTAMP_NTZ",
        "time": "STRING",
        "string": "STRING",
        "boolean": "BOOLEAN",
    }

    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "STRING",
        "json": "STRING",
        "int": "INT",
        "float": "FLOAT",
        "decimal": "DECIMAL(38, 10)",
        "date": "DATE",
        "time": "STRING",
        "time_tz": "STRING",
        # Two OBML types, and mapping both to the instant made them synonyms.
        "timestamp": "TIMESTAMP_NTZ",
        "timestamp_tz": "TIMESTAMP",
        "boolean": "BOOLEAN",
    }

    backslash_escapes_strings = True

    #: Measured over 5 million rows: every key in 1.5-2.1 s warm, 1,000 keys
    #: in 0.33-0.82 s, 10,000 in 0.73-1.78 s.
    key_injection_max_keys = 1_000
    #: 5 million groups by key in 21 s, joining a map in 1.3-3.6 s.
    pushes_key_maps = True
    nulls_last_ascending = False
    nulls_last_descending = True

    @property
    def name(self) -> str:
        return "databricks"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=True,
            supports_window_filters=False,
            supports_ilike=False,
            supports_group_by_all=True,
        )

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """Databricks drifts like the others, and was classified without being run.

        #318 left it with the plain ``AVG`` because its warehouse would not
        start, so the classification was an assumption. Measured once the
        workspace was reachable: ``AVG`` over BIGINT returns 1.0E18 where the
        true average is 1000000000000000003, so it belongs with BigQuery,
        ClickHouse and Dremio rather than with the engines that are exact.

        ``SUM / COUNT`` was the route, and below six places it rounded twice:
        the quotient at six, then the cast at the result's, so 100 ones among
        20001 rows averaged 0.01 where 0.00 is right. There it is now the
        integer long division Dremio uses (:meth:`Dialect._divided_integer_average`).

        Both hazards checked: an empty group divides to NULL, and a sum past 64
        bits is exact once the cast is inside the SUM. Worth noting that a raw
        ``SUM`` over BIGINT raises ARITHMETIC_OVERFLOW here rather than wrapping
        silently as it does on Dremio and ClickHouse.
        """
        return self._divided_integer_average(arg, obml_type)

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """The decimal divided by :meth:`Dialect._truncated_average`, rounded once.

        ``AVG`` of a ``DECIMAL(p, s)`` is a ``DECIMAL(p + 4, s + 4)``, rounded
        there, and the measure's cast rounds it again: 10000 values of 0.01
        among 20001 rows averaged 0.005000 and then 0.01, where 0.00 is right.
        """
        return self._divided_decimal_average(arg, obml_type, source_type)

    #: ``floor`` cuts a nonnegative decimal to its places; Spark SQL has no
    #: numeric ``TRUNCATE``.
    _TRUNCATE_TO_PLACES = "floor"

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace("`", "``")
        return f"`{escaped}`"

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])

    def render_unnest(self, node: Unnest) -> str:
        """``LATERAL VIEW explode``, which takes no ``ON`` and names its own
        generated table as well as the column.

        ``OUTER`` goes between ``VIEW`` and the function, not on the join.
        """
        keyword = "LATERAL VIEW OUTER" if node.outer else "LATERAL VIEW"
        alias = self.quote_identifier(node.alias)
        table_alias = self.quote_identifier(f"{node.alias}__t")
        return f"{keyword} explode({self.unnest_path(node)}) {table_alias} AS {alias}"

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def render_string_contains(self, column: Expr, pattern: Expr) -> Expr:
        from orionbelt.ast.nodes import BinaryOp

        return BinaryOp(
            left=FunctionCall(name="lower", args=[column]),
            op="LIKE",
            right=BinaryOp(
                left=BinaryOp(
                    left=Literal.string("%"),
                    op="||",
                    right=FunctionCall(name="lower", args=[pattern]),
                ),
                op="||",
                right=Literal.string("%"),
            ),
        )

    # Databricks spells the prefix/suffix tests without the underscore
    # (``startswith`` / ``endswith``, Databricks Runtime 10.4 LTS and above).
    def _render_json_value(self, args: list[Expr]) -> str:
        """``try_variant_get`` honours the catalog's contract natively.

        Asking for ``'string'`` makes the object/array rule fall out of the
        cast: a path resolving to an object or array cannot be cast to STRING,
        and the ``try_`` form answers NULL rather than raising
        ``INVALID_VARIANT_CAST``. A missing path is NULL for the same reason.
        No CASE guard is needed, unlike every other engine here.

        ``get_json_object`` and the ``:`` operator both return the JSON *text*
        for a non-scalar path, so neither can express the contract.

        Available on **Databricks SQL** unconditionally, which is the surface
        OrionBelt connects to, and on Databricks Runtime 15.3 and above. The
        version floor applies only to the Runtime path; the published "Applies
        to" badge carries no qualifier next to Databricks SQL.

        **That claim was wrong**, and it was documentation-derived: the
        warehouse would not start while the json group was measured, so nobody
        ran it. Measured once it came back, ``try_variant_get(..., 'string')``
        does *not* refuse a non-scalar - it returns the serialized JSON, the
        same as ``get_json_object``:

            $.o  on {"o": {"b": "y"}}  ->  {"b":"y"}   contract says NULL
            $.arr on {"arr": ["z"]}    ->  ["z"]       contract says NULL

        So it needs the same guard the other four engines carry, spelled with
        ``schema_of_variant``, which answers ``STRING`` for a scalar,
        ``OBJECT<...>`` or ``ARRAY<...>`` for a non-scalar, and NULL for an
        absent path. Matching on the prefix keeps the scalar types open, since
        a number or boolean is a legitimate scalar the catalog returns as text.
        """
        doc = self.compile_expr(args[0])
        path = self._quote_text(_json_path_of(args[1]))
        value = f"try_variant_get(parse_json({doc}), {path}, 'string')"
        schema = f"schema_of_variant(try_variant_get(parse_json({doc}), {path}))"
        return (
            f"CASE WHEN {schema} LIKE 'OBJECT%' OR {schema} LIKE 'ARRAY%' "
            f"THEN NULL ELSE {value} END"
        )

    _SCALAR_FUNCTION_NAMES: dict[str, str] = {
        "starts_with": "STARTSWITH",
        "ends_with": "ENDSWITH",
    }

    def _render_today_in_zone(self, zone: str) -> str:
        """Databricks: ``current_timestamp()`` is a ``TIMESTAMP``, an instant,
        read in *zone* as :meth:`_render_in_timezone` reads one."""
        now = self._utc_wall_clock("current_timestamp()")
        return f"CAST(convert_timezone('UTC', {self._quote_zone(zone)}, {now}) AS DATE)"

    @staticmethod
    def _utc_wall_clock(instant_sql: str) -> str:
        """The wall-clock time of a ``TIMESTAMP`` in UTC, from its epoch microseconds."""
        return (
            f"timestampadd(MICROSECOND, unix_micros({instant_sql}), "
            "TIMESTAMP_NTZ'1970-01-01 00:00:00')"
        )

    def _render_session_timestamp(self) -> str:
        """Databricks: ``current_timestamp()`` is an instant; as a
        ``TIMESTAMP_NTZ`` it is the session's wall clock."""
        return "CAST(current_timestamp() AS TIMESTAMP_NTZ)"

    def _render_now_in_zone(self, zone: str) -> str:
        """Databricks: the instant read in *zone*, as :meth:`_render_today_in_zone`."""
        now = self._utc_wall_clock("current_timestamp()")
        return f"convert_timezone('UTC', {self._quote_zone(zone)}, {now})"

    def _render_current_time(self) -> str:
        """Databricks has no time type; OBML's ``time`` is text here: ``HH:mm:ss``."""
        return f"date_format({self._render_current_timestamp()}, 'HH:mm:ss')"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """Databricks: ``convert_timezone``, which answers the wall-clock time
        in *zone* as a ``TIMESTAMP_NTZ``, as every other engine returns it.

        A naive value is declared in *from_zone*. An aware one, a
        ``TIMESTAMP``, is first the wall-clock time of its instant in UTC,
        built from its epoch microseconds: ``convert_timezone`` would read it
        as the session's zone shows it, and two instants of the hour the
        session's clocks go back show as one (probed, a session in New York
        read 05:30 and 06:30 UTC both as 05:30). Neither form depends on the
        session's zone; ``from_utc_timestamp`` answered a ``TIMESTAMP`` whose
        wall clock was its UTC rendering, which a cast reads in the session's
        zone instead.
        """
        rendered = self.compile_expr(value)
        target = self._quote_zone(zone)
        if from_zone is not None:
            return f"convert_timezone({self._quote_zone(from_zone)}, {target}, {rendered})"
        return f"convert_timezone('UTC', {target}, {self._utc_wall_clock(rendered)})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """Databricks: ``timestampdiff`` counts the offset's seconds."""
        return f"timestampadd(SECOND, -timestampdiff(SECOND, {utc}, {clock}), {value})"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """A ``TIMESTAMP`` of the UTC time's microseconds since the epoch, which no
        session's zone reads: :meth:`_render_in_timezone` the other way round."""
        rendered = self.compile_expr(node.expr)
        return (
            "timestamp_micros(timestampdiff(MICROSECOND, "
            f"TIMESTAMP_NTZ'1970-01-01 00:00:00', {rendered}))"
        )

    def _render_moment_value(self, moment: Moment) -> str:
        return f"CAST({self._moment_text(moment)} AS TIMESTAMP)"

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """As :meth:`_render_in_timezone` reads a column that knows its instant."""
        clock = self._utc_wall_clock(value_sql)
        return f"convert_timezone('UTC', {self._quote_zone(zone)}, {clock})"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """From the date's parts in *zone*, whatever zone the session is in: the
        moment the clocks jump past a midnight they skip, the first of two
        they show twice."""
        day = ", ".join(f"{part}({day_sql})" for part in ("year", "month", "day"))
        return f"make_timestamp({day}, 0, 0, 0, {self._quote_zone(zone)})"

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """``DATE_TRUNC`` as a ``TIMESTAMP_NTZ``, the clock time a period starts at.

        Databricks' ``DATE_TRUNC`` returns a ``TIMESTAMP``, an instant, even of a
        ``TIMESTAMP_NTZ``: the clock time 00:00 in Berlin, which
        :meth:`_render_in_timezone` reads a zoned column as, came back as the
        instant 00:00 UTC. Cast back, the period is the clock time without a
        zone, as DuckDB, PostgreSQL, MySQL, BigQuery and Dremio return it, and
        each surface labels it with the query's zone.
        """
        return f"CAST(DATE_TRUNC('{unit}', {self.compile_expr(value)}) AS TIMESTAMP_NTZ)"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """Spark's ``dayofweek`` numbers Sunday as 1, so the offset is one less.
        From the day as a ``TIMESTAMP_NTZ`` (:meth:`_render_date_trunc`)."""
        rendered = self.compile_expr(value)
        return self._render_infix(
            f"{self._render_date_trunc('day', value)} "
            f"- make_interval(0, 0, 0, dayofweek({rendered}) - 1, 0, 0, 0)"
        )

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """Spark's interval literals want a constant, and its ``date_add`` adds
        days only, so the interval is built with ``make_interval``, whose
        arguments are ordinary expressions.
        """
        # At multiplication precedence, because the quarter slot multiplies:
        # a bare ``1 + 1`` there rendered as ``1 + 1 * 3``, which is four
        # months rather than six.
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        slots = {
            "year": f"{n}, 0, 0, 0, 0, 0, 0",
            "quarter": f"0, {n} * 3, 0, 0, 0, 0, 0",
            "month": f"0, {n}, 0, 0, 0, 0, 0",
            "week": f"0, 0, {n}, 0, 0, 0, 0",
            "day": f"0, 0, 0, {n}, 0, 0, 0",
            "hour": f"0, 0, 0, 0, {n}, 0, 0",
            "minute": f"0, 0, 0, 0, 0, {n}, 0",
            "second": f"0, 0, 0, 0, 0, 0, {n}",
        }
        return self._render_infix(
            f"{self.compile_expr(value, _parent_prec=self._PREC_ADD)} "
            f"+ make_interval({slots[unit]})"
        )

    # Units where Databricks counts whole elapsed units rather than boundaries
    # crossed, which is what the catalog pins: all of them, on a timestamp.
    _BOUNDARY_UNITS = frozenset({"month", "quarter", "year", "day", "hour", "minute", "second"})

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """``date_diff(unit, start, end)``, with the calendar units corrected.

        Databricks counts **whole elapsed units** for the calendar grains,
        where the catalog pins **boundaries crossed**. Measured, the two
        disagree wherever the range starts late in a unit::

            date_diff(MONTH,   2026-01-31, 2026-03-01)  ->  1, catalog says 2
            date_diff(YEAR,    2026-12-31, 2027-01-01)  ->  0, catalog says 1
            date_diff(QUARTER, 2026-03-31, 2026-04-01)  ->  0, catalog says 1
            date_diff(DAY,     2026-01-31 23:00, 2026-02-01 01:00)  ->  0, catalog says 1

        Truncating both ends to the unit first makes the two definitions
        coincide, which is the same correction Postgres applies for the same
        reason. Day and smaller grains agree on dates, not on timestamps, so
        they are truncated too. The week grain is not here: the catalog
        routes it through ``_render_week_diff``.
        """
        left, right = start, end
        if unit.lower() in self._BOUNDARY_UNITS:
            return (
                f"date_diff({unit.upper()}, {self._render_date_trunc(unit, left)}, "
                f"{self._render_date_trunc(unit, right)})"
            )
        return f"date_diff({unit.upper()}, {self.compile_expr(left)}, {self.compile_expr(right)})"

    def _render_trunc(self, args: list[Expr]) -> str:
        """Databricks has no numeric truncation: its ``trunc`` truncates a
        *date* to a format, so ``trunc(1.9)`` is a type error rather than 1.

        ``floor`` takes an optional target scale here, so the rewrite is the
        floor of the magnitude with the sign restored, which goes toward zero
        the way the catalog documents.
        """
        return self._render_trunc_by_floor(args)

    def _render_div(self, args: list[Expr]) -> str:
        """Databricks: the ``div`` operator, "the integral part of the
        division", per the SQL function reference.
        """
        return self._render_div_operator(args, "div")

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """Spark's ``greatest`` / ``least`` skip NULL arguments ("skipping null
        values"); the catalog propagates NULL.
        """
        return self._render_null_guard(self._render_named_function(name, args), args)

    def _compile_mode(self, args: list[Expr]) -> str:
        """Databricks: ``MODE(col, true)``, the smallest of the most frequent values.

        Its ``deterministic`` argument asks for that; measured, ``MODE(col)``
        answered it too, but promises any of them.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"MODE({col_sql}, true)"

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """Databricks: ARRAY_JOIN(COLLECT_LIST/COLLECT_SET(col), sep).

        Databricks does not support ORDER BY inside COLLECT_LIST/COLLECT_SET.
        Only self-ordering (sorting the aggregated column) is supported via SORT_ARRAY.
        Cross-column ordering raises an error.
        """
        sep = separator if separator is not None else ","
        col_sql = self.compile_expr(args[0]) if args else "''"
        escaped_sep = self.quote_string_literal(sep)[1:-1]
        collect_fn = "COLLECT_SET" if distinct else "COLLECT_LIST"
        inner = f"{collect_fn}({col_sql})"
        if order_by:
            ob_expr = order_by[0]
            ob_sql = self.compile_expr(ob_expr.expr)
            if ob_sql != col_sql:
                raise CrossColumnOrderNotSupportedError("databricks", col_sql, ob_sql)
            inner = f"SORT_ARRAY({inner}, false)" if ob_expr.desc else f"SORT_ARRAY({inner})"
        return f"ARRAY_JOIN({inner}, '{escaped_sep}')"

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """Databricks: ``max_by`` / ``min_by`` by the (key, value) struct, which
        breaks a tie on the key by the value. ``first`` / ``last`` take the
        first row met. A row without both is skipped."""
        v = self.compile_expr(value)
        k = self.compile_expr(key)
        function = "max_by" if last else "min_by"
        pair = f"CASE WHEN {k} IS NOT NULL AND {v} IS NOT NULL THEN struct({k}, {v}) END"
        return f"{function}({v}, {pair})"

    #: A product of more than 38 digits keeps at most 6 places
    #: (``spark.sql.decimalOperations.allowPrecisionLoss``): 0.000001 squared
    #: in DECIMAL(38, 6) came back 0.000000. A square keeps 38 digits and 3
    #: places at most, as on Dremio.
    _EXACT_SQUARE = ("DECIMAL(38, {scale})", 3)

    def _compile_statistic(self, name: str, args: list[Expr], *, distinct: bool) -> str:
        """Databricks: ``CORR`` as the covariance over the standard deviations.

        Beside a ``COVAR_*`` or ``REGR_*`` of the same query, ``CORR`` over a
        constant column raises DIVIDE_BY_ZERO and fails the whole query, where
        alone it answers NULL. Its definition answers NULL there through
        ``try_divide``, and its deviations read the rows ``CORR`` reads, those
        with both values.
        """
        if name != "CORR" or distinct:
            return super()._compile_statistic(name, args, distinct=distinct)
        x, y = (self.compile_expr(a) for a in args)
        paired_x = f"CASE WHEN {y} IS NOT NULL THEN {x} END"
        paired_y = f"CASE WHEN {x} IS NOT NULL THEN {y} END"
        return f"try_divide(COVAR_POP({x}, {y}), STDDEV_POP({paired_x}) * STDDEV_POP({paired_y}))"

    def _compile_percentile(self, name: str, args: list[Expr], fraction: Decimal) -> str:
        """The continuous percentile as the ordered-set aggregate; the discrete
        one read from the sorted values.

        ``PERCENTILE_DISC`` returns a DOUBLE whatever it orders: the value of
        a BIGINT 9007199254740993 comes back as 9007199254740992. The
        ``ceil(p * n / d)``-th of the sorted values (``collect_list`` skips
        NULLs) is that value in its own type; ``get`` is NULL past the end,
        as over no values, where ``element_at`` refuses position 0.
        """
        if name == "PERCENTILE_CONT":
            return super()._compile_percentile(name, args, fraction)
        col_sql = self.compile_expr(args[0])
        numerator, denominator = self.percentile_ratio(fraction)
        ceiling = f"({numerator} * count({col_sql}) + {denominator - 1}) DIV {denominator}"
        position = f"CAST({ceiling} AS INT)"
        return f"get(array_sort(collect_list({col_sql})), {position} - 1)"

    def current_date_sql(self) -> str:
        return "current_date()"

    def random_fraction_sql(self) -> str:
        return "rand()"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        if unit == "day":
            return f"date_add({date_sql}, {count})"
        if unit == "week":
            return f"date_add({date_sql}, {count * 7})"
        if unit == "month":
            return f"add_months({date_sql}, {count})"
        if unit == "quarter":
            return f"add_months({date_sql}, {count * 3})"
        if unit == "year":
            return f"add_months({date_sql}, {count * 12})"
        raise ValueError(f"Unsupported unit '{unit}' for Databricks")

    def timestamp_add_sql(self, timestamp_sql: str, unit: str, count: int) -> str:
        """``dateadd``: ``date_add`` and ``add_months`` answer a ``DATE``."""
        return f"dateadd({unit.upper()}, {count}, {timestamp_sql})"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        return f"date_trunc('{grain}', {column_sql})"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        prev = self.date_add_sql("d", offset_grain, offset)
        # Spark's SEQUENCE step interval has no QUARTER unit; use 3 MONTH.
        step = "INTERVAL 3 MONTH" if grain == "quarter" else f"INTERVAL 1 {grain.upper()}"
        return (
            f"SELECT d AS spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            # SEQUENCE of a range that ends before it starts is an error.
            f"FROM (SELECT EXPLODE(CASE WHEN {min_date} <= {max_date} "
            f"THEN SEQUENCE({min_date}, {max_date}, {step}) END) AS d)"
        )

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Databricks uses ``RLIKE`` / ``NOT RLIKE``."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op = "NOT RLIKE" if negated else "RLIKE"
        return f"({col_sql} {op} {pat_sql})"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """Databricks has no ``ISODOW``; ``DAYOFWEEK_ISO`` is Monday 1 to Sunday 7."""
        return f"EXTRACT(DAYOFWEEK_ISO FROM {self.compile_expr(value)})"
