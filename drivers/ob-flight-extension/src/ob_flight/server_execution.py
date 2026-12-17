# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""SQL classification / preparation / execution helpers for
:class:`~ob_flight.server.OBFlightServer`.

Extracted from ``server.py`` (Phase 5.5) as a pure code move. The helper
functions take the ``OBFlightServer`` instance as their first argument
(``server``) so the class can delegate to them as one-liners.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import pyarrow as pa
import pyarrow.compute as pc
from ob_driver_core.detection import is_obml, parse_obml
from orionbelt.compiler.model_table import (
    MODEL_TABLE,
    expand_model_star,
    is_metadata_probe,
    table_perspective,
)
from orionbelt.service import gap_log, metrics
from orionbelt.service.db_executor import arrow_type_to_hint, model_timezone, try_fetch_arrow
from pyarrow import flight

from ob_flight.converters import rows_to_batch, schema_from_description
from ob_flight.server_routing import timezone_from_context

if TYPE_CHECKING:
    from ob_flight.datasources import DataSource
    from ob_flight.server import OBFlightServer

logger = logging.getLogger("ob_flight.server")


#: Arrow type -> the OBSL ``ColumnMetadata.type`` vocabulary, used when Flight
#: writes the *shared* result cache sidecar so readers on the other surfaces
#: decode column types instead of falling back to ``string``.
#:
#: Flight kept its own copy of this until now, and that is how the boolean case
#: shipped: two of the three copies were corrected and this one was missed, so a
#: Flight-warmed entry still made pgwire advertise a declared boolean as TEXT.
#: The core mapping is a superset - it additionally recovers ADBC's opaque types
#: from the vendor name they carry, and places intervals and durations - so
#: adopting it also fixes what the sidecar said for those:
#:
#:     interval        string -> datetime
#:     duration        string -> datetime
#:     opaque numeric  string -> number
#:
#: each of which was the mapping's "unrecognised" bucket rather than a claim.
_arrow_to_obsl_type_hint = arrow_type_to_hint


# Query modes for the Flight SQL surface. See PLAN_flight_natural_sql.md §3.2.
# OBSL is a semantic layer, not a JDBC proxy — there are no escape hatches.
_MODE_SEMANTIC = "semantic"
"""OBSQL query against the model's virtual table — compiled through the pipeline."""
_MODE_CATALOG = "catalog"
"""SHOW / DESCRIBE / information_schema / pg_catalog / canned probes — answered
from the model, never touches the warehouse."""
_MODE_REJECTED = "rejected"
"""Anything else — raw SQL against unknown targets, data-object labels, etc.
Rejects with RAW_SQL_REJECTED."""


# Catalog FROM-target prefixes / system-function tokens — anything matching is
# routed to a model-backed catalog handler instead of the warehouse.
_CATALOG_SCHEMAS = ("information_schema.", "pg_catalog.")
_LABEL_VIEW_NAMES = ("dimensions", "measures", "metrics")
"""Label views — `SELECT "X" FROM dimensions` routes to semantic mode."""

_METADATA_VIEW_NAMES = ("_dimensions_metadata", "_measures_metadata", "_metrics_metadata")
"""Metadata views — `SELECT * FROM _dimensions_metadata` returns introspection rows."""

_CATALOG_STATEMENT_KINDS = {
    "Show",  # SHOW TABLES, SHOW COLUMNS, SHOW DATABASES (some dialects)
    "Describe",  # DESCRIBE / DESC
    "Use",  # USE <database>
    "Set",  # SET <var> = <value>
    "Command",  # sqlglot's fallback for dialect-unknown commands like SHOW
}
_CATALOG_SCALAR_PROBES = {
    "version",
    "current_database",
    "current_schema",
    "current_user",
    "current_role",
    "session_user",
    "user",
}


# SHOW / DESCRIBE: the dispatcher answers every such statement from the
# connection's model, whatever follows its opening words.
_RE_SHOW_DESCRIBE = re.compile(
    r"^\s*(?:DESC(?:RIBE)?(?:\s+TABLE)?|SHOW(?:\s+(?:FULL\s+)?(?:COLUMNS|FIELDS|TABLES))?)\b",
    re.I,
)
_RE_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_VIEW_NAMES = (*_LABEL_VIEW_NAMES, *_METADATA_VIEW_NAMES, MODEL_TABLE)


def _dotted_names(text: str) -> list[list[str]]:
    """The names in ``text``, each a run of words joined by dots, up to LIKE / WHERE.

    A word is an identifier, quoted or not, keywords included, so a model may be
    named after one (``date``). Anything else ends a name: ``shop.model TYPE =
    COLUMNS`` holds ``shop.model``, ``TYPE`` and ``COLUMNS``; a string or number
    is no name, and neither are ``FROM`` / ``IN``.
    """
    from sqlglot import TokenType
    from sqlglot.tokens import Tokenizer

    stop = (TokenType.LIKE, TokenType.ILIKE, TokenType.WHERE, TokenType.SEMICOLON)
    not_words = (TokenType.STRING, TokenType.NUMBER, TokenType.FROM, TokenType.IN)
    names: list[list[str]] = []
    joined = False
    for token in Tokenizer().tokenize(text):
        if token.token_type in stop:
            break
        if token.token_type == TokenType.DOT:
            joined = bool(names)
            continue
        word = token.token_type == TokenType.IDENTIFIER or (
            token.token_type not in not_words and _RE_WORD.fullmatch(token.text) is not None
        )
        if word and joined:
            names[-1].append(token.text.lower())
        elif word:
            names.append([token.text.lower()])
        joined = False
    return names


def _show_describe_models(sql: str) -> set[str] | None:
    """The models a SHOW / DESCRIBE names, or ``None`` for another statement.

    Each name counts with all its parts but a trailing view: ``shop.model`` and
    ``orionbelt.shop`` name ``shop``, ``commerce.measures`` names ``commerce``
    even beside a model named ``measures``. Options, patterns and modifiers
    around the name (``TYPE = COLUMNS``, ``'Customer%'``, ``EXTENDED``) are names
    of their own, which no model has.
    """
    opening = _RE_SHOW_DESCRIBE.match(sql)
    if opening is None:
        return None
    models: set[str] = set()
    for name in _dotted_names(sql[opening.end() :]):
        parts = name[:-1] if len(name) > 1 and name[-1] in _VIEW_NAMES else name
        models.update(part for part in parts if part not in _VIEW_NAMES)
    return models


