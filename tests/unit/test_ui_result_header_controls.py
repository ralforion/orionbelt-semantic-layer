# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Query Results headers: a cycling sort icon, and a filter icon with a ✕.

The header JS reads two states the server writes after every run (the
``orderBy`` and the click-added filters) and sends ``column|action|nonce`` back,
which :func:`_apply_header_signal` turns into a rewritten query.
"""

from __future__ import annotations

import json

import pytest
import yaml

pytest.importorskip("gradio", reason="gradio required by the UI handlers")

from orionbelt.ui import handlers  # noqa: E402
from orionbelt.ui.handlers import (  # noqa: E402
    _apply_header_signal,
    filter_state_str,
    header_states,
    query_parse_problem,
    remove_cell_filter,
)

QUERY = """\
select:
  dimensions:
    - Product Name
    - Client Name
  measures:
    - Total Sales
where:
  - field: Country Name
    op: in
    value: [Germany, France, Italy]
  - field: Client Name
    op: equals
    value: Kai Garcia
  - field: Product Name
    op: notset
having:
  - field: Total Sales
    op: equals
    value: 100
orderBy:
  - field: Total Sales
    direction: desc
"""


def _where_fields(query: str) -> list[str]:
    return [w["field"] for w in yaml.safe_load(query).get("where") or []]


def test_filter_state_lists_each_click_filter_by_column() -> None:
    assert json.loads(filter_state_str(QUERY)) == {
        "Client Name": "Client Name = Kai Garcia",
        "Product Name": "Product Name IS NULL",
        "Total Sales": "Total Sales = 100",
    }


def test_filter_state_leaves_out_the_querys_own_filters() -> None:
    """``Country Name in [...]`` was written by hand: no ✕ to remove it."""
    assert "Country Name" not in json.loads(filter_state_str(QUERY))


def test_filter_state_of_a_query_without_click_filters_is_empty() -> None:
    assert json.loads(filter_state_str("select:\n  measures: [Total Sales]\n")) == {}
    assert json.loads(filter_state_str("select: [\n")) == {}  # does not parse


def test_filter_state_keeps_any_character_in_a_value() -> None:
    query = "where:\n  - field: Client Name\n    op: equals\n    value: 'a|b\\n\"c\"'\n"
    assert json.loads(filter_state_str(query)) == {"Client Name": 'Client Name = a|b\\n"c"'}


def test_removing_one_columns_filter_keeps_the_others() -> None:
    out = remove_cell_filter(QUERY, "Client Name")
    assert _where_fields(out) == ["Country Name", "Product Name"]
    assert yaml.safe_load(out)["having"] == [{"field": "Total Sales", "op": "equals", "value": 100}]


def test_removing_a_measure_filter_drops_an_emptied_having() -> None:
    out = remove_cell_filter(QUERY, "Total Sales")
    assert "having" not in yaml.safe_load(out)
    assert _where_fields(out) == ["Country Name", "Client Name", "Product Name"]


def test_removing_a_filter_never_touches_the_querys_own() -> None:
    assert remove_cell_filter(QUERY, "Country Name") == remove_cell_filter(QUERY, "Nobody")
    assert "Country Name" in _where_fields(remove_cell_filter(QUERY, "Country Name"))


def test_clear_all_still_removes_every_click_filter() -> None:
    out = remove_cell_filter(QUERY)
    assert _where_fields(out) == ["Country Name"]
    assert "having" not in yaml.safe_load(out)


@pytest.mark.parametrize(
    ("action", "order_by"),
    [
        (
            "asc",
            [
                {"field": "Total Sales", "direction": "desc"},
                {"field": "Client Name", "direction": "asc"},
            ],
        ),
        (
            "desc",
            [
                {"field": "Total Sales", "direction": "desc"},
                {"field": "Client Name", "direction": "desc"},
            ],
        ),
        ("clear", [{"field": "Total Sales", "direction": "desc"}]),
    ],
)
def test_the_sort_icon_cycles_a_column(action: str, order_by: list[dict[str, str]]) -> None:
    out = _apply_header_signal(QUERY, f"Client Name|{action}|1700000000")
    assert yaml.safe_load(out)["orderBy"] == order_by


def test_clearing_the_last_sort_drops_order_by() -> None:
    out = _apply_header_signal(QUERY, "Total Sales|clear|1")
    assert "orderBy" not in yaml.safe_load(out)


def test_the_x_beside_a_filter_icon_removes_that_filter() -> None:
    out = _apply_header_signal(QUERY, "Client Name|unfilter|1")
    assert _where_fields(out) == ["Country Name", "Product Name"]


@pytest.mark.parametrize("signal", ["", None, "|asc|1", "Client Name"])
def test_a_malformed_signal_leaves_the_query_alone(signal: str | None) -> None:
    assert _apply_header_signal(QUERY, signal) == QUERY


def test_header_states_after_a_run() -> None:
    sort_state, filter_state = header_states(QUERY)
    assert sort_state == "Total Sales|desc"
    assert set(json.loads(filter_state)) == {"Client Name", "Product Name", "Total Sales"}


def test_a_query_that_parses_has_no_parse_problem() -> None:
    assert query_parse_problem(QUERY) is None
    assert query_parse_problem("") is None


def test_a_query_that_does_not_parse_names_its_line() -> None:
    """ "measures:" one space deeper than "dimensions:" (the reported case)."""
    broken = QUERY.replace("\n  measures:", "\n   measures:")
    assert query_parse_problem(broken) == "line 5"


@pytest.mark.parametrize(
    ("order_by", "state"),
    [
        ("  - field: Total Sales\n", "Total Sales|asc"),  # as the query runs it
        ("  - field: Total Sales\n    direction: DESC\n", "Total Sales|desc"),
    ],
)
def test_sort_state_reads_the_direction_the_query_runs(order_by: str, state: str) -> None:
    """An omitted direction is ascending: the next click then sorts descending."""
    query = "select:\n  measures: [Total Sales]\norderBy:\n" + order_by
    assert header_states(query)[0] == state
    out = _apply_header_signal(query, "Total Sales|desc|1")
    assert yaml.safe_load(out)["orderBy"] == [{"field": "Total Sales", "direction": "desc"}]


def test_a_query_loaded_from_a_file_is_checked_for_the_title() -> None:
    """Loading a file replaces the editor's text without a blur.

    The parse check has to follow it, or a fixed query kept the orange
    "does not parse" title of the one it replaced.
    """
    from unittest.mock import patch

    from orionbelt.ui import app as ui_app

    with (
        patch.object(ui_app, "_fetch_settings", return_value={"_unreachable": True}),
        patch.object(ui_app, "_fetch_dialects", return_value=["duckdb"]),
    ):
        blocks = ui_app.create_blocks(default_api_url="http://example.invalid")
    ids = {getattr(b, "elem_id", None): block_id for block_id, b in blocks.blocks.items()}
    fns = list(blocks.fns.values())
    (upload,) = [f for f in fns if (ids["ob-query-bridge"], "change") in map(tuple, f.targets)]
    followers = [f for f in fns if f.trigger_after == upload._id]
    assert [f.name for f in followers] == ["_highlight_pickers"]
    assert ids["ob-query"] in [o._id for o in followers[0].outputs]


RAW_QUERY = """\
select:
  fields:
    - Events.a__b
    - Events__a.b
