"""Outer, middle, and inner trigger loops.

These are the trading-desk re-entry triggers (book, sleeve, single name).
They are not the LangGraph tool-call cycle inside an analyst. Each body
stays in this module so turning the config flag back on has something to
run; ``run_trigger_loop`` does not call the body while the flag is false.

The research terminal does not schedule them. On-demand, Sunday weekly
research, daily Tier 0, mid-week Tier 2 triggers, Monday desk, and
quarterly research jobs live in ``schedules.py``.
"""

from __future__ import annotations

from typing import Any


def outer_trigger(context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Book-level trigger. Inspects the sleeve mix and asks for a rebalance review."""
    ctx = context or {}
    return {
        "trigger": "outer",
        "scope": "book",
        "action": "review_book",
        "context_keys": sorted(ctx.keys()),
    }


def middle_trigger(context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Sleeve / cluster trigger. Asks whether a cluster should be resized."""
    ctx = context or {}
    return {
        "trigger": "middle",
        "scope": "cluster",
        "action": "review_cluster",
        "cluster": ctx.get("cluster"),
    }


def inner_trigger(context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Single-name trigger. Asks whether one position should be re-checked."""
    ctx = context or {}
    return {
        "trigger": "inner",
        "scope": "name",
        "action": "review_name",
        "ticker": ctx.get("ticker"),
    }


def _bind(fn):
    def _run() -> dict[str, Any]:
        return fn()

    return _run


LOOP_BODIES = {
    "outer": _bind(outer_trigger),
    "middle": _bind(middle_trigger),
    "inner": _bind(inner_trigger),
}