def _named_models(sql: str, model: Any) -> set[str]:
    """The names by which a statement addresses a model, lowercased.

    For SHOW / DESCRIBE, see :func:`_show_describe_models`. For a ``SELECT``,
    the schema of each table in its own FROM and JOINs, or a bare name that is
    not one of the model's views (``FROM shop``) nor one of *model*'s
    perspectives: the connection's own tables, though a loaded model shares a
    name (``<model>.<table>`` still names that model). A table in a subquery
    names a data object, whose name a model may share: it does not count.
    """
    import sqlglot
    import sqlglot.expressions as exp
    from orionbelt.compiler.sql_translator import _strip_trailing_grouping

    cleaned, _ = _strip_trailing_grouping(sql)
    try:
        shown = _show_describe_models(cleaned)
        if shown is not None:
            return shown
        ast = sqlglot.parse_one(cleaned)
    except Exception:
        return set()
    if not isinstance(ast, exp.Select):
        return set()
    from_node = ast.args.get("from") or ast.args.get("from_")
    sources = [getattr(from_node, "this", None), *(j.this for j in ast.args.get("joins") or [])]
    names: set[str] = set()
    for table in sources:
        if not isinstance(table, exp.Table):
            continue
        if table.db:
            names.add(table.db.lower())
        elif table.name.lower() not in _VIEW_NAMES and table_perspective(model, table.name) is None:
            names.add(table.name.lower())
    return names


def other_model_named(server: OBFlightServer, sql: str, model: Any) -> str | None:
    """A loaded model the statement names, when it is not the connection's own."""
    available = {name.lower() for name in server._list_available_model_names()}
    if not available:
        return None
    own = (getattr(model, "_ob_model_id", "") or "").lower()
    others = sorted((_named_models(sql, model) & available) - {own})
    return others[0] if others else None


def classify_sql(server: OBFlightServer, sql: str, model: Any) -> str:
    """Classify a SQL query into one of three handling modes.

    Returns one of:

    * ``_MODE_SEMANTIC`` — OBSQL query against the model's virtual table.
    * ``_MODE_CATALOG`` — discovery query (``SHOW``, ``DESCRIBE``,
      ``information_schema.*``, ``pg_catalog.*``, canned probes like
      ``SELECT version()``). Routed to model-backed responses;
      **never reaches the warehouse**.
    * ``_MODE_REJECTED`` — anything else (raw SQL against unknown
      targets, FROM-<data-object-label>, multi-statement, parse
      failures). The caller raises ``RAW_SQL_REJECTED``.

    OBSL is a semantic layer, not a JDBC proxy — there are no escape
    hatches. See ``design/PLAN_flight_natural_sql.md`` §3.2.
    """
    # Strip the bare trailing ``WITH ROLLUP``/``WITH CUBE`` before parsing
    # — sqlglot requires a GROUP BY in front of those modifiers, but the
    # OBSQL surface lets callers write them as a trailing flag.
    from orionbelt.compiler.sql_translator import _strip_trailing_grouping

    cleaned, _ = _strip_trailing_grouping(sql)

    # SHOW / DESCRIBE / USE / SET — short-circuit before sqlglot. sqlglot
    # logs a "unsupported syntax. Falling back to ... Command" warning on
    # each of these in its default dialect, which spams the log on every
    # BI-tool catalog probe.
    cleaned_upper = cleaned.strip().upper()
    if cleaned_upper.startswith(("SHOW ", "DESCRIBE ", "DESC ", "USE ", "SET ")):
        return _MODE_CATALOG

    try:
        import sqlglot
        import sqlglot.expressions as exp

        ast = sqlglot.parse_one(cleaned)
    except Exception:
        return _MODE_REJECTED

    # SHOW / DESCRIBE / USE / SET — top-level non-Select catalog statements
    if type(ast).__name__ in _CATALOG_STATEMENT_KINDS:
        return _MODE_CATALOG

    if not isinstance(ast, exp.Select):
        # INSERT, UPDATE, DELETE, DROP, CREATE, ALTER, TRUNCATE, MERGE,
        # multi-statement, Union, etc. all reject as raw — write ops
        # surface a more specific error in _prepare_sql.
        return _MODE_REJECTED

    # SELECT with no FROM:
    # * canned-probe functions (version, current_schema, …) → CATALOG
    # * literal-only (SELECT 1) → CATALOG (connectivity probe)
    # * column identifiers that all match the model's dims / measures /
    #   metrics → SEMANTIC. "No FROM" is shorthand for "FROM <model>"
    #   on a single-model connection, so requiring the FROM is a tax.
    #   Any identifier that doesn't match falls through to REJECTED
    #   so users get RAW_SQL_REJECTED rather than UNKNOWN_SELECT_ITEM.
    # sqlglot stores the FROM clause under ``from`` (<30) or ``from_`` (30.x) so
    # information_schema / pg_catalog probes classify as catalog instead of
    # being rejected. Read the node's own args only — a recursive lookup would
    # pick up a subquery's FROM for a top-level no-FROM scalar probe like
    # ``SELECT EXISTS(SELECT 1 FROM information_schema.tables)``.
    from_node = ast.args.get("from") or ast.args.get("from_")
    if from_node is None:
        known_labels = {label.lower() for label in model.dimensions}
        known_labels |= {label.lower() for label in model.measures}
        known_labels |= {label.lower() for label in model.metrics}

        saw_canned_probe = False
        saw_literal_only = True
        identifier_count = 0
        unmatched_identifier = False
        for proj in ast.expressions:
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(inner, exp.Anonymous | exp.Func):
                fname = (getattr(inner, "name", "") or "").lower()
                # sqlglot's typed function nodes (CurrentSchema,
                # CurrentUser, …) carry an empty ``.name`` — fall
                # back to the class name so canned-probe detection
                # still fires for ``SELECT current_schema()``.
                if not fname:
                    fname = type(inner).__name__.lower()
                if fname in _CATALOG_SCALAR_PROBES:
                    saw_canned_probe = True
                saw_literal_only = False
            elif isinstance(inner, exp.Literal):
                pass  # keep saw_literal_only True
            elif isinstance(inner, exp.Column):
                col_name = (getattr(inner, "name", "") or "").lower()
                # Bare ``SESSION_USER`` / ``CURRENT_USER`` etc. parse
                # as Columns. They're system info, not model
                # references — treat them as canned probes so the
                # whole SELECT routes to catalog.
                if col_name in _CATALOG_SCALAR_PROBES:
                    saw_canned_probe = True
                    saw_literal_only = False
                    continue
                identifier_count += 1
                saw_literal_only = False
                if col_name not in known_labels:
                    unmatched_identifier = True
            else:
                saw_literal_only = False
        if identifier_count > 0 and not unmatched_identifier:
            return _MODE_SEMANTIC
        if saw_canned_probe or saw_literal_only:
            return _MODE_CATALOG
        return _MODE_REJECTED

    # FROM something — examine the target
    table_node = getattr(from_node, "this", None)
    if table_node is None and getattr(from_node, "expressions", None):
        table_node = from_node.expressions[0]
    if table_node is None:
        return _MODE_REJECTED

    # Pull the qualified name (`pg_catalog.pg_class` etc.) and the
    # bare identifier separately.
    full_sql = table_node.sql().lower()
    bare = getattr(table_node, "name", None) or table_node.sql()
    bare = str(bare).strip('"').strip("`").strip("'").lower()

    # Catalog schemas
    for prefix in _CATALOG_SCHEMAS:
        if prefix in full_sql:
            return _MODE_CATALOG
    # Metadata views — return introspection rows (name / data_object / …).
    if bare in _METADATA_VIEW_NAMES:
        return _MODE_CATALOG

    # Schema-qualified metadata / label view. Three shapes the BI
    # tools fire after picking a table from the schema tree:
    #
    #   FROM <model>.dimensions                       (2-part, pgjdbc/DBeaver pushdown)
    #   FROM "orionbelt"."<model>"."dimensions"       (3-part, Tableau pushdown)
    #   FROM <model>.measures                         (2-part, generic)
    #
    # All three are "metadata for THIS model" → route to the
    # catalog where ``SELECT *`` is honoured. ``<model>.model`` is
    # the model itself, read as a table - see below. Bare label-view
    # references (``FROM dimensions``) keep the OBSQL
    # category-filtered virtual-table semantics so existing
    # surface behaviour is preserved.
    #
    # Compare the schema qualifier against BOTH the
    # ``_ob_model_id`` (stamped session name = pg_namespace
    # nspname BI tools see in the tree) AND the OBML
    # ``name:`` field — they can differ when the OBML doesn't
    # declare ``name:`` explicitly and falls back to a filename
    # stem, in which case ``model.name`` is empty and only the
    # stamp is reliable.
    schema = (
        (getattr(table_node, "db", None) or table_node.text("db") or "")
        .strip('"')
        .strip("`")
        .strip("'")
        .lower()
    )
    stamped_name = (getattr(model, "_ob_model_id", "") or "").lower()
    obml_name = (getattr(model, "name", "") or "").lower()
    model_schemas = {n for n in (stamped_name, obml_name) if n}
    # A perspective's table, ``[<model>.]<perspective>``, is a table of the
    # model too: a query of it is a query in the perspective, its zero-row
    # probe included (``SELECT *`` expands to its columns).
    if table_perspective(model, bare) is not None and (not schema or schema in model_schemas):
        return _MODE_SEMANTIC
    if (
        schema
        and schema in model_schemas
        and bare in (_LABEL_VIEW_NAMES + _METADATA_VIEW_NAMES + ("model",))
    ):
        # ``<model>.model`` is the table the catalog announced, and reading
        # it is a data query: its columns are the model's, ``SELECT *``
        # included (``prepare_sql`` expands the star). Only a zero-row
        # probe is answered from the catalog, with the announced shape. It
        # used to answer every query that named no artefact with
        # column-metadata rows - nine columns, where a client that bound
        # the announced schema expected the model's.
        if bare == MODEL_TABLE:
            return _MODE_CATALOG if is_metadata_probe(sql) else _MODE_SEMANTIC
        return _MODE_CATALOG

    # Semantic — the model's virtual table, OR a per-category label view
    # (_dimensions/_measures/_metrics). Label views are aliases for the
    # model VT restricted to one category, so `SELECT "X" FROM _dimensions`
    # compiles through the standard semantic pipeline.
    from ob_flight.catalog import model_virtual_table_name

    vt = model_virtual_table_name(model).lower()
    if bare == vt or bare in _LABEL_VIEW_NAMES:
        return _MODE_SEMANTIC

    # Anything else (including FROM-<data-object-label>) rejects.
    return _MODE_REJECTED


