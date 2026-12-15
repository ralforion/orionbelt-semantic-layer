# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""MySQL 8.0.17+ dialect implementation."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from textwrap import indent

from orionbelt.ast.nodes import (
    BinaryOp,
    CaseExpr,
    Cast,
    ColumnRef,
    Expr,
    FunctionCall,
    Literal,
    Moment,
    OrderByItem,
    Select,
    Unnest,
    UtcMoment,
    WindowFunction,
)
from orionbelt.dialect.base import (
    PORTABLE_DECIMAL_PRECISION,
    Dialect,
    DialectCapabilities,
    UnsupportedAggregationError,
    _json_path_of,
)
from orionbelt.dialect.number_rows import numbers_by_recursion
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.semantic import TimeGrain
from orionbelt.models.types import DecimalType, OBMLType

#: Lifts ``GROUP_CONCAT``'s 1024-byte cut for one statement (see
#: ``MySQLDialect.compile_select``); 4294967295 is the variable's maximum.
_LIFT_GROUP_CONCAT_LIMIT = "/*+ SET_VAR(group_concat_max_len = 4294967295) */"


def _json_source_and_row_path(dialect: MySQLDialect, node: Unnest) -> tuple[str, str]:
    """Split a dotted column into the JSON document and the path within it.

    ``x_Labels`` reads the whole column as the array: ``JSON_TABLE(col, '$[*]'
    ...)``. ``x_Project.Ancestors`` reads the array *inside* the document:
    ``JSON_TABLE(col, '$."Ancestors"[*]' ...)``. Every engine but this one and
    Snowflake takes the deeper segments as identifiers; MySQL is the only one
    where they change which argument they belong to.
    """
    first, *rest = node.column.split(".")
    source = f"{dialect.quote_identifier(node.parent_alias)}.{dialect.quote_identifier(first)}"
    inner = "".join(f".{_json_member(segment)}" for segment in rest)
    return source, _sql_literal(f"${inner}[*]")


