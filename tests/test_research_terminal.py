"""Research-terminal flags, screen, fact check, batch PM, cash overlay, thesis, schedules.

The trading-desk agents, trigger loops, and T+5 / T+20 grading stay importable.
Defaults turn them off. Flipping a flag puts the node or the loop body back.
"""

from __future__ import annotations

import copy
from datetime import date, datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from langgraph.graph import START

from tradingagents.agents.analysts.quantitative_analyst import create_quantitative_analyst
from tradingagents.agents.managers.research_manager import create_research_manager
from tradingagents.agents.risk_mgmt.aggressive_debator import create_aggressive_debator
from tradingagents.agents.risk_mgmt.conservative_debator import create_conservative_debator
from tradingagents.agents.risk_mgmt.neutral_debator import create_neutral_debator
from tradingagents.agents.schemas import PortfolioRating, ResearchPlan, render_research_plan
from tradingagents.agents.trader.trader import create_trader
from tradingagents.agents.utils.regime_tools import _reco_bias
from tradingagents.dataflows.config import get_config, set_config
from tradingagents.dataflows.eodhd import normalize_eodhd_symbol, parse_fundamentals
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.setup import GraphSetup
from tradingagents.graph.trading_graph import TradingAgentsGraph
from tradingagents.research.batch_pm import rank_buy_list
from tradingagents.research.cadence import daily_code_reprice, event_driven_memo_tickers
from tradingagents.research.cash_overlay import cash_overlay_from_prices
from tradingagents.research.execution import run_handoff
from tradingagents.research.fact_check import fact_check_memo
from tradingagents.research.flags import (
    TradingDeskOptInError,
    apply_process_terminal_mode,
    assert_desk_agents_allowed,
    dispatch_agent,
    env_terminal_mode,
    grading_enabled,
    run_trigger_loop,
    terminal_mode,
    trading_agents_opted_in,
)
from tradingagents.research.loops import inner_trigger, middle_trigger, outer_trigger
from tradingagents.research.numeric_screen import run_numeric_screen
from tradingagents.research.pipeline import run_research_batch
from tradingagents.research.schedules import (
    is_due,
    next_preopen,
    quarterly_run_dates,
    run_quarterly,
    run_weekly,
    schedule_definitions,
)
from tradingagents.research.thesis import ThesisBook, criterion_triggered
from tradingagents.research.universe import (
    UniverseRow,
    load_universe,
    screen_sector_for,
    universe_path,
)


def _cfg() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


def _disclose(text: str, *, basket: str, cluster: str, tab: str) -> str:
    """Mark every memo-sourced KPI not disclosed so fact check can pass."""
    from tradingagents.research.sector_kpis import memo_kpi_items, resolve_kpi_group

    group = resolve_kpi_group(basket=basket, cluster=cluster, tab=tab).group
    lines = [text]
    lines.extend(f"{item}: not disclosed" for item in memo_kpi_items(group))
    return "\n".join(lines)


def _good(
    fcf=0.08,
    roic=0.18,
    leverage=0.6,
    sbc_fcf=50.0,
    conversion=0.90,
) -> dict:
    return {
        "fcf_yield": fcf,
        "roic": roic,
        "net_debt_to_ebitda": leverage,
        "sbc_adjusted_fcf": sbc_fcf,
        "fcf_conversion": conversion,
    }


def _graph(config, selected=("market", "social", "news", "fundamentals"), parallel=True):
    tools = {
        key: (lambda state: {})
        for key in (
            "market",
            "social",
            "news",
            "fundamentals",
            "valuation",
            "market_technician",
        )
    }
    setup = GraphSetup(
        quick_thinking_llm=mock.MagicMock(),
        deep_thinking_llm=mock.MagicMock(),
        debate_llm=mock.MagicMock(),
        tool_nodes=tools,
        conditional_logic=ConditionalLogic(),
    )
    workflow = setup.setup_graph(
        selected,
        debate_mode="5",
        parallel_analysts=parallel,
        config=config,
    )
    return workflow.compile()


def _node_ids(graph) -> set[str]:
    return set(graph.get_graph().nodes)


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestConfigFlags:
    def test_research_defaults(self):
        agents = DEFAULT_CONFIG["agents"]
        assert DEFAULT_CONFIG["terminal_mode"] == "research"
        assert agents["fundamentals_analyst"] is True
        assert agents["valuation_analyst"] is True
        assert agents["news_analyst"] is True
        assert agents["bull_researcher"] is True
        assert agents["bear_researcher"] is True
        assert agents["research_manager"] is True
        assert agents["quantitative_analyst"] is True
        assert agents["market_technician"] is True
        assert agents["portfolio_manager"] is True
        for name in (
            "sentiment_analyst",
            "market_analyst",
            "trader",
            "aggressive_debator",
            "conservative_debator",
            "neutral_debator",
            "head_of_trader_desk",
            "parallel_analyst_manager",
            "desk_group_chats",
        ):
            assert agents[name] is False, name
        assert DEFAULT_CONFIG["loops"] == {"outer": False, "middle": False, "inner": False}
        assert DEFAULT_CONFIG["memory_feedback"]["t5_t20_grading"] is False
        assert DEFAULT_CONFIG["memory_feedback"]["grading_horizons"] == [5, 20]
        quant = DEFAULT_CONFIG["quant_hmm"]
        assert quant["mode"] == "cash_overlay"
        assert quant["run_per_ticker"] is False
        assert quant["enforce_ready_gate"] is False
        assert quant["per_ticker_ready_gate"] is False
        assert quant["benchmark"] == "SPY"
        assert set(quant["cash_targets"]) == {"BULL", "SIDEWAYS", "BEAR"}
        assert quant["cash_targets_status"] == "proposal_until_backtested"
        assert DEFAULT_CONFIG["allow_trading_agents"] is False
        assert DEFAULT_CONFIG["news_fold_in"]["absorb_sentiment"] is True
        assert DEFAULT_CONFIG["news_fold_in"]["absorb_market"] is True
        assert DEFAULT_CONFIG["numeric_screen"]["catalyst_skip_metrics"] == [
            "sbc_adjusted_fcf",
            "fcf_conversion",
        ]
        assert "min_fcf_yield" not in DEFAULT_CONFIG["numeric_screen"]
        assert DEFAULT_CONFIG["numeric_screen"]["min_roic"] == 0.10
        assert DEFAULT_CONFIG["batch_pm"]["max_names_per_cluster"] == 2
        assert DEFAULT_CONFIG["batch_pm"]["correlation_cap"] == 0.8

    def test_desk_modules_still_import(self):
        assert callable(create_trader)
        assert callable(create_aggressive_debator)
        assert callable(create_conservative_debator)
        assert callable(create_neutral_debator)
        assert callable(outer_trigger)
        assert callable(middle_trigger)
        assert callable(inner_trigger)

    def test_disabled_loops_do_not_call_the_body(self):
        called = []

        def _body(name, sink):
            def run():
                sink.append(name)
            return run

        for name in ("outer", "middle", "inner"):
            result = run_trigger_loop(name, _cfg(), body=_body(name, called))
            assert result["executed"] is False
            assert result["reason"] == "disabled"
        assert called == []

    def test_enabled_loop_runs_the_body(self):
        cfg = _cfg()
        cfg["loops"]["inner"] = True
        result = run_trigger_loop("inner", cfg, body=lambda: {"trigger": "inner", "ok": True})
        assert result["executed"] is True
        assert result["result"]["ok"] is True

    def test_external_desk_personas_have_flags_and_no_runtime(self):
        disabled = dispatch_agent("head_of_trader_desk", _cfg())
        assert disabled["executed"] is False
        assert disabled["reason"] == "disabled"
        cfg = _cfg()
        cfg["allow_trading_agents"] = True
        cfg["agents"]["desk_group_chats"] = True
        enabled = dispatch_agent("desk_group_chats", cfg)
        assert enabled["executed"] is False
        assert enabled["reason"] == "not_in_repo"

    def test_research_graph_bypasses_desk_nodes(self):
        nodes = _node_ids(_graph(_cfg()))
        assert "Trader" not in nodes
        assert "Aggressive Analyst" not in nodes
        assert "Conservative Analyst" not in nodes
        assert "Neutral Analyst" not in nodes
        assert "Portfolio Manager" not in nodes
        assert "Parallel Analysts" not in nodes
        assert "Quantitative Analyst" not in nodes
        assert "Market Analyst" not in nodes
        assert "Sentiment Analyst" not in nodes
        for kept in (
            "Fundamentals Analyst",
            "Valuation Analyst",
            "News Analyst",
            "Bull Researcher",
            "Bear Researcher",
            "Research Manager",
            "Fact Check",
        ):
            assert kept in nodes

    def test_flipping_flags_restores_the_desk_path(self):
        cfg = _cfg()
        cfg["terminal_mode"] = "trading_desk"
        for name in (
            "trader",
            "aggressive_debator",
            "conservative_debator",
            "neutral_debator",
            "parallel_analyst_manager",
            "market_analyst",
            "sentiment_analyst",
        ):
            cfg["agents"][name] = True
        cfg["quant_hmm"]["run_per_ticker"] = True
        cfg["fact_check"]["enabled"] = False
        nodes = _node_ids(_graph(cfg, parallel=True))
        for kept in (
            "Quantitative Analyst",
            "Parallel Analysts",
            "Trader",
            "Aggressive Analyst",
            "Conservative Analyst",
            "Neutral Analyst",
            "Portfolio Manager",
        ):
            assert kept in nodes
        assert "Fact Check" not in nodes

    def test_omitted_config_defaults_to_research(self):
        assert terminal_mode(None) == "research"
        assert terminal_mode({}) == "research"
        nodes = _node_ids(_graph(None, parallel=False))
        assert "Quantitative Analyst" not in nodes
        assert "Trader" not in nodes
        assert "Portfolio Manager" not in nodes
        assert "Fact Check" in nodes
        assert "Fundamentals Analyst" in nodes
        drawing = _graph(None, parallel=False).get_graph()
        starts = [edge.target for edge in drawing.edges if edge.source == START]
        assert starts == ["Fundamentals Analyst"]

    def test_desk_agents_require_an_explicit_opt_in(self):
        cfg = _cfg()
        cfg["agents"]["trader"] = True
        cfg["agents"]["aggressive_debator"] = True
        with pytest.raises(TradingDeskOptInError, match="allow_trading_agents"):
            _graph(cfg, parallel=False)

        opted = _cfg()
        opted["allow_trading_agents"] = True
        opted["terminal_mode"] = "research"
        opted["agents"]["trader"] = True
        nodes = _node_ids(_graph(opted, parallel=False))
        assert "Trader" in nodes


@pytest.mark.unit
class TestGradingFlag:
    def test_default_skips_memory_grading(self):
        graph = object.__new__(TradingAgentsGraph)
        graph.config = _cfg()
        graph.memory_log = mock.Mock()
        graph.reflector = mock.Mock()
        assert grading_enabled(graph.config) is False
        graph._resolve_pending_entries("AAPL")
        graph.memory_log.get_pending_entries.assert_not_called()
        graph.reflector.reflect_on_final_decision.assert_not_called()
        assert graph.resolve_all_pending() == []

    def test_legacy_config_still_grades(self):
        assert grading_enabled({}) is True
        assert grading_enabled({"memory_feedback": {"t5_t20_grading": True}}) is True


# ---------------------------------------------------------------------------
# Numeric screen + EODHD parse
# ---------------------------------------------------------------------------


def _eodhd_payload():
    return {
        "Highlights": {"MarketCapitalization": 1_000_000_000},
        "Financials": {
            "Cash_Flow": {
                "yearly": {
                    "2023-12-31": {"freeCashFlow": 40_000_000, "stockBasedCompensation": 5_000_000},
                    "2024-12-31": {"freeCashFlow": 80_000_000, "stockBasedCompensation": 10_000_000},
                }
            },
            "Income_Statement": {
                "yearly": {
                    "2024-12-31": {
                        "ebitda": 120_000_000,
                        "operatingIncome": 100_000_000,
                        "incomeBeforeTax": 90_000_000,
                        "incomeTaxExpense": 18_000_000,
                        "netIncome": 72_000_000,
                    }
                }
            },
            "Balance_Sheet": {
                "yearly": {
                    "2024-12-31": {
                        "netDebt": 60_000_000,
                        "totalStockholderEquity": 400_000_000,
                        "shortLongTermDebtTotal": 100_000_000,
                        "cash": 40_000_000,
                    }
                }
            },
        },
    }


@pytest.mark.unit
class TestNumericScreen:
    def test_eodhd_fcf_is_net_of_sbc(self):
        parsed = parse_fundamentals(_eodhd_payload())
        assert parsed["stock_based_compensation"] == 10_000_000
        assert parsed["free_cash_flow"] == 80_000_000
        assert parsed["sbc_adjusted_fcf"] == (
            parsed["free_cash_flow"] - parsed["stock_based_compensation"]
        )
        assert parsed["sbc_adjusted_fcf"] == 70_000_000
        assert parsed["fcf_yield"] == pytest.approx(0.07)  # 70 / 1000
        assert parsed["fcf_conversion"] == pytest.approx(70_000_000 / 72_000_000)
        assert parsed["roic"] == pytest.approx(80_000_000 / 460_000_000)
        assert parsed["net_debt_to_ebitda"] == pytest.approx(0.5)
        assert parsed["period"] == "2024-12-31"

    def test_quality_gates_do_not_cut_on_fcf_yield(self):
        def provider(ticker):
            return {
                "AAA": _good(),
                "LOW": _good(fcf=0.01),
                "NEG": _good(sbc_fcf=-1),
                "CONV": _good(conversion=0.2),
                "ROIC": _good(roic=0.10),
                "LEV": _good(leverage=6),
            }[ticker]

        result = run_numeric_screen(
            ["AAA", "LOW", "NEG", "CONV", "ROIC", "LEV"],
            provider,
            config=_cfg(),
            as_of="2026-01-01",
        )
        assert "AAA" in result.survivors
        assert "LOW" in result.survivors
        low = next(row for row in result.passed if row.ticker == "LOW")
        assert low.fcf_yield == pytest.approx(0.01)
        reasons = {row.ticker: row.reasons[0] for row in result.rejected}
        assert "sbc_adjusted_fcf" in reasons["NEG"]
        assert "stock-based compensation" in reasons["NEG"]
        assert "fcf_conversion" in reasons["CONV"]
        assert "roic" in reasons["ROIC"]
        assert "net_debt_to_ebitda" in reasons["LEV"]
        assert "fcf_yield" not in " ".join(reasons.values())
        assert {row.revisit_date for row in result.rejected} == {"2026-04-01"}

    def test_fda_and_basket_2_skip_the_fcf_quality_gates(self):
        def provider(ticker):
            # BASK fails SBC-adjusted FCF and conversion, and is a catalyst.
            # XBI is a catalyst too, but it also fails the ROIC cut.
            if ticker == "XBI":
                return _good(sbc_fcf=-20, conversion=0.1, roic=0.01)
            if ticker == "BASK":
                return _good(sbc_fcf=-5, conversion=0.1)
            return _good()

        result = run_numeric_screen(
            ["AAA", "XBI", "BASK"],
            provider,
            baskets={"XBI": "fda", "BASK": "basket_2"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert "AAA" in result.survivors
        assert "BASK" in result.survivors
        assert "XBI" not in result.survivors
        xbi = next(row for row in result.rejected if row.ticker == "XBI")
        assert xbi.catalyst is True
        assert any("roic" in reason for reason in xbi.reasons)
        assert not any("sbc_adjusted_fcf" in reason for reason in xbi.reasons)
        assert not any("fcf_yield" in reason for reason in xbi.reasons)

    def test_sector_overrides(self):
        def provider(ticker):
            rows = {
                "JPM": {
                    "rotce": 0.16,
                    "cet1": 0.13,
                    "price_to_tangible_book": 1.6,
                    "roic": 0.01,
                    "net_debt_to_ebitda": 99,
                    "sbc_adjusted_fcf": -10,
                },
                "BADBANK": {
                    "rotce": 0.10,
                    "cet1": 0.13,
                    "price_to_tangible_book": 1.2,
                },
                "NEE": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.05,
                    "ffo_to_debt": 0.20,
                    "net_debt_to_ebitda": 5.4,
                    "roic": 0.01,
                },
                "DEBTUTIL": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.05,
                    "ffo_to_debt": 0.05,
                    "net_debt_to_ebitda": 5.6,
                },
                "PLD": {
                    "ffo_proxy_yield": 0.05,
                    "ffo_per_share_growth_3y": 0.04,
                    "net_debt_to_ebitda": 6.4,
                },
                "MMP": {**_good(leverage=4.4), "ocf_to_dividends": 2.0},
                "TIGHT": {**_good(leverage=4.6), "ocf_to_dividends": 2.0},
                "VNOM": {**_good(), "royalty": True},
                "XOM": _good(),
            }
            return rows[ticker]

        result = run_numeric_screen(
            ["JPM", "BADBANK", "NEE", "DEBTUTIL", "PLD", "MMP", "TIGHT", "VNOM", "XOM"],
            provider,
            sectors={
                "JPM": "financials",
                "BADBANK": "financials",
                "NEE": "utilities",
                "DEBTUTIL": "utilities",
                "PLD": "reits",
                "MMP": "midstream",
                "TIGHT": "midstream",
                "VNOM": "commodities",
                "XOM": "commodities",
            },
            config=_cfg(),
            as_of="2026-01-01",
        )
        assert set(result.survivors) >= {"JPM", "NEE", "PLD", "MMP", "VNOM"}
        reasons = {row.ticker: " ".join(row.reasons) for row in result.rejected}
        assert "rotce" in reasons["BADBANK"]
        assert "ffo_to_debt" in reasons["DEBTUTIL"]
        assert "0.1200" in reasons["DEBTUTIL"]
        assert "net_debt_to_ebitda" in reasons["TIGHT"]
        assert "royalty" in reasons["XOM"]
        assert "price-taker" in reasons["XOM"]