def semantic_result_schema(
    server: OBFlightServer,
    query: Any,
    model: Any,
    context: flight.ServerCallContext | None = None,
    dialect: str | None = None,
) -> pa.Schema:
    """The result schema for a semantic query, from the model, without DB I/O.

    Thin wrapper over ``orionbelt.service.result_schema.declared_result_schema``,
    which REST and pgwire share. ``server`` is unused and kept so the Flight
    call sites do not have to change. A ``timestamp_tz`` is declared in the zone
    the query is compiled in: the call's ``x-obsl-timezone``, else the model's.
    *dialect*, the one the query is compiled in, names a raw field's column as
    its SQL does: without the dot on BigQuery.
    """
    from orionbelt.service.result_schema import declared_result_schema

    # Passed only to an orionbelt that takes it: an earlier one names a raw field
    # by its reference on every engine, and its BigQuery runs no raw field.
    takes_dialect = "dialect" in inspect.signature(declared_result_schema).parameters
    named = {"dialect": dialect} if dialect and takes_dialect else {}
    schema = declared_result_schema(query, model, **named)
    if not any(pa.types.is_timestamp(f.type) and f.type.tz is not None for f in schema):
        return schema
    # The zone it is compiled in also decides which columns are UTC times.
    zone = model_timezone(getattr(model, "settings", None), timezone_from_context(context))
    return declared_result_schema(query, model, zone.key, **named)


def prepare_sql(
    server: OBFlightServer,
    sql: str,
    context: flight.ServerCallContext | None = None,
) -> tuple[str, str, Any, pa.Schema | None, str, dict[str, Any] | None]:
    """:func:`_prepare_sql`, with what a semantic query reads for the audit log.

    ``cache_meta["query"]`` names the model and the data source whether or not
    the query is cacheable (caching is off by default), so its execution, and
    its failure, can say what was queried.

    It runs as the ``flight`` surface, so the gap log records a refusal it
    finds as Flight's.
    """
    surface = metrics.SURFACE.set("flight")
    try:
        planned = _prepare_sql(server, sql, context)
    finally:
        metrics.SURFACE.reset(surface)
    final, dialect, model, schema, mode, cache_meta = planned
    if mode != _MODE_SEMANTIC:
        return planned
    meta = dict(cache_meta or {})
    source = meta.get("source")
    meta["query"] = {
        "model": getattr(model, "_ob_model_id", None),
        "data_source": getattr(source, "name", None) if getattr(source, "named", False) else None,
    }
    return final, dialect, model, schema, mode, meta


