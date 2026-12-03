# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 exceptions — re-exported from ob-driver-core for convenience.

Allows users to do: ``from ob_databricks.exceptions import ProgrammingError``
"""

from __future__ import annotations

from ob_driver_core.exceptions import (
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    Warning,
)

__all__ = [
    "DataError",
    "DatabaseError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "Warning",
]
