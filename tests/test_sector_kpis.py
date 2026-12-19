"""Sector KPI resolution, EDGAR provenance, memo citations, and valuation dispatch."""

from __future__ import annotations

import pytest

from tradingagents.agents.schemas import PortfolioRating, ResearchPlan
from tradingagents.research.numeric_screen import run_numeric_screen
from tradingagents.research.sector_kpis import (
    attach_sector_kpis,
    build_edgar_library,
    classify_group_kpis,
    format_kpi_detail,
    framework_id,
    group_spec,
    load_sector_kpis,
    memo_citation_failures,
    resolve_kpi_group,
    run_group_valuation,
)


def _cfg():
    import copy

    from tradingagents.default_config import DEFAULT_CONFIG

    return copy.deepcopy(DEFAULT_CONFIG)


def _good(**overrides):
    row = {
        "fcf_yield": 0.08,
        "roic": 0.18,
        "net_debt_to_ebitda": 0.6,
        "sbc_adjusted_fcf": 50.0,
        "fcf_conversion": 0.9,
    }
    row.update(overrides)
    return row


def _fact(tag_values, *, unit="USD", instant=False):
    rows = []
    for year, value in tag_values:
        item = {
            "end": f"{year}-12-31",
            "val": value,
            "form": "10-K",
            "fp": "FY",
            "fy": year,
        }
        if not instant:
            item["start"] = f"{year}-01-01"
        rows.append(item)
    return {"units": {unit: rows}}


def _by_metric(kpis):
    return {row["metric"]: row for row in kpis}


