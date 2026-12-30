# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Post-generation SQL validation and pretty-printing using sqlglot."""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass

import sqlglot
from sqlglot import Token, TokenType
from sqlglot.dialects.trino import Trino
from sqlglot.errors import SqlglotError

from orionbelt.dialect.clickhouse import STATEMENT_SETTINGS


class ObslDremio(Trino):
    """Trino, the closest sqlglot dialect to Dremio's Calcite SQL, plus ``_UTF8'...'``.

    The Dremio dialect writes text outside Latin-1 as ``SUBSTR(_UTF8'...', 1)``
    (:meth:`~orionbelt.dialect.dremio.DremioDialect.quote_string_literal`),
    which Trino's tokenizer rejects. Registered with sqlglot as
    ``obsldremio``, its class name lowercased. It parses Dremio's SQL to
    validate it; it does not write it (:func:`_laid_out`).
    """

    class Tokenizer(Trino.Tokenizer):
        KEYWORDS = {**Trino.Tokenizer.KEYWORDS, "_UTF8": TokenType.INTRODUCER}


# Map OrionBelt dialect names to sqlglot dialect identifiers.
_DIALECT_MAP: dict[str, str] = {
    "bigquery": "bigquery",
    "clickhouse": "clickhouse",
    "databricks": "databricks",
    "dremio": "obsldremio",
    "duckdb": "duckdb",
    "mssql": "tsql",
    "mysql": "mysql",
    "oracle": "oracle",
    "postgres": "postgres",
    "snowflake": "snowflake",
}


def validate_sql(sql: str, dialect_name: str) -> list[str]:
    """Parse SQL with sqlglot for the given dialect.

    Returns a list of error messages (empty if valid).
    Validation is non-blocking — callers should treat errors as warnings.
    """
    sg_dialect = _DIALECT_MAP.get(dialect_name)
    if sg_dialect is None:
        return [f"Unknown dialect '{dialect_name}' — skipping SQL validation"]

    # Parse only. ``transpile`` would also generate SQL back, but generation
    # runs at ``unsupported_level=WARN`` and only logs, so it never adds a
    # ``SqlglotError`` a parse does not raise; it cost ~15% of validation.
    errors: list[str] = []
    try:
        sqlglot.parse(_without_settings(sql, dialect_name)[0], read=sg_dialect)
    except SqlglotError as exc:
        errors.append(str(exc))
    return errors


def format_sql(sql: str, dialect_name: str) -> str:
    """Pretty-print SQL with sqlglot, one expression per line.

    Falls back to the original SQL string on unknown dialect or parse error,
    matching the non-blocking philosophy of :func:`validate_sql`.
    """
    sg_dialect = _DIALECT_MAP.get(dialect_name)
    if sg_dialect is None:
        return sql
    cached = _FORMAT_MEMO.get(sql, sg_dialect)
    if cached is not None:
        return cached
    body, settings = _without_settings(sql, dialect_name)
    formatted = _pretty(body, sg_dialect) + settings
    _FORMAT_MEMO.put(sql, sg_dialect, formatted)
    return formatted


def _without_settings(sql: str, dialect_name: str) -> tuple[str, str]:
    """*sql* and the ClickHouse ``SETTINGS`` suffix the dialect ends it with.

    sqlglot rejects the clause after ``GROUP BY ALL`` and ``WITH ROLLUP``,
    which ClickHouse accepts, so the statement is parsed without it.
    """
    suffix = f"\n{STATEMENT_SETTINGS}"
    if dialect_name == "clickhouse" and sql.endswith(suffix):
        return sql.removesuffix(suffix), suffix
    return sql, ""


#: The dialects whose SQL is laid out (:func:`_laid_out`), never written again
#: by sqlglot, which would change what it computes.
_LAID_OUT = frozenset({"obsldremio", "oracle", "tsql"})


def _pretty(sql: str, sg_dialect: str) -> str:
    if sg_dialect in _LAID_OUT:
        return _laid_out(sql, sg_dialect)
    try:
        return sqlglot.transpile(sql, read=sg_dialect, write=sg_dialect, pretty=True)[0]
    except SqlglotError:
        return sql


