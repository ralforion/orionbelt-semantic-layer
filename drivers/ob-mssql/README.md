# ob-mssql

OrionBelt Semantic Layer driver for SQL Server 2022 and later, and Azure SQL Database (DB-API 2.0)

Part of the [OrionBelt Semantic Layer](https://github.com/ralforion/orionbelt-semantic-layer) project.

Returns every result as Arrow. No ODBC driver is needed.

## Installation

```bash
pip install ob-mssql
```

This reads SQL Server through [python-tds](https://github.com/denisenkom/pytds), in pure Python.
Large results are read several times faster through Columnar's ADBC driver, which `ob-mssql` uses
as soon as it is installed:

```bash
pip install dbc
dbc install mssql
```

The ADBC driver is a closed-source binary under its own licence, the Permissive Binary License.

## Usage

```python
import ob_mssql

conn = ob_mssql.connect(host="sql.example.com", database="sales", user="me", password="secret")
```

The connection is encrypted and the server's certificate is checked. For a server whose
certificate no public authority signed, pass the authority's file as `ssl_ca`.

On Azure SQL, sign in with Microsoft Entra ID by passing `entra_auth` in place of `user` and
`password`: `"service_principal"` (with `tenant_id`, `client_id` and `client_secret`),
`"managed_identity"`, `"cli"` (after `az login`) or `"default"`. Without the ADBC driver this needs
`pip install "ob-mssql[entra]"`.

## License

BUSL-1.1 - see [LICENSE](LICENSE) for details.
