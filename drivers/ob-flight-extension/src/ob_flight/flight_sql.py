# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Minimal Flight SQL protocol handling for DBeaver/JDBC compatibility.

DBeaver's Arrow Flight SQL JDBC driver sends protobuf-encoded commands
(CommandGetTables, CommandGetCatalogs, etc.) for schema browsing.
This module parses those commands and generates appropriate Arrow responses.
"""

from __future__ import annotations

import logging
from typing import Any

import pyarrow as pa

logger = logging.getLogger("ob_flight.flight_sql")

# Flight SQL command type URLs
CMD_GET_CATALOGS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetCatalogs"
CMD_GET_DB_SCHEMAS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetDbSchemas"
CMD_GET_TABLES = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetTables"
CMD_GET_TABLE_TYPES = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetTableTypes"
CMD_STATEMENT_QUERY = "type.googleapis.com/arrow.flight.protocol.sql.CommandStatementQuery"
CMD_GET_SQL_INFO = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetSqlInfo"
CMD_GET_XDBC_TYPE_INFO = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetXdbcTypeInfo"
CMD_GET_PRIMARY_KEYS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetPrimaryKeys"
CMD_GET_IMPORTED_KEYS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetImportedKeys"
CMD_GET_EXPORTED_KEYS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetExportedKeys"
CMD_GET_CROSS_REFERENCE = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetCrossReference"
CMD_GET_COLUMNS = "type.googleapis.com/arrow.flight.protocol.sql.CommandGetColumns"
CMD_PREPARED_STATEMENT_QUERY = (
    "type.googleapis.com/arrow.flight.protocol.sql.CommandPreparedStatementQuery"
)

# Flight SQL action types (used in do_action)
ACTION_CREATE_PREPARED_STATEMENT = "CreatePreparedStatement"
ACTION_CLOSE_PREPARED_STATEMENT = "ClosePreparedStatement"

# Standard Flight SQL schemas for catalog responses
# Nullability is part of the Flight SQL contract, not decoration: ADBC
# compares the stream's schema against the spec field-for-field and rejects
# the endpoint on a mismatch ("Invalid schema returned for ..."). JDBC is
# lenient here, which is why this went unnoticed until the ADBC conformance
# harness ran. Fields the spec marks NOT NULL must say so.
CATALOG_SCHEMA = pa.schema([pa.field("catalog_name", pa.utf8(), nullable=False)])

DB_SCHEMA_SCHEMA = pa.schema(
    [
        pa.field("catalog_name", pa.utf8()),
        pa.field("db_schema_name", pa.utf8(), nullable=False),
    ]
)

# ``CommandGetTables`` has two response shapes, chosen by the request's
# ``include_schema`` flag: four columns without it, five with the serialised
# table schema appended. It is not optional decoration - a client that asked
# for four columns and is handed five refuses the stream, which is how DuckDB's
# adbc_scanner failed to list tables while every other client worked.
TABLE_SCHEMA_FIELDS = [
    pa.field("catalog_name", pa.utf8()),
    pa.field("db_schema_name", pa.utf8()),
    pa.field("table_name", pa.utf8(), nullable=False),
    pa.field("table_type", pa.utf8(), nullable=False),
]

#: ``include_schema = false``, the Flight SQL default.
TABLE_SCHEMA_NO_SCHEMA = pa.schema(TABLE_SCHEMA_FIELDS)

#: ``include_schema = true``.
TABLE_SCHEMA = pa.schema(
    [*TABLE_SCHEMA_FIELDS, pa.field("table_schema", pa.binary(), nullable=False)]
)


def tables_response_schema(include_schema: bool) -> pa.Schema:
    """The ``CommandGetTables`` response schema for a request's flag."""
    return TABLE_SCHEMA if include_schema else TABLE_SCHEMA_NO_SCHEMA


TABLE_TYPES_SCHEMA = pa.schema([pa.field("table_type", pa.utf8(), nullable=False)])

# CommandGetPrimaryKeys — six columns. Distinct from the foreign-key shape
# below; only GetPrimaryKeys uses it.
PRIMARY_KEYS_SCHEMA = pa.schema(
    [
        pa.field("catalog_name", pa.utf8()),
        pa.field("db_schema_name", pa.utf8()),
        pa.field("table_name", pa.utf8(), nullable=False),
        pa.field("column_name", pa.utf8(), nullable=False),
        pa.field("key_name", pa.utf8()),
        pa.field("key_sequence", pa.int32(), nullable=False),
    ]
)

