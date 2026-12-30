# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Orchestrates the full compilation pipeline: Query → Resolution → Planning → AST → SQL."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field

from orionbelt.ast.nodes import Select
from orionbelt.compiler import condition_order
from orionbelt.compiler.cfl import CFLPlanner
from orionbelt.compiler.codegen import CodeGenerator
from orionbelt.compiler.fanout import FanoutError, detect_fanout
from orionbelt.compiler.federation import (
    FederatedPlan,
    columns_as_dimensions,
    is_federated,
    plan_federated,
    query_source,
    refuse_tables_apart,
)
from orionbelt.compiler.flat_ctes import flat_ctes
from orionbelt.compiler.grain_dedup import detect_dedup_measures, split_grain_components
from orionbelt.compiler.graph import JoinStep, reuse_join_graphs
from orionbelt.compiler.model_table import MODEL_TABLE, asks_for_every_column
from orionbelt.compiler.order_only import sort_query
from orionbelt.compiler.passes import CompileContext, apply_aggregate_passes
from orionbelt.compiler.period_offset import with_period_offsets
from orionbelt.compiler.perspectives import check_query, scoped_suggestions
from orionbelt.compiler.raw import RawPlanner
from orionbelt.compiler.resolution import (
    QueryResolver,
    ResolutionError,
    ResolvedQuery,
    in_query_zone,
    key_map_rows,
    query_timezone,
)
from orionbelt.compiler.scope_check import out_of_scope_tables
from orionbelt.compiler.star import QueryPlan, StarSchemaPlanner
from orionbelt.compiler.validator import validate_sql
from orionbelt.dialect.base import Dialect
from orionbelt.dialect.registry import DialectRegistry
from orionbelt.models.errors import SemanticError
from orionbelt.models.query import QueryFilter, QueryFilterGroup, QueryFilterItem, QueryObject
from orionbelt.models.roles import expand_role_objects, role_object_names
from orionbelt.models.semantic import DataObject, SemanticModel, reuse_effective_measures
from orionbelt.models.warnings import WarningCode, warning


@dataclass
class ResolvedInfo:
    """Summary of what was resolved during compilation."""

    fact_tables: list[str] = field(default_factory=list)
    dimensions: list[str] = field(default_factory=list)
    measures: list[str] = field(default_factory=list)


@dataclass
class ExplainJoin:
    """Explanation of a single join step in the query plan."""

    from_object: str
    to_object: str
    join_columns: list[str]
    reason: str
    cardinality: str = ""
    #: The declared join this step follows: owner, target (declared object names,
    #: never a role alias) and ``pathName``. Empty when the step matches none.
    declared_from: str = ""
    declared_to: str = ""
    path_name: str | None = None


def _declared_join(
    model: SemanticModel,
    roles: dict[str, tuple[str, str, str]],
    step: JoinStep,
) -> tuple[str, str, str | None]:
    """The declared join a planner step follows: its owner, target and ``pathName``.

    A step records objects and columns but not which declared join it came
    from, and a join with a ``pathName`` differs from its sibling only in those
    columns, so the step is matched against the owner's declared joins. A
    reversed step walks the join from its target, so its sides are swapped. A
    role-playing dimension's join targets a compile-time alias object; *roles*
    maps each alias to the ``(via, dataObject, pathName)`` it stands for, so the
    declared names come back.
    """
    owner, target = step.from_object, step.to_object
    cols_from, cols_to = list(step.from_columns), list(step.to_columns)
    if step.reversed:
        owner, target, cols_from, cols_to = target, owner, cols_to, cols_from
    if target in roles:
        via, declared, path_name = roles[target]
        return via, declared, path_name
    declared_owner = roles[owner][1] if owner in roles else owner
    obj = model.data_objects.get(declared_owner)
    for join in obj.joins if obj is not None else []:
        if (
            join.join_to == target
            and list(join.columns_from) == cols_from
            and list(join.columns_to) == cols_to
        ):
            return declared_owner, target, join.path_name
    return declared_owner, target, None