@pytest.mark.unit
class TestKpiGroupResolution:
    def test_spec_maps_every_target_and_keeps_forty_groups(self):
        document = load_sector_kpis()
        groups = document["groups"]
        assert len(groups) == 40
        assert document["resolution"]["order"] == [
            "ticker_map",
            "basket 2 in basket2_tabs -> biotech_basket2",
            "tab_cluster_map ('Tab/Cluster')",
            "cluster_map",
            "tab_map",
            "baseline",
        ]
        assert {str(tab).strip().casefold() for tab in document["resolution"]["basket2_tabs"]} == {
            "healthcare",
            "catalysts",
        }
        assert "Distribution" not in document["resolution"]["cluster_map"]
        for mapping in (
            document["resolution"]["ticker_map"],
            document["resolution"]["tab_cluster_map"],
            document["resolution"]["cluster_map"],
            document["resolution"]["tab_map"],
        ):
            assert set(mapping.values()) <= set(groups)

    def test_precedence_is_basket_then_cluster_then_tab_then_baseline(self):
        outside = resolve_kpi_group(basket="2", cluster="Large banks", tab="Financials")
        assert outside.group == "banks"
        assert outside.rule == "cluster_map"

        spaced = resolve_kpi_group(basket="  BASKET_2 ", cluster="Large banks", tab=" healthcare ")
        assert spaced.group == "biotech_basket2"
        assert spaced.rule == "basket2"

        cluster = resolve_kpi_group(basket="1", cluster="  large   BANKS ", tab="Healthcare")
        assert cluster.group == "banks"
        assert cluster.rule == "cluster_map"
        assert cluster.matched == "Large banks"

        tab = resolve_kpi_group(basket="1", cluster="not a real cluster", tab=" healthcare ")
        assert tab.group == "pharma_large"
        assert tab.rule == "tab_map"
        assert tab.matched == "Healthcare"

        baseline = resolve_kpi_group(basket="1", cluster="not a cluster", tab="not a tab")
        assert baseline.group == "baseline"
        assert baseline.rule == "baseline"
        assert baseline.matched is None

    def test_screen_uses_universe_metadata(self):
        result = run_numeric_screen(
            ["MDGL", "JPM", "LLY", "ZZZZ"],
            lambda ticker: _good(),
            config=_cfg(),
            as_of="2026-06-01",
        )
        rows = {row.ticker: row for row in result.passed + result.rejected + result.data_gap}
        assert rows["MDGL"].extra["kpi_group"] == "biotech_basket2"
        assert rows["MDGL"].extra["kpi_group_rule"] == "basket2"
        assert rows["JPM"].extra["kpi_group"] == "banks"
        assert rows["JPM"].extra["kpi_group_rule"] == "cluster_map"
        assert rows["LLY"].extra["kpi_group"] == "pharma_large"
        assert rows["LLY"].extra["kpi_group_rule"] == "cluster_map"
        assert rows["ZZZZ"].extra["kpi_group"] == "baseline"
        assert rows["ZZZZ"].extra["kpi_group_rule"] == "baseline"

    def test_named_universe_rows_follow_the_scoped_order(self):
        from tradingagents.research.universe import load_universe, universe_path

        by_ticker = {row.ticker: row for row in load_universe(universe_path(_cfg()))}
        expected = {
            "INTC": "semis",
            "COIN": "brokers_wealth",
            "FAST": "waste_rails_distribution",
            "MCK": "drug_distributors",
        }
        for ticker, group in expected.items():
            row = by_ticker[ticker]
            resolved = resolve_kpi_group(
                ticker=ticker, basket=row.basket, cluster=row.cluster, tab=row.tab
            )
            assert resolved.group == group, ticker

        distribution = resolve_kpi_group(
            basket="1",
            cluster="  distribution ",
            tab=" HEALTHCARE ",
        )
        assert distribution.group == "drug_distributors"
        assert distribution.rule == "tab_cluster_map"

    def test_basket2_biotech_is_limited_to_healthcare_and_catalysts(self):
        from tradingagents.research.universe import load_universe, universe_path

        allowed = {"healthcare", "catalysts"}
        rows = load_universe(universe_path(_cfg()))
        # No fixed count: the universe grows. Guard non-empty and no duplicates.
        assert rows and len({row.ticker for row in rows}) == len(rows)
        outside = []
        for row in rows:
            resolved = resolve_kpi_group(
                ticker=row.ticker, basket=row.basket, cluster=row.cluster, tab=row.tab
            )
            if row.tab.strip().casefold() not in allowed and resolved.group == "biotech_basket2":
                outside.append(row.ticker)
        assert outside == []

    def test_every_universe_cluster_is_mapped(self):
        from tradingagents.research.sector_kpis import _norm, load_sector_kpis
        from tradingagents.research.universe import load_universe, universe_path

        rows = load_universe(universe_path(_cfg()))
        # No fixed count: the universe grows. Guard non-empty and no duplicates.
        assert rows and len({row.ticker for row in rows}) == len(rows)
        spec = load_sector_kpis()
        groups = set(spec["groups"])
        mapped = {_norm(key) for key in spec["resolution"]["cluster_map"]}
        for key in spec["resolution"]["tab_cluster_map"]:
            _tab, cluster = str(key).split("/", 1)
            mapped.add(_norm(cluster))
        missing = sorted({row.cluster.strip() for row in rows if _norm(row.cluster) not in mapped})
        assert missing == []
        explicit = {"ticker_map", "basket2", "tab_cluster_map", "cluster_map"}
        assert len({row.ticker for row in rows}) == len(rows)
        for row in rows:
            resolved = resolve_kpi_group(
                ticker=row.ticker, basket=row.basket, cluster=row.cluster, tab=row.tab
            )
            assert resolved.group in groups
            assert resolved.rule in explicit
        by_ticker = {row.ticker: row for row in rows}
        for ticker in ("CRWV", "IREN", "MSTR", "NBIS"):
            row = by_ticker[ticker]
            resolved = resolve_kpi_group(
                ticker=row.ticker, basket=row.basket, cluster=row.cluster, tab=row.tab
            )
            assert resolved.group != "biotech_basket2"
            assert row.screen_basket() == "basket_2"
        tech_storage = resolve_kpi_group(basket="1", cluster="Storage", tab="Technology")
        reit_storage = resolve_kpi_group(basket="1", cluster="Storage", tab="Real Estate")
        assert tech_storage.group == "semis" and tech_storage.rule == "tab_cluster_map"
        assert reit_storage.group == "reits" and reit_storage.rule == "tab_cluster_map"
        mortgage = resolve_kpi_group(basket="1", cluster="Mortgage REITs", tab="Financials")
        assert mortgage.group == "reits" and mortgage.rule == "cluster_map"

    def test_new_foreign_filers_are_manual_and_basket_2_skips_fcf(self):
        from tradingagents.research.numeric_screen import MANUAL_COVERAGE_TICKERS

        foreign = {"SKHY", "NBIS", "ECO", "NOK", "SAP", "ONON", "MFG", "BBD", "SBLK", "ARM"}
        assert foreign <= MANUAL_COVERAGE_TICKERS
        assert "IREN" not in MANUAL_COVERAGE_TICKERS
        screened = run_numeric_screen(
            ["CRWV", "IREN", "NBIS", "MSTR"],
            lambda ticker: {
                **_good(sbc_adjusted_fcf=-5, fcf_conversion=0.1),
                "annual_form": "10-K",
            },
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["NBIS"].outcome == "manual_coverage"
        for ticker in ("CRWV", "IREN", "MSTR"):
            assert by_ticker[ticker].outcome != "manual_coverage"
            assert by_ticker[ticker].catalyst is True
            assert not any("sbc_adjusted_fcf" in reason or "fcf_conversion" in reason for reason in by_ticker[ticker].reasons)


@pytest.mark.unit
class TestEdgarKpiProvenance:
    def test_group_source_split_matches_the_spec_notes(self):
        banks = {row["text"]: row["source"] for row in classify_group_kpis("banks")}
        assert banks["NII growth and NII/assets (NIM proxy)"] == "edgar"
        assert banks["deposit beta"] == "memo"
        assert banks["CET1 and excess capital"] == "memo"
        assert banks["loan-to-deposit"] == "edgar"
        assert banks["unrealized securities losses (AOCI) as % of TBV"] == "edgar"

        software = {row["text"]: row["source"] for row in classify_group_kpis("software")}
        assert software["RPO and current RPO growth"] == "edgar"
        assert software["SBC % of revenue"] == "edgar"
        assert software["ARR and growth"] == "memo"
        assert software["net and gross revenue retention"] == "memo"

        retail = {row["text"]: row["source"] for row in classify_group_kpis("retail")}
        assert retail["inventory turnover and days"] == "edgar"
        assert retail["GMROI"] == "edgar"
        assert retail["same-store sales split into traffic vs ticket"] == "memo"

        assert all(row["source"] == "memo" for row in classify_group_kpis("alt_managers"))
        assert all(row["source"] == "memo" for row in classify_group_kpis("biotech_basket2"))
        baseline = {row["text"]: row["source"] for row in classify_group_kpis("baseline")}
        assert baseline["FCF margin, ROIC, net debt/EBITDA, share count change, forward P/E vs history, EPS revision direction"] == "edgar"

    def test_newest_tag_wins_for_inventory_rpo_capex_and_nii(self):
        gaap = {
            "InventoryNet": _fact([(2015, 999.0)], instant=True),
            "InventoryFinishedGoods": _fact([(2024, 80.0), (2025, 100.0)], instant=True),
            "CostOfGoodsAndServicesSold": _fact([(2015, 1.0), (2025, 365.0)]),
            "RevenueFromContractWithCustomerExcludingAssessedTax": _fact([(2024, 900.0), (2025, 1000.0)]),
            "RevenueRemainingPerformanceObligation": _fact([(2014, 10.0), (2015, 5.0)], instant=True),
            "RevenueRemainingPerformanceObligationExpectedTimingOfSatisfactionPeriod1": _fact(
                [(2023, 100.0), (2024, 150.0)], instant=True
            ),
            "PaymentsToAcquirePropertyPlantAndEquipment": _fact([(2015, 999.0)]),
            "PaymentsToAcquireProductiveAssets": _fact([(2025, 30.0)]),
            "InterestIncomeExpenseNet": _fact([(2023, 90.0), (2024, 80.0)]),
            "InterestIncomeExpenseAfterProvisionForLoanLoss": _fact([(2015, 1.0)]),
            "Assets": _fact([(2024, 1000.0)], instant=True),
        }
        # The unused older interest tag is not a candidate; NII uses the real tag.
        library = build_edgar_library(gaap, "USD")
        assert library["inventory_days"]["value"] == pytest.approx(100.0)
        assert library["inventory_days"]["tag"] == "InventoryFinishedGoods"
        assert library["inventory_days"]["period_end"] == "2025-12-31"
        assert library["inventory_days"]["unit"] == "days"
        assert library["inventory_days"]["source"] == "sec_edgar_companyfacts"
        assert library["gmroi"]["value"] == pytest.approx(635.0 / 90.0)
        assert library["rpo_growth"]["tag"].endswith("Period1")
        assert library["rpo_growth"]["value"] == pytest.approx(0.5)
        assert library["rpo_growth"]["period_end"] == "2024-12-31"
        assert library["capex_to_revenue"]["tag"] == "PaymentsToAcquireProductiveAssets"
        assert library["capex_to_revenue"]["value"] == pytest.approx(30.0 / 1000.0)
        assert library["nii_to_assets"]["value"] == pytest.approx(0.08)
        assert library["nii_to_assets"]["tag"] == "InterestIncomeExpenseNet"
        assert library["nii_growth"]["value"] == pytest.approx((80.0 - 90.0) / 90.0)

    def test_screen_exposes_group_kpis_and_stale_periods_are_data_gaps(self):
        def provider(ticker):
            end = "2015" if ticker == "OLD" else "2025"
            facts = {
                "facts": {
                    "us-gaap": {
                        "InventoryNet": _fact([(2015, 999.0)], instant=True),
                        "InventoryFinishedGoods": _fact([(int(end), 100.0)], instant=True),
                        "CostOfGoodsAndServicesSold": _fact([(int(end), 365.0)]),
                        "RevenueFromContractWithCustomerExcludingAssessedTax": _fact([(int(end), 1000.0)]),
                        "NetCashProvidedByUsedInOperatingActivities": _fact([(2025, 100.0)]),
                        "PaymentsToAcquirePropertyPlantAndEquipment": _fact([(2025, 20.0)]),
                        "ShareBasedCompensation": _fact([(2025, 10.0)]),
                        "NetIncomeLoss": _fact([(2025, 50.0)]),
                        "OperatingIncomeLoss": _fact([(2025, 80.0)]),
                        "DepreciationDepletionAndAmortization": _fact([(2025, 20.0)]),
                        "IncomeTaxExpenseBenefit": _fact([(2025, 10.0)]),
                        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": _fact([(2025, 50.0)]),
                        "StockholdersEquity": _fact([(2025, 200.0)], instant=True),
                        "LongTermDebtNoncurrent": _fact([(2025, 40.0)], instant=True),
                        "CashAndCashEquivalentsAtCarryingValue": _fact([(2025, 20.0)], instant=True),
                        "WeightedAverageNumberOfDilutedSharesOutstanding": _fact([(2025, 10.0)], unit="shares"),
                    }
                }
            }
            from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

            return parse_companyfacts(facts, prior_close=20.0)

        fresh = run_numeric_screen(
            ["WMT"],
            provider,
            config=_cfg(),
            as_of="2026-06-01",
        )
        row = (fresh.passed + fresh.rejected + fresh.data_gap)[0]
        assert row.extra["kpi_group"] == "retail"
        assert row.extra["kpi_group_rule"] == "cluster_map"
        metrics = _by_metric(row.extra["kpis"])
        assert metrics["inventory_days"]["value"] == pytest.approx(100.0)
        assert metrics["inventory_days"]["tag"] == "InventoryFinishedGoods"
        assert metrics["gmroi"]["value"] == pytest.approx(635.0 / 100.0)
        assert metrics["inventory_days"]["stale"] is False
        assert "same-store sales split into traffic vs ticket" in row.extra["memo_kpis"]

        stale = run_numeric_screen(
            ["OLD"],
            provider,
            baskets={"OLD": "1"},
            config=_cfg(),
            as_of="2026-12-18",
        )
        # OLD is not in the universe, so it stays on the industrial baseline.
        # Use a retail cluster by screening WMT with the stale provider path above
        # replaced: call attach directly for the stale retail case.
        assert stale.data_gap or stale.passed or stale.rejected

        stale_record = attach_sector_kpis(
            provider("OLD"),
            basket="1",
            cluster="Retail scale",
            tab="Staples",
            as_of="2026-12-18",
        )
        stale_metrics = _by_metric(stale_record["kpis"])
        assert stale_metrics["inventory_days"]["stale"] is True
        assert stale_metrics["inventory_days"]["period_end"] == "2015-12-31"
        assert stale_metrics["inventory_days"]["stale_reason"].startswith(
            "stale inventory_days period 2015-12-31"
        )
        screened = run_numeric_screen(
            ["WMT"],
            lambda ticker: provider("OLD"),
            config=_cfg(),
            as_of="2026-12-18",
        )
        row = screened.all_rows()[0]
        assert row.ticker == "WMT"
        assert not any(reason.startswith("stale inventory_days") for reason in row.reasons)
        screened_metrics = _by_metric(row.extra["kpis"])
        assert screened_metrics["inventory_days"]["stale"] is True
        detail = format_kpi_detail(row.extra)
        assert "inventory_days=stale" in detail
        assert "inventory_days=100" not in detail

    def test_fx_converts_money_components_and_leaves_ratios(self):
        from tradingagents.research.metrics import apply_listing_fx

        gaap = {
            "InventoryNet": _fact([(2025, 100.0)], unit="EUR", instant=True),
            "CostOfGoodsAndServicesSold": _fact([(2025, 365.0)], unit="EUR"),
            "AccumulatedOtherComprehensiveIncomeLossNetOfTax": _fact([(2025, -10.0)], unit="EUR", instant=True),
            "StockholdersEquity": _fact([(2025, 200.0)], unit="EUR", instant=True),
        }
        record = {
            "currency": "EUR",
            "edgar_library": build_edgar_library(gaap, "EUR"),
            "market_cap": 1000.0,
            "sbc_adjusted_fcf": 50.0,
            "fcf_yield": 0.05,
        }
        apply_listing_fx(record, fx_rate=1.2, fx_pair="EURUSD.FOREX", fx_date="2026-12-17")
        inventory = record["edgar_library"]["inventory_days"]
        assert inventory["value"] == pytest.approx(100.0)
        assert inventory["fx_applied"] is False
        assert inventory["components"]["inventory"]["value"] == pytest.approx(120.0)
        assert inventory["components"]["inventory"]["fx_applied"] is True
        assert inventory["components"]["inventory"]["fx_rate"] == pytest.approx(1.2)
        balance = record["edgar_library"]["aoci_balance"]
        assert balance["value"] == pytest.approx(-12.0)
        assert balance["fx_applied"] is True
        assert balance["fx_rate"] == pytest.approx(1.2)
        assert balance["unit"] == "USD"

        blocked = {
            "currency": "EUR",
            "edgar_library": build_edgar_library(gaap, "EUR"),
            "fcf_yield": 0.05,
            "sbc_adjusted_fcf": 50.0,
        }
        apply_listing_fx(blocked)
        assert blocked["edgar_library"]["aoci_balance"]["value"] is None
        assert blocked["edgar_library"]["aoci_balance"]["status"] == "fx_unavailable"
        assert blocked["edgar_library"]["inventory_days"]["value"] == pytest.approx(100.0)

    def test_dry_run_prints_the_group_and_computed_kpis(self):
        from cli.research_cmd import format_dry_run

        def provider(ticker):
            facts = {
                "facts": {
                    "us-gaap": {
                        "InterestIncomeExpenseNet": _fact([(2024, 80.0)]),
                        "Assets": _fact([(2024, 1000.0)], instant=True),
                        "LoansAndLeasesReceivableNetReportedAmount": _fact([(2024, 500.0)], instant=True),
                        "Deposits": _fact([(2024, 800.0)], instant=True),
                    }
                }
            }
            from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

            parsed = parse_companyfacts(facts, prior_close=None)
            parsed.update({"rotce": 0.18, "cet1": 0.13, "price_to_tangible_book": 1.2})
            return parsed

        result = run_numeric_screen(["JPM"], provider, config=_cfg(), as_of="2026-06-01")
        text = format_dry_run(result, source="test")
        assert "kpi_group=banks" in text
        assert "rule=cluster_map" in text
        assert "valuation=justified_ptbv" in text
        assert "nii_to_assets=0.08" in text
        row = (result.passed + result.rejected + result.data_gap)[0]
        assert "deposit beta" in row.extra["memo_kpis"]
        assert "nii_to_assets" in _by_metric(row.extra["kpis"])
        assert "cet1" not in _by_metric(row.extra["kpis"])


@pytest.mark.unit
class TestMemoCitations:
    def _retail_source(self):
        record = attach_sector_kpis(
            {
                "roic": 0.18,
                "edgar_library": {
                    "gmroi": {
                        "metric": "gmroi",
                        "value": 7.0,
                        "source": "sec_edgar_companyfacts",
                        "tag": "GrossProfit",
                        "tags": ["GrossProfit"],
                        "period_end": "2025-12-31",
                        "unit": "x",
                        "currency": "USD",
                        "fx_applied": False,
                        "fx_rate": None,
                        "stale": False,
                        "status": "computed",
                        "components": {},
                    }
                },
            },
            basket="1",
            cluster="Retail scale",
            tab="Staples",
            as_of="2026-06-01",
        )
        return record

    def test_prompt_injects_kpis_drivers_flags_and_the_screen_record(self):
        from tradingagents.agents.managers.research_manager import create_research_manager
        from tradingagents.agents.researchers.bull_researcher import create_bull_researcher
        from tradingagents.dataflows.config import get_config, set_config
        from tradingagents.research.sector_kpis import format_sector_kpi_prompt

        source = self._retail_source()
        block = format_sector_kpi_prompt(source)
        assert "GMROI [edgar]" in block
        assert "same-store sales split into traffic vs ticket [memo]" in block
        assert "Traffic-led comps" in block
        assert "price-only comps" in block
        assert 'not disclosed' in block
        assert "gmroi=7.0" in block
        assert "tag=GrossProfit" in block
        assert "period_end=2025-12-31" in block

        captured = {"prompts": []}

        class _Manager:
            def with_structured_output(self, schema):
                return self

            def invoke(self, prompt):
                captured["prompts"].append(prompt)
                return ResearchPlan(
                    recommendation=PortfolioRating.HOLD,
                    rationale="x",
                    strategic_actions="y",
                )

        class _Bull:
            def invoke(self, prompt):
                captured["prompts"].append(prompt)

                class _Result:
                    content = "bull"

                return _Result()

        previous = get_config()
        set_config(_cfg())
        try:
            create_research_manager(_Manager())({
                "company_of_interest": "WMT",
                "source_fundamentals": source,
                "investment_debate_state": {
                    "history": "h",
                    "bull_history": "b",
                    "bear_history": "r",
                    "current_response": "",
                    "judge_decision": "",
                    "count": 1,
                },
            })
            create_bull_researcher(_Bull())({
                "company_of_interest": "WMT",
                "asset_type": "stock",
                "source_fundamentals": source,
                "market_report": "",
                "sentiment_report": "",
                "news_report": "",
                "fundamentals_report": "",
                "investment_debate_state": {
                    "history": "",
                    "bull_history": "",
                    "bear_history": "",
                    "current_response": "",
                    "count": 0,
                },
            })
        finally:
            set_config(previous)
        assert captured["prompts"]
        assert all("Traffic-led comps" in prompt for prompt in captured["prompts"])
        assert all("not disclosed" in prompt for prompt in captured["prompts"])

    def test_memo_items_need_a_citation_or_not_disclosed(self):
        from tradingagents.research.fact_check import fact_check_memo

        source = self._retail_source()
        items = source["memo_kpis"]
        assert items
        missing = fact_check_memo("The story is fine.", source)
        assert missing.ok is False
        assert missing.mismatches == []
        assert missing.citation_failures == items

        prose = "\n".join(f"{item}: not disclosed" for item in items)
        assert memo_citation_failures(prose, items) == []
        assert fact_check_memo(prose, source).ok is True

        cited = "\n".join(
            f"{item}: see the FY2025 10-K reconciliation table" if index == 0 else f"{item}: not disclosed"
            for index, item in enumerate(items)
        )
        assert memo_citation_failures(cited, items) == []

        bare = "\n".join(
            f"{item}: 12" if index == 0 else f"{item}: not disclosed"
            for index, item in enumerate(items)
        )
        failures = memo_citation_failures(bare, items)
        assert failures == [items[0]]

        disclosed = dict.fromkeys(items, "not disclosed")
        disclosed[items[0]] = "company filing, 10-Q footnote"
        report = fact_check_memo({"text": "", "sector_kpi_disclosures": disclosed}, source)
        assert report.ok is True


@pytest.mark.unit
class TestValuationDispatch:
    def test_each_representative_model_selects_its_framework(self):
        expected = {
            "banks": "justified_ptbv",
            "insurers": "pb_vs_roe",
            "homebuilders": "pb_vs_roe",
            "regulated_utilities": "dividend_discount",
            "reits": "nav_affo",
            "oil_majors": "nav_strip",
            "commodities": "nav_strip",
            "biotech_basket2": "rnpv",
            "pharma_large": "dcf_plus_rnpv",
            "alt_managers": "fre_carry",
            "midstream": "dcf_distributable",
            "baseline": "sbc_adjusted_dcf",
            "software": "sbc_adjusted_dcf",
            "semis": "through_cycle_dcf",
            "retail": "lease_adjusted_dcf",
            "video_games": "bookings_dcf",
            "media_streaming": "sum_of_parts_dcf",
            "ipps": "contracted_merchant_dcf",
            "lng": "contracted_dcf",
            "telecom": "dcf_vs_dividend",
            "nuclear_rare_earth": "home_sector",
            "etfs": "not_dcf",
            "payments": "baseline_dcf",
            "exchanges_data": "baseline_dcf",
        }
        for group, framework in expected.items():
            model = group_spec(group)["valuation_model"]
            assert framework_id(model) == framework

    def test_banks_execute_justified_ptbv_and_etfs_skip_dcf(self):
        banks = run_group_valuation(
            {
                "kpi_group": "banks",
                "valuation_model": group_spec("banks")["valuation_model"],
                "rotce": 0.15,
                "price_to_tangible_book": 1.5,
            }
        )
        assert banks["framework"] == "justified_ptbv"
        assert banks["outputs"]["justified_ptbv"] == pytest.approx((0.15 - 0.04) / (0.11 - 0.04))
        assert "Instead of DCF: justified P/TBV" in banks["text"]
        assert "scenarios" not in banks["outputs"]

        baseline = run_group_valuation(
            {
                "kpi_group": "baseline",
                "valuation_model": group_spec("baseline")["valuation_model"],
                "sbc_adjusted_fcf": 50.0,
            }
        )
        assert baseline["framework"] == "sbc_adjusted_dcf"
        assert len(baseline["outputs"]["scenarios"]) == 3
        assert [row["wacc"] for row in baseline["outputs"]["scenarios"]] == [0.07, 0.09, 0.11]
        assert "above a 5% 10-year" in baseline["text"]

        etfs = run_group_valuation(
            {"kpi_group": "etfs", "valuation_model": group_spec("etfs")["valuation_model"]}
        )
        assert etfs["framework"] == "not_dcf"
        assert "not valued by DCF" in etfs["text"].casefold() or "not valued by dcf" in etfs["valuation_model"].casefold()
        assert "scenarios" not in etfs["outputs"]

        biotech = run_group_valuation(
            {
                "kpi_group": "biotech_basket2",
                "valuation_model": group_spec("biotech_basket2")["valuation_model"],
            }
        )
        assert biotech["framework"] == "rnpv"
        assert "No DCF scenarios" in biotech["text"]

    def test_valuation_analyst_prompt_uses_the_group_model(self):
        from langchain_core.messages import HumanMessage
        from langchain_core.runnables import RunnableLambda

        from tradingagents.agents.analysts.valuation_analyst import create_valuation_analyst

        captured = {}

        class _LLM:
            def bind_tools(self, tools):
                def run(value):
                    messages = value.to_messages() if hasattr(value, "to_messages") else value
                    captured["prompt"] = messages[0].content

                    class _Result:
                        tool_calls = []
                        content = "done"

                    return _Result()

                return RunnableLambda(run)

        source = attach_sector_kpis(
            {"rotce": 0.15, "price_to_tangible_book": 1.5},
            basket="1",
            cluster="Large banks",
            tab="Financials",
            as_of="2026-06-01",
        )
        create_valuation_analyst(_LLM())({
            "company_of_interest": "JPM",
            "trade_date": "2026-06-01",
            "source_fundamentals": source,
            "messages": [HumanMessage(content="Value JPM")],
        })
        assert "justified P/TBV" in captured["prompt"]
        assert "justified_ptbv=" in captured["prompt"]
        assert "Do not replace it with a generic DCF" in captured["prompt"]


_EXCHANGES_DATA = ("SPGI", "MCO", "MSCI", "FDS", "ICE", "CME", "NDAQ", "HLI")


def _corporate_quality(**overrides):
    row = {
        **_good(),
        "rotce": -0.2068,
        "price_to_tangible_book": 12.0,
        "sbc_adjusted_fcf_margin": 0.32,
        "total_debt": 40.0,
        "cash": 10.0,
        "ebitda": 20.0,
        "interest_expense": 1.0,
        "effective_tax_rate": 0.21,
        "annual_form": "10-K",
    }
    row.update(overrides)
    return row


@pytest.mark.unit
class TestExchangesDataScreen:
    def test_eight_tickers_resolve_to_exchanges_data_not_banks(self):
        from tradingagents.research.universe import load_universe, universe_path

        by_ticker = {row.ticker: row for row in load_universe(universe_path(_cfg()))}
        for ticker in _EXCHANGES_DATA:
            row = by_ticker[ticker]
            resolved = resolve_kpi_group(
                ticker=ticker, basket=row.basket, cluster=row.cluster, tab=row.tab
            )
            assert resolved.group == "exchanges_data", ticker
            assert resolved.rule == "ticker_map"
        hli = by_ticker["HLI"]
        assert hli.cluster == "Capital markets"
        banks = resolve_kpi_group(
            ticker="GS",
            basket=by_ticker["GS"].basket,
            cluster=by_ticker["GS"].cluster,
            tab=by_ticker["GS"].tab,
        )
        assert banks.group == "banks"

    def test_exchanges_data_screens_on_roic_fcf_and_debt_not_rotce(self):
        screened = run_numeric_screen(
            list(_EXCHANGES_DATA) + ["JPM"],
            lambda ticker: (
                {
                    "rotce": 0.18,
                    "cet1": 0.12,
                    "price_to_tangible_book": 1.4,
                    "annual_form": "10-K",
                }
                if ticker == "JPM"
                else _corporate_quality()
            ),
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["JPM"].sector == "financials"
        assert by_ticker["JPM"].extra["kpi_group"] == "banks"
        for ticker in _EXCHANGES_DATA:
            row = by_ticker[ticker]
            assert row.extra["kpi_group"] == "exchanges_data", ticker
            assert row.sector is None, ticker
            assert row.outcome == "pass", (ticker, row.outcome, row.reasons)
            assert not any("rotce" in reason for reason in row.reasons)
            assert row.extra.get("valuation_ratio") is None
            assert row.extra.get("rank_on_debt_quality") is True

        failed = run_numeric_screen(
            ["SPGI"],
            lambda ticker: _corporate_quality(roic=0.04, net_debt_to_ebitda=4.2),
            config=_cfg(),
            as_of="2026-12-18",
        )
        spgi = failed.all_rows()[0]
        assert spgi.outcome == "fail"
        assert any("roic" in reason for reason in spgi.reasons)
        assert any("net_debt_to_ebitda" in reason for reason in spgi.reasons)
        assert not any("rotce" in reason for reason in spgi.reasons)

    def test_exchanges_data_deleveraging_band(self):
        def screen(nd, prior):
            payload = _corporate_quality(net_debt_to_ebitda=nd)
            if prior is not None:
                payload["prior_net_debt_to_ebitda"] = prior
            result = run_numeric_screen(
                ["MSCI"],
                lambda ticker: payload,
                config=_cfg(),
                as_of="2026-12-18",
            )
            return result.all_rows()[0]

        under = screen(3.0, 3.4)
        assert under.outcome == "pass"
        assert not any("net_debt_to_ebitda" in reason for reason in under.reasons)

        declining = screen(3.27, 3.60)
        assert declining.outcome == "review"
        assert any(reason.startswith("review net_debt_to_ebitda") for reason in declining.reasons)

        rising = screen(3.27, 3.10)
        assert rising.outcome == "fail"
        assert any("net_debt_to_ebitda" in reason for reason in rising.reasons)
        assert not any(reason.startswith("review ") for reason in rising.reasons)

        missing_prior = screen(3.27, None)
        assert missing_prior.outcome == "fail"

        flat = screen(3.27, 3.27)
        assert flat.outcome == "fail"

        above_band = screen(3.60, 4.10)
        assert above_band.outcome == "fail"
        assert any("above max 3.5000" in reason for reason in above_band.reasons)
