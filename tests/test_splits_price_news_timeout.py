"""Split-adjusted shares, latest close, News Analyst cap/dedupe, agent timeouts."""

from __future__ import annotations

from datetime import date

import pytest
from langchain_core.messages import AIMessage

from tradingagents.dataflows.eodhd import fetch_eod_bar
from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.dataflows.share_basis import (
    adjust_per_share,
    latest_cover_shares,
    market_cap_mismatch,
)
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.runtime.guardrails import (
    NEWS_MAX_TOOL_CALLS,
    activate_agent_budget,
    begin_news_query_cache,
    cached_news_query,
    timeout_for_agent,
    tool_loop_stop_reason,
)


def _annual(val, *, unit="USD", start="2025-01-01", end="2025-12-31", filed="2026-02-18", form="10-K"):
    item = {"end": end, "val": val, "form": form, "fp": "FY", "fy": int(end[:4]), "filed": filed}
    if start:
        item["start"] = start
    return {"units": {unit: [item]}}


def _cover(shares, *, end, filed, form="10-Q"):
    return {
        "units": {
            "shares": [
                {"end": end, "val": shares, "form": form, "filed": filed, "fy": int(end[:4]), "fp": "Q3"}
            ]
        }
    }


def _base_facts(
    *,
    dei_shares,
    dei_end,
    dei_filed,
    diluted,
    eps,
    dps=None,
    annual_filed="2026-02-18",
    annual_start="2025-01-01",
    annual_end="2025-12-31",
):
    annual = {"start": annual_start, "end": annual_end, "filed": annual_filed}
    instant = {"start": None, "end": annual_end, "filed": annual_filed}
    gaap = {
        "NetCashProvidedByUsedInOperatingActivities": _annual(100.0, **annual),
        "PaymentsToAcquirePropertyPlantAndEquipment": _annual(30.0, **annual),
        "ShareBasedCompensation": _annual(10.0, **annual),
        "NetIncomeLoss": _annual(50.0, **annual),
        "OperatingIncomeLoss": _annual(80.0, **annual),
        "DepreciationDepletionAndAmortization": _annual(20.0, **annual),
        "IncomeTaxExpenseBenefit": _annual(10.0, **annual),
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": _annual(50.0, **annual),
        "StockholdersEquity": _annual(200.0, **instant),
        "LongTermDebtNoncurrent": _annual(80.0, **instant),
        "LongTermDebtCurrent": _annual(20.0, **instant),
        "CashAndCashEquivalentsAtCarryingValue": _annual(20.0, **instant),
        "WeightedAverageNumberOfDilutedSharesOutstanding": _annual(diluted, unit="shares", **annual),
        "EarningsPerShareDiluted": _annual(eps, unit="USD/shares", **annual),
    }
    if dps is not None:
        gaap["CommonStockDividendsPerShareCashPaid"] = _annual(dps, unit="USD/shares", **annual)
    return {
        "facts": {
            "dei": {"EntityCommonStockSharesOutstanding": _cover(dei_shares, end=dei_end, filed=dei_filed)},
            "us-gaap": gaap,
        }
    }


