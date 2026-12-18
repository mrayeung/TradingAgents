"""Shared retry policy, tool-loop guard, reasoning_details, and desk defaults."""

from __future__ import annotations

import logging
import os

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool
from langgraph.runtime import Runtime

from tests.test_research_terminal import _cfg, _graph, _node_ids
from tradingagents.agents.analysts.valuation_analyst import create_valuation_analyst
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.tool_logging import LoggingToolNode
from tradingagents.llm_clients.openai_client import NormalizedChatOpenAI
from tradingagents.research.flags import agent_enabled
from tradingagents.runtime.guardrails import AgentBudget, BudgetExceeded
from tradingagents.runtime.retry_policy import (
    CircuitOpenError,
    LogicLoopError,
    RetryPolicy,
)


class HTTPStatus(Exception):
    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status_code = status
        self.retry_after = retry_after


def _policy() -> RetryPolicy:
    return RetryPolicy(sleeper=lambda _delay: None, rng=lambda: 0.0, clock=lambda: 0.0)


@pytest.mark.unit
def test_429_then_success_honors_retry_after_and_backoff():
    sleeps: list[float] = []
    policy = RetryPolicy(sleeper=sleeps.append, rng=lambda: 0.0, clock=lambda: 0.0)
    queued = [HTTPStatus(429, retry_after=0), "ok"]

    def fetch():
        item = queued.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    assert policy.call(fetch) == "ok"
    assert sleeps == [0.0]

    sleeps.clear()
    queued = [HTTPStatus(503), "ok"]
    assert policy.call(fetch) == "ok"
    assert sleeps == [1.0]


@pytest.mark.unit
def test_402_is_not_retried():
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        raise HTTPStatus(402)

    with pytest.raises(HTTPStatus, match="402"):
        _policy().call(fetch)
    assert calls["n"] == 1


@pytest.mark.unit
def test_five_consecutive_503_opens_the_circuit_and_skips():
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        raise HTTPStatus(503)

    policy = _policy()
    with pytest.raises(HTTPStatus):
        policy.call(fetch)
    assert calls["n"] == 4
    assert policy.open is False

    with pytest.raises(CircuitOpenError, match="skipping"):
        policy.call(fetch)
    assert calls["n"] == 5
    assert policy.open is True

    with pytest.raises(CircuitOpenError, match="circuit breaker open"):
        policy.call(fetch)
    assert calls["n"] == 5


@pytest.mark.unit
def test_logic_loop_and_budget_are_not_retried():
    calls = {"n": 0}

    def loop():
        calls["n"] += 1
        raise LogicLoopError("identical tool call")

    with pytest.raises(LogicLoopError):
        _policy().call(loop)
    assert calls["n"] == 1

    calls["n"] = 0
    budget = AgentBudget(timeout_s=100, cost_budget=0.5, usd_per_attempt=0.3)

    def boom():
        calls["n"] += 1
        raise HTTPStatus(503)

    with pytest.raises(BudgetExceeded):
        _policy().call(boom, budget=budget)
    assert calls["n"] == 1
    assert budget.attempts == 2
    assert budget.spent_usd == pytest.approx(0.6)


@pytest.mark.unit
def test_timeout_counts_retry_sleep():
    calls = {"n": 0}
    budget = AgentBudget(timeout_s=1.5, cost_budget=100, usd_per_attempt=0.0)

    def boom():
        calls["n"] += 1
        raise HTTPStatus(503)

    with pytest.raises(BudgetExceeded, match="timeout"):
        _policy().call(boom, budget=budget)
    assert calls["n"] == 2
    assert budget.elapsed_s == pytest.approx(3.0)


def _tool_call(name: str, args: dict, call_id: str) -> dict:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _ai(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[_tool_call(name, args, call_id)])