# ---------------------------------------------------------------------------
# Fact check, memo, batch PM
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestFactCheckAndBatch:
    def test_mismatch_is_flagged_and_a_match_is_not(self):
        memo = "ROIC is 18%. FCF yield is 9%. Net debt/EBITDA is 0.6x."
        report = fact_check_memo(memo, _good(fcf=0.04, roic=0.18, leverage=0.6), config=_cfg())
        assert report.ok is False
        flagged = {item.metric for item in report.mismatches}
        assert flagged == {"fcf_yield"}
        assert any(row["metric"] == "roic" for row in report.checked)

    def test_research_plan_renders_the_one_page_memo(self):
        plan = ResearchPlan(
            recommendation=PortfolioRating.BUY,
            rationale="The bull's evidence on returns held.",
            strategic_actions="Start a position.",
            moat_call="wide — switching costs",
            fair_value_low=80,
            fair_value_high=120,
            key_debate="Whether ROIC stays above 15%.",
            kill_criteria=["ROIC falls below 10%", "Net debt/EBITDA rises above 3"],
            cash_runway="18 months",
            event_date="2026-09-01",
            implied_odds="35%",
        )
        text = render_research_plan(plan)
        assert "**Moat call**: wide" in text
        assert "**Fair-value range**: 80" in text
        assert "**Key debate**:" in text
        assert "ROIC falls below 10%" in text
        assert "event 2026-09-01" in text
        # The original three sections are still there.
        assert "**Recommendation**: Buy" in text

    def test_batch_pm_cluster_correlation_and_speculative_caps(self):
        memos = [
            {"ticker": "AAA", "rating": "Buy", "cluster": "software", "speculative": False},
            {"ticker": "BBB", "rating": "Buy", "cluster": "software", "speculative": False},
            {"ticker": "CCC", "rating": "Buy", "cluster": "software", "speculative": False},
            {"ticker": "GGG", "rating": "Buy", "cluster": "software", "speculative": False},
            {"ticker": "DDD", "rating": "Overweight", "cluster": "semis", "speculative": False},
            {"ticker": "EEE", "rating": "Buy", "cluster": "biotech", "speculative": True},
            {"ticker": "FFF", "rating": "Buy", "cluster": "biotech", "speculative": True},
            {"ticker": "HHH", "rating": "Hold", "cluster": "software", "speculative": False},
        ]
        # BBB is correlated with AAA, so it drops before the cluster fills.
        # GGG is the third software name and hits the cluster cap of 2.
        correlation = {
            "AAA": {"BBB": 0.91, "CCC": 0.2, "DDD": 0.1, "GGG": 0.1},
            "BBB": {"AAA": 0.91},
            "CCC": {"AAA": 0.2, "GGG": 0.1},
            "DDD": {"AAA": 0.1},
            "GGG": {"AAA": 0.1, "CCC": 0.1},
        }
        cfg = _cfg()
        cfg["batch_pm"]["speculative_sleeve_cap"] = 0.25
        ranked = rank_buy_list(memos, correlation=correlation, config=cfg)
        tickers = [row["ticker"] for row in ranked["buy_list"]]
        assert "BBB" not in tickers
        assert "GGG" not in tickers
        assert "AAA" in tickers and "CCC" in tickers
        assert "HHH" not in tickers
        assert "EEE" in tickers
        assert "FFF" not in tickers
        reasons = {row["ticker"]: row["drop_reason"] for row in ranked["dropped"]}
        assert "correlation" in reasons["BBB"]
        assert "cluster" in reasons["GGG"]
        assert "speculative sleeve" in reasons["FFF"]

    def test_fcf_yield_breaks_rating_ties_and_never_drops(self):
        memos = [
            {"ticker": "LOW", "rating": "Buy", "cluster": "a", "fcf_yield": 0.02},
            {"ticker": "HIGH", "rating": "Buy", "cluster": "b", "fcf_yield": 0.11},
        ]
        ranked = rank_buy_list(memos, config=_cfg())
        assert [row["ticker"] for row in ranked["buy_list"]] == ["HIGH", "LOW"]
        assert ranked["dropped"] == []

    def test_pipeline_blocks_a_mismatched_memo_and_overlays_cash_once(self):
        calls = {"n": 0}

        def provider(ticker):
            calls["n"] += 1
            if ticker == "BAD":
                return _good(sbc_fcf=-1)
            return _good()

        memos = {
            "AAA": {
                "ticker": "AAA",
                "rating": "Buy",
                "cluster": "software",
                "text": "ROIC is 18%. FCF yield is 8%. Net debt/EBITDA is 0.6x.",
            },
            "CCC": {
                "ticker": "CCC",
                "rating": "Buy",
                "cluster": "software",
                "text": "ROIC is 18%. FCF yield is 20%. Net debt/EBITDA is 0.6x.",
            },
        }
        # BAD fails the screen. CCC survives the screen but the memo misstates FCF.
        result = run_research_batch(
            ["AAA", "BAD", "CCC"],
            provider,
            config=_cfg(),
            as_of="2026-03-02",
            memos=memos,
            benchmark_prices=[100.0] * 5,
        )
        assert result["screen"]["passed"] == ["AAA", "CCC"]
        assert result["screen"]["rejected"][0]["ticker"] == "BAD"
        assert "sbc_adjusted_fcf" in result["screen"]["rejected"][0]["reason"]
        assert result["screen"]["rejected"][0]["revisit_date"]
        assert [row["ticker"] for row in result["buy_list"]] == ["AAA"]
        assert result["fact_flagged"][0]["ticker"] == "CCC"
        assert result["fact_flagged"][0]["fact_check"]["ok"] is False


# ---------------------------------------------------------------------------
# Quant HMM cash overlay
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCashOverlay:
    def test_sideways_index_is_not_ready_but_overlay_still_maps_regime(self):
        # 1% drift across the whole sample. Every 20-day stride is SIDEWAYS,
        # so BULL and BEAR never collect the 30-sample READY floor.
        close = np.linspace(100, 101, 800)
        decision = cash_overlay_from_prices(close, _cfg(), benchmark="SPY")
        assert decision["ready"] is False
        assert decision["applied"] is True
        assert decision["regime_name"] == "SIDEWAYS"
        assert decision["cash_target"] == DEFAULT_CONFIG["quant_hmm"]["cash_targets"]["SIDEWAYS"]
        assert decision["enforce_ready_gate"] is False
        assert decision["cash_targets_status"] == "proposal_until_backtested"
        assert "until backtested" in decision["cash_targets_note"]
        assert decision["benchmark"] == "SPY"

    def test_bull_regime_maps_without_the_ready_gate(self):
        close = 100 * np.cumprod(np.full(500, 1.004))
        decision = cash_overlay_from_prices(close, _cfg(), benchmark="QQQ")
        assert decision["ready"] is False
        assert decision["regime_name"] == "BULL"
        assert decision["cash_target"] == DEFAULT_CONFIG["quant_hmm"]["cash_targets"]["BULL"]

    def test_ready_gate_can_be_turned_back_on(self):
        cfg = _cfg()
        cfg["quant_hmm"]["enforce_ready_gate"] = True
        close = np.linspace(100, 101, 800)
        decision = cash_overlay_from_prices(close, cfg)
        assert decision["applied"] is False
        assert decision["reason"] == "ready_gate"
        assert decision["cash_target"] is None
        assert decision["regime_name"] == "SIDEWAYS"

    def test_per_ticker_ready_gate_code_remains(self):
        unread = SimpleNamespace(ready=False, has_edge=True, position=1.0)
        blocked = _reco_bias(unread, enforce_ready_gate=True)
        assert "not ready" in blocked.lower()
        opened = _reco_bias(unread, enforce_ready_gate=False)
        assert "not ready" not in opened.lower()
        assert "OVERWEIGHT" in opened

    def test_per_ticker_node_is_bypassed_until_the_flag_is_on(self):
        previous = get_config()
        try:
            set_config(_cfg())
            node = create_quantitative_analyst()
            with mock.patch(
                "tradingagents.agents.analysts.quantitative_analyst.compute_regime_report",
                side_effect=AssertionError("per-ticker HMM should not run"),
            ):
                out = node({"company_of_interest": "AAPL", "trade_date": "2026-12-14"})
            assert "cash overlay" in out["quantitative_report"]

            cfg = _cfg()
            cfg["quant_hmm"]["run_per_ticker"] = True
            set_config(cfg)
            with mock.patch(
                "tradingagents.agents.analysts.quantitative_analyst.compute_regime_report",
                return_value="per-ticker report",
            ) as compute:
                out = node({"company_of_interest": "AAPL", "trade_date": "2026-12-14"})
            compute.assert_called_once()
            assert out["quantitative_report"] == "per-ticker report"
        finally:
            set_config(previous)


# ---------------------------------------------------------------------------
# Thesis tracker, handoff, schedules
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestThesisAndHandoff:
    def test_kill_check_annual_review_and_rejected_log(self, tmp_path):
        book = ThesisBook(tmp_path / "rejected.jsonl")
        book.open_thesis(
            "AAA",
            [{"metric": "roic", "op": "<", "value": 0.10, "label": "ROIC < 10%"}],
            opened_on="2025-01-15",
        )
        book.open_thesis(
            "BBB",
            [{"metric": "fcf_yield", "op": "<", "value": 0.03}],
            opened_on="2026-06-01",
        )
        flagged = book.quarterly_kill_check({"AAA": {"roic": 0.08}, "BBB": {"fcf_yield": 0.05}})
        assert [row["ticker"] for row in flagged] == ["AAA"]
        assert criterion_triggered({"metric": "roic", "op": "<", "value": 0.10}, {"roic": 0.08})
        due = book.annual_reviews_due("2026-01-15")
        assert [row["ticker"] for row in due] == ["AAA"]
        assert book.annual_reviews_due("2026-01-14") == []

        screen = run_numeric_screen(
            ["ZZZ"],
            lambda ticker: _good(sbc_fcf=-1),
            config=_cfg(),
            as_of="2026-01-01",
        )
        book.log_screen_rejections(screen.rejected, as_of=screen.as_of)
        reloaded = ThesisBook(tmp_path / "rejected.jsonl")
        assert reloaded.rejections[0]["ticker"] == "ZZZ"
        assert "sbc_adjusted_fcf" in reloaded.rejections[0]["reason"]
        assert reloaded.rejections[0]["revisit_date"] == "2026-04-01"

    def test_handoff_splits_approved_names_into_dated_catalyst_tranches(self):
        buy_list = [
            {"rank": 1, "ticker": "AAA", "rating": "Buy", "cluster": "software"},
            {"rank": 2, "ticker": "BBB", "rating": "Overweight", "cluster": "semis"},
        ]
        catalysts = {
            "AAA": [
                {"date": "2026-05-01", "name": "investor day", "share": 1},
                {"date": "2026-08-15", "name": "earnings", "share": 1},
            ],
            "BBB": [{"date": "2026-06-01", "name": "rate case"}],
        }
        held = run_handoff(
            buy_list,
            cash_target=0.15,
            catalysts=catalysts,
            user_approved=False,
            send=True,
            config=_cfg(),
        )
        assert all(row["status"] == "pending_user_approval" for row in held["orders"])
        assert all(row["ibkr_status"] == "not_sent" for row in held["orders"])
        assert held["tranches"] == []

        staged = run_handoff(
            buy_list,
            cash_target=0.15,
            catalysts=catalysts,
            user_approved=True,
            send=False,
            config=_cfg(),
        )
        aaa = [row for row in staged["orders"] if row["ticker"] == "AAA"]
        assert [row["tranche"]["catalyst_date"] for row in aaa] == ["2026-05-01", "2026-08-15"]
        assert [row["tranche"]["catalyst"] for row in aaa] == ["investor day", "earnings"]
        assert sum(row["weight"] for row in aaa) == pytest.approx(aaa[0]["weight"] * 2)
        assert all(row["ibkr_status"] == "staged_pending_send_approval" for row in aaa)
        bbb = next(row for row in staged["orders"] if row["ticker"] == "BBB")
        assert bbb["tranche"]["catalyst_date"] == "2026-06-01"
        assert bbb["weight"] <= DEFAULT_CONFIG["execution"]["max_name_weight"]
        assert "timing" not in bbb
        assert "entry_level" not in bbb

        missing = run_handoff(
            [{"rank": 1, "ticker": "CCC", "rating": "Buy", "cluster": "other"}],
            cash_target=0.15,
            catalysts={},
            user_approved=True,
            send=True,
            config=_cfg(),
        )
        assert missing["orders"] == []
        assert missing["blocked"][0]["ticker"] == "CCC"
        assert "dated catalyst" in missing["blocked"][0]["risk"][-1]

        sent = run_handoff(
            [buy_list[1]],
            cash_target=0.15,
            catalysts=catalysts,
            user_approved=True,
            send=True,
            config=_cfg(),
        )
        assert sent["orders"][0]["ibkr_status"] == "sent"
        assert sent["orders"][0]["transmit"] is True
        assert sent["orders"][0]["tranche"]["catalyst_date"] == "2026-06-01"

    def test_schedule_definitions_and_due_dates(self):
        rows = {row["id"]: row for row in schedule_definitions(_cfg())}
        assert rows["on_demand"]["steps"] == [
            "numeric_screen",
            "analyst_memos",
            "fact_check",
            "batch_pm_ranked_buy_list",
        ]
        assert rows["weekly_monday_preopen"]["cron"] == "30 8 * * 1"
        assert rows["weekly_monday_preopen"]["timezone"] == "America/New_York"
        assert "reprice_fcf_yields" in rows["weekly_monday_preopen"]["steps"]
        assert "flag_triggered_kill_criteria" in rows["weekly_monday_preopen"]["steps"]
        assert "refresh_catalysts_30d" in rows["weekly_monday_preopen"]["steps"]
        quarterly = rows["quarterly_post_earnings_13f"]
        assert quarterly["months"] == [2, 5, 8, 11]
        assert quarterly["day"] == 20
        assert quarterly["cron"] == "30 8 20-26 2,5,8,11 1"
        assert "full_rescreen" in quarterly["steps"]
        assert "memos_for_new_candidates" in quarterly["steps"]

        assert is_due("weekly_monday_preopen", date(2026, 12, 14), _cfg()) is True
        assert is_due("weekly_monday_preopen", date(2026, 12, 18), _cfg()) is False
        qdates = quarterly_run_dates(2026, _cfg())
        assert [day.month for day in qdates] == [2, 5, 8, 11]
        assert all(day.weekday() == 0 and 20 <= day.day <= 26 for day in qdates)
        assert is_due("quarterly_post_earnings_13f", qdates[0], _cfg()) is True
        assert is_due("on_demand", qdates[0], _cfg()) is False

        nxt = next_preopen(
            datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("America/New_York")),
            _cfg(),
        )
        assert nxt.date() == date(2026, 12, 21)
        assert (nxt.hour, nxt.minute) == (8, 30)

    def test_weekly_and_quarterly_jobs(self):
        book = ThesisBook()
        book.open_thesis(
            "AAA",
            [{"metric": "roic", "op": "<", "value": 0.1}],
            opened_on="2026-01-01",
        )
        weekly = run_weekly(
            positions=[{"ticker": "AAA", "fcf_yield": 0.05}],
            provider=lambda ticker: _good(fcf=0.09),
            book=book,
            metrics_by_ticker={"AAA": {"roic": 0.05}},
            catalysts=[
                {"ticker": "FDA1", "event_date": "2026-04-01", "name": "PDUFA"},
                {"ticker": "FDA2", "event_date": "2026-06-01", "name": "later"},
            ],
            as_of="2026-03-15",
        )
        assert weekly["fcf_yields"][0]["fcf_yield"] == pytest.approx(0.09)
        assert weekly["kill_criteria"][0]["ticker"] == "AAA"
        assert [row["ticker"] for row in weekly["catalysts_30d"]] == ["FDA1"]

        quarterly = run_quarterly(
            ["AAA", "NEW", "WEAK"],
            lambda ticker: _good() if ticker != "WEAK" else _good(sbc_fcf=-1),
            existing_candidates=["AAA"],
            config=_cfg(),
            as_of="2026-05-18",
        )
        assert quarterly["new_candidates"] == ["NEW"]
        assert quarterly["memo_for"] == ["NEW"]