#: A clause of a query, which starts a line of its own.
_CLAUSES = frozenset(
    {
        TokenType.WITH,
        TokenType.SELECT,
        TokenType.FROM,
        TokenType.WHERE,
        TokenType.GROUP_BY,
        TokenType.HAVING,
        TokenType.QUALIFY,
        TokenType.ORDER_BY,
        TokenType.LIMIT,
        TokenType.OFFSET,
        TokenType.FETCH,
        TokenType.UNION,
        TokenType.EXCEPT,
        TokenType.INTERSECT,
        TokenType.JOIN,
    }
)

#: The words that start a join before ``JOIN``: ``LEFT OUTER JOIN`` is one clause.
_JOIN_WORDS = frozenset(
    {
        TokenType.LEFT,
        TokenType.RIGHT,
        TokenType.INNER,
        TokenType.OUTER,
        TokenType.FULL,
        TokenType.CROSS,
        TokenType.NATURAL,
    }
)

#: The tokens of Dremio's string literals: ``'ab'``, ``N'ab'``, ``X'ab'`` and
#: ``U&'ab'``. Dremio reads one written on the next line as the same literal
#: (``N'ab'`` then ``'cd'``), and only there.
_STRINGS = frozenset(
    {
        TokenType.STRING,
        TokenType.NATIONAL_STRING,
        TokenType.HEX_STRING,
        TokenType.UNICODE_STRING,
    }
)

#: The clauses whose items, separated by commas, are listed one per line.
_LISTS = frozenset({TokenType.SELECT, TokenType.GROUP_BY, TokenType.ORDER_BY})


@dataclass
class _Query:
    """A query being laid out: the parentheses it is inside, and its indent."""

    depth: int
    indent: str


def _laid_out(sql: str, sg_dialect: str) -> str:
    """*sql*, a line for each clause and list item, indented by query: only the
    space between its tokens changes.

    For Dremio, which no sqlglot dialect writes back as it was: Trino, the one
    it is parsed with, rewrites ``CONVERT_TIMEZONE``, ``TIMESTAMPDIFF``,
    ``DAYOFWEEK``, ``PERCENTILE_DISC`` and more into functions Dremio does not
    have or that compute something else, and sqlglot's own Dremio dialect
    others, so the SQL shown could not be run as it was. And for Oracle, whose
    ``TIMESTAMP '... +00:00'`` sqlglot writes as a ``TO_TIMESTAMP`` with no
    zone in its format (ORA-01830), and ``BINARY_DOUBLE`` as ``DOUBLE
    PRECISION``, a decimal ``NUMBER`` there. Every token here is the one the
    compiler wrote, and the result is returned only if it reads as the same
    tokens with the same comments.
    """
    dialect = sqlglot.Dialect.get_or_raise(sg_dialect)
    try:
        tokens = dialect.tokenize(sql)
    except SqlglotError:
        return sql
    queries = [_Query(depth=0, indent="")]
    depth, end, line = 0, 0, ""
    listing = closed = False
    parts: list[str] = []
    for i, token in enumerate(tokens):
        gap = sql[end : token.start]
        end = token.end + 1
        kind = token.token_type
        before = tokens[i - 1].token_type if i else None
        after = tokens[i + 1].token_type if i + 1 < len(tokens) else None
        query = queries[-1]
        # Whether the query in parentheses just closed, carried over its comma.
        cte, closed = closed, closed and kind == TokenType.COMMA
        if kind == TokenType.R_PAREN and depth == query.depth and len(queries) > 1:
            queries.pop()
            line = queries[-1].indent
            gap = gap.rstrip() + "\n" + line  # with a comment before it
            closed = True
        elif gap.strip():
            pass  # a comment, kept where it is
        elif before in _STRINGS and kind in _STRINGS:
            pass  # a literal continued: Dremio reads it only on the next line
        elif not i:
            gap = ""
        elif depth != query.depth:
            gap = " " if gap else ""
        elif _starts_clause(kind, before, after):
            line = query.indent
            gap = "\n" + line
        elif listing and kind not in (TokenType.DISTINCT, TokenType.ALL):
            line = query.indent + "  "
            gap = "\n" + line
        elif before == TokenType.COMMA:
            # The next common table expression starts where the first one did.
            line = query.indent + ("" if cte else "  ")
            gap = "\n" + line
        else:
            gap = " " if gap else ""
        if listing and kind not in (TokenType.DISTINCT, TokenType.ALL):
            listing = False
        if depth == query.depth and kind in _LISTS and after != TokenType.ALL:
            listing = True
        parts.append(gap + sql[token.start : end])
        if kind == TokenType.L_PAREN:
            depth += 1
            if after in (TokenType.SELECT, TokenType.WITH):
                queries.append(_Query(depth=depth, indent=line + "  "))
                line = queries[-1].indent
        elif kind == TokenType.R_PAREN:
            depth -= 1
    laid = "".join(parts) + sql[end:].rstrip()
    try:
        again = dialect.tokenize(laid)
    except SqlglotError:
        return sql
    if _read(again) != _read(tokens):
        return sql
    return laid