# CommandGetColumns response shape. JDBC clients call this to populate the
# column picker without executing a query. See PLAN_flight_natural_sql.md §3.5.
COLUMNS_SCHEMA = pa.schema(
    [
        pa.field("catalog_name", pa.utf8()),
        pa.field("db_schema_name", pa.utf8()),
        pa.field("table_name", pa.utf8()),
        pa.field("column_name", pa.utf8()),
        pa.field("data_type", pa.utf8()),
        pa.field("type_name", pa.utf8()),
        pa.field("column_size", pa.int32()),
        pa.field("is_nullable", pa.utf8()),
        pa.field("ordinal_position", pa.int32()),
    ]
)

# Shared by CommandGetImportedKeys, CommandGetExportedKeys **and**
# CommandGetCrossReference — FlightSql.proto defines one schema for all
# three. Named for the relationship, not for one of its commands: calling
# it IMPORTED_KEYS_SCHEMA is what led two of the three to be answered with
# the six-column primary-key shape instead.
FOREIGN_KEYS_SCHEMA = pa.schema(
    [
        pa.field("pk_catalog_name", pa.utf8()),
        pa.field("pk_db_schema_name", pa.utf8()),
        pa.field("pk_table_name", pa.utf8(), nullable=False),
        pa.field("pk_column_name", pa.utf8(), nullable=False),
        pa.field("fk_catalog_name", pa.utf8()),
        pa.field("fk_db_schema_name", pa.utf8()),
        pa.field("fk_table_name", pa.utf8(), nullable=False),
        pa.field("fk_column_name", pa.utf8(), nullable=False),
        pa.field("key_sequence", pa.int32(), nullable=False),
        pa.field("fk_key_name", pa.utf8()),
        pa.field("pk_key_name", pa.utf8()),
        pa.field("update_rule", pa.uint8(), nullable=False),
        pa.field("delete_rule", pa.uint8(), nullable=False),
    ]
)

# SqlInfo response schema
SQL_INFO_SCHEMA = pa.schema(
    [
        pa.field("info_name", pa.uint32()),
        pa.field(
            "value",
            pa.dense_union(
                [
                    pa.field("string_value", pa.utf8()),
                    pa.field("bool_value", pa.bool_()),
                    pa.field("bigint_value", pa.int64()),
                    pa.field("int32_bitmask", pa.int32()),
                    pa.field("string_list", pa.list_(pa.utf8())),
                    pa.field("int32_to_int32_list_map", pa.map_(pa.int32(), pa.list_(pa.int32()))),
                ]
            ),
        ),
    ]
)

# Standard SqlInfo enum codes from Flight SQL spec (FlightSql.proto).
# DBeaver reads these on connect to populate Server / Driver / Read-only fields.
_SQL_INFO_FLIGHT_SQL_SERVER_NAME = 0
_SQL_INFO_FLIGHT_SQL_SERVER_VERSION = 1
_SQL_INFO_FLIGHT_SQL_SERVER_ARROW_VERSION = 2
_SQL_INFO_FLIGHT_SQL_SERVER_READ_ONLY = 3


