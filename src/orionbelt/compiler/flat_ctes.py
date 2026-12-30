# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""One ``WITH`` clause, at the top of the statement.

A wrapper that plans a query of its own (a ``reaggregate`` metric's first
stage, a filter context's scan, the sort keys of measures the query does not
select) nested that query with its CTEs: ``WITH a AS (WITH b AS (...) SELECT
...)``, or a ``WITH`` inside a derived table. Engines differ on that: SQL
Server takes a ``WITH`` at the top of a statement only, Oracle refuses some
nested forms (ORA-32034), and Snowflake resolves a nested name to an outer CTE
of the same name. It is also hard to read.

:func:`flat_ctes` moves every nested CTE to the top, just before the CTE that
reads it. Each keeps its name unless the statement uses it already, and then
takes a number: ``base``, ``base_2``. The statement's own CTEs keep theirs, so
a query that nests none is unchanged. Nothing is shared or dropped: each CTE is
read as often as before. SQL a dialect writes as text keeps the ``WITH`` it holds
(MySQL's recursive date spine).
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import fields, is_dataclass, replace
from typing import Any

from orionbelt.ast.nodes import CTE, From, Join, RawSQL, Select
from orionbelt.dialect.base import Dialect

#: The longest identifier every engine takes: PostgreSQL cuts at 63 bytes, and
#: two names cut to the same text are one.
_LONGEST_NAME = 63


def _reads_in_text(dialect: Dialect) -> re.Pattern[str]:
    """What matches each one-part name SQL written as text (a period-over-period
    metric's CTEs) reads after ``FROM`` or ``JOIN``, as the groups ``clause``,
    ``name`` and ``alias`` (the space or ``AS`` before an alias after it, if any;
    the alias itself is the next quoted name).

    It also matches, with no group, all that may hold such words without
    reading anything, so a scan steps over it: a filter's value is data. A
    string (``'a\\'`` ends on an engine that doubles its quotes, and goes on
    where a backslash escapes them), any other quoted name, a comment.
    """
    string = r"'(?:[^'\\]|\\.|'')*'"
    if dialect.quote_string_literal("\\") == r"'\'":
        string = r"'(?:[^']|'')*'"
    backquoted = r"`(?:[^`]|``)*`"
    if dialect.quote_identifier("`") == r"`\``":
        backquoted = r"`(?:[^`\\]|\\.)*`"
    # MySQL reads ``5--3`` as a subtraction.
    line_comment = r"--(?=\s)[^\n]*" if dialect.name == "mysql" else r"--[^\n]*"
    opens, closes, bracketed = '["`]', '["`]', []
    if dialect.quote_identifier("a") == "[a]":  # elsewhere a subscript
        opens, closes, bracketed = r"\[", r"\]", [r"\[(?:[^\]]|\]\])*\]"]
    read = (
        rf"""(?P<clause>\b(?:FROM|JOIN)\s+){opens}(?P<name>[^"`\]\\]+){closes}"""
        rf"""(?!{closes}|\s*\.)(?P<alias>\s+(?:AS\b|(?={opens})))?"""
    )
    skipped = [string, r'"(?:[^"]|"")*"', backquoted, *bracketed, line_comment, r"/\*.*?\*/"]
    return re.compile("|".join([read, *skipped]), re.IGNORECASE | re.DOTALL)


def flat_ctes(ast: Select, dialect: Dialect) -> Select:
    """*ast* with the CTEs of its nested queries at its own top."""
    if not any(isinstance(n, Select) and n.ctes for n in _nodes(ast) if n is not ast):
        return ast
    taken = {cte.name.casefold() for cte in ast.ctes}
    reads = _reads_in_text(dialect)
    taken |= {table.casefold() for table in _tables(ast, frozenset(), reads)}
    return _Flattener(dialect, taken, reads).flat(ast)


def _nodes(node: Any) -> Iterator[Any]:
    """Every AST node in *node*, itself included."""
    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, (list, tuple)):
            pending.extend(current)
        elif is_dataclass(current):
            yield current
            pending.extend(getattr(current, f.name) for f in fields(current))


