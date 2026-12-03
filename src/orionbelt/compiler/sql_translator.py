# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Natural-SQL → QueryObject translator.

Accepts BI-style SQL against a per-model virtual table and returns a
:class:`QueryObject` ready for :class:`CompilationPipeline.compile`. Pure
function — no I/O, no Flight imports, no FastAPI imports.

See ``design/PLAN_flight_natural_sql.md`` for the full design. Highlights:

* The model is exposed as **one virtual table** named ``<model_name>``.
  Columns of that table are the union of dimensions + measures + metrics.
* ``SELECT`` projects dim / measure / metric labels (case-insensitive).
* ``WHERE`` predicates on measures are auto-routed to ``HAVING``.
* ``GROUP BY`` is silently ignored (implicit from selected dimensions).
* Trailing ``WITH ROLLUP`` / ``WITH CUBE`` and ``GROUP BY ROLLUP/CUBE(...)``
  set ``query.grouping`` per ``design/PLAN_with_rollup.md``.
* Joins, CTEs, subqueries, ``UNION``, ``SELECT *``, and aggregate calls
  wrapped around a measure are rejected with ``UNSUPPORTED_SQL_FEATURE``.
"""

from __future__ import annotations

import decimal
import re
import struct
import uuid
from collections.abc import Callable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import sqlglot
import sqlglot.expressions as exp
from sqlglot.errors import ParseError, SqlglotError

from orionbelt.compiler.model_table import (
    expand_model_star,
    read_perspective,
    unqualify_perspective,
)
from orionbelt.compiler.perspectives import scoped_suggestions
from orionbelt.models.errors import REASON_NOT_SELECTED, SemanticError
from orionbelt.models.query import (
    FilterOperator,
    Grouping,
    NullsPosition,
    QueryFilter,
    QueryObject,
    QueryOrderBy,
    QuerySelect,
    SortDirection,
    Subquery,
)
from orionbelt.models.semantic import AggregationType, SemanticModel
from orionbelt.models.suggestions import dimension_names, measure_names, suggest_names

__all__ = ["SQLTranslationError", "translate_sql_to_query"]


# Match ``WITH ROLLUP`` / ``WITH CUBE`` in trailing-modifier position: either at
# end of statement (``;?`` then EOL) or right before ORDER BY / LIMIT / OFFSET /
# HAVING / FETCH. The lookahead keeps any trailing clauses intact so they can
# still be parsed by sqlglot.
#: OBSQL is read as Postgres SQL: it arrives over the Postgres wire, from BI
#: tools speaking Postgres, and from Dremio federating a Postgres source. The
#: dialect fixes what an unqualified ORDER BY means. sqlglot records the null
#: placement the *read* dialect implies, and its generic dialect treats NULLs
#: as smallest, so every plain ascending sort came through as NULLS FIRST.
#: Postgres puts NULLs last ascending and first descending, on every backend.
#: Any SQL regenerated here for a second translation must use it too, or an
#: explicit ``NULLS FIRST`` that is the generic default would be dropped.
_DIALECT = "postgres"

_TRAILING_CLAUSE = r"(?=\s*(?:;|$|ORDER\s+BY\b|LIMIT\b|OFFSET\b|HAVING\b|FETCH\b))"
_TRAILING_WITH_ROLLUP = re.compile(rf"\bWITH\s+ROLLUP\b{_TRAILING_CLAUSE}", re.IGNORECASE)
_TRAILING_WITH_CUBE = re.compile(rf"\bWITH\s+CUBE\b{_TRAILING_CLAUSE}", re.IGNORECASE)


# Map sqlglot aggregate subclasses to canonical aggregation names matching
# ``Measure.aggregation`` values in the OBML model. ``count_distinct`` is
# handled separately because it shares the ``Count`` class with plain COUNT
# but carries an ``exp.Distinct`` child.
_AGG_CLASS_TO_NAME: dict[type[exp.Expression], str] = {
    exp.Sum: "sum",
    exp.Count: "count",
    exp.Avg: "avg",
    exp.Min: "min",
    exp.Max: "max",
    exp.Median: "median",
}


# Wrapping aggregates that are idempotent over a single-value group — i.e.
# ``agg(x)`` returns ``x`` when applied to a singleton. Measures and metrics
# arrive at the SELECT loop already evaluated at the query's grain (one value
# per group), so any of these wraps is a provably-safe no-op shim. ``COUNT``
# and ``COUNT(DISTINCT ...)`` are NOT idempotent (they return cardinality)
# and remain restricted to the "wrap matches measure's declared aggregation"
# path.
_IDEMPOTENT_WRAPS: frozenset[str] = frozenset({"sum", "min", "max", "avg", "median"})


# Function names recognised as the explicit measure-marker syntax. ``MEASURE``
# is the Snowflake ``SEMANTIC_VIEW`` / Databricks metric-view convention;
# ``AGG`` and ``AGGREGATE`` are accepted as portable aliases for BI tools and
# users coming from Calcite-style proposals.
_MEASURE_MARKER_NAMES: frozenset[str] = frozenset({"MEASURE", "AGG", "AGGREGATE"})
# sqlglot 30.19 parses ``AGG(x)`` into its own node; earlier versions keep it a
# generic function like ``MEASURE(x)``. Both shapes must be read.
_AGG_NODE: type[exp.Expression] | None = getattr(exp, "Agg", None)


# Map SQL operators (sqlglot AST kinds) to QueryObject FilterOperator values.
_OP_MAP: dict[type[exp.Expression], FilterOperator] = {
    exp.EQ: FilterOperator.EQUALS,
    exp.NEQ: FilterOperator.NOT_EQUALS,
    exp.GT: FilterOperator.GT,
    exp.GTE: FilterOperator.GTE,
    exp.LT: FilterOperator.LT,
    exp.LTE: FilterOperator.LTE,
}


class SQLTranslationError(Exception):
    """Raised when the input SQL cannot be translated into a QueryObject.

    Carries a list of :class:`SemanticError` so the REST/Flight surface can
    return precise per-clause diagnostics (one error per offending
    SELECT/WHERE/ORDER BY item).

    ``partial_query`` holds what the statement asked for that did translate:
    its SELECT items and filters, for the gap log. It is never compiled.
    """

    def __init__(
        self, errors: list[SemanticError], partial_query: QueryObject | None = None
    ) -> None:
        if not errors:
            errors = [
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message="Unsupported SQL",
                )
            ]
        self.errors = errors
        self.partial_query = partial_query
        messages = "; ".join(e.as_text() for e in errors)
        super().__init__(messages)


def translate_sql_to_query(sql: str, model: SemanticModel) -> QueryObject:
    """Translate a SQL string against the model's virtual table to a QueryObject.

    Raises :class:`SQLTranslationError` with at least one diagnostic on
    failure. Diagnostics carry stable error codes documented in the OBSL
    reference (``UNKNOWN_SELECT_ITEM``, ``UNSUPPORTED_SQL_FEATURE``,
    ``UNKNOWN_ORDER_BY_FIELD``, ``INVALID_ORDER_BY_POSITION``).

    A statement reading a perspective's table (``FROM finance``, ``FROM
    <model>.finance``) is a query in that perspective: one naming anything
    outside it is refused when it compiles (``NOT_IN_PERSPECTIVE``), and the
    names an unknown one suggests are its own. Its ``SELECT *`` is every
    column of the perspective, and a column qualified by the table is its own.
    """
    # A trailing ``WITH ROLLUP`` / ``WITH CUBE`` is no SQL sqlglot reads: strip
    # it before anything parses the statement, and keep it for the query.
    sql, forced_grouping = _strip_trailing_grouping(sql)
    perspective = _from_perspective(sql, model)
    if perspective is not None:
        # As a BI tool writes it: every column (``SELECT *``), and columns
        # qualified by the table's name or alias.
        sql = unqualify_perspective(expand_model_star(sql, model) or sql, model)
    try:
        query = _translate_sql_to_query(sql, forced_grouping, model)
    except SQLTranslationError as exc:
        if perspective is None:
            raise
        partial = exc.partial_query
        raise SQLTranslationError(
            scoped_suggestions(exc.errors, model, perspective),
            partial_query=(
                None if partial is None else partial.model_copy(update={"perspective": perspective})
            ),
        ) from None
    return query if perspective is None else query.model_copy(update={"perspective": perspective})


def _from_perspective(sql: str, model: SemanticModel) -> str | None:
    """The perspective whose table *sql* (no trailing grouping modifier) reads, if any."""
    if not model.perspectives:
        return None
    try:
        ast = sqlglot.parse_one(sql, read=_DIALECT)
    except SqlglotError:
        return None  # the translation reports it
    return read_perspective(ast, model)


def _translate_sql_to_query(
    cleaned_sql: str, forced_grouping: Grouping | None, model: SemanticModel
) -> QueryObject:
    """*cleaned_sql*, its trailing ``WITH ROLLUP`` / ``WITH CUBE`` stripped into
    *forced_grouping* (:func:`_strip_trailing_grouping`), as a query."""
    errors: list[SemanticError] = []

    try:
        ast = sqlglot.parse_one(cleaned_sql, read=_DIALECT)
    except ParseError as exc:
        raise SQLTranslationError(
            [
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Could not parse SQL: {exc}",
                )
            ]
        ) from None
    ast = ast.transform(_unnegate).transform(_unwrap_literal_cast)

    if isinstance(ast, exp.Union):
        raise SQLTranslationError(
            [
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message="UNION / UNION ALL is not supported.",
                )
            ]
        )
    if not isinstance(ast, exp.Select):
        raise SQLTranslationError(
            [
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=(
                        f"Only single SELECT statements are supported; got {type(ast).__name__}."
                    ),
                )
            ]
        )

    _reject_unsupported_structure(ast, errors)

    # Build label lookup tables (case-insensitive). ``effective_measures``
    # includes synthesized ``<object>.count`` measures so a Semantic QL
    # ``SELECT "Sales.count" FROM m`` resolves like any declared measure.
    dim_labels = {label.lower(): label for label in model.dimensions}
    measure_labels = {label.lower(): label for label in model.effective_measures}
    metric_labels = {label.lower(): label for label in model.metrics}

    def classify(name: str) -> str | None:
        key = name.lower()
        if key in dim_labels:
            return "dim"
        if key in measure_labels or key in metric_labels:
            return "measure"
        return None

    def canonical(name: str) -> str:
        key = name.lower()
        if key in dim_labels:
            return dim_labels[key]
        if key in measure_labels:
            return measure_labels[key]
        if key in metric_labels:
            return metric_labels[key]
        return name

    # --- raw mode detection ---
    # If every SELECT item is a qualified "<DataObject>"."<column>"
    # reference, this is OBML raw mode: emit QuerySelect(fields=[...])
    # with no aggregation. The translator branches early — raw mode has
    # different semantics (no measures, no GROUP BY, no HAVING).
    raw_fields = _try_translate_raw_mode(ast, model)
    if raw_fields == "MIXED":
        raise SQLTranslationError(
            [
                SemanticError(
                    code="MIXED_RAW_AND_AGGREGATE_MODE",
                    message=(
                        "SELECT mixes qualified raw-mode columns "
                        '(`"DataObject"."column"`) with bare dim/measure labels. '
                        "Use one form consistently — either all raw or all semantic."
                    ),
                )
            ]
        )
    if isinstance(raw_fields, list):
        return _build_raw_mode_query(
            raw_fields,
            ast,
            model,
            errors,
            distinct_flag=bool(ast.args.get("distinct")),
            forced_grouping=forced_grouping,
        )

    # --- SELECT (aggregate mode) ---
    select_dims: list[str] = []
    select_measures: list[str] = []
    if ast.expressions and any(isinstance(e, exp.Star) for e in ast.expressions):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="SELECT * is not supported. List dimensions and measures explicitly.",
            )
        )
    for item in ast.expressions:
        if isinstance(item, exp.Star):
            continue  # already reported

        # Aggregate-wrap path: SUM("Total Sales"), COUNT(DISTINCT "X"), etc.
        # The wrapping aggregate is accepted only when it matches the
        # measure's declared aggregation; metrics reject any wrap because
        # they're already at the query grain (a derived expression has no
        # single outer aggregate that's correct).
        agg_wrap = _classify_aggregate_wrap(item)
        if agg_wrap is not None:
            agg_name, _is_distinct, inner = agg_wrap
            inner_label = _column_name(inner)
            if inner_label is None:
                if agg_name == "count" and isinstance(inner, exp.Star | exp.Literal):
                    errors.append(_row_count_refusal(item, model))
                    continue
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_SQL_FEATURE",
                        message=(f"Aggregate `{item.sql()}` must wrap a single measure label."),
                    )
                )
                continue
            kind = classify(inner_label)
            if kind is None:
                errors.append(
                    SemanticError(
                        code="UNKNOWN_SELECT_ITEM",
                        message=(f"`{inner_label}` is not a measure or metric of this model."),
                        suggestions=suggest_names(inner_label, measure_names(model)),
                        context={"item": inner_label},
                    )
                )
                continue
            if kind != "measure":
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_SQL_FEATURE",
                        message=(
                            f"Cannot apply aggregate `{agg_name.upper()}` to dimension "
                            f"`{inner_label}`. Reference the dimension directly."
                        ),
                        context={"field": inner_label, "wrap": agg_name},
                    )
                )
                continue
            canon = canonical(inner_label)
            # Determine if the inner is a measure or a metric for the
            # idempotence / matching-aggregation check. ``effective_measures``
            # so a wrap on a synthesized count is validated like a declared one.
            measure_obj = model.effective_measures.get(canon)
            metric_obj = model.metrics.get(canon)
            if metric_obj is not None:
                # Metrics have no declared aggregation — they're derived
                # expressions evaluated at the query's grain. Accept only
                # idempotent wraps (SUM/MIN/MAX/AVG/MEDIAN over a singleton
                # returns the singleton value); reject COUNT family which
                # would change cardinality semantics.
                if agg_name not in _IDEMPOTENT_WRAPS:
                    errors.append(
                        SemanticError(
                            code="UNSUPPORTED_SQL_FEATURE",
                            message=(
                                f"Metric `{canon}` is a derived expression already "
                                "evaluated at the query's grain — applying "
                                f"`{agg_name.upper()}(...)` would change its math. Use bare "
                                f'`"{canon}"`, `MEASURE("{canon}")`, or an idempotent '
                                "wrap (SUM/MIN/MAX/AVG/MEDIAN)."
                            ),
                            context={"metric": canon, "wrap": agg_name},
                        )
                    )
                    continue
                # Idempotent wrap on metric: strip it, emit the metric bare.
                select_measures.append(canon)
                continue
            if measure_obj is not None:
                declared = str(measure_obj.aggregation).lower()
                # Two acceptance paths, both yield the measure's declared
                # aggregation (the wrap is purely syntactic):
                #   1. Matching wrap   — ``COUNT(<count-declared measure>)``,
                #      ``SUM(<sum-declared measure>)``, …
                #   2. Idempotent wrap — any of SUM/MIN/MAX/AVG/MEDIAN over a
                #      per-grain measure value returns that value. Lets BI
                #      tools that go through Calcite (Dremio, Spark, Flink)
                #      satisfy "expression must be aggregated" with a uniform
                #      SUM(...) wrap without having to mirror each measure's
                #      declared aggregation.
                if declared != agg_name and agg_name not in _IDEMPOTENT_WRAPS:
                    errors.append(
                        SemanticError(
                            code="UNSUPPORTED_SQL_FEATURE",
                            message=(
                                f"Measure `{canon}` is declared as `{declared.upper()}` — "
                                f"applying `{agg_name.upper()}` would change its math. "
                                f'Use `{declared.upper()}("{canon}")`, bare `"{canon}"`, '
                                f'`MEASURE("{canon}")`, or an idempotent wrap '
                                "(SUM/MIN/MAX/AVG/MEDIAN)."
                            ),
                            context={
                                "measure": canon,
                                "declared": declared,
                                "wrap": agg_name,
                            },
                        )
                    )
                    continue
            select_measures.append(canon)
            continue

        name = _column_name(item)
        if name is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=(
                        "Only bare column references are supported in SELECT — got "
                        f"`{item.sql()}`. Wrap aggregates by referencing the measure label."
                    ),
                )
            )
            continue
        kind = classify(name)
        if kind == "dim":
            select_dims.append(canonical(name))
        elif kind == "measure":
            select_measures.append(canonical(name))
        else:
            errors.append(
                SemanticError(
                    code="UNKNOWN_SELECT_ITEM",
                    message=(f"`{name}` is not a dimension, measure, or metric of this model."),
                    suggestions=suggest_names(name, dimension_names(model) | measure_names(model)),
                    context={"item": name},
                )
            )

    # --- WHERE / HAVING routing ---
    where_filters: list[QueryFilter] = []
    having_filters: list[QueryFilter] = []
    # Default subject column for ``WHERE EXISTS (...)`` — the planner uses
    # it only to derive the outer data object for join resolution, so any
    # SELECT dim/measure works. Picking the first deterministic candidate.
    exists_subject: str | None = None
    if select_dims:
        exists_subject = select_dims[0]
    elif select_measures:
        exists_subject = select_measures[0]
    if ast.args.get("where") is not None:
        where_expr = ast.args["where"].this
        _split_predicates(
            where_expr,
            classify,
            canonical,
            where_filters,
            having_filters,
            errors,
            exists_subject=exists_subject,
        )

    if ast.args.get("having") is not None:
        having_expr = ast.args["having"].this
        _split_predicates(
            having_expr,
            classify,
            canonical,
            where_filters,
            having_filters,
            errors,
            force_having=True,
        )

    # --- GROUP BY: read grouping marker only ---
    group_node = ast.args.get("group")
    parsed_grouping = _detect_grouping(group_node)
    grouping_value: Grouping | None = parsed_grouping or forced_grouping

    # --- ORDER BY ---
    order_by: list[QueryOrderBy] = []
    aliases_in_select = [*select_dims, *select_measures]
    order_node = ast.args.get("order")
    if order_node is not None:
        for ob in order_node.expressions:
            item = _translate_order_by(ob, aliases_in_select, canonical, classify, errors)
            if item is not None:
                order_by.append(item)

    # --- LIMIT / OFFSET ---
    limit_value = _integer_clause(ast.args.get("limit"), "LIMIT", errors)
    offset_value = _integer_clause(ast.args.get("offset"), "OFFSET", errors)

    if errors:
        raise SQLTranslationError(
            errors,
            partial_query=QueryObject(
                select=QuerySelect(dimensions=list(select_dims), measures=list(select_measures)),
                where=list(where_filters),
                having=list(having_filters),
            ),
        )

    return QueryObject(
        select=QuerySelect(dimensions=list(select_dims), measures=list(select_measures)),
        where=list(where_filters),
        having=list(having_filters),
        order_by=order_by,
        limit=limit_value,
        offset=offset_value,
        grouping=grouping_value,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_sql_comments(sql: str) -> str:
    """Remove SQL comments in all three vendor-supported syntaxes.

    Recognised forms (collapsed across the 8 OBSL-supported dialects):

    * ``-- ...`` to end of line — universal (Postgres, MySQL, Snowflake,
      ClickHouse, DuckDB, Databricks, BigQuery, Dremio).
    * ``# ...`` to end of line — MySQL / MariaDB / BigQuery.
    * ``/* ... */`` block, may span multiple lines — universal.

    Comments inside string literals (``'...'``) and quoted identifiers
    (``"..."``) are preserved. Required at the entry of OBSQL handling
    because the trailing-modifier regexes (``WITH ROLLUP`` / ``WITH
    CUBE``) need to see what *actually* comes after the modifier — and
    a trailing ``-- ORDER BY ...`` (or ``# ...``) comment would
    otherwise hide the end-of-statement marker, causing the modifier
    to slip past the strip and break sqlglot parsing.

    Block comments are replaced with a single space so ``a/*x*/b``
    doesn't fuse into ``ab``.
    """
    if "--" not in sql and "/*" not in sql and "#" not in sql:
        return sql

    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Pass through quoted strings and quoted identifiers intact.
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                out.append(c)
                if c == quote:
                    # SQL doubled-quote escape: '' inside '...', "" inside "..."
                    if i + 1 < n and sql[i + 1] == quote:
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                # Backslash escape — accepted by MySQL/ClickHouse/BigQuery; harmless on others
                if c == "\\" and i + 1 < n:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                i += 1
            continue
        # Line comment ``-- ...`` (universal) or ``# ...`` (MySQL/BigQuery).
        is_line_comment = (ch == "-" and i + 1 < n and sql[i + 1] == "-") or ch == "#"
        if is_line_comment:
            i += 2 if ch == "-" else 1
            while i < n and sql[i] != "\n":
                i += 1
            # Keep the newline so downstream parsing still sees the boundary.
            continue
        # Block comment ``/* ... */`` — non-nesting per SQL standard; may
        # span multiple lines (the inner loop just walks past ``\n``).
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i < n - 1 and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_trailing_grouping(sql: str) -> tuple[str, Grouping | None]:
    """Detect and strip a bare trailing ``WITH ROLLUP`` / ``WITH CUBE``.

    The flight natural-SQL surface auto-injects GROUP BY, so users can write
    ``WITH ROLLUP``/``WITH CUBE`` directly after the WHERE clause (per the
    rollup plan §"Syntax"). sqlglot's parser requires a ``GROUP BY`` clause
    in front, so we strip the trailing form and translate it into the
    canonical grouping marker. ``GROUP BY ROLLUP(...)`` / ``GROUP BY ... WITH
    ROLLUP`` are also accepted (handled by sqlglot natively).

    Strips SQL comments first so a trailing ``-- comment`` after the
    modifier doesn't hide the end-of-statement marker the trailing
    regex looks for.
    """
    s = _strip_sql_comments(sql).rstrip()
    if _TRAILING_WITH_CUBE.search(s):
        return _TRAILING_WITH_CUBE.sub("", s).rstrip(), Grouping.CUBE
    if _TRAILING_WITH_ROLLUP.search(s):
        return _TRAILING_WITH_ROLLUP.sub("", s).rstrip(), Grouping.ROLLUP
    return s, None


def _detect_grouping(group_node: exp.Group | None) -> Grouping | None:
    """Map a sqlglot Group node into our Grouping enum, or None."""
    if group_node is None:
        return None
    # ``WITH ROLLUP`` / ``WITH CUBE`` land in the node's own args; from sqlglot
    # 30.19 ``ROLLUP(...)`` / ``CUBE(...)`` are listed among the grouping
    # expressions instead (earlier versions keep them in the args too).
    items = group_node.expressions
    if group_node.args.get("cube") or any(isinstance(e, exp.Cube) for e in items):
        return Grouping.CUBE
    if group_node.args.get("rollup") or any(isinstance(e, exp.Rollup) for e in items):
        return Grouping.ROLLUP
    return None


def _reject_unsupported_structure(ast: exp.Select, errors: list[SemanticError]) -> None:
    """Catch joins, CTEs, set ops, qualify clauses, windows. Mutates `errors`."""
    if ast.args.get("joins"):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "JOIN clauses are not supported. The semantic layer handles joins "
                    "automatically based on the selected dimensions and measures."
                ),
            )
        )
    if ast.args.get("with_") is not None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="WITH (CTE) clauses are not supported.",
            )
        )
    if ast.find(exp.Union):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="UNION / UNION ALL is not supported.",
            )
        )
    if ast.find(exp.Subquery):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="Subqueries are not supported.",
            )
        )
    if ast.find(exp.Window):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="Window functions are not supported in OrionBelt Semantic QL.",
            )
        )
    if ast.args.get("qualify") is not None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="QUALIFY clauses are not supported.",
            )
        )
    # Aggregate function calls outside the SELECT list (e.g. in WHERE / ORDER BY)
    # remain rejected — the SELECT loop has dedicated handling that matches
    # the wrapping aggregate against each measure's declared aggregation.
    # Tableau-style ``HAVING (COUNT(1) > 0)`` / ``HAVING COUNT(*) > 0``
    # tautologies are skipped — they're a BI-tool idiom for "return zero
    # rows when the table is empty" and we drop them at filter-routing
    # time, see :func:`_atom_to_query_filter`.
    select_aggs = {id(a) for a in ast.expressions if isinstance(a, exp.AggFunc)}
    select_aggs.update(
        id(a.this)
        for a in ast.expressions
        if isinstance(a, exp.Alias) and isinstance(a.this, exp.AggFunc)
    )
    having_aggs = {id(a) for a in _collect_count_tautology_aggs(ast.args.get("having"))}
    for agg in ast.find_all(exp.AggFunc):
        if id(agg) in select_aggs or id(agg) in having_aggs:
            continue
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    f"Aggregate call `{agg.sql()}` outside the SELECT list is not supported. "
                    "Reference the measure label directly."
                ),
            )
        )


def _collect_count_tautology_aggs(having_node: exp.Expression | None) -> list[exp.AggFunc]:
    """Return ``COUNT(*) / COUNT(1)`` aggregates inside a HAVING tautology.

    Tableau decorates aggregation queries with ``HAVING (COUNT(1) > 0)``
    to drop the synthetic row Postgres returns for an empty source —
    when there *is* data the predicate is always true, so we silently
    skip it. Returns the aggregate nodes so the caller can exclude them
    from the "aggregate outside SELECT list" rejection.
    """

    if having_node is None:
        return []
    expr = having_node.this if hasattr(having_node, "this") else having_node
    found: list[exp.AggFunc] = []
    for atom in _flatten_and(expr):
        agg = _match_count_tautology(atom)
        if agg is not None:
            found.append(agg)
    return found


def _flatten_and(expr: exp.Expr) -> list[exp.Expr]:
    """Like ``_walk_and`` but doesn't record errors — read-only."""

    if isinstance(expr, exp.And):
        return [*_flatten_and(expr.left), *_flatten_and(expr.right)]
    if isinstance(expr, exp.Paren):
        return _flatten_and(expr.this)
    return [expr]


def _match_count_tautology(atom: exp.Expr) -> exp.AggFunc | None:
    """Return the COUNT aggregate iff ``atom`` is a tautology like
    ``COUNT(*) > 0`` / ``COUNT(*) >= 1`` / ``COUNT(*) != 0`` — i.e.
    a comparison that's trivially true for every non-empty group.

    Tableau's connect-check emits ``HAVING COUNT(*) > 0`` on every
    aggregate viz; quietly dropping it lets the query reach the
    translator unchanged. Comparisons that are *not* tautological
    (``COUNT(*) < 5``, ``COUNT(*) = 0``, ``COUNT(*) > 10``) are real
    filters and must be preserved — silently dropping them would
    widen the result set with no error, which is exactly the kind of
    silently-wrong-number a semantic layer exists to prevent.
    """

    if not isinstance(atom, exp.Binary):
        return None
    left, right = atom.left, atom.right
    # Either side can be the COUNT; the other must be a literal.
    if isinstance(left, exp.Count) and isinstance(right, exp.Literal):
        if not _is_count_star_or_one(left):
            return None
        return left if _is_nonempty_group_tautology(atom, right, count_on="left") else None
    if isinstance(right, exp.Count) and isinstance(left, exp.Literal):
        if not _is_count_star_or_one(right):
            return None
        return right if _is_nonempty_group_tautology(atom, left, count_on="right") else None
    return None


def _is_nonempty_group_tautology(
    atom: exp.Binary,
    literal: exp.Literal,
    *,
    count_on: str,
) -> bool:
    """True when the comparison is trivially satisfied on any non-empty group.

    For COUNT(*) on the left: ``COUNT(*) > 0``, ``COUNT(*) >= 1``,
    ``COUNT(*) != 0``, ``COUNT(*) <> 0`` are tautologies.
    For COUNT(*) on the right the operands flip:
    ``0 < COUNT(*)``, ``1 <= COUNT(*)``, ``0 != COUNT(*)``,
    ``0 <> COUNT(*)``.
    Anything else (``COUNT(*) < 5``, ``COUNT(*) = 0``, ``COUNT(*) > 10``)
    is a real filter and must be preserved.
    """

    try:
        n = int(str(literal.this))
    except (TypeError, ValueError):
        return False

    # Normalize so we always reason as "COUNT(*) op n".
    if count_on == "right":
        # left = literal, right = COUNT; swap operator to its mirror.
        op_node_for_count_left = _MIRROR_OPS.get(type(atom))
        if op_node_for_count_left is None:
            return False
        op_type = op_node_for_count_left
    else:
        op_type = type(atom)

    if op_type is exp.GT and n == 0:
        return True
    if op_type is exp.GTE and n in (0, 1):
        return True
    return bool(op_type is exp.NEQ and n == 0)


# sqlglot expression types for comparison operators; used to mirror an
# operator when the COUNT(*) appears on the right of the comparison.
_MIRROR_OPS: dict[type[exp.Expr], type[exp.Expr]] = {
    exp.GT: exp.LT,
    exp.GTE: exp.LTE,
    exp.LT: exp.GT,
    exp.LTE: exp.GTE,
    exp.EQ: exp.EQ,
    exp.NEQ: exp.NEQ,
}


def _is_count_star_or_one(count: exp.Count) -> bool:
    """``COUNT(*)`` and ``COUNT(1)`` count every row; treat them the same."""

    inner = count.this
    if isinstance(inner, exp.Star):
        return True
    return isinstance(inner, exp.Literal) and str(inner.this) in {"1", "*"}


def _column_name(node: exp.Expression) -> str | None:
    """Extract the column / identifier name from a SELECT or ORDER BY item.

    Returns ``None`` when the node is not a bare column reference (an
    expression, function call, literal, alias, etc.).

    Also unwraps ``MEASURE(<label>)`` — the explicit measure-marker syntax
    used by Snowflake ``SEMANTIC_VIEW`` and Databricks metric views. Inside
    OBSL's natural-SQL surface ``MEASURE("Total Sales")`` is equivalent to
    bare ``"Total Sales"``: the wrapping is a hint to humans and BI tools
    that "this column is already an aggregate".

    ``AGG(<label>)`` and ``AGGREGATE(<label>)`` are accepted as portable
    aliases — same semantics as ``MEASURE()``.
    """
    if isinstance(node, exp.Alias):
        return _column_name(node.this)
    if isinstance(node, exp.Column):
        return str(node.name)
    if isinstance(node, exp.Identifier):
        return str(node.this)
    if isinstance(node, exp.Cast | exp.TryCast):
        # CAST(<col> AS <type>) is a type coercion the BI tool added —
        # Tableau wraps every dimension in CAST(... AS TEXT). The
        # underlying column is what we resolve; the cast itself is a
        # no-op in the semantic layer because dimensions already have
        # their declared dataType.
        return _column_name(node.this)
    if (
        isinstance(node, exp.Anonymous)
        and str(node.name).upper() in _MEASURE_MARKER_NAMES
        and len(node.expressions) == 1
    ):
        # MEASURE(<label>) / AGG(<label>) / AGGREGATE(<label>) — single arg,
        # must be a bare identifier / column.
        return _column_name(node.expressions[0])
    if _AGG_NODE is not None and isinstance(node, _AGG_NODE):
        return _column_name(node.this)
    return None


def _try_translate_raw_mode(ast: exp.Select, model: SemanticModel) -> list[str] | str | None:
    """Detect OBML raw-mode SELECT by qualified column refs.

    Returns:

    * ``list[str]`` of ``"DataObject.column"`` strings — every SELECT item
      is a qualified ``<table>.<column>`` reference whose ``<table>``
      matches a known data object. Translator emits
      ``QuerySelect.fields`` for this list.
    * ``"MIXED"`` — at least one qualified raw-mode column *and* at least
      one bare dim/measure/metric label. Caller raises
      ``MIXED_RAW_AND_AGGREGATE_MODE``.
    * ``None`` — no raw-mode columns detected; caller proceeds with the
      aggregate-mode path.

    Detection rule: a SELECT item is "raw-mode-shaped" iff it's an
    ``exp.Column`` (or aliased Column) with a non-empty ``.table`` part
    that matches a known data-object name or label, **and** the bare
    column name is NOT a known dim/measure/metric (those win
    aggregate-mode classification).
    """
    if not hasattr(model, "data_objects") or not model.data_objects:
        return None

    known_objects: set[str] = set()
    for obj_name, obj in model.data_objects.items():
        known_objects.add(obj_name.lower())
        label = getattr(obj, "name", obj_name) or obj_name
        known_objects.add(str(label).lower())

    bare_aggregate_labels: set[str] = set()
    for label in model.dimensions:
        bare_aggregate_labels.add(label.lower())
    for label in model.measures:
        bare_aggregate_labels.add(label.lower())
    for label in model.metrics:
        bare_aggregate_labels.add(label.lower())

    raw_count = 0
    aggregate_count = 0
    raw_refs: list[str] = []

    for item in ast.expressions:
        if isinstance(item, exp.Star):
            return None  # SELECT * — caller's aggregate-mode path rejects it
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(inner, exp.Column) and inner.table:
            table_lc = inner.table.lower()
            if table_lc in known_objects:
                # Find the canonical (case-preserved) data-object label.
                canonical_obj = None
                for obj_name, obj in model.data_objects.items():
                    label = getattr(obj, "name", obj_name) or obj_name
                    if obj_name.lower() == table_lc or str(label).lower() == table_lc:
                        canonical_obj = str(label) if label else obj_name
                        break
                if canonical_obj is None:
                    canonical_obj = inner.table
                raw_refs.append(f"{canonical_obj}.{inner.name}")
                raw_count += 1
                continue
        # Anything else — check whether it's a bare aggregate-mode label.
        if (
            isinstance(inner, exp.Column)
            and not inner.table
            and inner.name.lower() in bare_aggregate_labels
        ):
            aggregate_count += 1
            continue
        # MEASURE() / AGG() / AGGREGATE() / aggregate wrap / metric reference
        # — all aggregate-mode.
        if (
            isinstance(inner, exp.Anonymous)
            and str(getattr(inner, "name", "")).upper() in _MEASURE_MARKER_NAMES
        ):
            aggregate_count += 1
            continue
        if isinstance(inner, exp.AggFunc):
            aggregate_count += 1
            continue
        # Unknown shape — let aggregate-mode path surface a precise error
        return None

    if raw_count == 0:
        return None
    if aggregate_count > 0:
        return "MIXED"
    return raw_refs


def _build_raw_mode_query(
    raw_refs: list[str],
    ast: exp.Select,
    model: SemanticModel,
    errors: list[SemanticError],
    *,
    distinct_flag: bool,
    forced_grouping: Grouping | None = None,
) -> QueryObject:
    """Translate a raw-mode SELECT (qualified columns) to a QueryObject.

    Raw mode has different semantics than aggregate mode:

    * WHERE accepts qualified ``DataObject.column`` predicates (no measure
      routing, no HAVING).
    * HAVING is rejected (raw mode has no aggregates).
    * GROUP BY is rejected (raw mode emits detail rows).
    * Trailing ``WITH ROLLUP`` / ``WITH CUBE`` is rejected (no grouping).
    * ORDER BY accepts the qualified column refs that appear in SELECT.
    * ``DISTINCT`` is honoured via :class:`QuerySelect.distinct`.

    The resulting ``QueryObject`` flows through
    :class:`CompilationPipeline` exactly as if posted to
    ``/query/execute`` with ``select.fields``.
    """
    # HAVING is illegal in raw mode
    if ast.args.get("having") is not None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "HAVING is not allowed in raw-mode OBSQL — there are no aggregates "
                    "to filter on. Use WHERE on the qualified column."
                ),
            )
        )

    # WHERE — translate qualified predicates into QueryFilter on the
    # `<DataObject>.<column>` field string (compiler accepts this form).
    where_filters: list[QueryFilter] = []
    if ast.args.get("where") is not None:
        where_expr = ast.args["where"].this
        for atom in _walk_and(where_expr, errors):
            f = _atom_to_raw_filter(atom, model, errors)
            if f is not None:
                where_filters.append(f)

    # ORDER BY — accept qualified columns or alias position
    order_by: list[QueryOrderBy] = []
    order_node = ast.args.get("order")
    if order_node is not None:
        for ob in order_node.expressions:
            inner = ob.this
            desc = ob.args.get("desc", False)
            if isinstance(inner, exp.Literal) and inner.is_int:
                pos = int(inner.this)
                if pos < 1 or pos > len(raw_refs):
                    errors.append(
                        SemanticError(
                            code="INVALID_ORDER_BY_POSITION",
                            message=(
                                f"ORDER BY position {pos} is out of range (1-{len(raw_refs)})."
                            ),
                            context={"position": pos},
                        )
                    )
                    continue
                order_by.append(
                    QueryOrderBy(
                        field=raw_refs[pos - 1],
                        direction=SortDirection.DESC if desc else SortDirection.ASC,
                    )
                )
                continue
            if isinstance(inner, exp.Column) and inner.table:
                ref = f"{inner.table}.{inner.name}"
                if ref not in raw_refs:
                    errors.append(
                        SemanticError(
                            code="UNKNOWN_ORDER_BY_FIELD",
                            message=(f"ORDER BY field `{ref}` is not in the SELECT list."),
                            context={"field": ref, "reason": REASON_NOT_SELECTED},
                        )
                    )
                    continue
                order_by.append(
                    QueryOrderBy(
                        field=ref,
                        direction=SortDirection.DESC if desc else SortDirection.ASC,
                    )
                )
                continue
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=(
                        f"ORDER BY in raw-mode OBSQL supports qualified columns or "
                        f"1-based positions only — got `{inner.sql()}`."
                    ),
                )
            )

    # LIMIT / OFFSET
    limit_value = _integer_clause(ast.args.get("limit"), "LIMIT", errors)
    offset_value = _integer_clause(ast.args.get("offset"), "OFFSET", errors)

    # GROUP BY / WITH ROLLUP — illegal in raw mode
    if ast.args.get("group") is not None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "GROUP BY is not allowed in raw-mode OBSQL — raw mode returns "
                    "detail rows, not aggregates."
                ),
            )
        )
    # Trailing ``WITH ROLLUP`` / ``WITH CUBE`` is stripped pre-parse by
    # ``_strip_trailing_grouping``, so ``ast.args.get("group")`` is None
    # even when the user wrote one. Without this explicit check the
    # grouping clause was silently dropped — the user asked for super-
    # aggregate rows over a detail-row query, which is meaningless. Be
    # symmetric with the GROUP BY rejection above.
    if forced_grouping is not None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    f"WITH {forced_grouping.value.upper()} is not allowed in raw-mode "
                    f"OBSQL — raw mode returns detail rows, not aggregates."
                ),
            )
        )

    if errors:
        raise SQLTranslationError(
            errors,
            partial_query=QueryObject(
                select=QuerySelect(fields=list(raw_refs)), where=list(where_filters)
            ),
        )

    return QueryObject(
        select=QuerySelect(fields=list(raw_refs), distinct=distinct_flag),
        where=list(where_filters),
        order_by=order_by,
        limit=limit_value,
        offset=offset_value,
    )


