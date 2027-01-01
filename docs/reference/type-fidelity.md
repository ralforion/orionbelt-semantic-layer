---
description: "Which Arrow type each engine's driver returns for a declared OBML type, so a client knows what to expect across the ten supported dialects."
---

# Arrow type fidelity

What Arrow type each engine's driver returns for a declared OBML type. A
semantic layer's promise is that a measure declared `decimal(18, 2)` arrives as
an exact fixed-point number; whether it does is a property of the driver and its
cast rendering, not of the SQL.

Measured **2026-09-06** with `scripts/probe_types.py`, against all eight engines
of the time, live. Postgres re-measured **2026-12-07**, after `ob_postgres` started reading
the width of a NUMERIC (3.3.1). Oracle measured **2026-12-14**, on Oracle AI
Database Free 23ai through `ob_oracle`. SQL Server measured **2027-01-01**, on
SQL Server 2022 through `ob_mssql`, with the same types from its ADBC driver and
from python-tds. Each case is rendered through the engine's own `cast_to_obml_type`, so
this is what OBSL emits rather than a hand-spelled approximation.

```bash
uv run python scripts/probe_types.py all          # human-readable
uv run python scripts/probe_types.py --json all   # regenerate the data below
```

## Verdicts

| Verdict | Meaning |
|---|---|
| `EXACT` | The declared type came back unchanged. |
| `WIDENED` | Still fixed-point, at a wider precision or scale. An engine widening a `SUM` is doing the right thing; a widened *cast* is the engine's own decimal rules, recorded rather than judged. |
| `FAMILY` | Right family, different width - an `int64` where the model said `integer`. |
| `ZONED` | A `timestamp` came back carrying a timezone. OBML's `timestamp` is a wall clock. |
| `TEXT` | A number carried as a string with every digit intact. ADBC does this for a Postgres NUMERIC that has no width, such as an expression the SQL does not cast. |
| `LOSSY` | The fixed-point type became a float, or a string that does not carry the digits. This is the one that costs data. |

## The matrix

| Declared | DuckDB | Postgres | MySQL | ClickHouse | Snowflake | BigQuery | Databricks | Dremio | Oracle | SQL Server |
|---|---|---|---|---|---|---|---|---|---|---|
| `decimal(18,2)` | EXACT | EXACT | WIDENED | EXACT | WIDENED | WIDENED | EXACT | EXACT | EXACT | EXACT |
| `decimal(38,9)` | EXACT | EXACT | WIDENED | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |
| `decimal(19,2) big` | EXACT | EXACT | WIDENED | EXACT | WIDENED | WIDENED | EXACT | EXACT | EXACT | EXACT |
| `SUM decimal(18,2)` | WIDENED | TEXT | WIDENED | WIDENED | WIDENED | WIDENED | WIDENED | WIDENED | LOSSY | WIDENED |
| `integer` | EXACT | EXACT | FAMILY | EXACT | FAMILY | FAMILY | EXACT | EXACT | FAMILY | EXACT |
| `bigint` | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |
| `double` | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |
| `string` | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |
| `boolean` | EXACT | EXACT | LOSSY | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |
| `date` | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT | FAMILY | LOSSY | EXACT |
| `timestamp` | EXACT | EXACT | EXACT | ZONED | EXACT | EXACT | EXACT | EXACT | EXACT | EXACT |

### Arrow types returned

| Declared | DuckDB | Postgres | MySQL | ClickHouse | Snowflake | BigQuery | Databricks | Dremio | Oracle | SQL Server |
|---|---|---|---|---|---|---|---|---|---|---|
| `decimal(18,2)` | `decimal128(18, 2)` | `decimal128(18, 2)` | `decimal256(76, 2)` | `decimal128(18, 2)` | `decimal128(38, 2)` | `decimal128(38, 9)` | `decimal128(18, 2)` | `decimal128(18, 2)` | `decimal128(18, 2)` | `decimal128(18, 2)` |
| `decimal(38,9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal256(76, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` | `decimal128(38, 9)` |
| `decimal(19,2) big` | `decimal128(19, 2)` | `decimal128(19, 2)` | `decimal256(76, 2)` | `decimal128(19, 2)` | `decimal128(38, 2)` | `decimal128(38, 9)` | `decimal128(19, 2)` | `decimal128(19, 2)` | `decimal128(19, 2)` | `decimal128(19, 2)` |
| `SUM decimal(18,2)` | `decimal128(38, 2)` | `extension<arrow.opaque[storage_type=string, type_name=numeric, vendor_name=PostgreSQL]>` | `decimal256(76, 2)` | `decimal128(38, 2)` | `decimal128(38, 2)` | `decimal128(38, 9)` | `decimal128(28, 2)` | `decimal128(38, 2)` | `double` | `decimal128(38, 2)` |
| `integer` | `int32` | `int32` | `int64` | `int32` | `int64` | `int64` | `int32` | `int32` | `int64` | `int32` |
| `bigint` | `int64` | `int64` | `int64` | `int64` | `int64` | `int64` | `int64` | `int64` | `int64` | `int64` |
| `double` | `double` | `double` | `double` | `double` | `double` | `double` | `double` | `double` | `double` | `double` |
| `string` | `string` | `string` | `string` | `string` | `string` | `string` | `string` | `string` | `string` | `string` |
| `boolean` | `bool` | `bool` | `int64` | `bool` | `bool` | `bool` | `bool` | `bool` | `bool` | `bool` |
| `date` | `date32[day]` | `date32[day]` | `date32[day]` | `date32[day]` | `date32[day]` | `date32[day]` | `date32[day]` | `date64[ms]` | `timestamp[us]` | `date32[day]` |
| `timestamp` | `timestamp[us]` | `timestamp[us]` | `timestamp[us]` | `timestamp[ms, tz=Europe/Berlin]` | `timestamp[ns]` | `timestamp[us]` | `timestamp[us]` | `timestamp[ms]` | `timestamp[us]` | `timestamp[us]` |

