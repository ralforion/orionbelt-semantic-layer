# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""An aggregate of one column answers the same beside a measure of another fact.

The multi-fact plan aggregates the column of a union, and a dialect writes a date
or a float by its type: a ``DISTINCT`` list sorted by its own value needs both
written alike, and a float in a list needs every digit. A boolean that is summed
is a number before the union, and has to stay one in it. A counted value reaches the
count as it is: cast on the way, distinct values were one, or a text was refused.
"""

from __future__ import annotations

import pytest

from orionbelt.models.query import QueryObject
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

from .conftest import VendorTarget
from .test_reaggregate_exec import SCHEMAS, _create, _run

pytestmark = pytest.mark.docker

MODEL_YAML = """
version: "1.0"
name: multi_fact_types
dataObjects:
  Visits:
    code: typed_visits
    schema: '{schema}'
    columns:
      Visit ID: {{code: id, abstractType: string, primaryKey: true}}
      Day: {{code: visited, abstractType: date}}
      Units: {{code: units, abstractType: int}}
      Paid: {{code: paid, abstractType: boolean}}
      Price: {{code: price, abstractType: decimal}}
      Serial: {{code: serial, abstractType: int}}
  Returns:
    code: typed_returns
    schema: '{schema}'
    columns:
      Return ID: {{code: id, abstractType: string, primaryKey: true}}
      Refund: {{code: refund, abstractType: int}}
  Accounts:
    code: typed_returns
    schema: '{schema}'
    columns:
      Account ID: {{code: id, abstractType: string, primaryKey: true}}
measures:
  Buyers:
    columns: [{{dataObject: Accounts, column: Account ID}}]
    aggregation: count_distinct
    resultType: int
  Refunds:
    columns: [{{dataObject: Returns, column: Refund}}]
    aggregation: sum
    resultType: int
