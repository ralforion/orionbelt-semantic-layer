# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 Cursor with OBML interception for Oracle, reading results as Arrow.

python-oracledb fetches Arrow from the connection, not from a cursor:
``Connection.fetch_df_batches(sql)`` runs the statement and yields its rows
batch by batch. So a query is run that way once, at :meth:`Cursor.execute`,
which reads the first batch for the result's columns (an empty result has one
too); every fetch then reads on from the same batches, whether as rows, as one
table or as a stream. A statement that returns no rows (DDL, DML) goes through
an ordinary python-oracledb cursor instead, which ``fetch_df_batches`` would
run and then refuse (DPY-1003).

A query's batches are held by its own :class:`_Result`, which every fetch and
every reader of it reads on from. Running another statement on the cursor, or
closing it, closes that result: a reader taken from it then raises
:class:`~ob_oracle.exceptions.ProgrammingError` rather than read the next
query's rows.
"""

from __future__ import annotations

import re
from collections.abc import Generator, Iterator
from typing import Any

import pyarrow as pa

from ob_oracle.arrow_types import normalize
from ob_oracle.compiler import compile_obml, is_obml, parse_obml
from ob_oracle.exceptions import NotSupportedError, ProgrammingError, public_errors
from ob_oracle.type_codes import type_object_for

#: A statement that returns rows: ``SELECT`` or ``WITH``, after any run of
#: whitespace, comments and opening parentheses, in any order. The run is
#: possessive (``*+``): text that is no query fails without backtracking.
_QUERY = re.compile(r"(?:\s|--[^\n]*|/\*.*?\*/|\()*+(?:SELECT|WITH)\b", re.I | re.S)

#: Rows a batch carries.
DEFAULT_BATCH_SIZE = 10_000


def returns_rows(sql: str) -> bool:
    """Whether *sql* is a query, read as Arrow, rather than a statement."""
    return _QUERY.match(sql) is not None


class _Result:
    """One query's rows: the batches ``fetch_df_batches`` yields, read in turn.

    Reads its first batch at once, for the columns (an empty result has one
    too). Every fetch and every reader of the query reads on from here.
    """

    def __init__(self, frames: Generator[Any, None, None]) -> None:
        self._frames = frames
        self._open = True
        #: Whether a fetch raised: there is no telling the rows after that.
        self._failed = False
        try:
            first = normalize(pa.table(next(frames)))
        except BaseException:
            self.close()
            raise
        self.schema: pa.Schema = first.schema
        self._current: pa.Table | None = first
        self._offset = 0
        self._batches: Iterator[pa.Table] = (normalize(pa.table(frame)) for frame in frames)

    def _check_open(self) -> None:
        if not self._open:
            raise ProgrammingError(
                "This result was discarded: its cursor ran another statement or was closed."
            )
        if self._failed:
            raise ProgrammingError("Reading this result failed: run the query again.")

    def _next_batch(self) -> pa.Table | None:
        try:
            return next(self._batches, None)
        except BaseException:
            self._failed = True
            raise

    @public_errors()
    def take_batch(self) -> pa.Table | None:
        """The rest of the batch being read, or the next one; ``None`` at the end."""
        self._check_open()
        while self._current is not None:
            rest = self._current.slice(self._offset)
            self._current = self._next_batch()
            self._offset = 0
            if rest.num_rows:
                return rest
        return None

    @public_errors()
    def take(self, limit: int | None) -> pa.Table:
        """Up to *limit* of the remaining rows, all of them for ``None``."""
        self._check_open()
        parts: list[pa.Table] = []
        wanted = limit
        while self._current is not None and (wanted is None or wanted > 0):
            available = self._current.num_rows - self._offset
            if available <= 0:
                self._current = self._next_batch()
                self._offset = 0
                continue
            count = available if wanted is None else min(wanted, available)
            parts.append(self._current.slice(self._offset, count))
            self._offset += count
            if wanted is not None:
                wanted -= count
        return pa.concat_tables(parts) if parts else self.schema.empty_table()

    @public_errors()
    def close(self) -> None:
        """Stop reading the batches; any later read is an error."""
        if self._open:
            self._open = False
            self._current = None
            self._batches = iter(())
            self._frames.close()


class Cursor:
    """DB-API 2.0 cursor that intercepts OBML YAML queries.

    An OBML query is compiled to Oracle SQL via the OrionBelt REST API before
    it runs. Plain SQL is passed through unchanged.
    """

    arraysize: int = 1

    def __init__(
        self,
        connection: Any,
        *,
        ob_api_url: str = "http://localhost:8000",
        ob_timeout: int = 30,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self._connection = connection
        self._ob_api_url = ob_api_url
        self._ob_timeout = ob_timeout
        self._batch_size = batch_size
        self._closed = False
        self._rowcount = -1
        self._result: _Result | None = None

    # -- PEP 249 attributes ------------------------------------------------

    @property
    def description(
        self,
    ) -> tuple[tuple[str, object, None, None, None, None, None], ...] | None:
        """One 7-item tuple per column of the last query, ``None`` after a statement."""
        if self._result is None:
            return None
        return tuple(
            (field.name, type_object_for(field.type), None, None, None, None, None)
            for field in self._result.schema
        )

    @property
    def rowcount(self) -> int:
        """Rows a statement changed; -1 for a query, whose count is not known ahead."""
        return self._rowcount

    @property
    def lastrowid(self) -> None:
        """Not exposed: a ROWID is not an integer."""
        return None

    # -- execution ---------------------------------------------------------

    @public_errors()
    def execute(self, operation: str, parameters: Any = None) -> Cursor:
        """Execute a query, OBML YAML or SQL, or a statement."""
        self._check_open()
        sql = self._resolve_sql(operation)
        self._discard_result()
        if not returns_rows(sql):
            native = self._connection.cursor()
            try:
                if parameters is None:
                    native.execute(sql)
                else:
                    native.execute(sql, parameters)
                self._rowcount = native.rowcount
            finally:
                native.close()
            return self
        self._result = _Result(
            self._connection.fetch_df_batches(
                sql, parameters, size=self._batch_size, fetch_decimals=True
            )
        )
        return self

    @public_errors()
    def executemany(self, operation: str, seq_of_parameters: Any) -> None:
        """Execute a statement once per parameter set; not for OBML."""
        self._check_open()
        if is_obml(operation):
            raise NotSupportedError("executemany() is not supported for OBML queries.")
        self._discard_result()
        native = self._connection.cursor()
        try:
            native.executemany(operation, seq_of_parameters)
            self._rowcount = native.rowcount
        finally:
            native.close()

    def _resolve_sql(self, operation: str) -> str:
        """Compile OBML to SQL or return plain SQL unchanged."""
        if not is_obml(operation):
            return operation
        return compile_obml(
            parse_obml(operation),
            dialect="oracle",
            ob_api_url=self._ob_api_url,
            ob_timeout=self._ob_timeout,
        )

    # -- fetching ------------------------------------------------------------

    def fetchone(self) -> tuple[Any, ...] | None:
        """The next row, or ``None``."""
        rows = _python_rows(self._current_result().take(1))
        return rows[0] if rows else None

    def fetchmany(self, size: int | None = None) -> list[tuple[Any, ...]]:
        """The next *size* rows (:attr:`arraysize` by default)."""
        size = size if size is not None else self.arraysize
        return _python_rows(self._current_result().take(size))

    def fetchall(self) -> list[tuple[Any, ...]]:
        """All remaining rows."""
        return _python_rows(self._current_result().take(None))

    def fetch_arrow_table(self) -> pa.Table:
        """All remaining rows as one ``pyarrow.Table``."""
        return self._current_result().take(None)

    def fetch_record_batch(self) -> pa.RecordBatchReader:
        """The remaining rows as a ``pyarrow.RecordBatchReader``, batch by batch,
        so a large result need not be held in memory at once.

        The reader reads this query's result only: once the cursor runs another
        statement or closes, reading on raises :class:`ProgrammingError`.
        """
        result = self._current_result()

        def batches() -> Iterator[pa.RecordBatch]:
            while (table := result.take_batch()) is not None:
                yield from table.to_batches()

        return pa.RecordBatchReader.from_batches(result.schema, batches())

    def _current_result(self) -> _Result:
        self._check_open()
        if self._result is None:
            raise ProgrammingError("No result set: execute a query first.")
        return self._result

    def _discard_result(self) -> None:
        """Close the last result, so that no fetch or reader reads it on."""
        if self._result is not None:
            self._result.close()
            self._result = None
        self._rowcount = -1

    # -- lifecycle -----------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise ProgrammingError("Cursor is closed.")

    def close(self) -> None:
        """Close the cursor."""
        if not self._closed:
            self._discard_result()
            self._closed = True

    def setinputsizes(self, _sizes: Any) -> None:
        """No-op, required by PEP 249."""

    def setoutputsize(self, size: int, column: int | None = None) -> None:
        """No-op, required by PEP 249."""

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __iter__(self) -> Cursor:
        return self

    def __next__(self) -> tuple[Any, ...]:
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row


def _python_rows(table: pa.Table) -> list[tuple[Any, ...]]:
    """*table*'s rows as tuples of Python values."""
    return list(zip(*(column.to_pylist() for column in table.columns), strict=True))
