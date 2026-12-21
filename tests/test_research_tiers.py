"""Tier 0/1/2 selection, Flash call count, and the research-lane clock."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.test_research_terminal import _good
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.numeric_screen import ScreenRow
from tradingagents.research.schedules import is_due, schedule_definitions
from tradingagents.research.tiers import (
    DCF_V2_TAB,
    NON_DCF_TAB,
    TIER1_RED_FLAGS,
    dividend_cut_excused_by_spinoff,
    family_percentile,
    flash_model_name,
    normalize_tier1_triage,
    rank_passes_by_tab,
    run_tiered_research,
    select_tier2,
    tier1_triage_prompt,
    tier2_top_n,
)
from tradingagents.research.valuation_v2 import DEFAULT_POLICY, TIER2_NEAR_ACCUMULATE_GAP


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


def _v2(row, *, rating=None, mos=None, status="valued", framework="baseline_dcf"):
    payload = {"status": status, "rating": rating, "margin_of_safety": mos, "framework": framework}
    row.extra["valuation_framework"] = framework
    row.extra["valuation_v2"] = payload
    row.extra["valuation"] = {"framework": framework, "outputs": {"valuation_v2": payload}}
    return row


@pytest.mark.unit
def test_tier2_v2_gate_keeps_buy_accumulate_and_near_hold_only():
    floor = DEFAULT_POLICY.accumulate_mos - TIER2_NEAR_ACCUMULATE_GAP
    rows = [
        _v2(_pass("BUY1", "industrial", 0.01, "Technology"), rating="Buy", mos=0.25),
        _v2(_pass("ACC1", "industrial", 0.02, "Technology"), rating="Accumulate", mos=0.12),
        _v2(_pass("NEAR", "industrial", 0.03, "Technology"), rating="Hold", mos=floor),
        _v2(_pass("FAR", "industrial", 0.20, "Technology"), rating="Hold", mos=floor - 0.001),
        _v2(_pass("TRIM", "industrial", 0.30, "Technology"), rating="Trim", mos=-0.12),
        _v2(_pass("AVOID", "industrial", 0.40, "Technology"), rating="Avoid", mos=-0.30),
        _v2(_pass("NONE", "industrial", 0.50, "Technology"), rating=None, mos=None, status="not_valued"),
    ]
    # A catalyst must not pull a Trim onto the DCF lane.
    rows[4].extra["event_date"] = "2026-12-20"
    picked = {
        item["ticker"]: item
        for item in select_tier2(
            rows,
            top_n=1,
            as_of="2026-12-18",
            catalysts=[{"ticker": "TRIM", "event_date": "2026-12-25"}],
            config={"research_pipeline": {"catalyst_window_days": 30}},
        )
    }
    assert set(picked) == {"BUY1", "ACC1", "NEAR"}
    assert {item["tab"] for item in picked.values()} == {DCF_V2_TAB}
    assert {item["lane"] for item in picked.values()} == {"dcf"}
    assert picked["NEAR"]["margin_of_safety"] == pytest.approx(floor)
    assert "FAR" not in picked and "TRIM" not in picked and "AVOID" not in picked and "NONE" not in picked


@pytest.mark.unit
def test_non_dcf_names_keep_legacy_ranking_on_their_own_tab():
    bank_hi = _v2(
        _pass("BANK", "financials", 0.02, "Financials"),
        status="not_eligible",
        framework="justified_ptbv",
    )
    bank_lo = _v2(
        _pass("INSR", "financials", 0.08, "Financials"),
        status="not_eligible",
        framework="pb_vs_roe",
    )
    # Banks rank on valuation_ratio, lower is better. The cheaper name wins.
    bank_hi.extra["valuation_ratio"] = 1.1
    bank_lo.extra["valuation_ratio"] = 3.5
    reit = _v2(
        _pass("REIT", "reits", 0.01, "Real Estate"),
        status="not_eligible",
        framework="nav_affo",
    )
    reit_lo = _v2(
        _pass("REIT2", "reits", 0.09, "Real Estate"),
        status="not_eligible",
        framework="nav_affo",
    )
    reit.extra["ffo_proxy_yield"] = 0.06
    reit_lo.extra["ffo_proxy_yield"] = 0.02
    buy = _v2(_pass("DCF", "industrial", 0.01, "Technology"), rating="Buy", mos=0.30)
    picked = select_tier2(
        [bank_hi, bank_lo, reit, reit_lo, buy], top_n=1, as_of="2026-12-18"
    )
    by = {item["ticker"]: item for item in picked}
    assert by["DCF"]["tab"] == DCF_V2_TAB and by["DCF"]["lane"] == "dcf"
    non_dcf = [item for item in picked if item["lane"] == "non_dcf"]
    assert {item["ticker"] for item in non_dcf} == {"BANK", "REIT"}
    assert {item["tab"] for item in non_dcf} == {NON_DCF_TAB}
    assert by["BANK"]["reasons"] == ["top_n_sector"]
    assert by["BANK"]["universe_tab"] == "Financials"
    assert by["REIT"]["universe_tab"] == "Real Estate"
    assert "INSR" not in by and "REIT2" not in by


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
def test_research_lane_is_monday_0300_pt_and_old_clocks_stay_disabled():
    rows = {row["id"]: row for row in schedule_definitions(DEFAULT_CONFIG)}
    nightly = rows["research_nightly"]
    assert nightly["enabled"] is False
    assert nightly["cron"] == "30 0 * * *"
    assert nightly["timezone"] == "America/Los_Angeles"
    assert nightly["concurrency"] == 8
    assert nightly["times"] == ["00:30"]
    weekly = rows["research_weekly"]
    assert weekly["enabled"] is True
    assert weekly["cron"] == "0 3 * * 1"
    assert weekly["timezone"] == "America/Los_Angeles"
    assert weekly["times"] == ["03:00"]
    desk = rows["trading_desk_twice_daily"]
    assert desk["enabled"] is False
    assert desk["times"] == ["05:30", "12:30"]
    assert desk["cron"] == ["30 5 * * 1-5", "30 12 * * 1-5"]
    zone = ZoneInfo("America/Los_Angeles")
    slot = datetime(2026, 12, 18, 0, 30, tzinfo=zone)
    assert is_due("research_nightly", slot, DEFAULT_CONFIG) is False
    monday_research = datetime(2026, 12, 21, 3, 0, tzinfo=zone)
    assert is_due("research_weekly", monday_research, DEFAULT_CONFIG) is True
    morning = datetime(2026, 12, 21, 5, 30, tzinfo=zone)
    desk_cfg = dict(DEFAULT_CONFIG)
    desk_cfg["terminal_mode"] = "trading_desk"
    assert is_due("trading_desk_twice_daily", morning, desk_cfg) is False
    assert is_due("trading_desk_weekly", morning, desk_cfg) is True
    assert is_due("research_weekly", morning, DEFAULT_CONFIG) is False


def _rank_row(ticker, *, tab, sector, extra=None, fcf_yield=None, outcome="pass"):
    payload = {"universe_tab": tab}
    if extra:
        payload.update(extra)
    return ScreenRow(
        ticker=ticker,
        passed=outcome == "pass",
        reasons=[],
        revisit_date=None,
        fcf_yield=fcf_yield,
        roic=0.2,
        net_debt_to_ebitda=0.4,
        catalyst=False,
        basket="1",
        sector=sector,
        extra=payload,
        outcome=outcome,
    )


@pytest.mark.unit
def test_family_percentile_direction_ties_and_singletons():
    assert family_percentile(0.4, [0.4], higher_is_better=True) == pytest.approx(0.5)
    assert family_percentile(3.2, [3.2], higher_is_better=False) == pytest.approx(0.5)
    assert family_percentile(None, [0.1, 0.2], higher_is_better=True) == pytest.approx(0.0)
    # Higher-is-better: 0.9 best, 0.5 worst.
    assert family_percentile(0.9, [0.5, 0.7, 0.9], higher_is_better=True) == pytest.approx(1.0)
    assert family_percentile(0.5, [0.5, 0.7, 0.9], higher_is_better=True) == pytest.approx(0.0)
    # Lower-is-better valuation_ratio: 1.0 best, 3.2 worst.
    assert family_percentile(1.0, [1.0, 2.0, 3.2], higher_is_better=False) == pytest.approx(1.0)
    assert family_percentile(3.2, [1.0, 2.0, 3.2], higher_is_better=False) == pytest.approx(0.0)
    # Two-way tie shares the average rank: ranks 1 and 2 → average 1.5 → 0.75 of 3.
    tied = family_percentile(0.8, [0.8, 0.8, 0.2], higher_is_better=True)
    assert tied == pytest.approx(0.75)


@pytest.mark.unit
def test_rank_passes_by_tab_percentiles_mixed_financials_and_drops_excluded():
    rows = [
        _rank_row(
            "PAY1",
            tab="Financials",
            sector=None,
            extra={"rank_on_debt_quality": True, "debt_quality_spread": 0.90},
        ),
        _rank_row(
            "PAY2",
            tab="Financials",
            sector=None,
            extra={"rank_on_debt_quality": True, "debt_quality_spread": 0.50},
        ),
        _rank_row(
            "CHEAP",
            tab="Financials",
            sector="financials",
            extra={"valuation_ratio": 1.00, "excluded_from_new_buy_ranking": False},
        ),
        _rank_row(
            "RICH",
            tab="Financials",
            sector="financials",
            extra={"valuation_ratio": 3.20, "excluded_from_new_buy_ranking": True},
        ),
        _rank_row(
            "FAIR",
            tab="Financials",
            sector="financials",
            extra={"valuation_ratio": 1.10, "excluded_from_new_buy_ranking": False},
        ),
        _rank_row("YLD1", tab="Technology", sector=None, fcf_yield=0.08),
        _rank_row("YLD2", tab="Technology", sector=None, fcf_yield=0.02),
    ]
    ranked = dict(rank_passes_by_tab(rows))
    financials = [row.ticker for row in ranked["Financials"]]
    assert "RICH" not in financials
    # Family percentiles: PAY1 1.0, CHEAP 1.0 (lower ratio), FAIR 0.0, PAY2 0.0.
    # Tie at 1.0 breaks by ticker: CHEAP before PAY1. Then FAIR / PAY2 by ticker.
    assert financials == ["CHEAP", "PAY1", "FAIR", "PAY2"]
    # Raw scores would have put RICH (3.20) above PAY1 (0.90). Percentiles do not.
    assert financials[0] != "RICH"
    assert [row.ticker for row in ranked["Technology"]] == ["YLD1", "YLD2"]


@pytest.mark.unit
@pytest.mark.parametrize("flag", list(TIER1_RED_FLAGS))
def test_tier1_drops_each_named_red_flag_and_filters_tier2(flag, tmp_path):
    def provider(ticker):
        return _good()

    def flash(row):
        if row.ticker == "AAA":
            return {
                "decision": "drop",
                "red_flag_type": flag,
                "reason": f"{flag} cited in the latest 10-K",
            }
        return {"decision": "keep", "reason": "valuation looks full", "red_flag_type": None}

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
    assert result["tier1"]["drop_count"] == 1
    assert result["tier1"]["drops"] == [
        {
            "ticker": "AAA",
            "red_flag_type": flag,
            "reason": f"{flag} cited in the latest 10-K",
        }
    ]
    assert result["tier1"]["kept"] == ["BBB"]
    promoted = {item["ticker"] for item in result["tier2"]["promoted"]}
    assert "AAA" not in promoted
    assert "BBB" in promoted
    memo = next(item for item in result["tier1"]["memos"] if item["ticker"] == "AAA")
    assert memo["decision"] == "drop"
    assert memo["red_flag_type"] == flag


@pytest.mark.unit
def test_tier1_keeps_non_red_flag_concerns_and_legacy_watch_memos():
    def provider(ticker):
        return _good()

    def flash(row):
        if row.ticker == "AAA":
            return {
                "decision": "drop",
                "red_flag_type": "valuation",
                "reason": "multiple is rich versus history",
            }
        return {"verdict": "watch", "thesis": "steady", "key_risk": "cyclicality"}

    result = run_tiered_research(
        ["AAA", "BBB"],
        provider,
        config=DEFAULT_CONFIG,
        as_of="2026-12-18",
        flash_fn=flash,
        top_n=3,
        sectors={"AAA": "industrial", "BBB": "industrial"},
    )
    assert result["tier1"]["drops"] == []
    assert set(result["tier1"]["kept"]) == {"AAA", "BBB"}
    promoted = {item["ticker"] for item in result["tier2"]["promoted"]}
    assert promoted == {"AAA", "BBB"}
    aaa = next(item for item in result["tier1"]["memos"] if item["ticker"] == "AAA")
    assert aaa["decision"] == "keep"
    assert aaa["red_flag_type"] is None


def _tier1_row(ticker, extra=None):
    return ScreenRow(
        ticker=ticker,
        passed=True,
        reasons=[],
        revisit_date=None,
        fcf_yield=0.08,
        roic=0.2,
        net_debt_to_ebitda=0.4,
        catalyst=False,
        basket="1",
        sector="industrial",
        extra=extra or {},
        outcome="pass",
    )


@pytest.mark.unit
def test_tier1_prompt_states_the_spinoff_dividend_cut_exception():
    prompt = tier1_triage_prompt(_tier1_row("HON"), as_of="2026-12-18")
    assert "dividend_cut" in prompt
    assert "6 months" in prompt
    assert "Item 2.01" in prompt
    assert "spin-off" in prompt
    assert "Honeywell" in prompt
    assert "2026-06-29" in prompt


@pytest.mark.unit
def test_tier1_dividend_cut_without_spinoff_8k_is_dropped(tmp_path):
    def provider(ticker):
        return _good()

    def flash(row):
        if row.ticker == "AAA":
            return {
                "decision": "drop",
                "red_flag_type": "dividend_cut",
                "reason": "dividend cut on 2026-08-15",
                "dividend_cut_date": "2026-08-15",
            }
        return {"decision": "keep", "reason": "steady", "red_flag_type": None}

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
    assert result["tier1"]["drops"] == [
        {
            "ticker": "AAA",
            "red_flag_type": "dividend_cut",
            "reason": "dividend cut on 2026-08-15",
        }
    ]
    assert result["tier1"]["kept"] == ["BBB"]
    memo = next(item for item in result["tier1"]["memos"] if item["ticker"] == "AAA")
    assert memo["decision"] == "drop"
    assert memo["red_flag_type"] == "dividend_cut"


@pytest.mark.unit
def test_tier1_dividend_cut_within_six_months_of_spinoff_8k_is_kept():
    payload = {
        "decision": "drop",
        "red_flag_type": "dividend_cut",
        "reason": "Honeywell reset the dividend in August 2026",
        "dividend_cut_date": "2026-08-15",
        "filings": [
            {
                "form": "8-K",
                "date": "2026-06-29",
                "items": ["2.01"],
                "description": "Completion of spin-off / separation",
            }
        ],
    }
    assert dividend_cut_excused_by_spinoff(payload, as_of="2026-12-18") is True
    memo = normalize_tier1_triage(payload, as_of="2026-12-18")
    assert memo["decision"] == "keep"
    assert memo["red_flag_type"] is None
    assert memo["dividend_cut_spinoff_exception"] is True

    def provider(ticker):
        metrics = _good()
        if ticker == "HON":
            metrics = {
                **metrics,
                "filings": payload["filings"],
                "dividend_cut_date": "2026-08-15",
            }
        return metrics

    def flash(row):
        if row.ticker == "HON":
            return {
                "decision": "drop",
                "red_flag_type": "dividend_cut",
                "reason": "dividend reset after separation",
                "dividend_cut_date": "2026-08-15",
            }
        return {"decision": "keep", "reason": "steady", "red_flag_type": None}

    result = run_tiered_research(
        ["HON", "BBB"],
        provider,
        config=DEFAULT_CONFIG,
        as_of="2026-12-18",
        flash_fn=flash,
        top_n=3,
        sectors={"HON": "industrial", "BBB": "industrial"},
    )
    assert result["tier1"]["drops"] == []
    assert set(result["tier1"]["kept"]) == {"HON", "BBB"}
    hon = next(item for item in result["tier1"]["memos"] if item["ticker"] == "HON")
    assert hon["decision"] == "keep"
    assert hon["red_flag_type"] is None
    assert hon["dividend_cut_spinoff_exception"] is True


@pytest.mark.unit
def test_tier1_dividend_cut_more_than_six_months_after_spinoff_8k_is_dropped():
    payload = {
        "decision": "drop",
        "red_flag_type": "dividend_cut",
        "reason": "dividend cut on 2026-08-15",
        "dividend_cut_date": "2026-08-15",
        "filings": [
            {
                "form": "8-K",
                "date": "2026-01-10",
                "items": ["2.01"],
                "description": "Completion of disposal of assets",
            }
        ],
    }
    assert dividend_cut_excused_by_spinoff(payload, as_of="2026-12-18") is False
    memo = normalize_tier1_triage(payload, as_of="2026-12-18")
    assert memo["decision"] == "drop"
    assert memo["red_flag_type"] == "dividend_cut"

    def provider(ticker):
        metrics = _good()
        if ticker == "AAA":
            metrics = {
                **metrics,
                "filings": payload["filings"],
                "dividend_cut_date": "2026-08-15",
            }
        return metrics

    def flash(row):
        if row.ticker == "AAA":
            return {
                "decision": "drop",
                "red_flag_type": "dividend_cut",
                "reason": "dividend cut on 2026-08-15",
                "dividend_cut_date": "2026-08-15",
            }
        return {"decision": "keep", "reason": "steady", "red_flag_type": None}

    result = run_tiered_research(
        ["AAA", "BBB"],
        provider,
        config=DEFAULT_CONFIG,
        as_of="2026-12-18",
        flash_fn=flash,
        top_n=3,
        sectors={"AAA": "industrial", "BBB": "industrial"},
    )
    assert result["tier1"]["drop_count"] == 1
    assert result["tier1"]["drops"][0]["ticker"] == "AAA"
    assert result["tier1"]["drops"][0]["red_flag_type"] == "dividend_cut"
    assert result["tier1"]["kept"] == ["BBB"]