def build_sql_info_table(server_version: str, arrow_version: str = "") -> pa.Table:
    """Build the response for ``CommandGetSqlInfo``.

    Without this, JDBC clients (DBeaver, Tableau Flight) show ``?`` for the
    server name. We return the 4 standard entries; the spec defines many
    more (SQL keywords, identifier quoting rules, etc.) but BI tools fall
    back to sensible defaults when an info code is missing.
    """
    if not arrow_version:
        arrow_version = pa.__version__

    # Four entries: server_name, server_version, arrow_version (strings),
    # plus read_only=True (bool). Type code 0 = string_value, 1 = bool_value.
    info_names = pa.array(
        [
            _SQL_INFO_FLIGHT_SQL_SERVER_NAME,
            _SQL_INFO_FLIGHT_SQL_SERVER_VERSION,
            _SQL_INFO_FLIGHT_SQL_SERVER_ARROW_VERSION,
            _SQL_INFO_FLIGHT_SQL_SERVER_READ_ONLY,
        ],
        type=pa.uint32(),
    )
    type_codes = pa.array([0, 0, 0, 1], type=pa.int8())
    offsets = pa.array([0, 1, 2, 0], type=pa.int32())
    strings = pa.array(
        ["OrionBelt Semantic Layer", server_version, arrow_version],
        type=pa.utf8(),
    )
    bools = pa.array([True], type=pa.bool_())
    value = pa.UnionArray.from_dense(
        type_codes,
        offsets,
        [
            strings,
            bools,
            pa.array([], type=pa.int64()),
            pa.array([], type=pa.int32()),
            pa.array([], type=pa.list_(pa.utf8())),
            pa.array([], type=pa.map_(pa.int32(), pa.list_(pa.int32()))),
        ],
        field_names=[
            "string_value",
            "bool_value",
            "bigint_value",
            "int32_bitmask",
            "string_list",
            "int32_to_int32_list_map",
        ],
    )
    return pa.Table.from_arrays([info_names, value], names=["info_name", "value"])


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    """Read a protobuf varint, return (value, new_offset)."""
    result = 0
    shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            break
        shift += 7
    return result, offset


