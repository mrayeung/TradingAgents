"""Valuation v2 context for the Research Manager.

Present only when a v2 result is already on the run state. With the flag
off, ``run_for_record`` returns None and this block stays empty, so the
manager prompt is unchanged.
"""

from __future__ import annotations

from typing import Any


def valuation_v2_from_state(state: dict | None) -> dict | None:
    """The v2 result attached to this run, if the flag produced one."""
    if not isinstance(state, dict):
        return None
    direct = state.get("valuation_v2")
    if isinstance(direct, dict) and direct.get("status"):
        return direct
    source = state.get("source_fundamentals")
    if not isinstance(source, dict):
        return None
    nested = source.get("valuation_v2")
    if isinstance(nested, dict) and nested.get("status"):
        return nested
    valuation = source.get("valuation")
    if isinstance(valuation, dict):
        outputs = valuation.get("outputs") if isinstance(valuation.get("outputs"), dict) else {}
        nested = outputs.get("valuation_v2")
        if isinstance(nested, dict) and nested.get("status"):
            return nested
    return None


def _money(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return f"{float(value):.2f}"


def _pct(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return f"{float(value):.1%}"


def format_research_manager_v2_block(state: dict | None) -> str:
    """Rating, fair values, and verified facts for the manager prompt.

    Empty when v2 is absent. The manager's own scale is Buy / Overweight /
    Hold / Underweight / Sell; the block maps the code rating onto that
    scale and tells the manager to repeat the code figures.
    """
    result = valuation_v2_from_state(state)
    if result is None:
        return ""
    source = (state or {}).get("source_fundamentals") if isinstance(state, dict) else None
    lines = [
        "**Valuation v2 (code rating).** These figures are computed. Use them.",
        "Do not replace the fair value, margin of safety, or rating with a conflicting number.",
        "You may disagree only by saying so in the rationale, and you still repeat the code rating.",
        "Map the code rating onto the recommendation scale as follows:",
        "Buy → Buy, Accumulate → Overweight, Hold → Hold, Trim → Underweight, Avoid → Sell.",
        f"- Status: {result.get('status')}",
    ]
    if result.get("status") == "valued":
        lines.extend([
            f"- Rating: {result.get('rating')}",
            "- Fair value per share: "
            f"bear {_money(result.get('fair_value_bear'))} / "
            f"base {_money(result.get('fair_value_base'))} / "
            f"bull {_money(result.get('fair_value_bull'))}",
            f"- Margin of safety: {_pct(result.get('margin_of_safety'))}",
            f"- Price: {_money(result.get('price'))}",
        ])
    else:
        lines.append(f"- Reason: {result.get('reason') or 'n/a'}")
    flags = [str(flag) for flag in (result.get("flags") or []) if flag]
    lines.append(f"- Flags: {', '.join(flags) if flags else 'none'}")
    if isinstance(source, dict) and source:
        from tradingagents.research.metrics import format_verified_metrics

        lines.extend(["", "**Verified facts.** Reason from this SEC/market record.", format_verified_metrics(source)])
    return "\n".join(lines)