"""

MEASURES = {
    "First Day": ("[Day]", "min", "resultType: date"),
    "Last Day": ("[Day]", "max", "resultType: date"),
    "Days": ("[Day]", "count_distinct", "resultType: int"),
    "Day List": ("[Day]", "listagg", "resultType: string, distinct: true"),
    "Unit List": ("[Units]", "listagg", "resultType: string, distinct: true"),
    "Paid Visits": ("[Paid]", "sum", "resultType: int"),
    "Paid Share": ("[Paid]", "avg", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Any Paid": ("[Paid]", "max", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Paid Spread": ("[Paid]", "stddev", 'resultType: float, dataType: "decimal(18, 2)"'),
    "Paid Units": ("[Units, Paid]", "count_distinct", "resultType: int"),
    "Prices": ("[Price]", "count_distinct", "resultType: int"),
    "Serials": ("[Serial]", "count_distinct", "resultType: int"),
    "Priced Serials": ("[Price, Serial]", "count_distinct", "resultType: int"),
    "Price Values": ("{[Visits].[Price]}", "count_distinct", "resultType: int"),
    "Doubled": ("{[Visits].[Price]} * 2", "count_distinct", "resultType: int"),
    "Visit Values": ("{[Visits].[Visit ID]}", "count_distinct", "resultType: int"),
    "Visit Rows": ("{[Visits].[Visit ID]}", "count", "resultType: int"),
    "Codes": ("upper({[Visits].[Visit ID]})", "count_distinct", "resultType: int"),
    "Day Values": ("{[Visits].[Day]}", "count_distinct", "resultType: int"),
}

#: A boolean, and its two values, as each engine takes them in a CAST.
BOOLEANS = {
    "bigquery": ("BOOL", "true", "false"),
    "clickhouse": ("Bool", "true", "false"),
    "mysql": ("SIGNED", "1", "0"),
    "mssql": ("BIT", "1", "0"),
}


def _model(yaml: str) -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(yaml)
    model, resolution = ReferenceResolver().resolve(raw, source_map)
    assert resolution.valid, resolution.errors
    return model


def _measure(name: str, value: str, aggregation: str, result: str) -> str:
    """The YAML of a measure over an expression, or over ``[columns]``."""
    if "{" in value:
        source = f"expression: '{value}'"
    else:
        refs = [f"{{dataObject: Visits, column: {c}}}" for c in value.strip("[]").split(", ")]
        source = f"columns: [{', '.join(refs)}]"
        if aggregation == "listagg":
            source += f", withinGroup: {{column: {refs[0]}, order: ASC}}"
    return f"  {name}: {{{source}, aggregation: {aggregation}, {result}}}\n"


def _assert_same_beside_another_fact(target: VendorTarget) -> None:
    boolean, yes, no = BOOLEANS.get(target.dialect, ("BOOLEAN", "true", "false"))
    decimal = "BIGNUMERIC" if target.dialect == "bigquery" else "DECIMAL(24, 12)"
    columns: list[tuple[str, int | str]] = [
        ("id", 0),
        ("visited", 3),
        ("units", 2),
        ("paid", boolean),
        ("price", decimal),
        ("serial", 2),
    ]
    visits = [
        ("v1", "2026-01-02", 3, yes, "1.200000000001", 9007199254740993),
        ("v2", "2026-01-01", 12, no, "1.200000000002", 9007199254740992),
        ("v3", "2026-01-02", 3, yes, "1.4", 1),
    ]
    _create(target, "typed_visits", columns, visits)
    _create(target, "typed_returns", [("id", 0), ("refund", 2)], [("r1", 5), ("r2", 7)])
    yaml = MODEL_YAML.format(schema=SCHEMAS.get(target.dialect, ""))
    yaml += "".join(_measure(name, *parts) for name, parts in MEASURES.items())
    model = _model(yaml)
    names = list(MEASURES)
    if target.dialect in ("bigquery", "dremio"):  # they list no dates, alone either
        names = [name for name in names if not name.endswith("List")]
    if target.dialect == "mssql":  # nor a distinct list
        distinct = {n for n, parts in MEASURES.items() if "distinct: true" in parts[2]}
        names = [n for n in names if MEASURES[n][1] != "listagg" or n not in distinct]
    others = ["Refunds", "Buyers"]
    (alone,), (beside,) = (
        _run(target, model, QueryObject.model_validate({"select": {"measures": measures}}))
        for measures in (names, [*others, *names])
    )
    assert {name: beside[name.lower()] for name in names} == {
        name: alone[name.lower()] for name in names
    }
    assert [int(beside[name.lower()]) for name in others] == [12, 2]
    assert [int(alone[name]) for name in ("prices", "serials", "price values")] == [3, 3, 3]


VENDORS = [
    "duckdb",
    "postgres",
    "mysql",
    "clickhouse",
    "mssql",
    "oracle",
    "bigquery",
    "snowflake",
    "databricks",
    "dremio",
]


@pytest.mark.parametrize("vendor", VENDORS)
def test_an_aggregate_is_the_same_beside_another_fact(
    vendor: str, request: pytest.FixtureRequest
) -> None:
    _assert_same_beside_another_fact(request.getfixturevalue(f"vendor_{vendor}"))


NATIVE_TYPES = [
    # native type, declared as, two values, how many the type tells apart
    ("uuid", "string", f"{0:032x}", f"{1:032x}", 2),
    ("jsonb", "json", "1", "1.0", 1),
    ("jsonb", "string", "1", "1.0", 1),
    ("json", "json", "1", "1.0", 2),
    ("json", "string", "1", "1.0", 2),
    ("interval", "string", "1 day", "24:00:00", 1),
    ("inet", "string", "10.0.0.1", "10.0.0.2", 2),
    ("text", "string", "a", "A", 2),
    ("integer", "int", "1", "2", 2),
    ("numeric(40, 20)", "decimal", "1.00000000000000000001", "1.00000000000000000002", 2),
]


@pytest.mark.parametrize(("native", "declared", "one", "two", "distinct"), NATIVE_TYPES)
@pytest.mark.parametrize("place", [0, 1, 2])
def test_postgres_counts_a_native_type(
    vendor_postgres: VendorTarget,
    native: str,
    declared: str,
    one: str,
    two: str,
    distinct: int,
    place: int,
) -> None:
    """The model declares a string, a document or a number, and values are told apart
    by the type they have, wherever their fact stands among the others."""
    rows = [(1, one), (2, two), (3, two)]
    _create(vendor_postgres, "native_values", [("id", 2), ("val", native)], rows)
    _create(vendor_postgres, "native_others", [("id", 2)], [(1,), (2,)])
    value = "{[V].[Val]}"
    sources = {
        "Column": "columns: [{dataObject: V, column: Val}]",
        "Value": f"expression: '{value}'",
    }
    if declared in ("int", "decimal"):
        # A written text beside a number is a number to Postgres.
        sources["Case"] = f"expression: 'CASE WHEN {value} IS NULL THEN ''0'' ELSE {value} END'"
    measures = "".join(
        f"  {name} {how}: {{{source}, aggregation: {how}, resultType: int}}\n"
        for name, source in sources.items()
        for how in ("count", "count_distinct")
    )
    model = _model(f"""
