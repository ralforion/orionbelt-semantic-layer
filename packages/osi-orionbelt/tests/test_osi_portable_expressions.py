"""Exported metric expressions must compute what OrionBelt computes.

Other Ossie consumers read only the expression, not our extension, so:

* every column reference resolves to ``<dataset>.<field>`` of the document;
* measure filters, totals, synthesized counts and metric-on-metric references
  are spelled out in the SQL;
* what has no faithful expression is left out, warned about, and restored by
  the reverse conversion.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
import sqlglot
from _ossie_expression import dialect_entries
from sqlglot import expressions as exp

import osi_orionbelt.converter as conv
from osi_orionbelt._portable import ossie_ident, sql_ident

_MODEL: dict[str, Any] = {
    "version": 1.0,
    "dataObjects": {
        "Order Lines": {
            "code": "FCT_ORDER_LINES",
            "database": "DW",
            "schema": "SALES",
            "columns": {
                "Line ID": {"code": "LINE_ID", "abstractType": "string", "primaryKey": True},
                "Amount": {"code": "AMT", "abstractType": "float"},
                "Status": {"code": "STATUS", "abstractType": "string"},
                "Line Date": {"code": "LINE_DT", "abstractType": "date"},
                "Customer": {"code": "CUST_ID", "abstractType": "string"},
            },
            "joins": [
                {
                    "joinType": "many-to-one",
                    "joinTo": "Customers",
                    "columnsFrom": ["Customer"],
                    "columnsTo": ["Customer ID"],
                }
            ],
        },
        "Customers": {
            "code": "DIM_CUSTOMERS",
            "database": "DW",
            "schema": "SALES",
            "columns": {
                "Customer ID": {"code": "ID", "abstractType": "string", "primaryKey": True},
                "Country": {"code": "COUNTRY", "abstractType": "string"},
            },
        },
    },
    "dimensions": {
        "Line Date": {
            "dataObject": "Order Lines",
            "column": "Line Date",
            "resultType": "date",
            "timeGrain": "month",
        },
        "Customer Country": {
            "dataObject": "Customers",
            "column": "Country",
            "resultType": "string",
        },
    },
    "measures": {
        "Sales": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
        },
        "US Sales": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
            "filters": [
                {
                    "column": {"dataObject": "Customers", "column": "Country"},
                    "operator": "equals",
                    "values": [{"dataType": "string", "valueString": "US"}],
                },
                {
                    "logic": "or",
                    "negated": True,
                    "filters": [
                        {
                            "column": {"dataObject": "Order Lines", "column": "Status"},
                            "operator": "inlist",
                            "values": [
                                {"dataType": "string", "valueString": "void"},
                                {"dataType": "string", "valueString": "it's test"},
                            ],
                        },
                        {
                            "column": {"dataObject": "Order Lines", "column": "Status"},
                            "operator": "contains",
                            "values": [{"dataType": "string", "valueString": "50%"}],
                        },
                    ],
                },
            ],
        },
        "Void Sales": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
            "filters": [
                {
                    "column": {"dataObject": "Order Lines", "column": "Status"},
                    "operator": "ilike",
                    "values": [{"dataType": "string", "valueString": "VOID\\_%"}],
                },
            ],
        },
        "Total Sales": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
            "total": True,
        },
        "Average Line": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "avg",
            "total": True,
            "defaultValue": 0,
        },
        "Customers Reached": {
            "columns": [{"dataObject": "Order Lines", "column": "Customer"}],
            "resultType": "int",
            "aggregation": "count_distinct",
        },
        "Sales At Fixed Grain": {
            "columns": [{"dataObject": "Order Lines", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
            "grain": {"mode": "FIXED", "include": ["Customer Country"]},
        },
    },
    "metrics": {
        "Sales per Line": {"expression": "{[Sales]} / {[Order Lines Count]}"},
        "US Share": {"expression": "{[US Sales]} / {[Total Sales]}"},
        "US Share Pct": {"expression": "{[US Share]} * 100"},
        "Running Sales": {
            "type": "cumulative",
            "measure": "Sales",
            "timeDimension": "Line Date",
            "partitionBy": ["Customer Country"],
        },
        "Sales Rank": {
            "type": "window",
            "windowFunction": "rank",
            "measure": "Sales",
            "partitionBy": ["Customer Country"],
        },
        "Sales MoM": {
            "type": "period_over_period",
            "expression": "{[Sales]}",
            "periodOverPeriod": {
                "timeDimension": "Line Date",
                "grain": "month",
                "offsetGrain": "month",
                "comparison": "difference",
            },
        },
        "Fixed Grain Share": {"expression": "{[Sales]} / {[Sales At Fixed Grain]}"},
    },
}


def _export(obml: dict[str, Any] = _MODEL) -> tuple[dict[str, Any], list[str]]:
    converter = conv.OBMLtoOSI(copy.deepcopy(obml))
    return converter.convert(), converter.warnings


def _sql(osi: dict[str, Any]) -> dict[str, str]:
    return {
        m["name"]: dialect_entries(m["expression"])[0]["expression"] for m in osi.get("metrics", [])
    }


class TestReferencesResolve:
    def test_every_column_reference_is_a_dataset_field(self) -> None:
        osi, _ = _export()
        model = osi
        fields = {ds["name"]: {f["name"] for f in ds["fields"]} for ds in model["datasets"]}
        for name, sql in _sql(osi).items():
            assert "{[" not in sql, name
            for column in sqlglot.parse_one(sql).find_all(exp.Column):
                assert column.table in fields, (name, column.sql())
                assert column.name in fields[column.table], (name, column.sql())

    def test_dataset_name_with_space_is_quoted(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Sales"] == f"SUM({AMT})"

    def test_sql_ident_always_quotes(self) -> None:
        assert sql_ident("Orders") == '"Orders"'
        assert sql_ident("Order Lines") == '"Order Lines"'
        assert sql_ident('a"b') == '"a""b"'

    @pytest.mark.parametrize(
        ("name", "rendered"),
        [
            ("amount", "amount"),
            ("Amount", "Amount"),
            ("_net_2", "_net_2"),
            ("Order Lines", '"Order Lines"'),
            ("2nd", '"2nd"'),
            ("Order", '"Order"'),
            ("date", '"date"'),
            ("value", '"value"'),
            ('a"b', '"a""b"'),
            ("Größe", '"Größe"'),
        ],
    )
    def test_ossie_ident_quotes_only_what_cannot_be_regular(self, name: str, rendered: str) -> None:
        # The Ossie expression language follows ANSI SQL: a quoted "amount"
        # would match a field declared amount only by exact case, so a regular
        # name is bare; a space, a leading digit or a reserved word is quoted.
        assert ossie_ident(name) == rendered

    def test_reserved_and_mixed_case_names_round_trip(self) -> None:
        obml = copy.deepcopy(_MODEL)
        lines = obml["dataObjects"]["Order Lines"]["columns"]
        lines["value"] = lines.pop("Amount")
        obml["measures"] = {
            "Sales": {
                "columns": [{"dataObject": "Order Lines", "column": "value"}],
                "resultType": "float",
                "aggregation": "sum",
            },
            "Statuses": {
                "columns": [{"dataObject": "Order Lines", "column": "Status"}],
                "resultType": "int",
                "aggregation": "count",
                "distinct": True,
            },
        }
        obml["dimensions"], obml["metrics"] = {}, {}
        osi, _ = _export(obml)
        assert _sql(osi)["Sales"] == 'SUM("Order Lines"."value")'
        assert _sql(osi)["Statuses"] == 'COUNT(DISTINCT "Order Lines".Status)'
        back = conv.OSItoOBML(osi).convert()
        assert back["measures"]["Sales"]["columns"][0]["column"] == "value"
        assert back["measures"]["Statuses"]["columns"][0]["column"] == "Status"

    def test_reserved_word_data_object_parses(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["dataObjects"]["Order"] = obml["dataObjects"].pop("Order Lines")
        obml["measures"] = {
            "Sales": {
                "columns": [{"dataObject": "Order", "column": "Amount"}],
                "resultType": "float",
                "aggregation": "sum",
            }
        }
        obml["dimensions"] = {}
        obml["metrics"] = {}
        osi, _ = _export(obml)
        assert _sql(osi)["Sales"] == 'SUM("Order".Amount)'
        sqlglot.parse_one(_sql(osi)["Sales"])


# Column references as the export writes them: Ossie dataset and field names,
# which are the OBML data object and column names, not the physical codes.
# A name that can be a regular identifier is bare; "Order Lines" cannot.
LINES = '"Order Lines"'
AMT = f"{LINES}.Amount"
STATUS = f"{LINES}.Status"
COUNTRY = "Customers.Country"
# "Line Date" declares resultType: date, so the truncation is cast back to DATE.
MONTH = f"CAST(DATE_TRUNC('month', {LINES}.\"Line Date\") AS DATE)"


class TestSemanticsSpelledOut:
    def test_measure_filters_become_case_when(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["US Sales"] == (
            f"SUM(CASE WHEN {COUNTRY} = 'US' AND NOT ("
            f"({STATUS} IN ('void', 'it''s test')) OR "
            f"({STATUS} LIKE '%50\\%%' ESCAPE '\\')"
            f") THEN {AMT} END)"
        )

    def test_ilike_filter_lowers_both_sides_and_keeps_the_escape(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Void Sales"] == (
            f"SUM(CASE WHEN LOWER({STATUS}) LIKE LOWER('VOID\\_%') ESCAPE '\\' THEN {AMT} END)"
        )

    def test_total_becomes_grand_total_window(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Total Sales"] == f"SUM(SUM({AMT})) OVER ()"

    def test_avg_total_is_exact_and_default_applies(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Average Line"] == (
            f"COALESCE((SUM(SUM({AMT})) OVER () / SUM(COUNT({AMT})) OVER ()), 0)"
        )

    def test_count_distinct(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Customers Reached"] == f"COUNT(DISTINCT {LINES}.Customer)"

    def test_synthesized_count_is_inlined(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Sales per Line"] == f'SUM({AMT}) / COUNT({LINES}."Line ID")'

    def test_metric_on_metric_is_inlined(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["US Share Pct"].startswith("(SUM(CASE WHEN")
        assert _sql(osi)["US Share Pct"].endswith(") * 100")

    def test_cumulative_orders_by_the_truncated_time_dimension(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Running Sales"] == (
            f"SUM(SUM({AMT})) OVER (PARTITION BY {COUNTRY} "
            f"ORDER BY {MONTH} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
        )

    def test_window_metric(self) -> None:
        osi, _ = _export()
        assert _sql(osi)["Sales Rank"] == (
            f"RANK() OVER (PARTITION BY {COUNTRY} ORDER BY SUM({AMT}) DESC)"
        )

    def test_databricks_delegation_is_tagged_databricks(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["measures"] = {"Delegated": {"aggregation": "measure"}}
        obml["metrics"] = {}
        osi, _ = _export(obml)
        dialect = dialect_entries(osi["metrics"][0]["expression"])[0]
        assert dialect == {"dialect": "DATABRICKS", "expression": 'MEASURE("Delegated")'}


class TestExportedSqlRuns:
    """Every exported metric runs in the query OrionBelt would group it by.

    Each dataset is read as an Ossie consumer reads it: its fields, each computed
    by its expression, under the dataset's name. The query groups by the time
    dimension at its grain and the partition dimension, as OrionBelt does.
    """

    @staticmethod
    def _connection() -> Any:
        duckdb = pytest.importorskip("duckdb")
        con = duckdb.connect()
        con.execute(
            "CREATE TABLE fct (LINE_ID VARCHAR, AMT DOUBLE, STATUS VARCHAR, "
            "LINE_DT DATE, CUST_ID VARCHAR)"
        )
        con.execute("CREATE TABLE cust (ID VARCHAR, COUNTRY VARCHAR)")
        con.execute(
            "INSERT INTO fct VALUES ('1', 10, 'ok', DATE '2024-01-05', 'a'), "
            "('2', 20, 'void', DATE '2024-02-05', 'b'), ('3', 5, '50% off', DATE '2024-02-06', 'a')"
        )
        con.execute("INSERT INTO cust VALUES ('a', 'US'), ('b', 'DE')")
        return con

    @staticmethod
    def _dataset(osi: dict[str, Any], name: str, table: str) -> str:
        """The dataset as a subquery projecting each field from its expression."""
        ds = next(d for d in osi["datasets"] if d["name"] == name)
        fields = ", ".join(
            f"{dialect_entries(f['expression'])[0]['expression']} AS {sql_ident(f['name'])}"
            for f in ds["fields"]
        )
        return f"(SELECT {fields} FROM {table}) AS {sql_ident(name)}"

    def test_every_exported_metric_executes(self) -> None:
        con = self._connection()
        osi, _ = _export()
        lines = self._dataset(osi, "Order Lines", "fct")
        customers = self._dataset(osi, "Customers", "cust")
        for name, sql in _sql(osi).items():
            (
                con.execute(
                    f"SELECT {MONTH}, {COUNTRY}, {sql} "
                    f"FROM {lines} LEFT JOIN {customers} "
                    f'ON {LINES}."Customer" = "Customers"."Customer ID" '
                    f"GROUP BY {MONTH}, {COUNTRY}"
                ).fetchall(),
                name,
            )

    def test_window_over_a_window_is_left_out(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"] = {
            "Running Total": {
                "type": "cumulative",
                "measure": "Total Sales",
                "timeDimension": "Line Date",
            },
            "Rank of Running": {
                "type": "window",
                "windowFunction": "rank",
                "measure": "Running Sales",
            },
            "Running Sales": copy.deepcopy(_MODEL["metrics"]["Running Sales"]),
        }
        osi, warnings = _export(obml)
        assert set(_sql(osi)) & {"Running Total", "Rank of Running"} == set()
        assert "Running Sales" in _sql(osi)
        for name in ("Running Total", "Rank of Running"):
            assert any(name in w and "nested window" in w for w in warnings)
        back = conv.OSItoOBML(osi).convert()
        assert back["metrics"] == obml["metrics"]


class TestCumulativeGrouping:
    """A cumulative window is right only in a query grouped by its time dimension
    and ``partitionBy``; the export says so in the metric's ``ai_context``."""

    @staticmethod
    def _instructions(osi: dict[str, Any], name: str) -> str | None:
        metric = next(m for m in osi["metrics"] if m["name"] == name)
        return (metric.get("ai_context") or {}).get("instructions")

    def test_cumulative_names_its_grouping(self) -> None:
        osi, _ = _export()
        text = self._instructions(osi, "Running Sales")
        assert text is not None
        assert "grouped by exactly 'Customer Country' and 'Line Date'" in text

    def test_metric_over_a_cumulative_inherits_it(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"]["Running Sales K"] = {"expression": "{[Running Sales]} / 1000"}
        osi, _ = _export(obml)
        assert self._instructions(osi, "Running Sales K") == self._instructions(
            osi, "Running Sales"
        )

    def test_no_note_without_a_cumulative(self) -> None:
        osi, _ = _export()
        assert self._instructions(osi, "Sales") is None
        assert self._instructions(osi, "US Share Pct") is None

    def test_partition_order_does_not_change_the_grouping(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["dimensions"]["Status"] = {
            "dataObject": "Order Lines",
            "column": "Status",
            "resultType": "string",
        }
        running = {"type": "cumulative", "measure": "Sales", "timeDimension": "Line Date"}
        obml["metrics"]["Running A"] = {**running, "partitionBy": ["Customer Country", "Status"]}
        obml["metrics"]["Running B"] = {**running, "partitionBy": ["Status", "Customer Country"]}
        obml["metrics"]["A Minus B"] = {"expression": "{[Running A]} - {[Running B]}"}
        osi, _ = _export(obml)
        assert "A Minus B" in _sql(osi)
        assert self._instructions(osi, "A Minus B") == (
            "Right only in a query grouped by exactly 'Customer Country', 'Line Date' "
            "and 'Status'. The cumulative window is split by no other dimension: "
            "grouped by one more, it runs across that dimension's groups and the "
            "values are wrong."
        )

    def test_conflicting_groupings_are_left_out(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"]["Running Sales Overall"] = {
            "type": "cumulative",
            "measure": "Sales",
            "timeDimension": "Line Date",
        }
        obml["metrics"]["Country Share Of Running"] = {
            "expression": "{[Running Sales]} / {[Running Sales Overall]}"
        }
        osi, warnings = _export(obml)
        assert "Country Share Of Running" not in _sql(osi)
        assert any("Country Share Of Running" in w and "different groupings" in w for w in warnings)
        back = conv.OSItoOBML(osi).convert()
        assert back["metrics"] == obml["metrics"]

    def test_rolling_over_periods_is_left_out(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"]["Sales 3 Periods"] = {
            "type": "cumulative",
            "measure": "Sales",
            "timeDimension": "Line Date",
            "window": 3,
        }
        osi, warnings = _export(obml)
        assert "Sales 3 Periods" not in _sql(osi)
        assert any("Sales 3 Periods" in w and "periods of the calendar" in w for w in warnings)
        back = conv.OSItoOBML(osi).convert()
        assert back["metrics"]["Sales 3 Periods"] == obml["metrics"]["Sales 3 Periods"]

    def test_the_note_does_not_come_back(self) -> None:
        osi, _ = _export()
        back = conv.OSItoOBML(osi).convert()
        assert back["metrics"]["Running Sales"] == _MODEL["metrics"]["Running Sales"]


class TestReferenceCycles:
    def test_indirect_cycle_is_left_out_not_a_crash(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"] = {
            "A": {"expression": "{[B]} + 1"},
            "B": {"expression": "{[A]} * 2"},
            "Running A": {"type": "cumulative", "measure": "A", "timeDimension": "Line Date"},
        }
        osi, warnings = _export(obml)
        assert set(_sql(osi)) & {"A", "B", "Running A"} == set()
        for name in ("A", "B", "Running A"):
            assert any(f"'{name}'" in w and "not exported" in w for w in warnings), name
        assert conv.OSItoOBML(osi).convert()["metrics"] == obml["metrics"]


class TestNotPortableIsLeftOut:
    @pytest.mark.parametrize(
        ("name", "reason"),
        [
            ("Sales MoM", "date spine"),
            ("Sales At Fixed Grain", "grain"),
            ("Fixed Grain Share", "grain"),
        ],
    )
    def test_left_out_and_warned(self, name: str, reason: str) -> None:
        osi, warnings = _export()
        assert name not in _sql(osi)
        assert any(name in w and reason in w for w in warnings)

    def test_moving_aggregate_window_metric_is_left_out(self) -> None:
        # Its frame is split by every other dimension of the query, which the
        # expression cannot name; the custom extension still carries it back.
        obml = copy.deepcopy(_MODEL)
        obml["metrics"]["Sales Moving Avg"] = {
            "type": "window",
            "windowFunction": "avg",
            "measure": "Sales",
            "timeDimension": "Line Date",
            "frame": {"preceding": 2},
        }
        osi, warnings = _export(obml)
        assert "Sales Moving Avg" not in _sql(osi)
        assert any("Sales Moving Avg" in w and "every other dimension" in w for w in warnings)
        back = conv.OSItoOBML(osi).convert()
        assert back["metrics"]["Sales Moving Avg"] == obml["metrics"]["Sales Moving Avg"]

    def test_unknown_measure_reference_is_left_out(self) -> None:
        obml = copy.deepcopy(_MODEL)
        obml["metrics"] = {"Broken": {"expression": "{[Nope]} * 2"}}
        osi, warnings = _export(obml)
        assert "Broken" not in _sql(osi)
        assert any("Broken" in w and "Nope" in w for w in warnings)

    def test_count_without_single_primary_key_is_left_out(self) -> None:
        obml = copy.deepcopy(_MODEL)
        del obml["dataObjects"]["Order Lines"]["columns"]["Line ID"]["primaryKey"]
        osi, warnings = _export(obml)
        assert "Sales per Line" not in _sql(osi)
        assert any("Sales per Line" in w and "primary key" in w for w in warnings)


class TestRoundTrip:
    def test_measures_metrics_and_column_names_survive(self) -> None:
        osi, _ = _export()
        back = conv.OSItoOBML(osi).convert()
        assert back["measures"] == _MODEL["measures"]
        assert back["metrics"] == _MODEL["metrics"]
        for do_name, do_obj in _MODEL["dataObjects"].items():
            assert list(back["dataObjects"][do_name]["columns"]) == list(do_obj["columns"])
        assert back["dataObjects"]["Order Lines"]["joins"][0]["columnsFrom"] == ["Customer"]
        assert back["dataObjects"]["Order Lines"]["joins"][0]["columnsTo"] == ["Customer ID"]
        assert back["dimensions"]["Customer Country"]["column"] == "Country"

    def test_left_out_entities_ride_in_the_model_extension(self) -> None:
        osi, _ = _export()
        ext = next(e for e in osi["nonportable_extensions"] if e["vendor_name"] == "ORIONBELT")
        kept = ext["data"]["obml_unexported"]
        assert set(kept["metrics"]) == {"Sales MoM", "Fixed Grain Share"}
        assert set(kept["measures"]) == {"Sales At Fixed Grain"}


class TestFlatDocument:
    def test_flat_document_imports(self) -> None:
        """Current Apache Ossie documents put the model at the root."""
        flat = {
            "version": "0.2.0.dev0",
            "name": "shop",
            "datasets": [
                {
                    "name": "orders",
                    "source": "db.s.orders",
                    "primary_key": ["id"],
                    "fields": [
                        {
                            "name": "id",
                            "expression": {
                                "dialects": [{"dialect": "ANSI_SQL", "expression": "id"}]
                            },
                        },
                        {
                            "name": "amount",
                            "expression": {
                                "dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}]
                            },
                        },
                    ],
                }
            ],
            "metrics": [
                {
                    "name": "revenue",
                    "expression": {
                        "dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]
                    },
                }
            ],
        }
        obml = conv.OSItoOBML(flat).convert()
        assert obml["measures"]["revenue"]["columns"] == [
            {"dataObject": "orders", "column": "amount"}
        ]

    def test_document_without_a_model_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="No semantic model"):
            conv.OSItoOBML({"version": "0.2.0.dev0", "name": "x"}).convert()


def _one_object_model(object_name: str, columns: dict[str, str]) -> dict[str, Any]:
    """One data object with a SUM measure per column, column name -> code."""
    return {
        "version": 1.0,
        "dataObjects": {
            object_name: {
                "code": "fct",
                "columns": {
                    name: {"code": code, "abstractType": "float"} for name, code in columns.items()
                },
            }
        },
        "measures": {
            f"Total {name}": {
                "columns": [{"dataObject": object_name, "column": name}],
                "resultType": "float",
                "aggregation": "sum",
            }
            for name in columns
        },
    }


def _run_on_duckdb(osi: dict[str, Any]) -> dict[str, Any]:
    """Each exported metric over its dataset read as its fields, as a consumer does."""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE TABLE fct (A DOUBLE, B DOUBLE)")
    con.execute("INSERT INTO fct VALUES (1, 10), (2, 20)")
    ds = osi["datasets"][0]
    fields = ", ".join(
        f"{dialect_entries(f['expression'])[0]['expression']} AS {sql_ident(f['name'])}"
        for f in ds["fields"]
    )
    source = f"(SELECT {fields} FROM fct) AS {sql_ident(ds['name'])}"
    return {
        name: con.execute(f"SELECT {sql} FROM {source}").fetchone()[0]
        for name, sql in _sql(osi).items()
    }


class TestParserKeywordsStayQuoted:
    # A regular name DuckDB or sqlglot will not read bare is quoted in its
    # normalized (upper case) form, which matches it; ``Left`` is reserved in
    # SQL:2023, so it cannot be regular and is quoted as written.
    @pytest.mark.parametrize(
        ("name", "quoted"),
        [("Qualify", "QUALIFY"), ("Limit", "LIMIT"), ("Pivot", "PIVOT"), ("Left", "Left")],
    )
    def test_keyword_data_object_is_quoted_and_runs(self, name: str, quoted: str) -> None:
        osi, _ = _export(_one_object_model(name, {"Amount": "A"}))
        sql = _sql(osi)["Total Amount"]
        assert sql == f'SUM("{quoted}".Amount)'
        sqlglot.parse_one(sql)
        assert _run_on_duckdb(osi) == {"Total Amount": 3}

    @pytest.mark.parametrize("name", ["Qualify", "Left"])
    def test_keyword_field_round_trip(self, name: str) -> None:
        obml = _one_object_model("Orders", {name: "A"})
        obml["metrics"] = {"Twice": {"expression": f"{{[Total {name}]}} * 2"}}
        osi, _ = _export(obml)
        for metric in osi["metrics"]:
            metric["nonportable_extensions"] = []
        back = conv.OSItoOBML(osi).convert()
        columns = [c for m in back["measures"].values() for c in m.get("columns", [])]
        assert columns == [{"dataObject": "Orders", "column": name}]


class TestNamesDifferingOnlyByCase:
    def test_both_are_quoted_and_stay_distinct(self) -> None:
        osi, warnings = _export(
            _one_object_model("Orders", {"Amount": "A", "amount": "B", "Qty": "B"})
        )
        assert _sql(osi)["Total Amount"] == 'SUM(Orders."Amount")'
        assert _sql(osi)["Total amount"] == 'SUM(Orders."amount")'
        assert _sql(osi)["Total Qty"] == "SUM(Orders.Qty)"
        assert any("['Amount', 'amount'] differ only by case" in w for w in warnings)
        # Not run on DuckDB: it matches even quoted identifiers regardless of
        # case, so no DuckDB relation can carry both fields.

    def test_round_trip_keeps_each_column(self) -> None:
        osi, _ = _export(_one_object_model("Orders", {"Amount": "A", "amount": "B"}))
        back = conv.OSItoOBML(osi).convert()
        assert back["measures"]["Total Amount"]["columns"][0]["column"] == "Amount"
        assert back["measures"]["Total amount"]["columns"][0]["column"] == "amount"

    def test_data_objects_differing_by_case_are_quoted(self) -> None:
        obml = _one_object_model("Orders", {"Amount": "A"})
        other = _one_object_model("ORDERS", {"Amount": "B"})
        obml["dataObjects"].update(other["dataObjects"])
        obml["measures"]["Upper Total"] = {
            "columns": [{"dataObject": "ORDERS", "column": "Amount"}],
            "resultType": "float",
            "aggregation": "sum",
        }
        osi, _ = _export(obml)
        assert _sql(osi)["Total Amount"] == 'SUM("Orders".Amount)'
        assert _sql(osi)["Upper Total"] == 'SUM("ORDERS".Amount)'