def _atom_to_raw_filter(
    atom: exp.Expr,
    model: SemanticModel,  # noqa: ARG001 — reserved for future column-existence checks
    errors: list[SemanticError],
) -> QueryFilter | None:
    """Translate one raw-mode predicate atom.

    Raw mode predicates target qualified ``<DataObject>.<column>``
    references. The compiler-level filter validator accepts this exact
    form (see ``compiler/raw.py``), so the translator simply propagates
    it through.
    """

    def _qualified_field(node: exp.Expression) -> str | None:
        if isinstance(node, exp.Column) and node.table:
            return f"{node.table}.{node.name}"
        return None

    predicate, negated = _split_not(atom)

    # IN / NOT IN
    if isinstance(predicate, exp.In):
        field = _qualified_field(predicate.this)
        if field is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported raw-mode predicate `{atom.sql()}`.",
                )
            )
            return None
        values = _in_values(predicate, errors)
        if values is None:
            return None
        in_op = FilterOperator.NOT_IN_LIST if negated else FilterOperator.IN_LIST
        return QueryFilter(field=field, op=in_op, value=values)

    if isinstance(predicate, exp.Between):
        field = _qualified_field(predicate.this)
        if field is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported raw-mode predicate `{atom.sql()}`.",
                )
            )
            return None
        bounds = _between_bounds(predicate, errors)
        if bounds is None:
            return None
        between_op = FilterOperator.NOT_BETWEEN if negated else FilterOperator.BETWEEN
        return QueryFilter(field=field, op=between_op, value=bounds)

    if isinstance(atom, exp.Is):
        field = _qualified_field(atom.this)
        if field is None or not isinstance(atom.expression, exp.Null):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported raw-mode IS predicate `{atom.sql()}`.",
                )
            )
            return None
        return QueryFilter(field=field, op=FilterOperator.IS_NULL)

    if isinstance(predicate, exp.Like | exp.ILike):
        like_op = _like_operator(predicate, negated)
        field = _qualified_field(predicate.this)
        pattern = _literal_value(predicate.expression)
        if field is None or pattern is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported raw-mode LIKE predicate `{atom.sql()}`.",
                )
            )
            return None
        return QueryFilter(field=field, op=like_op, value=pattern)

    for op_type, op_value in _OP_MAP.items():
        if isinstance(atom, op_type):
            field = _qualified_field(atom.this)
            value = _literal_value(atom.expression)
            if field is None or value is None:
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_SQL_FEATURE",
                        message=(
                            f"Raw-mode predicate `{atom.sql()}` must have the shape "
                            '`"DataObject"."column" op literal`.'
                        ),
                    )
                )
                return None
            return QueryFilter(field=field, op=op_value, value=value)

    errors.append(
        SemanticError(
            code="UNSUPPORTED_SQL_FEATURE",
            message=f"Unsupported raw-mode predicate `{atom.sql()}`.",
        )
    )
    return None


