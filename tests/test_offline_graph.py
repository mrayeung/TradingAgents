"""Offline end-to-end graph runs for both terminal lanes.

A scripted chat model and stub tools stand in for OpenRouter and market data.
Nothing in this module opens a socket.
"""

from __future__ import annotations

import pytest
import requests
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import tool

from tests.test_research_terminal import _cfg
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.propagation import Propagator
from tradingagents.graph.setup import GraphSetup
from tradingagents.graph.tool_logging import LoggingToolNode
from tradingagents.runtime.guardrails import account_usage, activate_agent_budget, current_budget

_USAGE = {
    "prompt_tokens": 180,
    "completion_tokens": 40,
    "total_tokens": 220,
    "cost": 0.000101,
}


class ScriptedChat(Runnable):
    """Deterministic chat model. Valuation repeats one tool call; other analysts stop after the tool result."""

    def __init__(self):
        self.seen: list[list] = []
        self.replies: list[AIMessage] = []
        self._n = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        raise NotImplementedError("scripted model has no structured output")

    def invoke(self, value, config=None, **kwargs):
        messages = _as_messages(value)
        self.seen.append(messages)
        text = _flatten(messages)
        self._n += 1
        if "Do not call tools" in text or "Tool limit reached" in text:
            message = _text_message("Final report from the tool outputs already gathered.")
        elif "get_valuation_metrics" in text:
            message = _tool_message(
                "get_valuation_metrics",
                {"ticker": "AAPL", "trade_date": "2026-12-18"},
                f"val-{self._n}",
            )
        elif any(isinstance(item, ToolMessage) for item in messages):
            message = _text_message("Report grounded in the tool result.")
        elif "get_fundamentals" in text:
            message = _tool_message("get_fundamentals", {"ticker": "AAPL"}, f"fund-{self._n}")
        elif "get_news" in text:
            message = _tool_message("get_news", {"ticker": "AAPL"}, f"news-{self._n}")
        else:
            message = _text_message("Hold. The evidence supports a measured position.")
        budget = current_budget()
        observed = account_usage(message)
        if budget is not None and observed.is_usage:
            budget.settle_usage(observed, message)
        self.replies.append(message)
        return message


def _as_messages(value) -> list:
    if hasattr(value, "to_messages"):
        return list(value.to_messages())
    if isinstance(value, list):
        return value
    content = value if isinstance(value, str) else str(value)
    return [HumanMessage(content=content)]


def _flatten(messages) -> str:
    parts = []
    for message in messages:
        if isinstance(message, dict):
            parts.append(str(message.get("content", "")))
            continue
        content = getattr(message, "content", "")
        if isinstance(content, str):
            parts.append(content)
    return "\n".join(parts)


def _tool_message(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
        response_metadata={"model_name": "openai/gpt-test", "token_usage": dict(_USAGE)},
    )


def _text_message(content: str) -> AIMessage:
    return AIMessage(
        content=content,
        response_metadata={"model_name": "openai/gpt-test", "token_usage": dict(_USAGE)},
    )


def _stub_tools(log: list):
    def _note(name: str, payload: str) -> str:
        log.append(name)
        return payload

    @tool
    def get_fundamentals(ticker: str) -> str:
        """Stub company fundamentals."""
        return _note("get_fundamentals", f"{ticker} revenue 400e9 ROIC 18 percent")

    @tool
    def get_balance_sheet(ticker: str) -> str:
        """Stub balance sheet."""
        return f"{ticker} cash 50e9"

    @tool
    def get_cashflow(ticker: str) -> str:
        """Stub cash flow."""
        return f"{ticker} fcf 80e9"

    @tool
    def get_income_statement(ticker: str) -> str:
        """Stub income statement."""
        return f"{ticker} net income 90e9"

    @tool
    def get_valuation_metrics(ticker: str, trade_date: str) -> str:
        """Stub valuation multiples."""
        return _note("get_valuation_metrics", f"{ticker} pe 28 as of {trade_date}")

    @tool
    def get_peer_comparables(peers: str) -> str:
        """Stub peer table."""
        return f"peer median pe 22 for {peers}"

    @tool
    def get_news(ticker: str) -> str:
        """Stub headlines."""
        return _note("get_news", f"{ticker} no material headlines")

    @tool
    def get_global_news(query: str) -> str:
        """Stub macro headlines."""
        return f"macro quiet: {query}"

    @tool
    def get_insider_transactions(ticker: str) -> str:
        """Stub insider filings."""
        return f"{ticker} no insider cluster"

    @tool
    def get_macro_indicators(indicator: str) -> str:
        """Stub macro series."""
        return f"{indicator} unchanged"

    @tool
    def get_prediction_markets(query: str) -> str:
        """Stub prediction markets."""
        return f"no market for {query}"

    fundamentals = [
        get_fundamentals,
        get_balance_sheet,
        get_cashflow,
        get_income_statement,
    ]
    news = [
        get_news,
        get_global_news,
        get_insider_transactions,
        get_macro_indicators,
        get_prediction_markets,
    ]
    valuation = [get_valuation_metrics, get_peer_comparables]
    return {
        "fundamentals": LoggingToolNode(fundamentals),
        "valuation": LoggingToolNode(valuation),
        "news": LoggingToolNode(news),
        "market": LoggingToolNode(news),
        "social": LoggingToolNode([get_news]),
        "market_technician": LoggingToolNode(news),
    }


