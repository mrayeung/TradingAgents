"""Enable/disable flags for the stock-picking research terminal.

Defaults live in ``tradingagents.default_config.DEFAULT_CONFIG``. A config
that omits ``terminal_mode`` or the ``agents`` block is still research
mode: the analyst pod stays on and trading-desk agents stay off. Turning a
desk agent on requires ``allow_trading_agents`` or ``terminal_mode``
``"trading_desk"``. The agent modules stay importable either way.

External desk personas that have no module in this repository
(``head_of_trader_desk``, ``desk_group_chats``) still honor the flag: the
dispatcher refuses to run them while they are off, and reports
``not_in_repo`` when they are switched on, because there is no in-repo
runtime to attach.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from typing import Any

# Historical TradingAgentsGraph default. In research mode this exact tuple is
# rewritten to the analyst pod (fundamentals, valuation, news). Any other
# explicit selection is filtered by the agent flags and otherwise kept.
LEGACY_DEFAULT_ANALYSTS: tuple[str, ...] = (
    "market",
    "social",
    "news",
    "fundamentals",
)

RESEARCH_ANALYSTS: tuple[str, ...] = ("fundamentals", "valuation", "news")

# Wire key used by the graph -> config flag under ``agents``.
ANALYST_TO_AGENT: dict[str, str] = {
    "market": "market_analyst",
    "social": "sentiment_analyst",
    "news": "news_analyst",
    "fundamentals": "fundamentals_analyst",
    "valuation": "valuation_analyst",
    "market_technician": "market_technician",
}

# Agents the research terminal switches off. The modules stay importable.
# Enabling any of these without an explicit opt-in raises TradingDeskOptInError.
DESK_AGENTS: tuple[str, ...] = (
    "trader",
    "aggressive_debator",
    "conservative_debator",
    "neutral_debator",
    "head_of_trader_desk",
    "parallel_analyst_manager",
    "desk_group_chats",
)

# Research mode stores these as off (or, for the portfolio manager, on for the
# batch ranker only). ``terminal_mode="trading_desk"`` turns them on.
TRADING_DESK_DEFAULT_ON: frozenset[str] = frozenset({
    "trader",
    "aggressive_debator",
    "conservative_debator",
    "neutral_debator",
    "portfolio_manager",
})

# On when the agents block is missing. Desk agents are not in this set.
RESEARCH_DEFAULT_ON: frozenset[str] = frozenset({
    "fundamentals_analyst",
    "valuation_analyst",
    "news_analyst",
    "bull_researcher",
    "bear_researcher",
    "research_manager",
    "quantitative_analyst",
    "market_technician",
    "portfolio_manager",
})


class TradingDeskOptInError(ValueError):
    """A trading-desk agent is enabled without an explicit opt-in."""

TRIGGER_LOOPS: tuple[str, ...] = ("outer", "middle", "inner")

# No Python module owns these. Flags still gate the dispatcher.
EXTERNAL_AGENTS: dict[str, str] = {
    "head_of_trader_desk": (
        "No in-repo node. The head-of-desk persona is not implemented in "
        "this repository (it would be an external Grok Bot group chat)."
    ),
    "desk_group_chats": (
        "No in-repo group-chat runtime. Desk chats are external personas "
        "and are not wired into the graph, server, or scheduler."
    ),
}


def _block(config: dict | None, key: str) -> dict | None:
    if not config or key not in config:
        return None
    value = config.get(key)
    return value if isinstance(value, dict) else None


def agent_enabled(config: dict | None, name: str) -> bool:
    """Whether ``name`` is enabled.

    A missing ``agents`` block, or a missing key inside it, uses the
    research-terminal default: the analyst pod and managers are on, and
    trading-desk agents are off. An explicit boolean wins in research mode.

    ``TERMINAL_MODE=trading_desk`` (and ``terminal_mode="trading_desk"``)
    turns the trader, the three risk debators, and the portfolio manager
    on even when the research template still stores them as false.
    """
    if name in TRADING_DESK_DEFAULT_ON and terminal_mode(config) == "trading_desk":
        return True
    agents = _block(config, "agents")
    if agents is None or name not in agents:
        return name in RESEARCH_DEFAULT_ON
    return bool(agents[name])


def normalize_terminal_mode(value: str | None) -> str | None:
    """Fold the ``desk`` alias onto ``trading_desk``. Empty values are absent."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"desk", "trading_desk"}:
        return "trading_desk"
    return text


