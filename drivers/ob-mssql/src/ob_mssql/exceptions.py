# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 exceptions: re-exported from ob-driver-core for convenience.

Allows users to do: ``from ob_mssql.exceptions import ProgrammingError``

The ADBC driver manager and python-tds each raise PEP 249 classes of their own.
Every call that reaches one runs under :func:`public_errors`, which raises each
as the class of the same name here, so ``except ob_mssql.Error`` catches a
failed connect, query, fetch or commit whichever client is in use. The client's
exception is the new one's ``__cause__``; SQL Server's error number is its
``vendor_code`` (ADBC) or ``number`` (python-tds).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import adbc_driver_manager
import OpenSSL.SSL
import pyarrow as pa
import pytds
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

#: Each client's exception class with the one it is raised as.
_PUBLIC: dict[type[BaseException], type[Error]] = {
    getattr(client, public.__name__): public
    for client in (adbc_driver_manager, pytds)
    for public in (
        Error,
        InterfaceError,
        DatabaseError,
        DataError,
        OperationalError,
        IntegrityError,
        InternalError,
        ProgrammingError,
        NotSupportedError,
    )
}

#: What reaches the caller past the clients' own classes: the network's and
#: TLS's errors from python-tds, and pyarrow's for a query that fails while the
#: ADBC driver streams its rows (an ``OSError`` with SQL Server's message).
_OTHER = (OSError, OpenSSL.SSL.Error, pa.ArrowException)


def _message(exc: BaseException) -> str:
    """What *exc* says. python-tds's text is the first of its two arguments, and
    its timeout says nothing itself: what went wrong is its cause."""
    if not str(exc) and exc.__cause__ is not None:
        return _message(exc.__cause__)
    text = exc.args[0] if isinstance(exc, pytds.Error) and exc.args else exc
    return str(text) or type(exc).__name__


@contextmanager
def public_errors(*, connecting: bool = False) -> Iterator[None]:
    """Raise a client's exception as the class of the same name here.

    Usable as a decorator too. While *connecting*, every one is an
    :class:`OperationalError`: the clients disagree on what a refused login is.
    """
    try:
        yield
    except (adbc_driver_manager.Error, pytds.Error) as exc:
        public = next(_PUBLIC[cls] for cls in type(exc).__mro__ if cls in _PUBLIC)
        raise (OperationalError if connecting else public)(_message(exc)) from exc
    except _OTHER as exc:
        raise OperationalError(_message(exc)) from exc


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
