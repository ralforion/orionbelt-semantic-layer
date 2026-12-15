# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Query / model handlers for the Gradio UI.

These are the Gradio callback bodies: compile/execute/validate against the
REST API, the explain-YAML builder, ACR composable highlighting, and the
query-editor insertion helpers. They depend on the HTTP client helpers in
``orionbelt.ui.api_client`` and the rendering helpers in
``orionbelt.ui.rendering`` (imported directly to avoid importing ``app``).
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import gradio as gr
import httpx
import yaml

# Number / locale formatting lives in service.value_formatting so the API
# can apply identical rules when ``format_values`` is requested.
from orionbelt.service.value_formatting import format_number as _format_number
from orionbelt.ui.api_client import (
    _API_HEADERS,
    _DEFAULT_API_URL,
    _ensure_session_and_model,
    _fetch_settings,
    _format_api_errors,
    _model_request,
    _ModelValidationError,
    _session_gone,
)
from orionbelt.ui.rendering import _format_sql


def _build_explain_yaml(data: dict[str, Any]) -> str:
    """Build a human-readable YAML string from the compile response."""
    explain: dict[str, Any] = {}

    # Resolved info
    resolved = data.get("resolved")
    if resolved:
        explain["resolved"] = {}
        if resolved.get("fact_tables"):
            explain["resolved"]["fact_tables"] = resolved["fact_tables"]
        if resolved.get("dimensions"):
            explain["resolved"]["dimensions"] = resolved["dimensions"]
        if resolved.get("measures"):
            explain["resolved"]["measures"] = resolved["measures"]

    # Query plan explanation
    plan = data.get("explain")
    if plan:
        explain["plan"] = {}
        explain["plan"]["planner"] = plan.get("planner", "")
        explain["plan"]["planner_reason"] = plan.get("planner_reason", "")
        explain["plan"]["base_object"] = plan.get("base_object", "")
        explain["plan"]["base_object_reason"] = plan.get("base_object_reason", "")
        if plan.get("joins"):
            explain["plan"]["joins"] = [
                {
                    "from": j["from_object"],
                    "to": j["to_object"],
                    "columns": j.get("join_columns", []),
                    "reason": j.get("reason", ""),
                }
                for j in plan["joins"]
            ]
        if plan.get("where_filter_count"):
            explain["plan"]["where_filters"] = plan["where_filter_count"]
        if plan.get("having_filter_count"):
            explain["plan"]["having_filters"] = plan["having_filter_count"]
        if plan.get("has_totals"):
            explain["plan"]["has_totals"] = True
        if plan.get("cfl_legs"):
            explain["plan"]["cfl_legs"] = [
                {
                    "measure_source": leg["measure_source"],
                    "common_root": leg["common_root"],
                    "reason": leg.get("reason", ""),
                    "measures": leg.get("measures", []),
                    "joins": leg.get("joins", []),
                }
                for leg in plan["cfl_legs"]
            ]

    # Validation
    validation: dict[str, Any] = {}
    if not data.get("sql_valid", True):
        validation["sql_valid"] = False
    warnings = data.get("warnings", [])
    if warnings:
        validation["warnings"] = warnings
    if validation:
        explain["validation"] = validation

    if not explain:
        return ""
    return yaml.dump(explain, default_flow_style=False, sort_keys=False, allow_unicode=True)