version: 1.0
dataObjects:
  V: {{code: native_values, columns: {{Val: {{code: val, abstractType: {declared}}}}}}}
  A: {{code: native_others, columns: {{Id: {{code: id, abstractType: int}}}}}}
  B: {{code: native_others, columns: {{Id: {{code: id, abstractType: int}}}}}}
measures:
  Sum A: {{columns: [{{dataObject: A, column: Id}}], aggregation: sum, resultType: int}}
  Sum B: {{columns: [{{dataObject: B, column: Id}}], aggregation: sum, resultType: int}}
{measures}""")
    for source in sources:
        counts = {f"{source} count": 3, f"{source} count_distinct": distinct}
        names = ["Sum A", "Sum B"]
        names[place:place] = counts
        query = QueryObject.model_validate({"select": {"measures": names}})
        (row,) = _run(vendor_postgres, model, query)
        assert {name: int(row[name.lower()]) for name in names} == {"Sum A": 3, "Sum B": 3} | counts


LISTS_YAML = """
version: 1.0
dataObjects:
  A:
    code: listed_values
    schema: '{schema}'
    columns:
      Name: {{code: name, abstractType: string}}
      Raw: {{code: raw, abstractType: int}}
      Rate: {{code: rate, abstractType: decimal}}
      Size: {{expression: "abs({{Raw}})", abstractType: int}}
      Fixed: {{expression: "'fixed'", abstractType: string}}
      Document: {{expression: "to_json({{Name}})", abstractType: json}}
  B:
    code: listed_values
    schema: '{schema}'
    columns: {{Raw: {{code: raw, abstractType: int}}}}
measures:
  Sum B: {{columns: [{{dataObject: B, column: Raw}}], aggregation: sum, resultType: int}}
  Fixed Count:
    columns: [{{dataObject: A, column: Fixed}}]
    aggregation: count_distinct
    resultType: int
