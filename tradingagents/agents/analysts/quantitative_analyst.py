"""Quantitative Analyst — Markov 2.0 regime/edge contributor.

A deterministic analyst node (no LLM, no tool loop, zero tokens). It runs first
in the graph, computes the Markov 2.0 regime analysis for the ticker, and writes
a standalone ``quantitative_report`` with an explicit, extractable recommendation.
The Trader and Portfolio Manager read this field directly, and the app renders it
as its own "Quantitative analyst" section.

Research tooling only — not investment advice.
"""

from __future__ import annotations

from tradingagents.agents.utils.regime_tools import compute_regime_report


def create_quantitative_analyst(llm=None):
    """Factory mirrors the other ``create_*_analyst`` helpers. ``llm`` is accepted
    for signature parity but unused — this analyst is purely quantitative.

    When ``quant_hmm.run_per_ticker`` is false (the research-terminal default)
    the node returns a bypass note and does not score the individual name.
    The batch cash overlay in ``tradingagents.research.cash_overlay`` is the
    regime input. Flipping ``run_per_ticker`` back on restores this call to
    ``compute_regime_report``. The READY-gate logic stays in that report.
    """

    def quantitative_analyst_node(state):
        from tradingagents.dataflows.config import get_config
        from tradingagents.research.flags import per_ticker_quant_enabled

        if not per_ticker_quant_enabled(get_config()):
            return {
                "quantitative_report": (
                    "Per-ticker Quant HMM is off. Regime is applied once per "
                    "batch as a cash overlay on the index benchmark and does "
                    "not gate this name."
                )
            }
        symbol = state["company_of_interest"]
        current_date = state["trade_date"]
        report = compute_regime_report(symbol, current_date)
        return {"quantitative_report": report}

    return quantitative_analyst_node
