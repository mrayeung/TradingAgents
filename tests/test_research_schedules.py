"""Active vs disabled research/desk clocks and mid-week Tier 2 triggers."""

from __future__ import annotations

import copy
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from tests.test_research_terminal import _good
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.schedules import (
    default_schedules,
    due_schedules,
    is_due,
    run_daily_tier0,
    run_weekly_research,
    schedule_definitions,
)
from tradingagents.research.triggers import (
    TRIGGER_BASKET2_CATALYST,
    TRIGGER_NEW_FILING,
    TRIGGER_PRICE_DROP,
    evaluate_midweek_tier2_triggers,
    run_midweek_tier2,
)
from tradingagents.research.universe import UniverseRow

PT = ZoneInfo("America/Los_Angeles")


def _cfg() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


def _rows(config: dict | None = None) -> dict[str, dict]:
    return {row["id"]: row for row in schedule_definitions(config or _cfg())}


@pytest.mark.unit
def test_old_nightly_and_twice_daily_schedules_are_present_and_disabled():
    rows = _rows()
    fallback = default_schedules()
    for source in (rows, fallback):
        nightly = source["research_nightly"]
        desk = source["trading_desk_twice_daily"]
        assert nightly["enabled"] is False
        assert nightly["times"] == ["00:30"]
        assert nightly["cron"] == "30 0 * * *"
        assert nightly["timezone"] == "America/Los_Angeles"
        assert desk["enabled"] is False
        assert desk["times"] == ["05:30", "12:30"]
        assert desk["cron"] == ["30 5 * * 1-5", "30 12 * * 1-5"]
        assert desk["timezone"] == "America/Los_Angeles"

    night = datetime(2026, 12, 18, 0, 30, tzinfo=PT)
    morning = datetime(2026, 12, 14, 5, 30, tzinfo=PT)
    afternoon = datetime(2026, 12, 14, 12, 30, tzinfo=PT)
    desk_cfg = _cfg()
    desk_cfg["terminal_mode"] = "trading_desk"
    assert is_due("research_nightly", night, _cfg()) is False
    assert is_due("trading_desk_twice_daily", morning, desk_cfg) is False
    assert is_due("trading_desk_twice_daily", afternoon, desk_cfg) is False
    assert "research_nightly" not in due_schedules(night, _cfg())
    assert "trading_desk_twice_daily" not in due_schedules(morning, desk_cfg)


