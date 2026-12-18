"""Execution handoff after the ranked buy list.

Order is fixed:

1. Size the book and apply pre-trade risk plus book caps (code).
2. Stop at the user approval gate.
3. Market Technician decides entry timing only: buy now, or wait for a level.
   The technician *agent* stays in ``agents/analysts/market_technician.py``.
   This step is the deterministic timing rule the handoff runs when the
   agent flag is on. It does not call an LLM.
4. IBKR approve-then-send. Orders are staged until a second send approval.
   This repository does not open a broker session; ``ibkr_status`` is the
   handoff record a gateway can consume.
"""

from __future__ import annotations

from typing import Any

from tradingagents.research.flags import agent_enabled


def _execution_config(config: dict | None) -> dict:
    base = {
        "enabled": True,
        "require_user_approval": True,
        "ibkr_approve_then_send": True,
        "max_name_weight": 0.08,
        "max_names": 15,
        "include_technician_in_research_graph": False,
    }
    incoming = (config or {}).get("execution") or {}
    base.update(incoming)
    return base


def size_and_risk(
    buy_list: list[dict],
    *,
    cash_target: float,
    config: dict | None = None,
) -> dict[str, Any]:
    """Equal-weight the investable sleeve, then cap each name.

    Investable weight is ``1 - cash_target``. A name above
    ``max_name_weight`` is cut back and the leftover stays in cash.
    Pre-trade risk rejects a non-positive weight, a name that is not on
    the buy list, and a book that would spend the cash floor.
    """
    cuts = _execution_config(config)
    names = list(buy_list)[: int(cuts["max_names"])]
    cash_floor = max(0.0, min(1.0, float(cash_target)))
    investable = max(0.0, 1.0 - cash_floor)
    cap = float(cuts["max_name_weight"])
    raw = investable / len(names) if names else 0.0
    weight = min(raw, cap) if names else 0.0

    orders: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for row in names:
        ticker = str(row.get("ticker", "")).upper()
        reasons: list[str] = []
        if not ticker:
            reasons.append("missing ticker")
        if weight <= 0:
            reasons.append("non-positive weight")
        if row.get("rank") is None and row.get("rating") is None:
            reasons.append("not on the ranked buy list")
        order = {
            "ticker": ticker,
            "weight": round(weight, 6),
            "rating": row.get("rating"),
            "cluster": row.get("cluster"),
            "speculative": bool(row.get("speculative")),
            "status": "blocked" if reasons else "sized",
            "risk": reasons,
        }
        (blocked if reasons else orders).append(order)

    spent = round(sum(order["weight"] for order in orders), 6)
    if spent > investable + 1e-9:
        for order in orders:
            order["status"] = "blocked"
            order["risk"] = list(order["risk"]) + ["book would breach the cash floor"]
        blocked.extend(orders)
        orders = []
        spent = 0.0

    return {
        "orders": orders,
        "blocked": blocked,
        "cash_target": cash_floor,
        "investable": round(investable, 6),
        "deployed": spent,
        "residual_cash": round(1.0 - spent, 6),
        "max_name_weight": cap,
    }


def apply_approval_gate(
    sized: dict[str, Any],
    *,
    approved: bool,
    config: dict | None = None,
) -> dict[str, Any]:
    """Hold every sized order until the user approves the batch."""
    require = bool(_execution_config(config).get("require_user_approval", True))
    orders = []
    for order in sized.get("orders") or []:
        row = dict(order)
        if require and not approved:
            row["status"] = "pending_user_approval"
            row["transmit"] = False
        else:
            row["status"] = "user_approved"
            row["transmit"] = False
        orders.append(row)
    return {**sized, "orders": orders, "user_approved": bool(approved) or not require}


def time_entry(price: float, entry_level: float) -> dict[str, Any]:
    """Buy now when the market is at or through the level; otherwise wait.

    The level is the technician's entry. This is timing only — it does not
    change the research memo or the buy-list membership.
    """
    decision = "buy_now" if price <= entry_level else "wait_for_level"
    return {
        "decision": decision,
        "price": float(price),
        "level": float(entry_level),
    }


def apply_entry_timing(
    gated: dict[str, Any],
    levels: dict[str, dict[str, float]],
    *,
    config: dict | None = None,
) -> dict[str, Any]:
    """Attach a timing decision to each user-approved order.

    ``levels`` maps ticker → ``{"price": ..., "entry_level": ...}``.
    When ``agents.market_technician`` is off, orders are not timed and the
    step is reported as bypassed. The technician module is not imported
    and not deleted.
    """
    if not agent_enabled(config, "market_technician"):
        return {
            **gated,
            "timing": [],
            "technician": {"executed": False, "reason": "disabled"},
        }
    timing = []
    orders = []
    for order in gated.get("orders") or []:
        row = dict(order)
        if row.get("status") != "user_approved":
            orders.append(row)
            continue
        quote = levels.get(row["ticker"]) or levels.get(row["ticker"].upper()) or {}
        price = quote.get("price")
        level = quote.get("entry_level", price)
        if price is None or level is None:
            decision = {
                "decision": "wait_for_level",
                "price": price,
                "level": level,
                "reason": "no quote",
            }
        else:
            decision = time_entry(float(price), float(level))
        row["timing"] = decision
        if decision["decision"] != "buy_now":
            row["status"] = "wait_for_level"
        orders.append(row)
        timing.append({"ticker": row["ticker"], **decision})
    return {**gated, "orders": orders, "timing": timing, "technician": {"executed": True}}


def ibkr_approve_then_send(
    timed: dict[str, Any],
    *,
    send: bool,
    config: dict | None = None,
) -> dict[str, Any]:
    """Stage IBKR orders. Transmit only when ``send`` is true.

    User approval and send approval are separate. A ``buy_now`` order that
    the user approved stays ``staged_pending_send_approval`` until ``send``.
    Nothing in this function contacts Interactive Brokers.
    """
    require_send = bool(_execution_config(config).get("ibkr_approve_then_send", True))
    orders = []
    for order in timed.get("orders") or []:
        row = dict(order)
        ready = row.get("status") == "user_approved" and (
            row.get("timing", {}).get("decision", "buy_now") == "buy_now"
        )
        if not ready:
            row["ibkr_status"] = "not_sent"
            row["transmit"] = False
        elif require_send and not send:
            row["ibkr_status"] = "staged_pending_send_approval"
            row["transmit"] = False
        else:
            row["ibkr_status"] = "sent"
            row["transmit"] = True
        orders.append(row)
    return {**timed, "orders": orders, "send_approved": bool(send)}


def run_handoff(
    buy_list: list[dict],
    *,
    cash_target: float,
    levels: dict[str, dict[str, float]] | None = None,
    user_approved: bool = False,
    send: bool = False,
    config: dict | None = None,
) -> dict[str, Any]:
    """Sizing → approval gate → technician timing → IBKR stage/send."""
    if not bool(_execution_config(config).get("enabled", True)):
        return {"executed": False, "reason": "disabled", "orders": []}
    sized = size_and_risk(buy_list, cash_target=cash_target, config=config)
    gated = apply_approval_gate(sized, approved=user_approved, config=config)
    timed = apply_entry_timing(gated, levels or {}, config=config)
    sent = ibkr_approve_then_send(timed, send=send, config=config)
    sent["executed"] = True
    return sent
