# ob-mssql: OrionBelt Semantic Layer Driver for SQL Server

## Purpose

PEP 249 DB-API 2.0 driver that intercepts OBML YAML queries, compiles them to SQL Server's SQL via
the OrionBelt REST API (standalone mode), and executes them natively.

SQL Server is read through Columnar's ADBC driver (`dbc install mssql`) when it is installed, and
through python-tds otherwise. The Docker images install a pinned, checksummed release with
`scripts/install_adbc_driver.py`. No ODBC. SQL Server 2022 and later, and Azure SQL Database:
`connect()` refuses an older server with `NotSupportedError` naming its version.

**OB dialect string:** `"mssql"`
**Author:** Ralf Becher / RALFORION d.o.o. (info@orionbelt.ai)
**License:** BUSL-1.1

---

## Module Map

| File | Responsibility |
|---|---|
| `__init__.py` | PEP 249 `connect()`, module constants, the choice of client, the session's settings and version check |
| `connection.py` | Connection class; one `Result` from either client |
| `cursor.py` | Cursor class: OBML detection, and `Result`, a query's rows page by page |
| `batches.py` | Whether a batch may do more than read |
| `arrow_types.py` | One Arrow schema for both clients |
| `parameters.py` | Parameters written in as T-SQL literals |
| `tls.py` | Repairs python-tds's check of the host name in a certificate |
| `entra.py` | Signing in with Microsoft Entra ID: the ADBC driver's `fedauth` parameters, and the token python-tds is given |
| `compiler.py` | Re-export from ob-driver-core (OBML detection + REST compilation) |
| `exceptions.py` | PEP 249 exception hierarchy; `public_errors()` raises a client's exception as the class of the same name |
| `type_codes.py` | PEP 249 type objects, and the one an Arrow type stands for |

---

## connect() Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| host | str | localhost | Server host |
| port | int | 1433 | Server port; a named instance is reached by its port |
| database | str | None | Database (the login's default otherwise) |
| user, password | str | None | SQL login |
| entra_auth | str | None | Microsoft Entra ID in place of user and password: `service_principal`, `managed_identity`, `cli`, `default` |
| tenant_id, client_id, client_secret | str | None | For `entra_auth` |
| encrypt | bool | True | Encrypt and check the certificate; `False` sends the password in the clear |
| trust_server_certificate | bool | False | Encrypt, accept any certificate (ADBC only) |
| ssl_ca | str | None | PEM file of the authority that signed the certificate |
| backend | str | auto | `auto`, `adbc` or `pytds` |
| client_name | str | None | Application name (`sys.dm_exec_sessions.program_name`) |
| autocommit | bool | False | DB-API default |
| options | dict | None | Further ADBC connection-string parameters (ADBC only) |
| ob_api_url, ob_timeout | | | As in every driver |

---

## Vendor-Specific Notes

- **Encryption is always asked for by name.** Without an `encrypt` parameter the ADBC driver does
  not encrypt, and without a `cafile` python-tds does not either.
- python-tds 1.17 reads a certificate's names through `X509.get_extension`, which current pyOpenSSL
  has removed. `tls.py` replaces `pytds.tls.validate_host`, which runs before the password is sent.
- python-tds cannot accept an unchecked certificate: `trust_server_certificate` without the ADBC
  driver is refused, never ignored.
- **One result at a time.** While a result is still being read, the ADBC driver waits forever on the
  connection's next statement. `Connection._free()` first reads the open result into memory; an
  error it raises on the way is raised to whoever reads that far.
- **No error of a writing batch goes unseen.** `Result.finish()` (the cursor closes, or runs another
  statement) stops a query where it is, but runs a batch that may write to its end and raises its
  error. `commit()` raises, one by one, the errors met while reading ahead that nobody has seen.
  With autocommit `rollback()` raises them too.
  `batches.only_reads()` tells the two apart; a batch that changes the session (`USE`, `SET`) is
  run to its end as well.
- Of a batch, the first result is read. python-tds stops there, so the rest of the batch is stepped
  through after its rows: a later statement's error would otherwise go unseen.
- `format` paramstyle, also `%(name)s`. Values are written in as literals for both clients: ADBC
  binds a decimal as `NVARCHAR` and a date as `DATETIMEOFFSET`. A backslash before a line break in a
  text is split over two literals, since T-SQL drops both.
- Every session runs `SET LANGUAGE us_english`: a login's language decides how a text compared with
  a `DATETIME` is read.
- `read_only` is not offered: SQL Server has no read-only session. `ApplicationIntent=ReadOnly`
  chooses a replica and forbids nothing. Use a login that may only read.
- A statement's `rowcount` is -1 over ADBC, which does not report it.
- Not tested against Azure SQL yet. Microsoft Entra ID sign-in has no parameter of its own.

The Arrow types are listed in `arrow_types.py`.
