# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The name OBSL gives itself on the connections it opens to a data source.

Each database shows it in its own query history: as the User-Agent on
BigQuery, ClickHouse, Databricks and DuckDB (MotherDuck), as
``application_name`` on Postgres, as the ``program_name`` connection
attribute on MySQL, as the session's ``program_name`` on SQL Server
(``sys.dm_exec_sessions``), and as the session's ``PROGRAM`` on Oracle (``V$SESSION``,
``SYS_CONTEXT('USERENV', 'CLIENT_PROGRAM_NAME')``). Snowflake and Dremio get
none: Snowflake's ``application`` is reserved for its registered partners,
and no Dremio setting has been checked to reach its job history.
"""

from __future__ import annotations

from orionbelt import __version__

CLIENT_NAME = f"orionbelt-semantic-layer/{__version__}"
