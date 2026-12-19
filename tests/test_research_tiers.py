"""Tier 0/1/2 selection, Flash call count, and the research-lane clock."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.test_research_terminal import _good
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.numeric_screen import ScreenRow
from tradingagents.research.schedules import is_due, schedule_definitions
from tradingagents.research.tiers import (
    flash_model_name,
    run_tiered_research,
    select_tier2,
    tier2_top_n,
)


def _pass(ticker, sector, yield_, tab=None):
    return ScreenRow(
        ticker=ticker,
        passed=True,
        reasons=[],
        revisit_date=None,
        fcf_yield=yield_,
        roic=0.2,
        net_debt_to_ebitda=0.4,
        catalyst=False,
        basket="1",
        sector=sector,
        extra={"universe_tab": tab} if tab else {},
        outcome="pass",
    )


@pytest.mark.unit
def test_top_n_default_and_override(monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_TIER2_TOP_N_PER_SECTOR", raising=False)
    assert tier2_top_n(DEFAULT_CONFIG) == 3
    assert tier2_top_n({"research_pipeline": {"tier2_top_n_per_sector": 1}}) == 1
    monkeypatch.setenv("TRADINGAGENTS_TIER2_TOP_N_PER_SECTOR", "2")
    assert tier2_top_n(DEFAULT_CONFIG) == 2

    rows = [
        _pass("A1", "industrial", 0.09, "Technology"),
        _pass("A2", "industrial", 0.08, "Technology"),
        _pass("A3", "industrial", 0.07, "Technology"),
        _pass("A4", "industrial", 0.01, "Technology"),
        _pass("B1", "utilities", 0.2, "Utilities"),
        _pass("B2", "utilities", 0.1, "Utilities"),
        _pass("C1", "industrial", 0.5, "Healthcare"),
    ]
    picked = {item["ticker"]: item for item in select_tier2(rows, top_n=3, as_of="2026-12-18")}
    assert set(picked) == {"A1", "A2", "A3", "B1", "B2", "C1"}
    assert picked["A1"]["reasons"] == ["top_n_sector"]
    assert picked["A1"]["tab"] == "Technology"
    assert picked["C1"]["tab"] == "Healthcare"
    assert "A4" not in picked


@pytest.mark.unit
def test_materiality_and_catalyst_reasons_are_kept_together():
    rows = [_pass("AAA", "industrial", 0.02), _pass("BBB", "industrial", 0.5)]
    rows[0].extra["event_date"] = "2026-12-20"
    prior = {"AAA": {"outcome": "fail", "score": 0.02, "roic": 0.2, "fcf_yield": 0.02}}
    picked = select_tier2(
        rows,
        top_n=1,
        prior=prior,
        catalysts=[{"ticker": "BBB", "event_date": "2027-06-01"}, {"ticker": "AAA", "event_date": "2026-12-25"}],
        as_of="2026-12-18",
        config={"research_pipeline": {"catalyst_window_days": 30, "materiality_score_delta": 0.05}},
    )
    by = {item["ticker"]: item["reasons"] for item in picked}
    assert "top_n_sector" in by["BBB"]
    assert "upcoming_catalyst" not in by["BBB"]
    assert by["AAA"] == ["materiality_change", "upcoming_catalyst"]
    quiet = select_tier2([_pass("CCC", "industrial", 0.2)], top_n=0, catalysts=None, as_of="2026-12-18")
    assert quiet == []


@pytest.mark.unit
def test_tier0_makes_no_llm_call_and_tier1_calls_flash_once_per_passer(tmp_path):
    calls = []

    def provider(ticker):
        return _good()

    def flash(row):
        calls.append(row.ticker)
        return {"verdict": "watch", "thesis": "steady", "key_risk": "rates", "catalyst_note": "none"}

    result = run_tiered_research(
        ["AAA", "BBB"],
        provider,
        config=DEFAULT_CONFIG,
        as_of="2026-12-18",
        flash_fn=flash,
        artifact_dir=tmp_path,
        top_n=3,
        sectors={"AAA": "industrial", "BBB": "industrial"},
    )
    assert result["tier0"]["llm_calls"] == 0
    assert result["llm_calls"] == result["tier1"]["llm_calls"] == len(result["screen"].passed)
    assert calls == [row.ticker for row in result["screen"].passed]
    for memo in result["tier1"]["memos"]:
        path = tmp_path / "tier1" / f"{memo['ticker']}.json"
        assert path.exists()
        assert memo["verdict"] == "watch"
    assert flash_model_name(DEFAULT_CONFIG) == "deepseek/deepseek-v4.1-flash-1214"
    assert (
        flash_model_name({"research_pipeline": {"tier1_model": "google/gemini-3-flash-preview"}})
        == "google/gemini-3-flash-preview"
    )


@pytest.mark.unit
def test_research_lane_is_sunday_1800_pt_and_old_clocks_stay_disabled():
    rows = {row["id"]: row for row in schedule_definitions(DEFAULT_CONFIG)}
    nightly = rows["research_nightly"]
    assert nightly["enabled"] is False
    assert nightly["cron"] == "30 0 * * *"
    assert nightly["timezone"] == "America/Los_Angeles"
    assert nightly["concurrency"] == 8
    assert nightly["times"] == ["00:30"]
    weekly = rows["research_weekly"]
    assert weekly["enabled"] is True
    assert weekly["cron"] == "0 18 * * 0"
    assert weekly["timezone"] == "America/Los_Angeles"
    assert weekly["times"] == ["18:00"]
    desk = rows["trading_desk_twice_daily"]
    assert desk["enabled"] is False
    assert desk["times"] == ["05:30", "12:30"]
    assert desk["cron"] == ["30 5 * * 1-5", "30 12 * * 1-5"]
    zone = ZoneInfo("America/Los_Angeles")
    slot = datetime(2026, 12, 18, 0, 30, tzinfo=zone)
    assert is_due("research_nightly", slot, DEFAULT_CONFIG) is False
    sunday = datetime(2026, 12, 20, 18, 0, tzinfo=zone)
    assert is_due("research_weekly", sunday, DEFAULT_CONFIG) is True
    morning = datetime(2026, 12, 21, 5, 30, tzinfo=zone)
    desk_cfg = dict(DEFAULT_CONFIG)
    desk_cfg["terminal_mode"] = "trading_desk"
    assert is_due("trading_desk_twice_daily", morning, desk_cfg) is False
    assert is_due("trading_desk_weekly", morning, desk_cfg) is True
    assert is_due("research_weekly", morning, DEFAULT_CONFIG) is False