def parse_any(data: bytes) -> tuple[str, bytes] | None:
    """Parse a protobuf Any message, return (type_url, value) or None.

    The protobuf Any wire format:
      field 1 (tag 0x0a) = type_url (string, length-delimited)
      field 2 (tag 0x12) = value (bytes, length-delimited)
    """
    try:
        type_url = ""
        value = b""
        offset = 0
        while offset < len(data):
            # Read tag
            tag, offset = _read_varint(data, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07

            if wire_type == 2:  # length-delimited
                length, offset = _read_varint(data, offset)
                field_data = data[offset : offset + length]
                offset += length
                if field_number == 1:
                    type_url = field_data.decode("utf-8")
                elif field_number == 2:
                    value = field_data
            elif wire_type == 0:  # varint — skip
                _, offset = _read_varint(data, offset)
            else:
                return None  # unexpected wire type

        if type_url:
            return type_url, value
    except Exception:
        pass
    return None


def parse_statement_query(value: bytes) -> str | None:
    """Extract the SQL query string from a CommandStatementQuery protobuf.

    CommandStatementQuery: field 1 = query (string).
    """
    try:
        offset = 0
        while offset < len(value):
            tag, offset = _read_varint(value, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07

            if wire_type == 2:  # length-delimited
                length, offset = _read_varint(value, offset)
                field_data = value[offset : offset + length]
                offset += length
                if field_number == 1:
                    return field_data.decode("utf-8")
            elif wire_type == 0:  # varint — skip
                _, offset = _read_varint(value, offset)
            else:
                break
    except Exception:
        pass
    return None


def parse_table_filter(value: bytes) -> str | None:
    """Extract the ``table_name_filter_pattern`` (field 3) from a Flight SQL
    ``CommandGetTables`` / ``CommandGetColumns`` protobuf body.

    Both messages share the field numbering for the catalog/schema/table
    filter pattern:

    * 1 = catalog (string)
    * 2 = db_schema_filter_pattern (string)
    * 3 = table_name_filter_pattern (string)
    * 4 = column_name_filter_pattern (string) [GetColumns only]
    * 5 = include_schema (bool) / table_types (repeated string) [varies]

    Returns the raw filter string (e.g. ``"_measures"``) or ``None`` when
    no filter is set. The caller is responsible for interpreting SQL
    wildcards (``%`` matches anything, ``_`` matches one char) — we only
    extract the literal.
    """
    return _parse_filter_field(value, target_field=3)


def parse_catalog_filter(value: bytes) -> str | None:
    """Extract the ``catalog`` protobuf field (1) from a Flight SQL
    ``CommandGetTables`` / ``CommandGetColumns`` body.

    Under v2.5.0's catalog layout there is exactly one catalog,
    ``orionbelt``, so the filter is informational rather than
    model-selecting — model resolution moves to
    :func:`parse_db_schema_filter`. Kept for legacy gRPC routing
    paths that still emit ``catalog=<model>``.
    """
    return _parse_filter_field(value, target_field=1)


def parse_db_schema_filter(value: bytes) -> str | None:
    """Extract the ``db_schema_filter_pattern`` protobuf field (2) from a
    Flight SQL ``CommandGetTables`` / ``CommandGetColumns`` body.

    v2.5.0 layout: ``catalog=orionbelt``, ``db_schema=<model_name>``,
    ``table=model``. The schema filter is what BI clients send to
    scope GetTables / GetColumns to a single model — DBeaver's
    schema-tree expand sends one filter per node.
    """
    return _parse_filter_field(value, target_field=2)


def parse_include_schema(value: bytes) -> bool:
    """Extract ``include_schema`` (field 5, a bool) from a ``CommandGetTables``.

    Absent means false, which is the protobuf default and what most clients
    send. Answering with the five-column shape regardless is what made
    ``adbc_tables`` fail on DuckDB: the driver compares the streamed schema
    against the four columns it asked for and rejects the endpoint.
    """
    try:
        offset = 0
        while offset < len(value):
            tag, offset = _read_varint(value, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 0:  # varint (bool / int)
                parsed, offset = _read_varint(value, offset)
                if field_number == 5:
                    return bool(parsed)
            elif wire_type == 2:  # length-delimited (string / bytes)
                length, offset = _read_varint(value, offset)
                offset += length
            else:
                break
    except Exception:
        pass
    return False


def _parse_filter_field(value: bytes, *, target_field: int) -> str | None:
    """Scan a Flight SQL command body for one length-delimited string field."""
    try:
        offset = 0
        while offset < len(value):
            tag, offset = _read_varint(value, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 2:  # length-delimited (string / bytes)
                length, offset = _read_varint(value, offset)
                field_data = value[offset : offset + length]
                offset += length
                if field_number == target_field:
                    return field_data.decode("utf-8")
            elif wire_type == 0:
                _, offset = _read_varint(value, offset)
            else:
                break
    except Exception:
        pass
    return None


def matches_filter(table_name: str, pattern: str | None) -> bool:
    """Apply a Flight SQL filter pattern to a table name.

    ``%`` matches any run of characters; ``_`` matches exactly one. A
    ``None`` pattern matches everything (no filter set). Empty pattern
    matches only the empty string per spec, but we treat it as "no
    filter" since BI tools sometimes send an empty placeholder.
    """
    if not pattern:
        return True
    import re

    # Substitute SQL wildcards with placeholders that survive re.escape,
    # escape the rest, then swap the placeholders for their regex form.
    # (re.escape doesn't escape % or _, so replacing on the raw escaped
    # output wouldn't find them.)
    PCT, UND = "\x00P\x00", "\x00U\x00"
    safe = pattern.replace("%", PCT).replace("_", UND)
    regex = "^" + re.escape(safe).replace(re.escape(PCT), ".*").replace(re.escape(UND), ".") + "$"
    return re.match(regex, table_name) is not None


def is_flight_sql_command(data: bytes) -> bool:
    """Check if raw bytes are a Flight SQL protobuf command."""
    result = parse_any(data)
    if result is None:
        return False
    type_url, _ = result
    return "arrow.flight.protocol.sql" in type_url


def build_catalogs_table(model_names: list[str] | None = None) -> pa.Table:
    """Build response for CommandGetCatalogs.

    v2.5.0 layout exposes a single ``orionbelt`` catalog regardless of
    how many models are loaded — models surface as schemas, not as
    catalogs (see :func:`build_db_schemas_table`). This matches the
    pgwire layout (``database=orionbelt``, ``schema=<model>``,
    ``table=model``) so the same probing SQL is portable across
    wires and BI tools see one consistent shape.

    The ``model_names`` argument is accepted but ignored — kept in the
    signature so the existing call site
    (``build_catalogs_table(self._list_available_model_names())``)
    continues to compile without churn.
    """
    del model_names
    return pa.table({"catalog_name": ["orionbelt"]}, schema=CATALOG_SCHEMA)


def build_db_schemas_table(model_names: list[str] | None = None) -> pa.Table:
    """Build response for CommandGetDbSchemas.

    v2.5.0 layout: one row per loaded model, all under the
    ``orionbelt`` catalog. The schema name IS the model name — that's
    what BI tools display in their schema dropdown and what the
    ``db_schema_filter`` on subsequent GetTables / GetColumns calls
    selects on.
    """
    schemas = list(model_names) if model_names else ["test"]
    return pa.table(
        {
            "catalog_name": ["orionbelt"] * len(schemas),
            "db_schema_name": schemas,
        },
        schema=DB_SCHEMA_SCHEMA,
    )


def build_tables_table(
    model: Any,
    *,
    expose_data_objects: bool = False,
    table_filter: str | None = None,
    include_schema: bool = True,
) -> pa.Table:
    """Build response for CommandGetTables from the semantic model.

    Lists the semantic virtual table first (the canonical query surface)
    plus ``_dimensions / _measures / _metrics`` metadata views. Data
    objects are intentionally hidden in v2.4.0+ — they're not queryable.
    The ``expose_data_objects`` kwarg is preserved for introspection
    tooling but no shipped surface enables it. See
    ``design/PLAN_flight_natural_sql.md`` §3.5.
    """
    from ob_flight.catalog import (
        LABEL_VIEW_NAMES,
        METADATA_VIEW_NAMES,
        model_to_virtual_table_schema,
        object_to_schema,
        virtual_view_schema,
    )

    names: list[str] = []
    catalogs: list[str] = []
    schemas: list[str] = []
    types: list[str] = []
    table_schemas: list[bytes] = []

    has_objects = hasattr(model, "data_objects") and model.data_objects
    # v2.5.0 catalog layout: catalog=orionbelt, db_schema=<model_name>,
    # table=model. Mirrors pgwire so the same SQL probes work on both
    # wires. ``_ob_model_id`` is stamped by ``_stamp_model`` and IS the
    # schema name BI clients see in their tree.
    schema_name = getattr(model, "_ob_model_id", None) or "test"

    def _emit(name: str, kind: str, schema: pa.Schema) -> None:
        if not matches_filter(name, table_filter):
            return
        names.append(name)
        catalogs.append("orionbelt")
        schemas.append(schema_name)
        types.append(kind)
        table_schemas.append(schema.serialize().to_pybytes())

    # Semantic virtual table — exposed as literal ``"model"`` so BI
    # tools see ``orionbelt.<model_name>.model`` (matching pgwire's
    # CREATE TABLE inside each model schema). The historical
    # ``model_virtual_table_name(model)`` form is preserved as a query
    # alias inside the SQL classifier — both
    # ``FROM <model_name>`` and ``FROM model`` resolve to the same
    # semantic surface.
    if has_objects:
        vt_schema = model_to_virtual_table_schema(model)
        if len(vt_schema) > 0:
            _emit("model", "TABLE", vt_schema)
        # A table per perspective, of its members.
        for perspective in getattr(model, "perspectives", {}):
            perspective_schema = model_to_virtual_table_schema(model, perspective)
            if len(perspective_schema) > 0:
                _emit(perspective, "TABLE", perspective_schema)

    # Data-object tables — only exposed when an internal caller passes
    # expose_data_objects=True (none do in v2.4.0+). Preserved for tooling.
    if expose_data_objects and has_objects:
        for obj_name, obj in model.data_objects.items():
            label = getattr(obj, "label", obj_name) or obj_name
            _emit(label, "TABLE", object_to_schema(obj))

    # Per-category label views (_dimensions / _measures / _metrics) —
    # one column per dim/measure/metric label so BI tool pickers split by
    # kind. Queries route to semantic mode (compile via the model VT).
    for vt_name in LABEL_VIEW_NAMES:
        view_schema = virtual_view_schema(model, vt_name)
        if len(view_schema) > 0:
            _emit(vt_name, "VIEW", view_schema)

    # Metadata views (_dimensions_metadata / …) — fixed introspection
    # schema (name / data_object / type / …). Always advertised.
    for vt_name in METADATA_VIEW_NAMES:
        _emit(vt_name, "VIEW", virtual_view_schema(model, vt_name))

    columns: dict[str, Any] = {
        "catalog_name": catalogs,
        "db_schema_name": schemas,
        "table_name": names,
        "table_type": types,
    }
    if include_schema:
        columns["table_schema"] = table_schemas
    return pa.table(columns, schema=tables_response_schema(include_schema))


def build_table_types_table() -> pa.Table:
    """Build response for CommandGetTableTypes."""
    return pa.table({"table_type": ["TABLE", "VIEW"]}, schema=TABLE_TYPES_SCHEMA)


def _arrow_type_to_jdbc_name(arrow_type: pa.DataType) -> str:
    """Map an Arrow DataType to a JDBC-friendly type name."""
    if pa.types.is_integer(arrow_type):
        return "BIGINT"
    if pa.types.is_floating(arrow_type):
        return "DOUBLE"
    if pa.types.is_boolean(arrow_type):
        return "BOOLEAN"
    if pa.types.is_date(arrow_type):
        return "DATE"
    if pa.types.is_timestamp(arrow_type):
        return "TIMESTAMP"
    return "VARCHAR"


def build_columns_table(
    model: Any,
    *,
    expose_data_objects: bool = False,
    table_filter: str | None = None,
) -> pa.Table:
    """Build response for CommandGetColumns.

    Emits one row per column of every advertised virtual table: the
    semantic virtual table (dims+measures+metrics) and the three
    metadata views (``_dimensions``, ``_measures``, ``_metrics``).
    Without the metadata-view rows, JDBC clients (DBeaver) fall back
    to listing the semantic table's columns under each view, which
    leads to dimensions appearing inside ``_measures`` etc.
    Physical data-object columns are emitted only when
    ``expose_data_objects=True`` (no shipped surface enables it).
    See ``design/PLAN_flight_natural_sql.md`` §3.5.
    """
    from ob_flight.catalog import (
        LABEL_VIEW_NAMES,
        METADATA_VIEW_NAMES,
        model_to_virtual_table_schema,
        object_to_schema,
        virtual_view_schema,
    )

    rows: list[tuple[str, str, str, str, str, str, int, str, int]] = []
    # v2.5.0 catalog layout: catalog=orionbelt, db_schema=<model_name>,
    # table=model (data) + the metadata view names. See
    # ``build_tables_table`` for the matching shape.
    schema_name = getattr(model, "_ob_model_id", None) or "test"

    def _emit_schema(table_name: str, schema: pa.Schema) -> None:
        if not matches_filter(table_name, table_filter):
            return
        for i, field_ in enumerate(schema, start=1):
            jdbc_name = _arrow_type_to_jdbc_name(field_.type)
            rows.append(
                (
                    "orionbelt",
                    schema_name,
                    table_name,
                    field_.name,
                    jdbc_name,
                    jdbc_name,
                    0,
                    "YES",
                    i,
                )
            )

    if hasattr(model, "data_objects") and model.data_objects:
        _emit_schema("model", model_to_virtual_table_schema(model))
        for perspective in getattr(model, "perspectives", {}):
            _emit_schema(perspective, model_to_virtual_table_schema(model, perspective))

        if expose_data_objects:
            for obj_name, obj in model.data_objects.items():
                label = getattr(obj, "label", obj_name) or obj_name
                _emit_schema(label, object_to_schema(obj))

    # Per-category label views: one column per dim/measure/metric label
    # for BI tool pickers.
    for vt_name in LABEL_VIEW_NAMES:
        view_schema = virtual_view_schema(model, vt_name)
        if len(view_schema) > 0:
            _emit_schema(vt_name, view_schema)

    # Metadata views: fixed introspection schema (name / data_object / …).
    for vt_name in METADATA_VIEW_NAMES:
        _emit_schema(vt_name, virtual_view_schema(model, vt_name))

    if rows:
        columns = list(zip(*rows, strict=True))
        return pa.table(
            {
                "catalog_name": list(columns[0]),
                "db_schema_name": list(columns[1]),
                "table_name": list(columns[2]),
                "column_name": list(columns[3]),
                "data_type": list(columns[4]),
                "type_name": list(columns[5]),
                "column_size": list(columns[6]),
                "is_nullable": list(columns[7]),
                "ordinal_position": list(columns[8]),
            },
            schema=COLUMNS_SCHEMA,
        )
    return pa.table(
        {f.name: pa.array([], type=f.type) for f in COLUMNS_SCHEMA},
        schema=COLUMNS_SCHEMA,
    )


def build_empty_keys_table() -> pa.Table:
    """Build empty response for GetPrimaryKeys."""
    return pa.table(
        {f.name: pa.array([], type=f.type) for f in PRIMARY_KEYS_SCHEMA},
        schema=PRIMARY_KEYS_SCHEMA,
    )


def build_empty_foreign_keys_table() -> pa.Table:
    """Build empty response for GetImportedKeys / GetExportedKeys / GetCrossReference."""
    return pa.table(
        {f.name: pa.array([], type=f.type) for f in FOREIGN_KEYS_SCHEMA},
        schema=FOREIGN_KEYS_SCHEMA,
    )


def parse_create_prepared_statement(body: bytes) -> str | None:
    """Extract the SQL query from a CreatePreparedStatement action body.

    The body may be either:
    - A protobuf Any wrapping ActionCreatePreparedStatementRequest
    - A raw ActionCreatePreparedStatementRequest (field 1 = query string)
    """
    # Try as protobuf Any first
    parsed = parse_any(body)
    if parsed is not None:
        type_url, value = parsed
        if "ActionCreatePreparedStatementRequest" in type_url:
            return parse_statement_query(value)  # field 1 = query
        # If it's some other Any, try the value
        return parse_statement_query(value)

    # Try as raw ActionCreatePreparedStatementRequest
    return parse_statement_query(body)


def parse_prepared_statement_handle(data: bytes) -> bytes | None:
    """Extract the prepared_statement_handle from CommandPreparedStatementQuery.

    CommandPreparedStatementQuery: field 1 = prepared_statement_handle (bytes).
    """
    try:
        offset = 0
        while offset < len(data):
            tag, offset = _read_varint(data, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07

            if wire_type == 2:  # length-delimited
                length, offset = _read_varint(data, offset)
                field_data = data[offset : offset + length]
                offset += length
                if field_number == 1:
                    return field_data
            elif wire_type == 0:  # varint — skip
                _, offset = _read_varint(data, offset)
            else:
                break
    except Exception:
        pass
    return None


def _encode_varint(value: int) -> bytes:
    """Encode an integer as a protobuf varint."""
    parts = []
    while value > 0x7F:
        parts.append((value & 0x7F) | 0x80)
        value >>= 7
    parts.append(value & 0x7F)
    return bytes(parts)


def _encode_length_delimited(field_number: int, data: bytes) -> bytes:
    """Encode a protobuf length-delimited field."""
    tag = (field_number << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(data)) + data


_ACTION_CREATE_PREPARED_STATEMENT_RESULT_TYPE_URL = (
    "type.googleapis.com/arrow.flight.protocol.sql.ActionCreatePreparedStatementResult"
)


def build_prepared_statement_result(
    handle: bytes, schema: pa.Schema, parameter_schema: pa.Schema | None = None
) -> bytes:
    """Build an ActionCreatePreparedStatementResult wrapped in a protobuf Any.

    The JDBC client parses the do_action result as a protobuf Any message,
    so we must wrap the inner message with the correct type_url.

    Inner message fields: 1=prepared_statement_handle, 2=dataset_schema, 3=parameter_schema
    """
    # Serialize the Arrow schema as IPC Schema message for field 2
    schema_bytes = schema.serialize().to_pybytes()
    # Field 3 is how a client learns what to bind. An empty one is the
    # protocol's "unknown", which is what this sent before OBSL could answer:
    # the column a placeholder is compared against has a declared type, so a
    # semantic layer does not have to infer one.
    param_bytes = parameter_schema.serialize().to_pybytes() if parameter_schema is not None else b""

    # Build inner ActionCreatePreparedStatementResult
    inner = b""
    inner += _encode_length_delimited(1, handle)  # handle
    inner += _encode_length_delimited(2, schema_bytes)  # dataset_schema
    inner += _encode_length_delimited(3, param_bytes)  # parameter_schema

    # Wrap in protobuf Any: field 1 = type_url (string), field 2 = value (bytes)
    any_msg = b""
    any_msg += _encode_length_delimited(
        1, _ACTION_CREATE_PREPARED_STATEMENT_RESULT_TYPE_URL.encode("utf-8")
    )
    any_msg += _encode_length_delimited(2, inner)
    return any_msg
