"""Batch portfolio manager.

Compares the surviving memos from one research run (one batch, not one
ticker) and emits a ranked buy list. Constraints, all configurable:

* at most ``max_names_per_cluster`` names from the same cluster (default 2)
* drop a lower-ranked name whose absolute correlation with a selected name
  is at least ``correlation_cap`` (default 0.8)
* speculative names are a sleeve: after quality names are placed, a
  speculative name is added only while it keeps the speculative share of
  the buy list at or under ``speculative_sleeve_cap``

This is deterministic code. The per-ticker Portfolio Manager LLM node is a
separate agent and is not called here.
"""

from __future__ import annotations

from typing import Any

RATING_SCORE = {
    "Buy": 5.0,
    "Overweight": 4.0,
    "Hold": 2.0,
    "Underweight": 1.0,
    "Sell": 0.0,
}

def _pm_config(config: dict | None) -> dict:
    base = {
        "enabled": True,
        "max_names_per_cluster": 2,
        "correlation_cap": 0.8,
        "speculative_sleeve_cap": 0.25,
        "min_rating": "Overweight",
    }
    incoming = (config or {}).get("batch_pm") or {}
    base.update(incoming)
    return base


def _min_score(min_rating: str) -> float:
    return RATING_SCORE.get(min_rating, RATING_SCORE["Overweight"])


def memo_score(memo: dict) -> float:
    if isinstance(memo.get("score"), (int, float)) and not isinstance(memo.get("score"), bool):
        return float(memo["score"])
    return RATING_SCORE.get(str(memo.get("rating", "")), 0.0)


def fcf_yield_rank(memo: dict) -> float:
    """FCF yield is a ranking key only. It never removes a name."""
    value = memo.get("fcf_yield")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float("-inf")
    return float(value)


def _correlation(matrix: dict | None, left: str, right: str) -> float:
    if not matrix:
        return 0.0
    if "tickers" in matrix and "matrix" in matrix:
        tickers = list(matrix["tickers"])
        grid = matrix["matrix"]
        try:
            i = tickers.index(left)
            j = tickers.index(right)
        except ValueError:
            return 0.0
        value = grid[i][j]
        return abs(float(value)) if value is not None else 0.0
    row = matrix.get(left) or matrix.get(left.upper()) or {}
    if isinstance(row, dict):
        value = row.get(right, row.get(right.upper(), 0.0))
        return abs(float(value or 0.0))
    return 0.0


def _cluster_block(memo: dict, selected: list[dict], limit: int) -> str | None:
    cluster = str(memo.get("cluster") or "unclustered")
    count = sum(1 for row in selected if str(row.get("cluster") or "unclustered") == cluster)
    if count >= limit:
        return f"cluster {cluster} already has {count} name(s) (max {limit})"
    return None


def _correlation_block(memo: dict, selected: list[dict], matrix: dict | None, cap: float) -> str | None:
    ticker = str(memo.get("ticker", "")).upper()
    for row in selected:
        other = str(row.get("ticker", "")).upper()
        rho = _correlation(matrix, ticker, other)
        if rho >= cap:
            return f"correlation {rho:.2f} with {other} meets the {cap:.2f} cap"
    return None


def _accept(memo: dict, selected: list[dict], *, cuts: dict, matrix: dict | None) -> str | None:
    reason = _cluster_block(memo, selected, int(cuts["max_names_per_cluster"]))
    if reason:
        return reason
    return _correlation_block(memo, selected, matrix, float(cuts["correlation_cap"]))


def rank_buy_list(
    memos: list[dict],
    *,
    correlation: dict | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    """Return ``buy_list`` (best first) and ``dropped`` with reasons.

    Quality names are placed first, higher SBC-adjusted FCF yield first
    when ratings tie. Yield does not drop a name. Speculative names are
    then considered in that order and rejected when adding one would push
    the speculative share of the list above ``speculative_sleeve_cap``.
    """
    cuts = _pm_config(config)
    floor = _min_score(str(cuts["min_rating"]))
    ordered = sorted(
        memos,
        key=lambda memo: (
            -memo_score(memo),
            -fcf_yield_rank(memo),
            str(memo.get("ticker", "")),
        ),
    )

    selected: list[dict] = []
    dropped: list[dict] = []
    speculative_queue: list[dict] = []

    for memo in ordered:
        ticker = str(memo.get("ticker", "")).upper()
        scored = dict(memo)
        scored["ticker"] = ticker
        scored["score"] = memo_score(memo)
        if scored["score"] < floor:
            dropped.append({**scored, "drop_reason": f"rating below {cuts['min_rating']}"})
            continue
        if scored.get("speculative"):
            speculative_queue.append(scored)
            continue
        reason = _accept(scored, selected, cuts=cuts, matrix=correlation)
        if reason:
            dropped.append({**scored, "drop_reason": reason})
            continue
        selected.append(scored)

    sleeve_cap = float(cuts["speculative_sleeve_cap"])
    for memo in speculative_queue:
        reason = _accept(memo, selected, cuts=cuts, matrix=correlation)
        if reason:
            dropped.append({**memo, "drop_reason": reason})
            continue
        spec_count = sum(1 for row in selected if row.get("speculative"))
        projected = (spec_count + 1) / (len(selected) + 1)
        if projected > sleeve_cap + 1e-12:
            dropped.append({
                **memo,
                "drop_reason": (
                    f"speculative sleeve {projected:.2f} would exceed cap {sleeve_cap:.2f}"
                ),
            })
            continue
        selected.append(memo)

    buy_list = []
    for rank, row in enumerate(selected, start=1):
        buy_list.append({
            "rank": rank,
            "ticker": row["ticker"],
            "rating": row.get("rating"),
            "score": row.get("score"),
            "cluster": row.get("cluster") or "unclustered",
            "speculative": bool(row.get("speculative")),
            "fcf_yield": None if fcf_yield_rank(row) == float("-inf") else fcf_yield_rank(row),
            "tab": row.get("tab"),
            "status": row.get("status"),
            "basket": row.get("basket"),
        })
    return {
        "buy_list": buy_list,
        "dropped": dropped,
        "constraints": {
            "max_names_per_cluster": int(cuts["max_names_per_cluster"]),
            "correlation_cap": float(cuts["correlation_cap"]),
            "speculative_sleeve_cap": sleeve_cap,
            "min_rating": cuts["min_rating"],
        },
    }
