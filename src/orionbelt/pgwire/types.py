# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OBSL ``ExecutionResult`` → Postgres wire type mapping.

The executor reports column types as one of four coarse hints —
``number`` / ``string`` / ``datetime`` / ``binary`` — which we
collapse onto a small set of Postgres OIDs. A column the model declares
gets a finer one from the type the catalog gives it (``int8``, ``int4``,
``date``, ``decimal``; see :func:`hint_for_sql_type`), so a result says
what the catalog says.

Numbers are sent on the wire in **binary** format (8-byte IEEE 754
big-endian, ``FLOAT8`` OID). Tableau's JDBC driver, like most
Postgres drivers, parses numerics as binary regardless of
``RowDescription.format_code``; text bytes silently decode as zero.
Everything else (strings, dates, bytea) stays text — they're handled
identically across drivers and text representation is canonical.
"""

from __future__ import annotations

import contextlib
import math
import struct
from datetime import UTC, date, datetime
from datetime import time as dt_time
from decimal import Decimal, InvalidOperation
from typing import Final

# OIDs from PostgreSQL's pg_type catalog. We pick the widest variant per
# family so BI tools don't truncate on the edges.
OID_BOOL: Final[int] = 16
OID_BYTEA: Final[int] = 17
OID_INT8: Final[int] = 20
OID_INT4: Final[int] = 23
OID_TEXT: Final[int] = 25
OID_TEXT_ARRAY: Final[int] = 1009
OID_FLOAT8: Final[int] = 701
OID_NUMERIC: Final[int] = 1700
OID_DATE: Final[int] = 1082
OID_TIME: Final[int] = 1083
OID_TIMESTAMP: Final[int] = 1114
OID_TIMESTAMPTZ: Final[int] = 1184


def oid_for_type_hint(type_hint: str) -> int:
    """Pick a Postgres OID for one of the executor's coarse type hints."""

    if type_hint == "boolean":
        return OID_BOOL
    if type_hint == "number":
        return OID_FLOAT8
    if type_hint == "int8":
        return OID_INT8
    if type_hint == "int4":
        return OID_INT4
    if type_hint == "date":
        return OID_DATE
    if type_hint == "decimal":
        return OID_NUMERIC
    if type_hint == "datetime":
        return OID_TIMESTAMP
    if type_hint == "timestamptz":
        return OID_TIMESTAMPTZ
    if type_hint == "binary":
        return OID_BYTEA
    if type_hint == "text_array":
        return OID_TEXT_ARRAY
    return OID_TEXT


#: The bits of each integer hint's OID.
_INTEGER_BITS: Final[dict[str, int]] = {"int8": 64, "int4": 32}


def hint_for_sql_type(sql_type: str) -> str | None:
    """The hint for a column of the catalog's *sql_type* (DuckDB's spelling),
    where it is finer than the executor's; else None.

    The catalog's ``model`` table is typed from the model, and its
    ``pg_attribute`` reports BIGINT as INT8, INTEGER as INT4, DATE as DATE and
    DECIMAL as NUMERIC. A result reporting FLOAT8 and TIMESTAMP for the same
    columns contradicted it, the disagreement issue #116 removed for governed
    decimals. A timestamp keeps the executor's hint: whether it is sent as a
    clock time or a moment is the router's decision
    (``_decorate_utc_time_columns``), not the catalog's.
    """

    name = sql_type.strip().lower()
    if name == "bigint":
        return "int8"
    if name == "integer":
        return "int4"
    if name == "date":
        return "date"
    if name.startswith(("decimal", "numeric")):
        return "decimal"
    return None


def as_integer(value: object) -> int | None:
    """*value* as an ``int``, where it is a whole number; else None."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    return None


def fits_integer(value: object, type_hint: str) -> bool:
    """True when *value* is a whole number within *type_hint*'s width."""

    number = as_integer(value)
    if number is None:
        return False
    bits = _INTEGER_BITS[type_hint]
    return -(1 << (bits - 1)) <= number < (1 << (bits - 1))


def as_date(value: object) -> date | None:
    """*value* as a ``date``, where it is a day; else None.

    A naive midnight is the day it starts: an engine returns a date
    truncated from a timestamp as one.
    """

    if isinstance(value, datetime):
        if value.tzinfo is None and value.time() == dt_time(0):
            return value.date()
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def format_code_for_type_hint(type_hint: str) -> int:
    """Server-default format code. 0 = text, 1 = binary.

    The actual format sent on the wire is governed by
    ``Bind.result_formats`` (in the extended-query protocol) — see
    :func:`encode_value`'s ``format_code`` parameter. This helper is
    only consulted for the simple-Query path and the Parse-time
    pre-execution cache. We default to **text** because:

    * Simple Query is always text per the Postgres protocol;
    * Pre-execution can't know what format Bind will request later;
    * Text is cheap to convert to binary if Bind asks for it.
    """

    return 0


