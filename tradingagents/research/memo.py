"""One-page memo instructions appended to the Research Manager prompt.

The Research Manager agent is unchanged aside from this extra block. The
structured fields live on ``ResearchPlan`` and render only when filled, so
older plans keep their previous markdown.
"""

from __future__ import annotations

_QUALITY_MEMO = """
**One-page research memo** — fill these structured fields in addition to the recommendation:
- Moat call: none, narrow, or wide, and the evidence that decides it.
- Fair-value range: a low and a high in the instrument's quote currency.
- Key debate: the single disagreement between the bull and the bear that decides the rating.
- Kill criteria: two or three measurable tests. Each one names a metric, a direction, and a threshold a later quarterly check can evaluate without another debate.
""".strip()

_CATALYST_MEMO = """
**Catalyst lane** (Basket 2 / FDA): this name skipped the FCF-yield hard cut. The memo must cover cash runway, the event date, and the implied odds of the event. Do not lean on FCF yield.
""".strip()

_CET1_MEMO = """
**CET1 is memo-required.** Companyfacts did not include a current Common Equity Tier 1 ratio. Cite CET1 from the 10-K or FR Y-9C. Fact check rejects a memo that omits it.
""".strip()


def _catalyst_baskets(config: dict | None) -> set[str]:
    screen = (config or {}).get("numeric_screen") or {}
    names = screen.get("catalyst_baskets") or ["basket_2", "fda"]
    return {str(name).strip().lower() for name in names}


def is_catalyst_state(state: dict | None, config: dict | None = None) -> bool:
    if not state:
        return False
    if state.get("catalyst") is True:
        return True
    basket = state.get("basket")
    if not basket:
        return False
    return str(basket).strip().lower() in _catalyst_baskets(config)


def research_memo_addon(state: dict | None, config: dict | None) -> str:
    """Prompt block for research mode. Empty when the terminal is not in research mode.

    A config with no ``terminal_mode`` key is the legacy desk and gets no
    extra instructions, so existing prompt tests stay stable if they run
    against a config that has not picked up the new defaults. The default
    config sets ``terminal_mode`` to ``research``.
    """
    mode = (config or {}).get("terminal_mode")
    if mode != "research":
        return ""
    parts = [_QUALITY_MEMO]
    if is_catalyst_state(state, config):
        parts.append(_CATALYST_MEMO)
    source = (state or {}).get("source_fundamentals") or {}
    if isinstance(source, dict) and source:
        from tradingagents.research.metrics import format_verified_metrics

        parts.append(format_verified_metrics(source))
        note = source.get("reit_affo_check")
        if note:
            parts.append(str(note))
        required = source.get("memo_required_fields") or []
        if source.get("cet1_memo_required") or "cet1" in required:
            parts.append(_CET1_MEMO)
        from tradingagents.research.sector_kpis import format_sector_kpi_prompt

        sector = format_sector_kpi_prompt(source)
        if sector:
            parts.append(sector)
    return "\n\n".join(parts)
