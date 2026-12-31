# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 Cursor with OBML interception for SQL Server, reading results as Arrow.

A query's rows are read page by page, as the client delivers them, by its own
:class:`Result`: every fetch and every reader of the query reads on from there.
Running another statement on the cursor, or closing it, closes that result, and
a reader taken from it then raises :class:`~ob_mssql.exceptions.ProgrammingError`
rather than read the next query's rows.

A SQL Server connection carries one result at a time. Another cursor of the same
connection may still run a statement: :meth:`Result.buffer` first reads the rest
of the open one into memory. The ADBC driver would otherwise wait forever for
the rows to be read.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, NoReturn

import pyarrow as pa

from ob_mssql.batches import only_reads
from ob_mssql.compiler import compile_obml, is_obml, parse_obml
from ob_mssql.exceptions import Error, NotSupportedError, ProgrammingError, public_errors
from ob_mssql.type_codes import type_object_for

if TYPE_CHECKING:
    from ob_mssql.connection import Connection


class Result:
    """One query's rows, read from *pages* in turn; *release* ends the query.

    *unreported* is the connection's list of errors met while reading ahead that
    nobody has seen yet. An error of a batch that only reads is not among them:
    it left nothing half done.
    """

    def __init__(
        self,
        schema: pa.Schema,
        pages: Iterator[pa.Table],
        release: Callable[[], None],
        *,
        sql: str,
        unreported: list[Error],
    ) -> None:
        self.schema = schema
        self._pages = pages
        self._release: Callable[[], None] | None = release
        self._current: pa.Table | None = None
        self._offset = 0
        self._open = True
        #: Whether a fetch raised: there is no telling the rows after that.
        self._failed = False
        self._sql = sql
        self._unreported = unreported
        #: The error met while reading ahead, until it is raised: one at most.
        self._failure: list[Error] = []

    @property
    def reading(self) -> bool:
        """Whether the connection is still busy with this query."""
        return self._release is not None

    @public_errors()
    def _end_query(self) -> None:
        release, self._release = self._release, None
        if release is not None:
            release()

    def _next_page(self) -> pa.Table | None:
        try:
            with public_errors():
                page = next(self._pages, None)
        except BaseException:
            self._pages = iter(())
            self._end_query()
            raise
        if page is None:
            self._end_query()
        return page

    def take(self, limit: int | None) -> pa.Table:
        """Up to *limit* of the remaining rows, all of them for ``None``."""
        parts: list[pa.Table] = []
        wanted = limit
        while wanted is None or wanted > 0:
            part = self.take_page(wanted)
            if part is None:
                break
            parts.append(part)
            if wanted is not None:
                wanted -= part.num_rows
        return pa.concat_tables(parts) if parts else self.schema.empty_table()

    def take_page(self, limit: int | None = None) -> pa.Table | None:
        """The rest of the page being read, or the next one, at most *limit*
        rows of it; ``None`` at the end."""
        if not self._open:
            raise ProgrammingError(
                "This result was discarded: its cursor ran another statement, or the cursor "
                "or its connection was closed."
            )
        if self._failed:
            raise ProgrammingError("Reading this result failed: run the query again.")
        while self._current is None or self._offset >= self._current.num_rows:
            self._current = None
            try:
                self._current = self._next_page()
            except BaseException:
                self._failed = True
                raise
            self._offset = 0
            if self._current is None:
                return None
        part = self._current.slice(self._offset, limit)
        self._offset += part.num_rows
        return part

    def _read_ahead(self, keep: bool) -> list[pa.Table]:
        """Read the query to its end, which frees the connection, for its pages
        if they are to be kept. An error on the way is held in ``_failure``."""
        pages: list[pa.Table] = []
        try:
            while (page := self._next_page()) is not None:
                if keep:
                    pages.append(page)
        except Error as exc:
            # Their tracebacks lead back here, and to the rows, for as long as
            # the error is held. It gets a new one when it is raised.
            for error in (exc, exc.__cause__):
                if error is not None:
                    error.__traceback__ = None
            self._failure.append(exc)
            if not only_reads(self._sql):
                self._unreported.append(exc)
        return pages

    def buffer(self) -> None:
        """Read the rest of the query into memory, freeing the connection.

        An error on the way is raised to whoever reads that far.
        """
        if not self.reading:
            return
        pages = self._read_ahead(keep=True)
        self._pages = _replay(pages, self._failure, self._unreported)

    def run_out(self) -> None:
        """Run a batch that may write to its end, dropping the rows on the way."""
        if self.reading and not only_reads(self._sql):
            self._read_ahead(keep=False)

    def finish(self) -> None:
        """Let go of the result; any later read is an error.

        A query is stopped where it is. A batch that may write is run to its
        end, so that no part of it is left out unnoticed, and an error nobody
        has seen is raised.
        """
        self.run_out()
        self.close()
        if self._failure and self._failure[0] in self._unreported:
            _report(self._failure, self._unreported)

    def close(self) -> None:
        """Stop the query where it is; any later read is an error."""
        self._open = False
        self._current = None
        self._pages = iter(())
        self._end_query()


