# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The numbers from 0 to *last*, as rows, where an engine has no series of its own.

A date spine adds them to its first period, so it has to have them all: one
that stops early drops the rows of every later period, without an error. Both
forms reach past the 3652059 days from year 1 to 9999. *last* is SQL; where it
is NULL or below 0, there are no rows.
"""

from __future__ import annotations

from collections.abc import Callable
from textwrap import indent

_DIGITS = ", ".join(f"({digit})" for digit in range(10))


def numbers_by_recursion(last: str) -> str:
    """A query of column ``n``: each number ``n`` adds ``2n + 1`` and ``2n + 2``.

    Every number comes from exactly one other, and the recursion is as deep as
    the last one has bits. Adding 1 at a time is as deep as the series is long,
    and MySQL stops a recursion after 1000 steps.
    """
    return (
        f"WITH RECURSIVE numbers AS (\n"
        f"  SELECT 0 AS n\n"
        f"  UNION ALL\n"
        f"  SELECT 2 * numbers.n + step.i\n"
        f"  FROM numbers CROSS JOIN (SELECT 1 AS i UNION ALL SELECT 2) AS step\n"
        f"  WHERE 2 * numbers.n + step.i <= {last}\n"
        f")\n"
        f"SELECT n FROM numbers WHERE n <= {last}"
    )


def numbers_by_thousands(last: str, below: Callable[[int], str]) -> str:
    """A query of column ``n``, from *below*: the numbers below a power of ten.

    The ten thousand thousands are cut to the ones *last* reaches before the
    numbers of each are made, so a short series stays as cheap as it is short.
    """
    return (
        f"SELECT high.n * 1000 + low.n AS n\n"
        f"FROM (\n"
        f"  SELECT n\n"
        f"  FROM (\n{indent(below(4), '    ')}\n  ) AS thousands\n"
        f"  WHERE n * 1000 <= {last}\n"
        f") AS high\n"
        f"CROSS JOIN (\n{indent(below(3), '  ')}\n) AS low\n"
        f"WHERE high.n * 1000 + low.n <= {last}"
    )


def digits_below(power: int) -> str:
    """The numbers below 10 to the *power*, its digits multiplied out."""
    names = "abcd"[:power]
    number = " + ".join(f"{name}.n * {10**place}" for place, name in enumerate(names))
    digits = "\nCROSS JOIN ".join(f"(VALUES {_DIGITS}) AS {name}(n)" for name in names)
    return f"SELECT {number} AS n\nFROM {digits}"
