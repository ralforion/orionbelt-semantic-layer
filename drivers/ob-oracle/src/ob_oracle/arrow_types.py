# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Arrow types an Oracle result reaches OBSL with.

python-oracledb fetches a result as Arrow (``fetch_df_batches``), with
``fetch_decimals`` on so that a ``NUMBER(p, s)`` is the exact
``decimal128(p, s)`` rather than a double (12.34 as ``NUMBER(18, 2)`` arrived
as a float without it). Three of its types are changed, each by its type and
never by the values a result happens to hold:

=========================  ======================  ===================
Oracle                     python-oracledb gives   ``ob_oracle`` gives
=========================  ======================  ===================
``NUMBER(p)``, p <= 19     decimal128(p, 0)        int64
``VARCHAR2``, ``CLOB``     large_string            string
``DATE``, ``TIMESTAMP(n)`` timestamp[s|ms|us|ns]   timestamp[us]
=========================  ======================  ===================

A whole ``NUMBER`` of up to 19 digits is ``int64``, what the other engines
answer for an integer or a count: the dialect writes OBML's ``int`` as
``NUMBER(10)`` and a ``BIGINT`` as ``NUMBER(19)``, Oracle having no integer
types. ``NUMBER(19)`` holds up to 9999999999999999999, past the largest
``int64`` (9223372036854775807), which no other engine's ``BIGINT`` holds
either: such a value fails the result with
:class:`~ob_oracle.exceptions.DataError` rather than arrive as another type.
A ``NUMBER(20)`` and wider stays a decimal, as a ``DECIMAL(38, 0)`` does
elsewhere.

A ``NUMBER`` declared without a precision has none python-oracledb can give a
decimal, and arrives as ``double``: exact up to 15 significant digits. A
column whose values need more is declared with its precision, or cast in the
model.

python-oracledb takes a timestamp's unit from its precision: seconds for a
``DATE`` (which has a time of day) and a ``TIMESTAMP(0)``, then milliseconds,
microseconds or nanoseconds for up to 3, 6 or 9 digits. Every one is
``timestamp[us]`` here, OBML's ``timestamp`` and what the other engines
answer. No digit is lost: python-oracledb reads a ``TIMESTAMP(9)`` to the
microsecond and no further, so its nanosecond column holds whole
microseconds. A ``TIMESTAMP WITH TIME ZONE`` arrives without its zone, as
the clock time of its own offset: the SQL OBSL writes converts a zoned value
to the query's zone, or to UTC, first.

Everything else is passed through as python-oracledb reads it: a
``BINARY_DOUBLE`` is ``double``, a ``BOOLEAN`` is ``bool``, a ``RAW`` or
``BLOB`` is ``large_binary``.
"""

from __future__ import annotations

import pyarrow as pa

from ob_oracle.exceptions import DataError

#: The widest whole-number ``NUMBER`` read as ``int64``: ``NUMBER(19)``, the
#: dialect's ``BIGINT``.
_INT64_DIGITS = 19


def arrow_type_for(arrow_type: pa.DataType) -> pa.DataType:
    """The type OBSL reads a column python-oracledb gives as *arrow_type* in."""
    if (
        pa.types.is_decimal(arrow_type)
        and arrow_type.scale == 0
        and arrow_type.precision <= _INT64_DIGITS
    ):
        return pa.int64()
    if pa.types.is_large_string(arrow_type):
        return pa.string()
    if pa.types.is_timestamp(arrow_type) and arrow_type.unit != "us":
        return pa.timestamp("us", arrow_type.tz)
    return arrow_type


def normalize(table: pa.Table) -> pa.Table:
    """*table* with each column in the type :func:`arrow_type_for` gives.

    Raises :class:`~ob_oracle.exceptions.DataError`, naming the column, for a
    value the type cannot hold: a whole number past ``int64``.
    """
    for index, field in enumerate(table.schema):
        target = arrow_type_for(field.type)
        if target.equals(field.type):
            continue
        try:
            # Not ``safe=False``: that would wrap a whole number past ``int64``.
            # A nanosecond column holds whole microseconds (see above), so its
            # cast is exact.
            column = table.column(index).cast(target)
        except pa.ArrowInvalid as exc:
            raise DataError(f"Column {field.name!r} cannot be read as {target}: {exc}") from exc
        table = table.set_column(index, field.with_type(target), column)
    return table