"""


def _list(name: str, column: str, order: str = "", kept: str = "") -> str:
    """The YAML of a distinct list, ordered by its own column, of the rows *kept*."""
    source = f"{{dataObject: A, column: {column}}}"
    lines = [f"columns: [{source}]", "aggregation: listagg", "distinct: true", "resultType: string"]
    if order:
        lines.append(f"withinGroup: {{column: {source}, order: {order}}}")
    if kept:
        kept_column = "{dataObject: A, column: Raw}"
        lines.append(
            f"filters: [{{column: {kept_column}, operator: gt,"
            f" values: [{{dataType: int, valueInt: {kept}}}]}}]"
        )
    return f"  {name}:\n" + "".join(f"    {line}\n" for line in lines)


def _lists(target: VendorTarget, measures: dict[str, str | None]) -> None:
    """Each list of *measures* is the text given, alone and beside another fact."""
    rate = "numeric" if target.dialect == "postgres" else 1
    _create(
        target,
        "listed_values",
        [("name", 0), ("raw", 2), ("rate", rate)],
        [("b", 9, "1.0"), ("a", 10, "1.00"), ("a", 10, "1.0"), ("z", -10, "1.0")],
    )
    yaml = LISTS_YAML.format(schema=SCHEMAS.get(target.dialect, "")) + "".join(measures)
    model = _model(yaml)
    for definition, expected in measures.items():
        name = definition.split(":")[0].strip()
        for others in ([], ["Sum B"]):
            query = QueryObject.model_validate({"select": {"measures": [*others, name]}})
            (row,) = _run(target, model, query)
            assert row[name.lower()] == expected, (name, others)


# SQL Server has no distinct list.
@pytest.mark.parametrize("vendor", [v for v in VENDORS if v != "mssql"])
def test_a_filtered_distinct_list_keeps_its_order(
    vendor: str, request: pytest.FixtureRequest
) -> None:
    """``DISTINCT`` orders by what it lists, which is the filtered value."""
    _lists(
        request.getfixturevalue(f"vendor_{vendor}"),
        {
            _list("Up", "Name", "ASC", "0"): "a,b",
            _list("Down", "Name", "DESC", "0"): "b,a",
            _list("All", "Name", "ASC"): "a,b,z",
        },
    )


def test_postgres_lists_distinct_values_not_their_texts(vendor_postgres: VendorTarget) -> None:
    """``STRING_AGG`` takes text only: 10 is before 9 there, and 1.0 is not 1.00."""
    _lists(
        vendor_postgres,
        {
            _list("Raws", "Raw", "ASC"): "-10,9,10",
            _list("Kept", "Raw", "DESC", "0"): "10,9",
            _list("Sizes", "Size", "ASC"): "9,10",
            _list("None", "Size", "ASC", "99"): None,
            _list("Fixed List", "Fixed", "ASC"): "fixed",
            _list("Documents", "Document", "ASC", "0"): '"a","b"',
        },
    )
    # Which of the two spellings of one number is listed is not defined.
    model = _model(LISTS_YAML.format(schema="") + _list("Rates", "Rate"))
    for others in ([], ["Sum B"]):
        names = [*others, "Rates", "Fixed Count"]
        query = QueryObject.model_validate({"select": {"measures": names}})
        (row,) = _run(vendor_postgres, model, query)
        assert row["rates"] in ("1.0", "1.00") and int(row["fixed count"]) == 1


@pytest.mark.parametrize("native", ["json", "jsonb"])
@pytest.mark.parametrize("declared", ["json", "string"])
def test_postgres_tells_json_expressions_apart(
    vendor_postgres: VendorTarget, native: str, declared: str
) -> None:
    """An expression over a ``json`` is one, which has no equality: listed by its
    text. ``length`` of it is a number, and stays one."""
    rows = [("[1]", None), (None, "[1]"), ("[10, 11]", "[2]")]
    _create(vendor_postgres, "json_values", [("part", native), ("code", native)], rows)
    both = "coalesce({[J].[Part]}, {[J].[Code]})"
    chosen = "CASE WHEN {[J].[Part]} IS NULL THEN {[J].[Code]} ELSE {[J].[Part]} END"
    size = "json_array_length({[J].[Part]})" if native == "json" else "1"
    lists = {"Both": both, "Chosen": chosen, "Built": f"to_json({both})", "Size": size}
    kept = "filters: [{column: {dataObject: J, column: Code}, operator: set}]"
    measures = "".join(
        f"  {name}: {{expression: '{value}', aggregation: listagg, distinct: true,"
        f" resultType: string}}\n"
        f"  {name} Kept: {{expression: '{value}', aggregation: listagg, distinct: true,"
        f" resultType: string, {kept}}}\n"
        for name, value in lists.items()
    )
    model = _model(f"""
version: 1.0
dataObjects:
  J:
    code: json_values
    columns:
      Part: {{code: part, abstractType: {declared}}}
      Code: {{code: code, abstractType: {declared}}}
  B: {{code: json_values, columns: {{Part: {{code: part, abstractType: {declared}}}}}}}
measures:
  Rows B: {{columns: [{{dataObject: B, column: Part}}], aggregation: count, resultType: int}}
  Count Both: {{expression: '{both}', aggregation: count_distinct, resultType: int}}
{measures}""")
    names = [name for value in lists for name in (value, f"{value} Kept")]
    expected = {name: "[1],[10, 11]" for name in names}
    expected |= (
        {"Size": "1,2", "Size Kept": "2"}
        if native == "json"
        else dict.fromkeys(("Size", "Size Kept"), "1")
    )
    for others in ([], ["Rows B"]):
        query = QueryObject.model_validate({"select": {"measures": [*others, *names]}})
        (row,) = _run(vendor_postgres, model, query)
        assert {name: row[name.lower()] for name in names} == expected
    if (native, declared) != ("json", "string"):  # what it is does not show there
        query = QueryObject.model_validate({"select": {"measures": ["Rows B", "Count Both"]}})
        assert int(_run(vendor_postgres, model, query)[0]["count both"]) == 2