def _refuse_network(*args, **kwargs):
    raise AssertionError("offline graph test attempted a live HTTP call")


def _run_lane(monkeypatch, mode: str):
    monkeypatch.setattr(requests, "get", _refuse_network)
    monkeypatch.setattr(requests, "post", _refuse_network)
    monkeypatch.setattr(requests.Session, "request", _refuse_network)
    budgets = []

    def _record(name, config=None):
        budget = activate_agent_budget(name, config)
        budgets.append(budget)
        return budget

    monkeypatch.setattr("tradingagents.runtime.guardrails.activate_agent_budget", _record)

    tool_log: list[str] = []
    model = ScriptedChat()
    cfg = _cfg()
    cfg["terminal_mode"] = mode
    cfg["agent_guardrails"] = {
        "max_tool_calls": 10,
        "max_identical_tool_calls": 3,
        "timeout_s": 60,
        "cost_budget_usd": 5.0,
        "usd_per_attempt": 0.0,
        "token_budget": 100000,
    }
    workflow = GraphSetup(
        model,
        model,
        model,
        _stub_tools(tool_log),
        ConditionalLogic(max_debate_rounds=1, max_risk_discuss_rounds=1),
    ).setup_graph(
        ("fundamentals", "valuation", "news"),
        debate_mode="5",
        parallel_analysts=False,
        config=cfg,
    )
    nodes: list[str] = []
    reports: dict[str, str] = {}
    state = Propagator().create_initial_state("AAPL", "2026-12-18")
    for update in workflow.compile().stream(state, config={"recursion_limit": 80}, stream_mode="updates"):
        nodes.extend(update.keys())
        for payload in update.values():
            if isinstance(payload, dict):
                for key in ("valuation_report", "news_report", "fundamentals_report"):
                    if payload.get(key):
                        reports[key] = payload[key]
    return nodes, model, tool_log, budgets, reports


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["research", "trading_desk"])
def test_offline_graph_covers_both_lanes(monkeypatch, mode, caplog):
    with caplog.at_level("WARNING"):
        nodes, model, tool_log, budgets, reports = _run_lane(monkeypatch, mode)

    for name in (
        "Fundamentals Analyst",
        "Valuation Analyst",
        "News Analyst",
        "Bull Researcher",
        "Bear Researcher",
        "Research Manager",
        "Fact Check",
    ):
        assert name in nodes
    if mode == "research":
        for name in (
            "Trader",
            "Aggressive Analyst",
            "Conservative Analyst",
            "Neutral Analyst",
            "Portfolio Manager",
        ):
            assert name not in nodes
    else:
        for name in (
            "Trader",
            "Aggressive Analyst",
            "Conservative Analyst",
            "Neutral Analyst",
            "Portfolio Manager",
        ):
            assert name in nodes

    followed_up = [
        batch
        for batch in model.seen
        if any(isinstance(message, ToolMessage) and "revenue 400e9" in message.content for message in batch)
    ]
    assert followed_up, "tool result never reached a later model turn"
    assert tool_log.count("get_valuation_metrics") == 3
    assert "identical_tool_call" in caplog.text
    assert reports.get("valuation_report")

    assert sum(budget.spent_usd for budget in budgets) > 0
    assert sum(budget.tokens_used for budget in budgets) > 0
    assert any((message.response_metadata or {}).get("cost_usd", 0) > 0 for message in model.replies)