@pytest.mark.unit
def test_catalyst_prompt_is_added_for_an_fda_name():
    captured = {}

    class _LLM:
        def with_structured_output(self, schema):
            return self

        def invoke(self, prompt):
            captured["prompt"] = prompt
            return ResearchPlan(
                recommendation=PortfolioRating.HOLD,
                rationale="x",
                strategic_actions="y",
            )

    previous = get_config()
    set_config(_cfg())
    try:
        create_research_manager(_LLM())({
            "company_of_interest": "XBI",
            "basket": "fda",
            "catalyst": True,
            "investment_debate_state": {
                "history": "h",
                "bull_history": "b",
                "bear_history": "r",
                "current_response": "",
                "judge_decision": "",
                "count": 1,
            },
        })
    finally:
        set_config(previous)
    prompt = captured["prompt"]
    assert "Moat call" in prompt
    assert "Kill criteria" in prompt
    assert "cash runway" in prompt.lower()
    assert "implied odds" in prompt.lower()


@pytest.mark.unit
def test_news_prompt_folds_sentiment_and_market_context():
    from tradingagents.agents.analysts.news_analyst import _folded_responsibilities

    previous = get_config()
    set_config(_cfg())
    try:
        text = _folded_responsibilities()
    finally:
        set_config(previous)
    assert "Sentiment Analyst" in text
    assert "Market Analyst" in text
    assert "get_news" in text


