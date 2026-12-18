"""Per-agent tool-loop limits, budgets, and payload logging.

Tool-call caps and repeat detection stop a logic loop. They are not retried.
Timeouts and cost budgets live on a thread-local ``AgentBudget`` so each agent
run, including a parallel analyst thread, has its own meter. Retry sleeps and
extra attempts charge that same budget.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass

logger = logging.getLogger("tradingagents.tools")

MAX_TOOL_CALLS = 10
MAX_IDENTICAL_TOOL_CALLS = 3

_local = threading.local()


class BudgetExceeded(RuntimeError):
    """The agent ran past its timeout or cost budget. Not retried."""


@dataclass
class AgentBudget:
    """One agent's timeout and dollar budget. Retries count toward both."""

    timeout_s: float
    cost_budget: float
    usd_per_attempt: float
    elapsed_s: float = 0.0
    spent_usd: float = 0.0
    attempts: int = 0

    def charge(self, seconds: float, *, attempts: int = 1) -> None:
        self.elapsed_s += max(0.0, seconds)
        self.attempts += attempts
        self.spent_usd += self.usd_per_attempt * attempts
        if self.elapsed_s > self.timeout_s:
            raise BudgetExceeded(
                f"agent timeout {self.elapsed_s:.2f}s exceeds {self.timeout_s:.2f}s "
                f"after {self.attempts} attempt(s)"
            )
        if self.spent_usd > self.cost_budget:
            raise BudgetExceeded(
                f"agent cost ${self.spent_usd:.4f} exceeds ${self.cost_budget:.4f} "
                f"after {self.attempts} attempt(s)"
            )


def activate_agent_budget(name: str, config: dict | None = None) -> AgentBudget:
    """Install this thread's budget from ``config['agent_guardrails']``."""
    guards = {}
    if isinstance(config, dict):
        raw = config.get("agent_guardrails")
        if isinstance(raw, dict):
            guards = raw
    budget = AgentBudget(
        timeout_s=float(guards.get("timeout_s", 180)),
        cost_budget=float(guards.get("cost_budget_usd", 2.0)),
        usd_per_attempt=float(guards.get("usd_per_attempt", 0.0)),
    )
    _local.budget = budget
    _local.agent = name
    return budget


def current_budget() -> AgentBudget | None:
    return getattr(_local, "budget", None)


def bind_node(name: str, node, config: dict | None):
    """Wrap a graph node so its thread carries that agent's budget."""

    def wrapped(state, *args, **kwargs):
        activate_agent_budget(name, config)
        return node(state, *args, **kwargs)

    wrapped.__name__ = getattr(node, "__name__", name)
    return wrapped


def tool_signature(call) -> tuple[str, str]:
    """Identity of a tool call: name plus canonical arguments."""
    if isinstance(call, dict):
        name = call.get("name")
        args = call.get("args")
    else:
        name = getattr(call, "name", None)
        args = getattr(call, "args", None)
    return str(name), json.dumps(args, sort_keys=True, default=str)


def _calls_in(messages) -> list[tuple[str, str]]:
    found = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            found.append(tool_signature(call))
    return found


def tool_loop_stop_reason(
    messages,
    *,
    max_calls: int = MAX_TOOL_CALLS,
    max_identical: int = MAX_IDENTICAL_TOOL_CALLS,
) -> str | None:
    """Why the next tool round must not run.

    The current assistant message is the round about to execute. Three
    identical calls are allowed; the fourth is refused. Ten tool calls are
    allowed; the eleventh is refused. A logic loop is not an HTTP retry.
    """
    if not messages:
        return None
    last = messages[-1]
    pending = [tool_signature(call) for call in (getattr(last, "tool_calls", None) or [])]
    if not pending:
        return None
    history = _calls_in(messages[:-1])
    if len(history) + len(pending) > max_calls:
        return "max_tool_calls"
    for signature in pending:
        if history.count(signature) >= max_identical:
            return "identical_tool_call"
    return None


def log_tool_call(name, args) -> None:
    logger.info(
        "tool_call name=%s args=%s",
        name,
        json.dumps(args, sort_keys=True, default=str),
    )


def log_tool_result(name, payload) -> None:
    logger.info("tool_result name=%s payload=%s", name, payload)


def log_tool_error(name, error) -> None:
    logger.info("tool_error name=%s error=%s", name, error)
