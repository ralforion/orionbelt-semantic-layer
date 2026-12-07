# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A Postgres NUMERIC reaches the caller as the decimal Postgres reports.

ADBC hands every NUMERIC over as text, and records its width as the
``POSTGRESQL:typmod`` field metadata. These tables are built the way ADBC
builds them: ``1179654`` is the typmod Postgres reported, measured, for
``CAST(... AS NUMERIC(18, 2))``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pyarrow as pa
import pytest

from ob_postgres.connection import Connection
from ob_postgres.numeric import decimal_batches, decimal_table, numeric_decimal_type

OPAQUE = pa.opaque(pa.string(), "numeric", "PostgreSQL")


def _typmod(precision: int, scale: int) -> int:
    """The typmod Postgres stores for ``numeric(precision, scale)``."""
    return ((precision << 16) | (scale & 0x7FF)) + 4


def _field(name: str, typmod: int, type_: pa.DataType = OPAQUE) -> pa.Field:
    return pa.field(
        name,
        type_,
        metadata={
            b"ADBC:postgresql:typname": b"numeric",
            b"POSTGRESQL:type": b"numeric",
            b"POSTGRESQL:typmod": str(typmod).encode(),
        },
    )


def _table(field: pa.Field, values: list[str | None]) -> pa.Table:
    storage = pa.array(values, pa.string())
    column = storage.cast(field.type) if field.type != pa.string() else storage
    return pa.Table.from_arrays([column], schema=pa.schema([field]))


def test_the_measured_typmod_is_numeric_18_2() -> None:
    assert _typmod(18, 2) == 1179654
    assert numeric_decimal_type(_field("a", 1179654)) == pa.decimal128(18, 2)


def test_a_numeric_with_a_width_is_that_decimal() -> None:
    table = decimal_table(_table(_field("Revenue", 1179654), ["93680675.29", None, "0.10"]))

    assert table.schema.field("Revenue").type == pa.decimal128(18, 2)
    assert table.column("Revenue").to_pylist() == [Decimal("93680675.29"), None, Decimal("0.10")]


def test_the_field_keeps_its_postgres_metadata() -> None:
    table = decimal_table(_table(_field("Revenue", 1179654), ["1.00"]))

    assert table.schema.field("Revenue").metadata[b"POSTGRESQL:typmod"] == b"1179654"


def test_past_38_digits_it_is_a_decimal256() -> None:
    value = "1234567890123456789012345678901234567890.0123456789"
    table = decimal_table(_table(_field("Wide", _typmod(50, 10)), [value]))

    assert table.schema.field("Wide").type == pa.decimal256(50, 10)
    assert table.column("Wide").to_pylist() == [Decimal(value)]


@pytest.mark.parametrize(
    ("label", "typmod"),
    [
        ("no width (-1)", -1),
        ("wider than any Arrow decimal", _typmod(100, 2)),
        ("a negative scale", _typmod(2, -3)),
    ],
)
def test_a_numeric_without_a_usable_width_stays_text(label: str, typmod: int) -> None:
    table = decimal_table(_table(_field("Amount", typmod), ["12"]))

    assert table.schema.field("Amount").type == OPAQUE, label


def test_a_numeric_holding_nan_stays_text() -> None:
    """No Arrow decimal holds NaN, and the value is not rewritten to fit."""
    table = decimal_table(_table(_field("Amount", 1179654), ["1.00", "NaN"]))

    assert table.schema.field("Amount").type == OPAQUE
    assert table.column("Amount").to_pylist() == ["1.00", "NaN"]


def test_a_numeric_without_the_extension_type_is_read_by_its_metadata() -> None:
    """Where pyarrow has no ``arrow.opaque``, the column is plain text."""
    table = decimal_table(_table(_field("Amount", 1179654, pa.string()), ["1.50"]))

    assert table.schema.field("Amount").type == pa.decimal128(18, 2)


def test_text_that_is_not_a_numeric_is_left_alone() -> None:
    field = pa.field("Name", pa.string(), metadata={b"POSTGRESQL:type": b"varchar"})
    table = pa.Table.from_arrays([pa.array(["12"])], schema=pa.schema([field]))

    assert decimal_table(table).schema.field("Name").type == pa.string()


def test_a_stream_reads_each_batch_as_the_decimal() -> None:
    source = _table(_field("Revenue", 1179654), ["1.10", None, "2.20"])
    reader = decimal_batches(pa.RecordBatchReader.from_batches(source.schema, source.to_batches(2)))

    assert reader.schema.field("Revenue").type == pa.decimal128(18, 2)
    assert reader.read_all().column("Revenue").to_pylist() == [
        Decimal("1.10"),
        None,
        Decimal("2.20"),
    ]


def test_a_stream_holding_nan_raises_rather_than_contradict_its_schema() -> None:
    """The schema went out before the batch, so it cannot fall back to text."""
    source = _table(_field("Amount", 1179654), ["1.00", "NaN"])
    reader = decimal_batches(pa.RecordBatchReader.from_batches(source.schema, source.to_batches(1)))

    with pytest.raises(pa.ArrowInvalid, match="Column 'Amount' .* such as NaN"):
        reader.read_all()


class _Source:
    """The driver's reader, as far as closing it goes."""

    def __init__(self, table: pa.Table) -> None:
        self._reader = pa.RecordBatchReader.from_batches(table.schema, table.to_batches(1))
        self.schema = table.schema
        self.closed = False

    def __iter__(self) -> Any:
        return iter(self._reader)

    def close(self) -> None:
        self.closed = True
        self._reader.close()


@pytest.mark.parametrize(
    "how", ["close", "with", "to the end", "close before reading", "with, not reading"]
)
def test_a_closed_stream_closes_the_drivers(how: str) -> None:
    """A reader made by from_batches read on past close() and kept the
    driver's result open until it was collected."""
    source = _Source(_table(_field("Revenue", 1179654), ["1.10", "2.20", "3.30"]))
    reader = decimal_batches(source)
    assert isinstance(reader, pa.RecordBatchReader)

    if how == "close":
        reader.read_next_batch()
        reader.close()
    elif how == "with":
        with reader:
            reader.read_next_batch()
    elif how == "to the end":
        reader.read_all()
    elif how == "close before reading":
        reader.close()
    else:
        with reader:
            pass

    assert source.closed


def test_a_stream_without_a_numeric_is_the_driver_stream() -> None:
    schema = pa.schema([pa.field("Name", pa.string())])
    reader = pa.RecordBatchReader.from_batches(schema, [])

    assert decimal_batches(reader) is reader


def test_the_cursor_hands_over_the_decimal() -> None:
    native = MagicMock()
    native.cursor().fetch_arrow_table.return_value = _table(_field("Revenue", 1179654), ["9.99"])
    cursor = Connection(native).cursor()

    table = cursor.fetch_arrow_table()

    assert table.schema.field("Revenue").type == pa.decimal128(18, 2)
    assert table.column("Revenue").to_pylist() == [Decimal("9.99")]
