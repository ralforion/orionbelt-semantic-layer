# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The ``model`` table: a model read as one table by a SQL client.

Both wire surfaces announce, per model, a table named ``model`` whose columns
are the model's dimensions, measures and metrics: the Postgres catalog as
``"<model>"."model"``, the Flight SQL catalog as ``model`` in schema
``<model>``. A client that browses the catalog and then reads that table asks
for those columns, and gets them back as one semantic query.

This module holds the rules both surfaces share, so the announced schema, the
expansion of ``SELECT *`` and the zero-row probe cannot drift apart. They had:
Flight announced the declared measures only, Postgres the synthesized counts
too, and a ``SELECT *`` over Flight answered with column metadata - nine
columns where the announced schema had six.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlglot
import sqlglot.expressions as exp

if TYPE_CHECKING:
    from orionbelt.models.query import QueryObject
    from orionbelt.models.semantic import SemanticModel

#: The name the ``model`` table goes by in every model's schema.
MODEL_TABLE = "model"


def model_table_columns(model: SemanticModel, perspective: str | None = None) -> list[str]:
    """The ``model`` table's columns, in order: dimensions, measures, metrics.

    Measures include the synthesized counts (``effective_measures``): they are
    measures a query can name, so a table that leaves them out is not the
    model's table. A perspective's table (*perspective*) has its members, in
    the same order.
    """
    columns = [*model.dimensions, *model.effective_measures, *model.metrics]
    if perspective is None:
        return columns
    scope = model.perspectives[perspective]
    listed = {*scope.dimensions, *scope.measures, *scope.metrics}
    return [name for name in columns if name in listed]


def asks_for_every_column(query: QueryObject, model: SemanticModel) -> bool:
    """Whether *query* selects every column of its table, as ``SELECT *`` over it does.

    Its table is the ``model`` table, or its perspective's. That asks for every
    dimension, measure and metric in one query, which a single star schema
    answers and many models do not. A table of one column is not counted:
    naming the column is the same query.
    """
    asked = [*query.select.dimensions, *query.select.measures]
    if not all(isinstance(name, str) for name in asked):
        return False
    columns = model_table_columns(model, query.perspective)
    return len(columns) > 1 and len(asked) == len(columns) and set(asked) == set(columns)


def read_perspective(statement: exp.Expr, model: SemanticModel) -> str | None:
    """The perspective whose table *statement* reads FROM, if it reads one."""
    source = statement.args.get("from_") if isinstance(statement, exp.Select) else None
    table = source.this if source is not None else None
    return table_perspective(model, table.name) if isinstance(table, exp.Table) else None


def unqualify_perspective(sql: str, model: SemanticModel) -> str:
    """*sql* with the columns it qualifies by a perspective's table unqualified.

    BI tools qualify every column (``"finance"."Region"`` or by the table's
    alias); the translator reads a qualified name as a data object's column,
    as it does after the ``"model".`` prefix is stripped. Unchanged unless the
    statement reads a perspective's table.
    """
    if not model.perspectives:
        return sql
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.SqlglotError:
        return sql  # the translator reports it
    tables = {
        table.alias_or_name.lower()
        for table in parsed.find_all(exp.Table)
        if table_perspective(model, table.name) is not None
    }
    if not tables:
        return sql
    for column in parsed.find_all(exp.Column):
        if column.table.lower() in tables:
            for part in ("table", "db", "catalog"):
                column.set(part, None)
    return parsed.sql(dialect="postgres")


def table_perspective(model: SemanticModel, table: str) -> str | None:
    """The perspective a table of the model's schema named *table* is, if any.

    Beside ``model``, the schema holds one table per perspective, named as the
    perspective is; an unquoted name reads lower case, as the names are.
    """
    name = table.lower()
    return name if name in model.perspectives else None


def _parse_select(sql: str) -> exp.Select | None:
    """*sql* as a ``SELECT``, or ``None`` for anything else or unparseable."""
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.SqlglotError:  # unparseable is "not this shape"
        return None
    return parsed if isinstance(parsed, exp.Select) else None


