# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PostgreSQL dialect implementation."""

from __future__ import annotations

from dataclasses import replace

from orionbelt.ast.nodes import (
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    IsNull,
    Literal,
    NestedField,
    OrderByItem,
    Unnest,
)
from orionbelt.dialect.base import (
    Dialect,
    DialectCapabilities,
    _json_path_of,
    _json_path_segments,
)
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.dialect.temporal_literals import PASSING_FUNCTIONS, value_arguments
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

#: The types whose values a row compares. Any other column may be ``json``.
_COMPARED_TYPES = frozenset(
    {"int", "float", "decimal", "date", "time", "time_tz", "timestamp", "timestamp_tz", "boolean"}
)


#: The abstract types a model may declare a ``json`` column as.
_MAY_BE_JSON = frozenset({"json", "string"})

#: Functions of PostgreSQL's own that return a ``json``, not a ``jsonb``.
_JSON_FUNCTIONS = frozenset(
    {
        "array_to_json",
        "json_array",
        "json_build_array",
        "json_build_object",
        "json_extract_path",
        "json_object",
        "json_query",
        "json_strip_nulls",
        "row_to_json",
        "to_json",
    }
)


@DialectRegistry.register
class PostgresDialect(Dialect):
    """PostgreSQL dialect — strict GROUP BY, date_trunc, ILIKE."""

    _MAX_DECIMAL_PRECISION: int = 131072

    #: "too many grouping sets present (maximum 4096)"; a ``CUBE`` takes 12
    #: elements, the same 4096 sets. Probed.
    _MAX_GROUPING_SETS = 4096

    #: ``NUMERIC`` multiplies exactly at any size and scale.
    _EXACT_SQUARE = ("NUMERIC", 16383)

    #: A ``timestamp_tz`` column is a ``timestamptz`` (``Dialect.stored_type``).
    _STORED_TYPE_MAP = {"timestamp_tz": "TIMESTAMPTZ"}

    # Exact moments (Dialect._statistic_from_moments) in NUMERIC, which holds
    # any sum: the limit is the double they are rounded to, which reaches
    # 1.8e308, tested on the sums themselves. Values near 10^200 squared as
    # doubles raised before the CASE could keep PostgreSQL's own, which
    # squares only their spread.
    _MOMENTS_INTEGER = "NUMERIC"
    _MOMENTS_COUNT = "NUMERIC"
    _MOMENTS_DOUBLE = "DOUBLE PRECISION"
    _MOMENTS_DECIMAL = "NUMERIC"
    _MOMENTS_LIMIT = 300
    _MOMENTS_EXACT_LIMIT = True

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "BIGINT",
        "integer": "INTEGER",
        "double": "DOUBLE PRECISION",
        "date": "DATE",
        # OBML's cast vocabulary has one timestamp and it is the naive one:
        # ``timestamp_tz`` exists as a column declaration but has no cast
        # target (see ``models.semantic.CASTABLE_TEMPORAL_TYPES``). Rendering it
        # as TIMESTAMPTZ invented a zone the model never declared, and
        # PostgreSQL then moved the value: a dimension declaring ``resultType:
        # timestamp`` over ``2026-08-15 13:45:00`` came back as 11:45 UTC.
        # Every other dialect renders the naive type here.
        "timestamp": "TIMESTAMP",
        "time": "TIME",
        "string": "TEXT",
        "boolean": "BOOLEAN",
    }

    untyped_union_nulls_resolve = False

    def value_in_leg(self, call: FunctionCall, value: Expr) -> Expr:
        """``json`` has no equality to tell two values apart by, and a model declares
        it as it does a ``jsonb``, which has, or a string. So the type is read at run
        time: a row compares its field by the type it has, and a ``json`` is text."""
        declared = call.argument_types[0] if call.argument_types else None
        if not call.distinct:
            return value
        if call.name == "LISTAGG" and declared is None and self._text_kind(value) is not None:
            return self._as_text_expr(value)  # a column of no known type outside the union
        may_be_json = declared in _MAY_BE_JSON or self._text_kind(value) == "json"
        if call.name != "COUNT" or not may_be_json:
            return value
        if isinstance(value, Literal):
            return self._as_text_expr(value)  # written text has no type to compare by
        is_json = BinaryOp(
            left=self._as_text_expr(FunctionCall(name="pg_typeof", args=[value])),
            op="=",
            right=Literal.string("json"),
        )
        text = FunctionCall(name="ROW", args=[self._as_text_expr(value)])
        own = FunctionCall(name="ROW", args=[value])
        row = CaseExpr(when_clauses=[(is_json, text)], else_clause=own)
        # A row of a NULL is not NULL.
        return CaseExpr(when_clauses=[(IsNull(expr=value, negated=True), row)])

    def render_obml_type(self, obml_type: OBMLType) -> str:
        if isinstance(obml_type, DecimalType):
            p = min(obml_type.precision, self._MAX_DECIMAL_PRECISION)
            s = min(obml_type.scale, p)
            return f"DECIMAL({p}, {s})"
        return self._OBML_SIMPLE_TYPE_MAP.get(obml_type.name, obml_type.name.upper())

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """PostgreSQL: two-part ``schema.code`` (skip database).

        An omitted schema collapses to the bare table rather than an empty
        quoted component, so the reference resolves against the connection's
        search path. ``database`` is not part of the name on this dialect, so
        setting it without a schema is not ambiguous here.
        """
        if not schema:
            return self.quote_identifier(code)
        return f"{self.quote_identifier(schema)}.{self.quote_identifier(code)}"

    avg_over_integers_is_exact = True
    # Before Postgres 14 an IN list is tested one value at a time: 51 s for
    # 10,000 keys over 5 million rows. Such a server takes
    # DB_<NAME>_KEY_INJECTION_MAX_KEYS=0.
    key_injection_max_keys = 10_000
    #: 5 million groups by key in 4.5 s, joining a map in 0.72-1.58 s.
    pushes_key_maps = True

    @property
    def name(self) -> str:
        return "postgres"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=True,
            supports_window_filters=False,
            supports_ilike=True,
            # ``aggregation: measure`` is Databricks Metric View specific.
            unsupported_aggregations=["measure"],
        )

    def quote_identifier(self, name: str) -> str:
        escaped = name.replace('"', '""')
        return f'"{escaped}"'

    def promote_dividend(self, dividend_sql: str) -> str:
        """``COUNT(*)`` is a bigint, and bigint / integer truncates: a count
        over 4 was 0, not 0.5. Times 1.0 an integer is an exact NUMERIC; a
        NUMERIC of any scale stays exact, since its precision is unbounded,
        and a double stays a double.
        """
        return f"{dividend_sql} * 1.0"

    def _render_safe_number_cast(self, trimmed: str) -> str:
        """``numeric``, since this engine has no safe cast of its own.

        ``numeric`` rather than ``double precision`` is what makes the pattern
        test sufficient here: a pattern says whether text names a number, not
        whether the number fits, and ``'1e999'::double precision`` raises out of
        range where ``'1e999'::numeric`` is exact, this engine's ``numeric``
        being unbounded. The same consequence ``round`` has here, for the same
        reason.
        """
        return f"CAST({trimmed} AS NUMERIC)"

    def _render_json_value(self, args: list[Expr]) -> str:
        """Postgres has no ``JSON_VALUE``; ``json_extract_path_text`` takes the
        path as separate arguments, which is why the catalog pins it to a
        literal. The ``::json`` cast lets a text column carry the document.
        """
        doc = self.compile_expr(args[0])
        segments = _json_path_segments(_json_path_of(args[1]))
        # An array subscript is just another text element of the path here.
        rendered = "".join(f", {self._quote_text(value)}" for value, _ in segments)
        # json_extract_path_text returns the serialized JSON for an object or
        # array path; json_typeof supplies the catalog's NULL rule.
        return (
            f"CASE WHEN json_typeof(json_extract_path({doc}::json{rendered})) "
            f"IN ('object', 'array') THEN NULL "
            f"ELSE json_extract_path_text({doc}::json{rendered}) END"
        )

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        return FunctionCall(name="date_trunc", args=[Literal.string(grain.value), column])

    def unnest_path(self, node: Unnest) -> str:
        """A field of a composite has to be reached through parentheses.

        ``"C"."x_Project"."Ancestors"`` parses as a three-part *table* name, so
        Postgres reports "missing FROM-clause entry for table x_Project".
        ``("C"."x_Project")."Ancestors"`` is composite field access and reads
        the array. A single-segment column needs no parentheses and gets none.
        """
        parts = node.column.split(".")
        path = f"{self.quote_identifier(node.parent_alias)}.{self.quote_identifier(parts[0])}"
        for segment in parts[1:]:
            path = f"({path}).{self.quote_identifier(segment)}"
        return path

    def render_unnest(self, node: Unnest) -> str:
        """``LATERAL`` is not optional here; the alias is otherwise ordinary.

        Without ``LATERAL`` the parent is invisible to the function: measured, a
        plain ``LEFT JOIN unnest(C.x_Labels)`` fails with "missing FROM-clause
        entry for table C".

        The alias stays one-part, unlike DuckDB's. Postgres expands a composite
        array into columns named after its fields, so ``L."Key"`` reads
        directly - and the two-part ``AS t(col)`` form actively breaks that,
        collapsing the element to its first field: "column notation .Key applied
        to type text".
        """
        source = f"LATERAL UNNEST({self.unnest_path(node)})"
        alias = self.quote_identifier(node.alias)
        return f"LEFT JOIN {source} AS {alias} ON TRUE" if node.outer else f", {source} AS {alias}"

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def _render_concat(self, args: list[Expr]) -> str:
        """Postgres's ``CONCAT`` skips NULL arguments (``concat('a', NULL,
        'c')`` is ``'ac'``); ``||`` propagates NULL as the catalog requires.
        Both probe-verified — see ``scripts/probe_functions.py``.
        """
        return self._render_concat_operator_chain(args)

    def _render_ends_with(self, args: list[Expr]) -> str:
        """Postgres has ``starts_with`` (since 11) but no ``ends_with``.

        ``RIGHT(x, LENGTH(suffix)) = suffix`` is the equivalent: it is NULL
        when either side is NULL, true for an empty suffix, and — unlike
        ``LIKE '%' || suffix`` — treats ``%`` and ``_`` in the suffix as
        ordinary characters.
        """
        haystack = self.compile_expr(args[0])
        suffix = self.compile_expr(args[1])
        return f"(RIGHT({haystack}, LENGTH({suffix})) = {suffix})"

    _MONTHS_PER_UNIT: dict[str, int] = {"year": 12, "quarter": 3, "month": 1}
    _SECONDS_PER_UNIT: dict[str, int] = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """Postgres has no date_diff, datediff or TIMESTAMPDIFF in any form.

        Both halves of the rewrite count boundaries, as the catalog documents,
        by truncating each end to the unit before measuring. Calendar units go
        through month arithmetic, because an interval between two dates cannot
        be converted to months without knowing which months; the rest divide
        the elapsed seconds, which is exact once both ends sit on a boundary.
        """
        left = self._render_date_trunc(unit, start)
        right = self._render_date_trunc(unit, end)
        if unit in self._MONTHS_PER_UNIT:
            months = (
                f"(EXTRACT(YEAR FROM {right}) - EXTRACT(YEAR FROM {left})) * 12 "
                f"+ (EXTRACT(MONTH FROM {right}) - EXTRACT(MONTH FROM {left}))"
            )
            step = self._MONTHS_PER_UNIT[unit]
            inner = months if step == 1 else f"({months}) / {step}"
            return f"CAST(TRUNC({inner}) AS INTEGER)"
        seconds = f"EXTRACT(EPOCH FROM ({right} - {left}))"
        if unit == "week":
            return f"CAST(TRUNC({seconds} / 604800) AS INTEGER)"
        return f"CAST(TRUNC({seconds} / {self._SECONDS_PER_UNIT[unit]}) AS INTEGER)"

    def _render_extract(self, unit: str, value: Expr) -> str:
        """Postgres returns a numeric where the catalog documents an int."""
        return f"CAST({super()._render_extract(unit, value)} AS INTEGER)"

    def _render_last_day(self, value: Expr) -> str:
        """Postgres has no LAST_DAY: the day before the start of next month."""
        month_start = self._render_date_trunc("month", value)
        return f"CAST({month_start} + INTERVAL '1 month' - INTERVAL '1 day' AS DATE)"

    def _render_current_date(self) -> str:
        """Postgres rejects ``CURRENT_DATE()``; the keyword takes no parens."""
        return "CURRENT_DATE"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """Postgres's interval parser rejects ``quarter``: ``INTERVAL '1
        quarter'`` is "invalid input syntax for type interval".

        Three months is the same interval and is accepted, which is what
        ``_interval_parts`` already does for the relative-date filters. Every
        other unit takes the shared form.
        """
        if unit != "quarter":
            return super()._render_date_add(unit, count, value)
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        return self._render_infix(
            f"{self.compile_expr(value, _parent_prec=self._PREC_ADD)} + "
            f"{n} * 3 * INTERVAL '1 month'"
        )

    def _render_extremum(self, name: str, args: list[Expr]) -> str:
        """Postgres's ``GREATEST`` / ``LEAST`` skip NULL arguments; the catalog
        propagates NULL. ``div`` needs no override: Postgres has it natively
        and it truncates toward zero.
        """
        return self._render_null_guard(self._render_named_function(name, args), args)

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """A covariance, ``CORR`` or regression from exact moments in ``NUMERIC``
        (:meth:`Dialect._statistic_from_moments`).

        PostgreSQL's ``COVAR_SAMP``, ``COVAR_POP``, ``CORR`` and ``REGR_*``
        take ``double precision``, so an integer or a decimal past a double's
        53 bits loses its last digits before they are subtracted: against a
        second column over 10^17 + 0..5, the covariances came back 0, the
        correlation NULL and the slope 0, measured. Its own variance and
        standard deviation of an integer or a decimal are ``NUMERIC``, exact,
        and are kept.
        """
        if len(aggregate.args) != 2:
            return None
        return self._statistic_from_moments(aggregate, scales)

    def _compile_median(self, args: list[Expr]) -> str:
        """PostgreSQL: PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY col).

        The continuous median, the mean of the two middle values of an even
        count, as every engine answers it. ``PERCENTILE_DISC`` returns the lower
        of the two (2 for 1, 2, 10, 20, where the others answer 6).
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {col_sql})"

    def _compile_mode(self, args: list[Expr]) -> str:
        """PostgreSQL: MODE() WITHIN GROUP (ORDER BY col)."""
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        return f"MODE() WITHIN GROUP (ORDER BY {col_sql})"

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """PostgreSQL: STRING_AGG(CAST(col AS TEXT), sep [ORDER BY ...]).

        It takes text only. A list is ordered by the value, not its text, which puts
        10 before 9.
        """
        value = args[0] if args else Literal.string("")
        if distinct:
            return self._distinct_list(
                value, self._text_kind(value) is not None, order_by, separator
            )
        return self._string_agg("", self._as_text_expr(value), order_by, separator)

    def _string_agg(
        self, distinct: str, listed: Expr, order_by: list[OrderByItem], separator: str | None
    ) -> str:
        sep = self.quote_string_literal(separator if separator is not None else ",")
        keys = ", ".join(self.compile_order_by(o) for o in order_by)
        order = f" ORDER BY {keys}" if keys else ""
        return f"STRING_AGG({distinct}{self.compile_expr(listed)}, {sep}{order})"

    def _distinct_list(
        self, value: Expr, as_text: bool, order_by: list[OrderByItem], separator: str | None
    ) -> str:
        """``DISTINCT`` compares and orders what it lists, and 1.0 and 1.00 are one
        number in two texts, so the list is an array of the values, written as text
        last. A text is listed by itself, and so is what may be a ``json``."""
        if as_text:
            text = self._as_text_expr(value)
            order_by = [replace(o, expr=text) if o.expr == value else o for o in order_by]
            return self._string_agg("DISTINCT ", text, order_by, separator)
        own = self.compile_expr(value)
        keys = ", ".join(self.compile_order_by(o) for o in order_by)
        array = f"ARRAY_AGG(DISTINCT {own}{f' ORDER BY {keys}' if keys else ''})"
        # The filter leaves a list of nothing NULL, as STRING_AGG does.
        array = f"CAST({array} FILTER (WHERE {own} IS NOT NULL) AS TEXT[])"
        sep = self.quote_string_literal(separator if separator is not None else ",")
        return f"ARRAY_TO_STRING({array}, {sep})"

    def compile_expr(self, expr: Expr, _parent_prec: int = 0, *, _written: bool = False) -> str:
        match expr:
            case FunctionCall(
                name="LISTAGG", args=[value], distinct=True, argument_types=[str(kind)]
            ):
                as_text = kind in _MAY_BE_JSON
                return self._distinct_list(value, as_text, expr.order_by, expr.separator)
        return super().compile_expr(expr, _parent_prec, _written=_written)

    def _text_kind(self, value: Expr) -> str | None:
        """``json`` or ``string`` where *value* is known to be one, else ``None``: a
        ``CASE``, a measure's filter included, and a function that passes an argument
        on are what they return. One ``json`` makes the whole a ``json``."""
        match value:
            case ColumnRef(abstract_type=kind) | NestedField(abstract_type=kind):
                return kind if kind in _MAY_BE_JSON else None
            case Literal(value=str()):
                return "string"
            case CaseExpr(when_clauses=whens, else_clause=otherwise):
                values = [then for _, then in whens] + ([otherwise] if otherwise else [])
            case FunctionCall(name=name) if name.lower() in _JSON_FUNCTIONS:
                return "json"
            case FunctionCall(name=name, args=args) if name.lower() in PASSING_FUNCTIONS:
                values = value_arguments(name.lower(), args)
            case _:
                return None
        kinds = {self._text_kind(v) for v in values if v != Literal.null()}
        # A written text beside a number is a number.
        return "json" if "json" in kinds else "string" if kinds == {"string"} else None

    def _tuple_key(self, args: list[Expr], kinds: list[str | None]) -> str:
        """A row value, compared field by field."""
        return f"ROW({', '.join(map(self.compile_expr, args))})"

    def tuple_field(self, value: Expr, kind: str | None) -> Expr:
        """As text, unless it is a type a row compares: ``json`` has no equality,
        and a model may declare such a column ``string`` too."""
        return value if kind in _COMPARED_TYPES else self._as_text_expr(value)

    def current_date_sql(self) -> str:
        return "CURRENT_DATE"

    @staticmethod
    def _interval_parts(unit: str, count: int) -> tuple[int, str]:
        # Postgres interval input rejects 'quarter' ("invalid input syntax for
        # type interval"); express a quarter as three months instead.
        if unit == "quarter":
            return count * 3, "month"
        return count, unit

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        n, u = self._interval_parts(unit, count)
        return f"{date_sql} + INTERVAL '{n} {u}'"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        return f"date_trunc('{grain}', {column_sql})"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        prev_n, prev_u = self._interval_parts(offset_grain, offset)
        step_n, step_u = self._interval_parts(grain, 1)
        prev = f"d + INTERVAL '{prev_n} {prev_u}'"
        return (
            f"SELECT d::date AS spine_date,\n"
            f"       CASE WHEN ({prev})::date >= {min_date}\n"
            f"            THEN ({prev})::date END AS spine_date_prev\n"
            f"FROM generate_series({min_date}::timestamp, "
            f"{max_date}::timestamp, INTERVAL '{step_n} {step_u}') AS d"
        )

    def _round_decimal_cast(self, value_sql: str) -> str | None:
        """PostgreSQL rounds ties to even for ``double precision`` and away from
        zero for ``numeric``, both documented.

        The cast names no width because it does not have to: PostgreSQL's
        ``numeric`` is arbitrary precision, so it keeps every digit it is given
        and there is no scale to trade against magnitude. Measured on 16, an
        infinity, the ties and 1e19 all come back intact.

        The cast also supplies a function that does not otherwise exist: there
        is no ``round(double precision, integer)`` in PostgreSQL at all, so a
        two-argument ``round`` over a float column was a hard
        ``UndefinedFunction`` error rather than a wrong number.

        Deliberately *not* the arithmetic rewrite used for a float engine.
        ``power(10, n)`` is ``double precision`` here, and even with an integer
        literal scale PostgreSQL caps the scale of a numeric division: measured,
        12345678901234567.885 rounded to 2 places came back as
        12345678901234568 instead of 12345678901234567.89. Over a value that is
        already ``numeric`` this cast is the identity, so nothing is lost.
        """
        return f"CAST({value_sql} AS numeric)"

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """Postgres uses the ``~`` and ``!~`` operators for regex match."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        op = "!~" if negated else "~"
        return f"({col_sql} {op} {pat_sql})"
