# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a batch does nothing but read, so that stopping it halfway loses nothing:
no write, and no change to the session either, such as ``USE`` or ``SET``."""

from __future__ import annotations

import re

#: One token: a text, a quoted name or a comment, none of which say what the
#: batch does; or a query's ``USE HINT(...)``; or a word, variables and temporary
#: tables included, or the semicolon between two statements. A text left open
#: runs to the end, which keeps the scan linear; the server refuses it.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*(?:'|\Z)
      | \[(?:[^\]]|\]\])*(?:\]|\Z)
      | "(?:[^"]|"")*(?:"|\Z)
      | --[^\r\n]*
      | /\*(?P<comment>.*?)(?:\*/|\Z)
      | USE\s+HINT\s*\((?=\s*N?')
      | (?P<word>;|[\w@#$]+)""",
    re.I | re.S | re.X,
)

#: Every word a T-SQL statement other than a query starts with, and the ``INTO``
#: that makes a query write. Two are told apart in :func:`only_reads`: ``FETCH``,
#: which also ends an ``ORDER BY``, and ``END``, which needs one of these first.
_STATEMENTS = frozenset(
    {
        "ADD",
        "ALTER",
        "BACKUP",
        "BEGIN",
        "BULK",
        "CHECKPOINT",
        "CLOSE",
        "COMMIT",
        "CREATE",
        "DBCC",
        "DEALLOCATE",
        "DECLARE",
        "DELETE",
        "DENY",
        "DISABLE",
        "DROP",
        "ENABLE",
        "EXEC",
        "EXECUTE",
        "GET",
        "GOTO",
        "GRANT",
        "IF",
        "INSERT",
        "INTO",
        "KILL",
        "MERGE",
        "MOVE",
        "OPEN",
        "PRINT",
        "RAISERROR",
        "READTEXT",
        "RECEIVE",
        "RECONFIGURE",
        "RESTORE",
        "RETURN",
        "REVERT",
        "REVOKE",
        "ROLLBACK",
        "SAVE",
        "SEND",
        "SET",
        "SETUSER",
        "SHUTDOWN",
        "THROW",
        "TRUNCATE",
        "UPDATE",
        "UPDATETEXT",
        "USE",
        "WAITFOR",
        "WHILE",
        "WRITETEXT",
    }
)


def only_reads(sql: str) -> bool:
    """Whether *sql* is a query, or several, and nothing else.

    T-SQL needs no semicolon between statements, so any word that could start one
    counts wherever it stands. When in doubt it is not a query: a batch that
    starts with any other word may be a procedure's name, and T-SQL nests
    comments, which are not followed here.
    """
    previous = ""
    for token in _TOKEN.finditer(sql):
        if "/*" in (token["comment"] or ""):
            return False
        word = (token["word"] or "").upper()
        if not word or (word == ";" and not previous):
            continue
        if not previous and word not in ("SELECT", "WITH"):
            return False
        if word in _STATEMENTS or (word == "FETCH" and previous not in ("ROW", "ROWS")):
            return False
        previous = word
    return bool(previous)
