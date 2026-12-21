"""Research Manager sees the Valuation v2 rating and verified facts when present."""

from __future__ import annotations

import pytest

from tradingagents.agents.managers.research_manager import create_research_manager
from tradingagents.agents.schemas import PortfolioRating, ResearchPlan
from tradingagents.research.manager_context import format_research_manager_v2_block


def _state(**extra):
    base = {
        "company_of_interest": "EME",
        "investment_debate_state": {
            "history": "h",
            "bull_history": "b",
            "bear_history": "r",
            "current_response": "",
            "judge_decision": "",
            "count": 1,
        },
    }
    base.update(extra)
    return base


def _capture(state):
    captured = {}

    class _LLM:
        def with_structured_output(self, schema):
            return self

        def invoke(self, prompt):
            captured["prompt"] = prompt if isinstance(prompt, str) else str(prompt)
            return ResearchPlan(
                recommendation=PortfolioRating.HOLD,
                rationale="x",
                strategic_actions="y",
            )

    create_research_manager(_LLM())(state)
    return captured["prompt"]


@pytest.mark.unit
def test_research_manager_prompt_includes_v2_rating_and_verified_facts():
    state = _state(
        source_fundamentals={
            "prior_close": 100.0,
            "roic": 0.18,
            "valuation": {
                "outputs": {
                    "valuation_v2": {
                        "status": "valued",
                        "rating": "Accumulate",
                        "fair_value_bear": 90.0,
                        "fair_value_base": 120.0,
                        "fair_value_bull": 150.0,
                        "margin_of_safety": 0.166,
                        "price": 100.0,
                        "flags": ["g1_deceleration_capped"],
                    }
                }
            },
        }
    )
    prompt = _capture(state)
    assert "Rating: Accumulate" in prompt
    assert "bear 90.00" in prompt
    assert "base 120.00" in prompt
    assert "bull 150.00" in prompt
    assert "16.6%" in prompt
    assert "g1_deceleration_capped" in prompt
    assert "Verified metric record" in prompt
    assert "prior_close: 100.0" in prompt
    assert "Accumulate → Overweight" in prompt


@pytest.mark.unit
def test_research_manager_prompt_omits_v2_block_when_flag_is_off():
    prompt = _capture(_state(valuation_report="v1 perpetuity only"))
    assert "Valuation v2 (code rating)" not in prompt
    assert "Verified metric record" not in prompt
    assert "v1 perpetuity only" in prompt
    assert format_research_manager_v2_block(_state()) == ""