def _row_count_refusal(item: exp.Expression, model: SemanticModel) -> SemanticError:
    """The refusal for ``COUNT(*)`` / ``COUNT(1)``, naming the model's counts.

    A row count over a semantic model has no answer: its rows are whatever
    grain the query picks, so "how many" is only meaningful as a measure that
    says what it counts. The model has those, declared or synthesized.
    """
    counts = [
        name
        for name, measure in model.effective_measures.items()
        if measure.aggregation in (AggregationType.COUNT, AggregationType.COUNT_DISTINCT)
    ]
    hint = (
        "Use a count measure: " + ", ".join(f'"{name}"' for name in counts) + "."
        if counts
        else "Declare a count measure for what should be counted."
    )
    return SemanticError(
        code="UNSUPPORTED_SQL_FEATURE",
        message=(
            f"`{item.sql()}` counts rows, and a semantic model has no fixed rows to count. " + hint
        ),
    )


def _classify_aggregate_wrap(
    node: exp.Expression,
) -> tuple[str, bool, exp.Expression] | None:
    """Detect an aggregate-function wrap and return its kind + inner expression.

    Returns ``(agg_name, is_distinct, inner_node)`` where ``agg_name`` is the
    canonical OBML aggregation value (``"sum"``, ``"count"``, ``"avg"``,
    ``"min"``, ``"max"``, ``"median"``, or ``"count_distinct"``). Returns
    ``None`` when the node is not a recognised aggregate.

    Examples::

        SUM("Sales")             → ("sum", False, Column("Sales"))
        COUNT(DISTINCT "x")      → ("count_distinct", True, Column("x"))
        AVG("Sales")             → ("avg", False, Column("Sales"))
    """
    if isinstance(node, exp.Alias):
        return _classify_aggregate_wrap(node.this)
    agg_name = _AGG_CLASS_TO_NAME.get(type(node))
    if agg_name is None:
        return None
    inner = node.this
    is_distinct = False
    if isinstance(inner, exp.Distinct):
        if not inner.expressions:
            return None
        inner = inner.expressions[0]
        is_distinct = True
        if agg_name == "count":
            agg_name = "count_distinct"
    return agg_name, is_distinct, inner