@pytest.mark.unit
def test_valuation_uses_state_messages_and_shared_loop_guard():
    class FakeLLM:
        def __init__(self):
            self.seen = []

        def bind_tools(self, tools):
            self.tools = tools

            def run(value):
                messages = value.to_messages() if hasattr(value, "to_messages") else value
                self.seen.append(messages)
                return AIMessage(content="Fairly valued on the numbers.")

            return RunnableLambda(run)

    llm = FakeLLM()
    prior_call = _tool_call("get_valuation_metrics", {"ticker": "AAPL"}, "c1")
    state = {
        "company_of_interest": "AAPL",
        "trade_date": "2026-12-18",
        "messages": [
            HumanMessage(content="Value AAPL"),
            AIMessage(content="", tool_calls=[prior_call]),
            ToolMessage(content="pe 28", tool_call_id="c1", name="get_valuation_metrics"),
        ],
    }
    out = create_valuation_analyst(llm)(state)
    assert len(out["messages"]) == 1
    assert out["messages"][0].content == "Fairly valued on the numbers."
    assert out["valuation_report"] == "Fairly valued on the numbers."
    seen = llm.seen[0]
    assert any(isinstance(message, ToolMessage) for message in seen)
    assert any(
        isinstance(message, AIMessage) and message.tool_calls for message in seen
    )

    logic = ConditionalLogic()
    same = {"ticker": "AAPL"}
    history = [
        _ai("get_valuation_metrics", same, f"h{i}") for i in range(2)
    ]
    third = {"messages": history + [_ai("get_valuation_metrics", same, "h2")]}
    assert logic.should_continue_valuation(third) == "tools_valuation"

    fourth = {"messages": history + [_ai("get_valuation_metrics", same, "h2"), _ai("get_valuation_metrics", same, "h3")]}
    assert logic.should_continue_valuation(fourth) == "Msg Clear Valuation"

    many = [_ai("get_peer_comparables", {"peers": str(i)}, f"p{i}") for i in range(10)]
    eleventh = {"messages": many + [_ai("get_peer_comparables", {"peers": "x"}, "px")]}
    assert logic.should_continue_valuation(eleventh) == "Msg Clear Valuation"
    tenth = {"messages": many[:9] + [_ai("get_peer_comparables", {"peers": "x"}, "px")]}
    assert logic.should_continue_valuation(tenth) == "tools_valuation"


@pytest.mark.unit
def test_tool_payloads_are_logged(caplog):
    @tool
    def ping(q: str) -> str:
        """Return the argument."""
        return f"pong:{q}"

    node = LoggingToolNode([ping])
    state = {
        "messages": [
            AIMessage(content="", tool_calls=[_tool_call("ping", {"q": "AAPL"}, "t1")])
        ]
    }
    with caplog.at_level(logging.INFO, logger="tradingagents.tools"):
        result = node.invoke(state, {"configurable": {"__pregel_runtime": Runtime()}})
    text = caplog.text
    assert "tool_call name=ping" in text
    assert "AAPL" in text
    assert "pong:AAPL" in text
    assert "pong:AAPL" in result["messages"][-1].content


@pytest.mark.unit
def test_normalized_preserves_reasoning_details_across_tool_turns():
    os.environ.setdefault("OPENAI_API_KEY", "placeholder")
    client = NormalizedChatOpenAI(model="openai/gpt-4o-mini", api_key="placeholder")
    details = [{"type": "reasoning.text", "text": "check the multiples"}]
    received = client._create_chat_result(
        {
            "model": "openai/gpt-4o-mini",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_details": details,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_valuation_metrics",
                                    "arguments": "{\"ticker\": \"AAPL\"}",
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )
    assistant = received.generations[0].message
    assert assistant.additional_kwargs["reasoning_details"] == details

    followup = client._get_request_payload(
        [
            HumanMessage(content="Value AAPL"),
            assistant,
            ToolMessage(content="pe 28", tool_call_id="call_1", name="get_valuation_metrics"),
            HumanMessage(content="continue"),
        ]
    )
    echoed = next(item for item in followup["messages"] if item.get("role") == "assistant")
    assert echoed["reasoning_details"] == details


@pytest.mark.unit
def test_trading_desk_mode_enables_trader_debators_and_pm_by_default(monkeypatch):
    monkeypatch.delenv("OASIS_TERMINAL_MODE", raising=False)
    monkeypatch.setenv("TERMINAL_MODE", "trading_desk")
    cfg = _cfg()
    cfg.pop("terminal_mode", None)
    names = (
        "trader",
        "aggressive_debator",
        "conservative_debator",
        "neutral_debator",
        "portfolio_manager",
    )
    for name in names:
        assert agent_enabled(cfg, name) is True

    nodes = _node_ids(_graph(cfg, parallel=False))
    for node_name in (
        "Trader",
        "Aggressive Analyst",
        "Conservative Analyst",
        "Neutral Analyst",
        "Portfolio Manager",
    ):
        assert node_name in nodes

    research = _cfg()
    assert agent_enabled(research, "trader") is False
    assert "Trader" not in _node_ids(_graph(research, parallel=False))
