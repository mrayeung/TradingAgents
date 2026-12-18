"""Stock-picking research terminal.

Numeric screen, fact check, batch portfolio construction, cash overlay,
thesis tracking, and schedules. Agent modules in ``tradingagents.agents``
are unchanged and stay importable when their flags are off.
"""

from tradingagents.research.flags import (
    agent_enabled,
    dispatch_agent,
    grading_enabled,
    loop_enabled,
    run_trigger_loop,
)

__all__ = [
    "agent_enabled",
    "dispatch_agent",
    "grading_enabled",
    "loop_enabled",
    "run_trigger_loop",
]
