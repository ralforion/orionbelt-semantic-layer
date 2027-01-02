---
description: "The ten SQL dialects OrionBelt compiles to and how each differs in identifier quoting, function names and syntax: PostgreSQL, Snowflake, BigQuery, ClickHouse, Databricks, DuckDB, Dremio, MySQL, SQL Server and Oracle."
---

# SQL Dialects

OrionBelt compiles semantic queries into SQL for ten database dialects. Each dialect has its own identifier quoting, function names, and SQL syntax. The plugin architecture allows adding new dialects without modifying the core compiler.

## Supported Dialects

| Dialect | Identifier | Description |
|---------|-----------|-------------|
| BigQuery | `bigquery` | Google Cloud analytics warehouse with QUALIFY, STRUCT/ARRAY, semi-structured types |
| ClickHouse | `clickhouse` | Column-oriented OLAP with custom date/aggregation functions |
| Databricks SQL | `databricks` | Spark SQL semantics with backtick identifiers |
| Dremio | `dremio` | Data lakehouse with reduced function surface |
| DuckDB / MotherDuck | `duckdb` | Embedded analytics engine with PostgreSQL-like syntax, QUALIFY, UNION ALL BY NAME |
| MySQL | `mysql` | MySQL 8.0.17+ with backtick identifiers, DATE_FORMAT time grains, GROUP_CONCAT |
| Microsoft SQL Server | `mssql` | SQL Server 2022 and later and Azure SQL Database, with `DATETRUNC` time grains and `TOP` for a limit ([SQL Server](#sql-server)) |
| Oracle | `oracle` | Oracle Database 23ai and later, with `TRUNC` time grains and `FETCH NEXT` for a limit; the empty string is NULL ([Oracle](#oracle)) |
| PostgreSQL | `postgres` | Standard PostgreSQL with strict GROUP BY |
| Snowflake | `snowflake` | Cloud data warehouse with QUALIFY, semi-structured types |

### Connecting to MotherDuck

MotherDuck is DuckDB served remotely, so it needs no separate dialect — the
`duckdb` codegen is what runs, and every DuckDB capability below applies
unchanged. What differs is only the connection:

```bash
DUCKDB_DATABASE=md:my_database
MOTHERDUCK_ACCESS_TOKEN=<token>
```

MotherDuck refuses DuckDB 2.0.0, so OrionBelt excludes that version. If an
older install still has it, the connection fails with *Your DuckDB version
(v2.0.0) is not supported by MotherDuck*. Run `pip install -U duckdb` to fix
it.

Create the token at [app.motherduck.com](https://app.motherduck.com) under
your organization name → **Settings** → **Create token**. The default
**Read/Write** token is the right choice for most setups — a read-scaling
token cannot create tables, so it cannot load fixtures or seed a database.

A **Read Scaling** token suits a query-only deployment: it grants `SELECT`
and connects against the read replica pool, which is the better shape for
many concurrent readers. It is not required in order to connect read-only —
OrionBelt opens `read_only=True` connections happily with a normal
read/write token.

`MOTHERDUCK_ACCESS_TOKEN` is the canonical spelling, matching the other
vendor credentials. `MOTHERDUCK_TOKEN` and the lowercase `motherduck_token`
that MotherDuck's own tooling uses are both accepted as aliases, so an
environment already set up for the MotherDuck CLI needs no changes. A token
embedded directly in the database string — either `motherduck_token=` or
`read_scaling_token=` — is left alone.

!!! warning "A `md:` database without a token is refused"

    OrionBelt raises `MotherDuckTokenMissingError` rather than connecting.
    This is deliberate. Without an explicit token the DuckDB extension falls
    back to **interactive browser authentication**, which on a server does not
    fail — it *hangs*, so it surfaces as a stuck worker rather than a
    configuration error. Refusing up front also prevents an ambient
    `motherduck_token` in the environment from silently connecting to a
    different account than the one you configured.

`read_only` stays enabled for MotherDuck as it is for a local file: OrionBelt
only reads, and a `md:` connection accepts it.

### Oracle

OrionBelt runs on Oracle Database 23ai and later, through the `ob-oracle` driver
(python-oracledb in thin mode, so no Oracle Instant Client is needed). An older
server is refused, and the error names its version.

```bash
DB_VENDOR=oracle
ORACLE_HOST=db.example.com
ORACLE_PORT=1521
ORACLE_SERVICE_NAME=FREEPDB1
ORACLE_USER=obsl
ORACLE_PASSWORD=...
ORACLE_SCHEMA=SALES        # the schema an unqualified table name is read in
```

`ORACLE_DSN` (an Easy Connect string, a connect descriptor or a `tnsnames.ora`
alias) can replace host, port and service. Sessions are read-only.

What is different on Oracle:

| Oracle | What it means for a model | Example |
|---|---|---|
| A name written without quotes is stored in upper case. OrionBelt quotes every name, so it matches the case exactly | Write table and column codes in upper case, unless they were created with quotes | A table created as `CREATE TABLE orders (amount ...)` is `code: ORDERS`, its column `code: AMOUNT` |
| The empty string is NULL | A filter `= ''` keeps no row. A function that would return an empty string returns NULL, and a function given `''` answers as for NULL | `split_part('a,b,c', ',', 9)` is NULL, where the other engines return `''`; `length('')` is NULL and `coalesce('', 'x')` is `'x'` |
| A `DATE` has a time of day | A column declared `abstractType: date` is read as its day, so two times of one day are one group. A filter on a day finds every time in it, and an index on the column still serves it | `Order Date = '2024-03-01'` is `>= DATE '2024-03-01' AND < DATE '2024-03-02'` |
| A sum, minimum or maximum of a `NUMBER` has no width, and its driver reads it as a double | OrionBelt casts it back to a decimal. For a measure that returns its column's values (`min`, `max`, `first`) and for a federated query's sums, the width is the column's: declare `sqlPrecision` and `sqlScale` on every decimal column, or those arrive as doubles | `Amount: {code: AMOUNT, abstractType: decimal, sqlPrecision: 18, sqlScale: 2}` |
| The session's time zone is the client machine's | OrionBelt does not read it. Set `DB_TIMEZONE` to the zone that times without a zone were written in | `DB_TIMEZONE=Europe/Berlin` |
| No `UNNEST` | A [nested data object](model-format.md#nested-data-objects-nestedin) cannot take its rows from an array column. Declare `code` beside `nestedIn` to read a flattening view instead, as on Dremio | `code: V_CHARGE_LABELS` |

### SQL Server

OrionBelt runs on SQL Server 2022 and later, and on Azure SQL Database, through
the [`ob-mssql` driver](../drivers.md#sql-server), which needs no ODBC driver. An
older server is refused, and the error names its version.

```bash
DB_VENDOR=mssql
MSSQL_HOST=sql.example.com
MSSQL_PORT=1433
MSSQL_DATABASE=sales
MSSQL_USER=obsl
MSSQL_PASSWORD=...
```

The connection is encrypted and the server's certificate is checked. If the
server's certificate is not from a public authority, see
[which setting to add](../drivers.md#sql-server): `MSSQL_SSL_CA`,
`MSSQL_TRUST_SERVER_CERTIFICATE` or `MSSQL_ENCRYPT`.

On Azure SQL, OrionBelt can sign in with Microsoft Entra ID. Set
`MSSQL_ENTRA_AUTH` in place of the user and password:

```bash
MSSQL_ENTRA_AUTH=service_principal   # or managed_identity, cli, default
MSSQL_TENANT_ID=...
MSSQL_CLIENT_ID=...
MSSQL_CLIENT_SECRET=...
```

[The driver page](../drivers.md#sql-server) says what each one needs, and how to
give the app a user in the database.

A serverless Azure SQL database pauses when nothing is connected to it. OrionBelt
closes a connection that was idle for five minutes
([`DB_CONNECTION_IDLE_SECONDS`](../reference/configuration.md)), so the database
can pause, and the first query afterwards waits for it to wake up, for up to two
minutes.

SQL Server has no read-only session, so give OrionBelt a login that may only
read.

What is different on SQL Server:

| SQL Server | What it means for a model | Example |
|---|---|---|
| Its default collation ignores case | Filters with a pattern (`contains`, `like`, ...) and text functions match case, as on every other engine. `=`, `in`, sorting and grouping follow the column's collation | `Country = 'us'` finds `US`, and `US` and `us` are one group. For case to count, give the column a `_BIN2` or `_CS` collation |
| It has no boolean value | A condition used as a value is `1`, `0` or NULL | `CASE WHEN ([a] = [b]) THEN 1 WHEN NOT ([a] = [b]) THEN 0 END` |
| A decimal quotient is cut at six places, and an integer one at none | `/` divides as `FLOAT`. An average is computed with one place more than its type has, then rounded | `CAST([a] AS FLOAT) / NULLIF([b], 0)` |
| It knows time zones by their Windows names | Write the IANA name, as for every engine; OrionBelt translates it. A Windows zone stands for several IANA zones that agree today, so a clock time of many years ago can differ from the other engines'. `Antarctica/Troll`, `CST6CDT`, `EST5EDT`, `MST7MDT` and `PST8PDT` have no Windows name and are refused | `queryTimezone: Europe/Berlin` is `W. Europe Standard Time` |
| It names no time zone for its data | On a server running in UTC, as Azure SQL does, OrionBelt takes times without a zone as UTC. On any other server, set `DB_TIMEZONE` to the zone they were written in | `DB_TIMEZONE=Europe/Berlin` |
| It has no `EXPLAIN` statement | The [plan endpoint](../api/endpoints.md) gives OrionBelt's own plan, without the database's | |
| A database keeps its compatibility level when its server is upgraded, and some functions need a newer one | [Filling empty periods](period-over-period.md) needs level 160, and a [nested data object](model-format.md#nested-data-objects-nestedin) 130. | `ALTER DATABASE sales SET COMPATIBILITY_LEVEL = 160` |
| A query has at most 4,096 grouping sets | A `cube` of more than 12 dimensions is refused | |

These are refused with an error that names them:

| Not supported | What to do |
|---|---|
| `median`, `percentile_cont`, `percentile_disc`, `mode`, `first`, `last`, `corr`, `covar_pop`, `covar_samp`, `regr_slope`, `regr_intercept` | Compute the value in a view, and read it as a column |
| A filter with a regular expression (`regex`) | Filter with `contains`, `starts_with`, `ends_with` or `like` |
| `listagg` with `distinct` | Leave `distinct` out |
| Two `listagg` measures in one query whose `withinGroup` orders differ | Give them the same order, or ask for them in separate queries |
| A `count_distinct` over two text columns of different collations is an error from SQL Server when the query runs | Give the columns one collation in a view |
| `split_part` with a delimiter or a field number read from a column | Write both out: `split_part({Path}, '/', 2)` |
| `split_part` with a field number above 100 | Compute the field in a view |
| Functions nested in each other so deep that one becomes more than 100,000 characters of SQL, such as four `split_part` in each other | Compute a part of the expression in a view |
| `position` of a text of more than 4,000 characters. One read from a column is an error from SQL Server when the query runs | `starts_with` and `ends_with` take a text of any length |

The standard deviation or variance of a `FLOAT` column whose values are large and close together (10^9 + 0 to 9) can be 0, as SQL Server computes it. That of an integer or decimal column is exact while every value has at most 13 digits, its decimal places counted: declare the column's type. With longer values, SQL Server's own result is returned, which can be 0 in the same way.

## Capabilities Matrix

Each dialect declares capability flags that the compiler uses to choose SQL generation strategies.

| Capability | BigQuery | ClickHouse | Databricks | Dremio | DuckDB | MySQL | Oracle | Postgres | Snowflake | SQL Server |
|-----------|----------|------------|------------|--------|--------|-------|--------|----------|-----------|------------|
| `supports_cte` | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Yes |
| `supports_qualify` | Yes | No | No | No | Yes | No | No | No | Yes | No |
| `supports_arrays` | Yes | Yes | Yes | No | Yes | No | No | Yes | Yes | No |
| `supports_window_filters` | Yes | No | No | No | Yes | No | No | No | Yes | No |
| `supports_ilike` | No | Yes | No | No | Yes | No | No | Yes | Yes | No |
| `supports_time_travel` | No | No | No | No | No | No | No | No | Yes | No |
| `supports_semi_structured` | Yes | No | No | No | No | No | No | No | Yes | No |
| `supports_union_all_by_name` | No | No | No | No | Yes | No | No | No | Yes | No |
| `supports_group_by_all` | Yes | Yes | Yes | No | Yes | No | No | No | Yes | No |

## Identifier Quoting

| Dialect | Style | Example |
|---------|-------|---------|
| BigQuery | Backticks | `` `column_name` `` |
| ClickHouse | Double quotes | `"column_name"` |
| Databricks | Backticks | `` `column_name` `` |
| Dremio | Double quotes | `"column_name"` |
| DuckDB | Double quotes | `"column_name"` |
| MySQL | Backticks | `` `column_name` `` |
| Oracle | Double quotes | `"column_name"` |
| Postgres | Double quotes | `"column_name"` |
| Snowflake | Double quotes | `"column_name"` |
| SQL Server | Brackets | `[column_name]` |

## Time Grain Functions

The `timeGrain` is rendered differently per dialect:

=== "BigQuery"

    ```sql
    DATE_TRUNC(`order_date`, 'month')
    DATE_TRUNC(`order_date`, 'year')
    DATE_TRUNC(`order_date`, 'quarter')
    DATE_TRUNC(`order_date`, 'ISOWEEK')   -- week
    ```

=== "ClickHouse"

    ```sql
    dateTrunc('month', toDate32("order_date"))
    dateTrunc('year', toDate32("order_date"))
    dateTrunc('quarter', toDate32("order_date"))
    dateTrunc('week', toDate32("order_date"))     -- week (Monday)
    toDate32("order_date")                        -- day
    dateTrunc('hour', toStartOfSecond("order_date" + toIntervalMicrosecond(0)))
    dateTrunc('minute', toStartOfSecond("order_date" + toIntervalMicrosecond(0)))
    toStartOfSecond("order_date" + toIntervalMicrosecond(0))
    ```

    Not `toStartOfMonth` and its family: they return `Date` / `DateTime`, which start in 1970, so every month of 1959 read 1970-01-01 and `toDate` of 1959-12-31 read 2139. `toDate32` and `toStartOfSecond` floor a value before 1970 exactly, and `dateTrunc` keeps their wide types. `dateTrunc` is not applied to a timestamp directly because it rounds a fraction of a second before 1970 up (1959-12-31 23:59:59.987 fell in 1960). Adding zero microseconds turns a `DateTime` into the `DateTime64` that `toStartOfSecond` requires, leaving a finer scale as it is.

    `date_trunc('day', …)` in an expression is a timestamp at midnight rather than the day grain's `Date32`, so it can be truncated or added to as a timestamp: `toDateTime64(toDate32(x), 0, timeZoneOf(ifNull(toDateTime64(x, 0), toDateTime64(0, 0))))`, midnight of the exact `Date32` day in `x`'s own zone. The zone is read from a type, so the inner conversion only supplies one: it gives a date the server's zone and drops a `LowCardinality` wrapper, and `ifNull` gives a bare `NULL` a zone, since `timeZoneOf` refuses both. A plain `Date` is never converted to a timestamp directly: through `DateTime`, which ends in 2106, 2140-01-01 read 2003-11-24, and `toDateTime64` read its 1970-01-01 default as 1970-01-02 on a server east of UTC.

=== "Databricks"

    ```sql
    date_trunc('month', `order_date`)
    date_trunc('year', `order_date`)
    ```

=== "Dremio"

    ```sql
    DATE_TRUNC('month', "order_date")
    DATE_TRUNC('year', "order_date")
    DATE_TRUNC('week', "order_date")                          -- week (Monday)
    TIMESTAMPADD(DAY, -719162, DATE_TRUNC('day',
      TIMESTAMPADD(DAY, 719162, "order_date")))              -- day (hour, minute, second alike)
    ```

    Not `DATE_TRUNC` of the value for a day, an hour, a minute or a second: over a column it rounds a time before 1970 up, so New York's 1969-12-31 20:00 fell on 1970-01-01 and 01:30 in the hour of 02:00. Moved forward by the 719162 days from the year 1 to 1970, every value is past 1970, where `DATE_TRUNC` is right, and moving it back by the same whole days keeps the start of the unit. The result keeps the value's type (a date stays a date), and Dremio still reads it as a range of the column, so a filter on it skips the files and partitions outside the range, as `DATE_TRUNC` did. A week, a month, a quarter and a year keep `DATE_TRUNC`, which was right.

=== "DuckDB"

    ```sql
    date_trunc('month', "order_date")
    date_trunc('year', "order_date")
    date_trunc('quarter', "order_date")
    ```

=== "MySQL"

    ```sql
    DATE_FORMAT(`order_date`, '%Y-%m-01')           -- month
    DATE_FORMAT(`order_date`, '%Y-01-01')           -- year
    DATE_ADD(MAKEDATE(YEAR(`order_date`), 1),
      INTERVAL (QUARTER(`order_date`) - 1) * 3 MONTH)  -- quarter
    DATE_FORMAT(`order_date`, '%Y-%u')              -- week (ISO)
    DATE_FORMAT(`order_date`, '%Y-%m-%d')           -- day
    ```

=== "Oracle"

    ```sql
    TRUNC("order_date", 'MM')     -- month
    TRUNC("order_date", 'YYYY')   -- year
    TRUNC("order_date", 'Q')      -- quarter
    TRUNC("order_date", 'IW')     -- week (ISO, Monday)
    TRUNC("order_date", 'DD')     -- day
    ```

    Oracle has no `DATE_TRUNC`. A week is `'IW'`, never `'D'`, which follows the session's `NLS_TERRITORY`. Months, quarters and years are Gregorian whatever the session's calendar.

=== "Postgres"

    ```sql
    date_trunc('month', "order_date")
    date_trunc('year', "order_date")
    date_trunc('quarter', "order_date")
    ```

=== "Snowflake"

    ```sql
    DATE_TRUNC('month', "order_date")
    DATE_TRUNC('year', "order_date")
    DATE_TRUNC('quarter', "order_date")
    ```

=== "SQL Server"

    ```sql
    DATETRUNC(month, [order_date])
    DATETRUNC(year, [order_date])
    DATETRUNC(quarter, [order_date])
    DATETRUNC(iso_week, [order_date])   -- week (Monday)
    ```

    A week is `iso_week`, never `week`, which starts on the day the session's `DATEFIRST` names.

## Pattern Filters

`contains`, `notcontains`, `starts_with`, `ends_with`, `like` and `notlike` are a `LIKE`, and match case on every engine: `Name contains 'smith'` does not find `Smith`. `ilike` and `notilike` ignore case on every engine, and so do `icontains`, `istarts_with` and `iends_with`, which are written as `ilike` is.

| Engine | `contains 'search'` | `ilike '%search%'` |
|---|---|---|
| Postgres, ClickHouse | `"column" LIKE '%search%'` | `"column" ILIKE '%search%'` |
| DuckDB | `"column" LIKE '%search%' ESCAPE '\'` | `"column" ILIKE '%search%' ESCAPE '\'` |
| Snowflake | `"column" LIKE '%search%' ESCAPE '\\'` | `"column" ILIKE '%search%' ESCAPE '\\'` |
| Databricks | `` `column` LIKE '%search%' `` | `` `column` ILIKE '%search%' `` |
| Dremio | `"column" LIKE '%search%' ESCAPE '\'` | `ILIKE("column", '%search%', '\')` |
| BigQuery | `` `column` LIKE '%search%' `` | `` LOWER(`column`) LIKE LOWER('%search%') `` |
| Oracle | `"column" LIKE '%search%' ESCAPE '\'` | `LOWER("column") LIKE LOWER('%search%') ESCAPE '\'` |
| MySQL | `` `column` LIKE CONVERT('%search%' USING utf8mb4) COLLATE utf8mb4_bin `` | `` LOWER(`column`) LIKE CONVERT(LOWER('%search%') USING utf8mb4) COLLATE utf8mb4_bin `` |
| SQL Server | `[column] LIKE N'%search%' COLLATE Latin1_General_100_BIN2 ESCAPE '\'` | `LOWER([column]) LIKE LOWER(N'%search%') COLLATE Latin1_General_100_BIN2 ESCAPE '\'` |

MySQL compares text by the column's collation, and its default (`utf8mb4_0900_ai_ci`) ignores case and accents. The pattern is converted to `utf8mb4` and takes `utf8mb4_bin`, so the match tells case and accents apart there too, on a `latin1` column and over a `latin1` or `utf8mb3` connection as well. `ilike` lowers both sides and compares them in `utf8mb4_bin`: case folded, accents apart, as every other engine's `ILIKE` does. A `regex` filter (`REGEXP_LIKE(..., 'c')`) and the `starts_with`, `ends_with` and `position` functions tell case and accents apart on MySQL too; `starts_with` and `ends_with` compare in `utf8mb4_0900_bin`, where a trailing space counts. An equality still follows the column's collation on MySQL: a `=` or `in` filter, and `nullif`, so `nullif('smith', 'SMITH')` is NULL there.

## CAST Handling

OrionBelt automatically wraps aggregate expressions with `CAST` based on resolved OBML data types. Each dialect maps OBML types to its native SQL types:

| OBML Type | Postgres | Snowflake | ClickHouse | BigQuery | MySQL | Databricks | DuckDB | Dremio | Oracle | SQL Server |
|-----------|----------|-----------|------------|----------|-------|------------|--------|--------|--------|------------|
| `decimal(p, s)` | `NUMERIC(p, s)` | `NUMBER(p, s)` | `Decimal(p, s)` | `NUMERIC(p, s)` | `DECIMAL(p, s)` | `DECIMAL(p, s)` | `DECIMAL(p, s)` | `DECIMAL(p, s)` | `DECIMAL(p, s)` | `DECIMAL(p, s)` |
| `bigint` | `BIGINT` | `NUMBER(38, 0)` | `Int64` | `INT64` | `BIGINT` | `BIGINT` | `BIGINT` | `BIGINT` | `NUMBER(19)` | `BIGINT` |
| `integer` | `INTEGER` | `NUMBER(38, 0)` | `Int32` | `INT64` | `INTEGER` | `INT` | `INTEGER` | `INTEGER` | `NUMBER(10)` | `INT` |
| `double` | `DOUBLE PRECISION` | `FLOAT` | `Float64` | `FLOAT64` | `DOUBLE` | `DOUBLE` | `DOUBLE` | `DOUBLE` | `BINARY_DOUBLE` | `FLOAT` |
| `string` | `TEXT` | `VARCHAR` | `String` | `STRING` | `VARCHAR(65535)` | `STRING` | `VARCHAR` | `VARCHAR` | `VARCHAR2(4000)` | `NVARCHAR(MAX)` |
| `boolean` | `BOOLEAN` | `BOOLEAN` | `Bool` | `BOOL` | `TINYINT(1)` | `BOOLEAN` | `BOOLEAN` | `BOOLEAN` | `BOOLEAN` | `BIT` |

**Maximum decimal precision** (values are clamped):

| Dialect | Max Precision |
|---------|---------------|
| Postgres | 131,072 |
| ClickHouse | 76 |
| MySQL | 65 |
| Snowflake, DuckDB, Databricks, Dremio, Oracle, SQL Server | 38 |
| BigQuery | 38 |

!!! note "ClickHouse: division is in Float64"

    ClickHouse's decimal division cannot serve every operand. It divides at the
    dividend's scale, so a ratio of `decimal(18, 2)` values would be truncated
    to two places:

    ```sql
    SELECT toDecimal64(4254, 2) / toDecimal64(10000, 2)   -- 0.42
    ```

    It refuses a divisor with more places than its dividend, and it computes
    the quotient as `a * 10^s / b` (`s` the divisor's scale) in the dividend's
    type without an overflow check, so too narrow a type gives a wrong number,
    not an error. No fixed decimal type holds 38 places, large values and a
    quotient divided again within its 76 digits, and the exact `divideDecimal`
    measured some 2,000 times slower than `/`.

    OrionBelt therefore divides in Float64 on ClickHouse, `toFloat64(a) / b`: a
    quotient right to about 16 significant digits at any magnitude and any
    scale, rounded to the metric's declared type. DuckDB divides decimals in
    DOUBLE as well. A quotient that falls exactly on a rounding tie at the
    declared scale can round differently from an engine that divides exactly.

!!! note "MySQL: a quotient has 4 more places than its dividend"

    MySQL divides at the dividend's scale plus `div_precision_increment` (4 by
    default), so an integer ratio has 4 places (`1 / 3` is `0.3333`) and a
    `decimal(18, 2)` one 6. OrionBelt leaves this as it is, in formulas and in
    period-over-period comparisons alike. A MySQL decimal holds 65 digits in
    all, so every extra place would cost an integer digit, and where MySQL
    stores a quotient (a grouped `SUM(a / 3)`) a value past its integer digits
    is clipped to the maximum without an error. A metric declared with more
    places than the quotient has gets zeros past them.

!!! note "Snowflake: an integer ratio has 6 places"

    Snowflake divides at the dividend's scale plus 6, up to 12 places, so an
    integer over an integer has 6 (`2 / 600000` is `0.000003`) and a
    `decimal(18, 2)` dividend 8. OrionBelt leaves this as it is: raising the
    dividend's scale gives 12 places, but then a quotient of 1e26 or more fails
    with "Number out of representable range", which Snowflake answers today. A
    metric declared with more places than that gets zeros past them.

=== "SQL Server"

    ```sql
    CAST(expr AS INT)
    CAST(expr AS NVARCHAR(MAX))
    CAST(expr AS DATE)
    ```

=== "BigQuery / Databricks / Dremio / DuckDB / MySQL / Postgres / Snowflake"

    ```sql
    CAST(expr AS INTEGER)
    CAST(expr AS VARCHAR)
    CAST(expr AS DATE)
    ```

    BigQuery uses its own type names (`INT64`, `FLOAT64`, `STRING`, `BOOL`) but standard `CAST` syntax.

=== "Oracle"

    ```sql
    CAST(expr AS NUMBER(10))
    CAST(expr AS VARCHAR2(4000))
    TRUNC(CAST(expr AS DATE))
    DATE '2024-03-01'          -- a date literal
    ```

    Oracle has no `BIGINT`, `TEXT` or `VARCHAR` without a length. A cast to `DATE` keeps the time of day, so it is truncated. A text date is written as a typed literal, which does not depend on the session's `NLS_DATE_FORMAT`.

=== "ClickHouse"

    ClickHouse uses native conversion functions:

    ```sql
    toInt64(expr)      -- int / integer
    toFloat64(expr)    -- float / double
    toString(expr)     -- string / varchar
    toDate(expr)       -- date
    -- Other types fall back to CAST
    CAST(expr AS DateTime)
    ```

## Unmatched LEFT JOIN

A row whose join finds nothing (an order whose customer is missing) reads
NULL for the joined object's columns on every engine. ClickHouse does not by
default: with `join_use_nulls = 0` it fills a column that is not `Nullable`
with its type's default, so the order would sit in region `''` with a credit
of `0`, and a `Region is_null` filter would drop it. A ClickHouse statement
with an outer join therefore ends with

```sql
SETTINGS join_use_nulls = 1
```

which holds for every join in the statement, the ones inside CTEs included,
and travels with the SQL wherever it is run. A statement without one, which
the setting would not change, goes without it.

!!! note "Read-only users"
    A user with `readonly = 1` may not change any setting, so ClickHouse
    refuses such a statement (`READONLY: Cannot modify 'join_use_nulls'
    setting in readonly mode`), and the error OBSL returns says so. Set
    `join_use_nulls = 1` in the user's settings profile, which the clause then
    restates and ClickHouse accepts, or use `readonly = 2`, which still forbids
    writes but allows settings:

    ```sql
    ALTER USER bi_reader SETTINGS readonly = 1, join_use_nulls = 1;
    ```

    Running the query without the clause is not offered: its LEFT JOINs would
    read defaults again.

## Aggregation Functions

Most aggregations (`SUM`, `COUNT`, `AVG`, `MIN`, `MAX`) compile identically across dialects. The following aggregations require dialect-specific rendering:

### AVG

An average of an integer or decimal column is exact on every dialect, rounded half away from zero to the measure's type. Where the engine's own `AVG` is a floating-point aggregate, which drifts past fifteen significant digits and cannot be repaired by the cast after it, OBSL emits an exact form instead:

| Dialect | Integer column | Decimal column |
|---------|----------------|----------------|
| PostgreSQL, MySQL, Oracle | `AVG(col)` | `AVG(col)` |
| BigQuery | `TRUNC(AVG(CAST(col AS BIGNUMERIC)), P)`, `P` 9 or one past the result's places | the same |
| Snowflake | long division in `NUMBER(38, 0)` integers with `MOD`, over `SUM(CAST(col AS NUMBER(38, 0)))` | the same, over `SUM(col)` |
| Databricks, Dremio | below 6 places, long division in `DECIMAL(38, 0)` integers with `MOD`; from 6 to 14, `SUM(CAST(col AS DECIMAL(38, 0)))` cast to the scale and divided by `COUNT(col)` | long division, over `SUM(col)` |
| ClickHouse | `divideDecimal(SUM(toDecimal128(col, 0)), COUNT, s + 2)`, rounded to `s` | `divideDecimal(SUM(col * toDecimal256(1, 0)), COUNT, s + 2)`, rounded to `s` |
| DuckDB | integer arithmetic over `HUGEINT` | integer arithmetic over `HUGEINT`, the fraction read at 18 places |
| SQL Server | `AVG(CAST(col AS DECIMAL(38, s + 1)))`, `s` the result's places (14 places at most) | `AVG(col + 0.0)`, which keeps the column's places and 6 at least; where the column declares its precision and scale and `s` is at least 6 and at least that scale, as for an integer |

The exact total is narrowed only by truncating, and never closer than one place past the result, so it rounds as the exact total does, whatever the column's scale; each value is summed as it is.

- **Rounding twice.** An average rounded at a few extra places and then again by the measure's cast can differ from the exact average rounded once: 100 ones among 20001 rows average 0.0049997, which is 0.00, but rounded at six places it is 0.005000, which the cast makes 0.01. Dremio and Databricks round every decimal quotient at `max(6, scale)` places, Snowflake's `AVG` keeps 6 places for an integer and 8 for a `NUMBER(18, 2)`, Databricks' keeps four more than the column, and BigQuery's `NUMERIC` keeps 9, so all four came back 0.01 for groups large enough (20001 rows at 6 places, 20000001 at 9). OBSL divides in integers on the first three, each division of an exact multiple, to 18 places, truncated; BigQuery averages in `BIGNUMERIC`, at 38 places, and truncates that. The measure's cast then rounds once, and a wrapper reading the average before it, such as a period-over-period change, reads those places rather than a rounded value.
- **Dremio** and **Databricks** divide once at the result's scale from 6 to 14 places, where their quotient keeps that scale and rounds once. The long division keeps the engine's own `AVG` past 17 places, and for an average whose result or declared column has more integer digits than it holds: 32, and at most 36 less the scale. An integer average holds 32 either way, as the division it replaces.
- **ClickHouse** widens each value by multiplying it with a `Decimal256` one, which keeps the value's own scale. It divides two places past the result because `divideDecimal` returns 0 when the dividend is under ten units of its result scale. It keeps the plain `AVG` past a result precision of 74, and for a declared column of more than 58 digits, where 10^18 rows could fill the total. Its own `sum` and `avg` wrap at the same point.
- **DuckDB** keeps the plain `AVG` past 18 places.

A `float` column is averaged as a double on every dialect.

### ANY_VALUE

| Dialect | SQL |
|---------|-----|
| BigQuery | `ANY_VALUE(col)` |
| ClickHouse | `any(col)` |
| Databricks | `ANY_VALUE(col)` |
| Dremio | `ANY_VALUE(col)` |
| DuckDB | `ANY_VALUE(col)` |
| MySQL | `ANY_VALUE(col)` |
| Oracle | `ANY_VALUE(col)` |
| Postgres | `ANY_VALUE(col)` |
| Snowflake | `ANY_VALUE(col)` |
| SQL Server | `MAX(col)` |

### MEDIAN

`median` is the exact, continuous median on every dialect that has it: the middle value of an odd count, and the mean of the two middle values of an even one (6 for 1, 2, 10, 20). NULLs are ignored, and a group of NULLs is NULL. A [reaggregate metric](model-format.md#reaggregate-metrics) with `aggregation: median` renders its second stage the same way, over the stage-1 values.

| Dialect | SQL |
|---------|-----|
| BigQuery | the middle values `lower` and `upper` of `ARRAY_AGG(col IGNORE NULLS ORDER BY col)`, at `SAFE_OFFSET(DIV(COUNT(col) - 1, 2))` and `SAFE_OFFSET(DIV(COUNT(col), 2))`: `(lower + upper) / NUMERIC '2'` when their signs differ, `lower + (upper - lower) / NUMERIC '2'` when both are positive, `upper - (upper - lower) / NUMERIC '2'` when both are negative |
| ClickHouse | `if(count(col) = 0, NULL, quantileExactInclusive(0.5)(toFloat64(col)))` |
| Databricks | `MEDIAN(col)` |
| Dremio | `MEDIAN(CAST(col AS DOUBLE))` |
| DuckDB | `MEDIAN(CAST(col AS DOUBLE))` |
| MySQL | the middle one or two values of `GROUP_CONCAT(col ORDER BY col SEPARATOR ',')`, picked with `SUBSTRING_INDEX`, read back as `DOUBLE`, each halved, then added |
| Oracle | `MEDIAN(col)` |
| Postgres | `PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY col)` |
| Snowflake | `MEDIAN(col)` |
| SQL Server | Not supported: `PERCENTILE_CONT` is a window function there, not an aggregate |

Each engine's own shortcut answers something else, measured on the nine that have a median: BigQuery's `APPROX_QUANTILES` is approximate, Postgres' `PERCENTILE_DISC` takes the lower middle value, ClickHouse's `median` samples (and has no upper-case `MEDIAN`), DuckDB's `MEDIAN` of a DECIMAL rounds to the column's scale, and Dremio's loses small DECIMAL values (0.0 for 0.000000001). The result is a floating-point number on Postgres, DuckDB, ClickHouse, MySQL and Dremio, and on Oracle, whose exact `MEDIAN` is a `NUMBER` without a precision, which its driver reads as a double. It is computed as one on Snowflake and Databricks (Snowflake's `MEDIAN` returns a NUMBER, but 9007199254740992 for a single 9007199254740993, as `PERCENTILE_CONT` does). On BigQuery it is exact NUMERIC for an INT64 or NUMERIC column (rounded once to its scale), BIGNUMERIC for a BIGNUMERIC one and FLOAT64 for a FLOAT64 one, the same for a filtered or multi-fact measure. The midpoint adds two values only of opposite signs and subtracts them only of the same sign, so it never overflows the column's type, and it rounds once, away from zero, like the mean.

!!! warning "Dremio: a median over no rows returns no row"
    An ungrouped query whose `median` reads no rows (a filter removed them all) returns no row on Dremio, with every other column of it, where the other engines return one row of NULLs. This is the engine's behavior for `MEDIAN` and `PERCENTILE_CONT` alike. Grouped queries are unaffected: a group with no rows has no row anywhere.

!!! warning "Snowflake: a median of a wide NUMBER can be out of range"
    Snowflake's `MEDIAN` of a `NUMBER(p, s)` is a `NUMBER(38, s + 3)`, so a value with more integer digits than `35 - s` (26 for a `NUMBER(38, 9)`) fails with "Number out of representable range" rather than returning a median. `PERCENTILE_CONT` behaves the same.

### PERCENTILE_CONT and PERCENTILE_DISC

`percentile_cont` interpolates between the two values around position `p * (n - 1)`; `percentile_disc` is the first value whose cumulative share of the group reaches `p`. NULLs are ignored, and a group of NULLs is NULL. Measured at 0.00001, 0.1, 0.25, 0.3, 0.5, 0.75 and 0.9 of the values 1 to 10, every dialect that has them gives the same answer. A [reaggregate metric](model-format.md#reaggregate-metrics) with either aggregation renders its second stage the same way.

| Dialect | `percentile_cont` | `percentile_disc` |
|---------|-----|-----|
| BigQuery | `lower` and `upper` of `ARRAY_AGG(col IGNORE NULLS ORDER BY col)` around the position: `lower` at a whole position or between equal values, else a step up from `lower` when that is above zero and down from `upper` otherwise. Each value is split at `TRUNC` into a whole part, divided by `10^places` exactly, and a fraction, whose step is the one rounding, so a tie goes away from zero as a mean's does. Of the same sign the whole parts' difference is taken first; of opposite signs each end's own whole part comes off first, so no sum runs past the type's range at any magnitude, a FLOAT64 near 1.8e308 included | the `ceil(p * n)`-th value of the sorted array |
| ClickHouse | `if(count(col) = 0, NULL, quantileExactInclusive(p)(toFloat64(col)))` | `if(count(col) = 0, NULL, arraySort(groupArray(col))[ceil(p * n)])` |
| Databricks | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY col)` | `get(array_sort(collect_list(col)), ceil(p * n) - 1)` |
| Dremio | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY CAST(col AS DOUBLE))` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY col)` |
| DuckDB | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY CAST(col AS DOUBLE))` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY col)` |
| MySQL | the values around the position in `GROUP_CONCAT(col ORDER BY col SEPARATOR ',')`, read back as `DOUBLE`: `lower * (1 - w) + upper * w`, the weight divided before it multiplies (1e307 and 2e307 would overflow otherwise) | the `ceil(p * n)`-th value, read back as `DOUBLE` |
| Oracle | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY col)` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY col)`, cast to the column's type |
| Postgres | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY col)` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY col)` |
| Snowflake | `PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY col)` | `PERCENTILE_DISC(p) WITHIN GROUP (ORDER BY col)` |
| SQL Server | Not supported, as for the median | Not supported |

The renderings that find the position themselves (BigQuery, ClickHouse's and Databricks' discrete one, MySQL) compute it in integers from the fraction as a ratio of a power of ten: as a double, `0.3 * 10` is 3.0000000000000004, whose ceiling would be the 4th value. That is why `percentile` takes at most 9 decimal places. ClickHouse's `quantileExact` and `quantileExactLow` are not `PERCENTILE_DISC` (2, 4 and 10 at 0.1, 0.3 and 0.9 of 1 to 10, where it is 1, 3 and 9), and Databricks' and Dremio's `PERCENTILE_DISC` return a DOUBLE, which rounds an integer past 2^53. Databricks reads the sorted array instead; Dremio indexes arrays only by a literal, so its discrete percentile stays a DOUBLE, as MySQL's is.

The continuous percentile has the median's types: a floating-point number on Postgres, DuckDB, ClickHouse, MySQL, Dremio and Oracle, computed as one on Snowflake and Databricks, and exact on BigQuery (BIGNUMERIC over INT64 and NUMERIC values). The discrete one is a value of the column on Postgres, DuckDB, Snowflake, Databricks, ClickHouse, BigQuery and Oracle. Dremio's empty-group and Snowflake's wide-NUMBER behavior above apply to `PERCENTILE_CONT` as well.

### FIRST and LAST

`first` / `last` are the value at the least / greatest `withinGroup` key, skipping rows without a value or a key, a tie going to the least / greatest value. The vendors' own `first` / `last` (DuckDB, Databricks) and ClickHouse's `any` / `anyLast` take the first row met rather than an ordered one, and the ordered `MAX_BY` / `arg_max` break a tie on the key arbitrarily (Snowflake answered 5 of the tied 5 and 7), so every rendering orders by the (key, value) pair.

| Dialect | `last` (`first` mirrors it) |
|---------|-----|
| BigQuery | `ARRAY_AGG(IF(k IS NULL, NULL, v) IGNORE NULLS ORDER BY k DESC, v DESC LIMIT 1)[SAFE_OFFSET(0)]` |
| ClickHouse | `if(countIf(...) = 0, NULL, argMaxIf(v, (k, v), isNotNull(k) AND isNotNull(v)))` |
| Databricks | `max_by(v, CASE WHEN k IS NOT NULL AND v IS NOT NULL THEN struct(k, v) END)` |
| Dremio | Not supported: no `MAX_BY`, no `ORDER BY` inside `ARRAY_AGG`, and its `ARRAY_AGG ... WITHIN GROUP` returns an empty array for the group whose key is NULL, which would read as a NULL `last` |
| DuckDB | `arg_max(v, struct_pack(k := k, v := v)) FILTER (WHERE v IS NOT NULL AND k IS NOT NULL)` |
| MySQL | Not supported: `GROUP_CONCAT` would return a string whatever the column's type |
| Oracle | `MAX(CASE WHEN k IS NOT NULL THEN v END) KEEP (DENSE_RANK LAST ORDER BY CASE WHEN v IS NOT NULL THEN k END NULLS FIRST)` |
| Postgres | `(ARRAY_AGG(v ORDER BY k DESC, v DESC) FILTER (WHERE v IS NOT NULL AND k IS NOT NULL))[1]` |
| Snowflake | `MAX_BY(v, IFF(k IS NULL OR v IS NULL, NULL, ARRAY_CONSTRUCT(k, v)))` (arrays order as their elements: probed over numbers, dates, timestamps with and without a zone, strings and booleans) |
| SQL Server | Not supported: no `MAX_BY`, and `FIRST_VALUE` / `LAST_VALUE` are window functions |


### MODE

| Dialect | SQL |
|---------|-----|
| BigQuery | `APPROX_TOP_COUNT(col, 1)[OFFSET(0)].value` |
| ClickHouse | `topK(1)(col)[1]` |
| Databricks | `MODE(col)` |
| Dremio | Not supported |
| DuckDB | `MODE(col)` |
| MySQL | Not supported |
| Oracle | `STATS_MODE(col)` |
| Postgres | `MODE() WITHIN GROUP (ORDER BY col)` |
| Snowflake | `MODE(col)` |
| SQL Server | Not supported |

### LISTAGG

| Dialect | Base | + DISTINCT | + ORDER BY |
|---------|------|------------|------------|
| BigQuery | `STRING_AGG(col, sep)` | `STRING_AGG(DISTINCT col, sep)` | `STRING_AGG(col, sep ORDER BY col)` |
| ClickHouse | `arrayStringConcat(groupArray(col), sep)` | `arrayStringConcat(groupUniqArray(col), sep)` | `arrayStringConcat(arraySort(groupArray(col)), sep)` |
| Databricks | `ARRAY_JOIN(COLLECT_LIST(col), sep)` | `ARRAY_JOIN(COLLECT_SET(col), sep)` | `ARRAY_JOIN(SORT_ARRAY(COLLECT_LIST(col)), sep)` |
| Dremio | `LISTAGG(col, sep)` | `LISTAGG(DISTINCT col, sep)` | `LISTAGG(col, sep) WITHIN GROUP (ORDER BY col)` |
| DuckDB | `STRING_AGG(col, sep)` | `STRING_AGG(DISTINCT col, sep)` | `STRING_AGG(col, sep ORDER BY col)` |
| MySQL | `GROUP_CONCAT(col SEPARATOR sep)` | `GROUP_CONCAT(DISTINCT col SEPARATOR sep)` | `GROUP_CONCAT(col ORDER BY col SEPARATOR sep)` |
| Oracle | `LISTAGG(col, sep)` | `LISTAGG(DISTINCT col, sep)` | `LISTAGG(col, sep) WITHIN GROUP (ORDER BY col)` |
| Postgres | `STRING_AGG(CAST(col AS TEXT), sep)` | `ARRAY_TO_STRING(ARRAY_AGG(DISTINCT col), sep)`, or `STRING_AGG(DISTINCT col, sep)` for text | `STRING_AGG(CAST(col AS TEXT), sep ORDER BY col)` |
| Snowflake | `LISTAGG(col, sep)` | `LISTAGG(DISTINCT col, sep)` | `LISTAGG(col, sep) WITHIN GROUP (ORDER BY col)` |
| SQL Server | `STRING_AGG(CAST(col AS NVARCHAR(MAX)), sep)` | Not supported | `STRING_AGG(CAST(col AS NVARCHAR(MAX)), sep) WITHIN GROUP (ORDER BY col)` |

!!! warning "LISTAGG ordering limitations"
    ClickHouse and Databricks only support self-ordering (sorting by the aggregated column). Ordering by a different column raises an error at compile time.

!!! warning "MySQL GROUP_CONCAT limitations"
    MySQL's `GROUP_CONCAT` silently cuts its result at `group_concat_max_len`, 1024 bytes by default. A statement that uses it (a `listagg` or a `median`) carries `/*+ SET_VAR(group_concat_max_len = 4294967295) */` on its outermost `SELECT`, which lifts the limit for that statement only; the hint has no effect anywhere else in the statement. Additionally, MySQL silently ignores `ORDER BY` when `DISTINCT` is also present in `GROUP_CONCAT`.

!!! warning "Dremio: an ASCII separator only"
    Dremio writes as many UTF-8 bytes of a `LISTAGG` separator as it has characters, so a separator that is not ASCII is cut short: `' · '` joins `a`, `b`, `c` as `a ·b ·c`, and `'é'` or `' → '` leave half a character, bytes that are not UTF-8. A `delimiter` that is not ASCII is refused at compile time. Values of any text are aggregated correctly; only the separator is limited. Elsewhere, OBSL writes text outside Latin-1 on Dremio as `SUBSTR(_UTF8'...', 1)`: a plain literal of it fails to plan where it is a value (a CASE branch, a COALESCE fallback), and a `_UTF8` one fails where it is compared with a column.

!!! note "Totals of non-additive aggregations"
    `MEDIAN`, `MODE`, `LISTAGG`, `ANY_VALUE`, the percentiles, the statistics and distinct counts take `total: true` and a `grain` override: no window over the groups combines them, so they are computed again in a CTE of their own (see [Grain and filter context](grain-filter-context.md)).

## Dialect Plugin Architecture

Each dialect implements the abstract `Dialect` base class:

```python
class Dialect(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def capabilities(self) -> DialectCapabilities: ...

    @abstractmethod
    def quote_identifier(self, name: str) -> str: ...

    @abstractmethod
    def render_time_grain(self, column: Expr, grain: TimeGrain) -> Expr: ...

    @abstractmethod
    def render_cast(self, expr: Expr, target_type: str) -> Expr: ...

    def compile(self, ast: Select) -> str: ...
```

Dialects register themselves via the `@DialectRegistry.register` decorator:

```python
@DialectRegistry.register
class PostgresDialect(Dialect):
    @property
    def name(self) -> str:
        return "postgres"
    ...
```

The registry provides lookup by name:

```python
from orionbelt.dialect.registry import DialectRegistry

dialect = DialectRegistry.get("snowflake")
sql = dialect.compile(ast)
```

### Adding a New Dialect

1. Create `src/orionbelt/dialect/my_dialect.py`
2. Subclass `Dialect` and implement all abstract methods
3. Decorate with `@DialectRegistry.register`
4. The dialect is automatically available via `DialectRegistry.get("my_dialect")`

## Querying Dialect Info via API

## Date Spine Generation

Period-over-period metrics require generating a date series (spine). Each dialect uses a different technique:

| Dialect | Technique |
|---------|-----------|
| Postgres | `generate_series(min, max, INTERVAL)` |
| DuckDB | `generate_series(min, max, INTERVAL)` |
| Snowflake | Numbers from two `TABLE(GENERATOR(ROWCOUNT => ...))` + `DATEADD` |
| BigQuery | Numbers from `UNNEST(GENERATE_ARRAY(...))`, in arrays of a thousand, + `DATE_ADD` |
| Databricks | `EXPLODE(SEQUENCE(min, max, INTERVAL))` |
| MySQL | Numbers from a recursive CTE, `WITH RECURSIVE numbers AS (...)`, + `DATE_ADD` |
| ClickHouse | `arrayJoin(range(...))` + date arithmetic |
| Dremio | Numbers from a cross join of ten-row value sets + `TIMESTAMPADD` |
| Oracle | Numbers from two `CONNECT BY LEVEL` row sources, blocks of a thousand by the places in a block, + month intervals or days |
| SQL Server | `GENERATE_SERIES(0, n)` + `DATEADD` |

For details, see the [Period-over-Period Metrics](period-over-period.md) guide.

## Querying Available Dialects

```bash
curl http://127.0.0.1:8000/v1/dialects
```

```json
{
  "dialects": [
    {
      "name": "bigquery",
      "capabilities": {
        "supports_cte": true,
        "supports_qualify": true,
        "supports_arrays": true,
        "supports_window_filters": true,
        "supports_ilike": false,
        "supports_time_travel": false,
        "supports_semi_structured": true,
        "supports_union_all_by_name": false,
        "supports_group_by_all": true
      },
      "supported_aggregations": [
        "any_value", "avg", "corr", "count", "count_distinct", "covar_pop",
        "covar_samp", "listagg", "max", "median", "min", "mode", "stddev",
        "stddev_pop", "sum", "var_pop", "variance"
      ],
      "supported_functions": [
        "abs", "ceil", "coalesce", "concat", "div", "ends_with", "exp", "floor",
        "greatest", "least", "length", "ln", "log", "lower", "lpad", "ltrim",
        "mod", "nullif", "position", "power", "replace", "round", "rpad",
        "rtrim", "sign", "split_part", "sqrt", "starts_with", "substring",
        "trim", "trunc", "upper"
      ]
    },
    ...
  ]
}
```

`capabilities` are structural SQL features. The two lists are the vocabulary: every OBML
`aggregation:` value this dialect can compute, and every entry of the
[portable function catalog](functions.md) it can render.
Both are stated positively, so answering "may I use `median` on this warehouse?" needs no second
call. Anything absent is refused at compile time with a 422 rather than emitted and failed at the
database — MySQL, for instance, does not list `mode`.