def _is_lone_plain_star(select: exp.Select) -> bool:
    """Whether the projection is exactly ``*`` or ``t.*``, undecorated.

    ``* EXCLUDE (...)``, ``* REPLACE (...)`` and ``* RENAME (...)`` change the
    columns; expanding them to the plain list would drop the modifier and
    answer a different query, so they are left to the translator's refusal.
    """
    if len(select.expressions) != 1:
        return False
    item = select.expressions[0]
    star = item.this if isinstance(item, exp.Column) else item
    return isinstance(star, exp.Star) and not any(star.args.values())


def _is_false_literal(node: exp.Expr) -> bool:
    """``FALSE``, ``1 = 0`` or ``0 = 1``: the forms BI tools probe with."""
    if isinstance(node, exp.Boolean):
        return node.this is False
    if isinstance(node, exp.EQ):
        sides = {node.left.sql(), node.right.sql()}
        return sides == {"0", "1"}
    return False


def _row_limit(select: exp.Select) -> str | None:
    """The row count a ``LIMIT n`` or ``FETCH FIRST n ROWS ONLY`` asks for, as SQL.

    The two are different nodes: ``Limit`` keeps the count in ``expression``,
    ``Fetch`` in ``count`` - and reading ``expression`` off a ``Fetch`` raised,
    which closed a pgwire client's connection. ``None`` when there is no
    limit, or a ``FETCH`` without a count (one row).
    """
    limit = select.args.get("limit")
    if isinstance(limit, exp.Limit):
        count = limit.expression
    elif isinstance(limit, exp.Fetch):
        count = limit.args.get("count")
    else:
        return None
    return count.sql() if count is not None else None


def is_metadata_probe(sql: str) -> bool:
    """Return ``True`` for ``SELECT *`` column-discovery probes.

    BI tools (Tableau, Power BI, DBeaver, ...) ask "what columns does this
    table have" with ``SELECT * FROM x WHERE 1=0`` or ``SELECT * FROM x LIMIT
    0`` (``FETCH FIRST 0 ROWS ONLY`` is the same probe). The answer is the
    table's column shape and no rows.

    Crucially, the gate is BOTH ``SELECT *`` AND the zero-row clause.
    ``SELECT "Customer Country" FROM commerce LIMIT 0`` has explicit columns
    the BI tool already knows about - it is a semantic query, and routing every
    ``LIMIT 0`` / ``WHERE 1=0`` query away from the translator misroutes it.

    Read from the parsed statement, not the text: a ``/* LIMIT 0 */`` comment
    or a ``'LIMIT 0'`` string literal turned a real query into a probe and
    answered it with no rows.
    """
    select = _parse_select(sql)
    if select is None or not _is_lone_plain_star(select):
        return False
    if _row_limit(select) == "0":
        return True
    where = select.args.get("where")
    if where is None:
        return False
    condition = where.this
    conjuncts = condition.flatten() if isinstance(condition, exp.And) else [condition]
    return any(_is_false_literal(conjunct) for conjunct in conjuncts)


def expand_model_star(sql: str, model: SemanticModel) -> str | None:
    """Rewrite ``SELECT * FROM [<schema>.]model ...`` to name every column.

    So too over a perspective's table (``SELECT * FROM finance``): its columns.

    The star becomes :func:`model_table_columns`, the same list the catalogs
    announce, so the result has exactly the shape a client bound from the
    catalog. ``WHERE`` / ``ORDER BY`` / ``LIMIT`` are kept. A qualified star
    (``m.*``) counts as one.

    Only a lone star over the ``model`` table is rewritten. ``SELECT *,
    "Total Revenue"`` and ``SELECT * FROM <model>`` (the OBSQL form) are left
    to the translator, which refuses a star: the table is something a client
    can bind to, an OBSQL query names what it wants. Returns ``None`` when the
    statement is not that shape, or the model exposes no columns.
    """
    parsed = _parse_select(sql)
    if parsed is None or parsed.args.get("joins"):
        return None
    source = parsed.args.get("from_")
    if source is None or not isinstance(source.this, exp.Table):
        return None
    table = source.this.name
    perspective = table_perspective(model, table)
    if table.lower() != MODEL_TABLE and perspective is None:
        return None
    if not _is_lone_plain_star(parsed):
        return None
    columns = model_table_columns(model, perspective)
    if not columns:
        return None
    parsed.set("expressions", [exp.column(name, quoted=True) for name in columns])
    return parsed.sql(dialect="postgres")