def _explain_join(
    step: JoinStep,
    join_columns: list[str],
    reason: str,
    model: SemanticModel,
    roles: dict[str, tuple[str, str, str]],
) -> ExplainJoin:
    """An ``ExplainJoin`` for a planner step, naming the declared join it follows."""
    declared_from, declared_to, path_name = _declared_join(model, roles, step)
    return ExplainJoin(
        from_object=step.from_object,
        to_object=step.to_object,
        join_columns=join_columns,
        reason=reason,
        cardinality=step.cardinality.value,
        declared_from=declared_from,
        declared_to=declared_to,
        path_name=path_name,
    )


@dataclass
class ExplainCflLeg:
    """Explanation of a single CFL leg."""

    measure_source: str
    common_root: str
    reason: str
    measures: list[str]
    joins: list[str]
    #: The leg's joins with their columns, as ``ExplainJoin`` steps.
    join_steps: list[ExplainJoin] = field(default_factory=list)


@dataclass
class ExplainPlan:
    """Full explanation of the query planner decisions."""

    planner: str
    planner_reason: str
    base_object: str
    base_object_reason: str
    joins: list[ExplainJoin] = field(default_factory=list)
    where_filter_count: int = 0
    having_filter_count: int = 0
    has_totals: bool = False
    has_grain_overrides: bool = False
    has_filter_context: bool = False
    has_cumulative: bool = False
    has_pop: bool = False
    has_window: bool = False
    cfl_legs: list[ExplainCflLeg] = field(default_factory=list)


@dataclass
class CompilationResult:
    """The result of compiling a query to SQL."""

    sql: str
    dialect: str
    resolved: ResolvedInfo
    warnings: list[SemanticError] = field(default_factory=list)
    sql_valid: bool = True
    explain: ExplainPlan | None = None
    physical_tables: list[str] = field(default_factory=list)
    """Deduplicated list of ``DATABASE.SCHEMA.CODE`` triples reached by the
    query. Drives freshness-cache TTL composition and heartbeat
    invalidation. See ``design/PLAN_freshness_driven_cache.md`` §8."""
    federation: FederatedPlan | None = None
    """For a query reading data objects of several data sources, the query
    each source runs and the DuckDB query combining them; ``sql`` is then the
    combine query. See ``compiler/federation.py``."""
    data_source: str | None = None
    """For a model read from several data sources, the one this query reads
    when it reads only one; ``sql`` is then written in that source's dialect
    where it is configured here."""
    cache_key_sql: str | None = None
    """``sql`` with its AND-ed conditions in a fixed order, when that differs
    from ``sql``: what the result cache keys on, so filters given in another
    order share an entry. See ``compiler/condition_order.py`` and
    :attr:`key_sql`."""

    @property
    def key_sql(self) -> str:
        """The SQL the result cache keys on (``sql`` unless its conditions moved)."""
        return self.cache_key_sql or self.sql


def _collect_subquery_objects(items: list[QueryFilterItem]) -> set[str]:
    """Recursively gather every ``Subquery.dataObject`` referenced by EXISTS /
    NONEXISTS filters in a list of where/having items.

    Required by :func:`_compute_physical_tables` so the cache key reflects
    every table the compiled SQL actually reads — without this, an
    ``EXISTS OrderItems`` filter looks like a single-fact query for
    ``Orders``, and child-table updates can't invalidate the cached result.
    """
    found: set[str] = set()
    for item in items:
        if isinstance(item, QueryFilterGroup):
            found.update(_collect_subquery_objects(list(item.filters)))
        elif isinstance(item, QueryFilter) and item.subquery is not None:
            found.add(item.subquery.data_object)
            # Sub-filters can themselves carry EXISTS; walk them too.
            found.update(_collect_subquery_objects(list(item.subquery.filter)))
    return found


