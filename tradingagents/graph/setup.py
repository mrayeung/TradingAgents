# TradingAgents/graph/setup.py

from collections.abc import Callable
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from tradingagents.agents import (
    create_aggressive_debator,
    create_bear_researcher,
    create_bull_researcher,
    create_conservative_debator,
    create_fundamentals_analyst,
    create_market_analyst,
    create_market_technician,
    create_msg_delete,
    create_neutral_debator,
    create_news_analyst,
    create_portfolio_manager,
    create_research_manager,
    create_sentiment_analyst,
    create_trader,
)
from tradingagents.agents.analysts.quantitative_analyst import create_quantitative_analyst
from tradingagents.agents.analysts.valuation_analyst import create_valuation_analyst
from tradingagents.agents.utils.agent_states import AgentState
from tradingagents.research.fact_check import fact_check_node
from tradingagents.research.flags import (
    agent_enabled,
    assert_desk_agents_allowed,
    fact_check_enabled,
    per_ticker_portfolio_manager_node,
    per_ticker_quant_enabled,
    resolve_selected_analysts,
    use_parallel_analysts,
)
from tradingagents.runtime.guardrails import bind_node

from .analyst_execution import build_analyst_execution_plan
from .conditional_logic import ConditionalLogic
from .parallel_analysts import create_parallel_analysts_node

# Every target a shared conditional router can return. Each edge driven by the
# router maps all of them, so a fall-through return (e.g. under prompt/i18n/
# refactor drift in the speaker labels) can never hit a missing path_map entry
# and crash LangGraph mid-run (#1088).
DEBATE_PATH_MAP = {
    "Bull Researcher": "Bull Researcher",
    "Bear Researcher": "Bear Researcher",
    "Research Manager": "Research Manager",
}
RISK_ANALYSIS_PATH_MAP = {
    "Aggressive Analyst": "Aggressive Analyst",
    "Conservative Analyst": "Conservative Analyst",
    "Neutral Analyst": "Neutral Analyst",
    "Portfolio Manager": "Portfolio Manager",
}


