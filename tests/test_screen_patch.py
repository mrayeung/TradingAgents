"""Fact check pairing, FRED gating, fundamentals marker, and immaterial SBC."""

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from tests.test_research_terminal import _cfg, _healthy_facts, _xbrl_series
from tradingagents.agents.analysts.fundamentals_analyst import create_fundamentals_analyst
from tradingagents.agents.analysts.news_analyst import create_news_analyst
from tradingagents.agents.utils.fundamental_data_tools import (
    get_balance_sheet,
    get_cashflow,
    get_fundamentals,
    get_income_statement,
)
from tradingagents.research.fact_check import fact_check_memo
from tradingagents.research.numeric_screen import apply_immaterial_sbc, run_numeric_screen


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