def _compute_physical_tables(
    resolved: ResolvedQuery, query: QueryObject, model: SemanticModel
) -> list[str]:
    """Deduplicate dataObjects to physical ``DATABASE.SCHEMA.CODE`` triples.

    Two dataObjects mapping to the same physical table contribute one entry.
    See ``design/PLAN_freshness_driven_cache.md`` §10 for why this matters
    (one source, multiple semantic facets like ``Sales`` + ``Returns``).

    EXISTS / NONEXISTS target dataObjects are not part of
    ``resolved.required_objects`` (they live behind a correlated subquery,
    not in the FROM/JOIN chain), so the original query is walked too —
    otherwise child-table edits would not invalidate cached results.
    ``resolved.subquery_objects`` adds the tables only the compiler knows
    about: the hops a correlation path walked and the objects a subquery
    filter joined in.
    """
    object_names: set[str] = set(resolved.required_objects)
    # A table joined only on the way (Orders -> Customer Links -> Customers) is
    # read as much as the ones at either end.
    for step in resolved.join_steps:
        object_names.update((step.from_object, step.to_object))
    object_names.update(resolved.subquery_objects)
    object_names.update(_collect_subquery_objects(list(query.where)))
    object_names.update(_collect_subquery_objects(list(query.having)))

    seen: set[str] = set()
    out: list[str] = []
    for name in sorted(object_names):
        obj = model.data_objects.get(name)
        if obj is None:
            continue
        parts = [str(p) for p in (obj.database, obj.schema_name, obj.code) if p]
        if not parts:
            continue
        ref = ".".join(parts)
        if ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


def plan_in_own_right(
    query: QueryObject,
    model: SemanticModel,
    dialect: Dialect,
    qualify_table: Callable[[DataObject], str],
    prepare: Callable[[ResolvedQuery], None] | None = None,
) -> tuple[Select, ResolvedQuery]:
    """Plan an aggregate query a wrapper derives, as the pipeline plans any query.

    Resolved, checked for replication, planned (star or CFL, decided the way
    the pipeline decides it) and wrapped by the aggregate passes: the base
    object, the join path and the fanout check have to be derived for *this*
    query, and the plan of the query that asked for it was built for another.
    *prepare* adjusts the resolution before anything reads it.
    """
    resolved = QueryResolver().resolve(query, model, qualify_table=qualify_table)
    if prepare is not None:
        prepare(resolved)
    CompilationPipeline.detect_replication(resolved, model)
    if resolved.requires_cfl or resolved.dimensions_exclude:
        plan = CFLPlanner().plan(
            resolved,
            model,
            qualify_table=qualify_table,
            union_by_name=dialect.capabilities.supports_union_all_by_name,
            dialect=dialect,
        )
    else:
        plan = StarSchemaPlanner().plan(
            resolved, model, qualify_table=qualify_table, dialect=dialect
        )
    ctx = CompileContext(
        resolved=resolved,
        model=model,
        dialect=dialect,
        qualify_table=qualify_table,
        query=query,
    )
    return apply_aggregate_passes(plan.ast, ctx), resolved


def _table_qualifier(dialect: Dialect) -> Callable[[DataObject], str]:
    """How *dialect* names a data object's table in the SQL it is written in."""

    def qualify_table(obj: DataObject) -> str:
        # A federated fact leg's map of a dimension leg's keys is rows of
        # literals, not a table (``tables_as_key_maps``).
        rows = key_map_rows(obj.name)
        if rows is not None:
            return dialect.key_map(*rows)
        # Guarded rather than trusting ``code`` to be non-empty: a nested
        # object without the fallback has no table, and an unguarded empty
        # code renders as FROM "" (#342 review).
        obj.require_table_source()
        return dialect.format_table_ref(obj.database, obj.schema_name, obj.code)

    return qualify_table


def _every_column_refusal(reasons: list[SemanticError], query: QueryObject) -> ResolutionError:
    """The refusal of a query asking for every column of its table, saying so.

    ``SELECT *`` over the ``model`` table, or a perspective's, reads as that
    query. Refused as it is, it named a measure the client never wrote: an
    ``INCOMPATIBLE_COMBINATION`` for one measure's filter context, say. It is
    one error now, which says the query asked for every column at once and
    gives the ``reasons`` the columns alone are refused for, and is not a gap of
    the model (``REQUEST_ERRORS``).
    """
    table = query.perspective or MODEL_TABLE
    because = "; ".join(error.as_text() for error in reasons)
    return ResolutionError(
        [
            SemanticError(
                code="ALL_COLUMNS_UNANSWERABLE",
                message=(
                    f"The query asks for every column of the table '{table}' at once, as "
                    f"SELECT * does, and this model cannot answer it: {because}"
                ),
                hint="Name only the dimensions and measures you need.",
                context={"table": table, "reasons": [error.code for error in reasons]},
            )
        ]
    )


