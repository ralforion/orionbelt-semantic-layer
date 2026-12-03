# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A filterContext measure in a query that spans facts.

A filterContext is a differently filtered scan of the measure's fact, which
``filter_wrap`` builds as a CTE and joins back on the query's dimensions. Under
a multi-fact plan it had nothing to scan: the measure was planned into a UNION
ALL leg, and the wrapper then tried to re-read the composite - whose legs had
already applied the query's filters and whose columns are the projected
measures rather than the fact's.

The measure never belonged in the union. It reads one fact, at one grain, under
its own filters, and joins back on the dimensions - which is a star query, and
which is what the wrapper now plans it as.
"""

from __future__ import annotations

import duckdb
import pytest

from orionbelt.compiler.pipeline import CompilationPipeline
from orionbelt.compiler.resolution import ResolutionError
from orionbelt.models.query import (
    CoalesceDimension,
    FilterOperator,
    QueryFilter,
    QueryObject,
    QuerySelect,
)
from orionbelt.models.semantic import SemanticModel
from orionbelt.parser.loader import TrackedLoader
from orionbelt.parser.resolver import ReferenceResolver

PIPELINE = CompilationPipeline()

MODEL_YAML = """\
version: 1.0

dataObjects:
  Dates:
    code: DATES
    database: WH
    schema: PUBLIC
    columns:
      Date Key: {code: DATE_KEY, abstractType: int, primaryKey: true}
      Month: {code: MONTH, abstractType: int}
      Day: {code: DAY, abstractType: int}

  Products:
    code: PRODUCTS
    database: WH
    schema: PUBLIC
    columns:
      Product Key: {code: PRODUCT_KEY, abstractType: int, primaryKey: true}
      Stock On Hand: {code: STOCK, abstractType: float}

  Stores:
    code: STORES
    database: WH
    schema: PUBLIC
    columns:
      Store Key: {code: STORE_KEY, abstractType: int, primaryKey: true}
      Store Name: {code: STORE_NAME, abstractType: string}

  Sales:
    code: SALES
    database: WH
    schema: PUBLIC
    columns:
      Date Key: {code: DATE_KEY, abstractType: int}
      Store Key: {code: STORE_KEY, abstractType: int}
      Product Key: {code: PRODUCT_KEY, abstractType: int}
      Amount: {code: AMOUNT, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [Date Key]
        columnsTo: [Date Key]
      - joinType: many-to-one
        joinTo: Stores
        columnsFrom: [Store Key]
        columnsTo: [Store Key]
      - joinType: many-to-one
        joinTo: Products
        columnsFrom: [Product Key]
        columnsTo: [Product Key]

  Refunds:
    code: REFUNDS
    database: WH
    schema: PUBLIC
    columns:
      Date Key: {code: DATE_KEY, abstractType: int}
      Refund: {code: REFUND, abstractType: float}
    joins:
      - joinType: many-to-one
        joinTo: Dates
        columnsFrom: [Date Key]
        columnsTo: [Date Key]

dimensions:
  Month: {dataObject: Dates, column: Month, resultType: int}
  Day: {dataObject: Dates, column: Day, resultType: int}
  Store Name: {dataObject: Stores, column: Store Name, resultType: string}

measures:
  Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
  Refund Amount:
    columns: [{dataObject: Refunds, column: Refund}]
    resultType: float
    aggregation: sum
  Unfiltered Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
    filterContext:
      mode: FIXED
  Revenue Any Day:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
    filterContext:
      mode: RELATIVE
      exclude: [Day]
  Grand Unfiltered Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
    total: true
    filterContext:
      mode: FIXED
  North Revenue:
    columns: [{dataObject: Sales, column: Amount}]
    resultType: float
    aggregation: sum
    filterContext:
      mode: FIXED
      include:
        - field: Store Name
          op: "="
          value: North
  Stock:
    columns: [{dataObject: Products, column: Stock On Hand}]
    resultType: float
    aggregation: sum
  Grand Stock:
    columns: [{dataObject: Products, column: Stock On Hand}]
    resultType: float
    aggregation: sum
    total: true
  Fixed Stock:
    columns: [{dataObject: Products, column: Stock On Hand}]
    resultType: float
    aggregation: sum
    grain: {mode: FIXED, keepOnly: []}
  Fanned Stock:
    columns: [{dataObject: Products, column: Stock On Hand}]
    resultType: float
    aggregation: sum
    allowFanOut: true
  Unfiltered Stock:
    columns: [{dataObject: Products, column: Stock On Hand}]
    resultType: float
    aggregation: sum
    filterContext:
      mode: FIXED
  Unfiltered Refunds:
    columns: [{dataObject: Refunds, column: Refund}]
    resultType: float
    aggregation: sum
    filterContext:
      mode: FIXED

metrics:
  Revenue Share:
    expression: "{[Revenue]} / {[Unfiltered Revenue]}"
"""


def _model(static: str = "") -> SemanticModel:
    raw, source_map = TrackedLoader().load_string(MODEL_YAML + static)
    model, result = ReferenceResolver().resolve(raw, source_map)
    assert result.valid, result.errors
    return model


def _sql(measures: list[str], dimensions: list[str] | None = None, static: str = "") -> str:
    return PIPELINE.compile(
        QueryObject(
            select=QuerySelect(
                dimensions=["Month"] if dimensions is None else dimensions, measures=measures
            ),
            where=[QueryFilter(field="Day", op=FilterOperator.EQUALS, value=1)],
        ),
        _model(static),
        "duckdb",
    ).sql


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute('CREATE SCHEMA "PUBLIC"')
    con.execute('CREATE TABLE "PUBLIC"."DATES" (DATE_KEY INT, MONTH INT, DAY INT)')
    con.execute('CREATE TABLE "PUBLIC"."STORES" (STORE_KEY INT, STORE_NAME VARCHAR)')
    con.execute(
        'CREATE TABLE "PUBLIC"."SALES" '
        "(DATE_KEY INT, STORE_KEY INT, PRODUCT_KEY INT, AMOUNT DOUBLE)"
    )
    con.execute('CREATE TABLE "PUBLIC"."PRODUCTS" (PRODUCT_KEY INT, STOCK DOUBLE)')
    # Product 1 is sold twice, so its stock must count once, not twice.
    con.execute('INSERT INTO "PUBLIC"."PRODUCTS" VALUES (1, 100.0), (2, 110.0)')
    con.execute('CREATE TABLE "PUBLIC"."REFUNDS" (DATE_KEY INT, REFUND DOUBLE)')
    con.execute('INSERT INTO "PUBLIC"."DATES" VALUES (1, 1, 1), (2, 1, 2), (3, 2, 1)')
    con.execute("INSERT INTO \"PUBLIC\".\"STORES\" VALUES (1, 'North'), (2, 'South')")
    # Month 1: 2 on the filtered day, 38 on another. Month 2: 5, all on day 1.
    con.execute(
        'INSERT INTO "PUBLIC"."SALES" VALUES (1, 1, 1, 2.0), (2, 1, 1, 38.0), (3, 2, 2, 5.0)'
    )
    con.execute('INSERT INTO "PUBLIC"."REFUNDS" VALUES (1, 1.0), (3, 4.0)')
    return con


def _keyed(
    measures: list[str], dimensions: list[str] | None = None, static: str = ""
) -> dict[tuple, dict[str, float | None]]:
    """Rows as ``{dimension tuple: {measure: value}}``, for queries whose row
    sets differ - a union brings rows one fact alone would not have."""
    dims = ["Month"] if dimensions is None else dimensions
    result = _connect().execute(_sql(measures, dimensions, static)).fetchdf()
    out: dict[tuple, dict[str, float | None]] = {}
    for row in result.to_dict("records"):
        key = tuple(None if _is_null(row[d]) else row[d] for d in dims)
        out[key] = {name: None if _is_null(row[name]) else float(row[name]) for name in measures}
    return out


def _is_null(value: object) -> bool:
    return value is None or (isinstance(value, float) and value != value)


def _rows(measures: list[str], dimensions: list[str] | None = None) -> dict[str, list[float]]:
    dims = ["Month"] if dimensions is None else dimensions
    result = _connect().execute(_sql(measures, dimensions)).fetchdf()
    if dims:
        result = result.sort_values(dims).reset_index(drop=True)
    return {name: [float(v) for v in result[name]] for name in measures}


_FILTER_CONTEXTS = ["Unfiltered Revenue", "Revenue Any Day", "Grand Unfiltered Revenue"]


class TestTheValueDoesNotDependOnWhatElseIsSelected:
    """The oracle. A filterContext measure reads one fact under its own
    filters; a measure from another fact changes how the *rest* of the query is
    planned and must not change that. Anything that leaves the measure in the
    union, drops its context, or applies the query's filters to it breaks this
    equality without anyone having to predict how."""

    @pytest.mark.parametrize("measure", _FILTER_CONTEXTS)
    def test_alone_and_alongside_another_fact(self, measure: str) -> None:
        assert _rows([measure, "Refund Amount"])[measure] == _rows([measure])[measure]

    @pytest.mark.parametrize("measure", _FILTER_CONTEXTS)
    def test_at_a_grain_only_one_fact_reaches(self, measure: str) -> None:
        """``Store Name`` hangs off Sales, which the refunds leg cannot reach.
        The union adds rows for the refunds under a NULL store, so the row
        *sets* differ - but every row the isolated measure answers on its own
        has to keep its answer here."""
        dims = ["Month", "Store Name"]
        alone = _keyed([measure], dims)
        together = _keyed([measure, "Refund Amount"], dims)
        assert {k: v[measure] for k, v in together.items() if k in alone} == {
            k: v[measure] for k, v in alone.items()
        }
        # ...and the extra rows are the refunds', with no store and no revenue.
        assert all(k[1] is None for k in together.keys() - alone.keys())

    def test_two_contexts_over_two_facts(self) -> None:
        """One isolated measure per fact, in one multi-fact query."""
        together = _rows(["Unfiltered Revenue", "Unfiltered Refunds"])
        assert together["Unfiltered Revenue"] == _rows(["Unfiltered Revenue"])["Unfiltered Revenue"]
        assert together["Unfiltered Refunds"] == _rows(["Unfiltered Refunds"])["Unfiltered Refunds"]

    def test_an_include_filter_gets_its_own_join(self) -> None:
        """``include:`` adds a filter of the context's own, on a column no
        other part of the query reads. The scan is resolved for itself, so it
        joins what that filter needs - North's sales are 40 of month 1's, and
        month 2 has no North store at all."""
        for measures in (
            ["North Revenue"],
            ["North Revenue", "Refund Amount"],
            ["Revenue", "North Revenue", "Refund Amount"],
        ):
            rows = _keyed(measures)
            assert rows[(1,)]["North Revenue"] == 40.0
            assert rows[(2,)]["North Revenue"] is None
        assert '"PUBLIC"."STORES"' in _sql(["Revenue", "North Revenue", "Refund Amount"])

    def test_a_metric_over_it_too(self) -> None:
        direct = _rows(["Revenue", "Unfiltered Revenue", "Refund Amount"])
        share = _rows(["Revenue Share", "Refund Amount"])["Revenue Share"]
        expected = [
            n / d for n, d in zip(direct["Revenue"], direct["Unfiltered Revenue"], strict=True)
        ]
        assert [round(v, 6) for v in share] == [round(v, 6) for v in expected]

    def test_the_context_is_doing_something(self) -> None:
        """The equalities above are only worth something if the context changes
        the number: month 1 holds 2 on the filtered day out of 40."""
        assert _rows(["Revenue", "Unfiltered Revenue", "Refund Amount"]) == {
            "Revenue": [2.0, 5.0],
            "Unfiltered Revenue": [40.0, 5.0],
            "Refund Amount": [1.0, 4.0],
        }


# A static filter on the refunds: month 1's refund of 1 is left out.
_REFUNDS_OVER_2 = "filters:\n  - {dataObject: Refunds, column: Refund, operator: gt, value: 2}\n"


class TestAStaticFilterOnTheOtherFact:
    """A static filter applies where relevant: one on the refunds is the
    refunds leg's. The revenue's scan applied it too, kept by a context that
    drops only the day, and named a table that scan does not read."""

    @pytest.mark.parametrize("measure", _FILTER_CONTEXTS)
    def test_alone_and_alongside_the_other_fact(self, measure: str) -> None:
        together = _keyed([measure, "Refund Amount"], static=_REFUNDS_OVER_2)
        alone = _keyed([measure], static=_REFUNDS_OVER_2)
        assert {k: v[measure] for k, v in together.items()} == {
            k: v[measure] for k, v in alone.items()
        }
        assert {k: v["Refund Amount"] for k, v in together.items()} == {(1,): None, (2,): 4.0}

    @staticmethod
    def _compiled(static: str) -> object:
        return PIPELINE.compile(
            QueryObject(
                select=QuerySelect(
                    dimensions=["Month"], measures=["Revenue Any Day", "Refund Amount"]
                )
            ),
            _model(static),
            "duckdb",
        )

    def test_the_skipped_filter_names_the_measure_its_leg_is_kept_for(self) -> None:
        """The sales leg carries the month for 'Revenue Any Day' and has no
        measure of its own: the warning named none ("this query")."""
        result = self._compiled(_REFUNDS_OVER_2)

        assert any(
            "the fact behind 'Revenue Any Day' cannot reach 'Refunds'" in w.message
            for w in result.warnings  # type: ignore[attr-defined]
        )

    def test_an_enforced_one_names_it_in_the_refusal(self) -> None:
        """It read "the fact behind  cannot reach 'Refunds'", naming nothing."""
        enforced = _REFUNDS_OVER_2.replace("value: 2}", "value: 2, enforce: always}")

        with pytest.raises(ResolutionError) as caught:
            self._compiled(enforced)

        (error,) = caught.value.errors
        assert error.code == "STATIC_FILTER_UNREACHABLE"
        assert "the fact behind 'Revenue Any Day' cannot reach 'Refunds'" in error.message


# Two facts in the union, plus the isolated measure - the shape the wrapper has
# to keep out of it.
_MULTI_FACT = ["Revenue", "Refund Amount", "Unfiltered Revenue"]


class TestTheShapeOfThePlan:
    def test_the_plan_is_still_multi_fact(self) -> None:
        assert "UNION ALL" in _sql(_MULTI_FACT)

    def test_the_isolated_fact_still_earns_a_leg(self) -> None:
        """Its measure is gone from the union but its fact is not. The union is
        what makes a dimension only that fact reaches available at all,
        NULL-padded in the others, so dropping the leg would leave the query
        unable to group by one."""
        sql = _sql(["Unfiltered Revenue", "Refund Amount"], ["Month", "Store Name"])
        assert "UNION ALL" in sql
        composite = sql.split('"fc_0" AS')[0]
        assert '"Stores"."STORE_NAME"' in composite
        assert '"Unfiltered Revenue"' not in composite

    def test_the_isolated_measure_is_not_in_the_union(self) -> None:
        sql = _sql(_MULTI_FACT)
        composite = sql.split('"fc_0" AS')[0]
        assert '"Unfiltered Revenue"' not in composite

    def test_the_isolated_scan_reads_the_fact(self) -> None:
        sql = _sql(_MULTI_FACT)
        fc_block = sql.split('"fc_0" AS')[1].split("\n)")[0]
        assert '"PUBLIC"."SALES"' in fc_block
        assert "composite_01" not in fc_block

    def test_that_scan_does_not_carry_the_query_filter(self) -> None:
        sql = _sql(_MULTI_FACT)
        fc_block = sql.split('"fc_0" AS')[1].split("\n)")[0]
        assert '"Dates"."DAY" = 1' not in fc_block

    def test_the_composite_is_unchanged_by_its_presence(self) -> None:
        """Adding an isolated measure must not alter how the rest is planned."""
        with_fc = _sql(["Revenue", "Refund Amount", "Unfiltered Revenue"])
        without = _sql(["Revenue", "Refund Amount"])
        assert (
            with_fc.split('"fc_0" AS')[0]
            .split('"composite_01" AS')[1]
            .startswith(without.split('"composite_01" AS')[1].split("\n)")[0])
        )

    def test_a_single_fact_query_is_unchanged(self) -> None:
        sql = _sql(["Revenue", "Unfiltered Revenue"])
        assert "UNION ALL" not in sql
        assert '"main" AS' in sql and '"fc_0" AS' in sql


class TestWhatIsStillRefused:
    def test_a_grain_the_isolated_fact_cannot_reach(self) -> None:
        """``fc_N`` groups by the dimensions it joins back on, so an isolated
        measure on Refunds cannot be asked for by store - refunds have none.
        Refused by the reachability rule that already governs this, naming the
        object and what to do about it, rather than by a rule of its own."""
        with pytest.raises(ResolutionError) as exc:
            _sql(["Unfiltered Refunds", "Revenue"], ["Month", "Store Name"])
        message = str(exc.value)
        assert "'Stores'" in message
        assert "queried independently" in message


class TestTheScanIsPlannedLikeAnyOtherQuery:
    """It is a query, so it goes through the phases a query goes through. This
    was the one place in the compiler that planned one without them."""

    def test_a_one_side_measure_is_deduplicated(self) -> None:
        """``Stock On Hand`` sits on the *one* side of Sales -> Products, so a
        product sold twice must contribute its stock once. Month 1 holds both
        of product 1's sales: 100 deduplicated, 200 summed per sale. Planning
        the scan straight past the phase that detects that gave the 200 -
        silently, and only in a multi-fact query."""
        assert _rows(["Unfiltered Stock", "Refund Amount"])["Unfiltered Stock"] == [100.0, 110.0]

    def test_it_agrees_with_the_same_query_on_one_fact(self) -> None:
        """The scan is the same either way, so the other fact's presence
        cannot move it."""
        assert (
            _rows(["Unfiltered Stock", "Refund Amount"])["Unfiltered Stock"]
            == _rows(["Unfiltered Stock", "Revenue"])["Unfiltered Stock"]
        )

    def test_the_scan_is_grouped_where_the_join_replicates(self) -> None:
        sql = _sql(["Unfiltered Stock", "Refund Amount"])
        assert '"PUBLIC"."PRODUCTS"' in sql


class TestALegForAFactThatCarriesNoDimension:
    """A leg's FROM is not its key but the common root of that key and the
    dimensions the key reaches. Keyed at a fact that reaches none of them, the
    leg projects nothing at all and degenerates to ``SELECT *`` - so the leg
    left standing for an isolated measure is rooted where that measure's own
    leg would have been."""

    def test_it_compiles_and_pads_the_other_fact(self) -> None:
        """``Stock`` reads Products, which reaches no dimension; ``Region``
        lives on Sales. One leg carries the grain and the other pads it, which
        is what the union is for."""
        rows = _keyed(["Unfiltered Stock", "Refund Amount"], ["Store Name"])
        # North sold product 1 twice: its stock counts once.
        assert rows[("North",)]["Unfiltered Stock"] == 100.0
        assert rows[("South",)]["Unfiltered Stock"] == 110.0
        assert rows[(None,)]["Refund Amount"] == 5.0

    def test_the_leg_is_rooted_where_the_grain_is(self) -> None:
        sql = _sql(["Unfiltered Stock", "Refund Amount"], ["Store Name"])
        composite = sql.split('"fc_0" AS')[0]
        assert "SELECT *" not in composite
        assert '"Stores"."STORE_NAME"' in composite


class TestALegProjectsWhatItsFromCanReach:
    """A leg's FROM is its *lead* - the common root of its key and what that
    key reaches - not the key itself. The dimensions it projected were decided
    from the key, so a leg keyed at a measure's source on the one side of a
    join (``Products``, which reaches nothing) NULL-padded dimensions its own
    FROM could produce, and every row of it collapsed into one NULL group.
    Nothing to do with filterContext: the measure only has to be in a union.
    """

    def test_a_one_side_measure_keeps_the_grain(self) -> None:
        """``Fanned Stock`` declares the duplication intentional, which is what
        makes a one-side measure answerable in a union at all - see below."""
        assert _keyed(["Fanned Stock", "Refund Amount"]) == {
            (1,): {"Fanned Stock": 100.0, "Refund Amount": 1.0},
            (2,): {"Fanned Stock": 110.0, "Refund Amount": 4.0},
        }

    def test_it_agrees_with_the_single_fact_plan(self) -> None:
        """The other fact changes how the query is planned; it must not change
        which group this measure's value lands in."""
        together = _keyed(["Fanned Stock", "Refund Amount"])
        alone = _keyed(["Fanned Stock"])
        assert {k: v["Fanned Stock"] for k, v in together.items()} == {
            k: v["Fanned Stock"] for k, v in alone.items()
        }

    def test_the_leg_projects_the_dimension(self) -> None:
        leg = _sql(["Fanned Stock", "Refund Amount"]).split("UNION ALL")[0]
        assert '"Dates"."MONTH" AS "Month"' in leg


class TestAOneSideMeasureInAUnionIsDeduplicated:
    """The legs project the values to aggregate rather than aggregating them,
    so a measure on the *one* side of a replicating join would be summed once
    per row of the many side. Resolution cannot see it - its join steps are the
    base object's, and the step that replicates lives inside a leg - so the
    CFL planner flags the first row of each object row per group in that leg,
    and the outer aggregate reads only flagged rows.
    """

    @staticmethod
    def _unfiltered(dimensions: list[str], extra_sale: str | None = None) -> list[tuple]:
        """Without the day filter the helpers apply, which would drop product
        1's second sale: then there is nothing to deduplicate."""
        sql = PIPELINE.compile(
            QueryObject(
                select=QuerySelect(
                    dimensions=dimensions, measures=["Stock", "Products Count", "Refund Amount"]
                )
            ),
            _model(),
            "duckdb",
        ).sql
        con = _connect()
        if extra_sale:
            con.execute(f'INSERT INTO "PUBLIC"."SALES" VALUES {extra_sale}')
        return sorted(
            tuple(None if v is None else float(v) for v in row)
            for row in con.execute(sql).fetchall()
        )

    def test_it_is_answered_as_on_one_fact(self) -> None:
        """Product 1 sold twice in month 1 counts once: 100, not 200, and one
        product (a ``COUNT(1)``), not two."""
        assert self._unfiltered(["Month"]) == [(1.0, 100.0, 1.0, 1.0), (2.0, 110.0, 1.0, 4.0)]

    def test_at_no_grain(self) -> None:
        assert self._unfiltered([]) == [(210.0, 2.0, 5.0)]

    def test_a_sale_of_a_missing_product_is_no_product(self) -> None:
        """The join finds no product row: its NULL key is not one of the
        products' rows, so it is never flagged first."""
        assert self._unfiltered(["Month"], "(3, 1, 9, 1.0)") == [
            (1.0, 100.0, 1.0, 1.0),
            (2.0, 110.0, 1.0, 4.0),
        ]

    def test_a_coalesced_dimension_partitions_as_the_query_groups(self) -> None:
        """Product 1 sells on two days of month 1, and ``COALESCE(Month, Day)``
        is the month: one output group, so one first row, not one per day."""
        sql = PIPELINE.compile(
            QueryObject(
                select=QuerySelect(
                    dimensions=[CoalesceDimension(coalesce=["Month", "Day"], alias="When")],
                    measures=["Stock", "Products Count", "Refund Amount"],
                )
            ),
            _model(),
            "duckdb",
        ).sql
        rows = sorted(_connect().execute(sql).fetchall())
        assert [tuple(float(v) for v in row) for row in rows] == [
            (1.0, 100.0, 1.0, 1.0),
            (2.0, 110.0, 1.0, 4.0),
        ]

    @pytest.mark.parametrize(
        ("measures", "grouping"),
        [
            (["Grand Stock", "Refund Amount"], None),
            (["Fixed Stock", "Refund Amount"], None),
            (["Stock", "Refund Amount"], "rollup"),
        ],
    )
    def test_a_coarser_grain_is_refused(self, measures: list[str], grouping: str | None) -> None:
        """The flags deduplicate at the query's grain. A total or a rollup
        combines its groups, which overlap: product 1 sold in both months
        would count twice (310 for 210)."""
        with pytest.raises(ResolutionError, match="grain"):
            PIPELINE.compile(
                QueryObject(
                    select=QuerySelect(dimensions=["Month"], measures=measures),
                    grouping=grouping,
                ),
                _model(),
                "duckdb",
            )

    def test_the_owning_leg_flags_its_first_rows(self) -> None:
        sql = _sql(["Stock", "Refund Amount"])
        assert "ROW_NUMBER() OVER" in sql
        assert '"Stock__first" = 1' in sql

    def test_the_same_measure_alone_is_answered(self) -> None:
        """One fact, one plan, and the dedup pass that goes with it."""
        assert _rows(["Stock"])["Stock"] == [100.0, 110.0]

    def test_declaring_the_fan_out_intentional_answers_it(self) -> None:
        """Which is what the refusal points the author at."""
        assert _rows(["Fanned Stock", "Refund Amount"])["Fanned Stock"] == [100.0, 110.0]

    def test_an_isolated_one_is_answered_because_its_scan_is_a_query(self) -> None:
        """A filterContext scan is planned in its own right, so it gets the
        dedup pass - the union's problem is not its problem."""
        assert _rows(["Unfiltered Stock", "Refund Amount"])["Unfiltered Stock"] == [100.0, 110.0]


class TestScansAreGroupedByTheFactTheyRead:
    """Each group becomes one scan planned over what it reads, so measures on
    independent facts cannot share one - there is no single fact to plan it
    against. They shared a group whenever the query had no dimension to force
    them apart, and the scan projected an aggregate over a table its own FROM
    did not have."""

    def test_two_facts_at_no_grain(self) -> None:
        rows = _rows(["Unfiltered Revenue", "Unfiltered Refunds"], [])
        assert rows == {"Unfiltered Revenue": [45.0], "Unfiltered Refunds": [5.0]}

    def test_each_gets_its_own_scan(self) -> None:
        sql = _sql(["Unfiltered Revenue", "Unfiltered Refunds"], [])
        assert '"fc_0" AS' in sql and '"fc_1" AS' in sql

    def test_and_at_a_grain_too(self) -> None:
        together = _rows(["Unfiltered Revenue", "Unfiltered Refunds"])
        assert together["Unfiltered Revenue"] == _rows(["Unfiltered Revenue"])["Unfiltered Revenue"]
        assert together["Unfiltered Refunds"] == _rows(["Unfiltered Refunds"])["Unfiltered Refunds"]


class TestTheScansWarningsAreTheQuerysWarnings:
    """The scan is planned in its own right, warnings included. Left on the
    sub-query they went nowhere: the same measure warned of a fan trap when
    selected plainly and said nothing behind a filterContext."""

    @staticmethod
    def _warnings(measures: list[str]) -> list[str]:
        return [
            w.code
            for w in PIPELINE.compile(
                QueryObject(
                    select=QuerySelect(dimensions=["Month"], measures=measures),
                    where=[QueryFilter(field="Day", op=FilterOperator.EQUALS, value=1)],
                ),
                _model(),
                "duckdb",
            ).warnings
        ]

    def test_a_fan_trap_is_reported_either_way(self) -> None:
        assert self._warnings(["Stock"]) == self._warnings(["Unfiltered Stock"]) != []

    def test_a_measure_with_nothing_to_warn_about_is_quiet(self) -> None:
        assert self._warnings(["Unfiltered Revenue"]) == []
