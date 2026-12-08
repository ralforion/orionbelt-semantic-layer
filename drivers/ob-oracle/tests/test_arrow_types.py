# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Arrow types an Oracle result reaches OBSL with: decided by the type
python-oracledb reads, never by the values."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pyarrow as pa
import pytest

from ob_oracle.arrow_types import arrow_type_for, normalize
from ob_oracle.exceptions import DataError
from ob_oracle.type_codes import BINARY, DATETIME, NUMBER, STRING, type_object_for


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # NUMBER(10), the dialect's integer, and NUMBER(19), its BIGINT
        (pa.decimal128(10, 0), pa.int64()),
        (pa.decimal128(19, 0), pa.int64()),
        (pa.decimal128(1, 0), pa.int64()),
        # wider whole numbers and fractions stay exact decimals
        (pa.decimal128(20, 0), pa.decimal128(20, 0)),
        (pa.decimal128(18, 2), pa.decimal128(18, 2)),
        (pa.decimal128(38, 0), pa.decimal128(38, 0)),
        # VARCHAR2 and CLOB
        (pa.large_string(), pa.string()),
        # DATE and TIMESTAMP(n), whatever unit their precision gave
        (pa.timestamp("s"), pa.timestamp("us")),
        (pa.timestamp("ms"), pa.timestamp("us")),
        (pa.timestamp("us"), pa.timestamp("us")),
        (pa.timestamp("ns"), pa.timestamp("us")),
        (pa.timestamp("ns", "UTC"), pa.timestamp("us", "UTC")),
        # passed through
        (pa.float64(), pa.float64()),
        (pa.bool_(), pa.bool_()),
        (pa.large_binary(), pa.large_binary()),
    ],
)
def test_arrow_type_for(given: pa.DataType, expected: pa.DataType) -> None:
    assert arrow_type_for(given) == expected


def test_normalize_keeps_every_value() -> None:
    table = pa.table(
        {
            "I": pa.array([Decimal(9223372036854775807), None], pa.decimal128(19, 0)),
            "D": pa.array([Decimal("1.25"), None], pa.decimal128(18, 2)),
            "S": pa.array(["a", None], pa.large_string()),
            # a DATE, and a TIMESTAMP(9) as python-oracledb reads it: whole microseconds
            "T": pa.array([1_767_261_600, None], pa.timestamp("s")),
            "N": pa.array([1_767_261_600_123_456_000, None], pa.timestamp("ns")),
        }
    )
    normalized = normalize(table)
    assert normalized.schema == pa.schema(
        [
            ("I", pa.int64()),
            ("D", pa.decimal128(18, 2)),
            ("S", pa.string()),
            ("T", pa.timestamp("us")),
            ("N", pa.timestamp("us")),
        ]
    )
    assert normalized.to_pylist() == [
        {
            "I": 9223372036854775807,
            "D": Decimal("1.25"),
            "S": "a",
            "T": datetime(2026, 1, 1, 10),
            "N": datetime(2026, 1, 1, 10, 0, 0, 123456),
        },
        {"I": None, "D": None, "S": None, "T": None, "N": None},
    ]


def test_normalize_returns_a_table_it_need_not_change() -> None:
    table = pa.table({"F": pa.array([1.5])})
    assert normalize(table) is table


def test_a_whole_number_past_int64_is_refused() -> None:
    table = pa.table({"B": pa.array([Decimal("-9223372036854775809")], pa.decimal128(19, 0))})
    with pytest.raises(DataError, match="Column 'B' cannot be read as int64"):
        normalize(table)


@pytest.mark.parametrize(
    ("arrow_type", "type_object"),
    [
        (pa.int64(), NUMBER),
        (pa.float64(), NUMBER),
        (pa.decimal128(18, 2), NUMBER),
        (pa.timestamp("s"), DATETIME),
        (pa.date32(), DATETIME),
        (pa.large_binary(), BINARY),
        (pa.binary(), BINARY),
        (pa.string(), STRING),
        (pa.bool_(), STRING),
    ],
)
def test_type_object_for(arrow_type: pa.DataType, type_object: object) -> None:
    assert type_object_for(arrow_type) == type_object