def _prepare_sql(
    server: OBFlightServer,
    sql: str,
    context: flight.ServerCallContext | None = None,
) -> tuple[str, str, Any, pa.Schema | None, str, dict[str, Any] | None]:
    """Resolve model, classify SQL, translate / compile / route.

    Returns ``(final_sql_or_token, dialect, model, schema_hint, mode,
    cache_meta)``. ``cache_meta`` is what execution needs from planning
    (:func:`build_cache_meta`): the data source snapshot, and ``key``,
    ``ttl``, ``model_id``, ``physical_tables`` when the semantic query is
    cacheable; ``None`` in catalog mode, or with neither.

    * ``mode == _MODE_SEMANTIC`` — ``final_sql_or_token`` is compiled
      warehouse SQL; ``schema_hint`` is the result schema computed
      from the model. Caller executes against the warehouse.
    * ``mode == _MODE_CATALOG`` — ``final_sql_or_token`` is the
      original SQL; the caller routes to ``_handle_catalog_sql``
      which returns model-backed metadata. ``schema_hint`` is None.
    * Anything else raises before returning.

    ``context`` carries the per-call gRPC metadata used to select the
    target model (``database`` / ``x-obsl-model`` headers).

    Hard rules (v2.4.0+, no env flags):

    * **Raw SQL pass-through is never allowed.** OBSL is a semantic
      layer, not a JDBC proxy. Unrecognised FROM targets reject
      with ``RAW_SQL_REJECTED``.
    * **Write operations (DDL / DML / TCL) are never allowed.** Only
      ``SELECT`` reaches the warehouse. Reject with
      ``WRITE_OPERATION_REJECTED``.
    * **Catalog discovery is always allowed**, never touches the
      warehouse — answered from the model.
    """
    from orionbelt.compiler.pipeline import CompilationPipeline
    from orionbelt.compiler.sql_translator import (
        SQLTranslationError,
        translate_sql_to_query,
    )

    store, model, dialect = server._resolve_target(context)
    # The session's perspective, for a query naming none (as ModelStore.compile_query).
    scope = store.perspective_for(model, None)

    # Write-op early reject — covers DDL/DML/TCL across all paths.
    # OBML YAML detection happens after this so YAML-wrapped writes
    # also can't sneak through (OBML has no write syntax, but it's
    # cheap defence-in-depth).
    server._reject_write_operation(sql)

    # OBML YAML wrapped as a SQL string — power-user path
    if is_obml(sql):
        obml = parse_obml(sql)
        logger.info("OBML request:\n%s", sql)
        if scope is not None and obml.get("perspective") is None:
            obml = {**obml, "perspective": scope}
        query, compiled = server._compile_obml(
            obml, model, dialect, store, timezone_from_context(context)
        )
        dialect = _compiled_dialect(compiled, dialect)
        if getattr(compiled, "federation", None) is not None:
            return _federated(server, compiled, model, query, dialect, context)
        sql = compiled.sql
        logger.info("Compiled SQL:\n%s", sql)
        # OBML compiles to deterministic SQL like OBSQL; share the cache.
        cache_meta = server._build_cache_meta(
            compiled_sql=sql,
            dialect=dialect,
            context=context,
            physical_tables=list(getattr(compiled, "physical_tables", [])),
            source=server._source_for(model, dialect, compiled),
            # Older orionbelt has no key_sql; the compiled SQL is the key then.
            key_sql=getattr(compiled, "key_sql", None),
        )
        # And the same declared schema. Without it the OBML path fell back to
        # probing the rows, so a model-declared ``timestamp`` streamed with
        # whatever zone the engine attached rather than as the wall clock.
        schema_hint = server._semantic_result_schema(query, model, context, dialect)
        return sql, dialect, model, schema_hint, _MODE_SEMANTIC, cache_meta

    # A connection reads only the model its header selects: a statement naming
    # another loaded model is refused, data and catalog alike, so the header
    # stays the one place a model is chosen.
    other = other_model_named(server, sql, model)
    if other is not None:
        raise flight.FlightServerError(
            f"[MODEL_MISMATCH] The statement names model '{other}', but this connection "
            f"reads model '{getattr(model, '_ob_model_id', '')}'. Set the connection's "
            f"`database` field (or `x-obsl-model` header) to '{other}' to query it."
        )

    mode = server._classify_sql(sql, model)

    if mode == _MODE_SEMANTIC:
        logger.info("OBSQL request:\n%s", sql)
        try:
            query = translate_sql_to_query(expand_model_star(sql, model) or sql, model)
        except SQLTranslationError as exc:
            _record_refusal(store, exc)
            detail = "; ".join(f"[{e.code}] {e.message}" for e in exc.errors)
            raise flight.FlightServerError(
                f"OrionBelt Semantic QL translation failed: {detail}"
            ) from None
        if scope is not None and query.perspective is None:
            query = query.model_copy(update={"perspective": scope})
        compiled = _compile(
            server,
            CompilationPipeline(),
            query,
            model,
            dialect,
            store,
            timezone_from_context(context),
        )
        dialect = _compiled_dialect(compiled, dialect)
        if getattr(compiled, "federation", None) is not None:
            return _federated(server, compiled, model, query, dialect, context)
        sql = compiled.sql
        logger.info("Compiled SQL:\n%s", sql)
        schema_hint = server._semantic_result_schema(query, model, context, dialect)
        cache_meta = server._build_cache_meta(
            compiled_sql=sql,
            dialect=dialect,
            context=context,
            physical_tables=list(getattr(compiled, "physical_tables", [])),
            source=server._source_for(model, dialect, compiled),
            # Older orionbelt has no key_sql; the compiled SQL is the key then.
            key_sql=getattr(compiled, "key_sql", None),
        )
        return sql, dialect, model, schema_hint, _MODE_SEMANTIC, cache_meta

    if mode == _MODE_CATALOG:
        # Not compiled: the caller routes the original SQL to a model-backed
        # catalog handler, which computes the schema.
        return sql, dialect, model, None, _MODE_CATALOG, None

    # _MODE_REJECTED — no escape hatch.
    raise flight.FlightServerError(
        "[RAW_SQL_REJECTED] Raw SQL pass-through is not supported. "
        "OBSL accepts: (1) OBSQL queries against the model's virtual "
        "table, (2) compiled QueryObjects via the REST API, and "
        "(3) catalog discovery (SHOW / DESCRIBE / information_schema / "
        "pg_catalog). Arbitrary warehouse SQL is rejected by design."
    )


def _compiled_dialect(compiled: Any, requested: str) -> str:
    """The dialect a query was compiled for, which it runs and is cached in.

    A query reading one source of a model read from several is written in that
    source's dialect, not the one requested. An orionbelt whose compile result
    names no dialect compiled for the one requested.
    """
    dialect = getattr(compiled, "dialect", None)
    return dialect if isinstance(dialect, str) else requested


def _federated(
    server: OBFlightServer,
    compiled: Any,
    model: Any,
    query: Any,
    dialect: str,
    context: flight.ServerCallContext | None,
) -> tuple[str, str, Any, pa.Schema | None, str, dict[str, Any] | None]:
    """Plan a query that reads more than one data source, for :func:`execute_sql`.

    ``cache_meta`` carries the whole plan under ``"federated"``: its legs run on
    their own sources, named in the model, and the DuckDB combine joins them,
    through the cache REST and pgwire share. Table names are not rewritten:
    each leg's source resolves its own.
    """
    logger.info("Federated query, combine SQL:\n%s", compiled.sql)
    store, model_id = _store_for(server, context)
    federated = {
        "compile_result": compiled,
        "model": model,
        "query": query,
        "store": store,
        "model_id": model_id,
        # The zone the call asks for, which it is compiled in.
        "requested_zone": timezone_from_context(context),
    }
    schema_hint = server._semantic_result_schema(query, model, context, dialect)
    return compiled.sql, dialect, model, schema_hint, _MODE_SEMANTIC, {"federated": federated}