def _tables(node: Any, scope: frozenset[str], reads: re.Pattern[str]) -> Iterator[str]:
    """The one-part names *node* reads that are no CTE in *scope*: tables.

    A CTE at the top is in scope for the whole statement, so one of these names
    would take the table's place wherever it is read. The planner writes a
    table as the dialect quotes it, and a CTE's bare name.
    """
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _tables(item, scope, reads)
    elif isinstance(node, RawSQL):
        for read in reads.finditer(node.sql):
            if read["name"] and read["name"] not in scope:
                yield read["name"]
    elif is_dataclass(node):
        if isinstance(node, Select):
            for cte in node.ctes:
                yield from _tables(cte.query, scope, reads)
                scope |= {cte.name}
            node = replace(node, ctes=[])
        elif (
            isinstance(node, (From, Join))
            and isinstance(node.source, str)
            and node.source not in scope
        ):
            yield node.source.strip('"`[]')
        for f in fields(node):
            yield from _tables(getattr(node, f.name), scope, reads)


class _Flattener:
    def __init__(self, dialect: Dialect, taken: set[str], reads: re.Pattern[str]) -> None:
        self._dialect = dialect
        self._taken = taken
        self._reads = reads
        self._ctes: list[CTE] = []

    def flat(self, ast: Select) -> Select:
        names: dict[str, str] = {}
        for cte in ast.ctes:
            self._ctes.append(CTE(name=cte.name, query=self._rebuilt(cte.query, names)))
            names[cte.name] = cte.name
        body: Select = self._rebuilt(replace(ast, ctes=[]), names)
        return replace(body, ctes=self._ctes)

    def _rebuilt(self, node: Any, names: Mapping[str, str]) -> Any:
        """*node* with its own CTEs moved to the top, reading each CTE in scope
        by the name it has there (*names*)."""
        if isinstance(node, (list, tuple)):
            return type(node)([self._rebuilt(item, names) for item in node])
        if not is_dataclass(node) or isinstance(node, type):
            return node
        if isinstance(node, RawSQL):
            return replace(node, sql=self._renamed_in_text(node.sql, names))
        if isinstance(node, Select) and node.ctes:
            names = dict(names)
            for cte in node.ctes:
                query = self._rebuilt(cte.query, names)
                names[cte.name] = self._free_name(cte.name)
                self._ctes.append(CTE(name=names[cte.name], query=query))
            node = replace(node, ctes=[])
        elif isinstance(node, (From, Join)) and isinstance(node.source, str):
            name = names.get(node.source, node.source)
            if name != node.source:
                # Its columns still resolve, by the alias.
                node = replace(node, source=name, alias=node.alias or node.source)
        return replace(
            node,
            **{f.name: self._rebuilt(getattr(node, f.name), names) for f in fields(node) if f.init},
        )

    def _renamed_in_text(self, sql: str, names: Mapping[str, str]) -> str:
        """*sql* reading each renamed CTE by its new name, aliased as the old."""

        def renamed(read: re.Match[str]) -> str:
            old = read["name"]
            new = names.get(old, old) if old else old
            if new == old:
                return read[0]
            relation = self._dialect.quote_identifier(new)
            if read["alias"]:
                return f"{read['clause']}{relation}{read['alias']}"
            alias = self._dialect.quote_identifier(old)
            return f"{read['clause']}{self._dialect.alias_relation(relation, alias)}"

        return self._reads.sub(renamed, sql)

    def _free_name(self, name: str) -> str:
        """*name*, or the first *name*, numbered, that the statement does not use."""
        candidate, number = name, 1
        while candidate.casefold() in self._taken:
            number += 1
            suffix = f"_{number}"
            candidate = f"{name[: _LONGEST_NAME - len(suffix)]}{suffix}"
        self._taken.add(candidate.casefold())
        return candidate