def _json_member(name: str) -> str:
    """One JSON-path member, quoted and escaped for the JSON layer."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sql_literal(text: str) -> str:
    """*text* as a MySQL single-quoted literal.

    MySQL treats a backslash as an escape inside string literals unless
    ``NO_BACKSLASH_ESCAPES`` is set, so both it and the quote are doubled.
    """
    return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"


def _json_path_literal(code: str) -> str:
    """A ``JSON_TABLE`` PATH argument for *code*, escaped for **both** layers.

    The path is a JSON-path expression *inside* a SQL string literal, so it
    passes through two escaping regimes and needs both. Escaping only the JSON
    layer looked right and failed three ways against MySQL 8, measured:

    ==========  ===============================================================
    ``q"t``     ``\\"`` is consumed by the SQL layer, leaving an unbalanced
                quote and an invalid JSON path
    ``q't``     the apostrophe closes the SQL literal: syntax error
    ``a\\b``     the backslash is a SQL escape, and the path silently reads
                NULL
    ==========  ===============================================================

    Order matters in both layers: backslashes first, then the quote character,
    or the escape introduced by the first pass is escaped again by the second.

    MySQL treats a backslash as an escape inside string literals unless
    ``NO_BACKSLASH_ESCAPES`` is set, which is why the SQL layer doubles it.
    """
    return _sql_literal(f"$.{_json_member(code)}")


_VARCHAR_RE = re.compile(r"^\s*VARCHAR\s*(?:\(\s*(\d+)\s*\))?\s*$", re.IGNORECASE)
_MYSQL_CAST_CHAR_MAX = 255

#: Column types this dialect renders that MySQL's ``CAST`` does not accept,
#: mapped to the cast target meaning the same thing. Keyed upper-case; see
#: ``MySQLDialect._compile_cast``.
_MYSQL_CAST_TARGET_REWRITES: dict[str, str] = {
    "TIMESTAMP": "DATETIME",
    "TINYINT(1)": "SIGNED",
    # ``int`` is ``INT`` in DDL, and no CAST target: a NULL padding an integer
    # column of a multi-fact union was ``CAST(NULL AS INT)``, error 1064.
    "INT": "SIGNED",
}


@DialectRegistry.register
class MySQLDialect(Dialect):
    """MySQL 8.0.17+ dialect — backtick quoting, DATE_FORMAT time grains, GROUP_CONCAT.

    8.0.17 is the floor: ``CAST(... AS DOUBLE)`` and the ``utf8mb4_0900_bin``
    collation arrive in it. One federation plan needs 8.0.19 (``VALUES ROW``,
    :meth:`key_map`) and says so where it is documented.

    **Dialect deviations from the SQL standard that this class works around.**
    Read this list before changing any compile_* method below.

    1. **No CUBE.** MySQL supports ``GROUP BY ... WITH ROLLUP`` (trailing form
       only) and does **not** support ``GROUP BY CUBE`` in any version. The
       ANSI function form ``GROUP BY ROLLUP(a, b)`` is also unsupported.
       See ``compile_group_by``.

    2. **No ``NULLS FIRST`` / ``NULLS LAST`` keywords.** Standard SQL nulls-
       position syntax is rejected by MySQL's parser. MySQL has its own
       implicit rule: NULLs sort as the smallest value, so ``ASC`` puts
       NULLs first and ``DESC`` puts them last. When the requested NULLs
       position matches that default, we emit plain ``ASC``/``DESC``;
       otherwise we use the ``<expr> IS NULL`` boolean-coercion workaround.
       See ``compile_order_by``.

    Both behaviours surfaced together when the auto-order rule for
    ROLLUP/CUBE was added (v2.4.0). Tests live in
    ``tests/unit/test_dialects.py::TestMySQLDialect`` for compile-time
    correctness and ``tests/integration/test_mysql_execution.py`` for
    real-MySQL execution.
    """

    _MAX_DECIMAL_PRECISION: int = 65

    _OBML_SIMPLE_TYPE_MAP: dict[str, str] = {
        "bigint": "SIGNED",
        "integer": "SIGNED",
        "double": "DOUBLE",
        "date": "DATE",
        "timestamp": "TIMESTAMP",
        "time": "TIME",
        "string": "VARCHAR(65535)",
        "boolean": "TINYINT(1)",
    }

    # MySQL-specific type overrides
    _ABSTRACT_TYPE_MAP: dict[str, str] = {
        "string": "VARCHAR(255)",
        "json": "JSON",
        "int": "INT",
        "float": "DOUBLE",
        "decimal": "DECIMAL(65, 10)",
        "date": "DATE",
        "time": "TIME",
        "time_tz": "TIME",
        "timestamp": "DATETIME",
        "timestamp_tz": "DATETIME",
        "boolean": "TINYINT(1)",
    }

    avg_over_integers_is_exact = True
    booleans_as_integers = True
    key_injection_max_keys = 10_000
    #: 5 million groups by key in 31 s, joining a map in 3.5-9.6 s.
    pushes_key_maps = True
    nulls_last_ascending = False
    nulls_last_descending = True

    def equality_key(
        self, column: Expr, abstract_type: str, *, counted: bool
    ) -> tuple[Expr, str] | None:
        """A string as one member of its class of equal values, the same for all.

        MySQL compares a string by its column's collation, and the default,
        ``utf8mb4_0900_ai_ci``, ignores case and accents: ``'a'`` and ``'A'``,
        ``'e'`` and ``'é'``, ``'ss'`` and ``'ß'`` are one value. DuckDB
        compares bytes. A leg grouped by a federation key returned ``'a'`` in
        one row and ``'A'`` in another, and the combine step made two groups,
        or counted two distinct values, where MySQL makes one.

        ``FIRST_VALUE(x) OVER (PARTITION BY x ORDER BY CAST(x AS BINARY))``
        replaces each value by the bytewise least of the values its collation
        calls equal to it. The partition compares exactly as ``GROUP BY`` and
        ``DISTINCT`` do, whatever the collation, padding included: measured,
        the distinct representatives counted 6 under ``utf8mb4_0900_ai_ci``,
        7 under ``utf8mb4_general_ci`` and 7 under ``latin1_swedish_ci``,
        MySQL's own ``COUNT(DISTINCT)`` each time. DuckDB's bytewise equality
        over them is then MySQL's. The value shown is one of MySQL's, the same
        on every run.
        """
        if abstract_type != "string":
            return None
        return (
            WindowFunction(
                func_name="FIRST_VALUE",
                args=[column],
                partition_by=[column],
                order_by=[OrderByItem(expr=Cast(expr=column, type_name="BINARY"))],
            ),
            abstract_type,
        )

    def match_key(self, column: Expr, abstract_type: str) -> Expr | None:
        """A string key as its collation's weight string, in hex.

        Two legs on MySQL return each key as ``WEIGHT_STRING``: equal where
        the key column's collation calls the keys equal, ``'a'`` and ``'A'``,
        ``'ß'`` and ``'ss'`` under ``utf8mb4_0900_ai_ci``, and the same
        whichever leg computes it. A collation that pads with spaces
        (``utf8mb4_general_ci``, ``latin1_swedish_ci``, the ``_bin`` ones but
        ``utf8mb4_0900_bin``) calls ``'a'`` and ``'a '`` equal and weighs the
        trailing space: such a key is weighed without its trailing spaces,
        where ``CONCAT(x, ' ') = x`` tells the collation pads. Measured
        against ``=`` over pairs of cased, accented, padded, ignorable and
        full-width strings under twelve collations: equal alike, but for a
        trailing ideographic space, which ``utf8mb4_unicode_ci`` pads as a
        space. ``HEX`` makes it a string DuckDB reads as such.
        """
        if abstract_type != "string":
            return None
        pads = BinaryOp(
            left=FunctionCall(name="CONCAT", args=[column, Literal.string(" ")]),
            op="=",
            right=column,
        )
        trimmed = FunctionCall(
            name="WEIGHT_STRING", args=[FunctionCall(name="RTRIM", args=[column])]
        )
        weight = CaseExpr(
            when_clauses=[(pads, trimmed)],
            else_clause=FunctionCall(name="WEIGHT_STRING", args=[column]),
        )
        return FunctionCall(name="HEX", args=[weight])

    def key_map(self, key: str, ordinal: str, pairs: Sequence[tuple[int, int]]) -> str:
        """``VALUES ROW(...)``: MySQL writes a row of ``VALUES`` so, from 8.0.19."""
        q = self.quote_identifier
        rows = ", ".join(f"ROW({k}, {n})" for k, n in pairs)
        return f"(SELECT * FROM (VALUES {rows}) AS {q('m')}({q(key)}, {q(ordinal)}))"

    backslash_escapes_strings = True

    @property
    def name(self) -> str:
        return "mysql"

    def compile_group_by(self, group_by: list[Expr], grouping: str | None) -> str:
        """MySQL uses ``GROUP BY ... WITH ROLLUP`` (trailing form), not the
        ANSI ``GROUP BY ROLLUP(...)`` function form, and does not support
        CUBE at all.
        """
        from orionbelt.dialect.base import UnsupportedGroupingError

        groups = ", ".join(self.compile_expr(e) for e in group_by)
        if grouping == "rollup":
            return f"GROUP BY {groups} WITH ROLLUP"
        if grouping == "cube":
            raise UnsupportedGroupingError(dialect="mysql", grouping="cube")
        return f"GROUP BY {groups}"

    def names_grouped_in_having(self, grouped: Expr) -> bool:
        """Any but a plain column: MySQL reads in ``HAVING`` the columns it
        selects and groups by, but matches no expression with the one grouped
        by, and the column inside it is "unknown in 'having clause'"."""
        return not isinstance(grouped, ColumnRef)

    def compile_order_by(self, node: OrderByItem) -> str:
        """MySQL doesn't accept ``NULLS FIRST`` / ``NULLS LAST`` keywords.

        MySQL treats NULLs as the smallest value, so its default ordering
        already matches half of what callers ask for:

            * ASC  → NULLs first  (matches ``NULLS FIRST``)
            * DESC → NULLs last   (matches ``NULLS LAST``)

        When the requested position matches the default, we emit plain
        ``<expr> ASC/DESC`` — no workaround needed, no extra sort key.

        When it disagrees (``ASC NULLS LAST`` or ``DESC NULLS FIRST``)
        we exploit ``<expr> IS NULL``'s boolean coercion (1 for NULL,
        0 otherwise) as a primary sort key:

            ASC NULLS LAST   → ``<expr> IS NULL ASC, <expr> ASC``
                              (0s first = non-NULL first, then ascending)
            DESC NULLS FIRST → ``<expr> IS NULL DESC, <expr> DESC``
                              (1s first = NULL first, then descending)

        ``nulls_last=None`` (caller has no preference) falls through to
        MySQL's default ordering.
        """
        expr_sql = self.compile_expr(node.expr)
        direction = "DESC" if node.desc else "ASC"
        # No preference, or request matches MySQL default → plain sort.
        if node.nulls_last is None:
            return f"{expr_sql} {direction}"
        nulls_first_requested = not node.nulls_last
        matches_default = (nulls_first_requested and not node.desc) or (
            node.nulls_last and node.desc
        )
        if matches_default:
            return f"{expr_sql} {direction}"
        # Disagreement: use the IS NULL workaround.
        # nulls_last=True  → IS NULL ASC (0s first = non-NULL first, NULLS LAST)
        # nulls_last=False → IS NULL DESC (1s first = NULL first, NULLS FIRST)
        null_dir = "ASC" if node.nulls_last else "DESC"
        return f"{expr_sql} IS NULL {null_dir}, {expr_sql} {direction}"

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            supports_cte=True,
            supports_qualify=False,
            supports_arrays=False,
            supports_window_filters=False,
            supports_ilike=False,
            supports_time_travel=False,
            supports_semi_structured=False,
            supports_union_all_by_name=False,
            unsupported_aggregations=[
                "mode",
                # The value at the greatest key: MySQL has no ordered aggregate
                # but GROUP_CONCAT, whose string loses the column's type.
                "first",
                "last",
                # MySQL has no first-class correlation, covariance, or regression
                # aggregates. Variance / standard deviation are supported natively.
                "corr",
                "covar_pop",
                "covar_samp",
                "regr_slope",
                "regr_intercept",
                # ``measure`` is Databricks Metric View specific.
                "measure",
            ],
        )

    def format_table_ref(self, database: str, schema: str, code: str) -> str:
        """MySQL: two-part ``schema.code`` (schema == database in MySQL terminology).

        An omitted schema collapses to the bare table rather than an empty
        quoted component, so the reference resolves against the connection's
        search path. ``database`` is not part of the name on this dialect, so
        setting it without a schema is not ambiguous here.
        """
        if not schema:
            return self.quote_identifier(code)
        return f"{self.quote_identifier(schema)}.{self.quote_identifier(code)}"

    def quote_identifier(self, name: str) -> str:
        """MySQL uses backtick quoting."""
        escaped = name.replace("`", "``")
        return f"`{escaped}`"

    def _render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr:
        """MySQL time grain truncation via DATE_FORMAT or DATE_ADD+MAKEDATE for quarters.

        The format strings live in one table, ``_DATE_FORMAT_BY_UNIT``, which
        the catalog's ``date_trunc`` and the string-level helper read too: three
        copies of the same truncation drifted twice, once on the cast and once
        on the sub-day grains. A week never arrives here - the base class floors
        it through the model's calendar first.
        """
        if grain == TimeGrain.QUARTER:
            from orionbelt.ast.nodes import RawSQL

            col_sql = self.compile_expr(column)
            # RawSQL: MySQL quarter truncation via nested DATE_ADD/MAKEDATE/QUARTER
            # date arithmetic — no single typed FunctionCall expresses it. Covered
            # by dialect drift snapshots. See tests/architecture/test_rawsql_guard.py.
            return RawSQL(
                sql=(
                    f"DATE_ADD(MAKEDATE(YEAR({col_sql}), 1), "
                    f"INTERVAL (QUARTER({col_sql}) - 1) * 3 MONTH)"
                )
            )

        fmt = self._DATE_FORMAT_BY_UNIT.get(grain.value, "%Y-%m-%d")
        formatted = FunctionCall(name="DATE_FORMAT", args=[column, Literal.string(fmt)])
        # DATE_FORMAT answers a string, so without this the grain handed back
        # text where all seven other dialects hand back a date or a timestamp:
        # the same model, the same dimension, a different type per engine. It
        # also made ``resultType: string`` on a grained dimension look like a
        # deliberate label rather than a description of this defect.
        #
        # The same cast, for the same reason, is already applied by this
        # dialect's portable date-truncation ("cast back so the result compares
        # and sorts as a date rather than lexically"); the dimension grain was
        # the path that missed it. Quarter and week never needed it: they are
        # rendered with date arithmetic rather than a format string.
        return Cast(expr=formatted, type_name=self._truncated_type(grain.value))

    def render_cast(self, expr: Expr, target_type: str) -> Expr:
        return Cast(expr=expr, type_name=target_type)

    def render_unnest(self, node: Unnest) -> str:
        """``JSON_TABLE``, which extracts a declared shape rather than
        inferring one.

        The only dialect whose unnest needs the child object's **columns**: the
        others hand back the element and let a field reference read it, while
        this one has to be told which paths to pull out and at what type. That
        is why :class:`Unnest` carries them.
        """
        cols = (
            ", ".join(
                f"{self.quote_identifier(code)} {self.nested_column_type(abstract)}"
                f" PATH {_json_path_literal(code)}"
                for code, abstract in node.columns
            )
            or "value VARCHAR(1024) PATH '$'"
        )
        # A dotted column is an array inside an object, and here that is not a
        # deeper *identifier* - it is a deeper JSON path. `C`.`x_Project`.
        # `Ancestors` is "Unknown column"; the member has to move out of the
        # source expression and into the row path, leaving the column itself as
        # the document being read.
        source, row_path = _json_source_and_row_path(self, node)
        table = (
            f"JSON_TABLE({source}, {row_path} COLUMNS ({cols})) "
            f"AS {self.quote_identifier(node.alias)}"
        )
        return f"LEFT JOIN {table} ON TRUE" if node.outer else f", {table}"

    def cast_to_obml_type(
        self, expr: Expr, obml_type: OBMLType, *, source_exact: bool = False
    ) -> Expr:
        """MySQL: a measure's decimal cast carries at least 38 digits.

        Every other supported engine refuses a value the target type cannot
        hold - "Conversion Error" on DuckDB, "numeric field overflow" on
        Postgres, code 407 on ClickHouse. MySQL saturates instead and returns
        the largest value the type can express as an ordinary row: measured,
        ``CAST(SUM(amt) AS DECIMAL(18, 2))`` over a true 100000000000000001.10
        gives 9999999999999999.99. It attaches warning 1264, but a warning is
        not an error and no driver on this stack surfaces one, so what reaches
        a dashboard is a plausible wrong number (#336).

        Nothing here can make MySQL raise. There is no SELECT-time strictness
        to switch on - ``STRICT_ALL_TABLES``, ``STRICT_TRANS_TABLES`` and
        ``TRADITIONAL`` were each measured saturating exactly as the default
        does - and a range check around every measure cast buys the NULL at the
        cost of a ``CASE`` on one dialect and no other.

        So the cast is widened rather than guarded, and the overflow stops
        being reachable instead of being caught. Only the **precision** moves;
        the scale is what shapes the value and is left exactly as declared, so
        ``decimal(18, 2)`` still rounds to two places and only stops refusing
        totals the source holds legally.

        Widened to 38 and no further on purpose, though MySQL itself allows 65:
        38 is what every other supported engine accepts, so a value MySQL now
        returns is one a portable model could have carried anyway. Going to 65
        would let this one engine answer where the other seven cannot, which is
        the divergence this is meant to remove rather than reverse. A model
        that declares more than 38 keeps what it declared.

        This puts MySQL where BigQuery already sits, which returns the true
        value for the same query because its ``NUMERIC`` is (38, 9).
        """
        rendered = self.render_obml_type(self._widened(obml_type))
        if isinstance(expr, Cast) and expr.type_name == rendered:
            return expr
        return Cast(expr=expr, type_name=rendered, source_exact=source_exact)

    @staticmethod
    def _widened(obml_type: OBMLType) -> OBMLType:
        """The declared type with room for a total the source holds legally.

        The scale is carried through untouched, so a large declared scale still
        limits the integer digits available inside the precision - a
        ``decimal(38, 20)`` leaves 18 either way. That is the same trade
        ``_widen_to_integer_range`` makes in the type resolver, and widening
        the precision cannot fix it without changing the rounding the model
        asked for.
        """
        if not isinstance(obml_type, DecimalType):
            return obml_type
        if obml_type.precision >= PORTABLE_DECIMAL_PRECISION:
            return obml_type
        return DecimalType(precision=PORTABLE_DECIMAL_PRECISION, scale=obml_type.scale)

    # Division is MySQL's own, in a formula and in a period-over-period ratio
    # alike: the quotient has the dividend's places plus 4
    # (``div_precision_increment``). Any widening costs integer digits, since a
    # MySQL decimal holds 65 digits in all, and a stored value past them, as in
    # a grouped ``SUM(a / 3)``, is clipped to the maximum without an error.
    # Casting both sides to ``DECIMAL(38, 14)`` clipped 2e30 / 1e30 to 1.

    def _compile_cast(self, inner: Expr, type_name: str, *, source_exact: bool = False) -> str:
        """MySQL ``CAST`` accepts a fixed vocabulary that excludes ``VARCHAR``.

        Allowed target types in MySQL are ``BINARY``, ``CHAR``, ``DATE``,
        ``DATETIME``, ``DECIMAL``, ``JSON``, ``NCHAR``, ``SIGNED``,
        ``TIME``, ``UNSIGNED``, and ``YEAR``, plus the floating types from
        8.0.17. Other type maps in this dialect (e.g.
        ``string → VARCHAR(65535)`` for DDL) work fine in ``CREATE TABLE``
        but cause a parse error inside ``CAST``.

        Three spellings need rewriting at cast time only; DDL paths keep the
        column types unchanged, which is what they are correct for.

        ``VARCHAR[(N)]`` becomes ``CHAR[(N)]``. CHAR's documented column
        limit is 255 characters, so any length above that — including
        the 65535 used for OBML's unbounded ``string`` — is dropped and
        plain ``CHAR`` is emitted to let MySQL pick a safe internal
        width without truncating the value.

        ``TIMESTAMP`` becomes ``DATETIME`` and ``TINYINT(1)`` becomes
        ``SIGNED`` (#357). Both are legal MySQL column types and neither is
        a legal cast target, so a measure declaring ``dataType: timestamp``
        or ``dataType: boolean`` validated clean and compiled to error 1064.
        ``DATETIME`` is the spelling this dialect's own ``_ABSTRACT_TYPE_MAP``
        already uses for ``timestamp``; the typed-literal path in
        ``expr_parser`` was fixed for this and the measure path was not.
        ``SIGNED`` is MySQL's own reading of a boolean, which has no distinct
        type there and already renders as 1/0 through every other path.
        """
        if self._is_fractional_timestamp_literal(inner, type_name):
            # DATETIME holds whole seconds and rounds '00:00:00.9' up to the
            # next one; DATETIME(6) keeps the microseconds.
            return f"CAST({self.compile_expr(inner)} AS DATETIME(6))"
        resolved = self._resolve_type_name(type_name)
        match = _VARCHAR_RE.match(resolved)
        if match is not None:
            length_group = match.group(1)
            if length_group is None:
                resolved = "CHAR"
            else:
                length = int(length_group)
                resolved = f"CHAR({length})" if length <= _MYSQL_CAST_CHAR_MAX else "CHAR"
        else:
            resolved = _MYSQL_CAST_TARGET_REWRITES.get(resolved.upper(), resolved)
        return f"CAST({self.compile_expr(inner)} AS {resolved})"

    # ``LENGTH`` counts bytes on MySQL (``LENGTH('äbcd')`` is 5); the catalog
    # counts characters, which is ``CHAR_LENGTH``.
    def _render_safe_number_cast(self, trimmed: str) -> str:
        """A plain ``DOUBLE``: no safe cast here, and this is the engine that
        needs the test most. ``CAST('abc' AS DOUBLE)`` is **0.0** rather than an
        error, so there is nothing to catch afterwards - a 0 for text that is
        not a number cannot be told from a genuine zero. The test runs instead
        of the conversion rather than around it.
        """
        return f"CAST({trimmed} AS DOUBLE)"

    def _render_json_value(self, args: list[Expr]) -> str:
        """MySQL's ``JSON_EXTRACT`` keeps the JSON quoting, so the catalog's
        string result needs ``JSON_UNQUOTE`` around it, and ``JSON_TYPE``
        supplies the object/array rule that ``JSON_UNQUOTE`` alone would miss.

        Verified against a live MySQL 8.0 container: all seven catalog
        examples return the pinned value.
        """
        doc = self.compile_expr(args[0])
        path = self._quote_text(_json_path_of(args[1]))
        # JSON_TYPE supplies the catalog's object/array rule; JSON_UNQUOTE
        # alone would return the serialized JSON for a non-scalar path.
        return (
            f"CASE WHEN JSON_TYPE(JSON_EXTRACT({doc}, {path})) IN ('OBJECT', 'ARRAY') "
            f"THEN NULL ELSE JSON_UNQUOTE(JSON_EXTRACT({doc}, {path})) END"
        )

    _SCALAR_FUNCTION_NAMES: dict[str, str] = {"length": "CHAR_LENGTH"}

    def _render_starts_with(self, args: list[Expr]) -> str:
        """MySQL has no ``STARTS_WITH``; compare the leading characters, in
        ``utf8mb4_0900_bin`` (:meth:`_exact`) so the match tells case, accents
        and trailing spaces apart, as every other engine's does. Compared by the
        text's collation, ``starts_with('smith', 'SM')`` was true here.

        NULL propagates through both operands: ``CHAR_LENGTH(NULL)`` is NULL,
        so ``LEFT(x, NULL)`` is NULL and the comparison yields NULL — the same
        answer the native function gives on the engines that have one.
        """
        haystack = self.compile_expr(args[0])
        prefix = self.compile_expr(args[1])
        return f"(LEFT({haystack}, CHAR_LENGTH({prefix})) = {self._exact(prefix)})"

    def _render_ends_with(self, args: list[Expr]) -> str:
        """MySQL has no ``ENDS_WITH``; compare the trailing characters, in
        ``utf8mb4_0900_bin`` (:meth:`_render_starts_with`)."""
        haystack = self.compile_expr(args[0])
        suffix = self.compile_expr(args[1])
        return f"(RIGHT({haystack}, CHAR_LENGTH({suffix})) = {self._exact(suffix)})"

    def _render_position(self, args: list[Expr]) -> str:
        """``position(needle, haystack)`` matching case, as every other engine's.

        MySQL's ``POSITION`` (``LOCATE``) ignores case under a case-insensitive
        collation, the default (``utf8mb4_0900_ai_ci``): ``position('S',
        'smith')`` was 1 here and 0 elsewhere. A binary collation does not
        change that, and a binary string counts bytes, not characters. So the
        position is the length of the haystack before the needle, plus one, from
        ``SUBSTRING_INDEX``, which matches case and accents under any collation,
        and 0 where that is the whole haystack. An empty needle is at 1, as
        ``POSITION`` has it, but not in a NULL haystack: NULL stays NULL, so that
        is tested first.
        """
        needle = self.compile_expr(args[0])
        haystack = self.compile_expr(args[1])
        before = f"CHAR_LENGTH(SUBSTRING_INDEX({haystack}, {needle}, 1))"
        return (
            f"(CASE WHEN {haystack} IS NULL THEN NULL"
            f" WHEN CHAR_LENGTH({needle}) = 0 THEN 1"
            f" WHEN {before} = CHAR_LENGTH({haystack}) THEN 0"
            f" ELSE {before} + 1 END)"
        )

    def _render_split_part(self, args: list[Expr]) -> str:
        """MySQL has no ``SPLIT_PART``; ``SUBSTRING_INDEX`` nested twice takes
        the *n*-th field — but only while *n* is within range.

        Asked for a field past the last one, ``SUBSTRING_INDEX(x, d, n)``
        returns the whole string and the inner ``-1`` then hands back the
        *last* field, where the catalog documents an empty string. The guard
        counts the fields (length minus the length with the delimiters removed,
        over the delimiter's own length, plus one) and short-circuits.
        """
        haystack = self.compile_expr(args[0])
        delimiter = self.compile_expr(args[1])
        index = self.compile_expr(args[2], _parent_prec=self._PREC_CMP + 1)
        field_count = (
            f"(CHAR_LENGTH({haystack}) - CHAR_LENGTH(REPLACE({haystack}, {delimiter}, ''))) "
            f"/ CHAR_LENGTH({delimiter}) + 1"
        )
        part = (
            f"SUBSTRING_INDEX(SUBSTRING_INDEX({haystack}, {delimiter}, {index}), {delimiter}, -1)"
        )
        return f"CASE WHEN {index} > {field_count} THEN '' ELSE {part} END"

    # MySQL's own WEEK() defaults to a Sunday-based numbering that answers 32
    # where the catalog documents ISO week 33; mode 3 is the ISO one, applied
    # in ``_render_extract``.
    _DATE_FORMAT_BY_UNIT: dict[str, str] = {
        "year": "%Y-01-01",
        "month": "%Y-%m-01",
        "day": "%Y-%m-%d",
        "hour": "%Y-%m-%d %H:00:00",
        "minute": "%Y-%m-%d %H:%i:00",
        "second": "%Y-%m-%d %H:%i:%s",
    }

    def _render_today_in_zone(self, zone: str) -> str:
        """MySQL: the UTC clock read in *zone*, so the session's zone has no say.

        ``NOW()`` is the session's wall clock, which ``SYSTEM`` names no zone
        for; ``UTC_TIMESTAMP()`` is UTC's whatever the session runs in.
        """
        return f"CAST(CONVERT_TZ(UTC_TIMESTAMP(), '+00:00', {self._quote_zone(zone)}) AS DATE)"

    def _render_session_timestamp(self) -> str:
        """MySQL: ``NOW(6)``, the session's wall clock, to the microsecond."""
        return "NOW(6)"

    def _render_now_in_zone(self, zone: str) -> str:
        """MySQL: the UTC clock read in *zone*, as :meth:`_render_today_in_zone`."""
        return f"CONVERT_TZ(UTC_TIMESTAMP(6), '+00:00', {self._quote_zone(zone)})"

    def _render_current_time(self) -> str:
        """MySQL: ``TIME(6)``; a plain ``TIME`` drops the fraction of a second."""
        return f"CAST({self._render_current_timestamp()} AS TIME(6))"

    def _render_in_timezone(self, value: Expr, zone: str, from_zone: str | None) -> str:
        """MySQL: ``CONVERT_TZ``, which needs both ends named.

        A value with no declared source zone is read in the session's, which is
        what MySQL itself does with a TIMESTAMP column; ``@@session.time_zone``
        names it without assuming which. Applying this twice moves the value
        twice - measured, 00:30 becoming 02:30 - which is why it attaches to a
        column rather than wrapping an expression.
        """
        rendered = self.compile_expr(value)
        source = self._quote_zone(from_zone) if from_zone is not None else "@@session.time_zone"
        return f"CONVERT_TZ({rendered}, {source}, {self._quote_zone(zone)})"

    def minus_offset(self, value: str, utc: str, clock: str) -> str:
        """MySQL: ``TIMESTAMPDIFF`` counts the offset's seconds."""
        return f"({value} - INTERVAL TIMESTAMPDIFF(SECOND, {utc}, {clock}) SECOND)"

    def render_utc_moment(self, node: UtcMoment) -> str:
        """MySQL has no type that holds an offset or a zone: the UTC time itself,
        which the result reads as UTC's (:func:`~orionbelt.service.result_schema.
        utc_moment_labels`) and shows in the query's zone."""
        return self.compile_expr(node.expr)

    def _render_moment_value(self, moment: Moment) -> str:
        """In the session's zone, as a column that declares none is read."""
        return self._converted_moment(moment, "@@session.time_zone")

    def _render_moment_in(self, moment: Moment, zone: str) -> str:
        return self._converted_moment(moment, self._quote_zone(zone))

    def _render_date_moment(self, day_sql: str, zone: str) -> str:
        """In the session's zone, as a column that declares none is read: the
        moment the clocks jump past a midnight they skip, the first of two they
        show twice."""
        return self._converted_date(day_sql, zone, "@@session.time_zone")

    def _render_date_moment_in(self, day_sql: str, zone: str, stored_in: str) -> str:
        """Straight to *stored_in*: through the session's zone, a time it shows
        twice would be read as either."""
        return self._converted_date(day_sql, zone, self._quote_zone(stored_in))

    def _converted_date(self, day_sql: str, zone: str, target: str) -> str:
        return f"CONVERT_TZ(CAST({day_sql} AS DATETIME), {self._quote_zone(zone)}, {target})"

    def _converted_moment(self, moment: Moment, target: str) -> str:
        """From its own offset: a string with one compares without it."""
        clock = self.quote_string_literal(self._moment_time(moment))
        return f"CONVERT_TZ({clock}, {self._quote_zone(moment.offset)}, {target})"

    def _render_date_trunc(self, unit: str, value: Expr) -> str:
        """MySQL has no DATE_TRUNC at all.

        Most units are a DATE_FORMAT away. A quarter has no format string, so
        it is built from the first of the year plus whole quarters, and a week
        is the ISO Monday, which ``WEEKDAY`` numbers from 0.
        """
        rendered = self.compile_expr(value)
        if unit == "quarter":
            return (
                f"DATE_ADD(MAKEDATE(YEAR({rendered}), 1), INTERVAL QUARTER({rendered}) - 1 QUARTER)"
            )
        if unit == "week":
            return f"DATE(DATE_SUB({rendered}, INTERVAL WEEKDAY({rendered}) DAY))"
        return self._format_truncation(rendered, unit)

    @staticmethod
    def _truncated_type(unit: str) -> str:
        """What a truncation to *unit* is cast back to.

        An hour and finer keep a time of day, so they are a DATETIME; a day and
        coarser have none left to keep.
        """
        return "DATETIME" if unit in ("hour", "minute", "second") else "DATE"

    def _format_truncation(self, rendered: str, unit: str) -> str:
        """Truncate to *unit* with a format string, cast back to its own type.

        DATE_FORMAT returns a string; the cast makes the result compare and sort
        as a point in time rather than lexically, and it is what keeps an hourly
        bucket an hour rather than the midnight a DATE would round it to.
        """
        formatted = f"DATE_FORMAT({rendered}, '{self._DATE_FORMAT_BY_UNIT[unit]}')"
        return f"CAST({formatted} AS {self._truncated_type(unit)})"

    def _render_week_start_sunday(self, value: Expr) -> str:
        """MySQL: ``DAYOFWEEK`` numbers Sunday as 1, so the offset is one less.

        Not ``WEEKDAY``, which the Monday form uses and which numbers Monday
        as 0.
        """
        rendered = self.compile_expr(value)
        return f"DATE(DATE_SUB({rendered}, INTERVAL DAYOFWEEK({rendered}) - 1 DAY))"

    def _render_date_add(self, unit: str, count: Expr, value: Expr) -> str:
        """MySQL: ``DATE_ADD(x, INTERVAL n UNIT)``. The qualifier is a keyword,
        but *n* may be an expression, unlike the interval literals other
        engines require.
        """
        n = self.compile_expr(count, _parent_prec=self._PREC_MUL)
        return f"DATE_ADD({self.compile_expr(value)}, INTERVAL {n} {unit.upper()})"

    def _render_date_diff(self, unit: str, start: Expr, end: Expr) -> str:
        """MySQL's ``TIMESTAMPDIFF`` counts *complete* units where the catalog
        counts boundaries crossed: 23:00 to 01:00 the next morning is 0 days
        here and 1 everywhere else, and 2026-01-31 to 2026-03-01 is 1 month
        rather than 2.

        Truncating both ends to the unit first turns one into the other, which
        is what this does.
        """
        return (
            f"TIMESTAMPDIFF({unit.upper()}, "
            f"{self._render_date_trunc(unit, start)}, "
            f"{self._render_date_trunc(unit, end)})"
        )

    def _render_extract(self, unit: str, value: Expr) -> str:
        """MySQL's ``EXTRACT(WEEK FROM x)`` is Sunday-based and answers 32 for
        2026-08-15, where the catalog documents ISO week 33. ``WEEK(x, 3)`` is
        the ISO numbering.
        """
        if unit == "week":
            return f"WEEK({self.compile_expr(value)}, 3)"
        return super()._render_extract(unit, value)

    def _render_trunc(self, args: list[Expr]) -> str:
        """MySQL spells it ``TRUNCATE`` and always requires the digit count,
        where the catalog's second argument is optional.
        """
        value = self.compile_expr(args[0])
        digits = self.compile_expr(args[1]) if len(args) > 1 else "0"
        return f"TRUNCATE({value}, {digits})"

    #: MySQL's DECIMAL has at most 30 digits after the point.
    _MAX_ROUND_DIGITS = 30

    #: MySQL rounds ties to even for DOUBLE and away from zero for DECIMAL, so
    #: it takes the add-half-and-truncate shape. A bare decimal literal already
    #: *is* a DECIMAL here, so the half needs no spelling of its own.
    _ROUND_TRUNCATE_FN = "TRUNCATE"

    def _render_div(self, args: list[Expr]) -> str:
        """MySQL's integer division is the ``DIV`` operator, which truncates
        toward zero (``-7 DIV 2`` is -3). Probe-verified.
        """
        return self._render_div_operator(args, "DIV")

    #: A product keeps both operands' places, up to 30, and their digits, up
    #: to 65; a ``SUM`` adds 22 digits more. Squares of ``DECIMAL(65)`` summed
    #: to a precision of 87, which no Arrow decimal holds and the driver could
    #: not read. 27 digits hold any BIGINT, and a value past them saturates at
    #: the cast, so its square passes the 38 digits a leg is refused beyond.
    _EXACT_SQUARE = ("DECIMAL(27, {scale})", 15)

    #: MySQL's ``STDDEV`` and ``VARIANCE`` are its *population* statistics,
    #: ``STDDEV_POP`` and ``VAR_POP`` under other names. Measured on 8.0: over
    #: 1, 2, 2, 3, 7, 4 they answered 1.95 and 3.81 where the sample statistics
    #: are 2.14 and 4.57, and 0 over one value, whose sample statistics are NULL.
    _STATISTIC_NAMES = {"STDDEV": "STDDEV_SAMP", "VARIANCE": "VAR_SAMP"}

    # Exact moments (Dialect._statistic_from_moments) in DECIMAL(65, 0): a sum
    # of squares under 10^63 units leaves room for the double it is tested
    # with, and covers the squares of any BIGINT a group of 10^25 rows holds.
    _MOMENTS_INTEGER = "DECIMAL(65, 0)"
    _MOMENTS_DECIMAL = "DECIMAL(65, {scale})"
    _MOMENTS_LIMIT = 63

    def exact_statistic(self, aggregate: FunctionCall, scales: tuple[int, ...]) -> Expr | None:
        """A variance or standard deviation from exact moments in ``DECIMAL(65, 0)``
        (:meth:`Dialect._statistic_from_moments`).

        MySQL's ``VAR_SAMP``, ``VAR_POP``, ``STDDEV_SAMP`` and ``STDDEV_POP``
        compute in doubles over integers and decimals alike, so a value past a
        double's 53 bits loses its last digits first: the variance of
        10^17 + 0..5 came back 0, and of the ``DECIMAL(18, 2)`` values
        9999999999999999.99 less 0..5 hundredths 0 too, and 0.00039 for
        99999999999999.99 less the same, whose variance is 0.00035, measured.
        MySQL has no covariance, correlation or regression.
        """
        if len(aggregate.args) != 1:
            return None
        return self._statistic_from_moments(aggregate, scales)

    def _compile_median(self, args: list[Expr]) -> str:
        """MySQL: the mean of the middle one or two values of the sorted group.

        MySQL has no median, ordered-set aggregate or array. ``GROUP_CONCAT``
        sorts the group's values into one string, and ``SUBSTRING_INDEX``
        picks the value at each middle position, read back as a DOUBLE: a
        fixed DECIMAL clipped the range a DOUBLE column holds (1e40 came back
        as about 1e35, 1e-40 as 0). An empty or all-NULL group concatenates
        to NULL. The string is cut at ``group_concat_max_len`` (1024 bytes by
        default), which :meth:`compile_select` lifts for the statement.
        """
        col_sql = self.compile_expr(args[0]) if args else "NULL"
        values = f"GROUP_CONCAT({col_sql} ORDER BY {col_sql} SEPARATOR ',')"

        def at(position: str) -> str:
            value = f"SUBSTRING_INDEX(SUBSTRING_INDEX({values}, ',', {position}), ',', -1)"
            return f"CAST({value} AS DOUBLE)"

        # Halved before adding, so two values near a DOUBLE's limit do not
        # overflow their sum; exact for a double, whose halving only moves the
        # exponent. Parenthesized as a whole: a derived metric's ``* 2`` or
        # ``100 -`` must apply to the sum, not to its second half.
        return (
            f"({at(f'FLOOR((COUNT({col_sql}) + 1) / 2)')} / 2"
            f" + {at(f'CEIL((COUNT({col_sql}) + 1) / 2)')} / 2)"
        )

    def _compile_percentile(self, name: str, args: list[Expr], fraction: Decimal) -> str:
        """MySQL: the percentile read from the sorted values, as the median is.

        Positions are worked out in integers from the fraction ``p / d``: the
        discrete one is the ``ceil(p * n / d)``-th value; the continuous one
        weighs the values around ``h = p * (n - 1) / d`` by its remainder,
        ``lower * (1 - w) + upper * w``, whose terms shrink rather than
        overflow. Both are DOUBLEs, read back from the concatenated string.
        """
        col_sql = self.compile_expr(args[0])
        numerator, denominator = self.percentile_ratio(fraction)
        values = f"GROUP_CONCAT({col_sql} ORDER BY {col_sql} SEPARATOR ',')"
        count = f"COUNT({col_sql})"

        def at(position: str) -> str:
            value = f"SUBSTRING_INDEX(SUBSTRING_INDEX({values}, ',', {position}), ',', -1)"
            return f"CAST({value} AS DOUBLE)"

        if name == "PERCENTILE_DISC":
            return at(f"({numerator} * {count} + {denominator - 1}) DIV {denominator}")
        scaled = f"{numerator} * ({count} - 1)"
        lower = at(f"{scaled} DIV {denominator} + 1")
        upper = at(f"({scaled} + {denominator - 1}) DIV {denominator} + 1")
        # As a DOUBLE: an integer quotient is a DECIMAL of four places by
        # default (``div_precision_increment``), which cuts 0.00001.
        weight = f"(CAST({scaled} MOD {denominator} AS DOUBLE) / {denominator})"
        return f"({lower} * (1 - {weight}) + {upper} * {weight})"

    #: How deep :meth:`compile_select` is in the statement; 0 outside it.
    _select_depth = 0

    def compile_select(self, node: Select) -> str:
        """The base SELECT, with ``group_concat_max_len`` lifted when it concatenates.

        ``GROUP_CONCAT`` (a median, a ``listagg``) silently cuts its result at
        1024 bytes by default: a median then reads the wrong position, a list
        loses its tail. ``SET_VAR`` lifts the limit for one statement, and only
        from the statement's outermost query block - probed: a hint in another
        CTE does not apply. So the statement's own SELECT, after its WITH,
        carries it.
        """
        if self._select_depth:
            return super().compile_select(node)
        self._select_depth += 1
        try:
            with_sql = self._compile_with(node)
            body = super().compile_select(replace(node, ctes=[]))
        finally:
            self._select_depth -= 1
        if "GROUP_CONCAT(" in with_sql or "GROUP_CONCAT(" in body:
            keyword = "SELECT DISTINCT" if node.distinct else "SELECT"
            body = f"{keyword} {_LIFT_GROUP_CONCAT_LIMIT}{body[len(keyword) :]}"
        return f"{with_sql}\n{body}" if with_sql else body

    def _compile_mode(self, args: list[Expr]) -> str:
        """MySQL does not support MODE aggregation at the dialect level."""
        raise UnsupportedAggregationError("mysql", "mode")

    def _compile_listagg(
        self,
        args: list[Expr],
        distinct: bool,
        order_by: list[OrderByItem],
        separator: str | None,
    ) -> str:
        """MySQL: GROUP_CONCAT([DISTINCT] col [ORDER BY ...] SEPARATOR sep)."""
        sep = separator if separator is not None else ","
        col_sql = self.compile_expr(args[0]) if args else "''"
        distinct_sql = "DISTINCT " if distinct else ""
        escaped_sep = self.quote_string_literal(sep)[1:-1]

        parts = [f"GROUP_CONCAT({distinct_sql}{col_sql}"]
        if order_by:
            ob = ", ".join(self.compile_order_by(o) for o in order_by)
            parts.append(f" ORDER BY {ob}")
        parts.append(f" SEPARATOR '{escaped_sep}')")

        return "".join(parts)

    def _compile_multi_field_count(self, args: list[Expr], distinct: bool) -> str:
        """MySQL: use CONCAT instead of || for multi-field COUNT."""
        parts = [f"CAST({self.compile_expr(a)} AS CHAR)" for a in args]
        concat = f"CONCAT({', '.join(parts)})"
        if distinct:
            return f"COUNT(DISTINCT {concat})"
        return f"COUNT({concat})"

    def current_date_sql(self) -> str:
        return "CURDATE()"

    def random_fraction_sql(self) -> str:
        return "RAND()"

    def date_add_sql(self, date_sql: str, unit: str, count: int) -> str:
        """MySQL: DATE_ADD(date, INTERVAL n unit) / DATE_SUB for negative."""
        if count < 0:
            return f"DATE_SUB({date_sql}, INTERVAL {abs(count)} {unit.upper()})"
        return f"DATE_ADD({date_sql}, INTERVAL {count} {unit.upper()})"

    def _render_date_trunc_sql(self, column_sql: str, grain: str) -> str:
        """The same truncation as the dimension grain, over SQL text.

        This one feeds the period-over-period spine, and it answered a bare
        ``DATE_FORMAT`` where the grain answered a cast one. Both halves of that
        mattered. MySQL's recursive CTE takes ``spine_date``'s type from its
        anchor row, which is the MIN of these buckets, so text there made the
        PoP time dimension a ``VARCHAR`` - measured on MySQL 8 over the emitted
        spine, ``varchar(10)`` before and ``date`` after, same values. And an
        unlisted grain fell through to ``DATE(...)``, which rounded an hourly
        bucket to midnight: an hourly PoP compared one bucket a day against a
        spine stepping by the hour, so every other row found no rows to join.

        Quarter, week and day stay as they are: they are date arithmetic
        already, and a day has no time of day to lose.
        """
        grain_map = {
            "quarter": (
                f"DATE_ADD(MAKEDATE(YEAR({column_sql}), 1), "
                f"INTERVAL (QUARTER({column_sql}) - 1) * 3 MONTH)"
            ),
            "week": f"DATE_SUB({column_sql}, INTERVAL WEEKDAY({column_sql}) DAY)",
            "day": f"DATE({column_sql})",
        }
        if grain in grain_map:
            return grain_map[grain]
        if grain in self._DATE_FORMAT_BY_UNIT:
            return self._format_truncation(column_sql, grain)
        return f"DATE({column_sql})"

    def render_date_spine_cte_sql(
        self, min_date: str, max_date: str, grain: str, offset: int, offset_grain: str
    ) -> str:
        prev = self.date_add_sql("spine_date", offset_grain, offset)
        unit = grain.upper()
        numbers = numbers_by_recursion(f"TIMESTAMPDIFF({unit}, {min_date}, {max_date})")
        return (
            f"SELECT spine_date,\n"
            f"       CASE WHEN {prev} >= {min_date}\n"
            f"            THEN {prev} END AS spine_date_prev\n"
            f"FROM (\n"
            f"  SELECT DATE_ADD({min_date}, INTERVAL n {unit}) AS spine_date\n"
            f"  FROM (\n{indent(numbers, '    ')}\n  ) AS nums\n"
            # Whole units: 0 from a year's start to a day in the year before.
            f"  WHERE {min_date} <= {max_date}\n"
            f") AS spine"
        )

    @classmethod
    def _binary_op_precedence(cls, op: str) -> int:
        """``IS DISTINCT FROM`` is written ``NOT (a <=> b)`` here, which binds
        as ``NOT`` does."""
        if op.upper() == "IS DISTINCT FROM":
            return cls._PREC_NOT
        return super()._binary_op_precedence(op)

    def _compile_binary_op(self, left: Expr, op: str, right: Expr) -> str:
        """MySQL has no ``IS [NOT] DISTINCT FROM``: ``<=>`` is its NULL-safe
        equality, and ``IS DISTINCT FROM`` that negated."""
        if op.upper() not in ("IS DISTINCT FROM", "IS NOT DISTINCT FROM"):
            return super()._compile_binary_op(left, op, right)
        left_sql = self.compile_expr(left, _parent_prec=self._PREC_CMP + 1)
        right_sql = self.compile_expr(right, _parent_prec=self._PREC_CMP + 1)
        same = f"{left_sql} <=> {right_sql}"
        return f"NOT ({same})" if op.upper() == "IS DISTINCT FROM" else same

    def compile_like_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """``LIKE`` that matches case, as on every other engine.

        MySQL compares text by the column's collation, and the default
        (``utf8mb4_0900_ai_ci``) ignores case and accents, so ``contains
        'smith'`` found ``Smith``. The pattern takes ``utf8mb4_bin``
        (:meth:`_binary`), which the comparison then follows: on a ``latin1``
        column too, which MySQL converts, where a ``COLLATE`` on the column is
        refused ('COLLATION utf8mb4_bin is not valid for CHARACTER SET
        latin1'). ``_`` still matches one character, and a backslash still
        escapes. ``ilike`` ignores case (:meth:`compile_ilike_match`).
        """
        col_sql = self.compile_expr(column, _parent_prec=self._PREC_CMP)
        pat_sql = self._binary(self.compile_expr(Literal.string(pattern)))
        op = "NOT LIKE" if negated else "LIKE"
        return f"{col_sql} {op} {pat_sql}{self._like_escape_sql()}"

    @staticmethod
    def _binary(text_sql: str) -> str:
        """*text_sql* in ``utf8mb4_bin``, converted to ``utf8mb4`` first: a
        literal is in the connection's character set, and a ``latin1`` or
        ``utf8mb3`` one takes no ``utf8mb4`` collation (error 1253)."""
        return f"CONVERT({text_sql} USING utf8mb4) COLLATE utf8mb4_bin"

    @staticmethod
    def _exact(text_sql: str) -> str:
        """*text_sql* for an equality that tells case, accents and trailing
        spaces apart: in ``utf8mb4_0900_bin``, converted as :meth:`_binary`.
        ``utf8mb4_bin`` pads with spaces (``PAD SPACE``), so ``'abc' = 'abc '``
        is true in it; ``utf8mb4_0900_bin`` (MySQL 8.0.17) does not. ``LIKE``
        matches character by character, padding nothing, so a pattern keeps
        :meth:`_binary`."""
        return f"CONVERT({text_sql} USING utf8mb4) COLLATE utf8mb4_0900_bin"

    def compile_ilike_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """MySQL has no ILIKE: compare ``LOWER`` of both sides, in ``utf8mb4_bin``.

        ``LOWER`` folds the case. The collation keeps the accents apart, as every
        other engine's ``ILIKE`` does: under the column's default
        (``utf8mb4_0900_ai_ci``), ``ilike '%é%'`` also found ``Cafe``.
        """
        col_sql = self.compile_expr(FunctionCall(name="LOWER", args=[column]))
        pat_sql = self._binary(f"LOWER({self.compile_expr(Literal.string(pattern))})")
        op = "NOT LIKE" if negated else "LIKE"
        return f"{col_sql} {op} {pat_sql}{self._like_escape_sql()}"

    def compile_regex_match(self, column: Expr, pattern: str, *, negated: bool) -> str:
        """``REGEXP_LIKE`` with the ``'c'`` match type: matching case, as every
        other engine's regex does. Without it MySQL takes the case rule of the
        text's collation, whose default ignores case, so ``regex 'SMITH'`` found
        ``smith``; accents it tells apart either way."""
        col_sql = self.compile_expr(column)
        pat_sql = self.compile_expr(Literal.string(pattern))
        negation = "NOT " if negated else ""
        return f"({negation}REGEXP_LIKE({col_sql}, {pat_sql}, 'c'))"

    def _render_iso_day_of_week(self, value: Expr) -> str:
        """MySQL's EXTRACT has no day of week; ``WEEKDAY`` is Monday 0."""
        return f"(WEEKDAY({self.compile_expr(value)}) + 1)"