def execute_federated(
    server: OBFlightServer, federated: dict[str, Any], result_schema: pa.Schema | None
) -> flight.RecordBatchStream:
    """Run a query :func:`_federated` planned, and stream its result.

    Raises:
        flight.FlightUnavailableError: No federation slot freed in time, or a
            leg's data source cannot be used.
        flight.FlightServerError: A leg or the combine step failed.
    """
    from orionbelt.api.query_cache import execute_federated as run_federated
    from orionbelt.service.db_executor import (
        ExecutionError,
        ExecutionUnavailableError,
        ensure_arrow,
    )
    from orionbelt.service.result_schema import declared_arrow_types

    model = federated["model"]
    zone = model_timezone(getattr(model, "settings", None), federated["requested_zone"])
    ensure_arrow()
    try:
        result = run_federated(
            model=model,
            compile_result=federated["compile_result"],
            store=federated["store"],
            model_id=federated["model_id"],
            cache=server._cache,
            cache_config=server._cache_config,
            # That zone decides which columns it returns as UTC times.
            declared_types=declared_arrow_types(model, federated["query"], zone.key),
            query=federated["query"],
        )
    except ExecutionUnavailableError as exc:
        raise flight.FlightUnavailableError(str(exc)) from None
    except ExecutionError as exc:
        raise flight.FlightServerError(str(exc)) from None
    table = result.arrow_table
    assert table is not None  # the combine step always returns Arrow
    return flight.RecordBatchStream(align_cached_table(table, result_schema))


def _store_for(server: OBFlightServer, context: flight.ServerCallContext | None) -> tuple[Any, str]:
    """The session store and model id a call's model is cached under.

    ``(None, "")`` when there is none (standalone Flight has no session
    manager), which caches nothing.
    """
    # Resolve session_id from the selector header. Falls back to the
    # __default__ slot for legacy single-model deployments — matches
    # how the REST endpoints derive session_id for the cache key.
    selector = server._selector_from_context(context) or ""
    if not selector:
        # Use the protected list (auto-resolve) — single-entry path.
        protected = server._list_available_model_names()
        selector = protected[0] if len(protected) == 1 else "__default__"

    try:
        store = server._session_manager.get_store(selector)
        models = store.list_models()
    except Exception:
        return None, ""
    if not models:
        return None, ""
    return store, models[0].model_id


def source_for(model: Any, dialect: str, compiled: Any = None) -> DataSource | None:
    """The data source a model's query runs on, as REST and pgwire pick it.

    See :func:`orionbelt.service.datasource_selection.resolve_query_source`:
    with the ``compiled`` query, a model read from several data sources runs
    it on the one source it reads. Without it, or with an orionbelt that has
    no per-query resolver, the model's own source
    (:func:`~orionbelt.service.datasource_selection.resolve_datasource`).
    ``None`` runs on the dialect's own variables. So does every query with an
    orionbelt older than named data sources, which has no resolver: none of
    its models can name a source.
    """
    try:
        from orionbelt.service.datasource_selection import resolve_datasource
    except ImportError:
        return None
    from orionbelt.service.db_executor import ExecutionUnavailableError

    try:
        if compiled is not None:
            try:
                from orionbelt.service.datasource_selection import resolve_query_source
            except ImportError:
                pass
            else:
                return resolve_query_source(model, compiled)
        return resolve_datasource(model, dialect)
    except ExecutionUnavailableError as exc:
        raise flight.FlightUnavailableError(str(exc)) from None


def build_cache_meta(
    server: OBFlightServer,
    *,
    compiled_sql: str,
    dialect: str,
    context: flight.ServerCallContext | None,
    physical_tables: list[str],
    source: DataSource | None = None,
    key_sql: str | None = None,
) -> dict[str, Any] | None:
    """What a semantic Flight query carries from planning to execution.

    A snapshot of ``source`` (``"source"``), which :func:`execute_sql`
    connects with, so a query runs on the source it was planned for: the
    ticket is fetched later, by a call that need not name the model again.
    When the query is cacheable, also its cache key and TTL (``"key"`` and
    the rest), scoped to that snapshot, else to the dialect's implicit
    source, as REST and pgwire scope it. Read live at execution instead, a
    source that moved to another database in between would store its new
    rows under a key another source shares.

    The key is built from ``key_sql`` when given: the compiled SQL with its
    AND-ed conditions in a fixed order, as REST and pgwire key it, so filters
    given in another order share an entry. ``compiled_sql`` is what runs.

    Without a cache plan (backend disabled, or the TTL resolver decides the
    query isn't cacheable: no refresh contracts + ``no_cache`` unknown
    policy) it carries the source alone, and ``None`` when there is no
    source either.
    """
    if source is not None:
        source = source.snapshot()
    uncached = {"source": source} if source is not None else None
    if server._cache is None or server._cache_config is None:
        return uncached
    backend = getattr(server._cache, "backend_name", "noop")
    if backend == "noop":
        return uncached

    store, model_id = _store_for(server, context)
    if store is None:
        return uncached

    # Delegate key + TTL derivation to the shared, layer-clean core so Flight,
    # REST, and pgwire key and TTL the same compiled query identically (issue
    # #126). v2 keys hash on the compiled SQL string — the canonical, dialect-
    # rendered form actually sent to the warehouse; v3 scopes the key to the
    # datasource (the dialect today), NOT the session, so all three surfaces
    # share one entry per compiled query. Non-deterministic SQL (RAND/NOW/
    # CURRENT_DATE/TABLESAMPLE/...) is rejected inside resolve_cache_plan.
    from orionbelt.service.query_execution import resolve_cache_plan
    from orionbelt.service.user_login import max_cache_ttl

    if source is None:
        # The dialect's own connection, snapshotted as a named source is, so
        # the key and the run read one set of settings. Not in an orionbelt
        # older than implicit_source, which keys it by the dialect alone.
        with contextlib.suppress(ImportError):
            from orionbelt.cache import implicit_source

            source = implicit_source(dialect)
    datasource: str | None = None
    if source is not None:
        # Imported only with a source: an orionbelt older than named sources
        # has no datasource_key_for, and a query without one does not need it.
        from orionbelt.cache import datasource_key_for

        datasource = datasource_key_for(source)
    plan = resolve_cache_plan(
        store=store,
        model_id=model_id,
        dialect=dialect,
        sql=key_sql or compiled_sql,
        physical_tables=physical_tables,
        cache=server._cache,
        cache_config=server._cache_config,
        datasource=datasource,
        max_ttl=max_cache_ttl(source) if source is not None else None,
    )
    ttl_result = plan.ttl_outcome.ttl
    if plan.cache_key is None or ttl_result is None:
        return uncached
    return {
        "key": plan.cache_key,
        "ttl": int(ttl_result.seconds),
        "datasource": plan.datasource,
        "model_id": model_id,
        "physical_tables": physical_tables,
        "dialect": dialect,
        "sql": compiled_sql,
        "source": source,
        # What the key was built from: a result is not stored if the source
        # no longer has it (:func:`cache_put_table`).
        "fingerprint": source.fingerprint() if source is not None else None,
    }