class GraphSetup:
    """Handles the setup and configuration of the agent graph."""

    def __init__(
        self,
        quick_thinking_llm: Any,
        deep_thinking_llm: Any,
        debate_llm: Any,
        tool_nodes: dict[str, ToolNode],
        conditional_logic: ConditionalLogic,
        agent_llm: Callable[[str], Any] | None = None,
    ):
        """Initialize with required components.

        Args:
            quick_thinking_llm: Fast model for analyst data-gathering nodes and trader.
            deep_thinking_llm:  Strong model for Research Manager and Portfolio Manager.
            debate_llm:         Fast model for the 5 adversarial debate nodes
                                (Bull, Bear, Aggressive, Conservative, Neutral).
                                Falls back to quick_thinking_llm when no dedicated
                                debate provider is configured.
            tool_nodes:         ToolNode instances keyed by analyst type.
            conditional_logic:  Routing logic for debate/risk-discussion rounds.
            agent_llm:          Optional per-agent model lookup (config/agent_models.yaml).
                                When it returns None for an agent, the slot model is used.
        """
        self.quick_thinking_llm = quick_thinking_llm
        self.deep_thinking_llm = deep_thinking_llm
        self.debate_llm = debate_llm
        self.tool_nodes = tool_nodes
        self.conditional_logic = conditional_logic
        self.agent_llm = agent_llm

    def _llm(self, agent: str, slot_llm: Any) -> Any:
        """The agent's own model when per-agent routing is on, else its slot model."""
        if self.agent_llm is None:
            return slot_llm
        return self.agent_llm(agent) or slot_llm

    def setup_graph(
        self,
        selected_analysts=("market", "social", "news", "fundamentals"),
        debate_mode: str = "5",
        parallel_analysts: bool = True,
        config: dict | None = None,
    ):
        """Set up and compile the agent workflow graph.

        ``config`` carries the research-terminal agent flags. When it is
        omitted, the graph is the research terminal. Trading-desk agents
        require ``allow_trading_agents`` or ``terminal_mode="trading_desk"``.

        Args:
            selected_analysts (list): List of analyst types to include. Options are:
                - "market": Market analyst
                - "social": Social media analyst
                - "news": News analyst
                - "fundamentals": Fundamentals analyst
            debate_mode (str): "5" for the full 5-advocate risk debate
                (Aggressive → Conservative → Neutral), or "3" to use only the
                Neutral Analyst as the single risk reviewer (faster, lower cost).
            parallel_analysts (bool): When True (default), all selected analysts
                run concurrently in threads — ~3× faster.  Set to False for
                providers with strict per-key RPM limits (NVIDIA NIM free tier,
                OpenRouter free models, local Ollama) where simultaneous calls
                would trigger 429 errors.
        """
        assert_desk_agents_allowed(config)
        selected_analysts = resolve_selected_analysts(selected_analysts, config)
        parallel_analysts = use_parallel_analysts(config, parallel_analysts)
        plan = build_analyst_execution_plan(selected_analysts)

        analyst_factories = {
            "market": lambda: create_market_analyst(self._llm("market_analyst", self.quick_thinking_llm)),
            "social": lambda: create_sentiment_analyst(self._llm("sentiment_analyst", self.quick_thinking_llm)),
            "news": lambda: create_news_analyst(self._llm("news_analyst", self.quick_thinking_llm)),
            "fundamentals": lambda: create_fundamentals_analyst(
                self._llm("fundamentals_analyst", self.quick_thinking_llm)
            ),
            "valuation": lambda: create_valuation_analyst(self._llm("valuation_analyst", self.deep_thinking_llm)),
            "market_technician": lambda: create_market_technician(
                self._llm("market_technician", self.quick_thinking_llm)
            ),
        }

        # Create researcher and manager nodes
        # Bull/Bear use debate_llm (fast, cross-provider capable).
        # Research Manager keeps deep_thinking_llm — it synthesises and judges.
        bull_researcher_node  = create_bull_researcher(self._llm("bull_researcher", self.debate_llm))
        bear_researcher_node  = create_bear_researcher(self._llm("bear_researcher", self.debate_llm))
        research_manager_node = create_research_manager(self._llm("research_manager", self.deep_thinking_llm))
        trader_node           = create_trader(self._llm("trader", self.quick_thinking_llm))

        # Create risk analysis nodes
        # Aggressive/Conservative/Neutral use debate_llm; Portfolio Manager keeps deep.
        aggressive_analyst    = create_aggressive_debator(self._llm("aggressive_debator", self.debate_llm))
        neutral_analyst       = create_neutral_debator(self._llm("neutral_debator", self.debate_llm))
        conservative_analyst  = create_conservative_debator(
            self._llm("conservative_debator", self.debate_llm)
        )
        portfolio_manager_node = create_portfolio_manager(
            self._llm("portfolio_manager", self.deep_thinking_llm)
        )

        # Create workflow. Factories above always run so a disabled agent is
        # still constructed; the flag only decides whether its node is on the
        # path. Flipping the flag back on reattaches the same callable.
        workflow = StateGraph(AgentState)

        quant_on = per_ticker_quant_enabled(config)
        bull_on = agent_enabled(config, "bull_researcher")
        bear_on = agent_enabled(config, "bear_researcher")
        trader_on = agent_enabled(config, "trader")
        aggressive_on = agent_enabled(config, "aggressive_debator")
        conservative_on = agent_enabled(config, "conservative_debator")
        neutral_on = agent_enabled(config, "neutral_debator")
        pm_on = per_ticker_portfolio_manager_node(config) and trader_on
        check_on = fact_check_enabled(config)

        # Per-ticker Quant HMM. Off in the research terminal: the batch cash
        # overlay owns the regime, and this node would otherwise gate a name
        # on READY. The node factory stays above for the per-ticker path.
        def _node(name, fn):
            return bind_node(name, fn, config)

        if quant_on:
            workflow.add_node("Quantitative Analyst", _node("quantitative_analyst", create_quantitative_analyst()))

        if parallel_analysts:
            # Parallel Analyst Manager. Off unless agents.parallel_analyst_manager
            # is on (and parallel_analysts is still requested).
            parallel_node = create_parallel_analysts_node(
                plan=plan,
                analyst_factories=analyst_factories,
                tool_nodes=self.tool_nodes,
            )
            workflow.add_node("Parallel Analysts", _node("parallel_analysts", parallel_node))
            analyst_head = "Parallel Analysts"
            analyst_tail = "Parallel Analysts"
        else:
            for spec in plan.specs:
                workflow.add_node(spec.agent_node, _node(spec.key, analyst_factories[spec.key]()))
                workflow.add_node(spec.clear_node, create_msg_delete())
                workflow.add_node(spec.tool_node, _node(spec.key, self.tool_nodes[spec.key]))
            analyst_head = plan.specs[0].agent_node
            analyst_tail = plan.specs[-1].clear_node

        if bull_on:
            workflow.add_node("Bull Researcher", _node("bull_researcher", bull_researcher_node))
        if bear_on:
            workflow.add_node("Bear Researcher", _node("bear_researcher", bear_researcher_node))
        if agent_enabled(config, "research_manager"):
            workflow.add_node("Research Manager", _node("research_manager", research_manager_node))
        else:
            # Debate routing still names this node. A disabled manager passes
            # the state through; the factory above is unchanged.
            workflow.add_node("Research Manager", _bypass_node)

        if trader_on:
            workflow.add_node("Trader", _node("trader", trader_node))
        if trader_on and debate_mode == "3" and neutral_on:
            workflow.add_node("Neutral Analyst", _node("neutral_debator", neutral_analyst))
        elif trader_on and debate_mode != "3":
            if aggressive_on:
                workflow.add_node("Aggressive Analyst", _node("aggressive_debator", aggressive_analyst))
            if conservative_on:
                workflow.add_node(
                    "Conservative Analyst", _node("conservative_debator", conservative_analyst)
                )
            if neutral_on:
                workflow.add_node("Neutral Analyst", _node("neutral_debator", neutral_analyst))
        if pm_on:
            workflow.add_node("Portfolio Manager", _node("portfolio_manager", portfolio_manager_node))
        if check_on:
            workflow.add_node("Fact Check", _node("fact_check", fact_check_node))

        if quant_on:
            workflow.add_edge(START, "Quantitative Analyst")
            workflow.add_edge("Quantitative Analyst", analyst_head)
        else:
            workflow.add_edge(START, analyst_head)

        if bull_on:
            debate_entry = "Bull Researcher"
        elif bear_on:
            debate_entry = "Bear Researcher"
        else:
            debate_entry = "Research Manager"

        if not parallel_analysts:
            for i, spec in enumerate(plan.specs):
                workflow.add_conditional_edges(
                    spec.agent_node,
                    getattr(self.conditional_logic, f"should_continue_{spec.key}"),
                    [spec.tool_node, spec.clear_node, spec.agent_node],
                )
                workflow.add_edge(spec.tool_node, spec.agent_node)
                if i < len(plan.specs) - 1:
                    workflow.add_edge(spec.clear_node, plan.specs[i + 1].agent_node)
                else:
                    workflow.add_edge(spec.clear_node, debate_entry)
        else:
            workflow.add_edge(analyst_tail, debate_entry)

        if bull_on and bear_on:
            # Both research-debate edges share the complete DEBATE_PATH_MAP (#1088).
            for debate_node in ("Bull Researcher", "Bear Researcher"):
                workflow.add_conditional_edges(
                    debate_node,
                    self.conditional_logic.should_continue_debate,
                    DEBATE_PATH_MAP,
                )
        elif bull_on or bear_on:
            workflow.add_edge(debate_entry, "Research Manager")

        cursor = "Research Manager"
        if check_on:
            workflow.add_edge(cursor, "Fact Check")
            cursor = "Fact Check"

        if not trader_on:
            workflow.add_edge(cursor, END)
        else:
            workflow.add_edge(cursor, "Trader")
            _wire_risk_phase(
                workflow,
                self.conditional_logic,
                debate_mode=debate_mode,
                aggressive_on=aggressive_on,
                conservative_on=conservative_on,
                neutral_on=neutral_on,
                pm_on=pm_on,
            )

        return workflow


