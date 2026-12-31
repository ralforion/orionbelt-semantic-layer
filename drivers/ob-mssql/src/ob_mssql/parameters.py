# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Parameters written into a statement as T-SQL literals.

The clients bind them differently: the ADBC driver sends a decimal as text and
a date as a ``DATETIMEOFFSET``, python-tds sends text as ``NVARCHAR(MAX)``. So
both take the statement with its values written in, each of the type it has in
Python. A quote is the only character T-SQL escapes in a text; a backslash
before a line break is the one other thing it reads, and drops both.
"""

from __future__ import annotations

import datetime
import decimal
import math
import re
import uuid
from typing import Any

from ob_mssql.exceptions import NotSupportedError, ProgrammingError

#: A backslash that would continue its text on the next line.
_CONTINUATION = re.compile(r"\\(?=[\r\n])")

_BIGINT = range(-(2**63), 2**63)
_INT = range(-(2**31), 2**31)


def _text(value: str) -> str:
    if "\x00" in value:
        raise NotSupportedError("A parameter cannot hold a NUL character.")
    parts = [part.replace("'", "''") for part in _CONTINUATION.split(value)]
    if len(parts) == 1:
        return f"N'{parts[0]}'"
    # NVARCHAR(MAX) first, or the sum is cut at 4,000 characters.
    joined = " + ".join(
        f"N'{part}\\'" if i < len(parts) - 1 else f"N'{part}'" for i, part in enumerate(parts)
    )
    return f"(CAST(N'' AS NVARCHAR(MAX)) + {joined})"


def _number(value: int | float | decimal.Decimal) -> str:
    if isinstance(value, int):
        if value in _INT:
            return str(value)
        return f"CAST({value} AS BIGINT)" if value in _BIGINT else str(value)
    if not math.isfinite(value):
        raise NotSupportedError(f"SQL Server has no {value}.")
    if isinstance(value, decimal.Decimal):
        # The point keeps a whole one a DECIMAL: 1 / 2 is 0, and 1. / 2. is 0.5.
        text = format(value, "f")
        return text if "." in text else f"{text}."
    # An exponent makes a literal a FLOAT; a point alone makes it a DECIMAL.
    text = repr(value)
    return text if "e" in text else f"{text}e0"


def literal(value: Any) -> str:
    """*value* as a T-SQL literal; a list, tuple or set as ``(a, b)``."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return f"CAST({int(value)} AS BIT)"
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, (int, float, decimal.Decimal)):
        text = _number(value)
        # Bare, a negative after a minus sign would start a comment.
        return f"({text})" if text.startswith("-") else text
    if isinstance(value, datetime.datetime):
        kind = "DATETIME2(6)" if value.tzinfo is None else "DATETIMEOFFSET(6)"
        return f"CAST('{value.isoformat()}' AS {kind})"
    if isinstance(value, datetime.date):
        return f"CAST('{value.isoformat()}' AS DATE)"
    if isinstance(value, datetime.time) and value.tzinfo is None:
        return f"CAST('{value.isoformat()}' AS TIME(6))"
    if isinstance(value, uuid.UUID):
        return f"CAST('{value}' AS UNIQUEIDENTIFIER)"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    if isinstance(value, (list, tuple, set, frozenset)):
        return "(" + ", ".join(literal(v) for v in value) + ")"
    raise NotSupportedError(f"A {type(value).__name__} cannot be a parameter.")


def render(sql: str, parameters: Any) -> str:
    """*sql* with its ``%s`` or ``%(name)s`` *parameters* written in.

    ``None`` leaves *sql* alone, its ``%`` signs included; otherwise a literal
    ``%`` is ``%%``.
    """
    if parameters is None:
        return sql
    values: Any
    if isinstance(parameters, dict):
        values = {name: literal(value) for name, value in parameters.items()}
    else:
        values = tuple(literal(value) for value in parameters)
    try:
        return str(sql % values)
    except (TypeError, ValueError, KeyError) as exc:
        raise ProgrammingError(f"The parameters do not fit the statement: {exc}") from exc