def _split_predicates(
    expr: exp.Expression,
    classify: Callable[[str], str | None],
    canonical: Callable[[str], str],
    where_filters: list[QueryFilter],
    having_filters: list[QueryFilter],
    errors: list[SemanticError],
    *,
    force_having: bool = False,
    exists_subject: str | None = None,
) -> None:
    """Split an AND-chain of predicates and route each to WHERE or HAVING.

    Top-level ``OR`` and nested groups are rejected as
    ``UNSUPPORTED_SQL_FEATURE`` for now — the semantic-SQL surface keeps
    the predicate shape flat (one column op value per item). Future work
    can lift this restriction by emitting :class:`QueryFilterGroup`.

    ``exists_subject`` is the canonical name of the outer SELECT's first
    dim / measure — used by ``EXISTS (SELECT 1 FROM target)`` predicates
    as the subject column for the planner's join walk.
    """
    for atom in _walk_and(expr, errors):
        if force_having and _match_count_tautology(atom) is not None:
            # ``HAVING COUNT(*) > 0`` / ``COUNT(1) > 0`` — Tableau idiom,
            # silently drop. See :func:`_match_count_tautology`.
            continue
        target = _atom_to_query_filter(
            atom, classify, canonical, errors, exists_subject=exists_subject
        )
        if target is None:
            continue
        item, is_measure = target
        if force_having or is_measure:
            having_filters.append(item)
        else:
            where_filters.append(item)


