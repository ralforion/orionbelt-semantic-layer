# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Postgres NUMERIC as an Arrow decimal, at the width Postgres reports for it.

ADBC's PostgreSQL driver returns every NUMERIC as
``arrow.opaque[storage_type=string, type_name=numeric]``: the exact digits, as
text. It does so even where the type fixes the width, so a
``CAST(... AS NUMERIC(18, 2))`` arrives as text too. But it records the width
on the field, as the ``POSTGRESQL:typmod`` metadata. Read back, the column is
the decimal Postgres says it is: ``numeric(18,2)`` becomes
``decimal128(18, 2)``, the type the other engines' drivers give for the same
SQL. A client that reads the Arrow (a Parquet writer, a dataframe) then gets a
number, not a string.

Only the type changes. The text holds every digit, and the cast is exact or it
is not made. A NUMERIC without a width stays text: an unconstrained column, or
an expression the query did not cast (typmod ``-1``). So does a column that
holds ``NaN``, which no Arrow decimal can hold.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable, Iterator
from typing import Any

import pyarrow as pa

from ob_postgres.exceptions import DataError

_TYPMOD = b"POSTGRESQL:typmod"
_TYPE_NAMES = (b"POSTGRESQL:type", b"ADBC:postgresql:typname")
#: Postgres adds its varlena header size to every typmod it stores.
_VARHDRSZ = 4
_DECIMAL128_MAX_PRECISION = 38
_DECIMAL256_MAX_PRECISION = 76


def numeric_decimal_type(field: Any) -> Any | None:
    """The Arrow decimal *field* is, or ``None`` where it is not a NUMERIC
    with a width an Arrow decimal can hold."""
    if not _is_numeric_text(field):
        return None
    try:
        typmod = int((field.metadata or {})[_TYPMOD])
    except (KeyError, ValueError):
        return None
    if typmod < _VARHDRSZ:
        return None  # -1: the NUMERIC has no width
    packed = typmod - _VARHDRSZ
    precision = (packed >> 16) & 0xFFFF
    # Eleven bits of two's complement: Postgres 15 allows a negative scale.
    scale = ((packed & 0x7FF) ^ 0x400) - 0x400
    if not (0 <= scale <= precision and 1 <= precision <= _DECIMAL256_MAX_PRECISION):
        return None
    if precision <= _DECIMAL128_MAX_PRECISION:
        return pa.decimal128(precision, scale)
    return pa.decimal256(precision, scale)


def decimal_table(table: Any) -> Any:
    """*table* with each NUMERIC that has a width read as that decimal.

    A column holding a value no decimal can hold, ``NaN``, stays text.
    """
    for i, field in enumerate(table.schema):
        target = numeric_decimal_type(field)
        if target is None:
            continue
        try:
            column = pa.chunked_array(
                [_cast(chunk, target) for chunk in table.column(i).chunks], type=target
            )
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
            continue
        table = table.set_column(i, field.with_type(target), column)
    return table


def decimal_batches(reader: Any) -> Any:
    """*reader* with each NUMERIC that has a width read as that decimal.

    A stream announces its schema before its first batch, so a later batch
    holding ``NaN`` cannot fall back to text as a table does. Reading it
    raises ``pyarrow.ArrowInvalid`` naming the column instead of streaming a
    value the schema cannot hold.

    Closing the reader returned, leaving its ``with`` block or reading it to
    its end closes *reader*, as closing *reader* itself would.
    """
    targets = {
        i: target
        for i, field in enumerate(reader.schema)
        if (target := numeric_decimal_type(field)) is not None
    }
    if not targets:
        return reader
    schema = reader.schema
    for i, target in targets.items():
        schema = schema.set(i, schema.field(i).with_type(target))

    def batches() -> Iterator[Any]:
        try:
            for batch in reader:
                columns = list(batch.columns)
                for i, target in targets.items():
                    try:
                        columns[i] = _cast(columns[i], target)
                    except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                        raise DataError(
                            f"Column '{schema.field(i).name}' is {target} in Postgres but "
                            f"holds a value no Arrow decimal can hold, such as NaN: {exc}"
                        ) from exc
                yield pa.RecordBatch.from_arrays(columns, schema=schema)
        finally:
            reader.close()

    return pa.RecordBatchReader.from_stream(_Stream(schema, batches, reader.close))


class _Stream:
    """*batches* as an Arrow C stream, for ``RecordBatchReader.from_stream``.

    A reader made by ``from_batches`` keeps its batches past ``close()`` - it
    reads on, and lets go of them only when it is collected - so the driver's
    result stayed open after the caller closed it. A reader imported from a C
    stream releases the stream when it is closed, and with it the only
    reference to the generator. *close* then closes the driver's: tied to the
    generator itself, as its ``finally`` runs only once it has started, and a
    reader closed before its first read never starts it.
    """

    def __init__(
        self, schema: Any, batches: Callable[[], Iterator[Any]], close: Callable[[], None]
    ) -> None:
        self._schema = schema
        self._batches = batches
        self._close = close

    def __arrow_c_stream__(self, requested_schema: Any = None) -> Any:
        batches = self._batches()
        weakref.finalize(batches, self._close)
        stream = pa.RecordBatchReader.from_batches(self._schema, batches)
        return stream.__arrow_c_stream__(requested_schema)


def _is_numeric_text(field: Any) -> bool:
    """Whether *field* is a NUMERIC that arrived as text."""
    storage = getattr(field.type, "storage_type", field.type)
    if not (pa.types.is_string(storage) or pa.types.is_large_string(storage)):
        return False
    name = getattr(field.type, "type_name", None)
    if name is None:
        metadata = field.metadata or {}
        name = next((metadata[key].decode() for key in _TYPE_NAMES if key in metadata), None)
    return bool(name == "numeric")


def _cast(array: Any, target: Any) -> Any:
    """*array*'s text, read as *target*."""
    storage = array.storage if isinstance(array, pa.ExtensionArray) else array
    return storage.cast(target)