def can_encode_binary(type_hint: str) -> bool:
    """True when ``encode_value`` actually produces a binary payload.

    Binary encoders exist for every OID the server announces: TEXT
    (``"string"``, the UTF-8 bytes, the same as its text form), FLOAT8
    (``"number"``), INT8 (``"int8"``), INT4 (``"int4"``), NUMERIC
    (``"decimal"``), DATE (``"date"``), TIMESTAMP (``"datetime"``),
    BOOL (``"boolean"``), BYTEA (``"binary"``) and TEXT[]
    (``"text_array"``). Honouring every binary
    request matters twice over: a client that described a statement up
    front (pgjdbc's server-prepared statements) holds that description and
    ignores a later RowDescription's format codes, and psycopg 3 applies
    the first column's format to the whole row, so one text column among
    binary ones breaks decoding.

    Used by the router to compute the *effective* per-column format
    code: a Bind asking for binary on a column we can only emit as
    text must be advertised as text in RowDescription, otherwise
    binary-capable clients misdecode the text bytes per the OID. The
    set is intentionally restricted; widening it requires both an
    encoder (here) and a matching test that round-trips through a real
    Postgres client.
    """

    return type_hint in _BINARY_HINTS


def can_encode_binary_value(value: object, type_hint: str) -> bool:
    """True when ``value`` has a binary form under ``type_hint``'s OID.

    Only a few hints depend on the value: a ``"datetime"`` column announced
    as TIMESTAMP can carry a time of day or an interval, which have no
    TIMESTAMP form, and a ``"text_array"`` needs a list. The router sends such
    a column as text, and says so in its RowDescription.
    """

    if value is None:
        return True
    if type_hint in _INTEGER_BITS:
        return fits_integer(value, type_hint)
    if type_hint == "date":
        return as_date(value) is not None
    if type_hint in ("datetime", "timestamptz"):
        if isinstance(value, (datetime, date)):
            return True
        if isinstance(value, str):
            try:
                datetime.fromisoformat(value)
            except ValueError:
                return False
            return True
        return False
    if type_hint == "text_array":
        return isinstance(value, (list, tuple))
    return True


_BINARY_HINTS: Final[frozenset[str]] = frozenset(
    {
        "string",
        "number",
        "int8",
        "int4",
        "decimal",
        "date",
        "datetime",
        "timestamptz",
        "boolean",
        "binary",
        "text_array",
    }
)


def encode_value(
    value: object,
    type_hint: str,
    format_code: int = 0,
    scale: int | None = None,
) -> str | bytes | None:
    """Encode ``value`` for one DataRow slot.

    ``format_code`` 0 = text, 1 = binary; matches the per-column code
    in ``Bind.result_formats``. For ``"number"`` columns:

    * ``format_code=0`` → decimal-string text (e.g. ``"1329.87"``);
    * ``format_code=1`` → 8 bytes big-endian IEEE 754 FLOAT8.

    For ``"decimal"`` columns (NUMERIC OID, issue #116) the value is always
    serialised as fixed-scale text (e.g. ``"574585.00"``, never ``574585.0``
    or scientific notation) so clients render the declared scale. ``scale`` is
    the column's declared scale; when omitted the value's own precision is kept.

    Other type hints currently always serialise as text — binary
    representations for timestamps, bytea, etc. can land alongside
    Step 7 of design/PLAN_postgres_wire.md. Returns ``None`` for SQL
    NULL (the wire framer emits the ``-1`` length sentinel).
    """

    if value is None:
        return None

    if format_code == 1:
        binary = _encode_binary(value, type_hint, scale)
        if binary is None:
            # Text bytes under a binary format code would be misread by the
            # client; the router checks :func:`can_encode_binary_value` first.
            raise ValueError(f"{type(value).__name__} value has no binary {type_hint!r} form")
        return binary

    if type_hint == "decimal":
        return _encode_decimal_text(value, scale)

    if type_hint in _INTEGER_BITS and (number := as_integer(value)) is not None:
        return str(number)

    if type_hint == "date" and (day := as_date(value)) is not None:
        return day.isoformat()

    if type_hint == "text_array" and isinstance(value, (list, tuple)):
        return _encode_text_array(value)

    if type_hint == "timestamptz":
        moment = _moment(value)
        if moment is not None:
            return moment.isoformat(sep=" ")

    if type_hint == "datetime" and (clock := _wall_clock(value)) is not None:
        # Postgres's text form, ``2026-12-01 13:45:00``. The executor's rows
        # carry a time as JSON's ISO text, ``2026-12-01T13:45:00Z``, and
        # pgjdbc (DBeaver, Tableau) refused it: "Bad value for type
        # timestamp". The wall clock, as the binary form sends it.
        return clock.isoformat(sep=" ")

    if isinstance(value, bool):
        return "t" if value else "f"

    if isinstance(value, (int, float, Decimal)):
        return str(value)

    if isinstance(value, datetime):
        return value.isoformat(sep=" ")

    if isinstance(value, date):
        return value.isoformat()

    if isinstance(value, dt_time):
        return value.isoformat()

    if isinstance(value, (bytes, bytearray, memoryview)):
        if type_hint == "binary":
            return "\\x" + bytes(value).hex()
        return bytes(value).decode("utf-8", errors="replace")

    return str(value)