def _write_universe(path, rows: list[tuple[str, str, str, str, str]]) -> None:
    lines = ["ticker,tab,cluster,status,basket"]
    lines.extend(",".join(row) for row in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.unit
class TestUniverseFile:
    def test_seed_file_has_the_master_columns_and_rows(self):
        path = universe_path(_cfg())
        rows = load_universe(path)
        assert len(rows) >= 496  # universe only grows; duplicates checked below
        tickers = [row.ticker for row in rows]
        assert len(tickers) == len(set(tickers))
        by_ticker = {row.ticker: row for row in rows}
        assert by_ticker["ASML"].as_dict() == {
            "ticker": "ASML",
            "tab": "Technology",
            "cluster": "Semi equipment",
            "status": "Candidate",
            "basket": "1",
        }
        assert by_ticker["LEU"].as_dict() == {
            "ticker": "LEU",
            "tab": "Nuclear & Rare Earth",
            "cluster": "Nuclear fuel",
            "status": "Basket 2",
            "basket": "2",
        }
        assert by_ticker["ASML"].is_speculative() is False
        assert by_ticker["LEU"].is_speculative() is True
        assert by_ticker["LEU"].screen_basket() == "basket_2"
        fda = [row for row in rows if row.tab == "Catalysts" and row.basket == "2"]
        assert len(fda) == 43  # UTHR, EXEL moved to Healthcare basket 1 (2026-12-18)
        assert all(row.is_speculative() and row.screen_basket() == "basket_2" for row in fda)

    def test_csv_cluster_and_basket_2_cap_the_buy_list(self, tmp_path):
        path = tmp_path / "universe.csv"
        _write_universe(path, [
            ("AAA", "Technology", "Semis", "Candidate", "1"),
            ("BBB", "Technology", "Semis", "Candidate", "1"),
            ("CCC", "Technology", "Semis", "Candidate", "1"),
            ("B2A", "Nuclear & Rare Earth", "Fuel", "Basket 2", "2"),
            ("B2B", "Nuclear & Rare Earth", "Materials", "Basket 2", "2"),
        ])
        cfg = _cfg()
        cfg["universe_file"] = str(path)
        cfg["batch_pm"]["speculative_sleeve_cap"] = 0.34
        memos = {
            "AAA": {"ticker": "AAA", "rating": "Buy", "text": _disclose("ROIC is 18%.", basket="1", cluster="Semis", tab="Technology")},
            "BBB": {"ticker": "BBB", "rating": "Buy", "text": _disclose("ROIC is 18%.", basket="1", cluster="Semis", tab="Technology")},
            "CCC": {"ticker": "CCC", "rating": "Buy", "text": _disclose("ROIC is 18%.", basket="1", cluster="Semis", tab="Technology")},
            "B2A": {"ticker": "B2A", "rating": "Buy", "text": _disclose("ROIC is 18%.", basket="2", cluster="Fuel", tab="Nuclear & Rare Earth")},
            "B2B": {"ticker": "B2B", "rating": "Buy", "text": _disclose("ROIC is 18%.", basket="2", cluster="Materials", tab="Nuclear & Rare Earth")},
        }
        result = run_research_batch(
            None,
            lambda ticker: _good(),
            config=cfg,
            as_of="2026-03-02",
            memos=memos,
        )
        buy = {row["ticker"]: row for row in result["buy_list"]}
        semis = [row for row in result["buy_list"] if row["cluster"] == "Semis"]
        assert len(semis) == 2
        dropped = {row["ticker"]: row["drop_reason"] for row in result["dropped"]}
        assert "cluster" in dropped["CCC"]
        assert buy["B2A"]["speculative"] is True
        assert buy["B2A"]["basket"] == "2"
        assert buy["B2A"]["status"] == "Basket 2"
        assert "B2B" not in buy
        assert "speculative sleeve" in dropped["B2B"]

    def test_one_off_endpoint_screens_and_can_append(self, tmp_path):
        from desk_server.research_routes import _OneOffBody, research_one_off

        path = tmp_path / "universe.csv"
        _write_universe(path, [("ASML", "Technology", "Semi equipment", "Candidate", "1")])
        previous = get_config()
        cfg = _cfg()
        cfg["universe_file"] = str(path)
        set_config(cfg)
        try:
            body = _OneOffBody(
                ticker="nvda",
                tab="Technology",
                cluster="Semis",
                status="Candidate",
                basket="1",
                metrics=_good(),
                memo={
                    "rating": "Buy",
                    "text": _disclose(
                        "ROIC is 18%. FCF yield is 8%.",
                        basket="1",
                        cluster="Semis",
                        tab="Technology",
                    ),
                },
                append=True,
                as_of="2026-04-01",
            )
            payload = research_one_off(body)
        finally:
            set_config(previous)
        assert payload["universe_row"]["ticker"] == "NVDA"
        assert payload["appended"] is True
        assert payload["screen"]["passed"] == ["NVDA"]
        assert payload["buy_list"][0]["cluster"] == "Semis"
        assert payload["buy_list"][0]["tab"] == "Technology"
        stored = load_universe(path)
        assert [row.ticker for row in stored] == ["ASML", "NVDA"]

    def test_cli_prints_the_master_universe(self):
        from typer.testing import CliRunner

        import cli.main as cli_main

        result = CliRunner().invoke(cli_main.app, ["research"])
        assert result.exit_code == 0
        assert "ASML" in result.output
        assert "LEU" in result.output
        assert "Semi equipment" in result.output
        assert "Basket 2" in result.output


@pytest.mark.unit
class TestResearchCadence:
    def test_daily_reprice_flags_threshold_and_kill_without_an_llm(self):
        book = ThesisBook()
        book.open_thesis(
            "AAA",
            [{"metric": "roic", "op": "<", "value": 0.10}],
            opened_on="2026-01-01",
        )
        calls = {"llm": 0}

        def provider(ticker):
            return _good(fcf=0.06, roic=0.04)

        result = daily_code_reprice(
            [{"ticker": "AAA", "fcf_yield": 0.03}, {"ticker": "BBB", "fcf_yield": 0.08}],
            provider,
            config=_cfg(),
            book=book,
            metrics_by_ticker={"AAA": {"roic": 0.04}, "BBB": {"roic": 0.20}},
        )
        assert result["use_llm"] is False
        assert calls["llm"] == 0
        assert result["buy_threshold_flags"][0]["ticker"] == "AAA"
        assert result["buy_threshold_flags"][0]["fcf_yield"] == pytest.approx(0.06)
        assert [row["ticker"] for row in result["kill_criteria"]] == ["AAA"]
        assert all(row["ticker"] != "BBB" for row in result["buy_threshold_flags"])

    def test_event_driven_memo_is_only_holdings_and_candidates(self):
        rows = [
            UniverseRow("AAA", "Technology", "Semis", "Candidate", "1"),
            UniverseRow("BBB", "Technology", "Semis", "Holding", "1"),
            UniverseRow("LEU", "Nuclear & Rare Earth", "Nuclear fuel", "Basket 2", "2"),
            UniverseRow("CCC", "Technology", "Software", "Candidate", "1"),
        ]
        due = event_driven_memo_tickers(
            rows,
            as_of="2026-05-01",
            earnings={"AAA": "2026-05-01", "CCC": "2026-06-01"},
            catalysts=[{"ticker": "BBB", "event_date": "2026-05-01"}, {"ticker": "LEU", "event_date": "2026-05-01"}],
        )
        assert due == ["AAA", "BBB"]

    def test_research_schedules_stay_off_the_twice_daily_clock(self):
        rows = {row["id"]: row for row in schedule_definitions(_cfg())}
        daily = rows["daily_code_only_reprice"]
        assert daily["use_llm"] is False
        assert daily["cadence"] == "daily"
        assert rows["event_driven_memo"]["use_llm"] is True
        assert rows["event_driven_memo"]["cadence"] == "event"
        assert rows["on_demand"]["description"] == "When a name is added"
        assert rows["weekly_monday_preopen"]["cron"] == "30 8 * * 1"
        assert rows["quarterly_post_earnings_13f"]["day"] == 20
        desk = rows["trading_desk_twice_daily"]
        assert desk["enabled"] is False
        assert desk["requires_trading_desk"] is True
        assert desk["timezone"] == "America/Los_Angeles"
        assert desk["times"] == ["05:30", "12:30"]
        assert desk["use_llm"] is True
        weekly_desk = rows["trading_desk_weekly"]
        assert weekly_desk["cron"] == "30 5 * * 1"
        assert weekly_desk["times"] == ["05:30"]
        assert rows["trading_desk_on_demand"]["cadence"] == "on_demand"
        assert rows["research_nightly"]["enabled"] is False
        assert rows["research_weekly"]["cron"] == "0 3 * * 1"
        assert rows["daily_tier0_code_screen"]["use_llm"] is False

        morning = datetime(2026, 12, 14, 5, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        afternoon = datetime(2026, 12, 14, 12, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        off_slot = datetime(2026, 12, 14, 5, 31, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert is_due("trading_desk_twice_daily", morning, _cfg()) is False
        assert is_due("daily_code_only_reprice", date(2026, 12, 15), _cfg()) is True
        assert is_due("daily_tier0_code_screen", date(2026, 12, 15), _cfg()) is True
        assert is_due("event_driven_memo", morning, _cfg()) is False

        desk_cfg = _cfg()
        desk_cfg["terminal_mode"] = "trading_desk"
        assert is_due("trading_desk_twice_daily", morning, desk_cfg) is False
        assert is_due("trading_desk_twice_daily", afternoon, desk_cfg) is False
        assert is_due("trading_desk_twice_daily", off_slot, desk_cfg) is False
        weekend = datetime(2026, 12, 12, 5, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert is_due("trading_desk_twice_daily", weekend, desk_cfg) is False
        monday = datetime(2026, 12, 14, 5, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert is_due("trading_desk_weekly", monday, desk_cfg) is True
        assert is_due("trading_desk_weekly", monday, _cfg()) is False
        assert is_due("trading_desk_on_demand", monday, desk_cfg) is False


@pytest.mark.unit
class TestUniverseSectorMap:
    def test_every_tab_maps_onto_an_override_or_the_industrial_default(self):
        rows = load_universe(universe_path(_cfg()))
        counts: dict[str, int] = {}
        for row in rows:
            sector = row.screen_sector() or "industrial"
            counts[sector] = counts.get(sector, 0) + 1
            assert sector in {
                "industrial",
                "financials",
                "utilities",
                "reits",
                "midstream",
                "commodities",
            }
        assert counts == {
            "industrial": 400,
            "financials": 65,
            "utilities": 8,
            "reits": 11,
            "midstream": 5,
            "commodities": 29,
        }
        assert screen_sector_for("Energy", "Integrated majors") is None
        assert screen_sector_for("Energy", "Midstream") == "midstream"
        assert screen_sector_for("Technology", "Semi equipment") is None
        assert screen_sector_for("Catalysts", "FDA catalyst") is None
        royalties = [row.ticker for row in rows if row.is_royalty_name()]
        assert royalties == ["FNV", "WPM", "RGLD", "TPL"]

    def test_screen_applies_the_universe_sector_without_a_manual_tag(self):
        def provider(ticker: str) -> dict:
            if ticker == "JPM":
                return {"rotce": 0.18, "cet1": 0.12, "price_to_tangible_book": 1.4}
            if ticker == "NEE":
                return {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.05,
                    "ffo_to_debt": 0.15,
                    "net_debt_to_ebitda": 8.0,
                }
            if ticker == "PLD":
                return {
                    "ffo_proxy_yield": 0.05,
                    "ffo_per_share_growth_3y": 0.02,
                    "net_debt_to_ebitda": 6.4,
                }
            if ticker == "WMB":
                return {**_good(leverage=4.0), "self_funding_2y": 1.0}
            return _good()

        result = run_numeric_screen(
            ["ASML", "JPM", "NEE", "PLD", "WMB", "FNV", "NEM"],
            provider,
            config=_cfg(),
            as_of="2026-06-01",
        )
        by_ticker = {
            row.ticker: row
            for row in result.passed + result.rejected + result.data_gap
        }
        assert by_ticker["ASML"].sector is None and by_ticker["ASML"].passed
        assert by_ticker["JPM"].sector == "financials" and by_ticker["JPM"].passed
        assert by_ticker["NEE"].sector == "utilities" and by_ticker["NEE"].passed
        assert by_ticker["PLD"].sector == "reits" and by_ticker["PLD"].passed
        assert by_ticker["WMB"].sector == "midstream" and by_ticker["WMB"].passed
        assert by_ticker["FNV"].sector == "commodities" and by_ticker["FNV"].passed
        assert by_ticker["FNV"].extra["royalty"] is True
        assert by_ticker["NEM"].outcome == "fail"
        assert by_ticker["NEM"].reasons[0].startswith("price-taker rule")


@pytest.mark.unit
class TestEodhdSymbols:
    def test_universe_tickers_normalize_to_eodhd_symbols(self):
        expected = {
            "BRK.B": "BRK-B.US",
            "SHA0.DE": "SHA0.DE",
            "2050.HK": "2050.HK",
            "601689.SS": "601689.SS",
            "6324.T": "6324.T",
            "600699.SS": "600699.SS",
            "CSU.TO": "CSU.TO",
            "AC.MX": "AC.MX",
            "ASML": "ASML.US",
        }
        for raw, symbol in expected.items():
            assert normalize_eodhd_symbol(raw) == symbol
        for row in load_universe(universe_path(_cfg())):
            symbol = normalize_eodhd_symbol(row.ticker)
            assert symbol.count(".") == 1
            assert not symbol.endswith(".B.US")

    def test_fetch_requests_the_normalized_symbol(self, monkeypatch, tmp_path):
        from tradingagents.dataflows.eodhd import fetch_prior_close

        monkeypatch.setenv("EODHD_API_KEY", "test-token")

        class _Response:
            def raise_for_status(self):
                return None

            def json(self):
                return [{"date": "2026-12-17", "close": 10.5}]

        class _Session:
            def __init__(self):
                self.urls: list[str] = []

            def get(self, url, params=None, timeout=None):
                self.urls.append(url)
                return _Response()

        session = _Session()
        assert fetch_prior_close("BRK.B", session=session, cache_dir=tmp_path) == 10.5
        assert fetch_prior_close("ASML", session=session, cache_dir=tmp_path) == 10.5
        assert fetch_prior_close("6324.T", session=session, cache_dir=tmp_path) == 10.5
        assert session.urls == [
            "https://eodhd.com/api/eod/BRK-B.US",
            "https://eodhd.com/api/eod/ASML.US",
            "https://eodhd.com/api/eod/6324.T",
        ]
        assert all("/fundamentals/" not in url for url in session.urls)


@pytest.mark.unit
class TestResearchDryRunCli:
    def test_dry_run_screens_named_tickers_without_an_llm(self, monkeypatch):
        from typer.testing import CliRunner

        import cli.main as cli_main

        calls = {"n": 0}

        def fake_fetch(ticker, *args, **kwargs):
            calls["n"] += 1
            if ticker == "JPM":
                return {"rotce": 0.2, "cet1": 0.12, "price_to_tangible_book": 1.1}
            if ticker == "NEM":
                return _good()
            return _good(fcf=0.09 if ticker == "ASML" else 0.04)

        monkeypatch.setattr("tradingagents.research.metrics.load_verified_metrics", fake_fetch)
        result = CliRunner().invoke(
            cli_main.app,
            ["research", "--dry-run", "--tickers", "ASML,JPM,NEM"],
        )
        assert result.exit_code == 0, result.output
        assert "use_llm=false" in result.output
        assert "ASML" in result.output and "industrial" in result.output
        assert "financials" in result.output
        assert "commodities" in result.output
        assert "price-taker rule" in result.output
        assert "sector rank:" in result.output
        assert "industrial: 1 ASML 0.0900" in result.output
        assert "elapsed_s" in result.output
        assert "per_ticker_avg_s" in result.output
        assert "extrapolated_421_s" in result.output
        assert "companyfacts_s" in result.output
        assert calls["n"] == 3


@pytest.mark.unit
class TestTerminalModePin:
    def test_desk_alias_and_env_pin(self, monkeypatch):
        monkeypatch.delenv("TERMINAL_MODE", raising=False)
        monkeypatch.delenv("OASIS_TERMINAL_MODE", raising=False)
        assert env_terminal_mode() is None
        assert terminal_mode(None) == "research"
        assert terminal_mode({}) == "research"
        assert trading_agents_opted_in({}) is False

        monkeypatch.setenv("TERMINAL_MODE", "desk")
        assert terminal_mode(None) == "trading_desk"
        assert terminal_mode({}) == "trading_desk"
        assert trading_agents_opted_in({}) is True
        assert terminal_mode({"terminal_mode": "research"}) == "research"
        with pytest.raises(TradingDeskOptInError):
            assert_desk_agents_allowed({"terminal_mode": "research", "agents": {"trader": True}})
        assert_desk_agents_allowed({"agents": {"trader": True}})

        monkeypatch.delenv("TERMINAL_MODE")
        monkeypatch.setenv("OASIS_TERMINAL_MODE", "trading_desk")
        assert terminal_mode({}) == "trading_desk"
        assert terminal_mode({"terminal_mode": "desk"}) == "trading_desk"

    def test_apply_process_pin_replaces_the_research_default(self, monkeypatch):
        previous = get_config()
        monkeypatch.setenv("TERMINAL_MODE", "desk")
        try:
            set_config({"terminal_mode": "research"})
            assert apply_process_terminal_mode() == "trading_desk"
            assert get_config()["terminal_mode"] == "trading_desk"
        finally:
            set_config({"terminal_mode": previous.get("terminal_mode", "research")})


def _annual(tag: str, val: float, *, unit: str = "USD", start: str | None = "2024-01-01", end: str = "2024-12-31"):
    item = {"end": end, "val": val, "form": "10-K", "fp": "FY", "fy": 2024}
    if start:
        item["start"] = start
    return {"units": {unit: [item]}}


def _companyfacts() -> dict:
    return {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": _annual("ocf", 100.0),
                "PaymentsToAcquirePropertyPlantAndEquipment": _annual("capex", 30.0),
                "ShareBasedCompensation": _annual("sbc", 10.0),
                "NetIncomeLoss": _annual("ni", 50.0),
                "OperatingIncomeLoss": _annual("oi", 80.0),
                "DepreciationDepletionAndAmortization": _annual("da", 20.0),
                "IncomeTaxExpenseBenefit": _annual("tax", 10.0),
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": _annual("pretax", 50.0),
                "StockholdersEquity": _annual("eq", 200.0, start=None),
                "LongTermDebtNoncurrent": _annual("ltd", 80.0, start=None),
                "LongTermDebtCurrent": _annual("std", 20.0, start=None),
                "CashAndCashEquivalentsAtCarryingValue": _annual("cash", 20.0, start=None),
                "WeightedAverageNumberOfDilutedSharesOutstanding": _annual("shares", 10.0, unit="shares"),
            }
        }
    }


@pytest.mark.unit
class TestSecCompanyFacts:
    def test_sbc_adjusted_fcf_is_ocf_minus_capex_minus_sbc(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
        from tradingagents.research.fact_check import fact_check_memo

        record = parse_companyfacts(_companyfacts(), prior_close=20.0)
        assert record["sbc_adjusted_fcf"] == pytest.approx(60.0)
        assert record["fcf_conversion"] == pytest.approx(60.0 / 50.0)
        assert record["ebitda"] == pytest.approx(100.0)
        assert record["net_debt_to_ebitda"] == pytest.approx(80.0 / 100.0)
        assert record["roic"] == pytest.approx((80.0 * 0.8) / (200.0 + 100.0 - 20.0))
        assert record["market_cap"] == pytest.approx(200.0)
        assert record["fcf_yield"] == pytest.approx(60.0 / 200.0)
        assert record["roe"] == pytest.approx(50.0 / 200.0)
        checked = fact_check_memo("ROIC is 22.9%. FCF yield is 30%.", record)
        assert checked.ok

    def test_foreign_listing_skips_without_eodhd_fundamentals_or_yfinance(self, monkeypatch):
        from tradingagents.dataflows.sec_companyfacts import NO_FUNDAMENTALS_REASON
        from tradingagents.research.metrics import (
            clear_verified_metrics_cache,
            load_verified_metrics,
        )

        def _boom(*args, **kwargs):
            raise AssertionError("network should not be called")

        monkeypatch.setattr("tradingagents.dataflows.sec_edgar._get", _boom)
        monkeypatch.setattr("tradingagents.dataflows.eodhd.fetch_prior_close", _boom)
        clear_verified_metrics_cache()
        record = load_verified_metrics("CSU.TO", use_cache=False)
        assert record["unavailable"] == NO_FUNDAMENTALS_REASON

        def provider(ticker: str) -> dict:
            return load_verified_metrics(ticker, use_cache=False)

        screened = run_numeric_screen(["CSU.TO"], provider, config=_cfg(), as_of="2026-06-01")
        assert screened.excluded[0].reasons == ["no fundamentals source"]
        assert screened.rejected == []
        assert screened.data_gap == []
        assert screened.excluded[0].outcome == "excluded"

    def test_research_memo_tools_read_the_same_record(self, monkeypatch):
        from tradingagents.agents.utils.fundamental_data_tools import get_fundamentals
        from tradingagents.research.metrics import (
            clear_verified_metrics_cache,
            remember_verified_metrics,
        )

        clear_verified_metrics_cache()
        remember_verified_metrics("ASML", {
            "ticker": "ASML",
            "fcf_yield": 0.08,
            "sbc_adjusted_fcf": 60.0,
            "roic": 0.18,
            "source": "sec_edgar_companyfacts",
        })
        calls = {"n": 0}

        def route(*args, **kwargs):
            calls["n"] += 1
            return "yfinance"

        monkeypatch.setattr(
            "tradingagents.agents.utils.fundamental_data_tools.route_to_vendor",
            route,
        )
        text = get_fundamentals.invoke({"ticker": "ASML", "curr_date": "2026-12-18"})
        assert "fcf_yield: 0.08" in text
        assert "sbc_adjusted_fcf: 60.0" in text
        assert calls["n"] == 0
        clear_verified_metrics_cache()


def _year(year: int, val: float, *, instant: bool = False) -> dict:
    item = {"end": f"{year}-12-31", "val": val, "form": "10-K", "fp": "FY", "fy": year}
    if not instant:
        item["start"] = f"{year}-01-01"
    return item


@pytest.mark.unit
class TestScreenOutcomesAndProxies:
    def test_missing_inputs_are_data_gaps_and_skip_the_rejected_log(self, tmp_path):
        def provider(ticker: str) -> dict:
            if ticker == "GAP":
                return {"roic": 0.20}
            if ticker == "NOPRICE":
                return {"roe": 0.15, "rotce": 0.18}
            return _good(sbc_fcf=-1)

        result = run_numeric_screen(
            ["GAP", "NOPRICE", "FAIL"],
            provider,
            sectors={"NOPRICE": "financials"},
            config=_cfg(),
            as_of="2026-01-01",
        )
        assert [row.ticker for row in result.data_gap] == ["GAP"]
        assert [row.ticker for row in result.review_queue] == ["GAP"]
        assert [row.ticker for row in result.passed] == ["NOPRICE"]
        assert result.passed[0].extra["cet1_memo_required"] is True
        assert [row.ticker for row in result.rejected] == ["FAIL"]
        assert all(row.outcome == "data_gap" for row in result.data_gap)
        assert result.rejected[0].outcome == "fail"
        book = ThesisBook(tmp_path / "rejected.jsonl")
        book.log_screen_rejections(result.rejected, as_of=result.as_of)
        stored = ThesisBook(tmp_path / "rejected.jsonl")
        assert [row["ticker"] for row in stored.rejections] == ["FAIL"]

        batch = run_research_batch(
            ["GAP", "FAIL"],
            provider,
            config=_cfg(),
            as_of="2026-01-01",
            memos={},
            book=ThesisBook(tmp_path / "batch.jsonl"),
        )
        assert batch["screen"]["data_gap"][0]["ticker"] == "GAP"
        assert batch["screen"]["review_queue"] == ["GAP"]
        assert batch["screen"]["rejected"][0]["ticker"] == "FAIL"
        logged = ThesisBook(tmp_path / "batch.jsonl")
        assert [row["ticker"] for row in logged.rejections] == ["FAIL"]

    def test_proxy_cagrs_ffo_and_distribution_cover(self):
        from tradingagents.dataflows.sec_companyfacts import PROXY_SOURCE, parse_companyfacts

        def series(values, *, unit="USD", instant=False):
            return {"units": {unit: [_year(year, val, instant=instant) for year, val in values]}}

        payload = {
            "facts": {
                "us-gaap": {
                    "NetCashProvidedByUsedInOperatingActivities": series([(2021, 80.0), (2024, 100.0)]),
                    "PaymentsToAcquirePropertyPlantAndEquipment": series([(2024, 20.0)]),
                    "ShareBasedCompensation": series([(2024, 10.0)]),
                    "NetIncomeLoss": series([(2021, 40.0), (2024, 50.0)]),
                    "OperatingIncomeLoss": series([(2024, 80.0)]),
                    "DepreciationDepletionAndAmortization": series([(2021, 4.0), (2024, 5.0)]),
                    "IncomeTaxExpenseBenefit": series([(2024, 10.0)]),
                    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": series([(2024, 50.0)]),
                    "StockholdersEquity": series([(2024, 200.0)], instant=True),
                    "LongTermDebtNoncurrent": series([(2024, 80.0)], instant=True),
                    "CashAndCashEquivalentsAtCarryingValue": series([(2024, 20.0)], instant=True),
                    "PropertyPlantAndEquipmentNet": series([(2021, 100.0), (2024, 133.1)], instant=True),
                    "EarningsPerShareDiluted": series([(2021, 1.0), (2024, 1.331)], unit="USD/shares"),
                    "PaymentsOfDividends": series([(2024, 40.0)]),
                    "GainLossOnSaleOfProperties": series([(2021, 1.0), (2024, 1.0)]),
                    "WeightedAverageNumberOfDilutedSharesOutstanding": series(
                        [(2021, 10.0), (2024, 10.0)], unit="shares"
                    ),
                }
            }
        }
        record = parse_companyfacts(payload, prior_close=20.0)
        assert record["rate_base_growth"] == pytest.approx(0.10, rel=1e-3)
        assert record["eps_growth"] == pytest.approx(0.10, rel=1e-3)
        assert record["ffo_proxy"] == pytest.approx(54.0)
        assert record["ffo_proxy_yield"] == pytest.approx(54.0 / 200.0)
        assert record["ocf_to_dividends"] == pytest.approx(100.0 / 40.0)
        assert record["ebitda"] == pytest.approx(85.0)
        for key in (
            "rate_base_growth",
            "eps_growth",
            "ffo_proxy",
            "ffo_proxy_yield",
            "ffo_per_share_growth_3y",
            "ebitda",
            "ocf_to_dividends",
        ):
            assert record["sources"][key] == PROXY_SOURCE
        assert "AFFO reconciliation" in record["reit_affo_check"]

        unpriced = parse_companyfacts(payload, prior_close=None)
        screened = run_numeric_screen(
            ["PLD"],
            lambda ticker: unpriced,
            sectors={"PLD": "reits"},
            config=_cfg(),
            as_of="2026-01-01",
        )
        assert screened.data_gap[0].ticker == "PLD"
        assert screened.rejected == []
        assert any("ffo_proxy_yield" in reason for reason in screened.data_gap[0].reasons)

        covered = run_numeric_screen(
            ["WMB"],
            lambda ticker: {**_good(leverage=4.2), "self_funding_2y": -1.0},
            sectors={"WMB": "midstream"},
            config=_cfg(),
            as_of="2026-01-01",
        )
        assert covered.rejected[0].outcome == "fail"
        assert "self_funding_2y" in covered.rejected[0].reasons[0]


@pytest.mark.unit
class TestPeriodFxAndUniverse:
    def test_latest_da_tag_wins_and_stale_periods_are_data_gaps(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        def flow(year: int, value: float) -> dict:
            return {
                "units": {
                    "USD": [{
                        "end": f"{year}-12-31",
                        "start": f"{year}-01-01",
                        "val": value,
                        "form": "10-K",
                        "fp": "FY",
                        "fy": year,
                    }]
                }
            }

        parsed = parse_companyfacts({
            "facts": {
                "us-gaap": {
                    "DepreciationDepletionAndAmortization": flow(2015, 1.0),
                    "DepreciationAndAmortization": flow(2025, 99.0),
                    "OperatingIncomeLoss": flow(2025, 10.0),
                }
            }
        })
        assert parsed["period_ends"]["depreciation"] == "2025-12-31"
        assert parsed["ebitda"] == pytest.approx(109.0)

        stale = {
            **_good(),
            "period_ends": {
                "sbc_adjusted_fcf": "2015-12-31",
                "fcf_conversion": "2025-12-31",
                "roic": "2025-12-31",
                "net_debt_to_ebitda": "2025-12-31",
            },
        }
        screened = run_numeric_screen(
            ["OLD"],
            lambda ticker: stale,
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert screened.rejected == []
        assert screened.data_gap[0].outcome == "data_gap"
        assert screened.data_gap[0].reasons[0].startswith("stale sbc_adjusted_fcf period 2015-12-31")

    def test_fx_converts_ratios_and_a_missing_rate_clears_them(self):
        from tradingagents.research.metrics import apply_listing_fx

        record = {
            "currency": "EUR",
            "sbc_adjusted_fcf": 50.0,
            "tangible_book": 200.0,
            "ffo_proxy": 40.0,
            "market_cap": 1000.0,
            "fcf_yield": 0.05,
            "price_to_tangible_book": 5.0,
            "ffo_proxy_yield": 0.04,
        }
        apply_listing_fx(
            record,
            fx_rate=1.2,
            fx_pair="EURUSD.FOREX",
            fx_date="2026-12-17",
        )
        assert record["fx_rate"] == pytest.approx(1.2)
        assert record["fx_pair"] == "EURUSD.FOREX"
        assert record["fx_date"] == "2026-12-17"
        assert record["reporting_currency"] == "EUR"
        assert record["price_currency"] == "USD"
        assert record["fcf_yield"] == pytest.approx(60.0 / 1000.0)
        assert record["price_to_tangible_book"] == pytest.approx(1000.0 / 240.0)
        assert record["ffo_proxy_yield"] == pytest.approx(48.0 / 1000.0)

        blocked = {"currency": "TWD", "fcf_yield": 0.08, "sbc_adjusted_fcf": 10.0}
        apply_listing_fx(blocked)
        assert blocked["fx_status"] == "unavailable"
        assert blocked["fcf_yield"] is None

    def test_missing_universe_file_raises(self, tmp_path):
        missing = tmp_path / "universe.csv"
        with pytest.raises(FileNotFoundError, match="universe.csv"):
            load_universe(missing)


def _bank(rotce: float, ptbv: float, **extra) -> dict:
    return {
        "rotce": rotce,
        "cet1": 0.12,
        "price_to_tangible_book": ptbv,
        **extra,
    }


@pytest.mark.unit
class TestBankValuationAndCreditFlags:
    def test_gordon_tiers_keep_rich_banks_but_drop_them_from_new_buys(self):
        from tradingagents.research.numeric_screen import justified_ptbv, rank_passes_by_sector

        assert justified_ptbv(0.03) is None
        assert justified_ptbv(0.15) == pytest.approx((0.15 - 0.04) / (0.11 - 0.04))
        result = run_numeric_screen(
            ["CHEAP", "FAIR", "RICH"],
            lambda ticker: {
                "CHEAP": _bank(0.15, 1.50),
                "FAIR": _bank(0.15, 1.80),
                "RICH": _bank(0.15, 2.00),
            }[ticker],
            sectors=dict.fromkeys(("CHEAP", "FAIR", "RICH"), "financials"),
            config=_cfg(),
            as_of="2026-06-01",
        )
        by_ticker = {row.ticker: row for row in result.passed}
        assert set(by_ticker) == {"CHEAP", "FAIR", "RICH"}
        assert by_ticker["CHEAP"].extra["valuation_tier"] == "cheap"
        assert by_ticker["FAIR"].extra["valuation_tier"] == "fair"
        assert by_ticker["RICH"].extra["valuation_tier"] == "rich"
        assert by_ticker["RICH"].extra["excluded_from_new_buy_ranking"] is True
        assert by_ticker["CHEAP"].extra["excluded_from_new_buy_ranking"] is False
        ranked = rank_passes_by_sector(result.passed)
        financials = dict(ranked)["financials"]
        assert [row.ticker for row in financials] == ["CHEAP", "FAIR"]

    def test_nii_decline_and_fast_loan_growth(self):
        from tradingagents.dataflows.sec_companyfacts import PROXY_SOURCE, parse_companyfacts

        def flow(pairs):
            return {
                "units": {
                    "USD": [
                        {
                            "end": f"{year}-12-31",
                            "start": f"{year}-01-01",
                            "val": value,
                            "form": "10-K",
                            "fp": "FY",
                            "fy": year,
                        }
                        for year, value in pairs
                    ]
                }
            }

        def instant(pairs):
            return {
                "units": {
                    "USD": [
                        {
                            "end": f"{year}-12-31",
                            "val": value,
                            "form": "10-K",
                            "fp": "FY",
                            "fy": year,
                        }
                        for year, value in pairs
                    ]
                }
            }

        parsed = parse_companyfacts({
            "facts": {
                "us-gaap": {
                    "InterestIncomeExpenseNet": flow([(2021, 110.0), (2022, 100.0), (2023, 90.0), (2024, 80.0)]),
                    "Assets": instant([(2024, 1000.0)]),
                    "LoansAndLeasesReceivableNetReportedAmount": instant([(2015, 1.0)]),
                    "LoansAndLeasesReceivableNetOfDeferredIncome": instant([(2023, 100.0), (2024, 112.0)]),
                    "Deposits": instant([(2023, 200.0), (2024, 204.0)]),
                }
            }
        })
        assert parsed["nii_yoy"] == pytest.approx((80.0 - 90.0) / 90.0)
        assert parsed["nii_declining"] is True
        assert parsed["nii_to_assets"] == pytest.approx(0.08)
        assert parsed["sources"]["nii_to_assets"] == PROXY_SOURCE
        assert parsed["loan_growth_yoy"] == pytest.approx(0.12)
        assert parsed["deposit_growth_yoy"] == pytest.approx(0.02)

        spread = run_numeric_screen(
            ["ONLY"],
            lambda ticker: _bank(0.16, 1.2, loan_growth_yoy=0.12, deposit_growth_yoy=0.02),
            sectors={"ONLY": "financials"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert spread.passed[0].extra["fast_loan_growth"] is True
        assert spread.passed[0].outcome == "pass"

        peers = {
            "SLOW": 0.01,
            "MID": 0.02,
            "NEXT": 0.03,
            "HIGH": 0.04,
            "FAST": 0.20,
        }
        batch = run_numeric_screen(
            list(peers),
            lambda ticker: _bank(0.16, 1.2, loan_growth_yoy=peers[ticker], deposit_growth_yoy=peers[ticker]),
            sectors=dict.fromkeys(peers, "financials"),
            config=_cfg(),
            as_of="2026-06-01",
        )
        flags = {row.ticker: row.extra["fast_loan_growth"] for row in batch.passed}
        assert flags["FAST"] is True
        assert flags["SLOW"] is False


def _xbrl_series(points, *, unit="USD", instant=False, form="10-K"):
    rows = []
    for year, value in points:
        item = {
            "end": f"{year}-12-31",
            "val": value,
            "form": form,
            "fp": "FY",
            "fy": year,
        }
        if not instant:
            item["start"] = f"{year}-01-01"
        rows.append(item)
    return {"units": {unit: rows}}


def _healthy_facts(year=2025, **tags):
    """One current annual statement. Extra tags are merged into us-gaap."""
    gaap = {
        "NetCashProvidedByUsedInOperatingActivities": _xbrl_series([(year, 100.0)]),
        "PaymentsToAcquirePropertyPlantAndEquipment": _xbrl_series([(year, 20.0)]),
        "ShareBasedCompensation": _xbrl_series([(year, 10.0)]),
        "NetIncomeLoss": _xbrl_series([(year, 50.0)]),
        "OperatingIncomeLoss": _xbrl_series([(year, 80.0)]),
        "DepreciationDepletionAndAmortization": _xbrl_series([(year, 20.0)]),
        "IncomeTaxExpenseBenefit": _xbrl_series([(year, 10.0)]),
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": _xbrl_series([(year, 50.0)]),
        "StockholdersEquity": _xbrl_series([(year, 200.0)], instant=True),
        "CashAndCashEquivalentsAtCarryingValue": _xbrl_series([(year, 20.0)], instant=True),
        "Assets": _xbrl_series([(year, 400.0)], instant=True),
    }
    gaap.update(tags)
    return {"facts": {"us-gaap": gaap}}


@pytest.mark.unit
class TestDebtCet1AndProxyReview:
    def test_composite_debt_includes_short_term_and_finance_leases(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        full = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2025, 4000.0)], instant=True),
                LongTermDebtCurrent=_xbrl_series([(2025, 800.0)], instant=True),
                ShortTermBorrowings=_xbrl_series([(2025, 100.0)], instant=True),
                FinanceLeaseLiability=_xbrl_series([(2025, 100.0)], instant=True),
                InterestExpense=_xbrl_series([(2025, 300.0)]),
            ),
            as_of="2026-06-01",
        )
        assert full["total_debt"] == pytest.approx(5000.0)
        assert full["debt"] == pytest.approx(5000.0)
        assert full["implied_interest_rate"] == pytest.approx(300.0 / 5000.0)
        assert full["debt_tag_partial"] is False
        assert full["net_debt_to_ebitda"] == pytest.approx((5000.0 - 20.0) / 100.0)

        split_lease = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
                FinanceLeaseLiabilityNoncurrent=_xbrl_series([(2025, 30.0)], instant=True),
                FinanceLeaseLiabilityCurrent=_xbrl_series([(2025, 10.0)], instant=True),
                InterestExpenseDebt=_xbrl_series([(2025, 52.0)]),
            ),
            as_of="2026-06-01",
        )
        assert split_lease["total_debt"] == pytest.approx(1040.0)
        assert split_lease["debt_tag_partial"] is False

        not_stacked = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
                FinanceLeaseLiability=_xbrl_series([(2025, 40.0)], instant=True),
                FinanceLeaseLiabilityNoncurrent=_xbrl_series([(2025, 30.0)], instant=True),
                FinanceLeaseLiabilityCurrent=_xbrl_series([(2025, 10.0)], instant=True),
                InterestExpense=_xbrl_series([(2025, 52.0)]),
            ),
            as_of="2026-06-01",
        )
        assert not_stacked["total_debt"] == pytest.approx(1040.0)

    def test_interest_rate_outside_2_to_12_percent_is_debt_tag_partial(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        def parsed(interest: float):
            return parse_companyfacts(
                _healthy_facts(
                    LongTermDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
                    InterestExpense=_xbrl_series([(2025, interest)]),
                ),
                as_of="2026-06-01",
            )

        assert parsed(20.0)["debt_tag_partial"] is False
        assert parsed(120.0)["debt_tag_partial"] is False
        assert parsed(19.0)["debt_tag_partial"] is False
        assert parsed(19.0)["low_implied_rate"] is True
        assert parsed(121.0)["debt_tag_partial"] is True
        assert parsed(121.0)["low_implied_rate"] is False
        assert parsed(19.0)["implied_interest_rate"] == pytest.approx(0.019)

        stale_long_term = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2019, 10000.0)], instant=True),
                ShortTermBorrowings=_xbrl_series([(2025, 100.0)], instant=True),
                InterestExpense=_xbrl_series([(2025, 400.0)]),
            ),
            as_of="2026-06-01",
        )
        assert stale_long_term["total_debt"] == pytest.approx(100.0)
        assert stale_long_term["debt_tag_partial"] is True
        screened = run_numeric_screen(
            ["PART"],
            lambda ticker: stale_long_term,
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.rejected == []
        assert screened.data_gap[0].outcome == "data_gap"
        assert screened.data_gap[0].reasons == ["debt_tag_partial"]

    def test_ifrs_borrowings_are_not_added_on_top_of_the_split(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        def row(points, *, instant=False):
            return _xbrl_series(points, instant=instant, form="40-F")

        parsed = parse_companyfacts(
            {
                "facts": {
                    "ifrs-full": {
                        "LongtermBorrowings": row([(2025, 100.0)], instant=True),
                        "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": row(
                            [(2025, 25.0)], instant=True
                        ),
                        "Borrowings": row([(2025, 800.0)], instant=True),
                        "ShorttermBorrowings": row([(2025, 10.0)], instant=True),
                        "FinanceCosts": row([(2025, 8.1)]),
                        "Assets": row([(2025, 400.0)], instant=True),
                    }
                }
            },
            as_of="2026-06-01",
        )
        assert parsed["total_debt"] == pytest.approx(135.0)
        assert parsed["implied_interest_rate"] == pytest.approx(8.1 / 135.0)
        assert parsed["debt_tag_partial"] is False

    def test_current_balance_sheet_with_stale_debt_is_zero(self, tmp_path):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        parsed = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2019, 10.0)], instant=True),
                InterestExpense=_xbrl_series([(2019, 1.0)]),
            ),
            as_of="2026-06-01",
        )
        assert parsed["explicit_zero_debt"] is True
        assert parsed["debt_assumed_zero"] is False
        assert parsed["total_debt"] == pytest.approx(0.0)
        assert parsed["debt_tag_partial"] is False
        assert parsed["implied_interest_rate"] is None
        assert parsed["period_ends"]["net_debt_to_ebitda"] == "2025-12-31"
        assert parsed["net_debt_to_ebitda"] == pytest.approx((0.0 - 20.0) / 100.0)

        screened = run_numeric_screen(
            ["FNV"],
            lambda ticker: {**parsed, "royalty": True},
            sectors={"FNV": "commodities"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.data_gap == []
        assert screened.passed[0].ticker == "FNV"
        assert screened.passed[0].extra["explicit_zero_debt"] is True
        assert screened.passed[0].extra["period_ends"]["net_debt_to_ebitda"] == "2025-12-31"
        book = ThesisBook(tmp_path / "rejected.jsonl")
        book.log_screen_rejections(screened.rejected, as_of=screened.as_of)
        assert ThesisBook(tmp_path / "rejected.jsonl").rejections == []

    def test_missing_cet1_is_memo_required_and_a_low_cet1_still_fails(self):
        from tradingagents.research.fact_check import fact_check_memo
        from tradingagents.research.memo import research_memo_addon

        missing = run_numeric_screen(
            ["JPM"],
            lambda ticker: {"rotce": 0.18, "price_to_tangible_book": 1.4},
            sectors={"JPM": "financials"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        row = missing.passed[0]
        assert row.outcome == "pass"
        assert row.extra["cet1_memo_required"] is True
        assert row.extra["memo_required_fields"] == ["cet1"]
        source = row.source_metrics()
        assert fact_check_memo("ROTCE is 18%.", source).ok is False
        cited = fact_check_memo("ROTCE is 18%. CET1 is 13%.", source)
        assert cited.ok is True
        assert cited.missing_required == []
        addon = research_memo_addon(
            {"source_fundamentals": source},
            {"terminal_mode": "research"},
        )
        assert "CET1 is memo-required" in addon

        low = run_numeric_screen(
            ["LOW"],
            lambda ticker: {"rotce": 0.18, "cet1": 0.09, "price_to_tangible_book": 1.2},
            sectors={"LOW": "financials"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert low.rejected[0].outcome == "fail"
        assert "cet1" in low.rejected[0].reasons[0]
        assert low.rejected[0].extra.get("cet1_memo_required") is not True

        reported = fact_check_memo("CET1 is 12%.", {"cet1": 0.12})
        assert reported.ok is True
        wrong = fact_check_memo("CET1 is 4%.", {"cet1": 0.12})
        assert wrong.ok is False

        stale = run_numeric_screen(
            ["OLD"],
            lambda ticker: {
                "rotce": 0.18,
                "cet1": 0.05,
                "price_to_tangible_book": 1.1,
                "period_ends": {"cet1": "2015-12-31"},
            },
            sectors={"OLD": "financials"},
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert stale.data_gap == []
        assert stale.passed[0].extra["cet1_memo_required"] is True

    def test_proxy_within_two_points_is_review_and_dry_run_counts_it(self, tmp_path):
        from cli.research_cmd import format_dry_run
        from tradingagents.dataflows.sec_companyfacts import PROXY_SOURCE, parse_companyfacts

        end_ffo = 10.0 * ((1.0 - 0.0082) ** 3)
        payload = {
            "facts": {
                "us-gaap": {
                    "NetIncomeLoss": _xbrl_series([(2022, 8.0), (2025, end_ffo - 2.0)]),
                    "DepreciationDepletionAndAmortization": _xbrl_series([(2022, 2.0), (2025, 2.0)]),
                    "OperatingIncomeLoss": _xbrl_series([(2025, 10.0)]),
                    "StockholdersEquity": _xbrl_series([(2025, 100.0)], instant=True),
                    "CashAndCashEquivalentsAtCarryingValue": _xbrl_series([(2025, 5.0)], instant=True),
                    "Assets": _xbrl_series([(2025, 200.0)], instant=True),
                    "LongTermDebtNoncurrent": _xbrl_series([(2025, 20.0)], instant=True),
                    "InterestExpense": _xbrl_series([(2025, 2.0)]),
                    "WeightedAverageNumberOfDilutedSharesOutstanding": _xbrl_series(
                        [(2022, 1.0), (2025, 1.0)], unit="shares"
                    ),
                }
            }
        }
        parsed = parse_companyfacts(payload, prior_close=100.0, as_of="2026-06-01")
        assert parsed["ffo_per_share_growth_3y"] == pytest.approx(-0.0082, abs=1e-6)
        assert parsed["sources"]["ffo_per_share_growth_3y"] == PROXY_SOURCE

        def provider(ticker: str) -> dict:
            if ticker == "PLD":
                return {**parsed, "ebitda": parsed.get("ebitda") or 100.0, "interest_expense": parsed.get("interest_expense") or 10.0}
            if ticker == "NEM":
                return _good()
            if ticker == "NEAR":
                return {
                    "rate_base_growth": 0.012,
                    "eps_growth": 0.05,
                    "ffo_to_debt": 0.20,
                    "net_debt_to_ebitda": 8.0,
                    "sources": {"rate_base_growth": PROXY_SOURCE, "eps_growth": PROXY_SOURCE},
                }
            if ticker == "FAR":
                return {
                    **_good(),
                    "ffo_proxy_yield": 0.05,
                    "ffo_per_share_growth_3y": -0.05,
                    "net_debt_to_ebitda": 4.0,
                    "sources": {"ffo_per_share_growth_3y": PROXY_SOURCE},
                }
            return _good()

        screened = run_numeric_screen(
            ["PLD", "ASML", "NEM", "NEAR", "FAR"],
            provider,
            sectors={
                "PLD": "reits",
                "NEM": "commodities",
                "NEAR": "utilities",
                "FAR": "reits",
            },
            config=_cfg(),
            as_of="2026-06-01",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["PLD"].outcome == "review"
        assert "proxy within 2pp" in by_ticker["PLD"].reasons[0]
        assert "-0.0082" in by_ticker["PLD"].reasons[0]
        assert by_ticker["NEAR"].outcome == "review"
        assert by_ticker["FAR"].outcome == "fail"
        assert "proxy within 2pp" not in by_ticker["FAR"].reasons[0]
        assert by_ticker["ASML"].outcome == "pass"
        assert by_ticker["NEM"].outcome == "fail"

        hard_cover = run_numeric_screen(
            ["WMB"],
            lambda ticker: {
                **_good(leverage=4.2),
                "self_funding_2y": -1.0,
            },
            sectors={"WMB": "midstream"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert hard_cover.rejected[0].outcome == "fail"

        text = format_dry_run(screened, source="unit")
        assert "passed 1  failed 2  data_gap 0  review 2" in text
        assert "sector counts:" in text
        assert "reits: pass 0  fail 1  data_gap 0  review 1" in text
        assert "utilities: pass 0  fail 0  data_gap 0  review 1" in text
        assert "industrial: pass 1  fail 0  data_gap 0  review 0" in text
        assert "commodities: pass 0  fail 1  data_gap 0  review 0" in text
        assert "sector rank:" in text
        assert "industrial: 1 ASML" in text

        batch = run_research_batch(
            ["PLD"],
            provider,
            sectors={"PLD": "reits"},
            config=_cfg(),
            as_of="2026-06-01",
            book=ThesisBook(tmp_path / "review.jsonl"),
        )
        assert batch["screen"]["review"][0]["ticker"] == "PLD"
        assert batch["screen"]["rejected"] == []
        assert ThesisBook(tmp_path / "review.jsonl").rejections == []


@pytest.mark.unit
class TestDebtTagsLeasesAndUtilityFFO:
    def test_wmb_combined_debt_and_nonoperating_interest_fails_roic(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        debt = 28.661
        interest = 1.442
        ebitda = debt / 4.37
        depreciation = 1.0
        operating_income = ebitda - depreciation
        tax_rate = 0.2
        nopat = operating_income * (1.0 - tax_rate)
        equity = (nopat / 0.0774) - debt
        parsed = parse_companyfacts(
            _healthy_facts(
                DebtLongtermAndShorttermCombinedAmount=_xbrl_series([(2025, debt)], instant=True),
                ShortTermBorrowings=_xbrl_series([(2025, 0.4)], instant=True),
                InterestExpense=_xbrl_series([(2019, 9.0)]),
                InterestExpenseNonoperating=_xbrl_series([(2025, interest)]),
                OperatingIncomeLoss=_xbrl_series([(2025, operating_income)]),
                DepreciationDepletionAndAmortization=_xbrl_series([(2025, depreciation)]),
                StockholdersEquity=_xbrl_series([(2025, equity)], instant=True),
                CashAndCashEquivalentsAtCarryingValue=_xbrl_series([(2025, 0.0)], instant=True),
                PaymentsOfDividends=_xbrl_series([(2025, 40.0)]),
            ),
            as_of="2026-06-01",
        )
        assert parsed["interest_expense"] == pytest.approx(interest)
        assert parsed["total_debt"] == pytest.approx(debt)
        assert parsed["financial_debt"] == pytest.approx(debt)
        assert parsed["implied_interest_rate"] == pytest.approx(interest / debt)
        assert parsed["implied_interest_rate"] == pytest.approx(0.0503, abs=0.001)
        assert parsed["net_debt_to_ebitda"] == pytest.approx(4.37, abs=0.01)
        assert parsed["roic"] == pytest.approx(0.0774, abs=0.001)
        assert parsed["debt_assumed_zero"] is False
        assert parsed["debt_tag_partial"] is False

        screened = run_numeric_screen(
            ["WMB"],
            lambda ticker: {**parsed, "self_funding_2y": 10.0},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.rejected == []
        assert screened.data_gap == []
        row = screened.all_rows()[0]
        assert row.extra["debt_assumed_zero"] is False
        assert row.extra["midstream_ccorp"] is True
        assert not any("0.1000" in reason for reason in row.reasons)

        without_tag = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2019, debt)], instant=True),
                InterestExpenseNonoperating=_xbrl_series([(2025, interest)]),
                Assets=_xbrl_series([(2025, 100.0)], instant=True),
            ),
            as_of="2026-06-01",
        )
        assert without_tag["debt_assumed_zero"] is False
        assert without_tag["debt_unresolved"] is False
        assert without_tag["debt_line_discontinued"] is True
        unresolved = run_numeric_screen(
            ["WMB"],
            lambda ticker: {**without_tag, "self_funding_2y": 10.0},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert unresolved.passed == []
        assert unresolved.data_gap == []
        assert unresolved.review[0].extra["debt_line_discontinued"] is True

    def test_alternate_debt_tags_are_not_stacked(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        combined = parse_companyfacts(
            _healthy_facts(
                DebtLongtermAndShorttermCombinedAmount=_xbrl_series([(2025, 1000.0)], instant=True),
                ShortTermBorrowings=_xbrl_series([(2025, 50.0)], instant=True),
                InterestExpenseDebt=_xbrl_series([(2025, 60.0)]),
            ),
            as_of="2026-06-01",
        )
        assert combined["total_debt"] == pytest.approx(1000.0)

        split_wins = parse_companyfacts(
            _healthy_facts(
                LongTermDebtNoncurrent=_xbrl_series([(2025, 800.0)], instant=True),
                LongTermDebtCurrent=_xbrl_series([(2025, 100.0)], instant=True),
                DebtLongtermAndShorttermCombinedAmount=_xbrl_series([(2025, 9000.0)], instant=True),
            ),
            as_of="2026-06-01",
        )
        assert split_wins["total_debt"] == pytest.approx(900.0)

        capital_lease = parse_companyfacts(
            _healthy_facts(
                LongTermDebtAndCapitalLeaseObligations=_xbrl_series([(2025, 1000.0)], instant=True),
                LongTermDebtAndCapitalLeaseObligationsCurrent=_xbrl_series([(2025, 100.0)], instant=True),
                ShortTermBorrowings=_xbrl_series([(2025, 50.0)], instant=True),
                FinanceLeaseLiability=_xbrl_series([(2025, 200.0)], instant=True),
            ),
            as_of="2026-06-01",
        )
        assert capital_lease["total_debt"] == pytest.approx(1150.0)

    def test_zero_debt_requires_no_interest_and_immaterial_history(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        def parsed(debt: float, interest_year: int):
            return parse_companyfacts(
                _healthy_facts(
                    LongTermDebtNoncurrent=_xbrl_series([(2019, debt)], instant=True),
                    InterestExpense=_xbrl_series([(interest_year, 5.0)]),
                    Assets=_xbrl_series([(2025, 1000.0)], instant=True),
                ),
                as_of="2026-06-01",
            )

        small = parsed(49.0, 2019)
        assert small["explicit_zero_debt"] is True
        assert small["debt_assumed_zero"] is False
        assert small["total_debt"] == pytest.approx(0.0)
        borderline = parsed(50.0, 2019)
        assert borderline["debt_assumed_zero"] is False
        assert borderline["debt_line_discontinued"] is True
        assert borderline["debt_unresolved"] is False
        current_interest = parsed(10.0, 2025)
        assert current_interest["debt_assumed_zero"] is False
        assert current_interest["debt_line_discontinued"] is True
        assert current_interest["debt_unresolved"] is False
        screened = run_numeric_screen(
            ["FNV"],
            lambda ticker: {**current_interest, "royalty": True},
            sectors={"FNV": "commodities"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.passed == []
        assert screened.data_gap == []
        assert screened.review[0].extra["debt_line_discontinued"] is True

    def test_operating_leases_join_debt_for_casinos_retail_and_restaurants(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
        from tradingagents.research.universe import include_operating_leases_for

        assert include_operating_leases_for("WMT", "Staples", "Retail scale") is True
        assert include_operating_leases_for("DG", "Staples", "Discount retail") is True
        assert include_operating_leases_for("HD", "Discretionary", "Home improvement") is True
        assert include_operating_leases_for("MCD", "Discretionary", "Restaurants") is True
        assert include_operating_leases_for("HLT", "Discretionary", "Travel") is True
        assert include_operating_leases_for("MGM", "Discretionary", "Sports betting") is True
        assert include_operating_leases_for("DKNG", "Discretionary", "Sports betting") is False
        assert include_operating_leases_for("HOOD", "Financials", "Crypto / retail trading") is False
        assert include_operating_leases_for("ASML", "Technology", "Semi equipment") is False

        facts = _healthy_facts(
            LongTermDebtNoncurrent=_xbrl_series([(2025, 1000.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 50.0)]),
            OperatingLeaseLiabilityNoncurrent=_xbrl_series([(2025, 3000.0)], instant=True),
            OperatingLeaseLiabilityCurrent=_xbrl_series([(2025, 1000.0)], instant=True),
            OperatingLeaseLiability=_xbrl_series([(2025, 4000.0)], instant=True),
        )
        parsed = parse_companyfacts(facts, as_of="2026-06-01")
        assert parsed["total_debt"] == pytest.approx(1000.0)
        assert parsed["operating_leases_included_in_debt"] is False

        screened = run_numeric_screen(
            ["MGM", "ASML"],
            lambda ticker: parsed,
            config=_cfg(),
            as_of="2026-06-01",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["MGM"].extra["operating_leases_included_in_debt"] is True
        assert by_ticker["MGM"].extra["total_debt"] == pytest.approx(5000.0)
        assert by_ticker["MGM"].extra["financial_debt"] == pytest.approx(1000.0)
        assert by_ticker["MGM"].extra["implied_interest_rate"] == pytest.approx(0.05)
        assert by_ticker["MGM"].extra["debt_tag_partial"] is False
        assert "debt_tag_partial" not in by_ticker["MGM"].reasons
        assert by_ticker["ASML"].extra["operating_leases_included_in_debt"] is False
        assert by_ticker["ASML"].extra["total_debt"] == pytest.approx(1000.0)

    def test_utility_ffo_to_debt_replaces_the_leverage_cap(self):
        from tradingagents.dataflows.sec_companyfacts import PROXY_SOURCE

        def utility(ffo_to_debt: float):
            return {
                "rate_base_growth": 0.05,
                "eps_growth": 0.04,
                "ffo_to_debt": ffo_to_debt,
                "net_debt_to_ebitda": 9.0,
                "sources": {"ffo_to_debt": PROXY_SOURCE},
            }

        screened = run_numeric_screen(
            ["PASS", "NEAR", "FAIL"],
            lambda ticker: {"PASS": utility(0.15), "NEAR": utility(0.105), "FAIL": utility(0.09)}[ticker],
            sectors=dict.fromkeys(("PASS", "NEAR", "FAIL"), "utilities"),
            config=_cfg(),
            as_of="2026-06-01",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["PASS"].outcome == "pass"
        assert by_ticker["NEAR"].outcome == "review"
        assert "proxy within 2pp" in by_ticker["NEAR"].reasons[0]
        assert "ffo_to_debt" in by_ticker["NEAR"].reasons[0]
        assert by_ticker["FAIL"].outcome == "fail"
        assert "proxy within 2pp" not in by_ticker["FAIL"].reasons[0]
        assert "net_debt_to_ebitda" not in " ".join(by_ticker["FAIL"].reasons)


@pytest.mark.unit
class TestDebtTagCoverageAndPreRevenue:
    def test_ifrs_bank_assets_and_interest_are_not_assumed_zero(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        def row(points, *, instant=False):
            return _xbrl_series(points, unit="CAD", instant=instant, form="40-F")

        parsed = parse_companyfacts(
            {
                "facts": {
                    "ifrs-full": {
                        "Assets": row([(2025, 1000.0)], instant=True),
                        "Equity": row([(2025, 100.0)], instant=True),
                        "ProfitLoss": row([(2025, 20.0)]),
                        "InterestExpense": row([(2025, 40.0)]),
                        "Goodwill": row([(2025, 5.0)], instant=True),
                    }
                }
            },
            as_of="2026-06-01",
        )
        assert parsed["currency"] == "CAD"
        assert parsed["equity"] == pytest.approx(100.0)
        assert parsed["interest_expense"] == pytest.approx(40.0)
        assert parsed["debt_assumed_zero"] is False
        assert parsed["debt_unresolved"] is True
        assert parsed["rotce"] == pytest.approx(20.0 / 95.0)
        screened = run_numeric_screen(
            ["TD"],
            lambda ticker: parsed,
            sectors={"TD": "financials"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.manual_coverage[0].outcome == "manual_coverage"
        assert screened.manual_coverage[0].extra["needs_second_source"] is True
        assert screened.manual_coverage[0].extra["debt_assumed_zero"] is False
        assert screened.passed == []
        assert screened.data_gap == []

    def test_convertible_notes_and_builder_debt_enter_total_debt(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        convertible = parse_companyfacts(
            _healthy_facts(
                ConvertibleLongTermNotesPayable=_xbrl_series([(2025, 1491.0)], instant=True),
                InterestExpense=_xbrl_series([(2025, 70.0)]),
            ),
            as_of="2026-06-01",
        )
        assert convertible["total_debt"] == pytest.approx(1491.0)
        assert convertible["debt_assumed_zero"] is False
        assert convertible["implied_interest_rate"] == pytest.approx(70.0 / 1491.0)

        hims = parse_companyfacts(
            _healthy_facts(
                ConvertibleDebtNoncurrent=_xbrl_series([(2025, 972.58)], instant=True),
            ),
            as_of="2026-06-01",
        )
        assert hims["total_debt"] == pytest.approx(972.58)
        assert hims["debt_assumed_zero"] is False

        builder = parse_companyfacts(
            _healthy_facts(
                LoansPayable=_xbrl_series([(2025, 896.388)], instant=True),
                SeniorNotes=_xbrl_series([(2025, 1741.525)], instant=True),
                NotesPayable=_xbrl_series([(2025, 1800.0)], instant=True),
            ),
            as_of="2026-06-01",
        )
        # Senior notes and notes payable are alternate totals. Loans are separate.
        assert builder["total_debt"] == pytest.approx(896.388 + 1800.0)
        assert builder["debt_assumed_zero"] is False

    def test_pre_revenue_basket_2_is_excluded_from_data_gap_and_passes(self):
        screened = run_numeric_screen(
            ["PVLA", "HIMS"],
            lambda ticker: {
                "PVLA": {
                    "sbc_adjusted_fcf": 5.0,
                    "fcf_conversion": 0.9,
                    "roic": 0.2,
                    "net_debt_to_ebitda": 0.2,
                    "debt_assumed_zero": True,
                    "revenue": None,
                    "period_ends": {"revenue": "2023-12-31"},
                },
                "HIMS": {
                    "sbc_adjusted_fcf": 5.0,
                    "fcf_conversion": 0.9,
                    "roic": 0.2,
                    "net_debt_to_ebitda": 0.2,
                    "revenue": 100.0,
                    "period_ends": {"revenue": "2025-12-31"},
                },
            }[ticker],
            baskets={"PVLA": "basket_2", "HIMS": "basket_2"},
            config=_cfg(),
            as_of="2026-06-01",
        )
        assert screened.excluded[0].ticker == "PVLA"
        assert screened.excluded[0].outcome == "excluded"
        assert screened.data_gap == []
        assert [row.ticker for row in screened.passed] == ["HIMS"]
        assert all(not row.extra.get("debt_assumed_zero") or row.outcome != "pass" for row in screened.excluded)


def _debt_base(**overrides) -> dict:
    row = {
        **_good(leverage=1.0),
        "total_debt": 100.0,
        "interest_expense": 1.0,
        "operating_income": 20.0,
        "effective_tax_rate": 0.0,
        "roic": 0.18,
    }
    row.update(overrides)
    return row


def _lp_metrics(**overrides) -> dict:
    row = {
        **_good(leverage=3.5, sbc_fcf=-20.0),
        "ocf_to_dividends": 1.8,
        "total_debt": 100.0,
        "cash": 10.0,
        "interest_expense": 2.0,
        "effective_tax_rate": 0.21,
        "operating_income": 40.0,
        "self_funding": 1.0,
        "unit_count_growth": 0.01,
        "distribution_yield": 0.07,
        "dcf_yield": 0.09,
        "ev_to_ebitda": 9.0,
        "pe": 15.0,
        "roic": 0.12,
        "share_buybacks": 30.0,
        "dividends_paid": 20.0,
        "prior_total_debt": 40.0,
    }
    row.update(overrides)
    return row


@pytest.mark.unit
class TestSectorDebtRules:
    def test_spread_bands_ranking_and_tax_fallback(self):
        from tradingagents.research.numeric_screen import rank_passes_by_sector, sector_rank_score
        from tradingagents.research.sector_debt import debt_quality

        current_only = debt_quality({
            "roic": 0.20,
            "interest_expense": 10.0,
            "total_debt": 100.0,
            "effective_tax_rate": 0.0,
        })
        assert current_only["after_tax_cost_of_debt"] == pytest.approx(0.10)
        assert current_only["debt_quality_spread"] == pytest.approx(0.10)
        assert current_only["debt_quality_label"] == "good"

        with_prior = debt_quality({
            "roic": 0.20,
            "interest_expense": 10.0,
            "total_debt": 100.0,
            "prior_total_debt": 300.0,
            "effective_tax_rate": 0.0,
        })
        assert with_prior["after_tax_cost_of_debt"] == pytest.approx(10.0 / 200.0)

        clamped = debt_quality({
            "roic": 0.20,
            "interest_expense": 10.0,
            "total_debt": 100.0,
            "effective_tax_rate": 80.0,
        })
        assert clamped["after_tax_cost_of_debt"] == pytest.approx(0.05)
        negative_tax = debt_quality({
            "roic": 0.20,
            "interest_expense": 10.0,
            "total_debt": 100.0,
            "effective_tax_rate": -0.2,
        })
        assert negative_tax["after_tax_cost_of_debt"] == pytest.approx(0.10)

        screened = run_numeric_screen(
            ["CAT", "PH", "FAST"],
            lambda ticker: {
                "CAT": _debt_base(roic=0.20, interest_expense=1.0, fcf_yield=0.02),
                "PH": _debt_base(roic=0.12, interest_expense=8.0, operating_income=80.0, fcf_yield=0.25),
                "FAST": _debt_base(
                    roic=0.11,
                    interest_expense=10.0,
                    operating_income=80.0,
                    fcf_yield=0.40,
                    share_buybacks=30.0,
                    dividends_paid=10.0,
                    sbc_adjusted_fcf=20.0,
                    prior_total_debt=50.0,
                    cash=5.0,
                    debt_current=80.0,
                    net_debt_to_ebitda=1.5,
                    prior_net_debt_to_ebitda=0.2,
                ),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["CAT"].extra["debt_quality_label"] == "good"
        assert by_ticker["CAT"].outcome == "pass"
        assert by_ticker["PH"].extra["debt_quality_label"] == "neutral"
        assert by_ticker["PH"].outcome == "pass"
        assert by_ticker["FAST"].extra["debt_quality_label"] == "bad"
        assert by_ticker["FAST"].extra["weak_debt_spread"] is True
        assert by_ticker["FAST"].extra["debt_spread_bad"] is True
        assert by_ticker["FAST"].extra["debt_quality_spread"] < 0.02
        assert by_ticker["FAST"].outcome == "pass"
        ranked = dict(rank_passes_by_sector(screened.passed))
        assert [row.ticker for row in ranked["industrial"]] == ["CAT", "PH", "FAST"]
        assert sector_rank_score(by_ticker["CAT"]) == pytest.approx(by_ticker["CAT"].extra["debt_quality_spread"])
        assert sector_rank_score(by_ticker["PH"]) != pytest.approx(0.25)

    def test_debt_quality_flags(self):
        from tradingagents.research.sector_debt import debt_quality

        funded = debt_quality({
            "total_debt": 120.0,
            "total_debt_3y_ago": 50.0,
            "sbc_adjusted_fcf_3y": 30.0,
            "shareholder_payouts_3y": 90.0,
            "prior_total_debt": 80.0,
            "sbc_adjusted_fcf": 20.0,
            "share_buybacks": 30.0,
            "dividends_paid": 10.0,
            "cash": 5.0,
            "debt_current": 80.0,
            "net_debt_to_ebitda": 2.0,
            "prior_net_debt_to_ebitda": 0.5,
        })
        assert funded["debt_funded_payouts"] is True
        assert funded["maturity_wall"] is True
        assert funded["maturity_wall_proxy"] == "current_debt"
        assert funded["leverage_creep"] is True

        quiet = debt_quality({
            "total_debt": 80.0,
            "total_debt_3y_ago": 100.0,
            "sbc_adjusted_fcf_3y": 100.0,
            "shareholder_payouts_3y": 10.0,
            "prior_total_debt": 120.0,
            "sbc_adjusted_fcf": 50.0,
            "share_buybacks": 5.0,
            "dividends_paid": 5.0,
            "cash": 100.0,
            "debt_current": 10.0,
            "debt_due_year2": 5.0,
            "net_debt_to_ebitda": 2.0,
            "prior_net_debt_to_ebitda": 1.5,
            "major_ma": True,
        })
        assert quiet["debt_funded_payouts"] is False
        assert quiet["maturity_wall"] is False
        assert quiet["maturity_wall_proxy"] == "current_plus_year2"
        assert quiet["leverage_creep"] is False

        screened = run_numeric_screen(
            ["FAST"],
            lambda ticker: _debt_base(
                share_buybacks=30.0,
                dividends_paid=10.0,
                sbc_adjusted_fcf=20.0,
                sbc_adjusted_fcf_3y=30.0,
                shareholder_payouts_3y=90.0,
                total_debt_3y_ago=50.0,
                prior_total_debt=50.0,
                cash=5.0,
                debt_current=80.0,
                net_debt_to_ebitda=1.5,
                prior_net_debt_to_ebitda=0.2,
            ),
            config=_cfg(),
            as_of="2026-12-18",
        )
        row = screened.passed[0]
        assert row.extra["debt_funded_payouts"] is True
        assert row.extra["maturity_wall"] is True
        assert row.extra["maturity_wall_proxy"] == "current_debt"
        assert row.extra["leverage_creep"] is True

    def test_tech_net_cash_zero_debt_and_debt_rising(self):
        from tradingagents.research.numeric_screen import sector_rank_score

        screened = run_numeric_screen(
            ["MSFT", "ANET", "META"],
            lambda ticker: {
                "MSFT": {**_good(fcf=0.08), "net_debt": -20.0, "total_debt": 0.0},
                "ANET": {**_good(), "debt_assumed_zero": True},
                "META": {
                    **_good(),
                    "net_debt": 12.0,
                    "prior_net_debt": -3.0,
                    "total_debt": 30.0,
                    "prior_total_debt": 10.0,
                },
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["MSFT"].outcome == "pass"
        assert by_ticker["MSFT"].extra["net_cash"] is True
        assert by_ticker["MSFT"].extra["net_cash_rank_bonus"] == pytest.approx(0.005)
        assert sector_rank_score(by_ticker["MSFT"]) == pytest.approx(0.085)
        assert "missing total_debt" not in by_ticker["MSFT"].reasons
        assert by_ticker["ANET"].outcome == "pass"
        assert "missing total_debt" not in by_ticker["ANET"].reasons
        assert by_ticker["ANET"].extra.get("debt_unresolved") is not True
        assert by_ticker["META"].extra["debt_rising"] is True
        assert by_ticker["META"].outcome == "pass"

    def test_financials_skip_and_payments_stay_corporate(self):
        screened = run_numeric_screen(
            ["GS", "V", "MA", "PYPL"],
            lambda ticker: {
                "GS": {
                    "rotce": 0.18,
                    "cet1": 0.12,
                    "price_to_tangible_book": 1.4,
                    "net_debt_to_ebitda": 20.0,
                },
                "V": _good(leverage=4.0),
                "MA": _good(leverage=4.0),
                "PYPL": _good(leverage=4.0),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["GS"].sector == "financials"
        assert by_ticker["GS"].outcome == "pass"
        assert not any("net_debt" in reason for reason in by_ticker["GS"].reasons)
        for ticker in ("V", "MA", "PYPL"):
            assert by_ticker[ticker].sector is None
            assert by_ticker[ticker].outcome == "fail"
            assert any("net_debt_to_ebitda" in reason for reason in by_ticker[ticker].reasons)

    def test_dated_allowlists_and_captive_finance(self):
        screened = run_numeric_screen(
            ["ISRG", "MNST", "ODFL", "CAT", "DE"],
            lambda ticker: {
                "ISRG": {**_good(), "debt_assumed_zero": True},
                "MNST": {**_good(), "debt_assumed_zero": True},
                "ODFL": {**_good(), "debt_assumed_zero": True},
                "CAT": _debt_base(
                    total_debt=40.0,
                    captive_finance_debt=30.0,
                    cash=0.0,
                    ebitda=10.0,
                    net_debt_to_ebitda=4.0,
                ),
                "DE": _debt_base(
                    total_debt=20.0,
                    captive_finance_debt=18.0,
                    cash=0.0,
                    ebitda=10.0,
                    net_debt_to_ebitda=3.5,
                ),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        for ticker in ("ISRG", "MNST", "ODFL"):
            assert by_ticker[ticker].outcome == "pass"
            assert by_ticker[ticker].extra["zero_debt_allowlisted"] is True
            assert "missing total_debt" not in by_ticker[ticker].reasons
        assert by_ticker["CAT"].outcome == "pass"
        assert by_ticker["DE"].outcome == "manual_coverage"
        assert not any("net_debt_to_ebitda" in reason for reason in by_ticker["CAT"].reasons)

    def test_interest_coverage_bands(self):
        screened = run_numeric_screen(
            ["CAT", "ETN", "FAST"],
            lambda ticker: {
                "CAT": _debt_base(operating_income=10.0, interest_expense=1.0),
                "ETN": _debt_base(operating_income=4.0, interest_expense=1.0),
                "FAST": _debt_base(operating_income=2.0, interest_expense=1.0),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["CAT"].outcome == "pass"
        assert by_ticker["ETN"].outcome == "review"
        assert by_ticker["ETN"].reasons[0].startswith("review interest_coverage")
        assert by_ticker["FAST"].outcome == "fail"
        assert "below min 3.0000" in by_ticker["FAST"].reasons[0]

    def test_utilities_regulated_and_merchant_and_biotech_runway(self):
        screened = run_numeric_screen(
            ["DUK", "PCG", "VST", "CEG", "IMNM", "DBVT"],
            lambda ticker: {
                "DUK": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.04,
                    "ffo_to_debt": 0.13,
                    "net_debt_to_ebitda": 6.0,
                    "total_debt": 100.0,
                    "ebitda": 40.0,
                    "interest_expense": 10.0,
                },
                "PCG": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.04,
                    "ffo_to_debt": 0.09,
                    "total_debt": 100.0,
                    "ebitda": 40.0,
                    "interest_expense": 10.0,
                },
                "VST": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.05,
                    "net_debt_to_ebitda": 2.5,
                    "total_debt": 50.0,
                    "ebitda": 30.0,
                    "interest_expense": 5.0,
                },
                "CEG": {
                    "rate_base_growth": 0.06,
                    "eps_growth": 0.05,
                    "net_debt_to_ebitda": 3.4,
                    "total_debt": 50.0,
                    "ebitda": 30.0,
                    "interest_expense": 5.0,
                },
                "IMNM": {
                    **_good(sbc_fcf=-5, roic=0.01, leverage=9),
                    "revenue": 10.0,
                    "cash_runway": 8.0,
                    "period_ends": {"revenue": "2025-12-31"},
                },
                "DBVT": {**_good(sbc_fcf=-5, roic=0.01, leverage=9), "cash_runway": 4.0},
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["DUK"].outcome == "pass"
        assert by_ticker["PCG"].outcome == "fail"
        assert "ffo_to_debt" in by_ticker["PCG"].reasons[0]
        assert by_ticker["VST"].outcome == "pass"
        assert not any("ffo_to_debt" in reason for reason in by_ticker["VST"].reasons)
        assert by_ticker["CEG"].outcome == "fail"
        assert "net_debt_to_ebitda" in by_ticker["CEG"].reasons[0]
        assert "3.0000" in by_ticker["CEG"].reasons[0]
        assert by_ticker["IMNM"].outcome == "pass"
        assert not any("roic" in reason or "net_debt" in reason for reason in by_ticker["IMNM"].reasons)
        assert by_ticker["DBVT"].outcome == "fail"
        assert "cash_runway" in by_ticker["DBVT"].reasons[0]

    def test_wmb_keeps_the_current_midstream_gate_and_requires_debt(self):
        known = run_numeric_screen(
            ["WMB"],
            lambda ticker: {
                **_good(leverage=4.2, roic=0.0774),
                "self_funding_2y": 5.0,
                "total_debt": 100.0,
                "interest_expense": 2.0,
                "operating_income": 20.0,
                "ebitda": 40.0,
            },
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert known.passed[0].outcome == "pass"
        assert known.passed[0].extra["midstream_ccorp"] is True
        assert known.passed[0].extra.get("midstream_lp") is not True

        missing = run_numeric_screen(
            ["WMB"],
            lambda ticker: {**_good(leverage=1.0), "ocf_to_dividends": 1.8, "debt_assumed_zero": True},
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert missing.data_gap[0].outcome == "data_gap"
        assert "missing total_debt" in missing.data_gap[0].reasons

    def test_et_and_mplx_limited_partnership_gates(self):
        from tradingagents.research.numeric_screen import sector_rank_score

        passing = run_numeric_screen(
            ["ET", "MPLX"],
            lambda ticker: {
                "ET": _lp_metrics(distribution_per_unit_history=[{"year": 2019, "amount": 1.0}, {"year": 2020, "amount": 1.2}]),
                "MPLX": _lp_metrics(
                    dcf_coverage=1.3,
                    distribution_yield=0.08,
                    ev_to_ebitda=11.0,
                    distribution_per_unit_history=[
                        {"year": 2021, "amount": 1.0},
                        {"year": 2022, "amount": 1.1},
                    ],
                ),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in passing.all_rows()}
        for ticker in ("ET", "MPLX"):
            row = by_ticker[ticker]
            assert row.outcome == "not_investable"
            assert row.sector == "midstream"
            assert row.extra["universe_status"] == "Not investable"
            assert row.extra["account_suitability"] == "taxable_only"
            assert row.extra["account_suitability_reason"] == "K-1 / UBTI"
            assert row.extra["no_pe"] is True
            assert "pe" not in row.extra["valuation_metrics"]
            assert set(row.extra["valuation_metrics"]) == {"distribution_yield", "dcf_yield", "ev_to_ebitda"}
            assert sector_rank_score(row) == pytest.approx(row.extra["distribution_yield"])
            assert sector_rank_score(row) != pytest.approx(15.0)
            assert "sbc_adjusted_fcf" not in " ".join(row.reasons)
            assert row.extra.get("debt_funded_payouts") is not True
            for field_name in ("sponsor_revenue_share", "sponsor_rating", "contract_tenor_mvcs"):
                assert field_name in row.extra["memo_required_fields"]
            assert not any("missing dcf" in reason for reason in row.reasons)
        assert "dcf_coverage" in by_ticker["ET"].extra["memo_required_fields"]
        assert "dcf_coverage" not in by_ticker["MPLX"].extra["memo_required_fields"]
        assert by_ticker["ET"].extra["distribution_cut"] is True
        assert any(item["year"] == 2020 and item["source"] == "config" for item in by_ticker["ET"].extra["distribution_cuts"])
        assert by_ticker["MPLX"].extra["distribution_cut"] is False
        assert isinstance(by_ticker["ET"].extra["ev_to_ebitda_vs_peers"], float)

        failing = run_numeric_screen(
            ["ET", "MPLX"],
            lambda ticker: {
                "ET": _lp_metrics(net_debt_to_ebitda=4.2, dcf_coverage=1.4),
                "MPLX": _lp_metrics(unit_count_growth=0.03, self_funding=-1.0, dcf_coverage=1.0),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        failed = {row.ticker: row for row in failing.all_rows()}
        assert failed["ET"].outcome == "not_investable"
        assert failing.data_gap == []
        assert failing.passed == []
        assert failing.rejected == []
        assert "4.0000" in " ".join(failed["ET"].reasons)
        assert "4.5000" not in " ".join(failed["ET"].reasons)
        assert failed["MPLX"].outcome == "not_investable"
        assert any("unit_count_growth" in reason for reason in failed["MPLX"].reasons)
        assert any("self_funding" in reason for reason in failed["MPLX"].reasons)
        assert any("dcf_coverage" in reason for reason in failed["MPLX"].reasons)

        cut = run_numeric_screen(
            ["MPLX"],
            lambda ticker: _lp_metrics(
                dcf_coverage=1.4,
                distribution_per_unit_history=[
                    {"year": 2019, "amount": 2.0},
                    {"year": 2020, "amount": 1.0},
                ],
            ),
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert cut.not_investable[0].extra["distribution_cut"] is True
        assert cut.not_investable[0].extra["distribution_cuts"][0]["source"] == "distribution_per_unit"

    def test_not_investable_status_is_outside_pass_fail_and_data_gap(self):
        from tradingagents.research.universe import UniverseRow, load_universe, universe_path

        rows = {row.ticker: row for row in load_universe(universe_path(_cfg()))}
        assert rows["ET"].status == "Not investable"
        assert rows["MPLX"].status == "Not investable"
        assert rows["ET"].is_not_investable()
        assert UniverseRow("ZZZ", "Energy", "Midstream", "not investable", "1").is_not_investable()

        screened = run_numeric_screen(
            ["ET", "MPLX", "WMB"],
            lambda ticker: {
                **_good(leverage=9.0 if ticker == "ET" else 4.0, roic=0.02 if ticker == "ET" else 0.18),
                "self_funding_2y": 1.0,
            },
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["ET"].outcome == "not_investable"
        assert by_ticker["MPLX"].outcome == "not_investable"
        assert screened.data_gap == []
        assert "ET" not in screened.survivors
        assert "MPLX" not in screened.survivors
        assert by_ticker["ET"] not in screened.rejected
        assert by_ticker["WMB"].outcome == "pass"

    def test_midstream_ccorps_share_the_seven_percent_roic_gate(self):
        def provider(ticker: str) -> dict:
            roic = 0.06 if ticker == "LNG" else 0.0774
            return {
                **_good(leverage=4.2, roic=roic),
                "self_funding_2y": 4.0,
                "total_debt": 100.0,
                "cash": 10.0,
                "interest_expense": 2.0,
                "operating_income": 20.0,
                "ebitda": 30.0,
            }

        screened = run_numeric_screen(
            ["WMB", "KMI", "ENB", "LNG"],
            provider,
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        for ticker in ("WMB", "KMI", "ENB"):
            assert by_ticker[ticker].outcome == "pass"
            assert by_ticker[ticker].extra["midstream_ccorp"] is True
            assert by_ticker[ticker].extra["mplx_proxy"] == "MPC"
            assert "dcf_coverage" in by_ticker[ticker].extra["memo_required_fields"]
            assert not any("missing dcf" in reason for reason in by_ticker[ticker].reasons)
        assert by_ticker["LNG"].outcome == "fail"
        assert any("0.0700" in reason for reason in by_ticker["LNG"].reasons)
        assert by_ticker["LNG"].extra["midstream_ccorp"] is True


def _merge_series(base: dict, **tags) -> dict:
    facts = {"facts": {"us-gaap": dict(base["facts"]["us-gaap"])}}
    facts["facts"]["us-gaap"].update(tags)
    return facts


@pytest.mark.unit
class TestInputPeriodsAndCoverageRules:
    def test_newer_capex_and_sbc_tags_keep_fcf_current(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            PaymentsToAcquireProductiveAssets=_xbrl_series([(2018, 16.0)]),
            PaymentsToAcquireOtherProductiveAssets=_xbrl_series([(2025, 17.0)]),
            ShareBasedCompensation=_xbrl_series([(2016, 0.4)]),
            AdjustmentsForSharebasedPayments=_xbrl_series([(2025, 0.7)]),
        )
        # Drop the default current PPE and SBC tags so the retired ones are the old path.
        facts["facts"]["us-gaap"].pop("PaymentsToAcquirePropertyPlantAndEquipment", None)
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        assert parsed["period_ends"]["capex"] == "2025-12-31"
        assert parsed["capex"] == pytest.approx(17.0)
        assert parsed["period_ends"]["stock_based_compensation"] == "2025-12-31"
        assert parsed["stock_based_compensation"] == pytest.approx(0.7)
        assert parsed["period_ends"]["sbc_adjusted_fcf"] == "2025-12-31"

    def test_newer_depreciation_tag_does_not_leave_ebitda_in_2019(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            DepreciationDepletionAndAmortization=_xbrl_series([(2019, 10.0)]),
            DepreciationAmortizationAndAccretionNet=_xbrl_series([(2025, 14.0)]),
            LongTermDebtNoncurrent=_xbrl_series([(2025, 40.0)], instant=True),
            InterestExpense=_xbrl_series([(2025, 2.0)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        assert parsed["period_ends"]["depreciation"] == "2025-12-31"
        assert parsed["ebitda"] == pytest.approx(94.0)
        assert parsed["period_ends"]["ebitda"] == "2025-12-31"
        assert parsed["period_ends"]["net_debt_to_ebitda"] == "2025-12-31"

    def test_fcf_conversion_uses_the_shared_fiscal_year(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2024, 80.0), (2025, 100.0)]),
            PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2024, 10.0), (2025, 20.0)]),
            ShareBasedCompensation=_xbrl_series([(2024, 5.0), (2025, 10.0)]),
            NetIncomeLoss=_xbrl_series([(2024, 200.0)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        # 2025 has FCF inputs but no net income, so conversion is not 2025 FCF / 2024 NI.
        assert parsed["period_ends"]["sbc_adjusted_fcf"] == "2025-12-31"
        assert parsed["sbc_adjusted_fcf"] == pytest.approx(70.0)
        # 2024 is the only year with FCF inputs and net income. 2025 FCF is not
        # divided into 2024 net income. One aligned year is the average.
        assert parsed["fcf_conversion"] == pytest.approx(65.0 / 200.0)
        assert parsed["fcf_conversion_years"] == 1
        assert parsed["period_ends"]["fcf_conversion"] == "2024-12-31"

    def test_negative_earnings_use_fcf_margin_above_zero(self):
        from tradingagents.dataflows.sec_companyfacts import (
            MIN_SBC_ADJUSTED_FCF_MARGIN,
            parse_companyfacts,
        )

        assert MIN_SBC_ADJUSTED_FCF_MARGIN == 0.10
        facts = _healthy_facts(
            NetIncomeLoss=_xbrl_series([(2025, -5.0)]),
            Revenues=_xbrl_series([(2025, 100.0)]),
            NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2025, 40.0)]),
            PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2025, 10.0)]),
            ShareBasedCompensation=_xbrl_series([(2025, 5.0)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        assert parsed["fcf_quality_basis"] == "sbc_adjusted_fcf_margin"
        assert parsed["sbc_adjusted_fcf_margin"] == pytest.approx(0.25)
        assert parsed["fcf_conversion"] is None
        screened = run_numeric_screen(
            ["CRWD"],
            lambda ticker: parsed,
            config=_cfg(),
            as_of="2026-12-18",
        )
        reasons = " ".join(screened.all_rows()[0].reasons)
        assert "fcf_conversion" not in reasons
        assert screened.all_rows()[0].outcome == "pass"

    def test_fcf_margin_below_ten_percent_fails(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            NetIncomeLoss=_xbrl_series([(2025, -5.0)]),
            Revenues=_xbrl_series([(2025, 100.0)]),
            NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2025, 20.0)]),
            PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2025, 10.6)]),
            ShareBasedCompensation=_xbrl_series([(2025, 5.0)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        # (20 - 10.6 - 5) / 100 = 4.4%, the CRWD case.
        assert parsed["sbc_adjusted_fcf_margin"] == pytest.approx(0.044)
        screened = run_numeric_screen(
            ["CRWD"],
            lambda ticker: parsed,
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert screened.all_rows()[0].outcome == "fail"
        assert "sbc_adjusted_fcf_margin" in " ".join(screened.all_rows()[0].reasons)

    def test_fcf_conversion_averages_up_to_three_aligned_years(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2022, 10.0), (2023, 40.0), (2024, 50.0), (2025, 90.0)]),
            PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2022, 1.0), (2023, 10.0), (2024, 10.0), (2025, 20.0)]),
            ShareBasedCompensation=_xbrl_series([(2022, 1.0), (2023, 10.0), (2024, 10.0), (2025, 10.0)]),
            NetIncomeLoss=_xbrl_series([(2022, 100.0), (2023, 40.0), (2024, 40.0), (2025, 50.0)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        # Latest year alone would be (90-20-10)/50 = 1.20. The last three
        # aligned years are 2023-2025: FCF 20+30+60 = 110, NI 40+40+50 = 130.
        assert parsed["fcf_conversion_years"] == 3
        assert parsed["fcf_conversion"] == pytest.approx(110.0 / 130.0)
        assert parsed["sbc_adjusted_fcf"] == pytest.approx(60.0)

    def test_esop_tag_is_not_used_as_generic_sbc(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            NetCashProvidedByUsedInOperatingActivities=_xbrl_series([(2016, 30.0), (2025, 100.0)]),
            PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2016, 5.0), (2025, 20.0)]),
            ShareBasedCompensation=_xbrl_series([(2016, 0.4)]),
            EmployeeStockOwnershipPlanESOPCompensationExpense=_xbrl_series([(2025, 0.666)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        assert parsed["stock_based_compensation"] == pytest.approx(0.4)
        assert parsed["period_ends"]["stock_based_compensation"] == "2016-12-31"
        assert parsed["period_ends"]["sbc_adjusted_fcf"] == "2016-12-31"

    def test_stale_interest_expense_does_not_hide_later_cash_interest(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            InterestExpense=_xbrl_series([(2014, 1.8)]),
            InterestIncomeExpenseNet=_xbrl_series([(2025, -9.9)]),
            InterestIncomeExpenseNonoperatingNet=_xbrl_series([(2025, -9.9)]),
            InterestPaidNet=_xbrl_series([(2025, 1.801)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        assert parsed["interest_expense"] == pytest.approx(1.801)
        assert parsed["period_ends"]["interest_expense"] == "2025-12-31"

    def test_interest_income_expense_net_is_not_interest_expense(self):
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        facts = _healthy_facts(
            InterestExpense=_xbrl_series([(2014, 1.8)]),
            InterestIncomeExpenseNonoperatingNet=_xbrl_series([(2025, -9.9)]),
        )
        parsed = parse_companyfacts(facts, as_of="2026-12-18")
        # The net tag is current and is not used. The 2014 expense tag is
        # outside the debt window, so interest is not filled from it either.
        assert parsed["interest_expense"] is None
        assert parsed["debt_components"]["interest_expense"]["tag"] == "InterestExpense"
        assert parsed["debt_components"]["interest_expense"]["period"] == "2014-12-31"
        assert parsed["debt_components"]["interest_expense"]["value"] == pytest.approx(1.8)

    def test_current_20f_is_manual_coverage_and_current_10k_stays_in_screen(self):
        from tradingagents.dataflows.sec_companyfacts import annual_filer_form, parse_companyfacts

        foreign = _healthy_facts()
        for node in foreign["facts"]["us-gaap"].values():
            for row in node["units"]["USD"]:
                row["form"] = "20-F"
        domestic = _healthy_facts()
        domestic["facts"]["us-gaap"]["InterestExpense"] = _xbrl_series([(2016, 1.0)], form="40-F")
        assert annual_filer_form(foreign) == "20-F"
        assert annual_filer_form(domestic) == "10-K"
        assert parse_companyfacts(domestic, as_of="2026-12-18")["annual_form"] == "10-K"
        screened = run_numeric_screen(
            ["ASML", "ENB"],
            lambda ticker: parse_companyfacts(foreign if ticker == "ASML" else domestic, as_of="2026-12-18"),
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in screened.all_rows()}
        assert by_ticker["ASML"].outcome == "manual_coverage"
        assert by_ticker["ASML"].extra["needs_second_source"] is True
        assert screened.manual_coverage[0].ticker == "ASML"
        assert by_ticker["ASML"] not in screened.passed
        assert by_ticker["ASML"] not in screened.rejected
        assert by_ticker["ASML"] not in screened.data_gap
        assert by_ticker["ENB"].outcome != "manual_coverage"
        assert by_ticker["ENB"].extra["annual_form"] == "10-K"

    def test_ebitda_interest_and_self_funding_deficit_split(self):
        covered = run_numeric_screen(
            ["VZ", "FAST"],
            lambda ticker: {
                "VZ": {
                    **_good(),
                    "total_debt": 100.0,
                    "cash": 10.0,
                    "assets": 400.0,
                    "ebitda": 20.0,
                    "interest_expense": 10.0,
                    "operating_income": 20.0,
                },
                "FAST": _debt_base(operating_income=20.0, interest_expense=10.0, ebitda=80.0),
            }[ticker],
            config=_cfg(),
            as_of="2026-12-18",
        )
        by_ticker = {row.ticker: row for row in covered.all_rows()}
        assert any("ebitda_interest_coverage" in reason for reason in by_ticker["VZ"].reasons)
        assert any("interest_coverage" in reason and "ebitda_interest" not in reason for reason in by_ticker["FAST"].reasons)

        review = run_numeric_screen(
            ["WMB"],
            lambda ticker: {
                **_good(leverage=3.5, roic=0.08),
                "self_funding_2y": -1.0,
                "total_debt": 100.0,
                "cash": 10.0,
                "ebitda": 40.0,
                "interest_expense": 5.0,
                "operating_income": 30.0,
            },
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert review.review[0].outcome == "review"
        assert review.review[0].reasons[0].startswith("review self_funding_2y")

        failed = run_numeric_screen(
            ["KMI"],
            lambda ticker: {
                **_good(leverage=4.2, roic=0.08),
                "self_funding_2y": -1.0,
                "total_debt": 100.0,
                "cash": 10.0,
                "ebitda": 40.0,
                "interest_expense": 5.0,
                "operating_income": 30.0,
            },
            config=_cfg(),
            as_of="2026-12-18",
        )
        assert failed.rejected[0].outcome == "fail"
        assert "self_funding_2y" in failed.rejected[0].reasons[0]
        assert not failed.rejected[0].reasons[0].startswith("review")

