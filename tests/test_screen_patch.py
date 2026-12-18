"""Fact check pairing, FRED gating, fundamentals marker, and immaterial SBC."""

from datetime import date

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from tests.test_research_terminal import _cfg, _healthy_facts, _xbrl_series
from tradingagents.agents.analysts.fundamentals_analyst import create_fundamentals_analyst
from tradingagents.agents.analysts.news_analyst import create_news_analyst
from tradingagents.agents.managers.research_manager import create_research_manager
from tradingagents.agents.researchers.bear_researcher import create_bear_researcher
from tradingagents.agents.researchers.bull_researcher import create_bull_researcher
from tradingagents.agents.utils.fundamental_data_tools import (
    get_balance_sheet,
    get_cashflow,
    get_fundamentals,
    get_income_statement,
)
from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.dataflows.sec_edgar import sec_user_agent
from tradingagents.research.fact_check import fact_check_memo
from tradingagents.research.numeric_screen import (
    ScreenRow,
    apply_immaterial_sbc,
    ranking_roic,
    run_numeric_screen,
    sector_rank_score,
)
from tradingagents.research.sector_debt import (
    apply_debt_free_allowlist,
    apply_manual_debt_override,
    debt_free_entry,
    load_sector_debt_rules,
)


@pytest.mark.unit
def test_fact_check_does_not_swap_nearby_metrics():
    rotce = fact_check_memo(
        "ROTCE 163.8% and ROIC 84.5%.",
        {"rotce": 1.638, "roic": 0.845},
    )
    assert rotce.mismatches == []
    assert {item["metric"] for item in rotce.checked} == {"rotce", "roic"}

    growth = fact_check_memo(
        "EPS growth +13.6% vs ND/EBITDA 0.25x.",
        {"eps_growth": 0.136, "net_debt_to_ebitda": 0.25},
    )
    assert growth.mismatches == []
    bare = fact_check_memo("ROIC. ROTCE 163.8%", {"roic": 0.845})
    assert bare.mismatches == []