@pytest.mark.unit
def test_weekly_monday_research_daily_tier0_and_monday_desk_schedules():
    rows = _rows()
    weekly = rows["research_weekly"]
    assert weekly["enabled"] is True
    assert weekly["cadence"] == "weekly"
    assert weekly["timezone"] == "America/Los_Angeles"
    assert weekly["cron"] == "0 3 * * 1"
    assert weekly["times"] == ["03:00"]
    assert weekly["weekday"] == 0
    assert weekly["steps"] == ["tier0_code_screen", "tier1_flash_triage", "tier2_promote"]

    tier0 = rows["daily_tier0_code_screen"]
    assert tier0["enabled"] is True
    assert tier0["cadence"] == "daily"
    assert tier0["use_llm"] is False
    assert tier0["steps"] == ["tier0_code_screen"]
    assert tier0["timezone"] == "America/Los_Angeles"

    midweek = rows["midweek_tier2_triggers"]
    assert midweek["enabled"] is True
    assert midweek["trigger_only"] is True
    assert midweek["cron"] == "0 18 * * 3"
    assert midweek["price_drop_pct"] == 0.10
    assert midweek["catalyst_window_days"] == 7

    desk = rows["trading_desk_weekly"]
    assert desk["enabled"] is True
    assert desk["requires_trading_desk"] is True
    assert desk["cron"] == "30 5 * * 1"
    assert desk["times"] == ["05:30"]
    assert desk["timezone"] == "America/Los_Angeles"
    on_demand = rows["trading_desk_on_demand"]
    assert on_demand["enabled"] is True
    assert on_demand["cadence"] == "on_demand"
    assert on_demand["requires_trading_desk"] is True

    sunday = datetime(2026, 12, 20, 18, 0, tzinfo=PT)
    monday_research = datetime(2026, 12, 21, 3, 0, tzinfo=PT)
    monday_off = datetime(2026, 12, 21, 3, 1, tzinfo=PT)
    monday_desk = datetime(2026, 12, 21, 5, 30, tzinfo=PT)
    wednesday = datetime(2026, 12, 23, 18, 0, tzinfo=PT)
    assert is_due("research_weekly", monday_research, _cfg()) is True
    assert is_due("research_weekly", monday_off, _cfg()) is False
    assert is_due("research_weekly", sunday, _cfg()) is False
    assert is_due("research_weekly", date(2026, 12, 21), _cfg()) is True
    assert is_due("research_weekly", date(2026, 12, 20), _cfg()) is False
    assert is_due("daily_tier0_code_screen", date(2026, 12, 16), _cfg()) is True
    assert is_due("midweek_tier2_triggers", wednesday, _cfg()) is True
    assert is_due("midweek_tier2_triggers", sunday, _cfg()) is False

    desk_cfg = _cfg()
    desk_cfg["terminal_mode"] = "trading_desk"
    assert is_due("trading_desk_weekly", monday_desk, desk_cfg) is True
    assert is_due("trading_desk_weekly", monday_desk, _cfg()) is False
    tuesday = datetime(2026, 12, 22, 5, 30, tzinfo=PT)
    assert is_due("trading_desk_weekly", tuesday, desk_cfg) is False
    assert is_due("trading_desk_on_demand", monday_desk, desk_cfg) is False
    due = due_schedules(monday_research, _cfg())
    assert "research_weekly" in due
    assert "research_nightly" not in due


@pytest.mark.unit
def test_daily_tier0_makes_no_llm_call():
    result = run_daily_tier0(
        ["AAA"],
        lambda ticker: _good(),
        config=_cfg(),
        as_of="2026-12-18",
        sectors={"AAA": "industrial"},
    )
    assert result["schedule"] == "daily_tier0_code_screen"
    assert result["use_llm"] is False
    assert result["llm_calls"] == 0
    assert result["screen"].passed or result["screen"].rejected or result["screen"].data_gap


@pytest.mark.unit
def test_weekly_research_runs_tiered_pipeline_without_requiring_llm_hooks():
    result = run_weekly_research(
        ["AAA"],
        lambda ticker: _good(),
        config=_cfg(),
        as_of="2026-12-18",
        sectors={"AAA": "industrial"},
    )
    assert result["schedule"] == "research_weekly"
    assert result["tier0"]["llm_calls"] == 0
    assert result["llm_calls"] == 0


@pytest.mark.unit
def test_midweek_trigger_new_10k_and_10q():
    as_of = "2026-12-23"
    ten_k = evaluate_midweek_tier2_triggers(
        ["AAA", "BBB"],
        as_of=as_of,
        filings={
            "AAA": {"form": "10-K", "filed": "2026-12-22", "accession": "0001"},
            "BBB": {"form": "10-K", "filed": "2026-11-01", "accession": "0000"},
        },
        prior_filings={
            "AAA": {"form": "10-K", "filed": "2025-12-20", "accession": "9999"},
            "BBB": {"form": "10-K", "filed": "2026-11-01", "accession": "0000"},
        },
        last_run="2026-12-16",
    )
    assert [row["ticker"] for row in ten_k] == ["AAA"]
    assert ten_k[0]["reasons"] == [TRIGGER_NEW_FILING]

    ten_q = evaluate_midweek_tier2_triggers(
        ["CCC"],
        as_of=as_of,
        filings={"CCC": {"form": "10-Q", "filed": "2026-12-21", "accession": "q2"}},
        prior_filings={"CCC": {"form": "10-Q", "filed": "2026-09-20", "accession": "q1"}},
        last_run="2026-12-16",
    )
    assert ten_q[0]["reasons"] == [TRIGGER_NEW_FILING]