class CompilationPipeline:
    """Orchestrates: Query → Resolution → Planning → AST → SQL."""

    def __init__(self, *, reuse_measures: bool = True, reuse_graphs: bool = True) -> None:
        # ``reuse_measures=False`` rebuilds the effective measures on every
        # access and ``reuse_graphs=False`` every join graph, as before each
        # reuse; kept for A/B benchmarks and rollback.
        self._reuse_measures = reuse_measures
        self._reuse_graphs = reuse_graphs
        self._resolver = QueryResolver()
        self._star_planner = StarSchemaPlanner()
        self._cfl_planner = CFLPlanner()
        self._raw_planner = RawPlanner()

    @staticmethod
    def detect_replication(resolved: ResolvedQuery, model: SemanticModel) -> None:
        """Phase 1.5: fanout detection, and which measures need deduplicating.

        A method rather than inline because a *sub*-query needs the same phase:
        ``filter_wrap`` plans a filterContext measure's scan in its own right,
        and skipping this left a measure on the one side of a replicating join
        summed once per row of the many side - the exact overcount the pass
        exists to prevent, in a query where nothing said so.
        """
        # Skipped for CFL: its join steps span facts a union queries
        # independently, so the check would refuse a query the union answers.
        # The per-leg equivalent lives in the CFL planner, which is where a
        # leg's own joins are known.
        if resolved.requires_cfl:
            return
        detect_fanout(resolved, model)
        # Forward many-to-one joins replicate the *one* side, which
        # `detect_fanout` treats as safe. Flag any measure sourced from a
        # replicated object so the `grain_dedup` pass aggregates it over
        # deduplicated rows instead of the flattened join.
        if not resolved.is_raw:
            dedup_plan = detect_dedup_measures(resolved, model)
            # A filterContext measure is not this plan's to deduplicate: it is
            # computed by a scan of its own, which runs this same phase for
            # itself. Leaving it in built a dedup CTE for a column the final
            # projection takes from elsewhere.
            isolated = {m.name for m in resolved.measures if m.filter_context is not None} | {
                name
                for name, comp in resolved.metric_components.items()
                if comp.filter_context is not None
            }
            resolved.dedup_measures = {
                k: v for k, v in dedup_plan.measures.items() if k not in isolated
            }
            resolved.dedup_components = {
                k: v for k, v in dedup_plan.components.items() if k not in isolated
            }
            resolved.dedup_grain_components = split_grain_components(resolved)

    def compile(
        self,
        query: QueryObject,
        model: SemanticModel,
        dialect_name: str,
        timezone: str | None = None,
    ) -> CompilationResult:
        """Compile a query to SQL for the specified dialect.

        A query in a perspective is checked against it here, once: a perspective
        changes which names a query may write, never its SQL, which nothing
        below reads it for. A federated query's parts, on models without the
        perspective, compile through ``_compile`` and are not checked again.

        Its timestamps are read and reported in *timezone*, the zone its request
        names, else in the model's (:func:`in_query_zone`), in the SQL.
        """
        model = in_query_zone(model, timezone)
        perspective = query.perspective
        if perspective is not None:
            check_query(query, model)
        with ExitStack() as scopes:
            if self._reuse_measures:
                scopes.enter_context(reuse_effective_measures())
            if self._reuse_graphs:
                scopes.enter_context(reuse_join_graphs())
            try:
                return self._compile(query, model, dialect_name)
            except (ResolutionError, FanoutError) as exc:
                if asks_for_every_column(query, model):
                    reasons = self._column_errors(query, model, dialect_name)
                    codes = {error.code for error in reasons}
                    if codes and {error.code for error in exc.errors} <= codes:
                        raise _every_column_refusal(reasons, query) from None
                if perspective is None or isinstance(exc, FanoutError):
                    raise
                raise ResolutionError(scoped_suggestions(exc.errors, model, perspective)) from None

    def _column_errors(
        self, query: QueryObject, model: SemanticModel, dialect_name: str
    ) -> list[SemanticError]:
        """Why the query's columns alone are refused: none when they compile.

        The columns alone are the query ``SELECT *`` reads as, without the
        query's filters, ordering and options. A refusal of the query is one of
        its columns only when every code of it is among these: a misspelled
        filter field is the query's own error, and keeps its suggestions.
        """
        columns = QueryObject(select=query.select, perspective=query.perspective)
        try:
            self._compile(columns, model, dialect_name)
        except (ResolutionError, FanoutError) as exc:
            return exc.errors
        except Exception:  # noqa: BLE001 - a diagnostic never replaces the error it explains
            # This compile runs on to the SQL, which the refused query did not
            # reach, and fails there for reasons of its own: a table name or a
            # unit the database does not take. The query's own error is raised.
            return []
        return []

    def _compile(
        self,
        query: QueryObject,
        model: SemanticModel,
        dialect_name: str,
        today_zone: str | None = None,
        as_leg: bool = False,
    ) -> CompilationResult:
        # Each dimension role is joined under its own alias, which everything
        # downstream takes from a data object's name (see ``models.roles``).
        # The explain maps an alias back to the declared join it stands for.
        roles = {alias: key for key, alias in role_object_names(model).items()}
        declared = model
        model = expand_role_objects(model)
        # Create dialect first so resolution and planning share one
        # ``qualify_table`` — the EXISTS filter operator needs it during
        # resolution to render the correlated subquery's FROM clause.
        dialect = DialectRegistry.get(dialect_name)
        # The registry hands out a fresh dialect per compile, so the model's
        # calendar can be set on it without leaking into another query.
        if model.settings is not None:
            dialect.week_start = model.settings.week_start
            dialect.fiscal_year_start_month = model.settings.fiscal_year_start_month
        # Today is counted in the zone the model reads its timestamps in. A
        # federated combine step's model leaves that zone out, its legs having
        # read the timestamps in it already, so the plan passes it in.
        dialect.today_zone = today_zone or query_timezone(model)

        qualify_table = _table_qualifier(dialect)

        # Phase 1: Resolution
        resolved = self._resolver.resolve(query, model, qualify_table=qualify_table)

        # Phase 1.5: Fanout detection (skip for CFL — each fact queried independently)
        self.detect_replication(resolved, model)

        # A query reading data objects of several data sources is split into
        # one query per source and a DuckDB query combining them.
        if is_federated(resolved, query, model):
            return self._compile_federated(query, model, dialect_name, resolved, declared)
        # A query on one source of a model reading several is that source's to
        # run, so it is written in that source's dialect.
        data_source = query_source(resolved, query, model)
        if data_source is not None:
            from orionbelt.service.datasource_selection import source_dialect

            source_dialect_name = source_dialect(data_source)
            if source_dialect_name is not None and source_dialect_name != dialect_name:
                return self._compile(query, declared, source_dialect_name)

        # Phase 2: Planning (raw / star schema / CFL)
        use_cfl = resolved.requires_cfl or resolved.dimensions_exclude
        if resolved.is_raw:
            plan = self._raw_planner.plan(
                resolved,
                model,
                qualify_table=qualify_table,
                dialect=dialect,
                union_by_name=dialect.capabilities.supports_union_all_by_name,
            )
        elif use_cfl:
            plan = self._cfl_planner.plan(
                resolved,
                model,
                qualify_table=qualify_table,
                union_by_name=dialect.capabilities.supports_union_all_by_name,
                dialect=dialect,
            )
        else:
            plan = self._star_planner.plan(
                resolved, model, qualify_table=qualify_table, dialect=dialect
            )

        # Each leg of a union of facts plans its own joins, so a table of another
        # data source only a leg passes through is known now. Sent as it is, the
        # query would join a table its data source does not have.
        if resolved.leg_objects and is_federated(resolved, query, model):
            again = self._resolver.resolve(query, model, qualify_table=qualify_table)
            again.leg_objects = resolved.leg_objects
            return self._compile_federated(query, model, dialect_name, again, declared)

        # Phase 2.3 – 2.6: Aggregate-mode passes (filter context, PoP,
        # totals, cumulative, window) plus HAVING projection cleanup. Raw
        # mode has no measures, so the passes are no-ops and skipped
        # entirely for clarity. Pass ordering and the feature-compatibility
        # rules live in ``compiler/passes.py``.
        if resolved.is_raw:
            wrapped_ast = plan.ast
            # As below: a raw field's time is shown with its offset, or as its
            # moment, outside a federated leg.
            if not (as_leg and query_timezone(model)):
                wrapped_ast = with_period_offsets(wrapped_ast, resolved, model, dialect)
        else:
            ctx = CompileContext(
                resolved=resolved,
                model=model,
                dialect=dialect,
                qualify_table=qualify_table,
                query=query,
            )
            wrapped_ast = apply_aggregate_passes(plan.ast, ctx)
            # In the query zone a federated leg returns clock times, as every
            # engine's does, and the combine step groups the legs' rows by them.
            if not (as_leg and query_timezone(model)):
                wrapped_ast = with_period_offsets(wrapped_ast, resolved, model, dialect)

        refuse_tables_apart(wrapped_ast, model)

        # A query a wrapper plans of its own brings its CTEs along: all of them
        # go to the one WITH at the top.
        wrapped_ast = flat_ctes(wrapped_ast, dialect)

        # Phase 3: Dialect-specific SQL rendering
        codegen = CodeGenerator(dialect)
        sql = codegen.generate(wrapped_ast)
        # The same query with its AND-ed conditions in a fixed order, which the
        # result cache keys on: filters given in another order share an entry.
        cache_key_sql = condition_order.key_sql(wrapped_ast, dialect)

        # Phase 4: SQL validation (non-blocking)
        validation_errors = validate_sql(sql, dialect_name)
        sql_valid = len(validation_errors) == 0
        warnings = resolved.warnings
        if not sql_valid:
            warnings = warnings + [
                warning(
                    code=WarningCode.SQL_VALIDATION,
                    message=f"SQL validation: {e}",
                )
                for e in validation_errors
            ]

        # Phase 4b: scope check (non-blocking). Syntax is not the only way a
        # statement can be wrong: an expression left behind in a query that
        # wraps it parses clean and fails at the database, naming a data object
        # from the model as if the model were at fault (#358). Kept separate
        # from ``sql_valid``, which answers whether sqlglot could parse it.
        stray_tables = out_of_scope_tables(wrapped_ast)
        if stray_tables:
            named = ", ".join(sorted(stray_tables))
            warnings = warnings + [
                warning(
                    code=WarningCode.OUT_OF_SCOPE_TABLE,
                    message=(
                        f"Compiled SQL references {named} in the outermost query, "
                        f"which its FROM does not provide"
                    ),
                    hint=(
                        "The statement will be rejected by the database. This is a "
                        "compiler defect rather than a model one - please report the "
                        "query and model."
                    ),
                    context={"tables": sorted(stray_tables)},
                )
            ]

        # Build explain plan
        explain = self._build_explain(resolved, model, use_cfl, plan, roles)

        # Compute deduplicated physical tables touched by the query
        physical_tables = _compute_physical_tables(resolved, query, model)

        return CompilationResult(
            sql=sql,
            dialect=dialect_name,
            physical_tables=physical_tables,
            resolved=ResolvedInfo(
                fact_tables=resolved.fact_tables,
                dimensions=[d.name for d in resolved.dimensions],
                measures=[m.name for m in resolved.measures],
            ),
            warnings=warnings,
            sql_valid=sql_valid,
            explain=explain,
            data_source=data_source,
            cache_key_sql=cache_key_sql if cache_key_sql != sql else None,
        )

    def _compile_federated(
        self,
        query: QueryObject,
        model: SemanticModel,
        dialect_name: str,
        resolved: ResolvedQuery,
        declared: SemanticModel,
    ) -> CompilationResult:
        # A filter naming a column rather than a dimension filters a dimension
        # over it, added to the model as *declared*.
        with_columns = columns_as_dimensions(query, declared)
        if with_columns is not None:
            return self._compile(query, with_columns, dialect_name)
        if resolved.order_only_measures:
            # One database computes the measures the query sorts by without
            # selecting them in a query of their own, with them selected
            # (``order_only``), and refuses the query where it refuses that
            # one: a derived metric over a reaggregate metric and a measure in
            # a filter context, or over a window metric beside two facts. The
            # parts compute such a metric otherwise, so that query is planned
            # here as one database plans it, for its refusals alone, in the
            # dialect of the combine step, which computes the metric.
            dialect = DialectRegistry.get("duckdb")
            plan_in_own_right(
                sort_query(query, resolved), model, dialect, _table_qualifier(dialect)
            )
        plan = self._plan_federated(query, model, dialect_name, resolved)
        validation_errors = validate_sql(plan.combine_sql, plan.combine_dialect)
        # Each leg's tables too: a part planned in its own right may join a
        # table the query's resolution does not (the accounts between the
        # returns and their customers, for a measure the query sorts by).
        tables = _compute_physical_tables(resolved, query, model)
        tables += [
            t
            for t in dict.fromkeys(t for leg in plan.legs for t in leg.physical_tables)
            if t not in tables
        ]
        return CompilationResult(
            sql=plan.combine_sql,
            dialect=plan.combine_dialect,
            physical_tables=tables,
            resolved=ResolvedInfo(
                fact_tables=resolved.fact_tables,
                dimensions=[d.name for d in resolved.dimensions],
                measures=[m.name for m in resolved.measures],
            ),
            warnings=resolved.warnings
            + [
                warning(code=WarningCode.SQL_VALIDATION, message=f"SQL validation: {e}")
                for e in validation_errors
            ],
            sql_valid=not validation_errors,
            federation=plan,
        )

    def _plan_federated(
        self,
        query: QueryObject,
        model: SemanticModel,
        dialect_name: str,
        resolved: ResolvedQuery,
    ) -> FederatedPlan:
        """The federated plan of *query*, and of each part a query split by fact has.

        Its legs read their timestamps without a zone in the model's
        ``queryTimezone``, each converting from the zone its data source's
        sessions run in where the model does not say the zone they were
        written in.
        """
        from orionbelt.service.datasource_selection import source_dialect, source_timezone
        from orionbelt.service.federated_executor import federation_limits

        today_zone = query_timezone(model)

        def plan_part(part: QueryObject, part_model: SemanticModel) -> FederatedPlan:
            qualify_table = _table_qualifier(DialectRegistry.get(dialect_name))
            part_resolved = self._resolver.resolve(part, part_model, qualify_table=qualify_table)
            self.detect_replication(part_resolved, part_model)
            plan = self._plan_federated(part, part_model, dialect_name, part_resolved)
            # A part's warnings are the query's, but for a static filter its
            # fact does not reach, which the planner reports as one database's
            # union leg does (``_Planner.parts``).
            resolved.warnings.extend(
                w
                for w in part_resolved.warnings
                if w.code != WarningCode.STATIC_FILTER_NOT_APPLIED and w not in resolved.warnings
            )
            return plan

        return plan_federated(
            query,
            model,
            resolved,
            dialect_name=dialect_name,
            compile_leg=lambda q, m, d: (
                self._compile(q, m, d, today_zone=today_zone, as_leg=True).sql
            ),
            source_dialect=source_dialect,
            leg_row_limit=federation_limits().max_leg_rows,
            plan_part=plan_part,
            source_timezone=source_timezone,
        )

    @staticmethod
    def _q(name: str) -> str:
        """Quote an identifier for explain output."""
        return f'"{name}"'

    def _build_explain(
        self,
        resolved: ResolvedQuery,
        model: SemanticModel,
        use_cfl: bool,
        plan: QueryPlan,
        roles: dict[str, tuple[str, str, str]] | None = None,
    ) -> ExplainPlan:
        """Build the explain plan from resolution results.

        *roles* maps each role alias to its ``(via, dataObject, pathName)``.
        """
        roles = roles or {}
        q = self._q

        # Planner choice
        if resolved.is_raw:
            planner = "Raw"
            distinct_note = " with DISTINCT" if resolved.distinct else ""
            planner_reason = (
                f"Raw-mode projection of physical columns{distinct_note} — "
                f"no aggregation, no GROUP BY"
            )
        elif use_cfl:
            if resolved.dimensions_exclude:
                planner = "CFL"
                planner_reason = (
                    "dimensionsExclude anti-join — "
                    "CROSS JOIN of distinct values EXCEPT existing combinations"
                )
            elif resolved.dimension_roots:
                planner = "CFL"
                roots = ", ".join(q(r) for r in resolved.dimension_roots)
                planner_reason = (
                    f"Several data objects join the dimensions ({roots}) — "
                    f"Composite Fact Layer returns the combinations of every one via UNION ALL"
                )
            else:
                planner = "CFL"
                sources = ", ".join(q(s) for s in sorted(resolved.measure_source_objects))
                planner_reason = (
                    f"Measures reference independent fact tables ({sources}) — "
                    f"Composite Fact Layer merges them via UNION ALL"
                )
        else:
            planner = "Star Schema"
            planner_reason = (
                "All requested objects are reachable from a single base via directed joins"
            )

        # Base object — explain should reflect actual selection logic
        base = resolved.base_object
        if resolved.measure_source_objects:
            if use_cfl and len(resolved.measure_source_objects) > 1:
                base_reason = (
                    "Not applicable — each CFL leg uses its own common root (see cfl_legs)"
                )
            elif len(resolved.measure_source_objects) > 1:
                sources = ", ".join(q(s) for s in sorted(resolved.measure_source_objects))
                base_reason = (
                    f"{q(base)} selected as base — most connected fact table "
                    f"among measure sources ({sources})"
                )
            else:
                base_reason = f"{q(base)} selected as base — sole measure source object"
        elif use_cfl and resolved.dimension_roots:
            base_reason = "Not applicable — each CFL leg uses its own common root (see cfl_legs)"
        elif len(resolved.required_objects) > 1:
            base_reason = (
                f"{q(base)} selected as base — common root that can reach "
                f"all required objects via directed joins"
            )
        else:
            base_reason = f"{q(base)} selected as base for single-object query"

        # Joins — for CFL queries the per-leg joins are more informative,
        # so only include resolution-level joins for star schema queries.
        explain_joins: list[ExplainJoin] = []
        if not use_cfl:
            for step in resolved.join_steps:
                join_cols = [
                    f"{fc} = {tc}"
                    for fc, tc in zip(step.from_columns, step.to_columns, strict=True)
                ]
                if step.reversed:
                    reason = (
                        f"Reversed join from {q(step.from_object)} to {q(step.to_object)} — "
                        f"original join was defined in the opposite direction"
                    )
                else:
                    reason = (
                        f"Join {q(step.from_object)} → {q(step.to_object)} to include "
                        f"columns needed by the query"
                    )
                explain_joins.append(_explain_join(step, join_cols, reason, model, roles))

        # CFL leg details
        cfl_leg_explains: list[ExplainCflLeg] = []
        for leg in plan.cfl_legs:
            cfl_leg_explains.append(
                ExplainCflLeg(
                    measure_source=leg.measure_source,
                    common_root=leg.common_root,
                    reason=leg.reason,
                    measures=leg.measures,
                    joins=leg.joins,
                    join_steps=[
                        _explain_join(
                            step,
                            [
                                f"{fc} = {tc}"
                                for fc, tc in zip(step.from_columns, step.to_columns, strict=True)
                            ],
                            f"CFL leg of {q(leg.measure_source)}",
                            model,
                            roles,
                        )
                        for step in leg.join_steps
                    ],
                )
            )

        return ExplainPlan(
            planner=planner,
            planner_reason=planner_reason,
            base_object=base,
            base_object_reason=base_reason,
            joins=explain_joins,
            where_filter_count=len(resolved.where_filters),
            having_filter_count=len(resolved.having_filters),
            has_totals=resolved.has_totals,
            has_grain_overrides=resolved.has_grain_overrides,
            has_filter_context=resolved.has_filter_context,
            has_cumulative=resolved.has_cumulative,
            has_pop=resolved.has_pop,
            has_window=resolved.has_window,
            cfl_legs=cfl_leg_explains,
        )