def _ai(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


class _EodResponse:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _EodSession:
    def __init__(self, body):
        self.body = body
        self.params = None

    def get(self, url, params=None, timeout=None):
        self.params = params
        return _EodResponse(self.body)


@pytest.mark.unit
def test_bkng_25_for_1_uses_current_cover_shares_and_adjusts_eps():
    # Latest cover is after the April 2026 split: 743,701,257 shares.
    # FY2025 EPS 165.57 was filed 2026-02-18, before the split.
    payload = _base_facts(
        dei_shares=743_701_257,
        dei_end="2026-10-26",
        dei_filed="2026-11-03",
        diluted=32_639_000,
        eps=165.57,
        dps=0.0,
    )
    price = 153.22
    provider_mcap = price * 743_701_257
    record = parse_companyfacts(
        payload,
        prior_close=price,
        as_of="2026-12-18",
        splits=[("2026-04-06", 25.0)],
        provider_market_cap=provider_mcap,
        provider_shares=743_701_257,
    )
    assert record["shares_outstanding"] == pytest.approx(743_701_257)
    assert record["shares_outstanding_source"] == "dei:EntityCommonStockSharesOutstanding"
    assert record["eps"] == pytest.approx(165.57 / 25.0)
    assert record["market_cap"] == pytest.approx(provider_mcap)
    assert record["market_cap_mismatch"] is False
    assert record["cover_shares_stale"] is False
    # Pre-split diluted shares times the post-split price is the silent mix.
    mixed = price * 32_639_000
    assert market_cap_mismatch(mixed, provider_mcap)["market_cap_mismatch"] is True


@pytest.mark.unit
def test_bkng_presplit_cover_shares_are_multiplied_by_25():
    payload = _base_facts(
        dei_shares=31_673_346,
        dei_end="2026-02-10",
        dei_filed="2026-02-18",
        diluted=32_639_000,
        eps=165.57,
    )
    record = parse_companyfacts(
        payload,
        prior_close=153.22,
        as_of="2026-12-18",
        splits=[("2026-04-06", 25.0)],
        provider_market_cap=153.22 * 31_673_346 * 25,
    )
    assert record["shares_outstanding"] == pytest.approx(31_673_346 * 25)
    assert record["eps"] == pytest.approx(165.57 / 25.0)
    assert record["market_cap_mismatch"] is False


@pytest.mark.unit
def test_coke_10_for_1_split_adjusts_shares_eps_and_dps():
    payload = _base_facts(
        dei_shares=8_000_000,
        dei_end="2025-02-21",
        dei_filed="2025-02-25",
        diluted=8_100_000,
        eps=12.10,
        dps=1.00,
        annual_filed="2025-02-25",
        annual_start="2024-01-01",
        annual_end="2024-12-31",
    )
    # Cover filed date is within 400 days of as_of 2025-06-01, and before the split.
    price = 70.0
    adjusted_shares = 8_000_000 * 10
    record = parse_companyfacts(
        payload,
        prior_close=price,
        as_of="2025-06-01",
        splits=[("2025-05-27", 10.0)],
        provider_market_cap=price * adjusted_shares,
    )
    assert record["shares_outstanding"] == pytest.approx(adjusted_shares)
    assert record["eps"] == pytest.approx(1.21)
    assert record["distribution_per_unit_history"][-1]["amount"] == pytest.approx(0.10)
    assert record["diluted_shares"] == pytest.approx(81_000_000)
    assert record["market_cap"] == pytest.approx(price * adjusted_shares)
    assert record["market_cap_mismatch"] is False


@pytest.mark.unit
def test_market_cap_mismatch_over_20_percent_is_flagged():
    payload = _base_facts(
        dei_shares=10_000_000,
        dei_end="2026-10-26",
        dei_filed="2026-11-03",
        diluted=10_000_000,
        eps=5.0,
    )
    record = parse_companyfacts(
        payload,
        prior_close=10.0,
        as_of="2026-12-18",
        splits=[],
        provider_market_cap=200_000_000,  # price × shares = 100m; 50% gap
    )
    assert record["market_cap"] == pytest.approx(100_000_000)
    assert record["market_cap_mismatch"] is True
    assert record["market_cap_mismatch_pct"] == pytest.approx(0.5)
    assert "market_cap_mismatch" in record["market_cap_warning"]
    assert "20%" in record["market_cap_warning"]


@pytest.mark.unit
def test_latest_cover_shares_reads_dei_tag():
    payload = _base_facts(
        dei_shares=743_701_257,
        dei_end="2026-10-26",
        dei_filed="2026-11-03",
        diluted=1,
        eps=1,
    )
    cover = latest_cover_shares(payload)
    assert cover["shares"] == pytest.approx(743_701_257)
    assert adjust_per_share(165.57, "2026-02-18", "2025-12-31", [("2026-04-06", 25.0)]) == pytest.approx(6.6228)


@pytest.mark.unit
def test_undated_eod_bar_keeps_todays_close(monkeypatch, tmp_path):
    monkeypatch.setenv("EODHD_API_KEY", "test-token")

    class _Today(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 18)

    monkeypatch.setattr("tradingagents.dataflows.eodhd.date", _Today)
    session = _EodSession([
        {"date": "2026-12-18", "close": 4857.2},
        {"date": "2026-12-17", "close": 4800.0},
    ])
    bar = fetch_eod_bar("NVR", session=session, cache_dir=tmp_path)
    assert bar["date"] == "2026-12-18"
    assert bar["close"] == pytest.approx(4857.2)
    assert session.params["to"] == "2026-12-18"


@pytest.mark.unit
def test_dated_eod_bar_selects_latest_close_on_or_before_as_of(monkeypatch, tmp_path):
    monkeypatch.setenv("EODHD_API_KEY", "test-token")
    session = _EodSession([
        {"date": "2026-12-18", "close": 11.0},
        {"date": "2026-12-17", "close": 10.0},
    ])
    bar = fetch_eod_bar("NVR", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    assert bar["date"] == "2026-12-18"
    assert bar["close"] == pytest.approx(11.0)


@pytest.mark.unit
def test_news_analyst_cap_is_15_and_duplicate_queries_do_not_burn_it():
    assert NEWS_MAX_TOOL_CALLS == 15
    logic = ConditionalLogic()
    unique = [
        _ai("get_news", {"ticker": "AAPL", "start_date": "2026-12-01", "end_date": f"2026-12-{day:02d}"}, f"n{day}")
        for day in range(1, 16)
    ]
    sixteenth = {"messages": unique + [_ai("get_news", {"ticker": "AAPL", "start_date": "2026-12-01", "end_date": "2026-12-16"}, "n16")]}
    assert logic.should_continue_news(sixteenth) == "News Analyst"
    fifteenth = {"messages": unique[:14] + [_ai("get_news", {"ticker": "MSFT", "start_date": "2026-12-01", "end_date": "2026-12-15"}, "n15")]}
    assert logic.should_continue_news(fifteenth) == "tools_news"

    repeated = [
        _ai("get_news", {"ticker": "AAPL", "start_date": "2026-12-11", "end_date": "2026-12-18"}, f"r{i}")
        for i in range(3)
    ]
    pending_dup = {
        "messages": unique[:10] + repeated + [
            _ai("get_news", {"ticker": " aapl ", "start_date": "2026-12-11", "end_date": "2026-12-18"}, "dup")
        ]
    }
    # 10 unique + repeats of one query stay under the 15 unique-query cap.
    assert tool_loop_stop_reason(
        pending_dup["messages"],
        max_calls=15,
        dedupe_news_queries=True,
    ) is None
    # Other analysts still stop at 10 raw calls.
    many = [_ai("get_valuation_metrics", {"ticker": str(i)}, f"v{i}") for i in range(10)]
    eleventh = many + [_ai("get_valuation_metrics", {"ticker": "x"}, "vx")]
    assert tool_loop_stop_reason(eleventh) == "max_tool_calls"


@pytest.mark.unit
def test_identical_news_queries_reuse_the_first_payload():
    begin_news_query_cache()
    calls = {"n": 0}

    def producer():
        calls["n"] += 1
        return "headline-1"

    first = cached_news_query(
        "get_news",
        {"ticker": "AAPL", "start_date": "2026-12-11", "end_date": "2026-12-18"},
        producer,
    )
    second = cached_news_query(
        "get_news",
        {"ticker": "aapl", "start_date": "2026-12-11", "end_date": "2026-12-18"},
        producer,
    )
    assert first == second == "headline-1"
    assert calls["n"] == 1


@pytest.mark.unit
def test_valuation_analyst_timeout_is_300s_and_others_stay_180s():
    assert timeout_for_agent("valuation") == 300
    assert timeout_for_agent("Valuation Analyst") == 300
    assert timeout_for_agent("valuation_analyst") == 300
    assert timeout_for_agent("news") == 180
    assert timeout_for_agent("fundamentals") == 180
    budget = activate_agent_budget("valuation", {"agent_guardrails": {"timeout_s": 180}})
    assert budget.timeout_s == 300
    other = activate_agent_budget("news", {"agent_guardrails": {"timeout_s": 180}})
    assert other.timeout_s == 180
    override = activate_agent_budget(
        "valuation_analyst",
        {"agent_guardrails": {"timeout_s": 180, "valuation_timeout_s": 300}},
    )
    assert override.timeout_s == 300


@pytest.mark.unit
def test_research_manager_timeout_is_300s_and_valuation_stays_300s():
    assert timeout_for_agent("research_manager") == 300
    assert timeout_for_agent("Research Manager") == 300
    assert timeout_for_agent("valuation") == 300
    assert timeout_for_agent("Valuation Analyst") == 300
    assert timeout_for_agent("valuation_analyst") == 300
    assert timeout_for_agent("news") == 180
    assert timeout_for_agent("fundamentals") == 180
    budget = activate_agent_budget("research_manager", {"agent_guardrails": {"timeout_s": 180}})
    assert budget.timeout_s == 300
    valuation = activate_agent_budget("valuation", {"agent_guardrails": {"timeout_s": 180}})
    assert valuation.timeout_s == 300
    other = activate_agent_budget("news", {"agent_guardrails": {"timeout_s": 180}})
    assert other.timeout_s == 180
    override = activate_agent_budget(
        "Research Manager",
        {"agent_guardrails": {"timeout_s": 180, "research_manager_timeout_s": 300}},
    )
    assert override.timeout_s == 300
    guards = DEFAULT_CONFIG["agent_guardrails"]
    assert guards["research_manager_timeout_s"] == 300
    assert guards["valuation_timeout_s"] == 300
    assert guards["timeout_s"] == 180
