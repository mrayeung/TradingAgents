"""Execution handoff after the ranked buy list.

Order is fixed:

1. Size the book and apply pre-trade risk plus book caps (code).
2. Stop at the user approval gate.
3. Split each approved name into tranches. Each tranche is tied to a dated
   catalyst from the memo. There is no price level and no "buy now vs wait"
   trigger. The Market Technician module stays in the tree and is not called
   from this handoff.
4. IBKR approve-then-send. Orders are staged until a second send approval.
   This repository does not open a broker session; ``ibkr_status`` is the
   handoff record a gateway can consume.
"""

from __future__ import annotations

from typing import Any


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
            "catalysts": list(row.get("catalysts") or []),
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


def _dated_catalysts(raw: list | None) -> list[dict[str, Any]]:
    dated = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        when = item.get("date") or item.get("catalyst_date")
        if not when:
            continue
        dated.append({
            "date": str(when),
            "name": item.get("name") or item.get("catalyst") or "",
            "share": item.get("share"),
        })
    return dated


def apply_catalyst_tranches(
    gated: dict[str, Any],
    catalysts: dict[str, list] | None = None,
) -> dict[str, Any]:
    """Split each user-approved order into one tranche per dated catalyst.

    ``catalysts`` maps ticker → a list of ``{"date", "name", "share"}`` from
    the memo. Shares are renormalized. Equal shares are used when a catalyst
    has no share. An approved name with no dated catalyst is blocked. Orders
    that are not yet approved pass through unchanged. Price levels are not
    read.
    """
    by_ticker = {str(key).upper(): value for key, value in (catalysts or {}).items()}
    orders: list[dict[str, Any]] = []
    blocked = list(gated.get("blocked") or [])
    tranche_rows: list[dict[str, Any]] = []

    for order in gated.get("orders") or []:
        row = dict(order)
        if row.get("status") != "user_approved":
            orders.append(row)
            continue
        ticker = str(row.get("ticker", "")).upper()
        dated = _dated_catalysts(by_ticker.get(ticker) or row.get("catalysts"))
        if not dated:
            row["status"] = "blocked"
            row["risk"] = list(row.get("risk") or []) + ["no dated catalyst for a tranche"]
            blocked.append(row)
            continue
        explicit = [item["share"] for item in dated]
        if all(isinstance(share, (int, float)) and not isinstance(share, bool) for share in explicit):
            total = float(sum(explicit)) or 1.0
            shares = [float(share) / total for share in explicit]
        else:
            shares = [1.0 / len(dated)] * len(dated)
        parent_weight = float(row.get("weight") or 0.0)
        for item, share in zip(dated, shares, strict=False):
            tranche = dict(row)
            weight = round(parent_weight * share, 6)
            tranche["weight"] = weight
            tranche["tranche"] = {
                "catalyst_date": item["date"],
                "catalyst": item["name"],
                "share": round(share, 6),
                "weight": weight,
            }
            orders.append(tranche)
            tranche_rows.append({
                "ticker": ticker,
                "catalyst_date": item["date"],
                "catalyst": item["name"],
                "share": round(share, 6),
                "weight": weight,
            })
    return {**gated, "orders": orders, "blocked": blocked, "tranches": tranche_rows}


def ibkr_approve_then_send(
    timed: dict[str, Any],
    *,
    send: bool,
    config: dict | None = None,
) -> dict[str, Any]:
    """Stage IBKR orders. Transmit only when ``send`` is true.

    User approval and send approval are separate. An approved tranche stays
    ``staged_pending_send_approval`` until ``send``. Nothing in this function
    contacts Interactive Brokers, and nothing waits on a price level.
    """
    require_send = bool(_execution_config(config).get("ibkr_approve_then_send", True))
    orders = []
    for order in timed.get("orders") or []:
        row = dict(order)
        ready = row.get("status") == "user_approved" and bool(row.get("tranche"))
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
    catalysts: dict[str, list] | None = None,
    user_approved: bool = False,
    send: bool = False,
    config: dict | None = None,
) -> dict[str, Any]:
    """Sizing → approval gate → catalyst tranches → IBKR stage/send."""
    if not bool(_execution_config(config).get("enabled", True)):
        return {"executed": False, "reason": "disabled", "orders": []}
    sized = size_and_risk(buy_list, cash_target=cash_target, config=config)
    gated = apply_approval_gate(sized, approved=user_approved, config=config)
    tranched = apply_catalyst_tranches(gated, catalysts)
    sent = ibkr_approve_then_send(tranched, send=send, config=config)
    sent["executed"] = True
    return sent