# Backwards-compatibility shim — kept so existing call sites in the
# catalog / canned paths keep working. New code should call
# :func:`encode_value`.
def encode_text_value(value: object, type_hint: str) -> str | bytes | None:
    """Alias for :func:`encode_value` — accepted for legacy call sites."""

    return encode_value(value, type_hint)


def _encode_text_array(items: list[object] | tuple[object, ...]) -> str:
    """Postgres text-format array literal: ``{a,"b c",NULL}``.

    Elements are quoted when Postgres would quote them (empty, the word
    NULL, or containing a delimiter, brace, quote, backslash or
    whitespace), with ``"`` and ``\\`` backslash-escaped. An empty list is
    ``{}``.
    """

    parts: list[str] = []
    for item in items:
        if item is None:
            parts.append("NULL")
            continue
        text = str(item)
        if text == "" or text.upper() == "NULL" or any(c in '{},"\\' or c.isspace() for c in text):
            text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
        parts.append(text)
    return "{" + ",".join(parts) + "}"


def _encode_binary(value: object, type_hint: str, scale: int | None) -> bytes | None:
    """Binary wire format for ``type_hint``'s OID, or None when there is none.

    None (text fallback) only for a value the OID cannot hold in binary:
    an interval in a ``"datetime"`` column, which has no TIMESTAMP form.
    """

    if type_hint == "number":
        return _encode_float8_binary(value)
    if type_hint in _INTEGER_BITS:
        if not fits_integer(value, type_hint):
            return None
        return struct.pack("!q" if type_hint == "int8" else "!i", as_integer(value))
    if type_hint == "date":
        day = as_date(value)
        # Postgres DATE binary format: int32 days since 2000-01-01.
        return None if day is None else struct.pack("!i", (day - _PG_EPOCH.date()).days)
    if type_hint == "decimal":
        return _encode_numeric_binary(_encode_decimal_text(value, scale))
    if type_hint == "datetime":
        return _encode_timestamp_binary(value)
    if type_hint == "timestamptz":
        return _encode_timestamptz_binary(value)
    if type_hint == "boolean":
        return b"\x01" if value else b"\x00"
    if type_hint == "binary" and isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if type_hint == "text_array" and isinstance(value, (list, tuple)):
        return _encode_text_array_binary(value)
    if type_hint in ("string", "binary"):
        text = encode_value(value, "string")
        return text.encode("utf-8") if isinstance(text, str) else text
    return None


def _encode_text_array_binary(items: list[object] | tuple[object, ...]) -> bytes:
    """Postgres TEXT[] binary format (``array_send``).

    ``ndim, has_nulls, element OID`` (int32 each); for a non-empty array one
    dimension ``(length, lower bound 1)``; then each element as an int32
    length (-1 for NULL) and its UTF-8 bytes. An empty array has ``ndim`` 0.
    """

    if not items:
        return struct.pack("!iiI", 0, 0, OID_TEXT)
    has_nulls = any(item is None for item in items)
    out = [struct.pack("!iiIii", 1, int(has_nulls), OID_TEXT, len(items), 1)]
    for item in items:
        if item is None:
            out.append(struct.pack("!i", -1))
            continue
        data = str(item).encode("utf-8")
        out.append(struct.pack("!i", len(data)) + data)
    return b"".join(out)


#: NUMERIC binary sign words.
_NUMERIC_POS = 0x0000
_NUMERIC_NEG = 0x4000
_NUMERIC_NAN = 0xC000