def _read(tokens: list[Token]) -> list[tuple[TokenType, str, list[str]]]:
    """What *tokens* say: each one's type and text, and the comments by it."""
    return [(t.token_type, t.text, t.comments) for t in tokens]


def _starts_clause(kind: TokenType, before: TokenType | None, after: TokenType | None) -> bool:
    """Whether a token of *kind* starts a clause: ``LEFT`` of ``LEFT JOIN`` but
    not of ``LEFT(name, 3)``, and ``JOIN`` only where no join word came before."""
    if kind in _JOIN_WORDS:
        return before not in _JOIN_WORDS and after != TokenType.L_PAREN
    if kind == TokenType.JOIN:
        return before not in _JOIN_WORDS
    return kind in _CLAUSES


class _FormatMemo:
    """Recently formatted SQL, bounded by entry count and by characters held.

    Every REST response formats its SQL, and a repeated query (a compilation
    cache hit, a dashboard refresh) formats the same string again: ~1.2 ms of
    parse + generate on the TPC-DS example. Formatting is a pure function of
    two strings, so recent results are kept. An entry holds the SQL and its
    formatted form; SQL longer than ``max_entry_chars`` is formatted every time
    and never kept, so a few very large queries cannot pin memory, and the
    total is capped at ``max_chars`` (least recently used evicted first).
    """

    def __init__(self, max_entries: int, max_chars: int, max_entry_chars: int) -> None:
        self.max_entries = max_entries
        self.max_chars = max_chars
        self.max_entry_chars = max_entry_chars
        self._entries: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._chars = 0
        self._lock = threading.Lock()

    def get(self, sql: str, sg_dialect: str) -> str | None:
        with self._lock:
            formatted = self._entries.get((sql, sg_dialect))
            if formatted is not None:
                self._entries.move_to_end((sql, sg_dialect))
            return formatted

    def put(self, sql: str, sg_dialect: str, formatted: str) -> None:
        size = len(sql) + len(formatted)
        if len(sql) > self.max_entry_chars:
            return
        with self._lock:
            previous = self._entries.pop((sql, sg_dialect), None)
            if previous is not None:
                self._chars -= len(sql) + len(previous)
            self._entries[(sql, sg_dialect)] = formatted
            self._chars += size
            while self._entries and (
                len(self._entries) > self.max_entries or self._chars > self.max_chars
            ):
                (old_sql, _), old = self._entries.popitem(last=False)
                self._chars -= len(old_sql) + len(old)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._chars = 0

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def chars(self) -> int:
        return self._chars


# 512 entries, at most ~8 MB of text; SQL over 64 KB is not kept.
_FORMAT_MEMO = _FormatMemo(max_entries=512, max_chars=8 * 1024 * 1024, max_entry_chars=64 * 1024)