def _walk_and(expr: exp.Expr, errors: list[SemanticError]) -> list[exp.Expr]:
    """Flatten an AND tree into a list of atomic predicates."""
    if isinstance(expr, exp.And):
        return [
            *_walk_and(expr.left, errors),
            *_walk_and(expr.right, errors),
        ]
    if isinstance(expr, exp.Or):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "Top-level OR predicates are not supported. Use multiple equality "
                    "filters or rewrite as IN (...)."
                ),
            )
        )
        return []
    if isinstance(expr, exp.Paren):
        return _walk_and(expr.this, errors)
    return [expr]


def _atom_to_query_filter(
    atom: exp.Expr,
    classify: Callable[[str], str | None],
    canonical: Callable[[str], str],
    errors: list[SemanticError],
    *,
    exists_subject: str | None = None,
) -> tuple[QueryFilter, bool] | None:
    """Translate one predicate atom into a (QueryFilter, is_measure) pair."""
    # EXISTS / NOT EXISTS — correlated subquery filter.
    # Accepts ``[NOT] EXISTS (SELECT 1 FROM <DataObject> [WHERE <preds>])``.
    # The outer-row subject column is derived from the SELECT's first
    # dim / measure (``exists_subject``) — the planner uses it only to
    # locate the outer data object for join resolution. Inner WHERE
    # predicates become ``Subquery.filter`` items whose ``field`` is a bare
    # name — a column of the target, or a dimension the planner resolves
    # against the target's joins.
    if isinstance(atom, exp.Exists) or (
        isinstance(atom, exp.Not) and isinstance(atom.this, exp.Exists)
    ):
        negated = isinstance(atom, exp.Not)
        exists_node: exp.Exists = atom.this if negated else atom  # type: ignore[assignment]
        return _translate_exists(
            exists_node, negated=negated, exists_subject=exists_subject, errors=errors
        )

    predicate, negated = _split_not(atom)

    # IN / NOT IN
    if isinstance(predicate, exp.In):
        name = _column_name(predicate.this)
        if name is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported left-hand side in `{atom.sql()}`.",
                )
            )
            return None
        kind = classify(name)
        if kind is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"`{name}` is not a dimension, measure, or metric of this model.",
                    context={"field": name},
                )
            )
            return None
        op = FilterOperator.NOT_IN_LIST if negated else FilterOperator.IN_LIST
        values = _in_values(predicate, errors)
        if values is None:
            return None
        return (
            QueryFilter(field=canonical(name), op=op, value=values),
            kind == "measure",
        )

    # IS NULL / IS NOT NULL
    if isinstance(atom, exp.Is):
        name = _column_name(atom.this)
        if name is None or not isinstance(atom.expression, exp.Null):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported IS predicate `{atom.sql()}`.",
                )
            )
            return None
        kind = classify(name)
        if kind is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"`{name}` is not a known field.",
                    context={"field": name},
                )
            )
            return None
        return (
            QueryFilter(field=canonical(name), op=FilterOperator.IS_NULL),
            kind == "measure",
        )
    if isinstance(atom, exp.Not) and isinstance(atom.this, exp.Is):
        # NOT (x IS NULL) → IS NOT NULL
        inner = atom.this
        name = _column_name(inner.this)
        if name is None or not isinstance(inner.expression, exp.Null):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported NOT predicate `{atom.sql()}`.",
                )
            )
            return None
        kind = classify(name)
        if kind is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"`{name}` is not a known field.",
                    context={"field": name},
                )
            )
            return None
        return (
            QueryFilter(field=canonical(name), op=FilterOperator.IS_NOT_NULL),
            kind == "measure",
        )

    # BETWEEN / NOT BETWEEN
    if isinstance(predicate, exp.Between):
        name = _column_name(predicate.this)
        if name is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported left-hand side in `{atom.sql()}`.",
                )
            )
            return None
        bounds = _between_bounds(predicate, errors)
        if bounds is None:
            return None
        kind = classify(name)
        if kind is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"`{name}` is not a known field.",
                    context={"field": name},
                )
            )
            return None
        between_op = FilterOperator.NOT_BETWEEN if negated else FilterOperator.BETWEEN
        return (
            QueryFilter(field=canonical(name), op=between_op, value=bounds),
            kind == "measure",
        )

    # LIKE / NOT LIKE
    if isinstance(predicate, exp.Like | exp.ILike):
        like_op = _like_operator(predicate, negated)
        name = _column_name(predicate.this)
        pattern = _literal_value(predicate.expression)
        if name is None or pattern is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported LIKE predicate `{atom.sql()}`.",
                )
            )
            return None
        kind = classify(name)
        if kind is None:
            errors.append(
                SemanticError(
                    code="UNKNOWN_FILTER_FIELD",
                    message=f"`{name}` is not a known field.",
                    context={"field": name},
                )
            )
            return None
        return (
            QueryFilter(field=canonical(name), op=like_op, value=pattern),
            kind == "measure",
        )

    # Comparison ops
    for op_type, op_value in _OP_MAP.items():
        if isinstance(atom, op_type):
            name = _column_name(atom.this)
            value = _literal_value(atom.expression)
            if name is None or value is None:
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_SQL_FEATURE",
                        message=(
                            f"Unsupported predicate `{atom.sql()}`. Only `column op literal` "
                            "shapes are accepted."
                        ),
                    )
                )
                return None
            kind = classify(name)
            if kind is None:
                errors.append(
                    SemanticError(
                        code="UNKNOWN_FILTER_FIELD",
                        message=f"`{name}` is not a known field.",
                        context={"field": name},
                    )
                )
                return None
            return (
                QueryFilter(field=canonical(name), op=op_value, value=value),
                kind == "measure",
            )

    errors.append(
        SemanticError(
            code="UNSUPPORTED_SQL_FEATURE",
            message=f"Unsupported predicate `{atom.sql()}`.",
        )
    )
    return None


