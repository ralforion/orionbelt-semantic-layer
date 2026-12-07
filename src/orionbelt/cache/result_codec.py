# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Arrow IPC + gzip codec for cached query results.

See ``design/PLAN_arrow_cache.md`` §3. The cache stores **only the row data** as
an **uncompressed** Arrow IPC *stream* (column names + inferred arrow types +
rows), then gzip-compresses the blob. Response metadata (compiled SQL, dialect,
explain block, warnings, timing, ``cached`` flag, …) is **not** cached — every
surface rebuilds it fresh per request from the compile result + model, so
per-request fields (``execution_time_ms``, ``cached``) are correct by
construction on a cache hit. The stored blob is a pure, self-describing Arrow
data stream readable with PyArrow alone.

Two deliberate choices, both measured in the plan:

- **Arrow buffers stay uncompressed** (no LZ4/ZSTD at the Arrow layer). There is
  no single Arrow-level codec every reader accepts — arrow-js lacks ZSTD by
  default, DuckDB lacks LZ4 — so compressing at the Arrow layer would break a
  universal byte passthrough. Compression moves to the blob layer instead (§4).
- **gzip at the blob level.** Whole-blob gzip sees cross-buffer redundancy
  (repeated dimension strings) that Arrow's independent per-buffer compression
  can't, so it lands *smaller* than Arrow-level zstd while staying universally
  decodable by every HTTP client (§5).
"""

from __future__ import annotations

import gzip
from typing import Any

# gzip level 3. Level 6 was the plan's balance point (§5), but on a large
# result it cost more than the query: measured on a 100k-row, 3-column result
# (2.3 MB of IPC), level 6 took 69.7 ms for 307 kB, level 3 13.7 ms for 313 kB
# and level 1 9.1 ms for 401 kB; on 6 columns (5.1 MB), 145.7 ms / 30.6 ms /
# 19.7 ms for 748 / 766 / 872 kB. Level 3 keeps the size within 2% at a fifth
# of the time, and the blob stays plain gzip over uncompressed IPC.
_GZIP_LEVEL = 3

# Bounded results (LIMIT-capped) serialize as a single record batch. Keep the
# chunk size well above 10k rows to avoid IPC batch-fragmentation overhead
# (§5: batch=10k → +0.1%, batch=100 → +10.4%).
_MAX_CHUNKSIZE = 100_000


def build_result_table(column_names: list[str], rows: list[list[Any]]) -> Any:
    """Build a pyarrow Table from result column names + list-of-lists rows.

    Rows are padded to the column arity and transposed into columns, and the
    types are **inferred from the values**, which is why this is the fallback
    rather than the path.

    Inference reads what happens to be present: an empty or all-null column
    comes back ``null``, and a ``decimal(18, 2)`` holding 1.50 and 2.25 comes
    back ``decimal128(3, 2)`` - a different width for a different filter, so a
    consumer that read the schema once was wrong about the next result. A
    driver's own table has none of those problems, so a caller that holds one
    uses :func:`encode_table`.

    What is left here is the case with no table to hold: a PEP 249 result from
    a driver with no Arrow, a process that never imported pyarrow, and the
    ``format_values`` Arrow response, where every cell is a display string by
    construction and there is no driver type left to preserve.
    """
    import pyarrow as pa

    if not column_names:
        return pa.table({})
    width = len(column_names)
    if rows:
        normalized = [list(r) + [None] * (width - len(r)) for r in rows]
        cols_data: list[list[Any]] = [
            [normalized[r][c] for r in range(len(normalized))] for c in range(width)
        ]
    else:
        cols_data = [[] for _ in column_names]

    arrays = [pa.array(col, from_pandas=False) for col in cols_data]
    return pa.Table.from_arrays(arrays, names=list(column_names))


def to_ipc_stream(table: Any) -> bytes:
    """Serialize a table as an **uncompressed** Arrow IPC stream.

    No Arrow-level buffer compression: the buffers stay raw so every reader
    (pyarrow, arrow-js, DuckDB, Rust, Go) can decode them; compression happens
    at the blob/transport layer instead (§4).
    """
    import pyarrow as pa
    import pyarrow.ipc as ipc

    sink = pa.BufferOutputStream()
    writer = ipc.new_stream(sink, table.schema)
    for batch in table.to_batches(max_chunksize=_MAX_CHUNKSIZE):
        writer.write_batch(batch)
    writer.close()
    raw: bytes = sink.getvalue().to_pybytes()
    return raw


def encode_data(column_names: list[str], rows: list[list[Any]]) -> bytes:
    """Serialize row data as a gzip'd Arrow IPC stream blob (data only).

    No response envelope is baked in — the blob is a pure Arrow data stream.
    Types are inferred from the values (see :func:`build_result_table`), so
    this is the fallback for a result with no Arrow table. A caller that holds
    one uses :func:`encode_table`, which keeps the warehouse's own types.
    """
    table = build_result_table(column_names, rows)
    return gzip.compress(to_ipc_stream(table), _GZIP_LEVEL)


def encode_table(table: Any) -> bytes:
    """Serialize a pyarrow ``Table`` as a gzip'd Arrow IPC blob, keeping its
    exact schema.

    Unlike :func:`encode_data` — which rebuilds the table from column names +
    Python rows and so *re-infers* Arrow types — this preserves the caller's
    original types. Use it when the caller already holds a fully-typed table
    (e.g. Flight, whose warehouse driver returns typed columns): re-inference
    would collapse an empty / all-null ``int64``/``string`` result to
    ``null``-typed columns, so a cache hit would stream a schema that no longer
    matches the fresh / advertised one. The byte format is identical to
    :func:`encode_data`'s, so :func:`decode_data` reads either.
    """
    return gzip.compress(to_ipc_stream(table), _GZIP_LEVEL)


def decode_data(payload: bytes) -> Any:
    """Decode a cached blob to the raw pyarrow ``Table`` (columnar data only).

    Shares the exact byte format :func:`encode_data` writes, so any reader
    (REST, pgwire, Flight) consumes an entry written by any writer. The envelope
    is reconstructed by the caller from the compile result, not from the blob.
    """
    import pyarrow as pa
    import pyarrow.ipc as ipc

    raw = gzip.decompress(payload)
    with ipc.open_stream(pa.BufferReader(raw)) as reader:
        return reader.read_all()


def decode_schema(payload: bytes) -> Any:
    """The schema of a cached blob, without decoding its rows.

    Reads the stream only as far as its schema message, so a caller that ships
    the blob as it is can still judge its column types.
    """
    import pyarrow as pa
    import pyarrow.ipc as ipc

    with ipc.open_stream(pa.input_stream(pa.py_buffer(payload), compression="gzip")) as reader:
        return reader.schema


def warm() -> None:
    """Warm the encode/decode path so the first real cache hit isn't slow.

    ``decode_data`` imports pyarrow lazily (the C-extension load alone is
    ~100-250ms), so the first cache *hit* pays that one-time cost inside the
    timed fetch and reports an inflated ``execution_time_ms`` (issue: first hit
    on a freshly-started Cloud Run instance shows hundreds of ms, every
    subsequent hit is single-digit). Running a tiny round-trip at startup loads
    pyarrow and warms the decode path off the request hot path. Best-effort: a
    failure here must never block startup.
    """
    encode_data(["_"], [[0]])
    decode_data(encode_data(["_"], [[0]]))
