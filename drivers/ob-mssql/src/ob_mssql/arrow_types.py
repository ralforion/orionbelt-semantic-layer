# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""One Arrow schema for a SQL Server result, whichever client read it.

The driver reads SQL Server through the ADBC driver when it is installed and
through python-tds otherwise (see :mod:`ob_mssql`). Both are brought to the
same schema here, from the types the server declares and never from the values,
so an empty or all-NULL result has the types of a full one:

==============================  ========================  ====================
SQL Server                      ADBC returns              Both report
==============================  ========================  ====================
``BIT``                         bool                      bool
``TINYINT``                     uint8                     uint8
``SMALLINT``, ``INT``,          int16, int32, int64       int16, int32, int64
``BIGINT``
``DECIMAL(p, s)``               decimal128(p, s)          decimal128(p, s)
``MONEY``, ``SMALLMONEY``       decimal128(19|10, 4)      decimal128(19|10, 4)
``REAL``, ``FLOAT``             float, double             float, double
``DATE``                        date32                    date32
``DATETIME2``, ``DATETIME``,    timestamp[us, tz=UTC]     timestamp[us]
``SMALLDATETIME``
``DATETIMEOFFSET``              timestamp[us, tz=UTC]     timestamp[us, tz=UTC]
``TIME(n)``                     time32 or time64[ns]      time64[us]
``CHAR``, ``NVARCHAR``,         string                    string
``TEXT``, ``XML``
``UNIQUEIDENTIFIER``            uuid extension            string, lower case
``BINARY``, ``ROWVERSION``      binary                    binary
==============================  ========================  ====================

SQL Server keeps seven decimal places of a second; both clients read six, and
drop the last. ``SQL_VARIANT`` and the CLR types (``GEOGRAPHY``,
``HIERARCHYID``) have no Arrow type both clients agree on: a query that returns
one is refused, and can cast the column.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from ob_mssql.exceptions import NotSupportedError

_TIMESTAMP = pa.timestamp("us")
_TIMESTAMP_TZ = pa.timestamp("us", tz="UTC")
_TIME = pa.time64("us")

#: TDS type numbers whose Arrow type is fixed, from the protocol's data type
#: definitions (MS-TDS 2.2.5.4).
_FIXED: dict[int, pa.DataType] = {
    50: pa.bool_(),  # BIT
    48: pa.uint8(),  # TINYINT
    52: pa.int16(),  # SMALLINT
    56: pa.int32(),  # INT
    127: pa.int64(),  # BIGINT
    59: pa.float32(),  # REAL
    62: pa.float64(),  # FLOAT
    60: pa.decimal128(19, 4),  # MONEY
    122: pa.decimal128(10, 4),  # SMALLMONEY
    40: pa.date32(),  # DATE
    41: _TIME,  # TIME
    42: _TIMESTAMP,  # DATETIME2
    43: _TIMESTAMP_TZ,  # DATETIMEOFFSET
    58: _TIMESTAMP,  # SMALLDATETIME
    61: _TIMESTAMP,  # DATETIME
    **dict.fromkeys((35, 39, 47, 99, 167, 175, 231, 239, 241), pa.string()),
    **dict.fromkeys((34, 37, 45, 165, 173), pa.binary()),
    36: pa.string(),  # UNIQUEIDENTIFIER
}
_DECIMALS = frozenset({55, 63, 106, 108})
_UNREADABLE = {0: "a CLR type", 98: "SQL_VARIANT"}

#: The field metadata the ADBC driver names the SQL Server type in.
_SQL_TYPE = b"MSSQL:type"


def _refused(column: str, sql_type: str) -> NotSupportedError:
    return NotSupportedError(
        f"Column {column!r} is of a type this driver cannot read ({sql_type}). "
        "Cast it in the query, to NVARCHAR(MAX) for instance."
    )


def tds_schema(description: Sequence[Sequence[Any]]) -> pa.Schema:
    """The Arrow schema of a python-tds cursor's *description*."""
    fields = []
    for name, code, _, _, precision, scale, _ in description:
        if code in _DECIMALS:
            arrow_type = pa.decimal128(precision, scale)
        elif code in _FIXED:
            arrow_type = _FIXED[code]
        else:
            raise _refused(name, _UNREADABLE.get(code, f"number {code}"))
        fields.append(pa.field(name, arrow_type))
    return pa.schema(fields)


def tds_table(rows: Sequence[tuple[Any, ...]], schema: pa.Schema) -> pa.Table:
    """A table of python-tds *rows* under *schema*."""
    columns = list(zip(*rows, strict=True)) if rows else [()] * len(schema)
    arrays = []
    for values, field in zip(columns, schema, strict=True):
        if pa.types.is_string(field.type):
            values = tuple(str(v) if isinstance(v, uuid.UUID) else v for v in values)
        arrays.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)


def _keep(column: pa.ChunkedArray) -> pa.ChunkedArray:
    return column


def _wall_clock(column: pa.ChunkedArray) -> pa.ChunkedArray:
    """A ``DATETIME2`` the ADBC driver labels UTC, as the clock time it is."""
    return pc.local_timestamp(column).cast(_TIMESTAMP)


def _microseconds(column: pa.ChunkedArray) -> pa.ChunkedArray:
    return column.cast(_TIME, safe=False)


def _uuid_text(column: pa.ChunkedArray) -> pa.ChunkedArray:
    """The ids as text: before PyArrow 18 they come as their 16 bytes."""
    values = [
        None if v is None else str(uuid.UUID(bytes=v) if isinstance(v, bytes) else v)
        for v in column.to_pylist()
    ]
    return pa.chunked_array([pa.array(values, type=pa.string())])


def _adbc_column(field: pa.Field) -> tuple[pa.DataType, Callable[..., pa.ChunkedArray]]:
    """The type *field* is reported as, and how a column of it is converted."""
    arrow_type = field.type
    sql_type = (field.metadata or {}).get(_SQL_TYPE, b"").decode()
    if pa.types.is_timestamp(arrow_type):
        if sql_type.startswith("DATETIMEOFFSET"):
            return _TIMESTAMP_TZ, lambda column: column.cast(_TIMESTAMP_TZ)
        return _TIMESTAMP, _wall_clock
    if pa.types.is_time(arrow_type):
        return _TIME, _microseconds
    if sql_type == "UNIQUEIDENTIFIER":
        return pa.string(), _uuid_text
    if isinstance(arrow_type, pa.BaseExtensionType):
        raise _refused(field.name, sql_type)
    # An extension type pyarrow does not know keeps its name in the metadata.
    if b"ARROW:extension:name" in (field.metadata or {}) or pa.types.is_nested(arrow_type):
        raise _refused(field.name, sql_type)
    return arrow_type, _keep


class AdbcNormalizer:
    """The ADBC driver's batches in the schema python-tds's rows build."""

    def __init__(self, native: pa.Schema) -> None:
        columns = [_adbc_column(field) for field in native]
        self._convert = [convert for _, convert in columns]
        self.schema: pa.Schema = pa.schema(
            [pa.field(f.name, t) for f, (t, _) in zip(native, columns, strict=True)]
        )

    def __call__(self, batch: pa.RecordBatch) -> pa.Table:
        table = pa.Table.from_batches([batch])
        columns = [
            convert(column) for convert, column in zip(self._convert, table.columns, strict=True)
        ]
        return pa.Table.from_arrays(columns, schema=self.schema)