"""


@pytest.mark.parametrize(
    ("dialect", "header", "field"),
    [
        ("bigquery", "Events__a__b", "Events.a__b"),
        ("bigquery", "Events__a__b_2", "Events__a.b"),  # the name met again
        ("duckdb", "Events__a.b", "Events__a.b"),
        (None, "Events.a__b", "Events.a__b"),
    ],
)
def test_a_raw_columns_sort_names_its_field(dialect: str | None, header: str, field: str) -> None:
    """A raw field's column is named as its engine names it, ``Events__a__b`` on
    BigQuery, which takes no dot in a column's name; an ``orderBy`` names the
    field. Sorting by the header's name was refused ('ORDER BY field
    'Events__a__b' is not a dimension in the query's SELECT')."""
    out = _apply_header_signal(RAW_QUERY, f"{header}|desc|1", dialect)
    assert yaml.safe_load(out)["orderBy"] == [{"field": field, "direction": "desc"}]
    meta = f"dialect: {dialect}\n" if dialect else None
    assert header_states(out, meta)[0] == f"{header}|desc"


@pytest.mark.parametrize(
    ("dropdown", "ran_in", "header", "state"),
    [
        # A model whose data source is BigQuery, the dropdown on the API's DuckDB.
        ("duckdb", "bigquery", "Events__a__b_2", "Events__a__b_2|desc"),
        # A federated query, combined in DuckDB, the dropdown on BigQuery.
        ("bigquery", "duckdb", "Events__a.b", "Events__a.b|desc"),
    ],
)
def test_a_raw_column_is_named_as_its_result_names_it(
    monkeypatch: pytest.MonkeyPatch, dropdown: str, ran_in: str, header: str, state: str
) -> None:
    """The result's own dialect names its columns, which its Response Metadata
    reports, not the SQL Dialect dropdown's: the column was sorted by its own
    name, and the header's icon looked for a name the result does not have."""
    meta = f"dialect: {ran_in}\nrow_count: 3\n"
    result = ("sql", "", None, None, None, None, "", None, "", meta)
    monkeypatch.setattr(handlers, "execute_query", lambda *args, **kwargs: result)
    out = handlers.header_action_and_execute(
        f"{header}|desc|1", RAW_QUERY, "", dropdown, "", None, None, meta
    )
    assert yaml.safe_load(out[0])["orderBy"] == [{"field": "Events__a.b", "direction": "desc"}]
    assert out[-2] == state