@pytest.mark.unit
def test_news_hides_macro_without_fred_key(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    seen = {}

    class LLM(Runnable):
        def bind_tools(self, tools):
            seen["tools"] = [tool.name for tool in tools]
            return self

        def invoke(self, value, config=None, **kwargs):
            return AIMessage(content="news")

    create_news_analyst(LLM())(
        {
            "trade_date": "2026-12-18",
            "asset_type": "stock",
            "company_of_interest": "AAPL",
            "instrument_context": "",
            "messages": [("human", "AAPL")],
        }
    )
    assert "get_macro_indicators" not in seen["tools"]

    monkeypatch.setenv("FRED_API_KEY", "test-key")
    create_news_analyst(LLM())(
        {
            "trade_date": "2026-12-18",
            "asset_type": "stock",
            "company_of_interest": "AAPL",
            "instrument_context": "",
            "messages": [("human", "AAPL")],
        }
    )
    assert "get_macro_indicators" in seen["tools"]


@pytest.mark.unit
def test_research_fundamentals_are_one_complete_record(monkeypatch):
    monkeypatch.setenv("TERMINAL_MODE", "research")
    record = "revenue 100"

    def _load(ticker):
        return {"text": record}

    monkeypatch.setattr(
        "tradingagents.agents.utils.fundamental_data_tools.load_verified_metrics",
        _load,
    )
    monkeypatch.setattr(
        "tradingagents.agents.utils.fundamental_data_tools.format_verified_metrics",
        lambda metrics: metrics["text"],
    )
    bodies = [
        get_fundamentals.invoke({"ticker": "AAPL", "curr_date": "2026-12-18"}),
        get_balance_sheet.invoke({"ticker": "AAPL"}),
        get_cashflow.invoke({"ticker": "AAPL"}),
        get_income_statement.invoke({"ticker": "AAPL"}),
    ]
    assert len(set(bodies)) == 1
    assert bodies[0].startswith("complete record — do not re-fetch balance sheet/cashflow/income statement")
    assert record in bodies[0]

    seen = {}

    class LLM(Runnable):
        def bind_tools(self, tools):
            seen["tools"] = [tool.name for tool in tools]
            return self

        def invoke(self, value, config=None, **kwargs):
            return AIMessage(content="fundamentals")

    create_fundamentals_analyst(LLM())(
        {
            "trade_date": "2026-12-18",
            "company_of_interest": "AAPL",
            "instrument_context": "",
            "messages": [("human", "AAPL")],
        }
    )
    assert seen["tools"] == ["get_fundamentals"]


@pytest.mark.unit
def test_nontech_stale_immaterial_sbc_is_zero_and_vz_uses_current_fcf():
    from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

    facts = _healthy_facts(
        NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2014, 10.0), (2025, 37.0)]),
        PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2014, 4.0), (2025, 17.0)]),
        ShareBasedCompensation=_xbrl_series([(2014, 0.3)]),
        NetIncomeLoss=_xbrl_series([(2025, 12.0)]),
        Revenues=_xbrl_series([(2025, 130.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    adjusted = apply_immaterial_sbc(parsed, is_tech=False, as_of=__import__("datetime").date(2026, 12, 18))
    assert adjusted["sbc_not_separately_reported"] is True
    assert adjusted["stock_based_compensation"] == 0.0
    assert adjusted["sbc_adjusted_fcf"] == pytest.approx(20.0)
    assert adjusted["period_ends"]["sbc_adjusted_fcf"] == "2025-12-31"
    tech = apply_immaterial_sbc(parsed, is_tech=True, as_of=__import__("datetime").date(2026, 12, 18))
    assert tech.get("sbc_not_separately_reported") is not True

    screened = run_numeric_screen(
        ["VZ"],
        lambda ticker: parsed,
        config=_cfg(),
        as_of="2026-12-18",
    )
    row = screened.all_rows()[0]
    assert row.extra["sbc_not_separately_reported"] is True
    assert row.extra["stock_based_compensation"] == 0.0
    assert "stale sbc_adjusted_fcf" not in " ".join(row.reasons)


@pytest.mark.unit
def test_low_implied_rate_is_not_a_data_gap():
    facts = _healthy_facts(
        LongTermDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 19.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-06-01")
    assert parsed["low_implied_rate"] is True
    assert parsed["debt_tag_partial"] is False
    screened = run_numeric_screen(["GOOGL"], lambda ticker: parsed, config=_cfg(), as_of="2026-06-01")
    assert screened.data_gap == []
    assert "debt_tag_partial" not in screened.all_rows()[0].reasons


@pytest.mark.unit
def test_stale_notes_with_only_a_finance_lease_are_not_a_data_gap():
    facts = _healthy_facts(
        LongTermDebt=_xbrl_series([(2012, 400.0)], instant=True),
        FinanceLeaseLiability=_xbrl_series([(2025, 2.7)], instant=True),
        InterestExpense=_xbrl_series([(2025, 1.9)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["debt_line_discontinued"] is True
    assert parsed["debt_tag_partial"] is False
    screened = run_numeric_screen(["ZZZNOT"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.outcome != "data_gap"
    assert "debt_tag_partial" not in row.reasons
    assert row.extra["debt_line_discontinued"] is True


@pytest.mark.unit
def test_discontinued_debt_line_is_review_not_data_gap():
    facts = _healthy_facts(
        LongTermDebtNoncurrent=_xbrl_series([(2014, 500.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 40.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["debt_line_discontinued"] is True
    assert parsed["debt_unresolved"] is False
    screened = run_numeric_screen(["ZZZNOT"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.outcome == "review"
    assert "review debt_line_discontinued" in row.reasons
    assert row not in screened.data_gap


@pytest.mark.unit
def test_stale_operating_income_uses_pretax_plus_interest():
    facts = _healthy_facts(
        OperatingIncomeLoss=_xbrl_series([(2021, 10.0)]),
        IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest=_xbrl_series([(2025, 80.0)]),
        InterestExpense=_xbrl_series([(2025, 20.0)]),
        DepreciationDepletionAndAmortization=_xbrl_series([(2025, 5.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["ebit_fallback"] is True
    assert parsed["ebit_fallback_method"] == "pretax_plus_interest"
    assert parsed["operating_income"] == pytest.approx(100.0)
    assert parsed["period_ends"]["operating_income"] == "2025-12-31"
    assert parsed["period_ends"]["ebitda"] == "2025-12-31"


@pytest.mark.unit
def test_fcf_alignment_uses_the_latest_common_years():
    facts = _healthy_facts(
        NetCashProvidedByUsedInOperatingActivities=_xbrl_series(
            [(2010, 10.0), (2023, 40.0), (2024, 50.0), (2025, 90.0)]
        ),
        NetCashProvidedByUsedInOperatingActivitiesContinuingOperations=_xbrl_series(
            [(2011, 20.0), (2012, 20.0), (2013, 20.0), (2014, 20.0), (2015, 20.0)]
        ),
        PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series(
            [(2010, 1.0), (2023, 10.0), (2024, 10.0), (2025, 20.0)]
        ),
        ShareBasedCompensation=_xbrl_series([(2010, 1.0)]),
        AllocatedShareBasedCompensationExpense=_xbrl_series([(2023, 10.0), (2024, 10.0), (2025, 10.0)]),
        ProfitLoss=_xbrl_series([(2010, 40.0)]),
        NetIncomeLossAvailableToCommonStockholdersBasic=_xbrl_series([(2023, 40.0), (2024, 40.0), (2025, 50.0)]),
        NetIncomeLoss=_xbrl_series([(2010, 40.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["fcf_conversion_years"] == 3
    assert parsed["period_ends"]["fcf_conversion"] == "2025-12-31"
    # 2023–2025, not the 2010 overlap: FCF 20+30+60 = 110, NI 40+40+50 = 130.
    assert parsed["fcf_conversion"] == pytest.approx(110.0 / 130.0)


@pytest.mark.unit
def test_newer_capex_and_continuing_ocf_tags_win():
    facts = _healthy_facts(
        PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2018, 50.0)]),
        PaymentsForCapitalImprovements=_xbrl_series([(2025, 7.0)]),
        NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2018, 30.0)]),
        NetCashProvidedByUsedInOperatingActivitiesContinuingOperations=_xbrl_series([(2025, 80.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["period_ends"]["latest_capex"] == "2025-12-31"
    assert parsed["latest_capex"] == pytest.approx(7.0)
    assert parsed["period_ends"]["latest_operating_cash_flow"] == "2025-12-31"
    assert parsed["latest_operating_cash_flow"] == pytest.approx(80.0)


@pytest.mark.unit
def test_de_and_fwonk_are_manual_coverage():
    parsed = parse_companyfacts(_healthy_facts(), as_of="2026-12-18")
    screened = run_numeric_screen(
        ["DE", "FWONK", "CAT"],
        lambda ticker: parsed,
        config=_cfg(),
        as_of="2026-12-18",
    )
    by_ticker = {row.ticker: row for row in screened.all_rows()}
    assert by_ticker["DE"].outcome == "manual_coverage"
    assert by_ticker["FWONK"].outcome == "manual_coverage"
    assert by_ticker["DE"] not in screened.data_gap
    assert by_ticker["DE"] not in screened.passed
    assert by_ticker["CAT"].outcome != "manual_coverage"


@pytest.mark.unit
def test_current_debt_totals_replace_a_stale_split():
    apd = parse_companyfacts(
        _healthy_facts(
            LongTermDebtNoncurrent=_xbrl_series([(2016, 100.0)], instant=True),
            ShortTermBorrowings=_xbrl_series([(2025, 7.0)], instant=True),
            DebtAndCapitalLeaseObligations=_xbrl_series([(2025, 1778.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 21.0)]),
        ),
        as_of="2026-12-18",
    )
    assert apd["total_debt"] == pytest.approx(1778.0)
    assert apd["low_implied_rate"] is True
    assert apd["debt_tag_partial"] is False

    eqix = parse_companyfacts(
        _healthy_facts(
            LongTermDebt=_xbrl_series([(2024, 1533.0)], instant=True),
            LongTermDebtCurrent=_xbrl_series([(2025, 130.0)], instant=True),
            DebtInstrumentCarryingAmount=_xbrl_series([(2025, 1906.0)], instant=True),
            FinanceLeaseLiability=_xbrl_series([(2025, 235.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 52.0)]),
        ),
        as_of="2026-12-18",
    )
    assert eqix["total_debt"] == pytest.approx(2141.0)
    assert eqix["debt_tag_partial"] is False

    alny = parse_companyfacts(
        _healthy_facts(
            ConvertibleDebtNoncurrent=_xbrl_series([(2025, 1008.0)], instant=True),
            InterestPaidNet=_xbrl_series([(2025, 219.0)]),
        ),
        as_of="2026-12-18",
    )
    assert alny["total_debt"] == pytest.approx(1008.0)
    assert alny["debt_components"]["convertible_noncurrent"]["tag"] == "ConvertibleDebtNoncurrent"


@pytest.mark.unit
def test_negative_equity_uses_return_on_operating_capital():
    facts = _healthy_facts(
        StockholdersEquity=_xbrl_series([(2025, -100.0)], instant=True),
        PropertyPlantAndEquipmentNet=_xbrl_series([(2025, 80.0)], instant=True),
        AssetsCurrent=_xbrl_series([(2025, 50.0)], instant=True),
        LiabilitiesCurrent=_xbrl_series([(2025, 30.0)], instant=True),
        CashAndCashEquivalentsAtCarryingValue=_xbrl_series([(2025, 10.0)], instant=True),
        LongTermDebtCurrent=_xbrl_series([(2025, 5.0)], instant=True),
        OperatingIncomeLoss=_xbrl_series([(2025, 40.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    # NWC = max(0, (50-10) - (30-5)) = 15. Denominator = 80 + 15.
    # NOPAT = 40 * (1 - 10/50) = 32.
    assert parsed["roic_operating_capital"] is True
    assert parsed["operating_capital_denominator"] == "net_ppe_plus_nwc"
    assert parsed["operating_capital"] == pytest.approx(95.0)
    assert parsed["roic"] == pytest.approx(32.0 / 95.0)

    ppe_only = parse_companyfacts(
        _healthy_facts(
            StockholdersEquity=_xbrl_series([(2025, -20.0)], instant=True),
            PropertyPlantAndEquipmentNet=_xbrl_series([(2025, 40.0)], instant=True),
            OperatingIncomeLoss=_xbrl_series([(2025, 10.0)]),
        ),
        as_of="2026-12-18",
    )
    assert ppe_only["roic_operating_capital"] is True
    assert ppe_only["operating_capital_denominator"] == "net_ppe"
    assert ppe_only["operating_capital"] == pytest.approx(40.0)


@pytest.mark.unit
def test_financials_skip_every_corporate_debt_check():
    facts = _healthy_facts(
        LongTermDebtNoncurrent=_xbrl_series([(2012, 800.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 40.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["debt_line_discontinued"] is True
    screened = run_numeric_screen(["WRB"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.sector == "financials"
    for flag in (
        "debt_line_discontinued",
        "debt_tag_partial",
        "debt_unresolved",
        "debt_assumed_zero",
        "low_implied_rate",
    ):
        assert row.extra.get(flag) is False
    blob = " ".join(row.reasons).lower()
    assert "debt_line" not in blob
    assert "debt_tag_partial" not in blob
    assert "net_debt_to_ebitda" not in blob
    assert "interest_coverage" not in blob
    assert row.outcome != "review"


@pytest.mark.unit
def test_senior_notes_are_a_debt_stock():
    parsed = parse_companyfacts(
        _healthy_facts(
            SeniorNotes=_xbrl_series([(2025, 900.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 36.0)]),
        ),
        as_of="2026-12-18",
    )
    assert parsed["total_debt"] == pytest.approx(900.0)
    assert parsed["implied_interest_rate"] == pytest.approx(0.04)
    assert parsed["debt_line_discontinued"] is False
    assert parsed["debt_components"]["senior_notes"]["tag"] == "SeniorNotes"


@pytest.mark.unit
def test_royalty_financing_liability_is_added_to_debt():
    parsed = parse_companyfacts(
        _healthy_facts(
            ConvertibleDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
            LiabilityRelatedToSaleOfFutureRoyalties=_xbrl_series([(2025, 400.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 70.0)]),
        ),
        as_of="2026-12-18",
    )
    assert parsed["total_debt"] == pytest.approx(1400.0)
    assert parsed["implied_interest_rate"] == pytest.approx(0.05)
    assert parsed["debt_tag_partial"] is False


@pytest.mark.unit
def test_debt_free_allowlist_activates_only_dated_entries():
    load_sector_debt_rules.cache_clear()
    rules = load_sector_debt_rules()
    assert debt_free_entry("CPRT", rules)["basis"].startswith("no debt outstanding")
    assert debt_free_entry("EME", rules)["note"] == "finance_leases_only"
    assert debt_free_entry("SFM", rules)["note"] == "lease_adjusted_still_applies"
    assert debt_free_entry("MNST", rules) is not None
    assert debt_free_entry("PEND", {"debt_free_allowlist": {"PEND": {"verified": "pending"}}}) is None

    discontinued = {
        "debt_line_discontinued": True,
        "debt_tag_partial": True,
        "total_debt": 2_700_000.0,
        "financial_debt": 2_700_000.0,
        "cash": 1_000_000_000.0,
        "equity": 2_000_000_000.0,
        "operating_income": 400_000_000.0,
        "tax_rate": 0.21,
        "ebitda": 500_000_000.0,
        "debt_components": {
            "finance_lease": {"value": 6_000_000.0, "period": "2025-12-31", "tag": "FinanceLeaseLiability"},
            "operating_lease": {"value": 80_000_000.0, "period": "2025-12-31", "tag": "OperatingLeaseLiability"},
        },
        "period_ends": {"ebitda": "2025-12-31"},
    }
    cprt = apply_debt_free_allowlist(discontinued, "CPRT", date(2026, 12, 18), rules)
    assert cprt["debt_free_allowlisted"] is True
    assert cprt["funded_debt"] == 0.0
    assert cprt["total_debt"] == 0.0
    assert cprt["debt_line_discontinued"] is False
    assert cprt["net_debt_to_ebitda"] == pytest.approx(-1_000_000_000 / 500_000_000)

    eme = apply_debt_free_allowlist(discontinued, "EME", date(2026, 12, 18), rules)
    assert eme["funded_debt"] == 0.0
    assert eme["total_debt"] == pytest.approx(6_000_000.0)
    assert eme.get("operating_leases_included_in_debt") is not True

    sfm = apply_debt_free_allowlist(discontinued, "SFM", date(2026, 12, 18), rules)
    assert sfm["funded_debt"] == 0.0
    assert sfm["total_debt"] == pytest.approx(86_000_000.0)
    assert sfm["include_operating_leases"] is True
    assert sfm["net_debt_to_ebitda"] == pytest.approx((86_000_000 - 1_000_000_000) / 500_000_000)
    assert sfm["debt_line_discontinued"] is False

    pending_rules = {"debt_free_allowlist": {"PEND": {"verified": "pending", "basis": "wait"}}}
    pending = apply_debt_free_allowlist(discontinued, "PEND", date(2026, 12, 18), pending_rules)
    assert pending["debt_line_discontinued"] is True
    assert pending.get("debt_free_allowlisted") is not True

    override = apply_manual_debt_override(
        discontinued,
        "NVR",
        date(2026, 12, 18),
        {"manual_debt_override": {"NVR": {"total_debt": 910_000_000, "source": "FY2025 10-K", "verified": "2026-12-18"}}},
    )
    assert override["manual_debt_override"] is True
    assert override["total_debt"] == pytest.approx(910_000_000)
    assert override["manual_debt_source"] == "FY2025 10-K"
    assert override["debt_line_discontinued"] is False


@pytest.mark.unit
def test_fact_check_binds_a_number_to_the_label_in_its_clause():
    text = "84.5% ROIC, 163.8% ROTCE, 117.9% ROE"
    clean = fact_check_memo(text, {"roic": 0.845, "rotce": 1.638, "roe": 1.179})
    assert clean.mismatches == []
    assert {item["metric"] for item in clean.checked} == {"roic", "rotce"}

    before = fact_check_memo("50% ROIC", {"roic": 0.845})
    assert before.mismatches and before.mismatches[0].metric == "roic"
    after = fact_check_memo("ROIC: 10%", {"roic": 0.845})
    assert after.mismatches and after.mismatches[0].memo_value == pytest.approx(0.10)
    of_form = fact_check_memo("ROIC of 10%", {"roic": 0.845})
    assert of_form.mismatches
    repeated = fact_check_memo("ROIC 10%. ROIC 10%.", {"roic": 0.845})
    assert len(repeated.mismatches) == 1


@pytest.mark.unit
def test_valuation_report_reaches_bull_bear_and_research_manager():
    captured = {}

    class LLM:
        def with_structured_output(self, schema):
            raise NotImplementedError

        def invoke(self, prompt, config=None, **kwargs):
            captured["prompt"] = prompt if isinstance(prompt, str) else str(prompt)
            return type("Reply", (), {"content": "argument"})()

    state = {
        "company_of_interest": "AAPL",
        "asset_type": "stock",
        "market_report": "market",
        "market_technician_report": "",
        "quantitative_report": "",
        "sentiment_report": "sentiment",
        "news_report": "news body",
        "fundamentals_report": "fundamentals body",
        "valuation_report": "valuation body P/E 30.2x",
        "investment_debate_state": {
            "history": "",
            "bull_history": "",
            "bear_history": "",
            "current_response": "",
            "count": 0,
        },
    }
    create_bull_researcher(LLM())(state)
    assert "valuation body P/E 30.2x" in captured["prompt"]
    assert "fundamentals body" in captured["prompt"]
    assert "news body" in captured["prompt"]
    create_bear_researcher(LLM())(state)
    assert "valuation body P/E 30.2x" in captured["prompt"]
    create_research_manager(LLM())(state)
    assert "valuation body P/E 30.2x" in captured["prompt"]
    assert "fundamentals body" in captured["prompt"]
    assert "news body" in captured["prompt"]


@pytest.mark.unit
def test_ranking_caps_roic_at_100_percent_and_keeps_the_raw_value():
    assert ranking_roic(8.65) == pytest.approx(1.0)
    assert ranking_roic(0.18) == pytest.approx(0.18)
    row = ScreenRow(
        ticker="BKNG",
        passed=True,
        reasons=[],
        revisit_date=None,
        fcf_yield=0.04,
        roic=8.65,
        net_debt_to_ebitda=0.2,
        catalyst=False,
        basket="1",
        sector="industrial",
        extra={"rank_on_debt_quality": True, "debt_quality_spread": 8.50},
        outcome="pass",
    )
    assert row.roic == pytest.approx(8.65)
    assert sector_rank_score(row) == pytest.approx(8.50 - (8.65 - 1.0))


@pytest.mark.unit
def test_sec_user_agent_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert sec_user_agent() == "OasisTerminal/1.0 (set SEC_USER_AGENT)"
    assert "gmail.com" not in sec_user_agent()
    monkeypatch.setenv("SEC_USER_AGENT", "OasisTerminal/1.0 (research@example.com)")
    assert sec_user_agent() == "OasisTerminal/1.0 (research@example.com)"
