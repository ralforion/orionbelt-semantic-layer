# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 Connection over the ADBC SQL Server driver or python-tds."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

import pyarrow as pa

from ob_mssql.arrow_types import AdbcNormalizer, tds_schema, tds_table
from ob_mssql.cursor import Cursor, Result
from ob_mssql.exceptions import ProgrammingError, public_errors
from ob_mssql.parameters import render

Backend = Literal["adbc", "pytds"]

#: Rows a page of a result carries when python-tds reads it. The ADBC driver
#: sizes its own.
PAGE_ROWS = 65_536


class Connection:
    """DB-API 2.0 connection over the ADBC SQL Server driver or python-tds.

    Both clients return one Arrow schema for a result (see
    :mod:`ob_mssql.arrow_types`); :attr:`backend` says which one this is.
    """

    def __init__(
        self,
        native: Any,
        *,
        backend: Backend,
        ob_api_url: str = "http://localhost:8000",
        ob_timeout: int = 30,
    ) -> None:
        self._native = native
        self.backend: Backend = backend
        self._closed = False
        self._ob_api_url = ob_api_url
        self._ob_timeout = ob_timeout
        #: The last query, which may still have rows to read.
        self._active: Result | None = None

    def _check_open(self) -> None:
        if self._closed:
            raise ProgrammingError("Connection is closed.")

    def cursor(self) -> Cursor:
        """Return a new Cursor for this connection."""
        self._check_open()
        return Cursor(self, ob_api_url=self._ob_api_url, ob_timeout=self._ob_timeout)

    def _free(self) -> None:
        """Read any open result to its end, which every statement must wait for."""
        if self._active is not None:
            self._active.buffer()
            self._active = None

    @public_errors()
    def _run(self, sql: str, parameters: Any = None) -> tuple[Result | None, int]:
        """Run *sql*: its result, if it has one, and the rows it changed."""
        self._check_open()
        statement = render(sql, parameters)
        self._free()
        cursor = self._native.cursor()
        try:
            cursor.execute(statement)
            result = _adbc_result(cursor) if self.backend == "adbc" else _tds_result(cursor)
        except BaseException:
            cursor.close()
            raise
        if result is None:
            rowcount = cursor.rowcount
            cursor.close()
            return None, rowcount
        self._active = result
        return result, -1

    @public_errors()
    def commit(self) -> None:
        """Commit the current transaction."""
        self._check_open()
        self._free()
        self._native.commit()

    @public_errors()
    def rollback(self) -> None:
        """Roll back the current transaction."""
        self._check_open()
        self._free()
        self._native.rollback()

    @public_errors()
    def close(self) -> None:
        """Close the connection. A result not yet read is discarded."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._active is not None:
                self._active.close()
        finally:
            self._native.close()

    def __enter__(self) -> Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _adbc_result(cursor: Any) -> Result | None:
    if not cursor.description:
        return None
    reader = cursor.fetch_record_batch()
    normalize = AdbcNormalizer(reader.schema)

    def release() -> None:
        # The statement cannot close under an open reader.
        reader.close()
        cursor.close()

    return Result(normalize.schema, (normalize(batch) for batch in reader), release)


def _tds_result(cursor: Any) -> Result | None:
    # python-tds stops at each statement of a batch, the ADBC driver at the
    # first that returns rows.
    while cursor.description is None:
        if not cursor.nextset():
            return None
    schema = tds_schema(cursor.description)

    def pages() -> Iterator[pa.Table]:
        while rows := cursor.fetchmany(PAGE_ROWS):
            yield tds_table(rows, schema)

    return Result(schema, pages(), cursor.close)