@pytest.mark.unit
def test_midweek_trigger_price_drop_at_least_10_percent():
    hit = evaluate_midweek_tier2_triggers(
        ["DROP", "FLAT", "SMALL"],
        as_of="2026-12-23",
        prices={"DROP": 90.0, "FLAT": 100.0, "SMALL": 90.1},
        prior_week_prices={"DROP": 100.0, "FLAT": 100.0, "SMALL": 100.0},
    )
    by = {row["ticker"]: row for row in hit}
    assert list(by) == ["DROP"]
    assert by["DROP"]["reasons"] == [TRIGGER_PRICE_DROP]
    assert by["DROP"]["price_drop"] == pytest.approx(0.10)


@pytest.mark.unit
def test_midweek_trigger_basket2_catalyst_within_7_days():
    rows = [
        UniverseRow("FDA1", "Catalysts", "FDA catalyst", "Watch", "2"),
        UniverseRow("FDA2", "Catalysts", "FDA catalyst", "Watch", "2"),
        UniverseRow("CORE", "Healthcare", "Oncology", "Core", "1"),
    ]
    hit = evaluate_midweek_tier2_triggers(
        ["FDA1", "FDA2", "CORE"],
        as_of="2026-12-23",
        universe_rows=rows,
        catalysts=[
            {"ticker": "FDA1", "event_date": "2026-12-28"},
            {"ticker": "FDA2", "catalyst_date": "2027-01-15"},
            {"ticker": "CORE", "event_date": "2026-12-24"},
        ],
    )
    assert [row["ticker"] for row in hit] == ["FDA1"]
    assert hit[0]["reasons"] == [TRIGGER_BASKET2_CATALYST]
    assert hit[0]["catalyst_date"] == "2026-12-28"

    edge = evaluate_midweek_tier2_triggers(
        ["FDA1"],
        as_of="2026-12-23",
        baskets={"FDA1": "2"},
        catalysts=[{"ticker": "FDA1", "date": "2026-12-30"}],
    )
    assert edge[0]["reasons"] == [TRIGGER_BASKET2_CATALYST]


@pytest.mark.unit
def test_midweek_no_trigger_makes_zero_llm_calls_and_passes_only_triggered_tickers():
    calls: list[str] = []

    def hook(item):
        calls.append(item["ticker"])
        return item

    quiet = run_midweek_tier2(
        ["AAA", "BBB"],
        as_of="2026-12-23",
        filings={"AAA": {"form": "8-K", "filed": "2026-12-22"}},
        prices={"AAA": 99.0, "BBB": 50.0},
        prior_week_prices={"AAA": 100.0, "BBB": 50.0},
        baskets={"AAA": "1", "BBB": "2"},
        catalysts=[{"ticker": "BBB", "event_date": "2027-02-01"}],
        flash_fn=hook,
        tier2_fn=hook,
        config=_cfg(),
    )
    assert quiet["triggered"] == []
    assert quiet["tier2"] == []
    assert quiet["llm_calls"] == 0
    assert quiet["use_llm"] is False
    assert calls == []

    fired = run_midweek_tier2(
        ["AAA", "BBB", "CCC"],
        as_of="2026-12-23",
        prices={"AAA": 80.0, "BBB": 100.0, "CCC": 100.0},
        prior_week_prices={"AAA": 100.0, "BBB": 100.0, "CCC": 100.0},
        flash_fn=hook,
        tier2_fn=hook,
        config=_cfg(),
    )
    assert fired["tickers"] == ["AAA"]
    assert [item["ticker"] for item in fired["tier2"]] == ["AAA"]
    assert fired["llm_calls"] == 2
    assert calls == ["AAA", "AAA"]
