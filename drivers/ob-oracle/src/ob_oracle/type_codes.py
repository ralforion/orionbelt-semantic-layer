# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 type objects, re-exported from ob-driver-core, and the one an Arrow
column type stands for.

The cursor reads every result as Arrow (:mod:`ob_oracle.cursor`), so a
column's ``type_code`` comes from its Arrow type rather than from Oracle's.
"""

from __future__ import annotations

import pyarrow as pa
from ob_driver_core.type_codes import BINARY, DATETIME, NUMBER, ROWID, STRING

__all__ = ["BINARY", "DATETIME", "NUMBER", "ROWID", "STRING", "type_object_for"]


def type_object_for(arrow_type: pa.DataType) -> object:
    """The PEP 249 type object for a column of *arrow_type*.

    A boolean is ``STRING``, as the other OBSL drivers report it: PEP 249 has
    no boolean type object.
    """
    if (
        pa.types.is_integer(arrow_type)
        or pa.types.is_floating(arrow_type)
        or pa.types.is_decimal(arrow_type)
    ):
        return NUMBER
    if pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type):
        return DATETIME
    if pa.types.is_binary(arrow_type) or pa.types.is_large_binary(arrow_type):
        return BINARY
    return STRING
