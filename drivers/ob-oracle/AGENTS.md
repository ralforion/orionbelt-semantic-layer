# ob-oracle: OrionBelt Semantic Layer Driver for Oracle Database

## Purpose

PEP 249 DB-API 2.0 driver that intercepts OBML YAML queries, compiles them to Oracle SQL via the
OrionBelt REST API (standalone mode), and executes them natively.

Oracle is read through python-oracledb in thin mode: pure Python, no Oracle Instant Client. Every
query is fetched as Arrow (`Connection.fetch_df_batches`, `fetch_decimals=True`), so a
`NUMBER(p, s)` is the exact decimal it is.

Oracle Database 23ai and later only: `connect()` refuses an older server with
`NotSupportedError` naming its version.

**OB dialect string:** `"oracle"`
**Author:** Ralf Becher / RALFORION d.o.o. (info@orionbelt.ai)
**License:** BUSL-1.1

---

## Module Map

| File | Responsibility |
|---|---|
| `__init__.py` | PEP 249 `connect()`, module constants, the session settings |
| `connection.py` | Connection class |
| `cursor.py` | Cursor class: OBML detection, a query read as Arrow batches, a statement on a plain cursor |
| `arrow_types.py` | The Arrow types changed: whole `NUMBER(p <= 19)` to `int64`, `large_string` to `string`, every timestamp to `timestamp[us]` |
| `compiler.py` | Re-export from ob-driver-core (OBML detection + REST compilation) |
| `exceptions.py` | PEP 249 exception hierarchy (re-export from ob-driver-core); `public_errors()` raises a python-oracledb exception as the class of the same name |
| `type_codes.py` | PEP 249 type objects, and the one an Arrow type stands for |

---

## connect() Parameters

### Oracle-specific
| Parameter | Type | Default | Description |
|---|---|---|---|
| dsn | str | None | Easy Connect string, connect descriptor or `tnsnames.ora` alias; replaces host/port/service_name |
| host | str | localhost | Database host |
| port | int | 1521 | Listener port |
| service_name | str | None | Database service (a pluggable database's, e.g. `FREEPDB1`) |
| user | str | None | Username |
| password | str | None | Password |
| schema | str | None | Session `CURRENT_SCHEMA`, quoted (write it as stored) |
| client_name | str | None | Session `PROGRAM` (`V$SESSION`); a `program` in `options` wins |
| autocommit | bool | False | DB-API default; an Oracle query opens no transaction |
| read_only | bool | False | `ALTER SESSION SET READ_ONLY = TRUE` (23ai): writes and DDL fail with ORA-28193 |
| options | dict | None | Further python-oracledb `connect()` arguments |
| batch_size | int | 10000 | Rows per Arrow batch |

### OrionBelt parameters (same across all vendors)
| Parameter | Default | Description |
|---|---|---|
| ob_api_url | http://localhost:8000 | OB REST API URL (must be running in single-model mode) |
| ob_timeout | 30 | HTTP timeout in seconds |

---

## Vendor-Specific Notes

- `named` paramstyle (`:name`, also `:1`), as python-oracledb binds.
- python-oracledb fetches Arrow from the connection, not from a cursor, and runs the statement
  itself. `Cursor.execute()` starts `fetch_df_batches` once and reads its first batch for the
  columns (an empty result has one too); `fetchone/fetchmany/fetchall`, `fetch_arrow_table()`
  and `fetch_record_batch()` all read on from the same batches. A statement that returns no rows
  (DDL, DML, PL/SQL) runs on a plain python-oracledb cursor instead: `fetch_df_batches` would run
  it and then refuse it (DPY-1003). `returns_rows()` tells them apart (`SELECT` or `WITH` after
  any run of whitespace, comments and opening parentheses, matched possessively so it stays
  linear in the length of that run).
- A query's batches belong to its own `_Result`. Running another statement on the cursor, or
  closing it, closes that result: a `fetch_record_batch()` reader taken from it then raises
  `ProgrammingError` instead of reading the next query's rows.
- Every call into python-oracledb (connect, execute, fetch, commit, rollback, close, autocommit)
  runs under `public_errors()`, so `except ob_oracle.Error` catches a database error too. The
  python-oracledb exception is the `__cause__`, and its `args` are kept (`args[0].code` is the
  ORA- number).
- Every session runs `SESSION_SETTINGS` first: ISO date and timestamp formats, a point for the
  decimal character, `BINARY` sort and comparison. Oracle reads a value without a type of its own
  (text compared with a date, a date or number written as text) through these, and python-oracledb
  takes them from the client machine otherwise. The time zone is left alone: the SQL OBSL writes
  never reads the session's.
- `oracledb>=26.0.1`: 26.0.1 fixed Arrow fetches misreading a value repeated from the row before
  (python-oracledb issues 605, 606).
- Thin mode drops a `TIMESTAMP WITH TIME ZONE`'s offset and cannot fetch a named zone (DPY-3022):
  the dialect converts zoned values in the SQL.

---

## Type System

| Oracle | Arrow |
|---|---|
| `NUMBER(p)`, p <= 19 | `int64` (a value past it: `DataError`) |
| `NUMBER(p, s)` otherwise | `decimal128(p, s)` |
| `NUMBER` without precision, `BINARY_DOUBLE` | `double` |
| `VARCHAR2`, `CLOB` | `string` |
| `DATE`, `TIMESTAMP(n)` | `timestamp[us]` (python-oracledb: `s`, `ms`, `us` or `ns` by precision, never past microseconds) |
| `TIMESTAMP WITH TIME ZONE` | `timestamp[us]`, the clock time of its own offset (the SQL converts zoned values first) |
| `BOOLEAN` | `bool` |
| `RAW`, `BLOB` | `large_binary` |

`cursor.description` takes its type objects from the Arrow types (`type_codes.type_object_for`).
An Oracle `DATE` has a time of day, so a column the model declares a `date` arrives as a
timestamp at its midnight.

---

## Dependencies

```toml
[project.dependencies]
ob-driver-core = ">=3.0.0"
oracledb = ">=26.0.1"
pyarrow = ">=16.0"
```
