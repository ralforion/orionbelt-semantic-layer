# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Semantic validation: cycles, ambiguous joins, reference integrity (spec §3.8)."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator

import networkx as nx

from orionbelt.models.errors import SemanticError
from orionbelt.models.expressions import (
    QUALIFIED_COLUMN_REF,
    expression_without_malformed_refs,
    find_function_calls,
    find_placeholders,
    find_qualified_refs,
)
from orionbelt.models.functions import (
    CAST_TARGETS,
    JSON_PATH_RE,
    TIME_UNITS,
    NumberRule,
    lookup_function,
)
from orionbelt.models.semantic import (
    CASTABLE_TEMPORAL_TYPES,
    DATE_BEARING_TYPES,
    SUB_DAY_GRAINS,
    AggregationType,
    CumulativeAggType,
    DataColumnRef,
    DataType,
    Dimension,
    ExpressionMode,
    Measure,
    MeasureFilter,
    MeasureFilterGroup,
    MeasureFilterItem,
    MetricType,
    SemanticModel,
    TimeGrain,
    grain_derives,
    held_grain_cost,
    result_type_holds_grain,
)
from orionbelt.models.synthesis import count_label, model_count_pattern
from orionbelt.models.types import DecimalType, OBMLType, parse_data_type
from orionbelt.models.warnings import WarningCode

#: Digits an OBML integer target holds, or ``None`` when the type is not one.
#: ``integer`` is 32 bits on every engine with a distinct one, so 2147483647,
#: ten digits; ``bigint`` is 64. A ``double`` is absent on purpose: it is
#: inexact past its mantissa, which is a different complaint from this one.
_TARGET_INTEGER_DIGITS: dict[str, int] = {"integer": 10, "bigint": 19}

#: Digits a 64-bit integer holds, which is what OBML's ``int`` is. Spelled here
#: rather than imported from ``compiler.type_resolver``: the parser does not
#: depend on the compiler, and this is a property of the format, not the planner.
_INT64_DIGITS = 19

#: The most tokens all expressions of a model may come to, computed columns
#: inlined. Loading a model parses each one, so many that are just small enough
#: on their own would add up.
_MAX_MODEL_TOKENS = 1_000_000

#: Aggregations whose values per period add up to the value over the periods.
_PERIOD_ADDITIVE = frozenset({AggregationType.SUM, AggregationType.COUNT})


def _integer_digits(declared: OBMLType) -> int | None:
    """Integer digits *declared* can hold, or ``None`` if it holds none."""
    if isinstance(declared, DecimalType):
        return declared.precision - declared.scale
    return _TARGET_INTEGER_DIGITS.get(declared.name)


def _measure_source_columns(measure: Measure) -> list[tuple[str, str]]:
    """The ``(data object, column)`` pairs *measure* reads, both forms.

    ``columns:`` and ``{[Object].[Column]}`` inside ``expression:`` are the same
    statement about the same data - :attr:`Measure.source_objects` already reads
    both - so a check that consults only the first is silent on half the
    supported declarations. Deduplicated in declaration order: an expression that
    names one column twice states one narrowing, not two.
    """
    pairs: list[tuple[str, str]] = [
        (col_ref.view, col_ref.column)
        for col_ref in measure.columns
        if col_ref.view and col_ref.column
    ]
    if measure.expression:
        pairs.extend(find_qualified_refs(measure.expression))
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for pair in pairs:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


def _why_not_additive(measure: Measure) -> str | None:
    """Why *measure*'s values per period do not add up to its value over them, if so.

    The aggregation decides, not the columns' ``numClass``: a non-additive
    price is summed soundly as ``price * quantity``.
    """
    if measure.aggregation not in _PERIOD_ADDITIVE:
        return f"aggregates with '{measure.aggregation.value}'"
    if measure.distinct:
        return "aggregates distinct values"
    return None


# Aggregate function names a row-level expression must not call: the model's
# own aggregations (but the delegated ``measure``) and the aggregates the eight
# engines spell otherwise. A name list cannot be complete for every vendor
# function, so families are matched too (:func:`_is_aggregate_name`); a scalar
# that merely shares a prefix (``BIT_LENGTH``) is not caught by them.
_AGGREGATES = frozenset(
    {a.value.upper() for a in AggregationType if a is not AggregationType.MEASURE}
    | {
        "STRING_AGG",
        "ARRAY_AGG",
        "GROUP_CONCAT",
        "LIST",
        "HISTOGRAM",
        "STDDEV_SAMP",
        "VAR_SAMP",
        "VARIANCE_SAMP",
        "VARIANCE_POP",
        "BOOL_AND",
        "BOOL_OR",
        "BOOLAND_AGG",
        "BOOLOR_AGG",
        "EVERY",
        "LOGICAL_AND",
        "LOGICAL_OR",
        "BIT_AND",
        "BIT_OR",
        "BIT_XOR",
        "BITAND_AGG",
        "BITOR_AGG",
        "BITXOR_AGG",
        "ARG_MAX",
        "ARG_MIN",
        "ARGMAX",
        "ARGMIN",
        "MAX_BY",
        "MIN_BY",
        "PRODUCT",
        "KURTOSIS",
        "KURTOSIS_POP",
        "SKEWNESS",
        "ENTROPY",
        "ANY",
        "ANYLAST",
        "ANYHEAVY",
        "GROUPARRAY",
        "GROUPUNIQARRAY",
        "TOPK",
        "MEDIANEXACT",
    }
)
_AGGREGATE_PREFIXES = (
    "APPROX_",
    "QUANTILE",
    "PERCENTILE",
    "REGR_",
    "COVAR",
    "STDDEV",
    "VAR_",
    "COLLECT_",
    "UNIQ",
    "GROUPARRAY",
    "GROUP_ARRAY",
)


# ``ANY(x)`` is ClickHouse's ``any()`` aggregate there, over a scalar or an
# array alike, and a comparison quantifier (``x = ANY(list)``) on DuckDB and
# Postgres. A model is checked without a dialect and no form of the call tells
# the two apart, so the spelling is refused: ``SOME`` is the standard
# quantifier's other name.
_AMBIGUOUS_ANY = "ANY"
# ``SOME`` / ``ALL`` are the quantifier when compared with a list
# (``x = SOME(list)``). Databricks also has ``some(value)``, an aggregate like
# ``bool_or``. So a call is the quantifier only as the right operand of a
# comparison over an argument recognised as a list (:func:`_is_list_valued`);
# any other call is the aggregate. Unrecognised is not a list: a list form the
# check does not know is refused, with a hint, rather than an aggregate let in.
_QUANTIFIERS = frozenset({"SOME", "ALL"})
_COMPARISONS = frozenset({"=", "<>", "!=", "<", ">", "<=", ">="})
# Functions that build a list or array.
_LIST_BUILDERS = frozenset(
    {
        "RANGE",
        "GENERATE_SERIES",
        "ARRAY",
        "ARRAY_CONSTRUCT",
        "LIST_VALUE",
        "STRING_SPLIT",
        "STR_SPLIT",
        "SPLIT",
        "STRING_TO_ARRAY",
        "REGEXP_SPLIT_TO_ARRAY",
        "SEQUENCE",
    }
)
# Functions whose result is a list when their first argument is one.
_LIST_TRANSFORMS = frozenset(
    {
        "LIST_DISTINCT",
        "LIST_SORT",
        "LIST_REVERSE_SORT",
        "LIST_SLICE",
        "LIST_CONCAT",
        "LIST_FILTER",
        "ARRAY_DISTINCT",
        "ARRAY_SORT",
        "ARRAY_SLICE",
        "ARRAY_CAT",
        "ARRAY_CONCAT",
        "ARRAY_COMPACT",
        "ARRAY_REVERSE",
    }
)
# Functions returning one of their arguments, so a list when one of them is.
_LIST_PASSTHROUGH = frozenset({"COALESCE", "IFNULL", "NVL", "NULLIF"})


def _is_aggregate_name(name: str) -> bool:
    """Whether a function called *name* aggregates rows.

    Besides the listed names and families: a conditional form of an aggregate
    (``COUNT_IF``, ``SUMIF``, ClickHouse ``avgIf``), whose stem is one.
    ``NULLIF`` and ``IF`` are scalar, and their stems are no aggregate.
    """
    upper = name.upper()
    # A sketch's estimate reads one stored state per row (Snowflake
    # ``APPROX_PERCENTILE_ESTIMATE``, ``APPROX_TOP_K_ESTIMATE``): scalar.
    if upper.endswith("_ESTIMATE"):
        return False
    if upper in _AGGREGATES or upper.endswith("_AGG"):
        return True
    if upper.startswith(_AGGREGATE_PREFIXES):
        return True
    for suffix in ("_IF", "IF"):
        stem = upper.removesuffix(suffix)
        if stem != upper and stem in _AGGREGATES:
            return True
    return False


def _is_list_valued(expr: object) -> bool:
    """Whether *expr* is recognised as a list or array: what a quantifier
    compares with. Anything not recognised is not taken for one."""
    from orionbelt.ast.nodes import CaseExpr, ColumnRef, FunctionCall, SubqueryExpr

    if isinstance(expr, SubqueryExpr):
        return True
    if isinstance(expr, ColumnRef):
        return expr.abstract_type == DataType.JSON.value
    if isinstance(expr, CaseExpr):
        branches = [result for _, result in expr.when_clauses]
        if expr.else_clause is not None:
            branches.append(expr.else_clause)
        return any(_is_list_valued(branch) for branch in branches)
    if isinstance(expr, FunctionCall):
        name = expr.name.upper()
        if name in _LIST_BUILDERS:
            return True
        if name in _LIST_TRANSFORMS:
            return bool(expr.args) and _is_list_valued(expr.args[0])
        if name in _LIST_PASSTHROUGH:
            return any(_is_list_valued(arg) for arg in expr.args)
    return False


def _number_refusal(value: int | float, rule: NumberRule) -> str | None:
    """Why a count written out as *value* breaks *rule*, or ``None``.

    The range is told first, so ``.5`` as a field number is "below 1"; any
    other number with a decimal point is refused for having one: DuckDB,
    Postgres and BigQuery reject ``2.0`` too, and a fraction was truncated or
    rounded elsewhere.
    """
    if rule is NumberRule.FIELD and value < 1:
        return "is below 1: fields are numbered from 1"
    if rule is NumberRule.POSITION and value == 0:
        return "is 0: the first character is 1, and -1 is the last"
    if rule is NumberRule.LENGTH and value < 0:
        return "is negative: a length is 0 or more"
    if isinstance(value, float):
        return "has a decimal point: write it as a whole number"
    return None


#: Token kinds an argument may hold and still be a value written out: a
#: reference, a function, a keyword or a column name makes it computed.
_WRITTEN_TOKEN_KINDS = frozenset({"number", "string", "op", "lparen", "rparen"})


def _written_value(argument: str) -> str | int | float | None:
    """The value source argument *argument* writes out, as the expression
    parser reads it: ``('')`` is ``''`` and ``- 2`` is -2, with parentheses
    removed and a sign folded in. ``None`` when the argument refers to data,
    calls a function or is not one value, such as ``1 - 1``: that is computed,
    and left to the engine.

    A brace marks a reference, so it is decided first: the metric-formula
    tokenizer drops braces, and ``{0}`` or ``{2024.01}``, columns named so,
    would read as numbers. A brace inside text (``'{'``) is skipped with them,
    which costs nothing: such text is neither empty nor a number."""
    from orionbelt.ast.nodes import Literal
    from orionbelt.compiler.expr_parser import parse_expression, tokenize_metric_formula

    if "{" in argument:
        return None
    try:
        tokens = tokenize_metric_formula(argument)
        if any(token.kind not in _WRITTEN_TOKEN_KINDS for token in tokens):
            return None
        node = parse_expression(tokens)
    except (ValueError, RecursionError):
        return None
    if not isinstance(node, Literal) or isinstance(node.value, bool):
        return None
    return node.value if isinstance(node.value, str | int | float) else None


