# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a batch may do more than read."""

from __future__ import annotations

import re

#: One token: a text, a quoted name or a comment, none of which say what the
#: batch does; or a word, variables and temporary tables included. One left open
#: runs to the end, which keeps the scan linear; the server refuses it.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*(?:'|\Z)
      | \[(?:[^\]]|\]\])*(?:\]|\Z)
      | "(?:[^"]|"")*(?:"|\Z)
      | --[^\r\n]*
      | /\*(?P<comment>.*?)(?:\*/|\Z)
      | (?P<word>[\w@#$]+)""",
    re.S | re.X,
)

#: Words that change data, or decide what becomes of the transaction.
_ACTS = frozenset(
    {
        "ALTER",
        "BEGIN",
        "COMMIT",
        "CREATE",
        "DELETE",
        "DENY",
        "DISABLE",
        "DROP",
        "ENABLE",
        "EXEC",
        "EXECUTE",
        "GRANT",
        "INSERT",
        "INTO",
        "MERGE",
        "RAISERROR",
        "RECEIVE",
        "REVOKE",
        "ROLLBACK",
        "SAVE",
        "SEND",
        "THROW",
        "TRUNCATE",
        "UPDATE",
        "UPDATETEXT",
        "WRITETEXT",
    }
)


def only_reads(sql: str) -> bool:
    """Whether *sql* is a query, or several, and nothing else.

    When in doubt it is not: a batch that starts with any other word may be a
    procedure's name, and T-SQL nests comments, which are not followed here.
    """
    first = True
    for token in _TOKEN.finditer(sql):
        if "/*" in (token["comment"] or ""):
            return False
        word = (token["word"] or "").upper()
        if not word:
            continue
        if (first and word not in ("SELECT", "WITH")) or word in _ACTS:
            return False
        first = False
    return not first