## What the table measures, and what OBSL delivers

Every row above is a measurement of a **driver**. That is not the same as what
a caller receives, because OBSL reconciles a result against the type the model
*declared* before anyone sees it. Six rows read alarming and are not.

**Postgres `TEXT` is left only for a NUMERIC without a width.** ADBC's
PostgreSQL driver returns every NUMERIC as
`arrow.opaque[storage_type=string, type_name=numeric]`, even a `numeric(18,2)`.
It does record the width Postgres reports, as field metadata
(`POSTGRESQL:typmod`). `ob_postgres` reads it, so a `numeric(18,2)` arrives as
`decimal128(18, 2)`, as on the other engines.

A NUMERIC with no width stays text: an unconstrained `numeric` column, or an
expression the SQL does not cast, like the `SUM` row above. OBSL's compiled SQL
casts every measure to its declared type, so this is rare. Where it happens and
the model declares a decimal, OBSL casts the text to that decimal. The text
holds every digit, so the cast is exact, or it fails and is reported.

From 2.27.0 to 3.3.0 every Postgres NUMERIC reached `format=arrow` clients as
text, while the same response's metadata said `decimal(18, 2)`. JSON and TSV
were exact, because `db_executor` parses the text to `Decimal` for rows. A
Parquet file written from the Arrow data held a string column. This page said
the text cost nothing; that was true only of JSON.

**Oracle `LOSSY` on `SUM` and `date`: declare a decimal column's width.** Oracle
describes an aggregate of a `NUMBER` as a `NUMBER` without a precision, which
python-oracledb reads as a double, as the `SUM` row shows. OBSL casts a query's
sum to the measure's declared type (`CAST(SUM(x) AS DECIMAL(18, 2))`), so it
arrives as a decimal. Two other aggregates are cast to the column's own width:
a `min`, `max` or other measure that returns its column's values, and the sums
each database returns for a [federated query](../guide/federation.md). For a
decimal column declared without `sqlPrecision` and `sqlScale` that width is
unknown, so they arrive as doubles: a federated sum of 1234567890123456.01 and
0.02 came back as 1234567890123456.00. Declare the width of every decimal column
on Oracle:

```yaml
Amount: {code: AMOUNT, abstractType: decimal, sqlPrecision: 18, sqlScale: 2}
```

**Oracle integers through a union: declare a wide column's `sqlPrecision`.**
Some queries are a `UNION ALL` in which one part has a value and another has a
`NULL` in its place: measures of two facts, raw rows of fields of two facts, and
a rollup whose measure is counted once per row of its own table. Oracle keeps a
`NUMBER`'s precision through such a union only when both parts have the same
`NUMBER(p)`. Otherwise the driver reads a double, and an ID such as
9007199254740993 came back as 9007199254740992. Where one part has a `NULL` in
an integer column's place, OBSL casts that column in every part to `NUMBER(p)`:
`p` is the number of integer digits the column declares (`sqlPrecision`, five
for `NUMBER(2, -3)`), or 19 when it declares none. A column that every part has
is not cast. A value with more digits than `p` raises ORA-01438 instead of
coming back rounded. A column of wider integers declares its width:

```yaml
Account Number: {code: ACCOUNT_NO, abstractType: int, sqlPrecision: 30}
```

Oracle has no type for a day alone: a `DATE` is a timestamp, which the driver
returns at midnight. OBSL reads it back as a date where the query makes it a
day (a dimension with a grain, a column declared a `date`), on every surface.

**ClickHouse `ZONED` on `timestamp` is intrinsic.** ClickHouse has no naive
`DateTime` - the type is an instant rendered against the server timezone. Every
OBSL surface reconciles it against the declared wall clock; see the Flight
alignment in `ob_flight/server_execution.py`.

