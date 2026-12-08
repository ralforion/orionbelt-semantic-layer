# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 exceptions: re-exported from ob-driver-core for convenience.

Allows users to do: ``from ob_oracle.exceptions import ProgrammingError``

python-oracledb raises its own PEP 249 classes. Every call that reaches it runs
under :func:`public_errors`, which raises each as the class of the same name
here, so ``except ob_oracle.Error`` catches a failed connect, query, fetch or
commit too. The python-oracledb exception is the new one's ``__cause__``, and
its ``args`` are kept: ``args[0].code`` is still the ORA- error number.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import oracledb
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

#: Each python-oracledb exception class with the one it is raised as.
_PUBLIC: dict[type[Exception], type[Error]] = {
    oracledb.Error: Error,
    oracledb.InterfaceError: InterfaceError,
    oracledb.DatabaseError: DatabaseError,
    oracledb.DataError: DataError,
    oracledb.OperationalError: OperationalError,
    oracledb.IntegrityError: IntegrityError,
    oracledb.InternalError: InternalError,
    oracledb.ProgrammingError: ProgrammingError,
    oracledb.NotSupportedError: NotSupportedError,
}


@contextmanager
def public_errors() -> Iterator[None]:
    """Raise a python-oracledb exception as the class of the same name here.

    Usable as a decorator too. The nearest class in the exception's MRO
    decides, so a subclass python-oracledb adds later is raised as its parent's.
    """
    try:
        yield
    except oracledb.Error as exc:
        public = next(_PUBLIC[cls] for cls in type(exc).__mro__ if cls in _PUBLIC)
        raise public(*exc.args) from exc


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
    "public_errors",
]