def _bypass_node(state):
    """Disabled Research Manager: leave the debate state untouched."""
    return {}


def _wire_risk_phase(
    workflow,
    conditional_logic: ConditionalLogic,
    *,
    debate_mode: str,
    aggressive_on: bool,
    conservative_on: bool,
    neutral_on: bool,
    pm_on: bool,
):
    """Attach the trader's risk phase.

    The full rotation is the historical 5-advocate graph and is used only
    when every risk node and the per-name portfolio manager are enabled.
    A subset is a straight chain of the nodes whose flags are on, so a
    disabled debator is skipped instead of removed from the module.
    """
    if debate_mode == "3":
        if neutral_on and pm_on:
            workflow.add_edge("Trader", "Neutral Analyst")
            workflow.add_conditional_edges(
                "Neutral Analyst",
                conditional_logic.should_continue_risk_analysis_3adv,
                {"Portfolio Manager": "Portfolio Manager"},
            )
            workflow.add_edge("Portfolio Manager", END)
        elif neutral_on:
            workflow.add_edge("Trader", "Neutral Analyst")
            workflow.add_edge("Neutral Analyst", END)
        elif pm_on:
            workflow.add_edge("Trader", "Portfolio Manager")
            workflow.add_edge("Portfolio Manager", END)
        else:
            workflow.add_edge("Trader", END)
        return

    full_rotation = aggressive_on and conservative_on and neutral_on and pm_on
    if full_rotation:
        workflow.add_edge("Trader", "Aggressive Analyst")
        for risk_node in ("Aggressive Analyst", "Conservative Analyst", "Neutral Analyst"):
            workflow.add_conditional_edges(
                risk_node,
                conditional_logic.should_continue_risk_analysis,
                RISK_ANALYSIS_PATH_MAP,
            )
        workflow.add_edge("Portfolio Manager", END)
        return

    sequence = []
    if aggressive_on:
        sequence.append("Aggressive Analyst")
    if conservative_on:
        sequence.append("Conservative Analyst")
    if neutral_on:
        sequence.append("Neutral Analyst")
    if not sequence:
        if pm_on:
            workflow.add_edge("Trader", "Portfolio Manager")
            workflow.add_edge("Portfolio Manager", END)
        else:
            workflow.add_edge("Trader", END)
        return
    workflow.add_edge("Trader", sequence[0])
    for left, right in zip(sequence, sequence[1:], strict=False):
        workflow.add_edge(left, right)
    if pm_on:
        workflow.add_edge(sequence[-1], "Portfolio Manager")
        workflow.add_edge("Portfolio Manager", END)
    else:
        workflow.add_edge(sequence[-1], END)