class SemanticValidator:
    """Validates semantic rules from spec §3.8."""

    def validate(self, model: SemanticModel) -> list[SemanticError]:
        errors: list[SemanticError] = []
        errors.extend(self._check_unique_identifiers(model))
        errors.extend(self._check_unique_column_names(model))
        errors.extend(self._check_secondary_joins(model))
        errors.extend(self._check_no_cyclic_joins(model))
        errors.extend(self._check_no_multipath_joins(model))
        errors.extend(self._check_measures_resolve(model))
        errors.extend(self._check_join_targets_exist(model))
        errors.extend(self._check_references_resolve(model))
        errors.extend(self._check_num_class_on_numeric_columns(model))
        errors.extend(self._check_time_grain_on_temporal_columns(model))
        errors.extend(self._check_result_type_holds_the_grain(model))
        errors.extend(self._check_reaggregate_per_grains(model))
        errors.extend(self._check_held_grains(model))
        errors.extend(self._check_measure_filter_refs(model))
        errors.extend(self._check_within_group_refs(model))
        # An expression whose references do not resolve is reported once, by the
        # check that names the reference: it does not parse either, and
        # "unknown column 'X'" is the useful half of that pair.
        reference_errors = self._check_computed_column_refs(model)
        errors.extend(reference_errors)
        # The checks below inline every computed column, so they run only on a
        # model whose expressions stay a size that can be built.
        size_errors = self._check_expanded_sizes(model)
        errors.extend(size_errors)
        if not size_errors:
            # Parsed once, for both checks that have to know: the column's own,
            # and the measure check, which stays quiet on a body whose only
            # fault is a column already reported here.
            refused_columns = self._refused_computed_columns(model)
            errors.extend(
                self._check_computed_column_expressions(
                    model, refused_columns, {e.path for e in reference_errors if e.path}
                )
            )
            errors.extend(
                self._check_no_aggregates_in_computed_columns(model, set(refused_columns))
            )
            errors.extend(self._check_measure_expressions(model, set(refused_columns)))
        errors.extend(self._check_expression_functions(model))
        errors.extend(self._check_query_timezone_coverage(model))
        errors.extend(self._check_reference_name_collisions(model))
        errors.extend(self._check_no_cyclic_computed_columns(model))
        errors.extend(self._check_join_key_expressions(model))
        errors.extend(self._check_distinct_within_group(model))
        errors.extend(self._check_via_reachability(model))
        errors.extend(self._check_via_ambiguity(model))
        errors.extend(self._check_missing_via(model))
        errors.extend(self._check_measure_anchors(model))
        errors.extend(self._check_delegated_measure_columns(model))
        errors.extend(self._check_nested_objects(model))
        errors.extend(self._check_narrowing_data_types(model))
        errors.extend(self._check_cumulative_sum_additivity(model))
        return errors

    def _check_nested_objects(self, model: SemanticModel) -> list[SemanticError]:
        """Rules a ``nestedIn`` object has to satisfy.

        A nested object's rows exist only inside its parent's, which constrains
        it in ways an ordinary object is not:

        * its parent has to exist, and cannot be itself;
        * the chain of parents has to terminate, or a leg would never reach a
          table to select from;
        * nothing may join **to** it. There is no key to join on - the parent
          correlation is containment rather than an equality - and its rows
          cannot be addressed from outside the parent. Emitting SQL for such a
          join is not possible, so it is refused here rather than later.

        Joining *from* a nested object to a third one is fine and deliberately
        not checked: the nested object is already in FROM through its parent,
        and the join it declares is an ordinary keyed one.
        """
        errors: list[SemanticError] = []
        nested = {name: obj for name, obj in model.data_objects.items() if obj.is_nested}

        for name, obj in nested.items():
            assert obj.nested_in is not None
            parent = obj.nested_in.data_object
            path = f"dataObjects.{name}.nestedIn"
            if parent == name:
                errors.append(
                    SemanticError(
                        code="INVALID_NESTED_SOURCE",
                        message=f"Data object '{name}' is nested in itself.",
                        path=path,
                    )
                )
                continue
            if parent not in model.data_objects:
                errors.append(
                    SemanticError(
                        code="UNKNOWN_DATA_OBJECT",
                        message=(
                            f"Data object '{name}' is nested in '{parent}', which is not "
                            f"a data object in this model."
                        ),
                        path=path,
                    )
                )
                continue
            # Walk to a non-nested ancestor. An array inside an array is
            # supported, so depth is fine; a cycle is not.
            seen = {name}
            cursor = parent
            while cursor in nested:
                if cursor in seen:
                    errors.append(
                        SemanticError(
                            code="INVALID_NESTED_SOURCE",
                            message=(
                                f"Data object '{name}' has a cyclic nestedIn chain through "
                                f"'{cursor}', so it never reaches a table."
                            ),
                            path=path,
                        )
                    )
                    break
                seen.add(cursor)
                next_parent = nested[cursor].nested_in
                assert next_parent is not None
                cursor = next_parent.data_object

        for name, obj in model.data_objects.items():
            for idx, join in enumerate(obj.joins):
                target = nested.get(join.join_to)
                if target is not None and target.nested_in is not None:
                    errors.append(
                        SemanticError(
                            code="INVALID_NESTED_SOURCE",
                            message=(
                                f"Data object '{name}' joins to '{join.join_to}', which is "
                                f"nested in '{target.nested_in.data_object}'. "
                                f"A nested object has no key to join on - its rows exist "
                                f"only inside its parent's - so it can only be reached "
                                f"through that parent."
                            ),
                            path=f"dataObjects.{name}.joins[{idx}].joinTo",
                        )
                    )
        return errors

    def _check_unique_identifiers(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure no duplicate names across dimensions, measures, and metrics.

        Data object names live in a separate namespace — a dimension may share
        its name with a data object (e.g. dimension "Region" on data object "Region").
        """
        errors: list[SemanticError] = []
        all_names: dict[str, str] = {}  # name -> type

        def _register(name: str, kind: str, path: str) -> None:
            existing = all_names.get(name)
            if existing is not None:
                errors.append(
                    SemanticError(
                        code="DUPLICATE_IDENTIFIER",
                        message=(
                            f"{kind.title()} '{name}' conflicts with existing {existing} '{name}'"
                        ),
                        path=path,
                    )
                )
            all_names[name] = kind

        for name in model.dimensions:
            _register(name, "dimension", f"dimensions.{name}")

        for name in model.measures:
            _register(name, "measure", f"measures.{name}")

        for name in model.metrics:
            _register(name, "metric", f"metrics.{name}")

        # Synthesized count measures (name == resolved count label, e.g.
        # "Sales Count") occupy the measure namespace too (models/synthesis.py).
        # A declared measure of the same name is the intended override (D4) and
        # is fine; but a dimension or metric with that name would be shadowed by
        # the synthesized measure at query time, so reject the collision. Two
        # countable objects that resolve to the same count name also collide.
        if getattr(model, "expose_counts", True):
            pattern = model_count_pattern(model)
            seen_counts: dict[str, str] = {}  # count name -> data object key
            for obj_key, obj in model.data_objects.items():
                if not obj.countable:
                    continue
                cid = count_label(obj_key, obj, pattern)
                clashing = all_names.get(cid)
                if clashing in ("dimension", "metric"):
                    errors.append(
                        SemanticError(
                            code="DUPLICATE_IDENTIFIER",
                            message=(
                                f"{str(clashing).title()} '{cid}' conflicts with the synthesized "
                                f"count measure for data object '{obj_key}'. Rename it, set "
                                f"'countLabel'/'countLabelPattern', or 'countable: false'."
                            ),
                            path=f"{clashing}s.{cid}",
                        )
                    )
                elif cid in seen_counts:
                    errors.append(
                        SemanticError(
                            code="DUPLICATE_IDENTIFIER",
                            message=(
                                f"Data objects '{seen_counts[cid]}' and '{obj_key}' both "
                                f"synthesize a count measure named '{cid}'. Give one a distinct "
                                f"'countLabel' or set 'countable: false'."
                            ),
                            path=f"dataObjects.{obj_key}.countLabel",
                        )
                    )
                else:
                    seen_counts[cid] = obj_key

        return errors

    def _check_unique_column_names(self, model: SemanticModel) -> list[SemanticError]:
        """Column names must be unique within each data object.

        Duplicate YAML keys are now rejected at parse time by TrackedLoader
        (``allow_duplicate_keys = False``). This validator is retained as a
        structural hook in case models are constructed programmatically.
        """
        return []

    def _check_secondary_joins(self, model: SemanticModel) -> list[SemanticError]:
        """Validate secondary join constraints.

        - Every secondary join MUST have a pathName.
        - pathName must be unique per (source, target) pair.
        """
        errors: list[SemanticError] = []
        # Track pathName per (source, target) pair
        path_names: dict[tuple[str, str], set[str]] = {}

        for obj_name, obj in model.data_objects.items():
            for i, join in enumerate(obj.joins):
                if join.secondary and not join.path_name:
                    errors.append(
                        SemanticError(
                            code="SECONDARY_JOIN_MISSING_PATH_NAME",
                            message=(
                                f"Data object '{obj_name}' join[{i}] is secondary "
                                f"but has no pathName"
                            ),
                            path=f"dataObjects.{obj_name}.joins[{i}]",
                        )
                    )
                if join.path_name:
                    pair = (obj_name, join.join_to)
                    if pair not in path_names:
                        path_names[pair] = set()
                    if join.path_name in path_names[pair]:
                        errors.append(
                            SemanticError(
                                code="DUPLICATE_JOIN_PATH_NAME",
                                message=(
                                    f"Data object '{obj_name}' join[{i}] has duplicate "
                                    f"pathName '{join.path_name}' for target '{join.join_to}'"
                                ),
                                path=f"dataObjects.{obj_name}.joins[{i}]",
                            )
                        )
                    else:
                        path_names[pair].add(join.path_name)

        return errors

    def _check_no_cyclic_joins(self, model: SemanticModel) -> list[SemanticError]:
        """Detect cyclic join paths."""
        errors: list[SemanticError] = []

        # Build adjacency list from joins (skip secondary joins)
        adj: dict[str, set[str]] = {}
        for obj_name, obj in model.data_objects.items():
            if obj_name not in adj:
                adj[obj_name] = set()
            for join in obj.joins:
                if not join.secondary:
                    adj[obj_name].add(join.join_to)

        # Iterative DFS cycle detection (avoids RecursionError on large models)
        visited: set[str] = set()
        rec_stack: set[str] = set()

        for start in adj:
            if start in visited:
                continue
            stack: list[tuple[str, list[str]]] = [(start, iter(adj.get(start, set())))]  # type: ignore[list-item]
            path: list[str] = [start]
            visited.add(start)
            rec_stack.add(start)

            while stack:
                node, neighbors = stack[-1]
                advanced = False
                for neighbor in neighbors:
                    if neighbor not in visited:
                        visited.add(neighbor)
                        rec_stack.add(neighbor)
                        path.append(neighbor)
                        stack.append((neighbor, iter(adj.get(neighbor, set()))))  # type: ignore[arg-type]
                        advanced = True
                        break
                    elif neighbor in rec_stack:
                        if neighbor in path:
                            cycle = path[path.index(neighbor) :] + [neighbor]
                        else:
                            cycle = [node, neighbor]
                        errors.append(
                            SemanticError(
                                code="CYCLIC_JOIN",
                                message=f"Cyclic join detected: {' -> '.join(cycle)}",
                                path=f"dataObjects.{node}.joins",
                            )
                        )
                if not advanced:
                    stack.pop()
                    rec_stack.discard(node)
                    if path:
                        path.pop()

        return errors

    def _check_no_multipath_joins(self, model: SemanticModel) -> list[SemanticError]:
        """Detect multiple distinct paths between any pair of nodes in the join DAG.

        Only flags true diamonds where both paths go through intermediaries.
        A direct edge from start to target is canonical, so an additional
        indirect path (e.g. Purchases→Suppliers direct + Purchases→Products→Suppliers)
        is not ambiguous and is not flagged.
        """
        errors: list[SemanticError] = []

        # Build adjacency list from joins (skip secondary joins)
        adj: dict[str, list[str]] = {}
        for obj_name, obj in model.data_objects.items():
            if obj_name not in adj:
                adj[obj_name] = []
            for join in obj.joins:
                if not join.secondary:
                    adj[obj_name].append(join.join_to)

        reported: set[tuple[str, str]] = set()

        for start in adj:
            if not adj[start]:
                continue
            # BFS from start; track first parent that reached each node
            direct_neighbors: set[str] = set()
            first_parent: dict[str, str] = {}
            queue: deque[tuple[str, str]] = deque()
            for neighbor in adj[start]:
                if neighbor == start:
                    continue
                direct_neighbors.add(neighbor)
                if neighbor not in first_parent:
                    first_parent[neighbor] = start
                    queue.append((neighbor, start))

            while queue:
                node, _parent = queue.popleft()
                for neighbor in adj.get(node, []):
                    if neighbor == start:
                        continue
                    if neighbor not in first_parent:
                        first_parent[neighbor] = node
                        queue.append((neighbor, node))
                    elif first_parent[neighbor] != node:
                        # Skip if target has a direct edge from start —
                        # the direct join is the canonical path.
                        if neighbor in direct_neighbors:
                            continue
                        pair = (start, neighbor)
                        if pair not in reported:
                            reported.add(pair)
                            errors.append(
                                SemanticError(
                                    code="MULTIPATH_JOIN",
                                    message=(
                                        f"Multiple join paths from '{start}' to "
                                        f"'{neighbor}' (via '{first_parent[neighbor]}' "
                                        f"and '{node}'). "
                                        f"Join paths must be unambiguous."
                                    ),
                                    path=f"dataObjects.{start}.joins",
                                )
                            )

        return errors

    def _check_column_ref(
        self,
        ref: DataColumnRef,
        model: SemanticModel,
        *,
        subject: str,
        path: str,
    ) -> list[SemanticError]:
        """Validate one ``DataColumnRef``: both halves present, and both resolving.

        The JSON schema makes ``dataObject`` and ``column`` required, but the
        Pydantic type leaves both optional so models can be built in Python,
        and ``ModelStore.load_model`` does not run the schema. A missing half
        is not inert: codegen renders it as an empty identifier, so a ref
        without a column compiles to ``ORDER BY "Sales".""`` and one without a
        data object to ``ORDER BY ""."Product Name"``.
        """
        obj_name, col_name = ref.view, ref.column

        missing = [
            field for field, value in (("dataObject", obj_name), ("column", col_name)) if not value
        ]
        if missing:
            return [
                SemanticError(
                    code="INCOMPLETE_COLUMN_REF",
                    message=(
                        f"{subject} is missing {' and '.join(missing)}. A column "
                        f"reference needs both dataObject and column; an omitted "
                        f"one compiles to an empty SQL identifier."
                    ),
                    path=path,
                )
            ]

        if obj_name not in model.data_objects:
            return [
                SemanticError(
                    code="UNKNOWN_DATA_OBJECT",
                    message=f"{subject} references unknown data object '{obj_name}'",
                    path=path,
                )
            ]

        if col_name not in model.data_objects[obj_name].columns:
            return [
                SemanticError(
                    code="UNKNOWN_COLUMN",
                    message=(
                        f"{subject} references unknown column '{col_name}' "
                        f"in data object '{obj_name}'"
                    ),
                    path=path,
                )
            ]

        return []

    def _check_measures_resolve(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure measure column references resolve to actual data object columns."""
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            for i, col_ref in enumerate(measure.columns):
                errors.extend(
                    self._check_column_ref(
                        col_ref,
                        model,
                        subject=f"Measure '{name}' column[{i}]",
                        path=f"measures.{name}.columns[{i}]",
                    )
                )
        return errors

    #: Aggregations whose result stays in the neighbourhood of the source
    #: column's values, so a target too narrow for the column is too narrow for
    #: the answer. COUNT is absent because its magnitude is a row count and says
    #: nothing about the column, and so are the statistical aggregates, whose
    #: results are ratios rather than values.
    _SOURCE_SCALED_AGGREGATIONS = frozenset(
        {
            "sum",
            "avg",
            "min",
            "max",
            "any_value",
            "median",
            "percentile_cont",
            "percentile_disc",
            "first",
            "last",
            "mode",
        }
    )

    def _check_narrowing_data_types(self, model: SemanticModel) -> list[SemanticError]:
        """Warn when a measure's ``dataType`` cannot hold what its column can.

        OBML's ``int`` is a 64-bit integer, 19 digits, and a declared
        ``integer`` is 32 bits on every engine that has a distinct one. So
        ``dataType: integer`` over an ``int`` column is a narrowing the model
        states about its own data, and the value that outgrows it is answered
        differently by every engine: DuckDB, PostgreSQL, BigQuery, Databricks
        and Snowflake raise, MySQL saturates and ClickHouse wraps (#336, #356).

        **Integer targets only.** A decimal target is narrower than ``int`` on
        this arithmetic too - ``decimal(18, 2)`` holds 16 integer digits - but
        warning about those is noise rather than signal: ``decimal(18, 2)`` is
        what ``defaultNumericDataType`` hands out, and a quantity column typed
        ``int`` does not reach 10^16. Measured before restricting it: the rule
        without this fired eight times on ``examples/tpcds.obml.yml`` alone, all
        of them on quantities that cannot overflow, and a warning that fires on
        the project's own flagship model teaches readers to ignore warnings.
        Between two *integer* types the narrowing is unambiguous, which is the
        case this exists for.

        A warning rather than an error, because narrowing is a legitimate thing
        to ask for when the modeller knows the range, and because existing
        models declare it. What it removes is the silence.
        """
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            if not measure.data_type:
                continue
            if measure.aggregation.lower() not in self._SOURCE_SCALED_AGGREGATIONS:
                continue
            try:
                declared = parse_data_type(measure.data_type)
            except ValueError:
                continue  # Reported by the schema layer; not this check's business.
            if isinstance(declared, DecimalType):
                continue
            capacity = _integer_digits(declared)
            if capacity is None or capacity >= _INT64_DIGITS:
                continue
            for obj_name, col_name in _measure_source_columns(measure):
                obj = model.data_objects.get(obj_name)
                column = obj.columns.get(col_name) if obj else None
                if column is None or column.abstract_type is not DataType.INT:
                    continue
                errors.append(
                    SemanticError(
                        code=WarningCode.NARROWING_DATA_TYPE,
                        message=(
                            f"Measure '{name}' declares dataType "
                            f"'{measure.data_type}', which holds {capacity} integer "
                            f"digits, over column '{obj_name}.{col_name}' "
                            f"of type int, which holds {_INT64_DIGITS}"
                        ),
                        path=f"measures.{name}.dataType",
                        hint=(
                            "Widen dataType (bigint, or a decimal with more integer "
                            "digits) if the column can really reach those values. A "
                            "value that outgrows the declared type raises on most "
                            "engines, saturates on MySQL and wraps on ClickHouse."
                        ),
                        severity="warning",
                        context={
                            "measure": name,
                            "dataType": measure.data_type,
                            "column": f"{obj_name}.{col_name}",
                        },
                    )
                )
        return errors

    def _check_join_targets_exist(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure join targets reference existing data objects."""
        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for i, join in enumerate(obj.joins):
                join_path = f"dataObjects.{obj_name}.joins[{i}]"
                join_context = {"dataObject": obj_name, "joinTo": join.join_to}
                empty = [
                    key
                    for key, cols in (
                        ("columnsFrom", join.columns_from),
                        ("columnsTo", join.columns_to),
                    )
                    if not cols
                ]
                if empty:
                    errors.append(
                        SemanticError(
                            code="EMPTY_JOIN_COLUMNS",
                            message=(
                                f"Data object '{obj_name}' join[{i}] to "
                                f"'{join.join_to}' has empty {' and '.join(empty)}"
                            ),
                            path=f"{join_path}.{empty[0]}" if len(empty) == 1 else join_path,
                            hint=(
                                f"List the key columns of '{obj_name}' in columnsFrom "
                                f"and the columns of '{join.join_to}' they match in "
                                "columnsTo, in the same order."
                            ),
                            context=join_context,
                        )
                    )
                elif len(join.columns_from) != len(join.columns_to):
                    errors.append(
                        SemanticError(
                            code="JOIN_COLUMN_COUNT_MISMATCH",
                            message=(
                                f"Data object '{obj_name}' join[{i}] to "
                                f"'{join.join_to}' has "
                                f"{len(join.columns_from)} columnsFrom and "
                                f"{len(join.columns_to)} columnsTo"
                            ),
                            path=join_path,
                            hint=(
                                "columnsFrom and columnsTo pair up in order: list one "
                                f"column of '{join.join_to}' for each column of "
                                f"'{obj_name}'."
                            ),
                            context=join_context,
                        )
                    )
                if join.join_to not in model.data_objects:
                    errors.append(
                        SemanticError(
                            code="UNKNOWN_JOIN_TARGET",
                            message=(
                                f"Data object '{obj_name}' join[{i}] references "
                                f"unknown data object '{join.join_to}'"
                            ),
                            path=f"dataObjects.{obj_name}.joins[{i}]",
                        )
                    )
                else:
                    # Validate join columns exist
                    for col_name in join.columns_from:
                        if col_name not in obj.columns:
                            errors.append(
                                SemanticError(
                                    code="UNKNOWN_JOIN_COLUMN",
                                    message=(
                                        f"Data object '{obj_name}' join[{i}] columnsFrom "
                                        f"references unknown column '{col_name}'"
                                    ),
                                    path=f"dataObjects.{obj_name}.joins[{i}].columnsFrom",
                                )
                            )
                    target_obj = model.data_objects[join.join_to]
                    for col_name in join.columns_to:
                        if col_name not in target_obj.columns:
                            errors.append(
                                SemanticError(
                                    code="UNKNOWN_JOIN_COLUMN",
                                    message=(
                                        f"Data object '{obj_name}' join[{i}] columnsTo "
                                        f"references unknown column '{col_name}' "
                                        f"in data object '{join.join_to}'"
                                    ),
                                    path=f"dataObjects.{obj_name}.joins[{i}].columnsTo",
                                )
                            )
        return errors

    def _check_references_resolve(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure dimension references resolve."""
        errors: list[SemanticError] = []
        for name, dim in model.dimensions.items():
            errors.extend(
                self._check_column_ref(
                    DataColumnRef(view=dim.view, column=dim.column),
                    model,
                    subject=f"Dimension '{name}'",
                    path=f"dimensions.{name}",
                )
            )
        return errors

    _NUMERIC_TYPES = {DataType.INT, DataType.FLOAT, DataType.DECIMAL}

    def _check_time_grain_on_temporal_columns(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure timeGrain is only set when the underlying column is temporal.

        ``timeGrain`` compiles to ``date_trunc(grain, column)``, which fails at
        runtime if the column's abstractType is not date/timestamp/timestamp_tz.
        Reject at model-load time so the error surfaces during validation rather
        than during the first query.

        A query can name a grain of its own, which no model ever declared, so
        the resolver holds a ``dimension:grain`` override to this same rule.
        """
        errors: list[SemanticError] = []
        for name, dim in model.dimensions.items():
            if dim.time_grain is None:
                continue
            obj_name = dim.view
            col_name = dim.column
            if not obj_name or not col_name:
                continue
            obj = model.data_objects.get(obj_name)
            if obj is None or col_name not in obj.columns:
                # Caught by _check_references_resolve.
                continue
            col = obj.columns[col_name]
            if col.abstract_type not in DATE_BEARING_TYPES:
                errors.append(
                    SemanticError(
                        code="TIME_GRAIN_ON_NON_TEMPORAL",
                        message=(
                            f"Dimension '{name}' has timeGrain "
                            f"'{dim.time_grain.value}' but underlying column "
                            f"'{obj_name}.{col_name}' has abstractType "
                            f"'{col.abstract_type.value}'. timeGrain requires "
                            f"the column to be date, timestamp, or timestamp_tz. "
                            f"Drop timeGrain, fix the column's abstractType, or "
                            f"define a computed column with to_date()."
                        ),
                        path=f"dimensions.{name}",
                    )
                )
        return errors

    def _check_result_type_holds_the_grain(self, model: SemanticModel) -> list[SemanticError]:
        """Reject a declared type that cannot hold the bucket the grain makes.

        A temporal ``resultType`` is emitted as a CAST around the truncation,
        and that cast sits in the GROUP BY as well as in the projection. So a
        declaration narrower than the grain does not merely relabel the column,
        it merges buckets and changes the measures - silently, because nothing
        about it is a SQL error:

        - ``timeGrain: hour`` with ``resultType: date`` drops the time, so
          09:00 and 10:00 on one day become a single row whose total is the sum
          of both.
        - ``resultType: time`` drops the date, so the same hour on different
          days collapses together; over a month grain every row in the model
          becomes one bucket at ``00:00:00``.

        The reverse is harmless and stays allowed: a month grain declared
        ``timestamp`` is a date at midnight, and nothing is lost by carrying
        the zeros.

        The rule itself is ``models.semantic.result_type_holds_grain``, because
        a query may name a grain the model never declared: ``dimension:grain``
        overrides what the dimension says, and the resolver holds that grain to
        the same rule.
        """
        errors: list[SemanticError] = []
        for name, dim in model.dimensions.items():
            grain = dim.time_grain
            declared = dim.result_type
            if grain is None or result_type_holds_grain(grain, declared):
                continue
            keeps = "timestamp" if grain in SUB_DAY_GRAINS else "date or timestamp"
            errors.append(
                SemanticError(
                    code="RESULT_TYPE_LOSES_GRAIN",
                    message=(
                        f"Dimension '{name}' has timeGrain '{grain.value}' but "
                        f"resultType '{declared.value}', which cannot hold it: "
                        f"{self._why_it_cannot_hold(grain, declared)} Declare "
                        f"{keeps}, or use the grain the type implies."
                    ),
                    path=f"dimensions.{name}",
                )
            )
        return errors

    def _check_held_grains(self, model: SemanticModel) -> list[SemanticError]:
        """Refuse a grain finer than the one a column's values already hold.

        A column of month starts - declared ``grain: month``, or a computed
        ``date_trunc('month', ...)`` - truncated to a day returns the month
        starts, one row per month under a label that says day. Nothing about
        it is a SQL error, so it is refused here, for every grain the model
        names over such a column: a dimension's ``timeGrain``, a reaggregate
        metric's ``per`` grain, a period-over-period metric's grain and a
        cumulative metric's ``grainToDate``. A query's own ``dimension:grain``
        is held to it by the resolver.

        A declared ``grain`` also needs a date-bearing column, as a
        ``timeGrain`` does.
        """
        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for col_name, col in obj.columns.items():
                if col.grain is not None and col.abstract_type not in DATE_BEARING_TYPES:
                    errors.append(
                        SemanticError(
                            code="TIME_GRAIN_ON_NON_TEMPORAL",
                            message=(
                                f"Column '{obj_name}.{col_name}' declares grain "
                                f"'{col.grain.value}' but has abstractType "
                                f"'{col.abstract_type.value}'. A grain requires the "
                                f"column to be date, timestamp, or timestamp_tz."
                            ),
                            path=f"dataObjects.{obj_name}.columns.{col_name}",
                        )
                    )

        def check(dim_name: str, grain: TimeGrain, what: str, path: str) -> None:
            dim = model.dimensions.get(dim_name)
            obj = model.data_objects.get(dim.view) if dim and dim.view else None
            column = obj.columns.get(dim.column) if obj and dim else None
            held = column.held_grain if column else None
            if held is None or dim is None or grain_derives(grain, held, model.fiscal_start_month):
                return
            errors.append(
                SemanticError(
                    code="GRAIN_FINER_THAN_DECLARED",
                    message=(
                        f"{what} asks for grain '{grain.value}' of dimension "
                        f"'{dim_name}', but column '{dim.view}.{dim.column}' holds "
                        f"'{held.value}' values: {held_grain_cost(grain, held)}"
                    ),
                    path=path,
                )
            )

        for name, dim in model.dimensions.items():
            if dim.time_grain is not None:
                check(name, dim.time_grain, f"Dimension '{name}'", f"dimensions.{name}")
        for name, met in model.metrics.items():
            if met.type is MetricType.REAGGREGATE:
                for entry in met.per:
                    dim_name, _, grain_text = entry.rpartition(":")
                    if entry not in model.dimensions and dim_name and grain_text in TimeGrain:
                        check(
                            dim_name,
                            TimeGrain(grain_text),
                            f"Reaggregate metric '{name}'",
                            f"metrics.{name}.per",
                        )
            elif met.type is MetricType.PERIOD_OVER_PERIOD and met.period_over_period:
                pop = met.period_over_period
                check(
                    pop.time_dimension,
                    pop.grain,
                    f"Period-over-period metric '{name}'",
                    f"metrics.{name}.periodOverPeriod",
                )
            elif met.type is MetricType.CUMULATIVE and met.time_dimension and met.grain_to_date:
                # The running total restarts per grainToDate bucket of the time
                # dimension: weeks of month starts put each month in the week
                # its first day falls in.
                check(
                    met.time_dimension,
                    TimeGrain(met.grain_to_date.value),
                    f"Cumulative metric '{name}'",
                    f"metrics.{name}.grainToDate",
                )
        return errors

    def _check_reaggregate_per_grains(self, model: SemanticModel) -> list[SemanticError]:
        """Hold a reaggregate metric's ``per: [name:grain]`` to the dimension rules.

        A ``per`` grain groups the first stage by that bucket exactly as a query's
        ``dimension:grain`` would, so it needs a date-bearing column and a
        ``resultType`` that can hold the bucket - the two checks above, applied to
        a grain the dimension never declared.
        """
        errors: list[SemanticError] = []
        for name, met in model.metrics.items():
            if met.type is not MetricType.REAGGREGATE:
                continue
            path = f"metrics.{name}.per"
            for entry in met.per:
                dim_name, _, grain_text = entry.rpartition(":")
                if entry in model.dimensions or not dim_name:
                    continue
                dim = model.dimensions.get(dim_name)
                obj = model.data_objects.get(dim.view) if dim and dim.view else None
                if (
                    dim is None
                    or obj is None
                    or dim.column not in obj.columns
                    or grain_text not in TimeGrain
                ):
                    # Unknown names and grains are reported by the parser.
                    continue
                grain = TimeGrain(grain_text)
                column = obj.columns[dim.column]
                if column.abstract_type not in DATE_BEARING_TYPES:
                    errors.append(
                        SemanticError(
                            code="TIME_GRAIN_ON_NON_TEMPORAL",
                            message=(
                                f"Reaggregate metric '{name}' groups by '{entry}' but "
                                f"column '{dim.view}.{dim.column}' has abstractType "
                                f"'{column.abstract_type.value}'. A time grain requires "
                                f"the column to be date, timestamp, or timestamp_tz."
                            ),
                            path=path,
                        )
                    )
                elif not result_type_holds_grain(grain, dim.result_type):
                    keeps = "timestamp" if grain in SUB_DAY_GRAINS else "date or timestamp"
                    errors.append(
                        SemanticError(
                            code="RESULT_TYPE_LOSES_GRAIN",
                            message=(
                                f"Reaggregate metric '{name}' groups by '{entry}' but "
                                f"dimension '{dim_name}' declares resultType "
                                f"'{dim.result_type.value}', which cannot hold it: "
                                f"{self._why_it_cannot_hold(grain, dim.result_type)} "
                                f"Declare {keeps}, or use the grain the type implies."
                            ),
                            path=path,
                        )
                    )
        return errors

    @staticmethod
    def _why_it_cannot_hold(grain: TimeGrain, declared: DataType) -> str:
        """What the declaration costs, which is not the same in both cases.

        A cast target drops part of the bucket in the GROUP BY, so it changes
        the measures. ``time_tz`` is not a cast target, so nothing merges and
        the numbers stay right - the dimension simply answers a date-bearing
        value under a label that cannot describe one.
        """
        if declared not in CASTABLE_TEMPORAL_TYPES:
            return (
                f"a grain always carries a date. OBML has no cast target for "
                f"'{declared.value}', so nothing would merge, but the dimension "
                f"would answer a date-bearing value under a label for a time."
            )
        if grain in SUB_DAY_GRAINS and declared is DataType.DATE:
            lost = "the time of day"
        else:
            lost = "the date"
        return (
            f"{lost} would be dropped. The cast is applied in the GROUP BY as "
            f"well, so buckets would merge and the measures would change without "
            f"an error."
        )

    def _check_num_class_on_numeric_columns(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure numClass is only set on numeric columns (int or float)."""
        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for col_name, col in obj.columns.items():
                if col.num_class and col.abstract_type not in self._NUMERIC_TYPES:
                    errors.append(
                        SemanticError(
                            code="NUM_CLASS_ON_NON_NUMERIC",
                            message=(
                                f"Column '{col_name}' in data object '{obj_name}' "
                                f"has numClass '{col.num_class}' but abstractType "
                                f"'{col.abstract_type}' is not numeric (int or float)"
                            ),
                            path=f"dataObjects.{obj_name}.columns.{col_name}",
                        )
                    )
        return errors

    def _check_distinct_within_group(self, model: SemanticModel) -> list[SemanticError]:
        """Reject ``distinct: true`` + a ``withinGroup`` that is not the aggregated column.

        SQL restricts a DISTINCT aggregate's ORDER BY to expressions that appear
        in its argument list: the engine sorts the deduplicated values, so it
        cannot order them by something it has just collapsed away. Postgres,
        DuckDB and BigQuery all reject it outright ("In a DISTINCT aggregate,
        ORDER BY expressions must appear in the argument list").

        Without this check the model loads happily and every query touching the
        measure fails at execution time with a driver-level binder error, which
        points at generated SQL rather than at the two lines of OBML that caused
        it.
        """
        errors: list[SemanticError] = []
        for measure_name, measure in model.measures.items():
            if not measure.distinct or measure.within_group is None:
                continue

            ordered = measure.within_group.column
            ordered_ref = (ordered.view or "", ordered.column or "")
            if ordered_ref in self._aggregated_column_refs(measure):
                continue

            aggregated = self._describe_aggregated_columns(measure)
            errors.append(
                SemanticError(
                    code="WITHIN_GROUP_NOT_IN_DISTINCT_ARGS",
                    message=(
                        f"Measure '{measure_name}' is DISTINCT but orders by "
                        f"'{ordered_ref[0]}.{ordered_ref[1]}', which is not among the "
                        f"columns it aggregates ({aggregated}). A DISTINCT aggregate "
                        f"can only be ordered by an expression in its argument list, "
                        f"so this fails at execution time on Postgres, DuckDB and "
                        f"BigQuery among others."
                    ),
                    path=f"measures.{measure_name}.withinGroup",
                    hint=(
                        "Order by the aggregated column itself, or drop "
                        "`distinct: true` if the ordering matters more than "
                        "deduplication."
                    ),
                )
            )
        return errors

    @staticmethod
    def _aggregated_column_refs(measure: Measure) -> set[tuple[str, str]]:
        """The ``(dataObject, column)`` pairs that form a measure's aggregate argument.

        Only a bare column reference can be matched against a ``withinGroup``
        column. An ``expression`` that computes something (``a || b``) aggregates
        that computed value, not its parts, so ordering by any single part is
        still outside the argument list — hence the empty set.
        """
        if measure.columns:
            return {(c.view or "", c.column or "") for c in measure.columns}
        if measure.expression:
            body = measure.expression.strip()
            refs = find_qualified_refs(body)
            if len(refs) == 1 and QUALIFIED_COLUMN_REF.fullmatch(body) is not None:
                return {refs[0]}
        return set()

    @staticmethod
    def _describe_aggregated_columns(measure: Measure) -> str:
        refs = SemanticValidator._aggregated_column_refs(measure)
        if refs:
            return ", ".join(f"'{obj}.{col}'" for obj, col in sorted(refs))
        return "a computed expression, which cannot be matched by column"

    def _check_measure_filter_refs(self, model: SemanticModel) -> list[SemanticError]:
        """Verify that measure filter columns reference existing data objects and columns."""
        errors: list[SemanticError] = []
        for meas_name, measure in model.measures.items():
            for fi in measure.filters:
                self._validate_filter_item(fi, model, meas_name, errors)
        return errors

    def _validate_filter_item(
        self,
        item: MeasureFilterItem,
        model: SemanticModel,
        meas_name: str,
        errors: list[SemanticError],
    ) -> None:
        """Recursively validate a measure filter item."""
        if isinstance(item, MeasureFilter):
            for fv in item.values:
                if fv.is_inexact_decimal:
                    given = fv.value_float if fv.value_float is not None else fv.value_string
                    errors.append(
                        SemanticError(
                            code="INEXACT_DECIMAL_VALUE",
                            message=(
                                f"Measure '{meas_name}' decimal filter value {given!r} "
                                f"is not an exact number: either text that is not a finite "
                                f"number, or a binary float without the digits it was "
                                f"written with, which may have been rounded. Give the "
                                f"digits as text, e.g. valueString: '1.05'."
                            ),
                            path=f"measures.{meas_name}.filters",
                        )
                    )
            if item.column is None:
                return
            view, column = item.column.view, item.column.column
            # An omitted half reaches codegen as an empty identifier, the same
            # way it does for a dimension or a withinGroup column.
            missing = [
                field for field, value in (("dataObject", view), ("column", column)) if not value
            ]
            if missing or not view or not column:
                errors.append(
                    SemanticError(
                        code="INCOMPLETE_COLUMN_REF",
                        message=(
                            f"Measure '{meas_name}' filter is missing "
                            f"{' and '.join(missing)}. A column reference needs both "
                            f"dataObject and column; an omitted one compiles to an "
                            f"empty SQL identifier."
                        ),
                        path=f"measures.{meas_name}.filters",
                    )
                )
                return
            obj = model.data_objects.get(view)
            if not obj:
                errors.append(
                    SemanticError(
                        code="UNKNOWN_FILTER_DATA_OBJECT",
                        message=(
                            f"Measure '{meas_name}' filter references unknown data object '{view}'"
                        ),
                        path=f"measures.{meas_name}.filters",
                    )
                )
                return
            if column not in obj.columns:
                errors.append(
                    SemanticError(
                        code="UNKNOWN_FILTER_COLUMN",
                        message=(
                            f"Measure '{meas_name}' filter references unknown "
                            f"column '{column}' in '{view}'"
                        ),
                        path=f"measures.{meas_name}.filters",
                    )
                )
        elif isinstance(item, MeasureFilterGroup):
            for child in item.filters:
                self._validate_filter_item(child, model, meas_name, errors)

    def _check_within_group_refs(self, model: SemanticModel) -> list[SemanticError]:
        """Verify that a ``withinGroup`` ordering column exists.

        ``withinGroup`` is the one ``DataColumnRef`` site on a measure that no
        other check covers: ``columns:`` goes through
        :meth:`_check_measures_resolve` and filter columns through
        :meth:`_check_measure_filter_refs`. Left unchecked, a typo compiles
        straight into ``ORDER BY "Sales"."no_such_col"`` inside the LISTAGG and
        only fails at the database.
        """
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            if measure.within_group is None:
                continue
            errors.extend(
                self._check_column_ref(
                    measure.within_group.column,
                    model,
                    subject=f"Measure '{name}' withinGroup",
                    path=f"measures.{name}.withinGroup",
                )
            )
        return errors

    def _check_computed_column_refs(self, model: SemanticModel) -> list[SemanticError]:
        """Ensure a computed column's references name columns that exist.

        Two forms, checked the same way: ``{name}`` must name a sibling column
        of the same data object, and ``{[Data Object].[Column]}`` must name a
        column of a data object the model declares.

        A reference the compiler cannot resolve is not dropped and not
        reported — it survives into codegen as a *string literal*, so
        ``{amount} * {no_such_col}`` emits ``"Sales"."amount" * 'no_such_col'``,
        and a qualified reference to nothing emits the labels as identifiers.
        The model validates clean and the wrongness surfaces, at best, as a
        type error from the database.
        """
        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for col_name, col in obj.columns.items():
                if not col.expression:
                    continue
                path = f"dataObjects.{obj_name}.columns.{col_name}.expression"
                for ref in find_placeholders(col.expression):
                    if ref in obj.columns:
                        continue
                    errors.append(
                        SemanticError(
                            code="UNKNOWN_COLUMN_IN_EXPRESSION",
                            message=(
                                f"Computed column '{col_name}' in data object "
                                f"'{obj_name}' references unknown column '{ref}'"
                            ),
                            path=path,
                            hint=(
                                "A computed column's {placeholder} must name another "
                                f"column of '{obj_name}'. To reference a column of a "
                                "different data object, use the "
                                "{[Data Object].[Column]} form instead."
                            ),
                        )
                    )
                for ref_object, ref_column in find_qualified_refs(col.expression):
                    target = model.data_objects.get(ref_object)
                    if target is None:
                        errors.append(
                            SemanticError(
                                code="UNKNOWN_DATA_OBJECT_IN_EXPRESSION",
                                message=(
                                    f"Computed column '{col_name}' in data object "
                                    f"'{obj_name}' references unknown data object "
                                    f"'{ref_object}'"
                                ),
                                path=path,
                            )
                        )
                    elif ref_column not in target.columns:
                        errors.append(
                            SemanticError(
                                code="UNKNOWN_COLUMN_IN_EXPRESSION",
                                message=(
                                    f"Computed column '{col_name}' in data object "
                                    f"'{obj_name}' references unknown column "
                                    f"'{ref_column}' in data object '{ref_object}'"
                                ),
                                path=path,
                            )
                        )
        return errors

    @staticmethod
    def _check_query_timezone_coverage(model: SemanticModel) -> list[SemanticError]:
        """Warn when a query time zone cannot reach the model's naive columns.

        ``queryTimezone`` converts timestamp columns so the model, not the
        warehouse session, decides which day or week a row falls in. A column
        that carries no zone cannot be converted until the model says which
        zone it was written in, which is what ``defaultTimezone`` states, and
        the session's own zone is not an answer: it is a fact about the
        connection rather than about the data, and reading it into the SQL
        would make the same query mean different things on different
        connections.

        So those columns are left alone, and this says so rather than leaving
        a model half-converted in silence.
        """
        settings = model.settings
        if settings is None or not settings.query_timezone or settings.default_timezone:
            return []
        naive = [
            f"{obj_name}.{col_name}"
            for obj_name, obj in model.data_objects.items()
            for col_name, col in obj.columns.items()
            if col.abstract_type is DataType.TIMESTAMP
        ]
        if not naive:
            return []
        return [
            SemanticError(
                code=WarningCode.UNDECLARED_TIMESTAMP_ZONE,
                message=(
                    f"settings.queryTimezone is '{settings.query_timezone}', but "
                    f"{len(naive)} timestamp column(s) carry no time zone and "
                    f"settings.defaultTimezone does not say which zone they were "
                    f"written in, so they are read as the warehouse session sees "
                    f"them: {', '.join(sorted(naive)[:5])}"
                ),
                path="settings.queryTimezone",
                hint=(
                    "Set settings.defaultTimezone to the zone those columns are "
                    "stored in, or declare the columns as timestamp_tz if they "
                    "carry one."
                ),
                severity="warning",
                context={"columns": sorted(naive)},
            )
        ]

    @staticmethod
    def _expression_bodies(model: SemanticModel) -> Iterator[tuple[str, str, str]]:
        """``(path, subject, expression)`` for every expression body in *model*.

        The three places an author can write one: a computed column, a measure
        expression, and a metric formula.
        """
        for obj_name, obj in model.data_objects.items():
            for col_name, col in obj.columns.items():
                if col.expression:
                    yield (
                        f"dataObjects.{obj_name}.columns.{col_name}.expression",
                        f"Computed column '{col_name}' in data object '{obj_name}'",
                        col.expression,
                    )
        for measure_name, measure in model.measures.items():
            if measure.expression:
                yield (
                    f"measures.{measure_name}.expression",
                    f"Measure '{measure_name}'",
                    measure.expression,
                )
        for metric_name, metric in model.metrics.items():
            if metric.expression:
                yield (
                    f"metrics.{metric_name}.expression",
                    f"Metric '{metric_name}'",
                    metric.expression,
                )

    def _check_expanded_sizes(self, model: SemanticModel) -> list[SemanticError]:
        """No expression, nor all of them together, may expand past what can be built.

        A computed column is inlined wherever it is named, so one that names
        another twice doubles it, and a chain of thirty such columns is a
        billion tokens from a model of a few kilobytes. Sizes are added up from
        the columns a body names, each tokenized once and none expanded.

        Only the first expression of a chain to pass the limit is reported: what
        reads it is too large for that reason. A cycle has no size and is
        :meth:`_check_no_cyclic_computed_columns`'s to report.
        """
        from orionbelt.compiler.expr_parser import (
            MAX_EXPANDED_TOKENS,
            tokenize_measure_expression,
        )
        from orionbelt.compiler.resolution import qualified_column_expression

        Key = tuple[str, str]  # noqa: N806 - a type alias
        too_large = MAX_EXPANDED_TOKENS + 1
        own: dict[Key, int] = {}
        named: dict[Key, list[Key]] = {}
        readers: dict[Key, list[Key]] = {}
        for obj_name, obj in model.data_objects.items():
            for col_name, column in obj.columns.items():
                if not column.expression:
                    continue
                key = (obj_name, col_name)
                named[key] = []
                body = qualified_column_expression(column, obj)
                own[key] = len(tokenize_measure_expression(body, model, inlined=named[key]))
                for ref in set(named[key]):
                    readers.setdefault(ref, []).append(key)

        sizes: dict[Key, int] = {}

        def expanded(count: int, refs: list[Key]) -> int:
            """*count* tokens with each reference replaced by its column's, capped."""
            for ref in refs:
                column = model.data_objects[ref[0]].columns[ref[1]]
                # In place of one token: the body, its parentheses and, for a
                # declared date, the marker that reads it as one.
                count += sizes[ref] + 1 + (column.abstract_type == DataType.DATE)
            return min(count, too_large)

        # Leaves first; a column on a cycle, or reading one, is never ready.
        waiting = {key: len(set(refs)) for key, refs in named.items()}
        ready = deque(key for key, count in waiting.items() if count == 0)
        while ready:
            key = ready.popleft()
            sizes[key] = expanded(own[key], named[key])
            for reader in readers.get(key, []):
                waiting[reader] -= 1
                if waiting[reader] == 0:
                    ready.append(reader)

        errors: list[SemanticError] = []
        hint = (
            "A computed column is written out wherever it is named, so naming one "
            "twice doubles it. Compute the shared part in the source view."
        )

        def report(subject: str, path: str) -> None:
            errors.append(
                SemanticError(
                    code="EXPRESSION_TOO_LARGE",
                    message=(
                        f"{subject} expands to more than {MAX_EXPANDED_TOKENS:,} tokens "
                        f"with the computed columns it names."
                    ),
                    path=path,
                    hint=hint,
                )
            )

        for key, size in sizes.items():
            if size == too_large and all(sizes[ref] < too_large for ref in named[key]):
                report(
                    f"Computed column '{key[1]}' in data object '{key[0]}'",
                    f"dataObjects.{key[0]}.columns.{key[1]}.expression",
                )
        total = sum(sizes.values())
        for name, measure in model.measures.items():
            if not measure.expression:
                continue
            refs: list[Key] = []
            count = len(tokenize_measure_expression(measure.expression, model, inlined=refs))
            if any(ref not in sizes for ref in refs):
                continue
            size = expanded(count, refs)
            total += size
            if size == too_large and all(sizes[ref] < too_large for ref in refs):
                report(f"Measure '{name}'", f"measures.{name}.expression")
        if not errors and total > _MAX_MODEL_TOKENS:
            errors.append(
                SemanticError(
                    code="EXPRESSION_TOO_LARGE",
                    message=(
                        f"The model's computed columns and measure expressions expand to "
                        f"more than {_MAX_MODEL_TOKENS:,} tokens together."
                    ),
                    path="dataObjects",
                    hint=hint,
                )
            )
        return errors

    def _refused_computed_columns(self, model: SemanticModel) -> dict[tuple[str, str], Exception]:
        """Every computed column whose body the expression parser refuses.

        Keyed by ``(data object, column)``, carrying what the parser said, so
        the column's own check can report it and the measure check can tell a
        measure that merely *reads* such a column from one that is itself
        malformed.

        A cycle is left out: :meth:`_check_no_cyclic_computed_columns` names
        both ends of it rather than wherever the recursion happened to stop.
        """
        # Imported here rather than at module scope: the tokenizer lives in the
        # compiler, and the parser package does not depend on it to be imported.
        # It is the compiler's own entry point on purpose - a check that parsed
        # the body its own way could answer differently from the code that has
        # to build it.
        from orionbelt.compiler.resolution import parse_column_expression

        refused: dict[tuple[str, str], Exception] = {}
        for obj_name, obj in model.data_objects.items():
            for col_name, column in obj.columns.items():
                if not column.expression:
                    continue
                try:
                    parse_column_expression(column, obj, model)
                except RecursionError:
                    continue
                except Exception as exc:  # noqa: BLE001 - any parse failure, reported as one
                    refused[(obj_name, col_name)] = exc
        return refused

    def _check_computed_column_expressions(
        self,
        model: SemanticModel,
        refused: dict[tuple[str, str], Exception],
        already_reported: set[str],
    ) -> list[SemanticError]:
        """A computed column's expression has to parse, or the column is nothing.

        A computed column *is* its expression: there is no ``code`` to fall back
        to, so a body the parser cannot read leaves nothing to select. The
        compiler used to invent something anyway - a reference to the column's
        display name, as though it were a physical column - and the model
        loaded, the query compiled, ``sql_valid`` came back true, and the
        database rejected a statement naming an object that only exists in the
        model (#359).

        Reported here as well as at compile time so it reaches whoever wrote the
        model rather than whoever runs the report. Reachable through ordinary
        SQL the format invites: ``||``, ``INTERVAL``, ``CAST(x AS t)`` (#355)
        and the simple ``CASE`` form (#360) are all bodies the parser does not
        take today.

        A cycle is left to :meth:`_check_no_cyclic_computed_columns`, which
        names both ends of it rather than wherever the recursion happened to
        stop, and an unresolvable reference to
        :meth:`_check_computed_column_refs` - *already_reported* carries the
        paths it claimed. Both of those fail to parse too, and neither is
        better described as a syntax error.
        """
        errors: list[SemanticError] = []
        for (obj_name, col_name), exc in refused.items():
            path = f"dataObjects.{obj_name}.columns.{col_name}.expression"
            if path in already_reported:
                continue
            errors.append(
                SemanticError(
                    code="INVALID_COLUMN_EXPRESSION",
                    message=(
                        f"Computed column '{col_name}' in data object "
                        f"'{obj_name}' has invalid expression: {exc}"
                    ),
                    path=path,
                    hint=(
                        "The expression parser reads a subset of SQL. A "
                        "construct it does not accept has to be written "
                        "another way, or moved into the source view."
                    ),
                    context={"dataObject": obj_name, "column": col_name},
                )
            )
        return errors

    def _check_no_aggregates_in_computed_columns(
        self, model: SemanticModel, refused_columns: set[tuple[str, str]]
    ) -> list[SemanticError]:
        """A computed column is row-level: no aggregate, no window inside it.

        A column is read once per row, and becomes a dimension, a filter or a
        measure's argument. An aggregate in its body made the dimension an
        aggregate too: ``CASE WHEN SUM(amount) > 250 ...`` as a dimension went
        into the SELECT beside the measures, ``GROUP BY ALL`` took it for one
        of them, and the query returned a single row over the whole table
        without a word - on the engines that accept the SQL at all. A grouped
        value belongs in a measure, a band over one in a ``reaggregate``
        metric with ``having``.

        Parsed with the compiler's own entry point, as the parse check is; a
        body that does not parse is that check's to report.
        """
        from orionbelt.ast.nodes import BinaryOp, Expr, FunctionCall, WindowFunction
        from orionbelt.compiler.expr_rewrite import map_nodes
        from orionbelt.compiler.resolution import parse_column_expression

        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for col_name, column in obj.columns.items():
                if not column.expression or (obj_name, col_name) in refused_columns:
                    continue
                try:
                    body = parse_column_expression(column, obj, model)
                except Exception:  # noqa: BLE001 - reported by the parse check
                    continue
                found: list[str] = []
                # Calls compared with as a quantifier (see ``_QUANTIFIERS``),
                # seen at their comparison before the walk reaches them.
                quantifiers: set[int] = set()

                def note(
                    node: Expr, found: list[str] = found, quantifiers: set[int] = quantifiers
                ) -> Expr | None:
                    if (
                        isinstance(node, BinaryOp)
                        and node.op.upper() in _COMPARISONS
                        and isinstance(node.right, FunctionCall)
                        and node.right.name.upper() in _QUANTIFIERS
                        and len(node.right.args) == 1
                        and _is_list_valued(node.right.args[0])
                    ):
                        quantifiers.add(id(node.right))
                    if isinstance(node, WindowFunction):
                        found.append(f"{node.func_name.upper()}() OVER")
                    elif isinstance(node, FunctionCall) and (
                        _is_aggregate_name(node.name)
                        or (node.name.upper() in _QUANTIFIERS and id(node) not in quantifiers)
                    ):
                        found.append(node.name.upper())
                    return None

                map_nodes(body, note)
                if not found:
                    continue
                listed = ", ".join(sorted(set(found)))
                errors.append(
                    SemanticError(
                        code="AGGREGATE_IN_COLUMN_EXPRESSION",
                        message=(
                            f"Computed column '{col_name}' in data object '{obj_name}' "
                            f"aggregates ({listed}). A computed column is read once per "
                            f"row; as a dimension its aggregate is taken for a measure, "
                            f"and the query returns one row over everything."
                        ),
                        path=f"dataObjects.{obj_name}.columns.{col_name}.expression",
                        hint=(
                            "Aggregate in a measure instead. To band rows by a grouped "
                            "value, use a reaggregate metric with 'having'."
                            + (
                                " To compare with each element of a list, write "
                                "'= SOME(...)': 'ANY(...)' is ClickHouse's any() "
                                "aggregate, and a model is read the same on every engine."
                                if _AMBIGUOUS_ANY in found
                                else ""
                            )
                            + (
                                " 'SOME' / 'ALL' is a quantifier only compared with a "
                                "list built by a list function ('x = SOME(RANGE(...))'); "
                                "over anything else it is Databricks' some() aggregate."
                                if _QUANTIFIERS & set(found)
                                else ""
                            )
                        ),
                        context={"dataObject": obj_name, "column": col_name},
                    )
                )
        return errors

    @staticmethod
    def _model_without(
        model: SemanticModel, refused_columns: set[tuple[str, str]]
    ) -> SemanticModel:
        """*model* with the body of each refused computed column dropped.

        Such a column then reads as a plain column reference - the parser takes
        one anywhere it takes an expression - which is what a body that cannot
        be read has to stand for while another expression is being judged.

        Copied rather than mutated, and only along the path to a refused
        column: the model belongs to whoever asked for validation, and this is
        a probe.
        """
        objects = dict(model.data_objects)
        for obj_name, col_name in refused_columns:
            obj = objects.get(obj_name)
            if obj is None or col_name not in obj.columns:
                continue
            columns = dict(obj.columns)
            columns[col_name] = columns[col_name].model_copy(update={"expression": None})
            objects[obj_name] = obj.model_copy(update={"columns": columns})
        return model.model_copy(update={"data_objects": objects})

    def _check_measure_expressions(
        self, model: SemanticModel, refused_columns: set[tuple[str, str]]
    ) -> list[SemanticError]:
        """A measure expression has to parse, the way a computed column's does.

        A computed column whose body does not parse is refused at load
        (``INVALID_COLUMN_EXPRESSION``); a measure carrying the same body was
        accepted, and the failure arrived when someone selected the measure -
        as a bare ``ValueError`` out of the tokenizer, which the query handler
        has no branch for, so it left the route as a 500 rather than a 422
        naming the measure. Two authors writing the same malformed expression
        in two places got a model-load error and a server error.

        Parsed through the compiler's own entry points, for the reason the
        computed-column check gives: a validator that parsed the body its own
        way could answer differently from the code that has to build it.

        Two faults belonging to another check are neutralized rather than
        skipped, so that what is left to fail is the measure's own syntax:

        * a reference the scanner cannot read, which
          :func:`expression_without_malformed_refs` stands in a factor for;
        * a computed column the parser already refused - the tokenizer inlines
          such a body in place, so one bad column would otherwise multiply into
          an error per measure that reads it. *refused_columns* names them and
          :meth:`_model_without` lets them stand for themselves.

        Skipping the measure whole was the first shape of both, and it hid an
        unrelated syntax error in the same body until the author fixed the
        other fault and reloaded. An author sees both in one pass instead.
        """
        from orionbelt.compiler.expr_parser import (
            parse_expression,
            tokenize_measure_expression,
        )

        probe = self._model_without(model, refused_columns) if refused_columns else model
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            if not measure.expression:
                continue
            # A botched reference is reported once, by the check that names
            # the bracket - "missing ']' on column" is the useful half of that
            # pair - so it stands for a plain factor here and the rest of the
            # body is still judged on its own syntax.
            body = expression_without_malformed_refs(measure.expression)
            try:
                parse_expression(tokenize_measure_expression(body, probe))
            except RecursionError:
                continue
            except Exception as exc:  # noqa: BLE001 - any parse failure, reported as one
                errors.append(
                    SemanticError(
                        code="INVALID_MEASURE_EXPRESSION",
                        message=f"Measure '{name}' has invalid expression: {exc}",
                        path=f"measures.{name}.expression",
                        hint=(
                            "The expression parser reads a subset of SQL. A "
                            "construct it does not accept has to be written "
                            "another way, or moved into the source view."
                        ),
                        context={"measure": name},
                    )
                )
        return errors

    def _check_expression_functions(self, model: SemanticModel) -> list[SemanticError]:
        """Reject a portable-catalog function called with the wrong arity.

        Expression bodies used to be pass-through in both directions: any
        ``IDENT(`` became a function call and every dialect emitted it
        verbatim, so ``substring({Zip}, 1, 5, 9)`` validated clean and failed
        at the database — on whichever engine the query happened to run.

        Only functions the catalog defines (``models/functions.py``) are
        checked. Everything else stays the escape hatch it has always been:
        the catalog cannot know a vendor function's arity, and rejecting names
        it does not carry would break every model written before it existed.
        """
        errors: list[SemanticError] = []
        portable = (
            model.settings is not None and model.settings.expression_mode is ExpressionMode.PORTABLE
        )
        for path, subject, expression in self._expression_bodies(model):
            reported: set[str] = set()
            for call in find_function_calls(expression):
                spec = lookup_function(call.name)
                if spec is None:
                    # Outside the catalog: emitted verbatim, so the model runs
                    # only where that function exists. A warning by default, an
                    # error when the model has asked to stay portable. Reported
                    # once per name per expression, since repeating a call is
                    # not a second problem.
                    if call.name.lower() in reported:
                        continue
                    reported.add(call.name.lower())
                    errors.append(
                        SemanticError(
                            code=WarningCode.NON_PORTABLE_FUNCTION,
                            message=(
                                f"{subject} calls '{call.name}', which the portable "
                                f"function catalog does not carry, so it is emitted "
                                f"as written and the model runs only on engines "
                                f"that have it"
                            ),
                            path=path,
                            hint=(
                                "Use a catalog function (GET /v1/reference/functions) "
                                "if one fits, or keep this call and accept the "
                                "dependency. settings.expressionMode: portable turns "
                                "this into an error."
                            ),
                            severity="error" if portable else "warning",
                            context={"function": call.name},
                        )
                    )
                    continue
                if spec.accepts(call.arg_count):
                    continue
                plural = "" if call.arg_count == 1 else "s"
                errors.append(
                    SemanticError(
                        code="WRONG_FUNCTION_ARITY",
                        message=(
                            f"{subject} calls '{call.name}' with {call.arg_count} "
                            f"argument{plural}, but it takes {spec.arity_text}"
                        ),
                        path=path,
                        hint=f"Canonical signature: {spec.signature}.",
                        context={
                            "function": spec.name,
                            "argCount": call.arg_count,
                            "signature": spec.signature,
                        },
                    )
                )
        errors.extend(self._check_expression_units(model))
        errors.extend(self._check_expression_cast_targets(model))
        errors.extend(self._check_expression_json_paths(model))
        errors.extend(self._check_expression_literal_arguments(model))
        return errors

    @staticmethod
    def _unit_literal(argument: str, units: tuple[str, ...] = TIME_UNITS) -> str | None:
        """The unit of *units* a source argument names, or ``None`` if it names none."""
        text = argument.strip()
        if len(text) >= 2 and text.startswith("'") and text.endswith("'"):
            inner = text[1:-1].lower()
            if inner in units:
                return inner
        return None

    @staticmethod
    def _cast_target_literal(argument: str) -> str | None:
        """The OBML type a source argument names, or ``None`` if it names none.

        ``None`` for a non-literal, for text that is not an OBML type, and for
        a type the catalog does not pin - the caller reports all three the same
        way, since all three leave the call unrenderable.
        """
        text = argument.strip()
        if not (len(text) >= 2 and text.startswith("'") and text.endswith("'")):
            return None
        inner = text[1:-1].strip().lower()
        try:
            obml_type = parse_data_type(inner)
        except ValueError:
            return None
        if isinstance(obml_type, DecimalType) or obml_type.name in CAST_TARGETS:
            return inner
        return None

    @staticmethod
    def _json_path_literal(argument: str) -> str | None:
        """The JSONPath a source argument names, or ``None`` if it names none.

        The accepted subset is object member access and array subscripts rooted
        at ``$``. Filters and wildcards are excluded because the engines diverge
        on them and a catalog entry has to pin one meaning.
        """
        text = argument.strip()
        if len(text) >= 2 and text.startswith("'") and text.endswith("'"):
            inner = text[1:-1]
            if JSON_PATH_RE.match(inner):
                return inner
        return None

    def _check_expression_json_paths(self, model: SemanticModel) -> list[SemanticError]:
        """Reject a json call whose path is not a literal the catalog accepts.

        The path cannot be an expression, and for a sharper reason than the
        time unit: the engines take it *apart* differently. Postgres wants the
        segments as separate arguments and Snowflake wants array subscripts
        bracketed, rejecting ``arr.0`` outright. None of that is derivable from
        a runtime value.

        Without this the call still compiles - codegen falls through to the
        pass-through path and emits it verbatim - which is worse than an error:
        it slips past ``expressionMode: portable`` and past a dialect's
        unsupported-function guard, so a model can acquire an engine dependency
        precisely where it asked not to.
        """
        errors: list[SemanticError] = []
        for path, subject, expression in self._expression_bodies(model):
            for call in find_function_calls(expression):
                spec = lookup_function(call.name)
                if spec is None or spec.path_argument is None or not spec.accepts(call.arg_count):
                    continue
                argument = call.arguments[spec.path_argument]
                if self._json_path_literal(argument) is not None:
                    continue
                errors.append(
                    SemanticError(
                        code="INVALID_JSON_PATH",
                        message=(
                            f"{subject} calls '{call.name}' with path {argument}, "
                            f"which is not a literal JSONPath"
                        ),
                        path=path,
                        hint=(
                            "The path is a quoted literal such as '$.a', '$.a.b' or "
                            "'$.a[0]': the dialects take it apart differently, so it "
                            "cannot come from an expression. Filters and wildcards "
                            "are not supported."
                        ),
                        context={"function": spec.name, "path": argument},
                    )
                )
        return errors

    @staticmethod
    def _argument_name(signature: str, index: int) -> str:
        """The name the catalog signature gives argument *index*: ``delim`` for
        index 1 of ``split_part(x, delim, n)``."""
        names = signature[signature.index("(") + 1 : signature.rindex(")")].split(",")
        return names[index].strip().rstrip("?")

    def _check_expression_literal_arguments(self, model: SemanticModel) -> list[SemanticError]:
        """Refuse a literal argument the engines answer differently.

        ``split_part`` with an empty delimiter and ``lpad``/``rpad`` with an
        empty fill each answered four or five ways, some of them errors, and so
        did a count outside its :class:`NumberRule` or written with a decimal
        point. A value written out is refused here, alike on every engine, read
        as the expression parser reads it (:func:`_written_value`), so
        ``('')`` and ``- 2`` are caught too. A value computed from data cannot
        be checked before the query runs and is left to the engine.
        """
        errors: list[SemanticError] = []
        for path, subject, expression in self._expression_bodies(model):
            for call in find_function_calls(expression):
                spec = lookup_function(call.name)
                if spec is None or not spec.accepts(call.arg_count):
                    continue
                refused: list[tuple[int, str]] = [
                    (index, "is empty")
                    for index in spec.nonempty_arguments
                    if _written_value(call.arguments[index]) == ""
                ]
                for index, rule in spec.number_arguments:
                    if index >= call.arg_count:
                        continue  # an optional count left out
                    value = _written_value(call.arguments[index])
                    if isinstance(value, int | float):
                        reason = _number_refusal(value, rule)
                        if reason is not None:
                            refused.append((index, reason))
                for index, reason in refused:
                    name = self._argument_name(spec.signature, index)
                    errors.append(
                        SemanticError(
                            code="INVALID_FUNCTION_ARGUMENT",
                            message=(
                                f"{subject} calls '{call.name}' with {name} "
                                f"{call.arguments[index].strip()}, which {reason}"
                            ),
                            path=path,
                            hint=(
                                f"The engines answer this {name} differently, some "
                                f"with an error, so it is not supported. "
                                f"Canonical signature: {spec.signature}."
                            ),
                            context={
                                "function": spec.name,
                                "argument": name,
                                "value": call.arguments[index].strip(),
                            },
                        )
                    )
        return errors

    def _check_expression_units(self, model: SemanticModel) -> list[SemanticError]:
        """Reject a date/time call whose unit is not one of the catalog's.

        The unit cannot be an expression, and not for want of trying: every
        dialect switches on it to render the call at all, as a keyword on
        BigQuery and ClickHouse, a quoted string on Snowflake, an interval
        qualifier on MySQL, and a different expression per unit on Postgres.
        A misspelling is caught here rather than compiling to a call the
        engine rejects, or worse, silently accepts as something else.
        """
        errors: list[SemanticError] = []
        for path, subject, expression in self._expression_bodies(model):
            for call in find_function_calls(expression):
                spec = lookup_function(call.name)
                if spec is None or spec.unit_argument is None or not spec.accepts(call.arg_count):
                    continue
                argument = call.arguments[spec.unit_argument]
                if self._unit_literal(argument, spec.units) is not None:
                    continue
                errors.append(
                    SemanticError(
                        code="UNKNOWN_TIME_UNIT",
                        message=(
                            f"{subject} calls '{call.name}' with unit {argument}, "
                            f"which is not one of {', '.join(spec.units)}"
                        ),
                        path=path,
                        hint=(
                            "The unit is a quoted literal, not an expression: every "
                            "dialect renders the call differently per unit."
                        ),
                        context={
                            "function": spec.name,
                            "unit": argument,
                            "units": list(spec.units),
                        },
                    )
                )
        return errors

    def _check_expression_cast_targets(self, model: SemanticModel) -> list[SemanticError]:
        """Refuse a ``cast`` to something the catalog does not pin.

        The target is a quoted OBML type, not an expression and not a SQL type
        name, for a sharper version of the reason a time unit is: the engines
        do not merely spell a cast differently, they disagree about the value
        it produces. A float to an integer rounds on five engines and
        truncates on two; 2.50 to a string keeps its trailing zero on four and
        drops it on three. Only the targets the catalog can pin are accepted,
        and the rest are named here rather than compiled into a query that
        answers differently per engine.

        A target that is not a literal at all falls in here too. There is
        nothing to render it from: the type has to be known when the SQL is
        built, and this call would otherwise pass through verbatim as
        ``cast(x, y)``, which no engine accepts.
        """
        errors: list[SemanticError] = []
        accepted = ", ".join(sorted([*CAST_TARGETS, "decimal(p, s)"]))
        for path, subject, expression in self._expression_bodies(model):
            for call in find_function_calls(expression):
                spec = lookup_function(call.name)
                if spec is None or spec.type_argument is None or not spec.accepts(call.arg_count):
                    continue
                argument = call.arguments[spec.type_argument]
                if self._cast_target_literal(argument) is not None:
                    continue
                errors.append(
                    SemanticError(
                        code="UNSUPPORTED_CAST_TARGET",
                        message=(
                            f"{subject} calls '{call.name}' with target {argument}, "
                            f"which is not one of {accepted}"
                        ),
                        path=path,
                        hint=(
                            "The target is a quoted OBML type, not a SQL type and not "
                            "an expression. The types left out are the ones the engines "
                            "answer differently: see the catalog entry for which, and "
                            "what each of them does."
                        ),
                        context={
                            "function": spec.name,
                            "target": argument,
                            "targets": sorted([*CAST_TARGETS, "decimal(p, s)"]),
                        },
                    )
                )
        return errors

    def _check_reference_name_collisions(self, model: SemanticModel) -> list[SemanticError]:
        """Refuse an expression reference that two names answer to.

        ``{[Data Object].[Column]}`` is read with the brackets' padding
        stripped, so a reference to ``[ Zip 5 ]`` addresses ``Zip 5``. Where a
        model holds both ``Zip 5`` and ``" Zip 5 "`` the reference names them
        both, and silently binding to one is how an expression comes to read a
        different column than the author wrote.

        Only references are refused, not the names themselves: both columns are
        still addressable by the exact ``dataObject``/``column`` pair a
        dimension or measure uses. It is the bracket syntax that cannot tell
        them apart.
        """
        errors: list[SemanticError] = []

        def collisions(names: list[str], wanted: str) -> list[str]:
            return sorted(name for name in names if name.strip() == wanted)

        def check(refs: list[tuple[str, str]], path: str, subject: str) -> None:
            for ref_object, ref_column in refs:
                matches = collisions(list(model.data_objects), ref_object)
                if len(matches) > 1:
                    errors.append(
                        SemanticError(
                            code="AMBIGUOUS_NAME",
                            message=(
                                f"{subject} references data object '{ref_object}', which "
                                f"{len(matches)} names answer to "
                                f"({', '.join(repr(m) for m in matches)}) — they differ "
                                f"only in surrounding whitespace"
                            ),
                            path=path,
                            hint=(
                                "Bracket references are read with the padding stripped, so "
                                "rename one of them to something a reference can single out."
                            ),
                        )
                    )
                    continue
                target = model.data_objects.get(ref_object)
                if target is None:
                    continue
                column_matches = collisions(list(target.columns), ref_column)
                if len(column_matches) > 1:
                    errors.append(
                        SemanticError(
                            code="AMBIGUOUS_NAME",
                            message=(
                                f"{subject} references column '{ref_column}' on "
                                f"'{ref_object}', which {len(column_matches)} names answer to "
                                f"({', '.join(repr(m) for m in column_matches)}) — they differ "
                                f"only in surrounding whitespace"
                            ),
                            path=path,
                            hint=(
                                "Bracket references are read with the padding stripped, so "
                                "rename one of them to something a reference can single out."
                            ),
                        )
                    )

        for obj_name, obj in model.data_objects.items():
            for col_name, col in obj.columns.items():
                if col.expression:
                    check(
                        find_qualified_refs(col.expression),
                        f"dataObjects.{obj_name}.columns.{col_name}.expression",
                        f"Computed column '{col_name}' in data object '{obj_name}'",
                    )
        for measure_name, measure in model.measures.items():
            if measure.expression:
                check(
                    find_qualified_refs(measure.expression),
                    f"measures.{measure_name}.expression",
                    f"Measure '{measure_name}'",
                )
        return errors

    def _check_no_cyclic_computed_columns(self, model: SemanticModel) -> list[SemanticError]:
        """Detect computed columns whose expressions reference each other in a loop.

        The compiler raises ``RecursionError`` on such a chain, but
        ``_build_computed_column_expr`` catches every exception and falls back
        to a plain reference to the column's own ``code`` — which for a computed
        column is empty, so the *label* is emitted as a physical column name.
        A cycle therefore compiles to SQL naming a column that does not exist.

        Model-wide rather than per data object: a qualified reference lets a
        cycle leave and re-enter an object, and the compiler's cycle guard is
        keyed on ``(object, column)`` for exactly that reason.
        """
        errors: list[SemanticError] = []
        g = self._computed_column_graph(model)
        # Each strongly connected component that is not a single acyclic
        # node is exactly one reference cycle. Using SCCs rather than
        # walking from every column keeps this linear and reports each
        # cycle once, however many columns sit on it.
        for scc in nx.strongly_connected_components(g):
            if len(scc) == 1:
                only = next(iter(scc))
                if not g.has_edge(only, only):
                    continue
            cycle = self._describe_cycle(g, scc)
            obj_name, _, col_name = cycle[0].partition(".")
            errors.append(
                SemanticError(
                    code="CYCLIC_COMPUTED_COLUMN",
                    message=(f"Cyclic computed-column reference: {' -> '.join(cycle)}"),
                    path=f"dataObjects.{obj_name}.columns.{col_name}.expression",
                )
            )
        return errors

    def _check_join_key_expressions(self, model: SemanticModel) -> list[SemanticError]:
        """Refuse a join key whose expression reads another data object.

        A computed column is legal as a join key — ``build_join_condition``
        inlines it — but only while it reads its own object. Reading another
        one puts that object's alias in the ON clause of the join that would
        introduce it: unbound at best, and circular whenever the reference is
        reachable only *through* this join. Nothing downstream can repair that,
        so it is rejected here rather than compiled into SQL the database
        rejects (or, worse, a plan that silently drops the reference).
        """
        errors: list[SemanticError] = []
        for obj_name, obj in model.data_objects.items():
            for i, join in enumerate(obj.joins):
                sides = [(obj_name, col) for col in join.columns_from]
                sides += [(join.join_to, col) for col in join.columns_to]
                for side, col_name in sides:
                    read = model.column_reference_objects(side, col_name)
                    if not read:
                        continue
                    reads = ", ".join(f"'{name}'" for name in sorted(read))
                    errors.append(
                        SemanticError(
                            code="CROSS_OBJECT_JOIN_KEY",
                            message=(
                                f"Join '{obj_name}' → '{join.join_to}' uses computed column "
                                f"'{col_name}' on '{side}' as a key, but its expression reads "
                                f"{reads}. A join key cannot depend on another data object."
                            ),
                            path=f"dataObjects.{obj_name}.joins[{i}]",
                            hint=(
                                "The ON clause is evaluated as the join is made, so a key "
                                f"reading {reads} would need that object joined first — which "
                                "is circular when it is reachable only through this join. Use "
                                f"a physical column of '{side}', or an expression over its own "
                                "columns."
                            ),
                        )
                    )
        return errors

    def _computed_column_graph(self, model: SemanticModel) -> nx.DiGraph[str]:
        """Dependency graph over every computed column in *model*.

        Nodes are ``"Data Object.Column"``; an edge ``a -> b`` means computed
        column ``a``'s expression references ``b``, whether as a ``{sibling}``
        or as a qualified ``{[Data Object].[Column]}``. Only computed columns
        become nodes: a reference to a physical column terminates the chain and
        cannot be part of a cycle.
        """
        g: nx.DiGraph[str] = nx.DiGraph()
        computed = {
            (obj_name, col_name)
            for obj_name, obj in model.data_objects.items()
            for col_name, col in obj.columns.items()
            if col.expression
        }
        for obj_name, col_name in computed:
            g.add_node(f"{obj_name}.{col_name}")
        for obj_name, col_name in computed:
            expression = model.data_objects[obj_name].columns[col_name].expression or ""
            refs = [(obj_name, sibling) for sibling in find_placeholders(expression)]
            refs.extend(find_qualified_refs(expression))
            for ref in refs:
                if ref in computed:
                    g.add_edge(f"{obj_name}.{col_name}", f"{ref[0]}.{ref[1]}")
        return g

    @staticmethod
    def _describe_cycle(g: nx.DiGraph[str], scc: set[str]) -> list[str]:
        """A readable ``a -> b -> a`` walk through one cyclic component."""
        try:
            edges = nx.find_cycle(g.subgraph(scc))
        except nx.NetworkXNoCycle:  # pragma: no cover - scc is cyclic by construction
            return sorted(scc)
        return [source for source, _target in edges] + [edges[0][0]]

    def _build_directed_graph(self, model: SemanticModel) -> nx.DiGraph[str]:
        """Build a directed graph from primary (non-secondary) joins."""
        g: nx.DiGraph[str] = nx.DiGraph()
        for name in model.data_objects:
            g.add_node(name)
        for obj_name, obj in model.data_objects.items():
            for join in obj.joins:
                if not join.secondary and join.join_to in model.data_objects:
                    g.add_edge(obj_name, join.join_to)
        return g

    def _check_via_reachability(self, model: SemanticModel) -> list[SemanticError]:
        """Validate that each dimension's dataObject is reachable from its via."""
        errors: list[SemanticError] = [
            SemanticError(
                code="INVALID_DIMENSION_PATH",
                message=(
                    f"Dimension '{name}': pathName '{dim.path_name}' needs 'via' to name "
                    f"the data object that declares the join."
                ),
                path=f"dimensions.{name}.pathName",
            )
            for name, dim in model.dimensions.items()
            if dim.path_name is not None and not dim.via
        ]
        dims_with_via = [(name, dim) for name, dim in model.dimensions.items() if dim.via]
        if not dims_with_via:
            return errors

        g = self._build_directed_graph(model)
        for name, dim in dims_with_via:
            if dim.via not in model.data_objects:
                errors.append(
                    SemanticError(
                        code="INVALID_VIA_DATA_OBJECT",
                        message=(
                            f"Dimension '{name}': via references unknown data object '{dim.via}'"
                        ),
                        path=f"dimensions.{name}",
                    )
                )
                continue
            if dim.path_name is not None:
                errors.extend(self._check_dimension_role(model, name, dim))
                continue
            if dim.via == dim.view:
                continue
            reachable = nx.descendants(g, dim.via) if dim.via in g else set()
            if dim.view not in reachable:
                errors.append(
                    SemanticError(
                        code="INVALID_VIA_DATA_OBJECT",
                        message=(
                            f"Dimension '{name}': data object '{dim.view}' is not "
                            f"reachable from via data object '{dim.via}'"
                        ),
                        path=f"dimensions.{name}",
                    )
                )
        return errors

    @staticmethod
    def _check_dimension_role(
        model: SemanticModel, name: str, dim: Dimension
    ) -> list[SemanticError]:
        """A dimension's ``pathName`` must name a join from ``via`` to its data object.

        Direct only: the role's copy of the table is joined from ``via`` by that
        join's columns, so a path through intermediate objects has no join to
        copy.
        """
        assert dim.via is not None
        joins = [j for j in model.data_objects[dim.via].joins if j.join_to == dim.view]
        if any(j.path_name == dim.path_name for j in joins):
            return []
        declared = sorted(j.path_name for j in joins if j.path_name)
        hint = (
            f"Declared pathNames: {', '.join(declared)}."
            if declared
            else f"'{dim.via}' declares no named join to '{dim.view}'."
        )
        return [
            SemanticError(
                code="INVALID_DIMENSION_PATH",
                message=(
                    f"Dimension '{name}': '{dim.via}' has no join to '{dim.view}' "
                    f"with pathName '{dim.path_name}'. {hint}"
                ),
                path=f"dimensions.{name}.pathName",
                suggestions=declared,
            )
        ]

    def _check_via_ambiguity(self, model: SemanticModel) -> list[SemanticError]:
        """Warn when ``via`` alone names the source of several joins to the dimension.

        Without ``pathName`` such a dimension always reads through the pair's
        primary join (or whichever path a query's ``usePathNames`` selects), so a
        dimension meant as the secondary role silently returns the primary one.
        """
        warnings: list[SemanticError] = []
        for name, dim in model.dimensions.items():
            if dim.via is None or dim.path_name is not None:
                continue
            source = model.data_objects.get(dim.via)
            if source is None:
                continue
            joins = [j for j in source.joins if j.join_to == dim.view]
            if len(joins) < 2:
                continue
            primary = next((j.path_name for j in joins if not j.secondary), None)
            primary_text = f"the primary path '{primary}'" if primary else "the primary path"
            warnings.append(
                SemanticError(
                    code="AMBIGUOUS_VIA",
                    message=(
                        f"Dimension '{name}': '{dim.via}' joins '{dim.view}' {len(joins)} "
                        f"times, and via alone reads through {primary_text}. Set "
                        f"'pathName' to pick the role this dimension stands for."
                    ),
                    path=f"dimensions.{name}",
                    severity="warning",
                    suggestions=sorted(j.path_name for j in joins if j.path_name),
                )
            )
        return warnings

    def _check_measure_anchors(self, model: SemanticModel) -> list[SemanticError]:
        """Validate each measure's ``anchor``: it must exist and be one it reads.

        The anchor names the data object whose rows the expression is evaluated
        over, so an anchor the expression never reads would leave every column
        conformed in and the anchor acting as a bare row multiplier. That is
        never what was meant, and it is what a typo looks like.
        """
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            if not measure.anchor:
                continue
            if measure.anchor not in model.data_objects:
                errors.append(
                    SemanticError(
                        code="INVALID_ANCHOR_DATA_OBJECT",
                        message=(
                            f"Measure '{name}': anchor references unknown data object "
                            f"'{measure.anchor}'"
                        ),
                        path=f"measures.{name}",
                    )
                )
                continue
            sources = measure.source_objects
            if not sources or measure.anchor in sources:
                continue
            # An anchor may also name a data object every source joins to: that
            # conforms all of them to its grain, which is the reading a model
            # picks when the facts share several dimensions and no single one
            # can be assumed.
            shared = model.common_join_targets(sorted(sources))
            if measure.anchor in shared:
                continue
            options = sorted(sources) + shared
            errors.append(
                SemanticError(
                    code="INVALID_ANCHOR_DATA_OBJECT",
                    message=(
                        f"Measure '{name}': anchor '{measure.anchor}' is neither a data object "
                        f"it reads nor one they all join to. The anchor sets the grain the "
                        f"expression is evaluated at, so it has to be one of: "
                        f"{', '.join(options)}."
                    ),
                    path=f"measures.{name}",
                )
            )
        return errors

    def _check_delegated_measure_columns(self, model: SemanticModel) -> list[SemanticError]:
        """The column of an ``aggregation: measure`` measure is a stored one.

        It names the metric view's measure column, which the engine evaluates as
        ``MEASURE(<column>)``. A computed column has no such column, and the
        column of a nested object is an element of an array, not a column of a
        metric view.
        """
        errors: list[SemanticError] = []
        for name, measure in model.measures.items():
            if measure.aggregation != AggregationType.MEASURE:
                continue
            for i, ref in enumerate(measure.columns):
                obj = model.data_objects.get(ref.view or "")
                column = obj.columns.get(ref.column or "") if obj else None
                if obj is None or column is None:
                    continue  # reported by _check_measures_resolve
                if column.expression:
                    reason = "a computed column, which the metric view has no measure for"
                elif obj.is_nested:
                    reason = "a column of a nested data object, not of a metric view"
                else:
                    continue
                errors.append(
                    SemanticError(
                        code="INVALID_MEASURE_COLUMN",
                        message=(
                            f"Measure '{name}': aggregation: measure evaluates the metric "
                            f"view's measure column '{ref.view}.{ref.column}' as "
                            f"MEASURE(<column>), but it is {reason}."
                        ),
                        path=f"measures.{name}.columns[{i}]",
                    )
                )
        return errors

    def _check_cumulative_sum_additivity(self, model: SemanticModel) -> list[SemanticError]:
        """Warn when a cumulative ``sum`` adds up values that do not add up.

        A cumulative metric aggregates its measure's value per period. Summed,
        that is the measure over the whole range only when the measure adds up
        across periods: summing distinct customers per month counts a customer
        once for every month they bought in.
        """
        warnings: list[SemanticError] = []
        for name, metric in model.metrics.items():
            if (
                metric.type is not MetricType.CUMULATIVE
                or metric.cumulative_type is not CumulativeAggType.SUM
                or metric.measure is None
                # A span re-aggregates the measure's rows: nothing is summed.
                or metric.window_span is not None
            ):
                continue
            measure = model.effective_measures.get(metric.measure)
            reason = _why_not_additive(measure) if measure is not None else None
            if reason is None:
                continue
            warnings.append(
                SemanticError(
                    code=WarningCode.NON_ADDITIVE_CUMULATIVE_SUM,
                    message=(
                        f"Cumulative metric '{name}' sums the values per period of measure "
                        f"'{metric.measure}', which {reason}: the sum is not "
                        f"'{metric.measure}' over the whole range."
                    ),
                    path=f"metrics.{name}.cumulativeType",
                    hint=(
                        "Set cumulativeType to avg, min or max to aggregate the values per "
                        "period, or accumulate a measure that adds up across periods (a sum "
                        "or a count)."
                    ),
                    severity="warning",
                    context={"metric": name, "measure": metric.measure},
                )
            )
        return warnings

    def _check_missing_via(self, model: SemanticModel) -> list[SemanticError]:
        """Warn when a dimension's target has direct joins from multiple fact tables.

        A fact table is a data object that is the source of at least one measure.
        Only direct joins (one hop) from a fact table to the dimension's target
        count — transitive reachability through other fact tables does not create
        real ambiguity and should not trigger a warning.  Dimensions whose target
        IS a fact table (e.g. Sales Date on Sales) are also skipped because the
        column lives on the fact table itself.

        Path-invariance heuristic: when every reaching fact joins to the target
        on the target's primary key, the dim attribute is path-invariant — the
        same Client ID (or Calendar.date) from any fact resolves to the same
        target row, so the dim attribute value is identical regardless of
        which fact drove the join. Role-playing semantics (Sales Year Month
        vs Purchase Year Month) are a choice the modeller makes by adding
        explicit ``via:`` on a per-dimension basis, not a correctness concern
        the validator should flag for every shared dim table.
        """
        warnings: list[SemanticError] = []

        measure_sources: set[str] = set()
        for meas in model.measures.values():
            for col_ref in meas.columns:
                if col_ref.view:
                    measure_sources.add(col_ref.view)
        if len(measure_sources) < 2:
            return warnings

        g = self._build_directed_graph(model)
        fact_tables = sorted(measure_sources & set(g.nodes))

        direct_children: dict[str, set[str]] = {}
        for ft in fact_tables:
            direct_children[ft] = set(g.successors(ft))

        for dim_name, dim in model.dimensions.items():
            if dim.via:
                continue
            target = dim.view
            if not target or target not in g:
                continue
            if target in measure_sources:
                continue
            reaching_facts = [ft for ft in fact_tables if target in direct_children[ft]]
            if len(reaching_facts) <= 1:
                continue

            if self._is_path_invariant(model, target, reaching_facts):
                continue

            warnings.append(
                SemanticError(
                    code="MISSING_VIA",
                    message=(
                        f"Dimension '{dim_name}' on '{target}' has direct "
                        f"joins from multiple fact tables "
                        f"({', '.join(reaching_facts)}). "
                        f"Consider adding role-playing dimensions with 'via' "
                        f"to disambiguate join paths."
                    ),
                    path=f"dimensions.{dim_name}",
                    severity="warning",
                )
            )
        return warnings

    @staticmethod
    def _is_path_invariant(model: SemanticModel, target: str, reaching_facts: list[str]) -> bool:
        """True when every reaching fact joins to the target on its primary key.

        Same Client ID (or Calendar date) from any fact resolves to the same
        target row, so the dim attribute value is identical regardless of which
        fact drove the join — there's no correctness ambiguity to warn about.
        Joins on non-PK columns CAN resolve to different rows from different
        facts and are kept under the warning.
        """
        target_obj = model.data_objects.get(target)
        if target_obj is None:
            return False

        pk_cols = {col_name for col_name, col in target_obj.columns.items() if col.primary_key}
        if not pk_cols:
            return False

        for ft_name in reaching_facts:
            ft_obj = model.data_objects.get(ft_name)
            if ft_obj is None:
                return False
            joins_to_target = [j for j in ft_obj.joins if j.join_to == target]
            if not joins_to_target:
                return False
            for j in joins_to_target:
                # Every column on the target side of the join must be a PK column.
                if not j.columns_to or any(c not in pk_cols for c in j.columns_to):
                    return False

        return True