def _translate_exists(
    exists_node: exp.Exists,
    *,
    negated: bool,
    exists_subject: str | None,
    errors: list[SemanticError],
) -> tuple[QueryFilter, bool] | None:
    """Translate ``EXISTS (SELECT 1 FROM <target> [WHERE <preds>])``.

    Inner ``SELECT`` is consumed for two things only:

    * ``FROM <target>`` — names the target data object (single source).
    * ``WHERE <preds>`` — optional predicates; become ``Subquery.filter``
      items. Each names the target's own column or a dimension, which the
      planner resolves against the target's joins and joins into the
      ``EXISTS`` body when it lives one or more hops away.

    ``SELECT`` list, ``GROUP BY``, ``ORDER BY``, ``LIMIT``, and joins on
    the inner query are rejected — the planner derives the correlation
    predicates from the model's existing joins, so the inner shape is
    intentionally constrained.
    """
    if exists_subject is None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "EXISTS / NOT EXISTS requires at least one dimension or measure "
                    "in SELECT — the planner needs an outer subject column to walk "
                    "joins from."
                ),
            )
        )
        return None
    inner = exists_node.this
    if not isinstance(inner, exp.Select):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="EXISTS body must be a SELECT statement.",
            )
        )
        return None
    # Reject inner-side features the planner won't model.
    rejected_arg_names = ("group", "order", "limit", "joins", "having")
    for arg_name in rejected_arg_names:
        if inner.args.get(arg_name):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=(
                        f"EXISTS subquery cannot use `{arg_name.upper()}` — only "
                        "FROM and optional WHERE are accepted."
                    ),
                )
            )
            return None
    from_node = inner.args.get("from_")
    if from_node is None or not isinstance(from_node.this, exp.Table):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    "EXISTS subquery must read a single data object via "
                    "`FROM <DataObject>` (no aliases, no joins, no subqueries)."
                ),
            )
        )
        return None
    target_table = from_node.this
    target_name = target_table.name
    if not target_name:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="EXISTS subquery FROM is missing a data object name.",
            )
        )
        return None
    # Optional WHERE → Subquery.filter
    sub_filters: list[QueryFilter] = []
    inner_where = inner.args.get("where")
    if inner_where is not None:
        for sub_atom in _walk_and(inner_where.this, errors):
            sf = _atom_to_subquery_filter(sub_atom, errors)
            if sf is not None:
                sub_filters.append(sf)
    op = FilterOperator.NONEXISTS if negated else FilterOperator.EXISTS
    return (
        QueryFilter(
            field=exists_subject,
            op=op,
            subquery=Subquery(data_object=target_name, filter=sub_filters),
        ),
        False,  # never a measure-side filter — EXISTS is row-level
    )


def _atom_to_subquery_filter(atom: exp.Expr, errors: list[SemanticError]) -> QueryFilter | None:
    """Translate a single predicate inside an EXISTS subquery body.

    ``field`` is interpreted as a bare column name on the target data
    object — no model lookup, no canonical mapping. Supports the same
    operator surface as outer predicates minus nested EXISTS, which a
    bare column name cannot correlate to the body around it.
    """
    if isinstance(atom, exp.Exists) or (
        isinstance(atom, exp.Not) and isinstance(atom.this, exp.Exists)
    ):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message="Nested EXISTS inside an EXISTS body is not supported.",
            )
        )
        return None
    predicate, negated = _split_not(atom)
    if isinstance(predicate, exp.In):
        name = _column_name(predicate.this)
        if name is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported left-hand side in subquery `{atom.sql()}`.",
                )
            )
            return None
        values = _in_values(predicate, errors)
        if values is None:
            return None
        in_op = FilterOperator.NOT_IN_LIST if negated else FilterOperator.IN_LIST
        return QueryFilter(field=name, op=in_op, value=values)
    if isinstance(predicate, exp.Between):
        name = _column_name(predicate.this)
        if name is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported left-hand side in subquery `{atom.sql()}`.",
                )
            )
            return None
        bounds = _between_bounds(predicate, errors)
        if bounds is None:
            return None
        between_op = FilterOperator.NOT_BETWEEN if negated else FilterOperator.BETWEEN
        return QueryFilter(field=name, op=between_op, value=bounds)
    if isinstance(atom, exp.Is):
        name = _column_name(atom.this)
        if name is None or not isinstance(atom.expression, exp.Null):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported IS predicate in subquery `{atom.sql()}`.",
                )
            )
            return None
        return QueryFilter(field=name, op=FilterOperator.IS_NULL)
    if isinstance(atom, exp.Not) and isinstance(atom.this, exp.Is):
        inner_is = atom.this
        name = _column_name(inner_is.this)
        if name is None or not isinstance(inner_is.expression, exp.Null):
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported NOT predicate in subquery `{atom.sql()}`.",
                )
            )
            return None
        return QueryFilter(field=name, op=FilterOperator.IS_NOT_NULL)
    if isinstance(predicate, exp.Like | exp.ILike):
        like_op = _like_operator(predicate, negated)
        name = _column_name(predicate.this)
        pattern = _literal_value(predicate.expression)
        if name is None or pattern is None:
            errors.append(
                SemanticError(
                    code="UNSUPPORTED_SQL_FEATURE",
                    message=f"Unsupported LIKE predicate in subquery `{atom.sql()}`.",
                )
            )
            return None
        return QueryFilter(field=name, op=like_op, value=pattern)
    for op_type, op_value in _OP_MAP.items():
        if isinstance(atom, op_type):
            name = _column_name(atom.this)
            value = _literal_value(atom.expression)
            if name is None or value is None:
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_SQL_FEATURE",
                        message=(
                            f"Unsupported predicate in subquery `{atom.sql()}`. "
                            "Only `column op literal` shapes are accepted."
                        ),
                    )
                )
                return None
            return QueryFilter(field=name, op=op_value, value=value)
    errors.append(
        SemanticError(
            code="UNSUPPORTED_SQL_FEATURE",
            message=f"Unsupported predicate in EXISTS subquery `{atom.sql()}`.",
        )
    )
    return None


def _unwrap_literal_cast(node: exp.Expression) -> exp.Expression:
    """``CAST(<literal> AS <type>)`` as the bare literal, when the cast keeps the value.

    The Postgres wire surface binds each parameter as a cast literal
    (``CAST('US' AS VARCHAR)``, ``CAST(5 AS INTEGER)``, a typed NULL) so that
    Describe and Bind agree on its type, and every predicate here reads bare
    literals. A cast that could change the value stays a cast and is rejected
    where a literal is required, as before: ``CAST(1.2345 AS DECIMAL(5,2))``
    is 1.23, not 1.2345, and ``CAST('5' AS INTEGER)`` converts.
    """

    if isinstance(node, exp.Cast) and _cast_keeps_value(node.this, node.to):
        inner: exp.Expression = node.this
        return inner
    return node


_INTEGER_BITS = {
    exp.DataType.Type.TINYINT: 8,
    exp.DataType.Type.SMALLINT: 16,
    exp.DataType.Type.INT: 32,
    exp.DataType.Type.BIGINT: 64,
}


def _cast_keeps_value(inner: exp.Expression, target: exp.DataType) -> bool:
    """True when casting the literal ``inner`` to ``target`` cannot change it."""

    if isinstance(inner, exp.Null):
        return True
    if isinstance(inner, exp.Boolean):
        return target.is_type(exp.DataType.Type.BOOLEAN)
    params = [int(p.name) for p in target.expressions if p.name.isdigit()]
    number = inner.this if isinstance(inner, exp.Neg) else inner
    if isinstance(number, exp.Literal) and number.is_number:
        value = decimal.Decimal(number.this)
        value = value.copy_negate() if isinstance(inner, exp.Neg) else value
        return _number_fits(value, target, params)
    if isinstance(inner, exp.Literal) and inner.is_string:
        return _string_fits(inner.this, target, params)
    return False


def _number_fits(value: decimal.Decimal, target: exp.DataType, params: list[int]) -> bool:
    bits = _INTEGER_BITS.get(target.this)
    if bits is not None:
        return bool(
            value == value.to_integral_value() and -(2 ** (bits - 1)) <= value < 2 ** (bits - 1)
        )
    # A float cast keeps the value only when the literal already is that float
    # exactly: the translator keeps a literal a float cannot hold as a Decimal,
    # so CAST(9007199254740993.00 AS DOUBLE), which is ...992, must not be read
    # as ...993.
    if target.is_type(exp.DataType.Type.DOUBLE):
        return Decimal(repr(float(value))) == value
    if target.is_type(exp.DataType.Type.FLOAT):
        try:
            (as_real,) = struct.unpack("!f", struct.pack("!f", float(value)))
        except OverflowError:  # beyond a real's range: the cast cannot keep it
            return False
        return Decimal(repr(as_real)) == value
    if target.is_type(exp.DataType.Type.DECIMAL) and len(params) == 2:
        precision, scale = params
        exponent = value.as_tuple().exponent
        if not isinstance(exponent, int) or -exponent > scale:
            return False
        return bool(value == 0 or value.adjusted() + 1 <= precision - scale)
    return False


def _string_fits(text: str, target: exp.DataType, params: list[int]) -> bool:
    if target.is_type(exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT):
        return not params or len(text) <= params[0]
    if target.is_type(exp.DataType.Type.UUID):
        try:
            return str(uuid.UUID(text)) == text
        except ValueError:
            return False
    if target.is_type(exp.DataType.Type.DATE):
        return _parses(date.fromisoformat, text) and _RE_ISO_DATE.fullmatch(text) is not None
    temporal = _TEMPORAL_FORMS.get(target.this)
    if temporal is None:
        return False
    match = temporal.fullmatch(text)
    if match is None or not _parses(_TEMPORAL_PARSERS[target.this], text):
        return False
    # Fractional seconds beyond the target's precision are rounded away:
    # CAST('... 00:00:00.678' AS TIMESTAMP(0)) is 00:00:01.
    fraction = match.group("fraction") or ""
    return len(fraction) <= (params[0] if params else 6)