def _encode_numeric_binary(text: str) -> bytes:
    """Postgres NUMERIC binary format from a plain decimal string.

    ``ndigits, weight, sign, dscale`` (four int16) followed by ``ndigits``
    base-10000 digits; ``weight`` is the power of 10000 of the first digit.
    Leading and trailing zero digits are dropped, as Postgres does; ``dscale``
    keeps the display scale. ``text`` is :func:`_encode_decimal_text`'s output,
    so the binary value carries exactly the scale the text path would.
    """

    try:
        dec = Decimal(text)
    except InvalidOperation:
        return struct.pack("!hhHH", 0, 0, _NUMERIC_NAN, 0)
    sign, digit_tuple, exponent = dec.as_tuple()
    if not isinstance(exponent, int):  # NaN / Infinity
        return struct.pack("!hhHH", 0, 0, _NUMERIC_NAN, 0)
    dscale = max(0, -exponent)
    digits = "".join(map(str, digit_tuple))
    if exponent >= 0:
        int_part, frac_part = digits + "0" * exponent, ""
    else:
        frac_len = -exponent
        int_part = digits[:-frac_len] if len(digits) > frac_len else ""
        frac_part = digits[-frac_len:].rjust(frac_len, "0")
    int_part = int_part.lstrip("0")
    int_part = int_part.rjust(-(-len(int_part) // 4) * 4, "0")
    frac_part = frac_part.ljust(-(-len(frac_part) // 4) * 4, "0")
    groups = [int(int_part[i : i + 4]) for i in range(0, len(int_part), 4)]
    weight = len(groups) - 1
    groups += [int(frac_part[i : i + 4]) for i in range(0, len(frac_part), 4)]
    while groups and groups[0] == 0:
        groups.pop(0)
        weight -= 1
    while groups and groups[-1] == 0:
        groups.pop()
    if not groups:
        weight = 0
    header = struct.pack(
        "!hhHH", len(groups), weight, _NUMERIC_NEG if sign else _NUMERIC_POS, dscale
    )
    return header + struct.pack(f"!{len(groups)}h", *groups)


_PG_EPOCH = datetime(2000, 1, 1)


def _encode_timestamp_binary(value: object) -> bytes | None:
    """Postgres TIMESTAMP binary format: int64 microseconds since 2000-01-01.

    A TIMESTAMP carries the wall clock, so an aware value keeps its local
    time, as the text path renders it. A date is its midnight. Anything
    that is not a point in time (an interval) has no binary form here.
    """

    moment = _wall_clock(value)
    if moment is None:
        return None
    delta = moment - _PG_EPOCH
    micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return struct.pack("!q", micros)


def _wall_clock(value: object) -> datetime | None:
    """*value*, a ``TIMESTAMP`` column's, as the wall clock it shows: an aware
    value keeps its local time, a date is its midnight, ISO text is parsed.
    None for what is not a point in time (a time of day, an interval)."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _moment(value: object) -> datetime | None:
    """*value*, a ``timestamptz`` column's, as the moment it names: an aware
    ``datetime``, or its ISO text with an offset (``Z`` for UTC)."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


_PG_EPOCH_UTC = datetime(2000, 1, 1, tzinfo=UTC)


def _encode_timestamptz_binary(value: object) -> bytes | None:
    """Postgres TIMESTAMPTZ binary format: int64 microseconds since 2000-01-01
    UTC, the moment, which the client shows in the zone the server reports."""
    moment = _moment(value)
    if moment is None:
        return None
    delta = moment - _PG_EPOCH_UTC
    micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return struct.pack("!q", micros)


def _encode_float8_binary(value: object) -> bytes:
    """Postgres FLOAT8 binary format: 8 bytes IEEE 754 big-endian."""

    if isinstance(value, bool):
        # bool is an int subclass — guard before the numeric branch.
        return struct.pack("!d", 1.0 if value else 0.0)
    if isinstance(value, (int, float)):
        return struct.pack("!d", float(value))
    if isinstance(value, Decimal):
        # Decimal → float loses precision past ~15 significant digits;
        # acceptable for BI display, exact arithmetic stays in the DB.
        try:
            f = float(value)
        except (OverflowError, ValueError):
            f = math.nan
        return struct.pack("!d", f)
    # Last-ditch — try to coerce via str → float.
    try:
        return struct.pack("!d", float(str(value)))
    except (TypeError, ValueError):
        return struct.pack("!d", math.nan)


def _encode_decimal_text(value: object, scale: int | None) -> str:
    """Fixed-scale plain-decimal text for a NUMERIC column (issue #116).

    Always emits plain decimal notation (never scientific) and pads to the
    declared ``scale`` so ``574585`` renders as ``574585.00`` and a large
    value renders as ``16050258.53`` rather than ``1.605E7``.
    """

    if isinstance(value, bool):
        value = 1 if value else 0
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    if scale is not None and scale >= 0 and dec.is_finite():
        exponent = dec.as_tuple().exponent
        # Padded to the scale, never rounded to it: an exact value with more
        # digits than the scale says keeps them, as the engine answered it.
        # Rounding turned 0.000000000012 into 0.0000000000. A float's extra
        # digits are its binary representation, not data, so it is rounded.
        if isinstance(value, float) or (isinstance(exponent, int) and -exponent <= scale):
            with contextlib.suppress(InvalidOperation):
                dec = dec.quantize(Decimal(1).scaleb(-scale))
    return format(dec, "f")
