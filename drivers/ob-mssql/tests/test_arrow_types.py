# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Both clients' results in one Arrow schema.

The ADBC fields and the python-tds descriptions are what SQL Server 2022
returned for a column of each type.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from uuid import UUID

import pyarrow as pa
import pytest

from ob_mssql.arrow_types import AdbcNormalizer, tds_schema, tds_table
from ob_mssql.exceptions import NotSupportedError

_UTC = pa.timestamp("us", tz="UTC")
_WALL = datetime.datetime(2026, 12, 30, 1, 2, 3, 123456)
_ID = UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")

#: SQL type: the ADBC type and value; python-tds's code, precision, scale and
#: value; the type and value both report.
CASES = {
    "BIT": (pa.bool_(), True, (50, None, None), True, pa.bool_(), True),
    "TINYINT": (pa.uint8(), 200, (48, None, None), 200, pa.uint8(), 200),
    "INT": (pa.int32(), 1, (56, None, None), 1, pa.int32(), 1),
    "BIGINT": (pa.int64(), 2**53 + 1, (127, None, None), 2**53 + 1, pa.int64(), 2**53 + 1),
    "DECIMAL(18,2)": (
        pa.decimal128(18, 2),
        Decimal("1.50"),
        (106, 18, 2),
        Decimal("1.5"),
        pa.decimal128(18, 2),
        Decimal("1.50"),
    ),
    "MONEY": (
        pa.decimal128(19, 4),
        Decimal("1.2500"),
        (60, None, None),
        Decimal("1.25"),
        pa.decimal128(19, 4),
        Decimal("1.2500"),
    ),
    "FLOAT": (pa.float64(), 0.1, (62, None, None), 0.1, pa.float64(), 0.1),
    "DATE": (
        pa.date32(),
        _WALL.date(),
        (40, None, None),
        _WALL.date(),
        pa.date32(),
        _WALL.date(),
    ),
    "DATETIME2": (_UTC, _WALL, (42, 7, None), _WALL, pa.timestamp("us"), _WALL),
    "DATETIME": (_UTC, _WALL, (61, None, None), _WALL, pa.timestamp("us"), _WALL),
    "DATETIMEOFFSET": (
        _UTC,
        _WALL,
        (43, 7, None),
        _WALL.replace(tzinfo=datetime.UTC).astimezone(
            datetime.timezone(datetime.timedelta(hours=2))
        ),
        _UTC,
        _WALL.replace(tzinfo=datetime.UTC),
    ),
    "TIME(0)": (
        pa.time32("s"),
        datetime.time(1, 2, 3),
        (41, 0, None),
        datetime.time(1, 2, 3),
        pa.time64("us"),
        datetime.time(1, 2, 3),
    ),
    "NVARCHAR(4)": (pa.string(), "日", (231, None, None), "日", pa.string(), "日"),
    # As PyArrow 16 and 17 show it, which have no UUID type.
    "UNIQUEIDENTIFIER": (
        pa.binary(16),
        _ID.bytes,
        (36, None, None),
        _ID,
        pa.string(),
        str(_ID),
    ),
    "VARBINARY(9)": (pa.binary(), b"\x01", (165, None, None), b"\x01", pa.binary(), b"\x01"),
}


def _adbc_batch(sql_type: str, arrow_type: pa.DataType, values: list[object]) -> pa.RecordBatch:
    field = pa.field("v", arrow_type, metadata={"MSSQL:type": sql_type})
    return pa.RecordBatch.from_arrays([pa.array(values, arrow_type)], schema=pa.schema([field]))


@pytest.mark.parametrize("sql_type", CASES)
def test_both_clients_report_the_same_column(sql_type):
    adbc_type, adbc_value, (code, precision, scale), tds_value, expected, value = CASES[sql_type]
    schema = pa.schema([pa.field("v", expected)])
    batch = _adbc_batch(sql_type, adbc_type, [adbc_value, None])
    normalize = AdbcNormalizer(batch.schema)
    description = [("v", code, None, None, precision, scale, True)]

    assert normalize.schema == schema
    assert tds_schema(description) == schema
    tables = normalize(batch), tds_table([(tds_value,), (None,)], schema)
    for table in tables:
        assert table.schema == schema
        assert table.to_pylist() == [{"v": value}, {"v": None}]
    assert tds_table([], schema).schema == schema


@pytest.mark.skipif(not hasattr(pa, "uuid"), reason="PyArrow has a UUID type from 18")
def test_a_uuid_of_pyarrows_own_type():
    field = pa.field("v", pa.uuid(), metadata={"MSSQL:type": "UNIQUEIDENTIFIER"})
    storage = pa.array([_ID.bytes, None], pa.binary(16))
    array = pa.ExtensionArray.from_storage(pa.uuid(), storage)
    batch = pa.RecordBatch.from_arrays([array], schema=pa.schema([field]))
    assert AdbcNormalizer(batch.schema)(batch)["v"].to_pylist() == [str(_ID), None]


def test_a_time_keeps_six_places():
    batch = _adbc_batch("TIME(7)", pa.time64("ns"), [3_723_123_456_700])
    table = AdbcNormalizer(batch.schema)(batch)
    assert table["v"].to_pylist() == [datetime.time(1, 2, 3, 123456)]


@pytest.mark.parametrize(
    "arrow_type,sql_type,metadata",
    [
        (pa.struct([("metadata", pa.binary()), ("value", pa.binary())]), "SQL_VARIANT", {}),
        (pa.binary(), "GEOGRAPHY", {"ARROW:extension:name": "geoarrow.wkb"}),
    ],
)
def test_adbc_refuses_a_type_the_clients_read_differently(arrow_type, sql_type, metadata):
    field = pa.field("v", arrow_type, metadata={"MSSQL:type": sql_type, **metadata})
    with pytest.raises(NotSupportedError, match=f"'v'.*{sql_type}"):
        AdbcNormalizer(pa.schema([field]))


@pytest.mark.parametrize("code,name", [(98, "SQL_VARIANT"), (0, "CLR"), (245, "number 245")])
def test_tds_refuses_a_type_the_clients_read_differently(code, name):
    with pytest.raises(NotSupportedError, match=name):
        tds_schema([("v", code, None, None, None, None, True)])
