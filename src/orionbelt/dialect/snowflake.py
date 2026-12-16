# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Snowflake dialect implementation."""

from __future__ import annotations

from textwrap import indent

from orionbelt.ast.nodes import (
    Cast,
    Expr,
    FunctionCall,
    Literal,
    Moment,
    PeriodOffset,
    RawSQL,
    UnionAll,
    Unnest,
    UtcMoment,
)
from orionbelt.dialect.base import (
    Dialect,
    DialectCapabilities,
    _json_path_of,
    _snowflake_path,
)
from orionbelt.dialect.number_rows import numbers_by_thousands
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType


@DialectRegistry.register
class SnowflakeDialect(Dialect):
    """Snowflake dialect — QUALIFY, case-sensitive identifiers, semi-structured types."""

    #: Not measured here: the length a ``substring`` start before the text
    #: leaves is kept at 0 or more, which is right on every engine.
    _SUBSTRING_REFUSES_NEGATIVE_LENGTH = True

    #: "Number of grouping sets (256) exceeds maximum number of grouping sets
    #: allowed (128)": a cube of 7 dimensions, probed.
    _MAX_GROUPING_SETS = 128

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "NUMBER(38, 0)",
        "integer": "NUMBER(38, 0)",
        "double": "FLOAT",
        "date": "DATE",
        # The naive type, matching every other dialect and this driver's own
        # note to "use TIMESTAMP_NTZ for timezone-naive datetimes in generated
        # SQL". TIMESTAMP_TZ attached the session zone to a value the model
        # declared without one.
        "timestamp": "TIMESTAMP_NTZ",
        "time": "TIME",
        "string": "VARCHAR",
        "boolean": "BOOLEAN",
    }

    #: A product keeps at most 12 places when its operands have more together
    #: (``min(s1 + s2, max(s1, s2, 12))``), so values of 6 places square
    #: exactly, measured, and of 7 would not.
    _EXACT_SQUARE = ("NUMBER(38, {scale})", 6)

    #: Measured: a ``SUM`` of ``NUMBER(38, 0)`` past 128 bits raises "Value
    #: overflow in a SUM aggregate", inside a ``CASE`` branch not taken too.
    #: Snowflake's own ``VARIANCE`` of three BIGINTs of 9e18 raised it.
    _MOMENTS_ROW_DIGITS = 13

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """A covariance, ``CORR`` or regression from exact moments
        (:meth:`Dialect._statistic_from_moments`).

        Snowflake subtracts sums of products as doubles, over integers and
        decimals alike: over 10^9 + 0..9 against a second column, a covariance
        of 18.5 came back 0, and the correlation and regression NULL, their
        variance 0 too; over 10^15 + 0..9, -1.25e14. Its own variance and
        standard deviation of a ``NUMBER`` are exact, to six places for
        integers, and are kept.
        """
        if len(aggregate.args) != 2:
            return None
        return self._statistic_from_moments(aggregate, scales)

    _percentile_cont_over_doubles = True

    def _compile_ordered_value(self, last: bool, value: Expr, key: Expr) -> str:
        """Snowflake: ``MAX_BY`` / ``MIN_BY`` by the (key, value) array, which
        breaks a tie on the key by the value. Arrays order as their elements do
        (probed against the plain key over numbers, dates, timestamps with and
        without a zone, strings and booleans). A row without both is skipped."""
        v = self.compile_expr(value)
        k = self.compile_expr(key)
        function = "MAX_BY" if last else "MIN_BY"
        pair = f"IFF({k} IS NULL OR {v} IS NULL, NULL, ARRAY_CONSTRUCT({k}, {v}))"
        return f"{function}({v}, {pair})"

    def render_obml_type(self, obml_type: OBMLType) -> str:
        if isinstance(obml_type, DecimalType):
            p = min(obml_type.precision, self._MAX_DECIMAL_PRECISION)
            s = min(obml_type.scale, p)
            return f"NUMBER({p}, {s})"
        return self._OBML_SIMPLE_TYPE_MAP.get(obml_type.name, obml_type.name.upper())

    avg_over_integers_is_exact = True

    avg_rounds_exact_input = True

    #: Measured over 5 million rows: every key in 0.45-0.62 s warm; 1,000
    #: keys in 0.28-0.40 s the first time a list was sent and 0.11-0.17 s when
    #: it was sent again under another comment, 10,000 in 1.33-1.42 s and
    #: 0.34-0.58 s. A list a filter has just produced is sent once.
    key_injection_max_keys = 1_000
    #: 5 million groups by key in 3.6 s, joining a map in 0.86-1.48 s.
    pushes_key_maps = True

    def exact_integer_avg(self, arg: Expr, obml_type: OBMLType) -> Expr | None:
        """The integer summed as a decimal, divided by :meth:`Dialect._truncated_average`.

        ``AVG`` of an integer is exact but rounded, a ``NUMBER(38, 6)``, and
        the measure's cast rounds it again: 100 ones among 20001 rows averaged
        0.005000 and then 0.01, where 0.00 is right. Its integer part has the
        native quotient's 32 digits; past 17 places, or where the route has
        less room than that, the native ``AVG`` is kept.
        """
        if not isinstance(obml_type, DecimalType):
            return None
        return self._truncated_average(
            self._sum_over_widened_argument(arg),
            arg,
            obml_type,
            min(obml_type.precision - obml_type.scale, self._QUOTIENT_INTEGER_DIGITS),
        )

    def exact_decimal_avg(
        self, arg: Expr, obml_type: OBMLType, source_type: DecimalType | None = None
    ) -> Expr | None:
        """The decimal divided by :meth:`Dialect._truncated_average`, rounded once.

        ``AVG`` of a ``NUMBER(18, 2)`` is a ``NUMBER(36, 8)``, rounded there,
        and the measure's cast rounds it again: 10^6 values of 0.01 among
        2000001 rows averaged 0.01, where 0.00 is right.
        """
        return self._divided_decimal_average(arg, obml_type, source_type)

    backslash_escapes_strings = True

    like_needs_escape_clause = True

    @property
    def name(self) -> str:
        return "snowflake"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=True,
            supports_arrays=True,
            supports_window_filters=True,
            supports_ilike=True,
            supports_time_travel=True,
            supports_semi_structured=True,
            supports_union_all_by_name=True,
            supports_group_by_all=True,
            # ``aggregation: measure`` requires Databricks Metric Views.
            # Snowflake Semantic Views use the ``SEMANTIC_VIEW(view DIMENSIONS
            # ... METRICS ...)`` table function instead; bare ``MEASURE()`` is
            # only valid inside that table function's projection. Publishing
            # OBML as a Snowflake Semantic View is a separate feature.
            unsupported_aggregations=["measure"],
        )

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """``REGEXP_INSTR(x, p) > 0``: the pattern found anywhere in the value,
        as on every other engine. Snowflake's ``REGEXP_LIKE`` anchors the
        pattern at both ends, so ``regex 'mith'`` found nothing here where it
        finds ``Smith`` elsewhere. ``REGEXP_INSTR`` searches, case-sensitively
        by default, and is 0 where nothing matches; ``^`` and ``$`` still
        anchor."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op = "=" if negated else ">"
        return f"(REGEXP_INSTR({col_sql}, {pat_sql}) {op} 0)"

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return FunctionCall(name="DATE_TRUNC", args=[Literal.string(grain.value), column])

    def nested_field(self, alias: str, field: str, sql_type: str | None = None) -> Expr:
        """``L.value:"Key"::string`` - a VARIANT path, not a column.

        ``FLATTEN`` yields a row per element whose ``value`` column holds the
        element itself, so the ordinary ``L."Key"`` every other engine accepts
        does not compile here at all: measured, "SQL compilation error".

        The field name is quoted inside the path so one containing a space is
        addressable, and the cast is not optional: without it a string field
        comes back as ``"team"`` with its JSON quotes still on.
        """
        escaped = field.replace('"', '""')
        # RawSQL: Snowflake's `:` VARIANT path has no typed AST node, and the
        # cast has to bind to the path rather than to a column reference.
        return RawSQL(
            sql=f'{self.quote_identifier(alias)}.value:"{escaped}"::{sql_type or "string"}'
        )

    def unnest_path(self, node: Unnest) -> str:
        """Only the first segment is a column; the rest are VARIANT steps.

        ``"C"."x_Project"."Ancestors"`` does not compile - the object's members
        are reached with ``:`` rather than ``.``, the same operator
        :meth:`nested_field` uses for a field of an element.
        """
        parts = node.column.split(".")
        path = f"{self.quote_identifier(node.parent_alias)}.{self.quote_identifier(parts[0])}"
        for segment in parts[1:]:
            escaped = segment.replace('"', '""')
            path = f'{path}:"{escaped}"'
        return path

    def render_unnest(self, node: Unnest) -> str:
        """``LATERAL FLATTEN``, whose outer form is an argument rather than a
        join type.

        The element arrives as ``<alias>.value``, a VARIANT, so a column on a
        Snowflake nested object is read with ``:field`` rather than ``.field``.
        """
        outer = ", outer => TRUE" if node.outer else ""
        return (
            f", LATERAL FLATTEN(input => {self.unnest_path(node)}{outer}) "
            f"{self.quote_identifier(node.alias)}"
        )

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def current_date_sql(self) -> str:
        return "CURRENT_DATE()"

    def random_fraction_sql(self) -> str:
        return "UNIFORM(0::FLOAT, 1::FLOAT, RANDOM())"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        unit_sql = unit.lower()
        return f"DATEADD('{unit_sql}', {count}, {date_sql})"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        return f"DATE_TRUNC('{grain}', {column_sql})"

    def render_spine_period_sql(self, column_sql: str, grain: str) -> str:
        """Of a date: a ``TIMESTAMP_TZ`` compares with one as an instant, midnight
        in its own offset with midnight in the session's, which differ across a
        clock change. The cast reads its own date, as ``DATE_TRUNC`` does."""
        return self.render_date_trunc_sql(f"CAST({column_sql} AS DATE)", grain)

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        spine = f"DATEADD('{grain}', n, {min_date})::date"
        prev = f"DATEADD('{offset_grain}', {offset}, {spine})::date"
        # GENERATOR's row count is a constant, where the spine's depends on the
        # rows. SEQ4 may have gaps, so its rows are numbered.
        last = f"DATEDIFF('{grain}', {min_date}, {max_date})"
        numbers = numbers_by_thousands(
            last,
            lambda power: (
                "SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS n\n"
                f"FROM TABLE(GENERATOR(ROWCOUNT => {10**power}))"
            ),
        )
        return (
            f"SELECT {spine} AS spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM (\n{indent(numbers, '  ')}\n) AS nums\n"
            # Boundaries between: 0 from a day to an earlier one of its year.
            f"WHERE {min_date} <= {max_date}"
        )

    # Snowflake spells the prefix/suffix tests without the underscore;
    # ``STARTS_WITH`` / ``ENDS_WITH`` are not recognised (probe-verified).
    def _render_json_value(self, args: list[Expr]) -> str:
        """``JSON_EXTRACT_PATH_TEXT`` takes the path without the leading ``$``
        and accepts a VARCHAR document directly, so no ``PARSE_JSON`` wrapper is
        needed for the extraction itself.

        Array subscripts keep bracket notation: Snowflake rejects ``arr.0``
        with "Invalid extraction path", so a dotted join is a hard error rather
        than a wrong value.

        ``TYPEOF(GET_PATH(...))`` supplies the catalog's object/array rule,
        which the bare call does not: it returns the serialized JSON for a
        non-scalar path.
        """
        doc = self.compile_expr(args[0])
        path = self._quote_text(_snowflake_path(_json_path_of(args[1])))
        return (
            f"CASE WHEN TYPEOF(GET_PATH(PARSE_JSON({doc}), {path})) IN ('OBJECT', 'ARRAY') "
            f"THEN NULL ELSE JSON_EXTRACT_PATH_TEXT({doc}, {path}) END"
        )

    _SCALAR_FUNCTION_NAMES: dict[str, str] = {
        "starts_with": "STARTSWITH",
        "ends_with": "ENDSWITH",
    }

    def _render_today_in_zone(self, zone: str) -> str:
        """Snowflake: ``CURRENT_TIMESTAMP()`` is a ``TIMESTAMP_LTZ``, an instant,
        which the two-argument ``CONVERT_TIMEZONE`` reads in *zone*."""
        return f"CAST(CONVERT_TIMEZONE({self._quote_zone(zone)}, CURRENT_TIMESTAMP()) AS DATE)"

    def _render_session_timestamp(self) -> str:
        """Snowflake: ``CURRENT_TIMESTAMP()`` is a ``TIMESTAMP_LTZ``; as a
        ``TIMESTAMP_NTZ`` it is the session's wall clock."""
        return "CAST(CURRENT_TIMESTAMP() AS TIMESTAMP_NTZ)"

    def _render_now_in_zone(self, zone: str) -> str:
        """Snowflake: the instant read in *zone*, as :meth:`_render_today_in_zone`,
        kept a ``TIMESTAMP_NTZ``: compared with a ``TIMESTAMP_TZ`` a naive value
        would be read in the session's zone."""
        return (
            f"CAST(CONVERT_TIMEZONE({self._quote_zone(zone)}, CURRENT_TIMESTAMP()) "
            "AS TIMESTAMP_NTZ)"
        )

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """Snowflake: ``CONVERT_TIMEZONE``, whose two-argument form reads an
        aware value in *zone* and whose three-argument form declares a naive
        one to be in *from_zone* first.
        """
        rendered = self.compile_expr(value)
        if from_zone is not None:
            return (
                f"CONVERT_TIMEZONE({self._quote_zone(from_zone)}, "
                f"{self._quote_zone(zone)}, {rendered})"
            )
        return f"CONVERT_TIMEZONE({self._quote_zone(zone)}, {rendered})"

    #: A ``TIMESTAMP_TZ``'s, and it compares as a moment.
    offset_is_the_values_own = True

    def render_wall_clock(self, value: Expr, zone: str | None) -> str:
        """As a ``TIMESTAMP_NTZ``, which keeps the date and time the value shows.

        A filter's value with an offset is a moment first, shown in the session's
        zone: cast as it stands, it would lose the offset and keep the time.
        """
        rendered = self.compile_expr(value)
        if isinstance(value, Literal):
            rendered = f"CAST({rendered} AS TIMESTAMP_LTZ)"
        return f"CAST({rendered} AS TIMESTAMP_NTZ)"

    _MOMENT_DIGITS = 9

    def _render_moment_value(self, moment: Moment) -> str:
        return f"CAST({self._moment_text(moment)} AS TIMESTAMP_TZ)"

    def _render_clock_in(self, value_sql: str, zone: str) -> str:
        """Without the offset, which the clock time it is compared with has not."""
        return f"CAST(CONVERT_TIMEZONE({self._quote_zone(zone)}, {value_sql}) AS TIMESTAMP_NTZ)"

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """From the date's parts, as :meth:`render_period_offset` builds a
        period's start: the moment the clocks jump past a midnight they skip,
        the first of two they show twice."""
        day = ", ".join(f"{part}({day_sql})" for part in ("YEAR", "MONTH", "DAY"))
        return f"TIMESTAMP_TZ_FROM_PARTS({day}, 0, 0, 0, 0, {self._quote_zone(zone)})"

    def render_period_offset(self, node: PeriodOffset) -> str:
        """The clock time a period starts at, midnight or the hour's, or the time
        itself, as the zone's clock has it.

        Its offset is that time's, so every row of a period has the same. Where
        the clocks skip it, it is the moment they go forward; where they go back
        over it, the first of the two.
        """
        rendered = self.compile_expr(node.expr)
        if node.zone is None:
            return f"CAST({rendered} AS TIMESTAMP_TZ)"
        day = [f"{part}({rendered})" for part in ("YEAR", "MONTH", "DAY")]
        time = ["0", "0", "0"]
        if node.time_of_day:
            time = [f"{part}({rendered})" for part in ("HOUR", "MINUTE", "SECOND")]
        fraction = f"DATE_PART(NANOSECOND, {rendered})" if node.fraction else "0"
        parts = ", ".join([*day, *time, fraction, self._quote_zone(node.zone)])
        return f"TIMESTAMP_TZ_FROM_PARTS({parts})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """Snowflake: ``DATEDIFF`` counts the offset's seconds."""
        return f"DATEADD(SECOND, -DATEDIFF(SECOND, {utc}, {clock}), {value})"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """A ``TIMESTAMP_TZ`` built from the UTC time's parts in UTC, which has one
        moment for each, then read in the zone, which keeps each one's offset."""
        rendered = self.compile_expr(node.expr)
        parts = [f"{part}({rendered})" for part in ("YEAR", "MONTH", "DAY", "HOUR", "MINUTE")]
        parts += [f"SECOND({rendered})", f"DATE_PART(NANOSECOND, {rendered})", "'UTC'"]
        moment = f"TIMESTAMP_TZ_FROM_PARTS({', '.join(parts)})"
        return f"CONVERT_TIMEZONE({self._quote_zone(node.zone)}, {moment})"

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """Snowflake's ``DATE_TRUNC('week', …)`` follows the WEEK_START session
        parameter, so a session set to Sunday would silently override a model
        that says Monday. Every other unit is unaffected and uses the native
        call.
        """
        if unit == "week":
            return self._render_week_floor_by_offset("DAYOFWEEKISO({0}) - 1", value)
        return super()._render_date_trunc(unit, value)

    def _render_week_start_sunday(self, value: Expr) -> str:
        """Sunday, likewise without consulting the session.

        ``DAYOFWEEKISO`` numbers Monday 1 through Sunday 7, which ``% 7`` turns
        into the days since Sunday; ``DAYOFWEEK`` would have followed
        WEEK_START.
        """
        return self._render_week_floor_by_offset("MOD(DAYOFWEEKISO({0}), 7)", value)

    def _render_week_floor_by_offset(self, offset_template: str, value: Expr) -> str:
        """Step back *offset* days from the start of *value*'s day.

        From the day rather than from the value itself: subtracting days from a
        timestamp keeps its time, and the start of a week is midnight.
        """
        rendered = self.compile_expr(value)
        offset = offset_template.format(rendered)
        return f"DATEADD('day', -({offset}), DATE_TRUNC('day', {rendered}))"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """Snowflake: ``DATEADD('unit', n, x)``, quoted unit, value last."""
        return f"DATEADD('{unit}', {self.compile_expr(count)}, {self.compile_expr(value)})"

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """Snowflake spells it ``DATEDIFF`` and counts boundaries, as the
        catalog documents.
        """
        return f"DATEDIFF('{unit}', {self.compile_expr(start)}, {self.compile_expr(end)})"

    def _render_div(self, args: list[Expr]) -> str:
        """Snowflake rejects ``DIV`` in every form ("Unsupported feature
        'DIV'"), but its ``/`` is float division even on integers, so
        truncating the quotient gives the catalog's answer.
        """
        return self._render_div_by_truncation(args)

    def _compile_multi_field_count(self, args: list[Expr], distinct: bool) -> str:
        """Snowflake supports native multi-arg COUNT(col1, col2)."""
        args_sql = ", ".join(self.compile_expr(a) for a in args)
        if distinct:
            return f"COUNT(DISTINCT {args_sql})"
        return f"COUNT({args_sql})"

    def compile_union_all(self, node: UnionAll) -> str:
        """Snowflake uses UNION ALL BY NAME to match columns by name."""
        return "\nUNION ALL BY NAME\n".join(self.compile_select(q) for q in node.queries)

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """Snowflake has no ``ISODOW``; ``DAYOFWEEKISO`` is Monday 1 to Sunday 7."""
        return f"EXTRACT(DAYOFWEEKISO FROM {self.compile_expr(value)})"
