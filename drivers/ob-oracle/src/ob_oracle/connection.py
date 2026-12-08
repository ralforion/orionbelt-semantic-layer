# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""PEP 249 Connection wrapping a python-oracledb connection (thin mode)."""

from __future__ import annotations

from typing import Any

from ob_oracle.cursor import DEFAULT_BATCH_SIZE, Cursor
from ob_oracle.exceptions import ProgrammingError, public_errors


class Connection:
    """DB-API 2.0 connection over a python-oracledb ``Connection``.

    Its cursors read every query as Arrow (``fetch_arrow_table()``,
    ``fetch_record_batch()``) and compile OBML through the OrionBelt REST API.
    """

    def __init__(
        self,
        native: Any,
        *,
        ob_api_url: str = "http://localhost:8000",
        ob_timeout: int = 30,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self._native = native
        self._closed = False
        self._ob_api_url = ob_api_url
        self._ob_timeout = ob_timeout
        self._batch_size = batch_size

    def _check_open(self) -> None:
        if self._closed:
            raise ProgrammingError("Connection is closed.")

    @property
    def autocommit(self) -> bool:
        """Whether each statement's transaction ends as it finishes."""
        with public_errors():
            return bool(self._native.autocommit)

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        with public_errors():
            self._native.autocommit = value

    def cursor(self) -> Cursor:
        """Return a new Cursor for this connection."""
        self._check_open()
        return Cursor(
            self._native,
            ob_api_url=self._ob_api_url,
            ob_timeout=self._ob_timeout,
            batch_size=self._batch_size,
        )

    @public_errors()
    def commit(self) -> None:
        """Commit the current transaction."""
        self._check_open()
        self._native.commit()

    @public_errors()
    def rollback(self) -> None:
        """Roll back the current transaction."""
        self._check_open()
        self._native.rollback()

    @public_errors()
    def close(self) -> None:
        """Close the connection."""
        if not self._closed:
            self._native.close()
            self._closed = True

    def __enter__(self) -> Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