def reject_write_operation(sql: str) -> None:
    """Reject DDL / DML / TCL statements at the door.

    Parses the SQL with sqlglot and rejects anything whose top-level
    node is a write operation. ``SELECT`` and ``WITH ... SELECT`` CTEs
    pass; the catalog-specific ``SHOW`` / ``DESCRIBE`` / ``USE`` /
    ``SET`` statements also pass (handled by catalog mode). Anything
    else raises ``WRITE_OPERATION_REJECTED``.

    Defence-in-depth — the translator already rejects non-SELECT for
    semantic mode, but this guard ensures write ops can't reach the
    warehouse via *any* path.
    """
    # Short-circuit catalog-discovery statements before sqlglot — those
    # are explicitly allowed and parsing them logs a noisy "unsupported
    # syntax. Falling back to Command" warning in sqlglot's default
    # dialect, which would fire on every BI-tool catalog probe.
    upper = sql.strip().upper()
    if upper.startswith(("SHOW ", "DESCRIBE ", "DESC ", "USE ", "SET ")):
        return

    try:
        import sqlglot
        import sqlglot.expressions as exp

        ast = sqlglot.parse_one(sql)
    except Exception:
        # Parse failure isn't a write op per se — let downstream
        # classification surface the right error.
        return
    if isinstance(ast, exp.Select):
        return
    if type(ast).__name__ in _CATALOG_STATEMENT_KINDS:
        return
    # Insert, Update, Delete, Drop, Create, Alter, Truncate, Merge,
    # Commit, Rollback, Grant, Revoke, etc. — all reject.
    kind = type(ast).__name__.upper()
    if kind in {"UNION"}:  # set ops surface as raw
        return
    raise flight.FlightServerError(
        f"[WRITE_OPERATION_REJECTED] {kind} statements are not allowed. "
        "OBSL is read-only — only SELECT queries (and catalog discovery) "
        "reach the warehouse."
    )


def compile_obml(
    server: OBFlightServer,
    obml: dict[str, Any],
    model: Any,
    dialect: str,
    store: Any = None,
    timezone: str | None = None,
) -> tuple[Any, Any]:
    """Compile OBML to SQL using the OrionBelt pipeline directly.

    Returns the parsed ``QueryObject`` with the full ``CompilationResult``, so
    callers reach ``sql`` and ``physical_tables`` (needed for the
    freshness-driven cache TTL) *and* the query the declared result schema is
    built from. The query used to be parsed here and dropped, which left the
    OBML path advertising a schema inferred from the rows while the OBSQL path
    advertised the model's own - the same request answered two ways depending
    on which spelling asked it. *store* and *timezone* are as for :func:`_compile`.
    """
    from orionbelt.compiler.pipeline import CompilationPipeline
    from orionbelt.models.query import QueryObject

    query = QueryObject.model_validate(obml)
    return query, _compile(server, CompilationPipeline(), query, model, dialect, store, timezone)


def _compile(
    server: OBFlightServer,
    pipeline: Any,
    query: Any,
    model: Any,
    dialect: str,
    store: Any = None,
    timezone: str | None = None,
) -> Any:
    """Compile through the session manager's compilation cache when there is one.

    Standalone Flight has no session manager and compiles every time. A query
    the model refuses (an unknown name, one outside the query's perspective,
    a fan-out) is a Flight error carrying each refusal's code, as a
    translation failure is: it used to reach the client as a traceback. With
    *store*, the session store the model is loaded in, a refusal is kept in
    the gap log (:func:`_record_refusal`). *timezone*, the call's
    ``x-obsl-timezone`` header, is the zone written into the SQL.
    """
    from orionbelt.compiler.fanout import FanoutError
    from orionbelt.compiler.resolution import ResolutionError

    # Passed only when the header names a zone: an orionbelt without
    # per-request zones compiles the rest as before.
    zone = {"timezone": _requested_zone(timezone)} if timezone else {}
    manager = server._session_manager
    try:
        if manager is None:
            return pipeline.compile(query, model, dialect, **zone)
        return manager.compilation_cache.compile(pipeline, query, model, dialect, **zone)
    except gap_log.REFUSALS as exc:
        if store is not None:
            _record_refusal(store, exc, query)
        if not isinstance(exc, ResolutionError | FanoutError):
            raise
        detail = "; ".join(f"[{e.code}] {e.message}" for e in exc.errors)
        raise flight.FlightServerError(f"OrionBelt query refused: {detail}") from None


def _requested_zone(timezone: str) -> str:
    """The ``x-obsl-timezone`` header's zone as IANA spells it; a Flight error if
    it names none."""
    from orionbelt.models.semantic import requested_zone

    try:
        zone = requested_zone(timezone)
    except ValueError as exc:
        raise flight.FlightServerError(f"[INVALID_TIMEZONE] {exc}") from None
    assert zone is not None  # a header naming nothing is not passed in
    return zone


def _record_refusal(store: Any, exc: Exception, query: Any = None) -> None:
    """Keep a refused query in the gap log, as REST and pgwire do.

    Under the model's id in its session store, the model :func:`stamp_model
    <ob_flight.server_routing.stamp_model>` reads, so the model's
    ``GET .../gaps`` lists it beside the other surfaces' records.
    """
    models = store.list_models()
    if models:
        gap_log.record_refusal(models[0].model_id, exc, query)


def align_cached_table(table: pa.Table, schema: pa.Schema | None) -> pa.Table:
    """Cast a cache-hit table to the schema Flight advertised in ``FlightInfo``.

    A cached blob carries only inferred Arrow types: an *empty* or all-null
    result serialized by REST/pgwire (which infer types from row values via
    ``encode_data``) decodes to ``null``-typed columns. Streaming that on a
    cache hit would contradict the precise schema Flight already advertised
    (``int64`` vs ``float64``, ``date32`` vs ``timestamp``, …), which strict
    Flight SQL clients validate. Casting the hit to the advertised schema keeps
    the streamed schema stable regardless of which surface wrote the entry or
    whether the result was empty.

    Best-effort and non-destructive: if the columns don't line up by name/order
    or a cast isn't supported, the original table is returned unchanged (better
    a slightly loose schema than a failed query).
    """
    if schema is None:
        return table
    try:
        if table.schema.equals(schema):
            return table
        if list(table.column_names) != list(schema.names):
            # Column set/order differs from the advertised schema — don't risk
            # a positional cast onto the wrong columns.
            return table
        return _moment_where_zoned(_wall_clock_where_naive(table, schema), schema).cast(schema)
    except Exception:
        logger.debug("cache hit schema align failed; streaming raw", exc_info=True)
        return table