def _report(failure: list[Error], unreported: list[Error]) -> NoReturn:
    """Raise the *failure* held, which is then neither held nor unreported.

    Its new traceback leads here and to the rows, so nothing here may keep it.
    """
    error = failure.pop()
    if error in unreported:
        unreported.remove(error)
    try:
        raise error
    finally:
        del error


def _replay(
    pages: list[pa.Table], failure: list[Error], unreported: list[Error]
) -> Iterator[pa.Table]:
    """The *pages* read ahead, then the *failure* met after them.

    Not a method: a result holding a generator that holds the result would keep
    its rows in memory until Python looks for cycles.
    """
    pages.reverse()
    while pages:
        yield pages.pop()
    if failure:
        _report(failure, unreported)


class Cursor:
    """DB-API 2.0 cursor that intercepts OBML YAML queries.

    An OBML query is compiled to SQL Server's SQL via the OrionBelt REST API
    before it runs. Plain SQL is passed through unchanged.
    """

    arraysize: int = 1

    def __init__(
        self,
        connection: Connection,
        *,
        ob_api_url: str = "http://localhost:8000",
        ob_timeout: int = 30,
    ) -> None:
        self._connection = connection
        self._ob_api_url = ob_api_url
        self._ob_timeout = ob_timeout
        self._closed = False
        self._rowcount = -1
        self._result: Result | None = None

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
        """Rows a statement changed; -1 for a query, and always -1 over ADBC,
        which does not report it."""
        return self._rowcount

    @property
    def lastrowid(self) -> None:
        """Not reported: read ``SCOPE_IDENTITY()`` in the statement's own batch."""
        return None

    # -- execution ---------------------------------------------------------

    def execute(self, operation: str, parameters: Any = None) -> Cursor:
        """Execute a query, OBML YAML or SQL, or a statement.

        Of a batch that returns several results, the first is read. An error in
        a statement after it is raised at the end of that result's rows, or by
        ``commit()``, by this cursor's next ``execute()``, which then does not
        run its own statement, or by its ``close()``.
        """
        self._check_open()
        sql = self._resolve_sql(operation)
        self._discard_result()
        self._result, self._rowcount = self._connection._run(sql, parameters)
        return self

    def executemany(self, operation: str, seq_of_parameters: Any) -> None:
        """Execute a statement once per parameter set; not for OBML."""
        self._check_open()
        if is_obml(operation):
            raise NotSupportedError("executemany() is not supported for OBML queries.")
        for parameters in seq_of_parameters:
            self.execute(operation, parameters)

    def _resolve_sql(self, operation: str) -> str:
        """Compile OBML to SQL or return plain SQL unchanged."""
        if not is_obml(operation):
            return operation
        return compile_obml(
            parse_obml(operation),
            dialect="mssql",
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
        """The remaining rows as a ``pyarrow.RecordBatchReader``, page by page,
        so a large result need not be held in memory at once.

        The reader reads this query's result only: once the cursor runs another
        statement or closes, reading on raises :class:`ProgrammingError`.
        """
        result = self._current_result()

        def batches() -> Iterator[pa.RecordBatch]:
            while (page := result.take_page()) is not None:
                yield from page.to_batches()

        return pa.RecordBatchReader.from_batches(result.schema, batches())

    def _current_result(self) -> Result:
        self._check_open()
        if self._result is None:
            raise ProgrammingError("No result set: execute a query first.")
        return self._result

    def _discard_result(self) -> None:
        """Let go of the last result, so that no fetch or reader reads it on."""
        result, self._result = self._result, None
        self._rowcount = -1
        if result is not None:
            result.finish()

    # -- lifecycle -----------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise ProgrammingError("Cursor is closed.")

    def close(self) -> None:
        """Close the cursor.

        Raises an error of its last batch that no fetch has reached.
        """
        if not self._closed:
            self._closed = True
            self._discard_result()

    def setinputsizes(self, _sizes: Any) -> None:
        """No-op, required by PEP 249."""

    def setoutputsize(self, size: int, column: int | None = None) -> None:
        """No-op, required by PEP 249."""

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, exc_type: object, *_: object) -> None:
        try:
            self.close()
        except Error as error:
            if exc_type is None:
                raise
            # The block's own error is the one to see; commit() has this one.
            self._connection._unreported.append(error)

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