def env_terminal_mode() -> str | None:
    """Process pin from ``TERMINAL_MODE`` or ``OASIS_TERMINAL_MODE``.

    ``desk`` and ``trading_desk`` both return ``trading_desk``. An unset or
    blank variable returns None so the code default stays research.
    """
    raw = os.environ.get("TERMINAL_MODE")
    if raw is None or not str(raw).strip():
        raw = os.environ.get("OASIS_TERMINAL_MODE")
    if raw is None or not str(raw).strip():
        return None
    return normalize_terminal_mode(str(raw))


def trading_agents_opted_in(config: dict | None) -> bool:
    """True when the caller explicitly allowed trading-desk agents.

    ``allow_trading_agents: true``, ``terminal_mode`` ``trading_desk`` (or
    the ``desk`` alias), or a process pin of ``TERMINAL_MODE=desk`` when
    the config does not set a mode, is enough.
    """
    if config and config.get("allow_trading_agents") is True:
        return True
    return terminal_mode(config) == "trading_desk"


def assert_desk_agents_allowed(config: dict | None) -> None:
    """Raise if a desk agent is turned on without an opt-in.

    Research mode with every desk flag false (the default, including a
    config that omits the agents block) does not raise.
    """
    agents = _block(config, "agents") or {}
    enabled = [name for name in DESK_AGENTS if agents.get(name) is True]
    if enabled and not trading_agents_opted_in(config):
        names = ", ".join(enabled)
        raise TradingDeskOptInError(
            "Trading-desk agents are enabled without an explicit opt-in "
            f"({names}). Set allow_trading_agents=true or "
            "terminal_mode='trading_desk' before turning "
            f"{names} on."
        )


def loop_enabled(config: dict | None, name: str) -> bool:
    """Whether a trigger loop may run.

    Missing ``loops`` block → False. These loops were not part of the
    shipping graph; the research terminal keeps them off unless a caller
    opts in.
    """
    loops = _block(config, "loops")
    if loops is None:
        return False
    return bool(loops.get(name, False))


def grading_enabled(config: dict | None) -> bool:
    """T+5 / T+20 outcome grading into TradingMemoryLog.

    Missing ``memory_feedback`` block → True, preserving the historical
    graph side effect. The research-terminal default sets the block and
    turns grading off.
    """
    block = _block(config, "memory_feedback")
    if block is None:
        return True
    return bool(block.get("t5_t20_grading", False))


def grading_horizons(config: dict | None) -> list[int] | None:
    """Holding windows to grade, or ``None`` for the legacy single T+5 path.

    ``[]`` means grading is off. ``None`` means "call the original one-horizon
    fetch" so a config without ``memory_feedback`` is unchanged.
    """
    if not grading_enabled(config):
        return []
    block = _block(config, "memory_feedback")
    if block is None:
        return None
    raw = block.get("grading_horizons", [5, 20])
    return [int(h) for h in raw]


def fact_check_enabled(config: dict | None) -> bool:
    """Missing block → True. Research mode fact-checks the memo."""
    block = _block(config, "fact_check")
    if block is None:
        return True
    return bool(block.get("enabled", True))


def per_ticker_quant_enabled(config: dict | None) -> bool:
    """Run the Markov node on each name.

    Research default, including a missing ``quant_hmm`` block: the agent
    stays enabled, but the node is not run per ticker. The batch cash
    overlay owns the regime. ``run_per_ticker: true`` puts the node back.
    """
    if not agent_enabled(config, "quantitative_analyst"):
        return False
    block = _block(config, "quant_hmm")
    if block is None:
        return False
    return bool(block.get("run_per_ticker", False))


def per_ticker_ready_gate(config: dict | None) -> bool:
    """Whether a per-ticker Markov report withholds a tilt when not READY.

    Missing ``quant_hmm`` block → True (historical ``_reco_bias`` behavior).
    Research default is false: the READY check remains in the function and
    is skipped when this flag is off.
    """
    block = _block(config, "quant_hmm")
    if block is None:
        return True
    return bool(block.get("per_ticker_ready_gate", True))


def overlay_ready_gate(config: dict | None) -> bool:
    """READY gate on the batch cash overlay. Default false when configured."""
    block = _block(config, "quant_hmm")
    if block is None:
        return False
    return bool(block.get("enforce_ready_gate", False))


def batch_pm_enabled(config: dict | None) -> bool:
    """Batch portfolio manager. Follows ``agents.portfolio_manager``."""
    if not agent_enabled(config, "portfolio_manager"):
        return False
    block = _block(config, "batch_pm")
    if block is None:
        return True
    return bool(block.get("enabled", True))


