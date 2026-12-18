"""Code-only research cadence.

Research mode does not re-run LLM memos on a clock. The daily job only
re-prices SBC-adjusted FCF yields and flags a buy-threshold cross or a
kill criterion. A new memo is event-driven: a Holding or Candidate with
earnings or a dated catalyst on the as-of date.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from tradingagents.dataflows.sec_companyfacts import NO_FUNDAMENTALS_REASON
from tradingagents.research.metrics import load_verified_metrics
from tradingagents.research.schedules import reprice_fcf_yields
from tradingagents.research.thesis import ThesisBook
from tradingagents.research.universe import UniverseRow


def _threshold(config: dict | None) -> float:
    schedules = (config or {}).get("schedules") or {}
    daily = schedules.get("daily_code_only_reprice") or {}
    if "buy_fcf_yield_threshold" in daily:
        return float(daily["buy_fcf_yield_threshold"])
    return 0.05


def verified_metrics_provider(ticker: str) -> dict | None:
    """Daily reprice provider. Same record as the screen and the memo.

    A name with no companyfacts contributes no yield. yfinance is not called.
    """
    record = load_verified_metrics(ticker)
    if record.get("unavailable") == NO_FUNDAMENTALS_REASON:
        return {"ticker": ticker, "fcf_yield": None, "unavailable": NO_FUNDAMENTALS_REASON}
    return record


def daily_code_reprice(
    positions: Iterable[dict],
    provider: Callable[[str], dict | None],
    *,
    config: dict | None = None,
    book: ThesisBook | None = None,
    metrics_by_ticker: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Reprice FCF yields and flag threshold crosses and kill criteria.

    No model is called. ``buy_threshold_flags`` are names whose yield moved
    from below ``buy_fcf_yield_threshold`` to at or above it.
    """
    threshold = _threshold(config)
    repriced = reprice_fcf_yields(positions, provider)
    flags = []
    for row in repriced:
        previous = row["previous_fcf_yield"]
        current = row["fcf_yield"]
        if previous is None or current is None:
            continue
        if float(previous) < threshold <= float(current):
            flags.append({
                **row,
                "flag": "buy_threshold",
                "buy_fcf_yield_threshold": threshold,
            })
    kills = book.quarterly_kill_check(metrics_by_ticker or {}) if book is not None else []
    return {
        "schedule": "daily_code_only_reprice",
        "use_llm": False,
        "buy_fcf_yield_threshold": threshold,
        "fcf_yields": repriced,
        "buy_threshold_flags": flags,
        "kill_criteria": kills,
    }


def _status_kind(status: str) -> str:
    text = status.strip().lower()
    if text == "holding":
        return "holding"
    if text == "candidate":
        return "candidate"
    return text


def event_driven_memo_tickers(
    rows: Iterable[UniverseRow],
    *,
    as_of: str,
    earnings: dict[str, str] | None = None,
    catalysts: Iterable[dict] | None = None,
) -> list[str]:
    """Holdings and Candidates that report earnings or have a catalyst today.

    Other statuses, including Basket 2 names that are not also marked
    Holding or Candidate, do not get a memo from the clock. Research mode
    does not run this twice a day.
    """
    earnings = {key.upper(): value for key, value in (earnings or {}).items()}
    catalyst_today = {
        str(item.get("ticker", "")).upper()
        for item in (catalysts or [])
        if item.get("event_date") == as_of or item.get("date") == as_of
    }
    due = []
    for row in rows:
        kind = _status_kind(row.status)
        if kind not in {"holding", "candidate"}:
            continue
        if earnings.get(row.ticker) == as_of or row.ticker in catalyst_today:
            due.append(row.ticker)
    return due