def _wall_clock_where_naive(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Read a zoned column as the wall clock, where the model asked for one.

    OBML declares two timestamp types and the difference is the whole point of
    the pair: ``timestamp`` is a wall clock, ``timestamp_tz`` is an instant.
    Arrow reconciles a zoned column with a naive declaration by converting to
    UTC, which answers the second question when the first was asked - measured
    on a ClickHouse server set to Europe/Berlin, a declared 13:45 streamed as
    11:45.

    ClickHouse is the engine that reaches this, because it has no zone-free
    ``DateTime``: the type is an instant that renders against the server's
    timezone. Its own SQL answers ``13:45+02:00``, so 13:45 is the clock the
    statement shows and the one a naive column has to carry.

    Advertising the zone instead was measured and rejected: it makes what a BI
    tool displays depend on the tool's session timezone (13:45 in Berlin, 07:45
    in New York) for a value that has no instant to convert, and it leaves this
    engine alone among the eight in answering a zoned column where the other
    seven answer naive.

    ``local_timestamp`` reads the offset *at each value* rather than once, so a
    column crossing a DST boundary keeps 13:45 on both sides of it - a single
    offset would be an hour out for half the year.

    Stated in terms of the two Arrow types, not the engine: anything answering
    zoned where the model declared naive is read the same way, and a
    ``timestamp_tz`` target is left exactly as it was.
    """
    for i, field in enumerate(schema):
        source = table.column(i).type
        if (
            pa.types.is_timestamp(source)
            and source.tz is not None
            and pa.types.is_timestamp(field.type)
            and field.type.tz is None
        ):
            table = table.set_column(i, field.name, pc.local_timestamp(table.column(i)))
    return table


def _moment_where_zoned(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Read a clock time as the moment it is, where the schema declares a zone.

    A query returns a ``timestamp_tz`` as the clock time in the zone written
    into its SQL, which the schema declares (:func:`semantic_result_schema`).
    Most engines return it without a zone, and a day of one as a date
    (MySQL, ClickHouse); a plain cast would read that clock time as UTC's, so
    00:30 in Berlin streamed as 00:30 UTC. REST, pgwire and the CLI read it by
    the same rule (:func:`~orionbelt.service.result_schema.moments_where_zoned`).
    A column that already names its moment is left to the cast, which keeps
    the moment; one the schema marks :data:`~orionbelt.service.result_schema.
    UTC_TIMES` arrives as UTC times where it arrives without a zone.
    """
    from orionbelt.service.result_schema import UTC_TIMES, moments_where_zoned

    utc_times = frozenset(f.name for f in schema if (f.metadata or {}).get(UTC_TIMES))
    declared = dict(zip(schema.names, schema.types, strict=True))
    return moments_where_zoned(table, declared, utc_times=utc_times)


def _result_table(server: OBFlightServer, cursor: Any) -> pa.Table:
    """The result as Arrow: the driver's own table where it has one.

    Preferring the driver is the whole point. The fallback below builds a
    schema with ``schema_from_description``, which infers Arrow types from
    *sampled values* -- so a column the first batch under-represents gets a
    type the rest of the result then has to fit into. That is the same
    inference class that typed empty columns ``null`` in the cache and
    narrowed governed decimals (#136), and part of what
    ``align_cached_table`` exists to repair afterwards. A driver that hands
    back Arrow has already been told the widths by the warehouse.

    It also makes Flight agree with REST and pgwire by construction: they
    ask the same cursors the same question through
    ``db_executor.try_fetch_arrow``, and two paths inferring types two ways
    is how one column ends up with two types.

    The row path stays for a cursor that offers no Arrow at all.
    """
    table = try_fetch_arrow(cursor)
    if table is not None:
        return table

    # Scan rows for type inference: UNION ALL queries may have NULL-padded
    # columns in early rows.
    first_rows = cursor.fetchmany(server._batch_size)
    schema = schema_from_description(cursor.description, sample_rows=first_rows)

    batches: list[pa.RecordBatch] = []
    if first_rows:
        batches.append(rows_to_batch(first_rows, schema))
    while True:
        rows = cursor.fetchmany(server._batch_size)
        if not rows:
            break
        batches.append(rows_to_batch(rows, schema))

    if not batches:
        batches = [rows_to_batch([], schema)]

    return pa.Table.from_batches(batches)


def execute_sql(
    server: OBFlightServer,
    sql: str,
    dialect: str,
    cache_meta: dict[str, Any] | None = None,
    result_schema: pa.Schema | None = None,
    source: DataSource | None = None,
) -> flight.RecordBatchStream:
    """Execute SQL on a data source and stream results.

    It runs on the source snapshot in ``cache_meta`` (see
    :func:`build_cache_meta`), else on ``source``, else on the dialect's
    implicit source.

    Note: table name rewriting is already handled by ``_prepare_sql``
    during the ``get_flight_info`` phase — no need to rewrite here.

    When ``cache_meta`` carries a cache key (semantic mode + cache
    backend enabled), the function consults the freshness-driven result
    cache first: on hit it decodes the cached Arrow payload and
    returns it directly; on miss it executes against the warehouse
    and writes the resulting ``pa.Table`` back to the cache under
    the TTL resolved at prepare time. See PLAN_freshness_driven_cache.

    ``result_schema`` is the schema advertised in ``FlightInfo`` (from the
    prepare step). A cache hit is cast to it so the streamed schema always
    matches what the client was promised, even for an empty result whose
    cached blob decoded to ``null``-typed columns.
    """
    surface = metrics.SURFACE.set("flight")
    try:
        return _execute_sql(server, sql, dialect, cache_meta, result_schema, source)
    finally:
        metrics.SURFACE.reset(surface)