def per_ticker_portfolio_manager_node(config: dict | None) -> bool:
    """Attach the per-name Portfolio Manager node.

    The research terminal keeps ``agents.portfolio_manager`` true for the
    batch ranker and does not run that LLM node once per ticker. The node
    is attached only after an explicit trading-desk opt-in and only when
    the trader or a risk debator is on.
    """
    if not agent_enabled(config, "portfolio_manager"):
        return False
    if not trading_agents_opted_in(config):
        return False
    return any(agent_enabled(config, name) for name in (
        "trader",
        "aggressive_debator",
        "conservative_debator",
        "neutral_debator",
    ))


def use_parallel_analysts(config: dict | None, parallel_requested: bool) -> bool:
    """``agents.parallel_analyst_manager`` gates the parallel node.

    The parallel manager defaults off, including when the agents block is
    omitted, so a research run stays sequential until that flag is opted
    in and set true. An explicit false flag forces the sequential chain
    even when ``parallel_analysts`` is still true.
    """
    if not agent_enabled(config, "parallel_analyst_manager"):
        return False
    return bool(parallel_requested)


def terminal_mode(config: dict | None) -> str:
    """Research unless the caller or the process pin says otherwise.

    An explicit ``terminal_mode`` on ``config`` wins, and ``desk`` is the
    ``trading_desk`` alias. When the key is missing, ``TERMINAL_MODE`` or
    ``OASIS_TERMINAL_MODE`` is the process pin. Otherwise the mode is
    ``research``.
    """
    if config and "terminal_mode" in config:
        explicit = normalize_terminal_mode(config.get("terminal_mode"))
        if explicit:
            return explicit
    return env_terminal_mode() or "research"


def apply_process_terminal_mode() -> str | None:
    """Write the env pin onto the live config when one is set.

    The research default is replaced so ``TERMINAL_MODE=desk`` keeps a
    Render trading desk on. A config that already selected a mode other
    than ``research`` is left alone.
    """
    pinned = env_terminal_mode()
    if not pinned:
        return None
    from tradingagents.dataflows.config import get_config, set_config

    current = normalize_terminal_mode(get_config().get("terminal_mode"))
    if current in (None, "research"):
        set_config({"terminal_mode": pinned})
    return pinned


def resolve_selected_analysts(
    selected: Iterable[str],
    config: dict | None,
) -> list[str]:
    """Apply research-pod defaults and per-agent flags to a selection.

    Market Technician stays out of the research graph even when its agent
    flag is on: that flag enables the execution-handoff timing step. Set
    ``execution.include_technician_in_research_graph`` to put it back on
    the per-name graph.
    """
    chosen = tuple(selected)
    mode = terminal_mode(config)
    if mode == "research" and chosen == LEGACY_DEFAULT_ANALYSTS:
        raw = (config or {}).get("research_analysts") or RESEARCH_ANALYSTS
        chosen = tuple(raw)

    include_technician = bool(
        ((config or {}).get("execution") or {}).get(
            "include_technician_in_research_graph", False
        )
    )
    # Legacy configs have no execution block and no terminal_mode. Keep a
    # technician the caller asked for.
    if mode != "research":
        include_technician = True

    kept: list[str] = []
    for key in chosen:
        flag = ANALYST_TO_AGENT.get(key)
        if flag is not None and not agent_enabled(config, flag):
            continue
        if key == "market_technician" and not include_technician:
            continue
        kept.append(key)

    if not kept:
        raise ValueError(
            "No analysts left after agent flags. Enable fundamentals_analyst, "
            "valuation_analyst, or news_analyst, or pass a selection whose "
            "flags are on."
        )
    return kept


def dispatch_agent(
    name: str,
    config: dict | None,
    runner: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run ``runner`` only when ``name`` is enabled and implemented here."""
    if name in DESK_AGENTS and agent_enabled(config, name):
        assert_desk_agents_allowed(config)
    if not agent_enabled(config, name):
        return {"agent": name, "executed": False, "reason": "disabled"}
    if name in EXTERNAL_AGENTS and runner is None:
        return {
            "agent": name,
            "executed": False,
            "reason": "not_in_repo",
            "detail": EXTERNAL_AGENTS[name],
        }
    if runner is None:
        return {"agent": name, "executed": False, "reason": "no_runner"}
    return {"agent": name, "executed": True, "result": runner()}


def run_trigger_loop(
    name: str,
    config: dict | None,
    body: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Bypass a trigger loop when its flag is off.

    ``body`` defaults to the in-module loop implementation so the function
    still exists when the flag is flipped on. The body is not called while
    the flag is false.
    """
    if name not in TRIGGER_LOOPS:
        raise ValueError(f"unknown trigger loop: {name}")
    if not loop_enabled(config, name):
        return {"loop": name, "executed": False, "reason": "disabled"}
    from tradingagents.research.loops import LOOP_BODIES

    impl = body or LOOP_BODIES[name]
    return {"loop": name, "executed": True, "result": impl()}