def _parses(parse: Callable[[str], object], text: str) -> bool:
    try:
        parse(text)
    except ValueError:
        return False
    return True


_RE_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_PART = r"\d{2}:\d{2}(?::\d{2}(?:\.(?P<fraction>\d{1,6}))?)?"
#: The canonical spellings whose cast is lossless. A TIMESTAMP must not carry
#: an offset (the cast would drop or apply it); a TIMESTAMPTZ must carry one,
#: or the instant would depend on the session time zone.
_TEMPORAL_FORMS: dict[Any, re.Pattern[str]] = {
    exp.DataType.Type.TIME: re.compile(_TIME_PART),
    exp.DataType.Type.TIMESTAMP: re.compile(rf"\d{{4}}-\d{{2}}-\d{{2}}[ T]{_TIME_PART}"),
    exp.DataType.Type.TIMESTAMPTZ: re.compile(
        rf"\d{{4}}-\d{{2}}-\d{{2}}[ T]{_TIME_PART}(?:Z|[+-]\d{{2}}(?::?\d{{2}})?)"
    ),
}
_TEMPORAL_PARSERS: dict[Any, Callable[[str], object]] = {
    exp.DataType.Type.TIME: time.fromisoformat,
    exp.DataType.Type.TIMESTAMP: datetime.fromisoformat,
    exp.DataType.Type.TIMESTAMPTZ: datetime.fromisoformat,
}


#: A numeric literal may span at most this many digit positions on either side
#: of the decimal point. It is written out in plain notation, so ``1e1000000000``
#: would otherwise become a gigabyte of SQL; no engine holds such a value.
_MAX_LITERAL_DIGITS = 1000


def _literal_in_range(value: Decimal) -> bool:
    exponent = value.as_tuple().exponent
    return (
        isinstance(exponent, int)
        and abs(value.adjusted()) <= _MAX_LITERAL_DIGITS
        and exponent >= -_MAX_LITERAL_DIGITS
    )


def _literal_value(expr: exp.Expression) -> str | int | float | Decimal | bool | None:
    """Extract a Python scalar from a sqlglot literal node, or None for non-literals.

    A decimal literal is a float unless a float cannot hold it: past about 15
    significant digits (``9007199254740993.00``) it stays a ``Decimal``, so the
    filter compiles to the value that was written.
    """
    if isinstance(expr, exp.Literal):
        if expr.is_int:
            return int(expr.this)
        if expr.is_number:
            exact = Decimal(expr.this)
            if not _literal_in_range(exact):
                raise SQLTranslationError(
                    [
                        SemanticError(
                            code="UNSUPPORTED_SQL_FEATURE",
                            message=f"Numeric literal `{expr.this}` is out of range.",
                        )
                    ]
                )
            approx = float(exact)
            return approx if Decimal(repr(approx)) == exact else exact
        return str(expr.this)
    if isinstance(expr, exp.Boolean):
        return bool(expr.this)
    if isinstance(expr, exp.Null):
        return None
    if isinstance(expr, exp.Neg) and isinstance(expr.this, exp.Literal):
        val = _literal_value(expr.this)
        if isinstance(val, Decimal):
            # Context-free: unary minus would round to the context's 28 digits.
            return val.copy_negate()
        if isinstance(val, int | float) and not isinstance(val, bool):
            return -val
    return None


def _integer_clause(
    node: exp.Expression | None, keyword: str, errors: list[SemanticError]
) -> int | None:
    """The integer of a LIMIT / OFFSET clause, or None with an error recorded.

    Drivers that bind parameters server-side (psycopg 3 under SQLAlchemy 2.x)
    send ``LIMIT $1::INTEGER``; once bound that is an integer literal cast to
    an integer type, which is unwrapped here.
    """

    if node is None:
        return None
    value = node.expression
    if isinstance(value, exp.Cast) and value.to.is_type(*exp.DataType.INTEGER_TYPES):
        value = value.this
    try:
        return int(value.sql())
    except (AttributeError, ValueError):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=f"{keyword} must be an integer literal — got `{node.sql()}`.",
            )
        )
        return None


def _translate_order_by(
    ob: exp.Expression,
    aliases_in_select: list[str],
    canonical: Callable[[str], str],
    classify: Callable[[str], str | None],
    errors: list[SemanticError],
) -> QueryOrderBy | None:
    """Translate one ORDER BY item.

    Accepts:
      * a bare column / identifier (must match a SELECT alias)
      * a positive integer literal (1-based position into the SELECT list)
      * optional ``ASC`` / ``DESC`` direction
      * optional ``NULLS FIRST`` / ``NULLS LAST`` position
    """
    desc = ob.args.get("desc", False)
    nulls = _nulls_position(ob)
    inner = ob.this

    # Position literal
    if isinstance(inner, exp.Literal) and inner.is_int:
        pos = int(inner.this)
        if pos < 1 or pos > len(aliases_in_select):
            errors.append(
                SemanticError(
                    code="INVALID_ORDER_BY_POSITION",
                    message=(
                        f"ORDER BY position {pos} is out of range (1-{len(aliases_in_select)})."
                    ),
                    context={"position": pos},
                )
            )
            return None
        field = aliases_in_select[pos - 1]
        return QueryOrderBy(field=field, direction=_dir(desc), nulls=nulls)

    name = _column_name(inner)
    if name is None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=(
                    f"ORDER BY only supports bare column references or positions — "
                    f"got `{inner.sql()}`."
                ),
            )
        )
        return None
    if classify(name) is None and name not in aliases_in_select:
        errors.append(
            SemanticError(
                code="UNKNOWN_ORDER_BY_FIELD",
                message=(
                    f"ORDER BY field `{name}` is not in the SELECT list and is not a "
                    "known dimension or measure."
                ),
                context={"field": name},
            )
        )
        return None
    return QueryOrderBy(field=canonical(name), direction=_dir(desc), nulls=nulls)


def _dir(desc: bool) -> SortDirection:
    return SortDirection.DESC if desc else SortDirection.ASC


def _unnegate(node: exp.Expression) -> exp.Expression:
    """``x IS NOT NULL`` / ``x NOT LIKE p`` as ``NOT (...)``, the shape the predicates expect.

    The Postgres reader (``_DIALECT``) builds ``Is(..., negate=True)`` where
    the generic one built ``Not(Is(...))``, and both build
    ``Like(..., negate=True)``. The handlers read only the ``Not`` form and
    took a flagged node for its positive: ``NOT LIKE 'M%'`` answered the
    names that start with M.
    """
    if isinstance(node, exp.Is | exp.Like | exp.ILike) and node.args.get("negate"):
        plain = node.copy()
        plain.set("negate", None)
        return exp.Not(this=plain)
    return node


# Predicates with a negated filter operator: a ``NOT`` in front is translated.
_NEGATABLE = (exp.In, exp.Between, exp.Like, exp.ILike)


def _split_not(atom: exp.Expr) -> tuple[exp.Expr, bool]:
    """``NOT <IN | BETWEEN | LIKE>``, parentheses allowed, as ``(predicate, negated)``.

    Each ``NOT`` flips the sign, so ``NOT (x NOT LIKE p)`` reads as ``x LIKE p``.
    """
    inner: exp.Expr = atom
    negated = False
    while isinstance(inner, exp.Not):
        inner = inner.this.unnest()
        negated = not negated
    if isinstance(inner, _NEGATABLE):
        return inner, negated
    return atom, False


def _as_written(node: exp.Expression) -> str:
    """*node* in the reader's dialect, so an error quotes the predicate as the user wrote it."""
    return node.sql(dialect=_DIALECT)


def _like_operator(predicate: exp.Like | exp.ILike, negated: bool) -> FilterOperator:
    """The filter operator for a ``[NOT] LIKE`` or ``[NOT] ILIKE`` predicate."""
    if isinstance(predicate, exp.ILike):
        return FilterOperator.NOT_ILIKE if negated else FilterOperator.ILIKE
    return FilterOperator.NOT_LIKE if negated else FilterOperator.LIKE


def _in_values(predicate: exp.In, errors: list[SemanticError]) -> list[Any] | None:
    """The values of ``IN (<literal>, ...)``; any other right-hand side is refused.

    sqlglot keeps ``IN UNNEST(...)`` and ``IN (SELECT ...)`` outside
    ``expressions``, so reading only the list took them for ``IN ()``.
    """
    operand_forms = ("query", "unnest", "field")
    values = [_literal_value(e) for e in predicate.expressions]
    if (
        not values
        or any(predicate.args.get(form) is not None for form in operand_forms)
        or any(v is None for v in values)
    ):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=f"IN needs a list of literals - got `{_as_written(predicate)}`.",
            )
        )
        return None
    return values


def _between_bounds(predicate: exp.Between, errors: list[SemanticError]) -> list[Any] | None:
    """``[low, high]`` of ``BETWEEN low AND high``; both bounds must be literals."""
    if predicate.args.get("symmetric"):
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=f"BETWEEN SYMMETRIC is not supported - got `{_as_written(predicate)}`.",
            )
        )
        return None
    low = _literal_value(predicate.args["low"])
    high = _literal_value(predicate.args["high"])
    if low is None or high is None:
        errors.append(
            SemanticError(
                code="UNSUPPORTED_SQL_FEATURE",
                message=f"BETWEEN bounds must be literals - got `{_as_written(predicate)}`.",
            )
        )
        return None
    return [low, high]


def _nulls_position(ob: exp.Expression) -> NullsPosition | None:
    """Read the ``NULLS FIRST`` / ``NULLS LAST`` clause off a sqlglot Ordered node.

    sqlglot stores the placement on ``Ordered.args["nulls_first"]`` as a bool
    (True = NULLS FIRST, False = NULLS LAST), filling in the read dialect's
    default when the clause is absent. Read as Postgres (``_DIALECT``) that is
    NULLS LAST ascending and NULLS FIRST descending, so every target dialect
    orders NULLs the way the Postgres client asked. ``None`` only for an
    ORDER BY node sqlglot built without a placement.
    """
    nf = ob.args.get("nulls_first")
    if nf is None:
        return None
    return NullsPosition.FIRST if nf else NullsPosition.LAST