def _execute_sql(
    server: OBFlightServer,
    sql: str,
    dialect: str,
    cache_meta: dict[str, Any] | None,
    result_schema: pa.Schema | None,
    source: DataSource | None,
) -> flight.RecordBatchStream:
    """:func:`execute_sql`, its queries counted as the ``flight`` surface."""
    if cache_meta is not None and "federated" in cache_meta:
        return execute_federated(server, cache_meta["federated"], result_schema)

    # Virtual metadata tables — served from model, no DB needed
    vt = server._detect_virtual_table(sql)
    if vt is not None:
        return server._query_virtual_table(vt)

    # Cache lookup — only when the prepare step gave us a key + ttl.
    cached = cache_meta is not None and "key" in cache_meta and server._cache is not None
    if cached:
        assert cache_meta is not None
        cached_table = server._cache_get_table(cache_meta["key"])
        if cached_table is not None:
            cached_table = align_cached_table(cached_table, result_schema)
            logger.info(
                "Flight cache HIT: key=%s rows=%d", cache_meta["key"], cached_table.num_rows
            )
            return flight.RecordBatchStream(cached_table)

    from ob_flight.db_router import connection_slot

    # Resolve ``db_connect`` through the ``ob_flight.server`` module so tests
    # that patch ``ob_flight.server.db_connect`` take effect.
    from ob_flight.server import db_connect

    planned = cache_meta.get("source") if cache_meta is not None else None
    target = planned or source or dialect
    from orionbelt.service import metrics
    from orionbelt.service.db_executor import ExecutionUnavailableError

    from ob_flight.db_router import DataSourceBusyError

    started = time.monotonic()
    outcome = "error"
    try:
        stream = _run_on_database(
            server, sql, target, cached, cache_meta, result_schema, connection_slot, db_connect
        )
    except (ExecutionUnavailableError, DataSourceBusyError):
        outcome = "unavailable"
        raise
    else:
        outcome = "ok"
        return stream
    finally:
        metrics.observe_query(
            dialect=dialect,
            source=target if isinstance(target, str) else target.name,
            outcome=outcome,
            seconds=time.monotonic() - started,
        )


def _run_on_database(
    server: OBFlightServer,
    sql: str,
    target: DataSource | str,
    cached: bool,
    cache_meta: dict[str, Any] | None,
    result_schema: pa.Schema | None,
    connection_slot: Any,
    db_connect: Any,
) -> flight.RecordBatchStream:
    """Run ``sql`` on ``target`` and stream its result, writing it to the cache when keyed."""
    # The connection counts against the source's MAX_CONNECTIONS while open.
    with connection_slot(target):
        conn = db_connect(target)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)

            if cursor.description is None:
                schema = pa.schema([pa.field("status", pa.utf8())])
                batch = rows_to_batch([("OK",)], schema)
                table = pa.Table.from_batches([batch])
                return flight.RecordBatchStream(table)

            table = _result_table(server, cursor)

            # Cast to the schema advertised in FlightInfo so the streamed schema
            # matches what the client was promised — e.g. a governed DECIMAL column
            # inferred as decimal128(38, s) narrows to the declared decimal(p, s)
            # (issue #136). Best-effort: a mismatch leaves the table unchanged.
            table = align_cached_table(table, result_schema)

            # Cache populate — write back after a successful warehouse run. Storing
            # the aligned table keeps the cached decimal type consistent with the
            # REST/pgwire writers and with a subsequent Flight cache hit.
            if cached:
                assert cache_meta is not None
                server._cache_put_table(table, cache_meta)

            return flight.RecordBatchStream(table)
        finally:
            conn.close()


def cache_get_table(server: OBFlightServer, key: str) -> pa.Table | None:
    """Look up a Flight cache entry. Returns the decoded ``pa.Table`` or None.

    The cache stores the row data as a gzip'd Arrow IPC blob via the shared
    ``result_codec.decode_data`` / ``encode_data`` codec, so a Flight reader
    consumes a REST/pgwire writer's entry and vice versa (one entry per compiled
    query). Only the columnar data lives in the blob; the response envelope
    (sql, dialect, column types, …) is metadata each surface rebuilds fresh, so
    Flight ignores it and just streams the data table.
    """
    import asyncio

    try:
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(server._cache.get(key))
        finally:
            loop.close()
    except Exception:
        logger.debug("cache.get failed for key=%s", key, exc_info=True)
        return None
    if result is None or not getattr(result, "payload", None):
        return None
    try:
        from orionbelt.cache.result_codec import decode_data

        table: pa.Table = decode_data(result.payload)
        return table
    except Exception:
        logger.debug("cache decode failed for key=%s", key, exc_info=True)
        return None


def cache_put_table(server: OBFlightServer, table: pa.Table, cache_meta: dict[str, Any]) -> None:
    """Serialize a ``pa.Table`` to the shared blob codec and store it.

    REST, pgwire, and Flight share the cache namespace: all store the row data
    as a gzip'd Arrow IPC blob plus a ``columns_json`` schema sidecar, so any
    surface reads any other's entry. The column *types* ride in ``columns_json``
    (key ``type``, vocabulary ``string`` / ``number`` / ``datetime`` /
    ``binary``) so a REST hit on a Flight-written entry rebuilds exact types
    instead of falling back to ``string``.

    Flight already holds a fully-typed table, so it serializes it directly via
    ``encode_table`` rather than round-tripping through Python rows the way
    ``encode_data`` does: re-inferring types would collapse an empty / all-null
    ``int64``/``string`` result to ``null``-typed columns, and a later cache hit
    would then stream a schema that no longer matches the one Flight advertised
    in ``FlightInfo``. Errors are swallowed; cache writes must never break
    execution.
    """
    import asyncio
    import json

    from orionbelt.cache import query_hash as _query_hash
    from orionbelt.cache.result_codec import encode_table

    source = cache_meta.get("source")
    if source is not None and source.fingerprint() != cache_meta.get("fingerprint"):
        # A key file replaced while it ran signed it in as another account
        # (a BigQuery credentials file names its own): its rows are not the key's.
        logger.info("Flight result not cached: the source's key changed while it ran")
        return
    try:
        payload = encode_table(table)
    except Exception:
        logger.debug("cache encode failed", exc_info=True)
        return

    # Column schema sidecar — matches REST's ``[{name, type, format}]`` shape so
    # a cross-surface reader recovers exact types.
    columns_json = json.dumps(
        [
            {"name": field.name, "type": _arrow_to_obsl_type_hint(field.type), "format": None}
            for field in table.schema
        ]
    )

    try:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                server._cache.set(
                    cache_meta["key"],
                    payload,
                    ttl_seconds=cache_meta["ttl"],
                    physical_tables=cache_meta["physical_tables"],
                    datasource=cache_meta["datasource"],
                    model_id=cache_meta["model_id"],
                    query_hash=_query_hash(sql=cache_meta["sql"]),
                    dialect=cache_meta["dialect"],
                    row_count=table.num_rows,
                    columns_json=columns_json,
                )
            )
        finally:
            loop.close()
        logger.info(
            "Flight cache STORE: key=%s ttl=%ds rows=%d size=%dB",
            cache_meta["key"],
            cache_meta["ttl"],
            table.num_rows,
            len(payload),
        )
    except Exception:
        logger.debug("cache.set failed", exc_info=True)
