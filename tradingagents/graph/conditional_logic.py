# TradingAgents/graph/conditional_logic.py

import logging

from tradingagents.agents.utils.agent_states import AgentState
from tradingagents.runtime.guardrails import (
    MAX_IDENTICAL_TOOL_CALLS,
    MAX_TOOL_CALLS,
    NEWS_MAX_TOOL_CALLS,
    tool_loop_stop_reason,
)

logger = logging.getLogger(__name__)


class ConditionalLogic:
    """Handles conditional logic for determining graph flow."""

    def __init__(
        self,
        max_debate_rounds=1,
        max_risk_discuss_rounds=1,
        max_tool_calls=MAX_TOOL_CALLS,
        max_identical_tool_calls=MAX_IDENTICAL_TOOL_CALLS,
        news_max_tool_calls=NEWS_MAX_TOOL_CALLS,
    ):
        """Initialize with configuration parameters."""
        self.max_debate_rounds = max_debate_rounds
        self.max_risk_discuss_rounds = max_risk_discuss_rounds
        self.max_tool_calls = max_tool_calls
        self.max_identical_tool_calls = max_identical_tool_calls
        self.news_max_tool_calls = news_max_tool_calls

    def _tool_or_clear(
        self,
        state: AgentState,
        tool_node: str,
        clear_node: str,
        agent_node: str,
        *,
        max_calls: int | None = None,
        dedupe_news_queries: bool = False,
    ) -> str:
        """Route to tools, or back to the analyst for a no-tools final write."""
        messages = state["messages"]
        last_message = messages[-1]
        if not getattr(last_message, "tool_calls", None):
            return clear_node
        reason = tool_loop_stop_reason(
            messages,
            max_calls=self.max_tool_calls if max_calls is None else max_calls,
            max_identical=self.max_identical_tool_calls,
            dedupe_news_queries=dedupe_news_queries,
        )
        if reason:
            logger.warning(
                "stopping tool loop (%s); %s writes the report without tools",
                reason,
                agent_node,
            )
            return agent_node
        return tool_node

    def should_continue_market(self, state: AgentState):
        """Determine if market analysis should continue."""
        return self._tool_or_clear(state, "tools_market", "Msg Clear Market", "Market Analyst")

    def should_continue_market_technician(self, state: AgentState):
        """Determine if market-technician analysis should continue."""
        return self._tool_or_clear(
            state, "tools_market_technician", "Msg Clear Market_technician", "Market Technician"
        )

    def should_continue_social(self, state: AgentState):
        """Determine if sentiment-analyst tool round should continue.

        Method name keeps the legacy ``social`` suffix to match the
        ``AnalystType.SOCIAL = "social"`` wire value (saved-config
        back-compat); the returned ``clear_node`` label uses the v0.2.5
        rename so it matches the node registered by the execution plan.
        """
        return self._tool_or_clear(state, "tools_social", "Msg Clear Sentiment", "Sentiment Analyst")

    def should_continue_news(self, state: AgentState):
        """Determine if news analysis should continue."""
        return self._tool_or_clear(
            state,
            "tools_news",
            "Msg Clear News",
            "News Analyst",
            max_calls=self.news_max_tool_calls,
            dedupe_news_queries=True,
        )

    def should_continue_fundamentals(self, state: AgentState):
        """Determine if fundamentals analysis should continue."""
        return self._tool_or_clear(
            state, "tools_fundamentals", "Msg Clear Fundamentals", "Fundamentals Analyst"
        )

    def should_continue_valuation(self, state: AgentState):
        """Determine if valuation analysis should continue."""
        return self._tool_or_clear(
            state, "tools_valuation", "Msg Clear Valuation", "Valuation Analyst"
        )

    def should_continue_debate(self, state: AgentState) -> str:
        """Determine if debate should continue."""

        if (
            state["investment_debate_state"]["count"] >= 2 * self.max_debate_rounds
        ):  # 3 rounds of back-and-forth between 2 agents
            return "Research Manager"
        if state["investment_debate_state"]["current_response"].startswith("Bull"):
            return "Bear Researcher"
        return "Bull Researcher"

    def should_continue_risk_analysis(self, state: AgentState) -> str:
        """Determine if risk analysis should continue (5-advocate mode)."""
        if (
            state["risk_debate_state"]["count"] >= 3 * self.max_risk_discuss_rounds
        ):  # 3 rounds of back-and-forth between 3 agents
            return "Portfolio Manager"
        if state["risk_debate_state"]["latest_speaker"].startswith("Aggressive"):
            return "Conservative Analyst"
        if state["risk_debate_state"]["latest_speaker"].startswith("Conservative"):
            return "Neutral Analyst"
        return "Aggressive Analyst"

    def should_continue_risk_analysis_3adv(self, state: AgentState) -> str:
        """3-advocate mode: Neutral Analyst is the sole risk reviewer — go straight to PM."""
        return "Portfolio Manager"