# ---------------------------------------------------------------------------
# Prepared-statement parameters (Track II-2)
# ---------------------------------------------------------------------------
#
# A Flight SQL client prepares ``... WHERE "Country" = ?`` and binds the value
# later, over DoPut. The two halves arrive at different times, and only the
# second one is a query this translator can read.
#
# Rather than teach the translator a notion of an unbound value - which would
# put a placeholder into ``QueryObject`` and from there into cache keys,
# explain output and logs - the placeholder never reaches it. Preparing
# translates the statement with its ``WHERE`` removed, purely to learn the
# result schema; binding substitutes the values as literal nodes and translates
# the whole statement normally.
#
# Both halves are honest about what they are. A result schema is determined by
# the SELECT list, so dropping the WHERE to compute it discards nothing: the
# schema of ``SELECT a, b FROM t WHERE <anything>`` is the schema of
# ``SELECT a, b FROM t``. And because binding produces an ordinary statement,
# a bound value passes through exactly the governance an inline literal does -
# it is inserted as a parsed literal node, never as text spliced into SQL.


#: Prefix for the names positional ``?`` parameters are rewritten to. Chosen to
#: be something no hand-written statement would use, since a collision would
#: put a client's own named parameter into the binding order.
_PLACEHOLDER_NAME = "_obsl_param_"


def _numbered_placeholder_sql(sql: str) -> str:
    """*sql* with each positional ``?`` rewritten to a named placeholder.

    Binding order is the order the parameters appear in the *statement*, and
    ``find_all`` walks the tree instead - which is a different order the moment
    a statement uses more than one clause. ``WHERE a = ? LIMIT ?`` yields the
    LIMIT first, so binding ``["x", 5]`` produced ``WHERE a = 5 LIMIT 'x'``:
    both values accepted, both in the wrong place.

    Numbering them in text order first makes every later step order-independent
    - each placeholder carries its own index. The rewrite uses the tokenizer's
    positions rather than a scan for ``?``, so a question mark inside a string
    literal is left alone, being data rather than a parameter.
    """
    from sqlglot import TokenType
    from sqlglot.dialects.postgres import Postgres

    # The Postgres tokenizer, as everything else here reads Postgres: the
    # generic one does not know dollar quotes and takes the ``?`` in
    # ``$$?$$`` for a parameter, rewriting the string's contents.
    try:
        tokens = Postgres.tokenizer_class().tokenize(sql)
    except SqlglotError:
        return sql
    spots = [token for token in tokens if token.token_type == TokenType.PLACEHOLDER]
    out = sql
    for index, token in reversed(list(enumerate(spots))):
        out = f"{out[: token.start]}:{_PLACEHOLDER_NAME}{index}{out[token.end + 1 :]}"
    return out


def _placeholder_index(node: Any) -> int:
    """The binding position a numbered placeholder carries, or ``0``."""
    name = getattr(node, "name", "") or ""
    if isinstance(name, str) and name.startswith(_PLACEHOLDER_NAME):
        return int(name[len(_PLACEHOLDER_NAME) :])
    return 0


def ordered_placeholders(parsed: Any) -> list[Any]:
    """Every placeholder in *parsed*, in binding order.

    Requires the statement to have been through
    :func:`_numbered_placeholder_sql`; without the numbering this is AST order,
    which is not the order values arrive in.
    """
    import sqlglot.expressions as exp

    return sorted(parsed.find_all(exp.Placeholder), key=_placeholder_index)


def count_placeholders(sql: str) -> int:
    """How many ``?`` parameters *sql* carries.

    Zero for a statement that is already complete, which is how a caller tells
    a prepared statement that needs binding from one that does not.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=_DIALECT)
    except SqlglotError:
        # An unparseable statement has no parameters to count. The caller is
        # about to translate it and will produce the better error.
        return 0
    return len(list(parsed.find_all(exp.Placeholder)))


def strip_where_for_schema(sql: str) -> str:
    """*sql* without its ``WHERE``, for computing a result schema.

    The schema comes from the SELECT list, so this discards nothing that
    determines it - and it is what lets a statement still carrying ``?`` be
    described before any value exists. ``HAVING`` is removed for the same
    reason and with the same effect.

    Returns *sql* unchanged when it cannot be parsed; the caller is about to
    translate it and will produce the better error.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=_DIALECT)
    except SqlglotError:
        return sql
    for clause in (exp.Where, exp.Having):
        node = parsed.find(clause)
        if node is not None:
            node.pop()
    return str(parsed.sql(dialect=_DIALECT))


def bind_placeholders(sql: str, values: Sequence[Any]) -> str:
    """*sql* with each ``?`` replaced by the corresponding value.

    Substituted as parsed literal nodes rather than by string interpolation, so
    a bound value cannot alter the shape of the statement: it becomes one
    literal in one predicate, whatever it contains. The translator then reads
    the result as an ordinary statement and applies the same governance it
    applies to an inline literal.

    Raises :class:`SQLTranslationError` when the count does not match, because
    binding the wrong number of values silently shifts every later parameter
    onto the wrong column.
    """
    parsed = sqlglot.parse_one(_numbered_placeholder_sql(sql), read=_DIALECT)
    placeholders = ordered_placeholders(parsed)
    if len(placeholders) != len(values):
        raise SQLTranslationError(
            [
                SemanticError(
                    code="PARAMETER_COUNT_MISMATCH",
                    message=(
                        f"Statement has {len(placeholders)} parameter(s) but "
                        f"{len(values)} value(s) were bound."
                    ),
                    hint="Bind one value per '?' in the prepared statement.",
                    context={"expected": len(placeholders), "received": len(values)},
                )
            ]
        )
    for placeholder, value in zip(placeholders, values, strict=True):
        placeholder.replace(_literal_node(value))
    return str(parsed.sql(dialect=_DIALECT))


def _literal_node(value: Any) -> exp.Expression:
    """A sqlglot literal for a bound Python value."""
    if value is None:
        return exp.Null()
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, int | float | Decimal):
        return exp.Literal(this=str(value), is_string=False)
    if isinstance(value, datetime | date | time):
        return exp.Literal(this=value.isoformat(), is_string=True)
    return exp.Literal(this=str(value), is_string=True)


def placeholder_arrow_schema(sql: str, model: SemanticModel) -> Any:
    """The Arrow schema of *sql*'s ``?`` parameters, from what the model declares.

    A Flight SQL client reads this from CreatePreparedStatement to learn what
    to bind. A generic engine often has to infer it; a semantic layer does not
    have to, because the column each placeholder is compared against has a
    declared type. ``WHERE "Customer Country" = ?`` takes whatever
    ``Customer Country`` is declared to be.

    One field per placeholder, named ``$1``, ``$2``, … in binding order, which
    is what a client indexes by. A placeholder whose column cannot be resolved
    - an expression rather than a bare column, a name the model does not carry
    - is typed ``string`` rather than dropped: the field count *is* the
    parameter count, and a short schema would misalign every later parameter.
    An empty schema is the protocol's "unknown", so answering for the ones that
    resolve is strictly better than answering for none.
    """
    import pyarrow as pa

    try:
        parsed = sqlglot.parse_one(_numbered_placeholder_sql(sql), read=_DIALECT)
    except SqlglotError:
        return pa.schema([])

    fields: list[Any] = []
    for index, placeholder in enumerate(ordered_placeholders(parsed), start=1):
        fields.append(pa.field(f"${index}", _placeholder_arrow_type(placeholder, model)))
    return pa.schema(fields)


def _placeholder_arrow_type(placeholder: exp.Expression, model: SemanticModel) -> Any:
    """The Arrow type a placeholder should be bound as, defaulting to utf8.

    Resolved through the same namespace the translator and the result schema
    use, and for the same reason: a parameter is compared against a column the
    query will resolve, so anything the query accepts this has to accept
    identically. Getting that wrong is worse than answering "unknown", because
    a client believes a type it was told.

    Three things that a plain dict lookup on ``model.dimensions`` /
    ``model.measures`` gets wrong, and did:

    * labels are matched case-insensitively, so ``"total revenue"`` executes
      and must type like ``"Total Revenue"``;
    * measures come from ``effective_measures``, so a synthesized count
      resolves like a declared measure rather than falling through to text;
    * a governed decimal takes its exact width from ``dataType``, the way the
      *result* schema does - a ``decimal(18, 2)`` measure that comes back
      ``decimal128(18, 2)`` must not be bound as ``double``.
    """
    from orionbelt.service.result_schema import (
        dimension_arrow_type,
        measure_arrow_type,
        numeric_result_arrow_type,
        obml_type_to_arrow,
        raw_field_arrow_type,
    )

    parent = placeholder.parent
    if parent is None:
        return obml_type_to_arrow(None)
    # ``col op ?`` and ``? op col`` both name the column on the other side.
    other = parent.expression if parent.this is placeholder else parent.this
    if other is None:
        return obml_type_to_arrow(None)
    # A raw-mode reference names a physical column, whose data object declares
    # its type. It is not a dimension or measure label, so the lookups below
    # would miss it and answer utf8 for a column the query returns as a double.
    if isinstance(other, exp.Column) and other.table:
        return raw_field_arrow_type(f"{other.table}.{other.name}", model)
    name = _column_name(other)
    if name is None:
        return obml_type_to_arrow(None)

    key = name.lower()
    dimension = {label.lower(): item for label, item in model.dimensions.items()}.get(key)
    if dimension is not None:
        return dimension_arrow_type(dimension, model)

    measure = {label.lower(): item for label, item in model.effective_measures.items()}.get(key)
    if measure is not None:
        return measure_arrow_type(measure, model)
    metric = {label.lower(): item for label, item in model.metrics.items()}.get(key)
    if metric is None:
        return obml_type_to_arrow(None)
    decimal_type = numeric_result_arrow_type(metric, model)
    if decimal_type is not None:
        return decimal_type
    # A metric with no declared decimal is numeric, which is the fallback
    # ``declared_result_schema`` makes for the same case.
    import pyarrow as pa

    return pa.float64()