**MySQL `LOSSY` on `boolean` and Dremio `FAMILY` on `date` are reconciled.**
MySQL has no boolean type, so a declared one arrives as `int64` `1`; Dremio
returns `date64[ms]` where the others give `date32[day]` (Oracle a timestamp, above). Both are still
true of the drivers, and neither reaches a caller: `service/result_schema.py`
casts them to the declared type on every surface.

```
MySQL, a dimension declared boolean
  driver returns      int64      1, 0
  REST returns        boolean    true, false
  pgwire advertises   OID 16     t, f
```

Reconciliation is an allowlist of exactly those cases, plus a Postgres NUMERIC
without a width under a declared decimal (above). It is not a general cast.
A `resultType` names a *family*, so an engine answering more precisely than the
declaration - a `decimal(38, 2)` behind a measure declared `float` - is not
drift and is left alone. Timestamps are excluded too: ClickHouse's zoned-for-
naive case needs the wall clock preserved value by value rather than converted.

## When reconciliation is refused

A declared boolean holding something other than `0`, `1` or `NULL` is not cast:
Arrow maps every nonzero to `true`, and asserting that a column holding `7` is
`true` invents content the model never claimed. The column keeps the engine's
type, the response *reports* that type rather than the declared one, and the
declaration is carried as a warning:

```json
{
  "code": "DECLARED_TYPE_NOT_APPLIED",
  "message": "Column 'Tier' was not reconciled to its declared type: declared boolean
              but the column holds values other than 0 and 1; left as int64"
}
```

A declared number, date, timestamp or boolean that arrives as text is reported
the same way, and logged by the server, whatever the cause:

```json
{
  "code": "DECLARED_TYPE_NOT_APPLIED",
  "message": "Column 'Units' was not reconciled to its declared type: declared int64
              but the column arrived as text (string)"
}
```

So `type` always describes the bytes beside it, and `warnings` tells you where
the model wanted otherwise.

## What CI asserts

Every type defect OBSL has actually shipped lived between the driver and the
caller, not in the driver - the cache codec typing a column from the values it
happened to hold (#410), the executor never importing pyarrow so no result
carried a schema at all (#412), the same reconciliation missing from one read
path at a time (#414), one cache entry meaning two different things
depending on which surface wrote it (#429), and `format=arrow` sending a
Postgres NUMERIC as text under metadata that called it a decimal (2.27.0 to
3.3.0) - and a driver-level probe is blind to all of them.

## What a cache entry holds

The blob is the driver's Arrow table, so a cached column has the type the
warehouse gave it: `timestamp[us]` stays `timestamp[us]`, `date32` stays
`date32`, `binary` stays `binary`. Serialisation to the JSON shapes below
happens on delivery, once, in the same function for a hit and a miss.

It was not always so. REST and pgwire used to encode their already-serialised
rows, storing an ISO `string` for a timestamp and base64 for binary, while
Flight stored its table verbatim - in the same shared key. So `format=arrow`
returned a `string` column under an envelope that called it a datetime, and
which types you got depended on which surface ran the query first.

So `tests/integration/test_type_fidelity.py` asserts through
`db_executor.execute_sql`, the path REST, pgwire and the CLI share, on DuckDB -
the one engine needing no credentials, and therefore the one every CI machine
can reach.

These checks compare what a client receives with what the response says. The CI
jobs among them run for a pull request into `main` that changes more than
documentation, and for every push to `main`:

| Check | Runs | What it asserts |
|---|---|---|
| `tests/integration/test_response_agrees_with_itself.py` | Every CI run, no database | On every REST delivery (JSON and Arrow, a miss and its cache hit), each column's data is the kind its own metadata names, or a warning names the column. The driver tables are built the way each engine's driver builds them. |
| CI job "live tests (Postgres)" | Pull requests into `main` and pushes to it | The Postgres live suite, on a Postgres container. |
| CI job "live tests (Oracle)" | Pull requests into `main` and pushes to it | Every Oracle vendor test, on an Oracle AI Database Free container. |
| CI jobs "live tests (SQL Server, ...)" | Pull requests into `main` and pushes to it | Every SQL Server vendor test, on a SQL Server 2022 container, once with each client. |
| `tests/integration/drift/vendor_exec/test_delivered_types_exec.py` | Live, all ten engines | REST's Arrow data and metadata, Flight's table and pgwire's OIDs, for a decimal, integer, float, date, boolean and string column. |

Two structural guards cover what those defects had in common, both of which
were one rule duplicated across surfaces: the Arrow-to-hint mapping is a single
function rather than one per surface (asserted by identity, in the Flight
driver's suite), and any code rebuilding a cached result must reconcile the
table and hand its findings to the response
(`tests/architecture/test_cached_hits_reconcile.py`).