def compile_sql(
    model_yaml: str,
    query_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[str, str, dict[str, str] | None, dict[str, str] | None]:
    """Compile SQL by calling the OrionBelt REST API.

    Returns ``(sql_output, explain_yaml, updated_session_state, updated_model_state)``.
    """
    try:
        client, session_id, model_id, session_state, model_state = _ensure_session_and_model(
            model_yaml, api_url, session_state, model_state
        )

        # Parse query YAML
        try:
            query_dict = yaml.safe_load(query_yaml)
        except yaml.YAMLError as exc:
            return f"Error: Invalid query YAML\n{exc}", "", session_state, model_state

        if not isinstance(query_dict, dict):
            return (
                "Error: Query YAML must be a mapping (dict), not a scalar or list",
                "",
                session_state,
                model_state,
            )

        # Auto-unwrap if user included a top-level "query:" key
        if "query" in query_dict and "select" not in query_dict:
            query_dict = query_dict["query"]

        # Compile query
        resp = client.post(
            f"/v1/sessions/{session_id}/query/sql",
            json={"model_id": model_id, "query": query_dict, "dialect": dialect},
        )
        if _session_gone(resp):
            client, session_id, model_id, session_state, model_state = _ensure_session_and_model(
                model_yaml, api_url, None, None
            )
            resp = client.post(
                f"/v1/sessions/{session_id}/query/sql",
                json={"model_id": model_id, "query": query_dict, "dialect": dialect},
            )
        if resp.status_code in (400, 422):
            detail = resp.json().get("detail", resp.text)
            return (
                f"Error: Query compilation failed\n{_format_api_errors(detail)}",
                "",
                session_state,
                model_state,
            )
        resp.raise_for_status()
        data = resp.json()
        sql: str = data["sql"]
        formatted = _format_sql(sql)
        explain_yaml = _build_explain_yaml(data)

        # Surface validation state and warnings above the SQL output
        warnings: list[str] = data.get("warnings", [])
        sql_valid: bool = data.get("sql_valid", True)
        header_lines: list[str] = []
        if not sql_valid:
            header_lines.append("-- WARNING: SQL validation failed")
        for w in warnings:
            header_lines.append(f"-- WARNING: {w}")
        if header_lines:
            header_lines.append("")  # blank line before SQL
            return (
                "\n".join(header_lines) + "\n" + formatted,
                explain_yaml,
                session_state,
                model_state,
            )
        return formatted, explain_yaml, session_state, model_state

    except _ModelValidationError as exc:
        return (
            f"Error: Model validation failed\n{_format_api_errors(exc.detail)}",
            "",
            exc.session_state,
            exc.model_state,
        )
    except httpx.ConnectError:
        api = api_url.rstrip("/") if api_url else _DEFAULT_API_URL
        return (
            f"Error: Cannot connect to API at {api}\n"
            "Make sure the server is running: uv run orionbelt-api",
            "",
            session_state,
            model_state,
        )
    except httpx.HTTPStatusError as exc:
        return (
            f"Error: HTTP {exc.response.status_code}\n{exc.response.text}",
            "",
            session_state,
            model_state,
        )
    except Exception as exc:
        return f"Error: {exc}", "", session_state, model_state


# Interactive results: clicking a dimension value injects an equality filter into
# the query YAML (reflected in the editor, recompiled to SQL on the follow-on
# execute). Loop-safe: rewriting ``query_input`` fires no execute (it has only a
# ``.blur`` handler); the entry points (cell select, chip click) are user-only.
_FILTER_EQ_OP = "equals"
_FILTER_NULL_OP = "notset"  # OBML "IS NULL" — used when clicking a null dimension cell
# Ops the click-to-filter UI owns: equality on a value, or IS NULL on a null cell.
# Clear/toggle only touch these, leaving query-defined filters (other ops) intact.
_CLICK_FILTER_OPS = frozenset({_FILTER_EQ_OP, _FILTER_NULL_OP})


def _query_node(root: object) -> dict[str, Any] | None:
    """Return the QueryObject mapping from a parsed editor doc (unwrapping a
    top-level ``query:`` wrapper), or ``None`` if it isn't a mapping."""
    if not isinstance(root, dict):
        return None
    node = root["query"] if ("query" in root and "select" not in root) else root
    return node if isinstance(node, dict) else None


def apply_cell_filter(evt: gr.EventData, query_yaml: str, table: object) -> str:
    """Click a cell -> inject an equality filter into the query YAML.

    A **dimension** cell adds to ``where``; a **measure/metric** cell adds to
    ``having`` (it references the aggregate by alias). A **null** dimension cell
    adds an ``IS NULL`` filter (``op: notset``); a null measure/metric cell is
    inert (filtering a null aggregate is meaningless). Additive across columns,
    click the same value to toggle it off, and query-defined filters (ops other
    than ``equals``/``notset``) are preserved. Returns the rewritten YAML so the
    editor reflects it and it recompiles to SQL on the follow-on execute. The
    ``#`` column is inert.

    Takes the base ``gr.EventData`` (not ``gr.SelectData``) on purpose: Gradio's
    ``SelectData.__init__`` does ``data["value"]`` and raises ``KeyError`` on the
    value-less select events the Dataframe emits (first-click "arm" / deselect /
    re-render), which crashed the whole click and made filtering need a 2nd click.
    We read the raw payload defensively and ignore events without a value.
    """
    import html as html_mod
    from io import StringIO

    import pandas as pd
    from ruamel.yaml import YAML

    data = getattr(evt, "_data", None) or {}
    idx = data.get("index")
    value = data.get("value")
    col_i = idx[1] if isinstance(idx, (list, tuple)) and len(idx) == 2 else None
    # A real cell click carries the ``value`` key (even for a null cell, where it
    # is ``None``); Gradio's value-less "arm"/deselect/lasso events omit the key
    # entirely. Gate on presence so a genuine null-cell click acts on the first
    # click without reviving the old 2nd-click bug.
    if (
        "value" not in data
        or col_i is None
        or not isinstance(table, pd.DataFrame)
        or not (0 <= col_i < len(table.columns))
    ):
        return query_yaml
    col_name = str(table.columns[col_i])
    if col_name == "#":
        return query_yaml

    yaml_rt = YAML()
    try:
        root = yaml_rt.load(query_yaml)
    except Exception:
        return query_yaml
    node = _query_node(root)
    if node is None:
        return query_yaml
    select = node.get("select") or {}
    dims = list(select.get("dimensions") or [])
    aggs = list(select.get("measures") or []) + list(select.get("metrics") or [])
    # A dimension filters via WHERE; a measure/metric filters via HAVING (it
    # references the aggregate by alias). Anything else (#, raw fields) is inert.
    if col_name in dims:
        clause = "where"
    elif col_name in aggs:
        clause = "having"
    else:
        return query_yaml

    entries = node.get(clause) or []
    if value is None:
        # Null cell. Filtering a null aggregate (HAVING) is meaningless, so only
        # dimensions (WHERE) get an IS NULL filter; measures/metrics are inert.
        if clause != "where":
            return query_yaml
        entry: dict[str, object] = {"field": col_name, "op": _FILTER_NULL_OP}
        already = any(
            isinstance(w, dict) and w.get("op") == _FILTER_NULL_OP and w.get("field") == col_name
            for w in entries
        )
    else:
        if isinstance(value, str):
            value = html_mod.unescape(value).strip()
        entry = {"field": col_name, "op": _FILTER_EQ_OP, "value": value}
        already = any(
            isinstance(w, dict)
            and w.get("op") == _FILTER_EQ_OP
            and w.get("field") == col_name
            and str(w.get("value")) == str(value)
            for w in entries
        )
    # Additive across columns: drop only *this column's* click-filter (equals or
    # IS NULL), keeping every other filter (incl. query-defined ones with other
    # ops). Then toggle — the already-active filter clears it; a new one replaces.
    kept = [
        w
        for w in entries
        if not (
            isinstance(w, dict) and w.get("op") in _CLICK_FILTER_OPS and w.get("field") == col_name
        )
    ]
    if not already:
        kept.append(entry)
    if kept:
        node[clause] = kept
    elif clause in node:
        del node[clause]

    buf = StringIO()
    yaml_rt.dump(root, buf)
    return buf.getvalue()


def remove_cell_filter(query_yaml: str, field: str | None = None) -> str:
    """Drop click-added filters from ``where`` AND ``having``.

    With no *field*, every click-added filter goes (the "Clear filters" chip);
    with one, only that column's (the ✕ in its header). Click-added filters are
    the ``equals`` and ``notset`` (IS NULL) entries; query-defined filters with
    other ops stay enforced.
    """
    from io import StringIO

    from ruamel.yaml import YAML

    yaml_rt = YAML()
    try:
        root = yaml_rt.load(query_yaml)
    except Exception:
        return query_yaml
    node = _query_node(root)
    if node is None:
        return query_yaml
    for clause in ("where", "having"):
        if clause not in node:
            continue
        kept = [
            w
            for w in (node.get(clause) or [])
            if not (
                isinstance(w, dict)
                and w.get("op") in _CLICK_FILTER_OPS
                and (field is None or w.get("field") == field)
            )
        ]
        if kept:
            node[clause] = kept
        else:
            del node[clause]
    buf = StringIO()
    yaml_rt.dump(root, buf)
    return buf.getvalue()


def _click_filters(query_yaml: str) -> list[tuple[str, str]]:
    """``(field, "field = value")`` for each click-added filter of the query."""
    from ruamel.yaml import YAML

    try:
        node = _query_node(YAML().load(query_yaml))
    except Exception:
        node = None
    active: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for clause in ("where", "having"):
            for w in node.get(clause) or []:
                if not isinstance(w, dict):
                    continue
                field = str(w.get("field"))
                if w.get("op") == _FILTER_EQ_OP:
                    active.append((field, f"{field} = {w.get('value')}"))
                elif w.get("op") == _FILTER_NULL_OP:
                    active.append((field, f"{field} IS NULL"))
    return active


def filter_chip_update(query_yaml: str) -> object:
    """Show a "Clear filters" button listing the active click-filters.

    Lists every click-added filter; the button clears all of them at once via
    :func:`remove_cell_filter`, leaving the query's own filters (e.g. an ``in``
    list) untouched. One filter is removed with the ✕ in its column's header, or
    by clicking that value again (toggle).
    """
    active = [text for _, text in _click_filters(query_yaml)]
    if active:
        return gr.update(value="✕  Clear filters  ·  " + "   ·   ".join(active), visible=True)
    return gr.update(visible=False)


def filter_state_str(query_yaml: str) -> str:
    """JSON ``{column: "column = value"}`` of the click-added filters.

    Fed to the header JS, which marks each filtered column with a filter icon
    (the text as its tooltip) and a ✕ that removes that column's filter. JSON,
    not a delimited list, because a filter value can contain any character.
    """
    import json

    return json.dumps(dict(_click_filters(query_yaml)), ensure_ascii=False)


_ExecTuple = tuple[
    str,
    str,
    dict[str, str] | None,
    dict[str, str] | None,
    object,
    object,
    str,
    str | None,
    str,
    str,
]

#: What every rewrite-and-execute handler returns: the new query YAML, the 10
#: execute outputs, the filter-chip update, the sort state and the filter state.
_RewriteTuple = tuple[str, *_ExecTuple, object, str, str]


def _rewritten(new_query: str, result: _ExecTuple) -> _RewriteTuple:
    """The shared return of the rewrite-and-execute handlers.

    The chip and both header states are computed from the query in hand, not
    read back from the editor, so they don't suffer Gradio's output→input lag.
    The sort state names a raw field's column as the result just returned does
    (its Response Metadata, the last of *result*).
    """
    return (
        new_query,
        *result,
        filter_chip_update(new_query),
        sort_state_str(new_query, _result_dialect(result[-1])),
        filter_state_str(new_query),
    )


def header_states(query_yaml: str, result_meta: str | None = None) -> tuple[str, str]:
    """The sort state and the filter state the header JS reads, after an execute.
    *result_meta* is the result's Response Metadata, whose dialect names a raw
    field's column (:func:`_result_dialect`)."""
    return sort_state_str(query_yaml, _result_dialect(result_meta)), filter_state_str(query_yaml)


def _result_dialect(result_meta: str | None) -> str | None:
    """The dialect a result's SQL was compiled in, from its Response Metadata:
    the one the API reports, a data source's own or DuckDB's for a federated
    query, which the SQL Dialect dropdown need not be. It names a raw field's
    column (:func:`_raw_field_columns`)."""
    try:
        meta = yaml.safe_load(result_meta or "")
    except yaml.YAMLError:
        return None
    dialect = meta.get("dialect") if isinstance(meta, dict) else None
    return dialect if isinstance(dialect, str) and dialect else None


def _raw_field_columns(node: Any, dialect: str | None) -> dict[str, str]:
    """Each raw field of the query *node* (``select.fields``) beside the column
    its result has for it, as *dialect* names it: ``Events__At`` for
    ``Events.At`` on BigQuery, which takes no dot in a column's name
    (:meth:`~orionbelt.dialect.base.Dialect.raw_field_names`). A result header
    names the column; an ``orderBy`` names the field.
    """
    select = node.get("select") if isinstance(node, dict) else None
    fields = [str(f) for f in (select.get("fields") or [])] if isinstance(select, dict) else []
    names = fields
    if fields and dialect:
        from orionbelt.dialect import DialectRegistry
        from orionbelt.dialect.registry import UnsupportedDialectError

        with contextlib.suppress(UnsupportedDialectError):  # its fields keep their names
            names = DialectRegistry.get(dialect).raw_field_names(fields)
    columns: dict[str, str] = {}
    for field, name in zip(fields, names, strict=True):
        columns.setdefault(field, name)
    return columns


def filter_and_execute(
    evt: gr.EventData,
    query_yaml: str,
    table: object,
    model_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    request: gr.Request | None = None,
) -> _RewriteTuple:
    """Apply the clicked filter to the query AND execute — in one call.

    Doing the rewrite + execute together means the execute runs the *just
    rewritten* query directly. If instead ``query_input`` were an output of the
    rewrite and a chained input of the execute, Gradio would feed the execute the
    pre-update value — the bug where a click only took effect on the *next* click.
    """
    new_query = apply_cell_filter(evt, query_yaml, table)
    result = execute_query(
        model_yaml, new_query, dialect, api_url, session_state, model_state, request
    )
    return _rewritten(new_query, result)


def clear_filters_and_execute(
    query_yaml: str,
    model_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    request: gr.Request | None = None,
) -> _RewriteTuple:
    """Drop all click-added filters AND execute in one call (see :func:`filter_and_execute`)."""
    new_query = remove_cell_filter(query_yaml)
    result = execute_query(
        model_yaml, new_query, dialect, api_url, session_state, model_state, request
    )
    return _rewritten(new_query, result)


def _apply_header_signal(query_yaml: str, signal: str | None, dialect: str | None = None) -> str:
    """Rewrite the query from a click on a result column's header controls.

    ``signal`` is ``"<column>|<action>|<nonce>"``. The sort icon cycles a
    column through ``asc``, ``desc`` and ``clear``: ``asc`` / ``desc``
    add-or-replace that column's ``orderBy`` entry (keeping the other columns'
    ordering), ``clear`` removes it, and with no ordering left ``orderBy`` is
    dropped. ``unfilter`` (the ✕ next to a column's filter icon) removes that
    column's click-added filter. A raw field's column, which *dialect*, the one
    the result was compiled in, may name otherwise (``Events__At`` on BigQuery),
    is sorted by its field.
    """
    from io import StringIO

    from ruamel.yaml import YAML

    parts = (signal or "").split("|")
    if len(parts) < 2:
        return query_yaml
    col, action = parts[0], parts[1]
    if not col:
        return query_yaml
    if action == "unfilter":
        return remove_cell_filter(query_yaml, col)

    yaml_rt = YAML()
    try:
        root = yaml_rt.load(query_yaml)
    except Exception:
        return query_yaml
    node = _query_node(root)
    if node is None:
        return query_yaml
    fields = {column: field for field, column in _raw_field_columns(node, dialect).items()}
    col = fields.get(col, col)

    # Drop this column's existing entry, then (for asc/desc) re-add it at the end.
    order = [
        o
        for o in (node.get("orderBy") or [])
        if not (isinstance(o, dict) and o.get("field") == col)
    ]
    if action in ("asc", "desc"):
        order.append({"field": col, "direction": action})
    if order:
        node["orderBy"] = order
    elif "orderBy" in node:
        del node["orderBy"]
    buf = StringIO()
    yaml_rt.dump(root, buf)
    return buf.getvalue()


def sort_state_str(query_yaml: str, dialect: str | None = None) -> str:
    """Compact ``column|direction`` newline-list of the active ``orderBy``.

    Fed to the header JS, which shows each column's sort icon in its state and
    picks the next one on a click. Newline-separated so a value can't collide
    with the delimiter. A direction the query leaves out is ``asc``, as the
    query runs it (``QueryOrderBy.direction``); reading it as ``desc`` made the
    next click stop sorting instead of sorting descending. A raw field is
    listed by its column, as *dialect* names it (``Events__At`` on BigQuery).
    """
    from ruamel.yaml import YAML

    try:
        node = _query_node(YAML().load(query_yaml))
    except Exception:
        node = None
    parts: list[str] = []
    if isinstance(node, dict):
        columns = _raw_field_columns(node, dialect)
        for o in node.get("orderBy") or []:
            if isinstance(o, dict) and o.get("field"):
                direction = str(o.get("direction") or "asc").lower()
                field = str(o.get("field"))
                parts.append(f"{columns.get(field, field)}|{direction}")
    return "\n".join(parts)


def header_action_and_execute(
    signal: str,
    query_yaml: str,
    model_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    result_meta: str | None = None,
    request: gr.Request | None = None,
) -> _RewriteTuple:
    """Apply a header click (sort or remove filter) AND execute in one call.

    One handler (rewrite + execute) so the execute runs the just-rewritten query
    directly — the same fix that made click-to-filter apply on the first click.
    *result_meta*, the clicked result's Response Metadata, says how it named a
    raw field's column (:func:`_result_dialect`).
    """
    new_query = _apply_header_signal(query_yaml, signal, _result_dialect(result_meta))
    result = execute_query(
        model_yaml, new_query, dialect, api_url, session_state, model_state, request
    )
    return _rewritten(new_query, result)


#: Sections whose children are listed: mappings by key, lists by ``name``.
_JUMP_MAP_SECTIONS = ("dataObjects", "dimensions", "measures", "metrics", "filters", "rules")
_JUMP_LIST_SECTIONS = ("examples",)


def model_jump_targets(model_yaml: str) -> object:
    """Build the model-editor "Jump to" choices as ``(label, line#)`` pairs.

    Two-level labels: every top-level key, plus the named children of the
    sections that hold them as ``"section / name"``: the mapping sections
    (``dataObjects`` / ``dimensions`` / ``measures`` / ``metrics`` / ``filters``
    / ``rules``) by key, ``examples`` by each item's ``name``. The value is the
    1-based line number so the editor JS can scroll there via ``.cm-scroller``
    scrollTop.

    Lines come from the YAML parser's source positions rather than from
    matching text, so any valid layout works: lists indented or not (the
    ``yaml.safe_dump`` style), quoted keys, a key that starts with a hyphen.
    While the editor holds YAML that does not parse (mid-edit), the choices
    are left as they were.
    """
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    try:
        data = YAML(typ="rt").load(model_yaml or "")
    except Exception:  # noqa: BLE001 — any parse failure: keep the last good list
        return gr.update()
    if not isinstance(data, CommentedMap):
        return gr.update(choices=[], value=None)

    def line_of(node: Any, key: Any, item: bool = False) -> str | None:
        try:
            line, _ = node.lc.item(key) if item else node.lc.key(key)
        except Exception:  # noqa: BLE001 — no recorded position
            return None
        return str(line + 1)

    choices: list[tuple[str, str]] = []
    for section, body in data.items():
        line = line_of(data, section)
        if line is None:
            continue
        choices.append((str(section), line))
        if section in _JUMP_MAP_SECTIONS and isinstance(body, CommentedMap):
            for child in body:
                child_line = line_of(body, child)
                if child_line is not None:
                    choices.append((f"{section} / {child}", child_line))
        elif section in _JUMP_LIST_SECTIONS and isinstance(body, CommentedSeq):
            for index, entry in enumerate(body):
                name = entry.get("name") if isinstance(entry, CommentedMap) else None
                item_line = line_of(body, index, item=True)
                if isinstance(name, str) and name and item_line is not None:
                    choices.append((f"{section} / {name}", item_line))
    return gr.update(choices=choices, value=None)


def _model_examples(model_yaml: str) -> dict[str, dict[str, Any]]:
    """The model's ``examples:`` queries, by name, in declaration order.

    Read from the YAML the editor holds, like the pickers, so the list follows
    whatever model is loaded. An entry without a name or a query mapping is
    skipped rather than shown as an example that cannot fill the query box.
    """
    try:
        raw = yaml.safe_load(model_yaml or "") or {}
    except yaml.YAMLError:
        return {}
    entries = raw.get("examples") if isinstance(raw, dict) else None
    examples: dict[str, dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name, query = entry.get("name"), entry.get("query")
        if isinstance(name, str) and name and isinstance(query, dict):
            examples[name] = query
    return examples


def model_example_choices(model_yaml: str) -> list[tuple[str, str]]:
    """``(label, name)`` per example query.

    ``top_clients_by_sales`` is labelled "Top clients by sales".
    """
    return [(name.replace("_", " ").capitalize(), name) for name in _model_examples(model_yaml)]


def example_picker_update(model_yaml: str) -> object:
    """Refill the "Example queries" dropdown; hidden for a model without examples.

    The value is reset so a finished pick does not linger. Resetting alone does
    not protect against a restarted server, whose choices revert to the startup
    model's; the dropdown accepts custom values for that, and
    :func:`load_example_query` checks the name against the model it is given.
    """
    choices = model_example_choices(model_yaml)
    return gr.update(choices=choices, value=None, visible=bool(choices))


_EMPTY_QUERY = "select:\n  dimensions:\n  measures:\n"


def starting_query(model_yaml: str) -> str:
    """The query a newly chosen model starts with.

    Its first example query when it declares one, else an empty ``select``
    that the dimension and measure pickers fill in.
    """
    examples = _model_examples(model_yaml)
    if not examples:
        return _EMPTY_QUERY
    first = next(iter(examples.values()))
    return yaml.safe_dump(first, sort_keys=False, allow_unicode=True)


def load_example_query(name: str | None, model_yaml: str, query_yaml: str) -> tuple[str, object]:
    """Replace the query box with the picked example, then clear the pick.

    *name* is looked up in *model_yaml*, the model the page holds, not in the
    dropdown's server-side choices, which may belong to another model after a
    server restart. An unknown name leaves the query as it is.
    """
    query = _model_examples(model_yaml).get(name or "")
    if query is None:
        return query_yaml, gr.update(value=None)
    return yaml.safe_dump(query, sort_keys=False, allow_unicode=True), gr.update(value=None)


def _resolve_execution_dialect(api_url: str, current: str) -> str:
    """Snap the SQL Dialect dropdown to the API's effective execution dialect.

    The dropdown is useful for previewing compiled SQL in different
    dialects, but ``Execute Query`` actually runs against the API's
    backing database — executing the wrong dialect (e.g. Postgres SQL
    against the bundled DuckDB) just fails. Force the dropdown to the
    API's reported ``dialect.effective`` so the user sees what will
    actually be executed. Falls back silently to the current value if
    settings cannot be fetched.
    """
    try:
        settings = _fetch_settings(api_url)
        eff = (settings.get("dialect") or {}).get("effective")
        if isinstance(eff, str) and eff:
            return eff
    except Exception:  # noqa: BLE001 — best-effort UX hint, never block exec
        pass
    return current


def _decode_arrow_execute_response(resp: Any) -> Any:
    """Decode a ``format=arrow`` execute response into the same dict shape the
    JSON path yields, so downstream rendering is identical.

    The response is a length-prefixed frame separating the freshly-assembled
    metadata from the cached row data::

        [u32 big-endian json_len][JSON envelope utf-8][gzip'd Arrow IPC data]

    The metadata (sql, columns, timing, ``cached`` flag, …) is parsed from the
    JSON prefix; rows come from the gzip'd Arrow data sub-part. Because the
    envelope is rebuilt per request, ``execution_time_ms`` / ``cached`` are
    correct even on a cache hit.
    """
    import contextlib
    import gzip
    import json
    from zoneinfo import ZoneInfo

    import pyarrow as pa

    from orionbelt.service.db_executor import arrow_to_rows

    body = resp.content
    meta_len = int.from_bytes(body[:4], "big")
    data: dict[str, Any] = json.loads(body[4 : 4 + meta_len].decode("utf-8"))
    table = pa.ipc.open_stream(gzip.decompress(body[4 + meta_len :])).read_all()
    # The Arrow data carries the warehouse's own types - ``timestamp``,
    # ``date``, ``binary`` - so the cells are serialised here with the same
    # function the JSON surface uses, which is what keeps the promise above
    # that the two shapes are identical. Reading the table with a bare
    # ``to_pylist()`` handed the renderer ``datetime`` objects where JSON gives
    # ISO strings.
    tz_name = data.get("timezone")
    tz = None
    if tz_name:
        with contextlib.suppress(Exception):
            tz = ZoneInfo(tz_name)
    data["rows"] = arrow_to_rows(table, tz)
    if not data.get("columns"):
        data["columns"] = [{"name": n} for n in table.column_names]
    return data


_ExecuteResult = tuple[
    str,
    str,
    dict[str, str] | None,
    dict[str, str] | None,
    object,
    object,
    str,
    str | None,
    str,
    str,
]


def execute_query(
    model_yaml: str,
    query_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    request: gr.Request | None = None,
) -> _ExecuteResult:
    """Execute a query and return the results with the table ready to show.

    Same tuple as :func:`_execute_query`, except the ``display_df`` slot is a
    ``gr.update`` carrying the table's visibility alongside its value. The
    caller used to reveal the table in a chained ``.then``, which sent a second
    update to the same component and re-rendered the Dataframe on every run and
    every sort click - visible as a flicker. One update renders once.
    """
    result = _execute_query(
        model_yaml, query_yaml, dialect, api_url, session_state, model_state, request
    )
    # result[6] is result_info: empty on every error path, set on success.
    table = gr.update(value=result[4], visible=bool(result[6]))
    return (*result[:4], table, *result[5:])


_TSV_DIR_PREFIX = "obsl_tsv_"
_TSV_MAX_AGE_SECONDS = 600


def _prune_result_tsv_dirs() -> None:
    """Delete result TSV dirs older than ten minutes.

    Every execution writes its full result to a fresh temp dir, and nothing
    removed them. On Cloud Run ``/tmp`` is in memory, so each run grew the
    container until it hit its limit. Gradio copies the file into its own cache
    as soon as the handler returns, so an older original is never needed.
    """
    cutoff = time.time() - _TSV_MAX_AGE_SECONDS
    for path in Path(tempfile.gettempdir()).glob(f"{_TSV_DIR_PREFIX}*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _execute_query(
    model_yaml: str,
    query_yaml: str,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    request: gr.Request | None = None,
) -> _ExecuteResult:
    """Execute query via the REST API and return results as a table.

    Returns ``(sql_output, explain_yaml, session_state, model_state,
    display_df, export_df, result_info, tsv_path, num_col_indices,
    meta_yaml)``.
    """
    import pandas as pd

    empty_df = pd.DataFrame()
    try:
        client, session_id, model_id, session_state, model_state = _ensure_session_and_model(
            model_yaml, api_url, session_state, model_state
        )

        try:
            query_dict = yaml.safe_load(query_yaml)
        except yaml.YAMLError as exc:
            return (
                f"Error: Invalid query YAML\n{exc}",
                "",
                session_state,
                model_state,
                empty_df,
                empty_df,
                "",
                None,
                "",
                "",
            )

        if not isinstance(query_dict, dict):
            return (
                "Error: Query YAML must be a mapping (dict), not a scalar or list",
                "",
                session_state,
                model_state,
                empty_df,
                empty_df,
                "",
                None,
                "",
                "",
            )

        if "query" in query_dict and "select" not in query_dict:
            query_dict = query_dict["query"]

        # The UI always uses the self-contained Arrow IPC transport (dogfoods the
        # format=arrow endpoint). The decoded dict is identical to the JSON shape,
        # so all rendering below is unchanged.
        exec_params = {"format": "arrow"}
        exec_headers = {"Accept-Encoding": "gzip"}

        resp = client.post(
            f"/v1/sessions/{session_id}/query/execute",
            json={"model_id": model_id, "query": query_dict, "dialect": dialect},
            params=exec_params,
            headers=exec_headers,
            timeout=120,
        )
        if _session_gone(resp):
            client, session_id, model_id, session_state, model_state = _ensure_session_and_model(
                model_yaml, api_url, None, None
            )
            resp = client.post(
                f"/v1/sessions/{session_id}/query/execute",
                json={"model_id": model_id, "query": query_dict, "dialect": dialect},
                params=exec_params,
                headers=exec_headers,
                timeout=120,
            )
        if resp.status_code == 503:
            detail = resp.json().get("detail", resp.text)
            return (
                f"Error: {detail}",
                "",
                session_state,
                model_state,
                empty_df,
                empty_df,
                "",
                None,
                "",
                "",
            )
        if resp.status_code in (400, 422):
            detail = resp.json().get("detail", resp.text)
            return (
                f"Error: Query execution failed\n{_format_api_errors(detail)}",
                "",
                session_state,
                model_state,
                empty_df,
                empty_df,
                "",
                None,
                "",
                "",
            )
        resp.raise_for_status()
        data = _decode_arrow_execute_response(resp)

        sql: str = data["sql"]
        formatted = _format_sql(sql)
        explain_yaml = _build_explain_yaml(data)

        columns = data.get("columns", [])
        rows = data.get("rows", [])
        row_count = data.get("row_count", 0)
        # The metadata envelope is rebuilt per request, so on a cache hit this is
        # the cache fetch time (not the stale original DB time).
        exec_time = data.get("execution_time_ms", 0.0)

        col_names = [c["name"] for c in columns]
        col_type_map = {c["name"]: c.get("type", "string") for c in columns}
        col_fmt_map = {c["name"]: c.get("format") for c in columns}
        df = pd.DataFrame(rows, columns=col_names) if col_names else pd.DataFrame(rows)
        num_cols: set[str] = set()
        for cname in col_names:
            if cname not in df.columns:
                continue
            if (
                col_type_map.get(cname) == "number"
                or df[cname].apply(lambda v: isinstance(v, (int, float))).any()
            ):
                is_num = True
            else:
                coerced = pd.to_numeric(df[cname], errors="coerce")
                is_num = coerced.notna().any()
            if is_num:
                df[cname] = pd.to_numeric(df[cname], errors="coerce")
                num_cols.add(cname)
        df.insert(0, "#", range(1, len(df) + 1))

        export_df = df.copy()
        accept_lang = ""
        if request and hasattr(request, "headers"):
            accept_lang = request.headers.get("accept-language", "")
        loc = accept_lang.split(",")[0].strip() if accept_lang else ""
        for cname in num_cols:
            fmt = col_fmt_map.get(cname)
            export_df[cname] = export_df[cname].apply(
                lambda v, f=fmt, lc=loc: _format_number(float(v), f, lc) if pd.notna(v) else v
            )

        import html as _html

        _rtag = '<span style="display:block;text-align:right;width:100%">'
        all_cols = list(df.columns)
        data_rows: list[list[object]] = []
        display_rows: list[list[str]] = []
        for _, row in df.iterrows():
            d_row: list[object] = []
            disp_row: list[str] = []
            for cname in all_cols:
                v = row[cname]
                if cname in num_cols:
                    d_row.append(v if pd.notna(v) else None)
                    if pd.notna(v):
                        disp = _format_number(float(v), col_fmt_map.get(cname), loc)
                        disp_row.append(f"{_rtag}{_html.escape(disp)}</span>")
                    else:
                        disp_row.append(f"{_rtag}-</span>")
                else:
                    d_row.append(v if pd.notna(v) else None)
                    disp_row.append(_html.escape(str(v)) if pd.notna(v) else "-")
            data_rows.append(d_row)
            display_rows.append(disp_row)

        display_df: object = {
            "headers": all_cols,
            "data": data_rows,
            "metadata": {
                "display_value": display_rows,
                "styling": [[""] * len(all_cols) for _ in data_rows],
            },
        }

        warnings: list[str] = data.get("warnings", [])
        sql_valid: bool = data.get("sql_valid", True)
        header_lines: list[str] = []
        if not sql_valid:
            header_lines.append("-- WARNING: SQL validation failed")
        for w in warnings:
            header_lines.append(f"-- WARNING: {w}")
        if header_lines:
            header_lines.append("")
            formatted = "\n".join(header_lines) + "\n" + formatted

        source = "cache" if data.get("cached") else "database"
        info = f"{row_count} rows in {exec_time:.0f} ms ({source})"
        tz_name = data.get("timezone")
        if tz_name:
            info += f" · TZ: {tz_name}"
        if loc:
            info += f" · Locale: {loc}"

        # Write into a temp dir with a fixed basename so the browser downloads
        # it as "query_results.tsv" (DownloadButton uses the file's basename;
        # mkstemp's random suffix produced names like "query_results_p_jyptv2").
        _prune_result_tsv_dirs()
        tsv_dir = tempfile.mkdtemp(prefix=_TSV_DIR_PREFIX)
        tsv_path = f"{tsv_dir}/query_results.tsv"
        export_df.drop(columns=["#"], errors="ignore").to_csv(tsv_path, sep="\t", index=False)

        num_indices = [str(i + 1) for i, c in enumerate(all_cols) if c in num_cols]
        num_col_str = ",".join(num_indices)

        meta: dict[str, Any] = {}
        meta["dialect"] = data.get("dialect", "")
        meta["row_count"] = row_count
        meta["execution_time_ms"] = round(exec_time, 2)
        if tz_name:
            meta["timezone"] = tz_name
        meta["sql_valid"] = sql_valid
        if warnings:
            meta["warnings"] = warnings
        col_meta = []
        for c in columns:
            entry: dict[str, Any] = {"name": c["name"], "type": c.get("type", "string")}
            if c.get("format"):
                entry["format"] = c["format"]
            col_meta.append(entry)
        meta["columns"] = col_meta
        resolved = data.get("resolved", {})
        if resolved:
            meta["resolved"] = resolved
        meta_yaml = yaml.dump(meta, default_flow_style=False, sort_keys=False, allow_unicode=True)

        return (
            formatted,
            explain_yaml,
            session_state,
            model_state,
            display_df,
            export_df,
            info,
            tsv_path,
            num_col_str,
            meta_yaml,
        )

    except _ModelValidationError as exc:
        return (
            f"Error: Model validation failed\n{_format_api_errors(exc.detail)}",
            "",
            exc.session_state,
            exc.model_state,
            empty_df,
            empty_df,
            "",
            None,
            "",
            "",
        )
    except httpx.ConnectError:
        api = api_url.rstrip("/") if api_url else _DEFAULT_API_URL
        return (
            f"Error: Cannot connect to API at {api}\n"
            "Make sure the server is running: uv run orionbelt-api",
            "",
            session_state,
            model_state,
            empty_df,
            empty_df,
            "",
            None,
            "",
            "",
        )
    except httpx.HTTPStatusError as exc:
        return (
            f"Error: HTTP {exc.response.status_code}\n{exc.response.text}",
            "",
            session_state,
            model_state,
            empty_df,
            empty_df,
            "",
            None,
            "",
            "",
        )
    except Exception as exc:
        return (
            f"Error: {exc}",
            "",
            session_state,
            model_state,
            empty_df,
            empty_df,
            "",
            None,
            "",
            "",
        )


def validate_model(
    model_yaml: str,
    api_url: str,
) -> tuple[str, str]:
    """Validate OBML YAML by calling the REST API.

    Returns ``(validation_output, detail_yaml)`` shown in the SQL and explain panels.
    """
    if not model_yaml or not model_yaml.strip():
        return "Error: No model YAML provided", ""

    api_url = api_url.rstrip("/") if api_url else _DEFAULT_API_URL
    try:
        resp = httpx.post(
            f"{api_url}/v1/validate",
            json={"model_yaml": model_yaml},
            timeout=30,
            headers=_API_HEADERS,
        )
        if resp.status_code in (400, 422):
            detail = resp.json().get("detail", resp.text)
            return f"Error: {_format_api_errors(detail)}", ""
        resp.raise_for_status()
        data = resp.json()

        errors: list[dict[str, str]] = data.get("errors", [])
        warnings: list[dict[str, str]] = data.get("warnings", [])
        valid: bool = data.get("valid", False)

        # Build detail YAML for explain panel
        detail_info: dict[str, Any] = {"valid": valid}
        if errors:
            detail_info["errors"] = [{k: v for k, v in e.items() if v} for e in errors]
        if warnings:
            detail_info["warnings"] = [{k: v for k, v in w.items() if v} for w in warnings]
        detail_yaml = yaml.dump(detail_info, default_flow_style=False, sort_keys=False)

        # Summary for SQL output panel (plain text, not SQL comments)
        if valid:
            summary = "Model is valid"
            if warnings:
                summary += f" ({len(warnings)} warning(s))"
        else:
            summary = f"Model validation FAILED — {len(errors)} error(s)"
            if warnings:
                summary += f", {len(warnings)} warning(s)"

        return summary, detail_yaml

    except httpx.ConnectError:
        return (
            f"Error: Cannot connect to API at {api_url}\n"
            "Make sure the server is running: uv run orionbelt-api",
            "",
        )
    except Exception as exc:
        return f"Error: {exc}", ""


def _extract_model_items(
    model_yaml: str,
) -> tuple[list[str | tuple[str, str]], list[str], list[str]]:
    """Extract dimension names, measure/metric names, and field names from model YAML.

    Returns ``(dimensions, measures_metrics, fields)``.
    """
    try:
        raw = yaml.safe_load(model_yaml) or {}
    except Exception:
        return [], [], []
    raw_dims = raw.get("dimensions", {})
    dims: list[str | tuple[str, str]] = []
    if isinstance(raw_dims, dict):
        for name, dobj in sorted(raw_dims.items()):
            via = dobj.get("via") if isinstance(dobj, dict) else None
            if via:
                dims.append((f"{name} (via {via})", name))
            else:
                dims.append(name)
    raw_meas = raw.get("measures", {})
    measures = list(raw_meas.keys()) if isinstance(raw_meas, dict) else []
    raw_mets = raw.get("metrics", {})
    metrics = list(raw_mets.keys()) if isinstance(raw_mets, dict) else []
    meas_met = sorted(measures + metrics)
    fields: list[str] = []
    data_objects = raw.get("dataObjects", {})
    if isinstance(data_objects, dict):
        for obj_name, obj in data_objects.items():
            if isinstance(obj, dict):
                for col_name in obj.get("columns", {}):
                    fields.append(f"{obj_name}.{col_name}")
    fields.sort()
    return dims, meas_met, fields


def query_parse_problem(query_yaml: str) -> str | None:
    """Where the query YAML stops parsing ("line 5"), or ``None`` when it parses.

    The pickers' composability marks need a parsed query; without one they say
    so rather than dropping every ✓, which read as "nothing can be added".
    """
    try:
        yaml.safe_load(query_yaml or "")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        return f"line {mark.line + 1}" if mark is not None else "an unknown line"
    return None


def _composable_sets(model_yaml: str, query_yaml: str) -> dict[str, set[str]] | None:
    """Resolve ACR composable sets in-process for the current query.

    Returns ``{"direct": {...}, "cfl": {...}}`` of artefact names, or ``None``
    when the model or query can't be resolved (caller then leaves the pickers
    un-highlighted rather than erroring). See ``design/PLAN_graph_reasoning.md``.
    """
    try:
        from orionbelt.compiler.composability import resolve_composables_for_query
        from orionbelt.models.query import QueryObject
        from orionbelt.parser.loader import TrackedLoader
        from orionbelt.parser.resolver import ReferenceResolver

        raw, source_map = TrackedLoader().load_string(model_yaml)
        model, result = ReferenceResolver().resolve(raw, source_map)
        if not result.valid:
            return None
        qraw = yaml.safe_load(query_yaml) or {}
        if not isinstance(qraw, dict):
            qraw = {}
        query = QueryObject.model_validate(qraw)
        resolved = resolve_composables_for_query(model, query)
        return {
            "direct": set(resolved.dimensions) | set(resolved.measures) | set(resolved.metrics),
            "cfl": set(resolved.cfl_measures) | set(resolved.cfl_metrics),
        }
    except Exception:  # noqa: BLE001 — highlighting is best-effort
        return None


def _decorate_choices(
    items: Sequence[str | tuple[str, str]],
    sets: dict[str, set[str]] | None,
) -> list[tuple[str, str]]:
    """Mark composable artefacts in picker labels (highlight, never hard-filter)."""
    out: list[tuple[str, str]] = []
    for item in items:
        label, value = item if isinstance(item, tuple) else (item, item)
        if sets is None:
            out.append((label, value))
        elif value in sets["direct"]:
            out.append((f"✓ {label}", value))
        elif value in sets["cfl"]:
            out.append((f"✓ {label} (via CFL)", value))
        else:
            out.append((label, value))
    return out


class QueryInsertError(ValueError):
    """A picked artefact cannot be added: the query in the editor is unreadable."""


# The starter query's layout: keys two spaces in, list items four ("    - x").
_DEFAULT_QUERY_INDENT = (2, 4, 2)

# A new ``where`` goes before these keys, so the query keeps reading
# select, where, having, orderBy, limit.
_KEYS_AFTER_WHERE = ("having", "orderBy", "limit")


def _query_indent(query: str) -> tuple[int, int, int]:
    """ruamel ``(mapping, sequence, offset)`` matching the editor's layout.

    Read with ruamel's ``load_yaml_guess_indent``, which reports where a list
    item's content starts and where its dash sits, both relative to the parent
    key. The guess is only a hint: it reads the text line by line, so a comment
    or a dash on a line of its own can throw it off or make it fail. A failed
    guess, or one that is not a layout ruamel can write, falls back to the
    starter query's layout.
    """
    from ruamel.yaml.error import YAMLError
    from ruamel.yaml.util import load_yaml_guess_indent

    try:
        _, seq_indent, dash_offset = load_yaml_guess_indent(query)
    except (YAMLError, IndexError):  # IndexError: a "-" alone on its line
        return _DEFAULT_QUERY_INDENT
    if seq_indent is None:
        return _DEFAULT_QUERY_INDENT
    if dash_offset is None:  # nested mappings but no block list yet
        mapping, sequence, offset = seq_indent, seq_indent + 2, seq_indent
    elif dash_offset == 0:  # "  measures:" / "  - x", as a filter or sort rewrite writes
        mapping, sequence, offset = seq_indent, seq_indent, 0
    else:
        mapping, sequence, offset = dash_offset, seq_indent, dash_offset
    if mapping < 1 or offset < 0 or sequence < offset + 2:
        return _DEFAULT_QUERY_INDENT
    return mapping, sequence, offset


def _insert_into_query(query: str, value: str, section: str) -> str:
    """Add *value* to *section* of the query YAML in the editor.

    *section* is ``"dimensions"``, ``"measures"`` or ``"where"``; ``where``
    gets a new ``field: <value>`` filter with ``op: equals`` and an empty
    ``value`` to fill in. The query is edited as parsed YAML, so an existing
    key is found at whatever indentation the editor holds, and the layout,
    comments, quoting and inline lists are kept. A dimension or measure the
    query already selects is not added again.

    Raises :class:`QueryInsertError` when the query does not parse, or its
    ``select`` / ``where`` does not have the shape a query has. Editing text
    the parser cannot read only made it worse: a second ``measures:`` block.
    """
    from io import StringIO

    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq
    from ruamel.yaml.error import YAMLError

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096  # never re-wrap a line the user wrote
    try:
        root = yaml_rt.load(query)
    except YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        at = f" at line {mark.line + 1}" if mark is not None else ""
        raise QueryInsertError(f"the query YAML does not parse{at}") from None
    if root is None:
        root = CommentedMap()
    node = _query_node(root)
    if not isinstance(node, CommentedMap):
        raise QueryInsertError("the query is not a mapping of select, where, ...")

    def put(mapping: CommentedMap, key: str, value: object, pos: int) -> None:
        # An empty key ("measures:" with nothing under it) is filled where it
        # stands; ``insert`` would move it to *pos*.
        if key in mapping:
            mapping[key] = value
        else:
            mapping.insert(pos, key, value)

    if section == "where":
        entries = node.get("where")
        if entries is None:
            entries = CommentedSeq()
            pos = next((i for i, key in enumerate(node) if key in _KEYS_AFTER_WHERE), len(node))
            put(node, "where", entries, pos)
        elif not isinstance(entries, CommentedSeq):
            raise QueryInsertError("'where' is not a list of filters")
        entries.append(CommentedMap([("field", value), ("op", "equals"), ("value", None)]))
    else:
        select = node.get("select")
        if select is None:
            select = CommentedMap()
            put(node, "select", select, 0)
        elif not isinstance(select, CommentedMap):
            raise QueryInsertError("'select' is not a mapping")
        chosen = select.get(section)
        if chosen is None:
            chosen = CommentedSeq()
            # Dimensions before measures, as the starter query reads.
            put(select, section, chosen, 0 if section == "dimensions" else len(select))
        elif not isinstance(chosen, CommentedSeq):
            raise QueryInsertError(f"'select.{section}' is not a list")
        metrics = select.get("metrics") if section == "measures" else None
        if value in chosen or (isinstance(metrics, CommentedSeq) and value in metrics):
            return query
        chosen.append(value)

    mapping, sequence, offset = _query_indent(query)
    yaml_rt.indent(mapping=mapping, sequence=sequence, offset=offset)
    buf = StringIO()
    yaml_rt.dump(root, buf)
    return buf.getvalue()


def _load_example_model() -> str:
    """Load the bundled example OBML model, or return a placeholder.

    This is the starter the UI shows in self-service mode, so it has to be a
    model the user can actually press Run on. The previous starter
    (``sem-layer.obml.yml``) declared column codes no seeded database had, so
    it compiled and then failed at execution with "column does not exist";
    nothing caught that because everything consuming it only compiled.
    ``orionbelt_1_commerce.yaml`` is the model the demo dataset is built from.
    """
    from pathlib import Path

    candidates = [
        Path(__file__).resolve().parents[3] / "examples" / "orionbelt_1_commerce.yaml",
        Path.cwd() / "examples" / "orionbelt_1_commerce.yaml",
    ]
    for p in candidates:
        if p.is_file():
            return p.read_text(encoding="utf-8")
    return "# Place your OBML model YAML here\n"


# ---------------------------------------------------------------------------
# SPARQL tab
# ---------------------------------------------------------------------------


def sparql_example_query(title: str) -> str:
    """Dropdown callback: the gallery query for the chosen title."""
    from orionbelt.obsl.sparql_examples import example_query

    return example_query(title)


def run_sparql(
    model_yaml: str,
    api_url: str,
    query: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[object, str, dict[str, str] | None, dict[str, str] | None]:
    """Execute Query callback: ``(table update, status markdown, session, model)``.

    A SELECT shows its bindings as a table and the row count in the status
    line; an ASK shows only the status line, with the boolean. Any failure
    (a model that does not validate, an update operation, a syntax error)
    hides the table and puts the reason in the status line.
    """
    import pandas as pd

    from orionbelt.ui.api_client import _run_sparql

    result, error, session_state, model_state = _run_sparql(
        model_yaml, api_url, query, session_state, model_state
    )
    if result is None:
        message = error or "The model does not validate; fix it in the SQL Compiler tab first."
        return gr.update(visible=False), f"**Error:** {message}", session_state, model_state
    caveats = "".join(f"  \n**Warning:** {w}" for w in result.get("warnings") or [])
    if result.get("type") == "ask":
        answer = "true" if result.get("boolean") else "false"
        return gr.update(visible=False), f"**ASK:** `{answer}`{caveats}", session_state, model_state
    variables = list(result.get("variables") or [])
    rows = [[row.get(var) for var in variables] for row in result.get("results") or []]
    frame = pd.DataFrame(rows, columns=variables)
    noun = "row" if len(rows) == 1 else "rows"
    return (
        gr.update(value=frame, visible=True),
        f"**SELECT:** {len(rows)} {noun}{caveats}",
        session_state,
        model_state,
    )


# ---------------------------------------------------------------------------
# Business Rules tab
# ---------------------------------------------------------------------------

_RULE_COLUMNS = [
    "rule",
    "type",
    "level",
    "findings",
    "severity",
    "grain",
    "reads",
    "depends on",
    "executable",
]
_REPORT_COLUMNS = [
    "rule",
    "type",
    "findings",
    "status",
    "count",
    "severity",
    "cached",
    "ms",
    "error",
]


def _rules_frame(rules: list[dict[str, Any]]) -> object:
    import pandas as pd

    rows = [
        [
            r["name"],
            r["type"],
            r["level"],
            r["findings"],
            r.get("severity") or "",
            ", ".join(r.get("grain") or []),
            ", ".join(r.get("measures") or []),
            ", ".join(r.get("depends_on") or []),
            "yes" if r["executable"] else f"no: {r.get('error') or ''}",
        ]
        for r in rules
    ]
    return pd.DataFrame(rows, columns=_RULE_COLUMNS)


def _statistics_markdown(stats: dict[str, Any], dialect: str) -> str:
    def counts(d: dict[str, int]) -> str:
        return ", ".join(f"{k} {v}" for k, v in d.items()) or "none"

    return (
        f"**{stats.get('total', 0)} rules** on `{dialect}` &middot; "
        f"by type: {counts(stats.get('by_type', {}))} &middot; "
        f"by level: {counts(stats.get('by_level', {}))} &middot; "
        f"by severity: {counts(stats.get('by_severity', {}))} &middot; "
        f"executable {stats.get('executable', 0)}, not executable {stats.get('not_executable', 0)}"
    )


def load_rules(
    model_yaml: str,
    api_url: str,
    dialect: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[str, object, object, dict[str, str] | None, dict[str, str] | None]:
    """Refresh callback: ``(statistics markdown, table, selected rule, session, model)``.

    The first rule is selected after a load; clicking a table row changes it
    (see :func:`select_rule`).
    """
    from orionbelt.ui.api_client import _rules_request

    suffix = f"?dialect={dialect}" if dialect else ""
    body, error, session_state, model_state = _rules_request(
        model_yaml, api_url, session_state, model_state, "GET", suffix
    )
    if body is None:
        return (
            f"**Error:** {error}",
            gr.update(visible=False),
            gr.update(value=""),
            session_state,
            model_state,
        )
    rules = body.get("rules") or []
    if not rules:
        return (
            "This model declares no rules. Add a `rules:` block to the OBML "
            "(see the Business Rules guide) and refresh.",
            gr.update(visible=False),
            gr.update(value=""),
            session_state,
            model_state,
        )
    names = [r["name"] for r in rules]
    return (
        _statistics_markdown(body.get("statistics") or {}, body.get("dialect", dialect)),
        gr.update(value=_rules_frame(rules), visible=True),
        gr.update(value=names[0]),
        session_state,
        model_state,
    )


def selected_rule_label(rule_name: str | None) -> str:
    """The "Selected rule" line above the rule buttons."""
    if not rule_name:
        return "Selected rule: none (click a row in the rules table)"
    return f"Selected rule: **{rule_name}**"


def select_rule(table: object, evt: gr.EventData) -> object:
    """Rules-table click: the clicked row's rule name for the selected-rule box.

    Takes the base ``gr.EventData`` for the reason given on
    :func:`filter_and_execute`; a click anywhere on a row selects that rule,
    and events without a row index leave the selection as it is.
    """
    import pandas as pd

    data = getattr(evt, "_data", None) or {}
    idx = data.get("index")
    row = idx[0] if isinstance(idx, (list, tuple)) and len(idx) == 2 else None
    if not isinstance(row, int) or not isinstance(table, pd.DataFrame) or not 0 <= row < len(table):
        return gr.update()
    return gr.update(value=str(table.iloc[row, 0]))


def evaluate_rule_ui(
    model_yaml: str,
    api_url: str,
    dialect: str,
    rule_name: str | None,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[str, object, dict[str, str] | None, dict[str, str] | None]:
    """Test Rule callback: ``(status markdown, findings table, session, model)``."""
    import pandas as pd

    from orionbelt.ui.api_client import _rules_request

    if not rule_name:
        return "Pick a rule to test.", gr.update(visible=False), session_state, model_state
    payload: dict[str, Any] = {"format_values": True}
    if dialect:
        payload["dialect"] = dialect
    body, error, session_state, model_state = _rules_request(
        model_yaml, api_url, session_state, model_state, "POST", f"/{rule_name}/evaluate", payload
    )
    if body is None:
        return f"**Error:** {error}", gr.update(visible=False), session_state, model_state
    columns = [c["name"] for c in body.get("columns") or []]
    rows = body.get("rows") or []
    count = body.get("row_count", len(rows))
    noun = body.get("findings", "findings")
    cached = " (cached)" if body.get("cached") else ""
    severity = f", severity {body['severity']}" if body.get("severity") else ""
    status = (
        f"**{rule_name}**: {count} {noun} "
        f"({body.get('type')}, {body.get('level')}{severity}) "
        f"in {body.get('execution_time_ms', 0):.0f} ms{cached}"
    )
    if not rows:
        return status, gr.update(visible=False), session_state, model_state
    frame = pd.DataFrame(rows, columns=columns)
    return status, gr.update(value=frame, visible=True), session_state, model_state


def evaluate_all_rules_ui(
    model_yaml: str,
    api_url: str,
    dialect: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[str, object, dict[str, str] | None, dict[str, str] | None]:
    """Test All Rules callback: ``(summary markdown, report table, session, model)``."""
    import pandas as pd

    from orionbelt.ui.api_client import _rules_request

    payload: dict[str, Any] = {"limit": 20, "include_rows": False, "format_values": True}
    if dialect:
        payload["dialect"] = dialect
    body, error, session_state, model_state = _rules_request(
        model_yaml, api_url, session_state, model_state, "POST", "/evaluate", payload
    )
    if body is None:
        return f"**Error:** {error}", gr.update(visible=False), session_state, model_state
    summary = body.get("summary") or {}
    rows = [
        [
            r["name"],
            r["type"],
            r["findings"],
            r["status"],
            "" if r.get("finding_count") is None else r["finding_count"],
            r.get("severity") or "",
            "yes" if r.get("cached") else "",
            f"{r.get('elapsed_ms', 0):.0f}",
            r.get("error") or "",
        ]
        for r in body.get("results") or []
    ]
    text = (
        f"**Report** ({body.get('dialect')}, {body.get('elapsed_ms', 0):.0f} ms): "
        f"{summary.get('total', 0)} rules, {summary.get('executed', 0)} executed, "
        f"{summary.get('with_findings', 0)} with findings, "
        f"{summary.get('failed', 0)} failed, {summary.get('skipped', 0)} skipped"
    )
    frame = pd.DataFrame(rows, columns=_REPORT_COLUMNS)
    return text, gr.update(value=frame, visible=True), session_state, model_state


_RULE_DEFINITION_KEYS = (
    "type",
    "description",
    "severity",
    "grain",
    "condition",
    "owner",
    "synonyms",
)


# The authored mapping fields, API name -> OBML key; ``expanded_iri`` is derived.
_MAPPING_DEFINITION_KEYS = (
    ("concept", "concept"),
    ("relation", "relation"),
    ("justification", "justification"),
    ("source", "source"),
    ("ontology_version", "ontologyVersion"),
    ("confidence", "confidence"),
    ("comment", "comment"),
)


def _mapping_definition(mapping: dict[str, Any]) -> dict[str, Any]:
    """One ``externalConceptMappings`` entry as authored, provenance included."""
    return {
        obml_key: mapping[api_key]
        for api_key, obml_key in _MAPPING_DEFINITION_KEYS
        if mapping.get(api_key) not in (None, "")
    }


def rule_definition_yaml(detail: dict[str, Any]) -> str:
    """The rule's OBML definition, rebuilt from the detail response in OBML key order."""
    import yaml

    body: dict[str, Any] = {}
    for key in _RULE_DEFINITION_KEYS:
        value = detail.get(key)
        if value in (None, [], ""):
            continue
        if key == "type" and value == "classification":
            continue  # the default; an author would not usually write it
        body[key] = value
    mappings = detail.get("external_concept_mappings") or []
    if mappings:
        body["externalConceptMappings"] = [_mapping_definition(m) for m in mappings]
    return yaml.safe_dump({detail["name"]: body}, sort_keys=False, allow_unicode=True, width=100)


def rule_definition(
    model_yaml: str,
    api_url: str,
    dialect: str,
    rule_name: str | None,
    show: bool,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[object, dict[str, str] | None, dict[str, str] | None]:
    """Show-definition callback: ``(definition code update, session, model)``.

    Hidden unless the checkbox is on and a rule is picked; otherwise the
    picked rule's OBML definition as YAML, or the reason it could not be
    fetched.
    """
    from orionbelt.ui.api_client import _rules_request

    if not show or not rule_name:
        return gr.update(visible=False), session_state, model_state
    suffix = f"/{rule_name}" + (f"?dialect={dialect}" if dialect else "")
    body, error, session_state, model_state = _rules_request(
        model_yaml, api_url, session_state, model_state, "GET", suffix
    )
    if body is None:
        return gr.update(value=f"# {error}", visible=True), session_state, model_state
    return gr.update(value=rule_definition_yaml(body), visible=True), session_state, model_state


# ---------------------------------------------------------------------------
# Lineage tab
# ---------------------------------------------------------------------------

#: The lineage tab's type choices, and the API collection each one lives in.
LINEAGE_TYPES = {
    "Query": "query",
    "Dimension": "dimensions",
    "Measure": "measures",
    "Metric": "metrics",
    "Rule": "rules",
}


def lineage_names(
    model_yaml: str,
    lineage_type: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[Any, dict[str, str] | None, dict[str, str] | None]:
    """The name picker for *lineage_type*: its choices, first one selected.

    Names come from the API rather than the YAML, so they are exactly what the
    lineage endpoints accept, synthesized counts included. The picker hides
    for "Query", which shows the query editor's current query.
    """
    collection = LINEAGE_TYPES.get(lineage_type, "query")
    if collection == "query":
        return gr.update(visible=False, value=None), session_state, model_state
    body, error, session_state, model_state = _model_request(
        model_yaml,
        api_url,
        session_state,
        model_state,
        "GET",
        f"/v1/sessions/{{session_id}}/models/{{model_id}}/{collection}",
    )
    if body is None:
        return gr.update(visible=True, choices=[], value=None), session_state, model_state
    items = body.get("rules", []) if isinstance(body, dict) else body
    names = [item["name"] for item in items]
    return (
        gr.update(visible=True, choices=names, value=names[0] if names else None),
        session_state,
        model_state,
    )


def _lineage_request(
    model_yaml: str,
    query_yaml: str,
    lineage_type: str,
    name: str | None,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    fmt: str = "json",
) -> tuple[Any, str, dict[str, str] | None, dict[str, str] | None]:
    """Ask the API for the lineage the tab shows, in *fmt* (``json`` or ``turtle``).

    "Query" sends the query editor's query; any other type the picked name.
    Returns ``(body, error, session_state, model_state)``.
    """
    collection = LINEAGE_TYPES.get(lineage_type, "query")
    text = fmt != "json"
    if collection == "query":
        try:
            query = yaml.safe_load(query_yaml or "")
        except yaml.YAMLError as exc:
            return None, f"Invalid query YAML: {exc}", session_state, model_state
        if isinstance(query, dict) and "query" in query and "select" not in query:
            query = query["query"]
        if not isinstance(query, dict):
            return None, "The query editor holds no query.", session_state, model_state
        return _model_request(
            model_yaml,
            api_url,
            session_state,
            model_state,
            "POST",
            "/v1/sessions/{session_id}/query/lineage",
            payload={"model_id": None, "query": query, "dialect": dialect or None},
            params={"format": fmt},
            text=text,
        )
    if not name:
        return None, f"Pick a {lineage_type.lower()}.", session_state, model_state
    from urllib.parse import quote

    return _model_request(
        model_yaml,
        api_url,
        session_state,
        model_state,
        "GET",
        f"/v1/sessions/{{session_id}}/models/{{model_id}}/{collection}/"
        f"{quote(name, safe='')}/lineage",
        params={"format": fmt},
        text=text,
    )


def render_lineage(
    model_yaml: str,
    query_yaml: str,
    lineage_type: str,
    name: str | None,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
    theme: str = "dark",
) -> tuple[str, str, dict[str, str] | None, dict[str, str] | None]:
    """The lineage of the picked artefact, or of the current query.

    Returns ``(markdown, raw_mermaid, session_state, model_state)``: the diagram
    as a ```mermaid block to render, and the plain flowchart the .md download
    saves.
    """
    body, error, session_state, model_state = _lineage_request(
        model_yaml, query_yaml, lineage_type, name, dialect, api_url, session_state, model_state
    )
    if body is None:
        return f"**Lineage unavailable:** {error}", "", session_state, model_state
    # Natural size (no useMaxWidth) so the box scrolls and the zoom slider
    # scales; SVG text labels (no htmlLabels) so the .png download can draw the
    # SVG on a canvas, which HTML labels in a foreignObject would taint.
    init = (
        f"%%{{init: {{'theme': '{theme}', "
        "'themeVariables': {'fontFamily': 'Helvetica, Arial, sans-serif'}, "
        "'htmlLabels': false, 'flowchart': {'useMaxWidth': false, 'htmlLabels': false}}}%%"
    )
    raw: str = body["mermaid"]
    return f"```mermaid\n{init}\n{raw}\n```", raw, session_state, model_state


def lineage_turtle(
    model_yaml: str,
    query_yaml: str,
    lineage_type: str,
    name: str | None,
    dialect: str,
    api_url: str,
    session_state: dict[str, str] | None,
    model_state: dict[str, str] | None,
) -> tuple[str, dict[str, str] | None, dict[str, str] | None]:
    """The lineage the tab shows, as Turtle for the .ttl download (empty on failure)."""
    body, error, session_state, model_state = _lineage_request(
        model_yaml,
        query_yaml,
        lineage_type,
        name,
        dialect,
        api_url,
        session_state,
        model_state,
        fmt="turtle",
    )
    if body is None:
        gr.Warning(f"Lineage unavailable: {error}")
        return "", session_state, model_state
    return str(body), session_state, model_state
