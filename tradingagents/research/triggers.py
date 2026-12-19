"""Mid-week Tier 2 triggers. Evaluation is code-only and makes no LLM call.

A ticker is promoted to a mid-week Tier 2 run when at least one of these
fires:

* a new 10-K or 10-Q since the prior run or the last processed filing
* a price drop of at least 10% from the prior week
* a Basket 2 catalyst date within 7 days

When none fire, the runner returns immediately with ``llm_calls: 0``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from typing import Any

PERIODIC_FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A"})
BASKET_2_IDS = frozenset({"2", "basket 2", "basket_2", "fda"})
PRICE_DROP_PCT = 0.10
CATALYST_WINDOW_DAYS = 7
TRIGGER_NEW_FILING = "new_10k_or_10q"
TRIGGER_PRICE_DROP = "price_drop_10pct"
TRIGGER_BASKET2_CATALYST = "basket2_catalyst_7d"


def _parse_day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _upper_map(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    return {str(key).upper(): value for key, value in (raw or {}).items()}


def is_basket_2(basket: Any = None, status: Any = None) -> bool:
    """Universe Basket 2 / FDA / speculative status."""
    basket_key = str(basket or "").strip().lower().replace("_", " ")
    status_key = str(status or "").strip().lower().replace("_", " ")
    if basket_key in {"2", "basket 2", "fda"}:
        return True
    return status_key == "basket 2"


def _form_name(value: Any) -> str:
    return str(value or "").strip().upper()


def _filing_from_mapping(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    form = _form_name(raw.get("form") or raw.get("annual_form") or raw.get("filing_form"))
    if form not in PERIODIC_FORMS:
        return None
    filed = _parse_day(
        raw.get("filed")
        or raw.get("filing_date")
        or raw.get("filed_date")
        or raw.get("date")
    )
    period = str(
        raw.get("period")
        or raw.get("period_end")
        or raw.get("filing_period")
        or raw.get("end")
        or ""
    )[:10]
    accession = str(raw.get("accession") or raw.get("accession_number") or "").replace("-", "")
    return {
        "form": form,
        "filed": filed.isoformat() if filed else None,
        "period": period or None,
        "accession": accession or None,
    }


def latest_periodic_filing(record: Any) -> dict[str, Any] | None:
    """Newest 10-K or 10-Q on a filing record, metrics row, or filing list."""
    if record is None:
        return None
    if isinstance(record, list):
        found = [item for item in (_filing_from_mapping(row) for row in record) if item]
        return _newest_filing(found)
    if not isinstance(record, dict):
        return None
    nested = record.get("filings") or record.get("latest_filings")
    if isinstance(nested, list):
        picked = latest_periodic_filing(nested)
        if picked:
            return picked
    for key in ("latest_filing", "filing", "last_filing"):
        picked = _filing_from_mapping(record.get(key))
        if picked:
            return picked
    return _filing_from_mapping(record)


def _newest_filing(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None

    def sort_key(row: dict[str, Any]) -> tuple[str, str, str]:
        return (row.get("filed") or "", row.get("period") or "", row.get("accession") or "")

    return max(rows, key=sort_key)


def _same_filing(current: dict[str, Any], prior: dict[str, Any]) -> bool:
    if current.get("accession") and prior.get("accession"):
        return current["accession"] == prior["accession"]
    return (
        current.get("form") == prior.get("form")
        and current.get("filed") == prior.get("filed")
        and current.get("period") == prior.get("period")
    )


def new_periodic_filing(
    current: Any,
    prior: Any = None,
    *,
    last_run: date | str | None = None,
) -> dict[str, Any] | None:
    """Return the current 10-K/10-Q when it is new versus the prior run."""
    latest = latest_periodic_filing(current)
    if latest is None:
        return None
    previous = latest_periodic_filing(prior)
    filed = _parse_day(latest.get("filed"))
    run_day = _parse_day(last_run)
    if previous is not None and _same_filing(latest, previous):
        return None
    if previous is not None:
        return latest
    if run_day is not None and filed is not None:
        return latest if filed > run_day else None
    if run_day is not None and filed is None:
        return latest
    return None


def price_drop_from_prior_week(
    current: Any,
    prior_week: Any,
    *,
    threshold: float = PRICE_DROP_PCT,
) -> float | None:
    """Drop fraction when ``current`` is at least ``threshold`` below last week."""
    now = _num(current)
    then = _num(prior_week)
    if now is None or then in (None, 0):
        return None
    drop = (float(then) - now) / abs(float(then))
    if drop >= threshold:
        return drop
    return None


def _catalyst_dates(
    ticker: str,
    metrics: dict[str, Any] | None,
    catalysts: Iterable[dict] | None,
) -> list[date]:
    dates: list[date] = []
    row = metrics or {}
    for key in ("event_date", "catalyst_date", "date", "earnings_date"):
        parsed = _parse_day(row.get(key))
        if parsed:
            dates.append(parsed)
    for item in catalysts or []:
        if str(item.get("ticker") or "").upper() != ticker:
            continue
        parsed = _parse_day(item.get("event_date") or item.get("catalyst_date") or item.get("date"))
        if parsed:
            dates.append(parsed)
    return dates


def basket2_catalyst_within(
    ticker: str,
    *,
    as_of: date | str,
    basket: Any = None,
    status: Any = None,
    metrics: dict[str, Any] | None = None,
    catalysts: Iterable[dict] | None = None,
    window_days: int = CATALYST_WINDOW_DAYS,
) -> date | None:
    """Catalyst date when a Basket 2 name has an event inside ``window_days``."""
    if not is_basket_2(basket, status):
        return None
    day = _parse_day(as_of) or date.today()
    for event_day in _catalyst_dates(ticker, metrics, catalysts):
        gap = (event_day - day).days
        if 0 <= gap <= window_days:
            return event_day
    return None


def _universe_index(rows: Iterable[Any] | None) -> dict[str, Any]:
    index = {}
    for row in rows or []:
        ticker = str(getattr(row, "ticker", None) or (row.get("ticker") if isinstance(row, dict) else "")).upper()
        if ticker:
            index[ticker] = row
    return index


def _row_basket(row: Any) -> tuple[Any, Any]:
    if row is None:
        return None, None
    if isinstance(row, dict):
        return row.get("basket"), row.get("status")
    return getattr(row, "basket", None), getattr(row, "status", None)


def evaluate_midweek_tier2_triggers(
    tickers: Iterable[str],
    *,
    as_of: date | str,
    filings: Mapping[str, Any] | None = None,
    prior_filings: Mapping[str, Any] | None = None,
    last_run: date | str | None = None,
    prices: Mapping[str, Any] | None = None,
    prior_week_prices: Mapping[str, Any] | None = None,
    baskets: Mapping[str, Any] | None = None,
    statuses: Mapping[str, Any] | None = None,
    metrics: Mapping[str, dict] | None = None,
    catalysts: Iterable[dict] | None = None,
    universe_rows: Iterable[Any] | None = None,
    price_drop_pct: float = PRICE_DROP_PCT,
    catalyst_window_days: int = CATALYST_WINDOW_DAYS,
) -> list[dict[str, Any]]:
    """Tickers that match at least one mid-week Tier 2 trigger.

    Missing filings, prices, or catalyst dates skip that trigger. They do
    not raise. The result is empty when nothing fires.
    """
    day = _parse_day(as_of) or date.today()
    filing_map = _upper_map(filings)
    prior_map = _upper_map(prior_filings)
    price_map = _upper_map(prices)
    prior_price_map = _upper_map(prior_week_prices)
    basket_map = _upper_map(baskets)
    status_map = _upper_map(statuses)
    metrics_map = _upper_map(metrics)
    universe = _universe_index(universe_rows)
    triggered = []
    for raw_ticker in tickers:
        ticker = str(raw_ticker).strip().upper()
        if not ticker:
            continue
        reasons: list[str] = []
        detail: dict[str, Any] = {"ticker": ticker, "reasons": reasons}
        metric_row = metrics_map.get(ticker) if isinstance(metrics_map.get(ticker), dict) else {}
        filing_src = filing_map.get(ticker, metric_row)
        new_filing = new_periodic_filing(
            filing_src,
            prior_map.get(ticker),
            last_run=last_run,
        )
        if new_filing:
            reasons.append(TRIGGER_NEW_FILING)
            detail["filing"] = new_filing
        current_price = price_map.get(ticker)
        if current_price is None:
            current_price = (metric_row or {}).get("prior_close") or (metric_row or {}).get("price")
        prior_price = prior_price_map.get(ticker)
        if prior_price is None:
            prior_price = (metric_row or {}).get("prior_week_close") or (metric_row or {}).get("prior_week_price")
        drop = price_drop_from_prior_week(current_price, prior_price, threshold=price_drop_pct)
        if drop is not None:
            reasons.append(TRIGGER_PRICE_DROP)
            detail["price_drop"] = drop
            detail["price"] = _num(current_price)
            detail["prior_week_price"] = _num(prior_price)
        uni = universe.get(ticker)
        basket = basket_map.get(ticker)
        status = status_map.get(ticker)
        if basket is None or status is None:
            uni_basket, uni_status = _row_basket(uni)
            basket = basket if basket is not None else uni_basket
            status = status if status is not None else uni_status
        if basket is None:
            basket = (metric_row or {}).get("basket")
        catalyst_day = basket2_catalyst_within(
            ticker,
            as_of=day,
            basket=basket,
            status=status,
            metrics=metric_row,
            catalysts=catalysts,
            window_days=catalyst_window_days,
        )
        if catalyst_day is not None:
            reasons.append(TRIGGER_BASKET2_CATALYST)
            detail["catalyst_date"] = catalyst_day.isoformat()
        if reasons:
            triggered.append(detail)
    triggered.sort(key=lambda row: row["ticker"])
    return triggered


def run_midweek_tier2(
    tickers: Iterable[str],
    *,
    as_of: date | str,
    filings: Mapping[str, Any] | None = None,
    prior_filings: Mapping[str, Any] | None = None,
    last_run: date | str | None = None,
    prices: Mapping[str, Any] | None = None,
    prior_week_prices: Mapping[str, Any] | None = None,
    baskets: Mapping[str, Any] | None = None,
    statuses: Mapping[str, Any] | None = None,
    metrics: Mapping[str, dict] | None = None,
    catalysts: Iterable[dict] | None = None,
    universe_rows: Iterable[Any] | None = None,
    flash_fn: Callable[[dict], Any] | None = None,
    tier2_fn: Callable[[dict], Any] | None = None,
    config: dict | None = None,
    price_drop_pct: float | None = None,
    catalyst_window_days: int | None = None,
) -> dict[str, Any]:
    """Evaluate triggers and send only matching tickers to Tier 2.

    ``flash_fn`` and ``tier2_fn`` are the LLM hooks. Neither is called when
    no ticker triggers, so a quiet mid-week run makes zero model calls.
    """
    block = ((config or {}).get("schedules") or {}).get("midweek_tier2_triggers") or {}
    drop = PRICE_DROP_PCT if price_drop_pct is None else float(price_drop_pct)
    if price_drop_pct is None and "price_drop_pct" in block:
        drop = float(block["price_drop_pct"])
    window = CATALYST_WINDOW_DAYS if catalyst_window_days is None else int(catalyst_window_days)
    if catalyst_window_days is None and "catalyst_window_days" in block:
        window = int(block["catalyst_window_days"])
    triggered = evaluate_midweek_tier2_triggers(
        tickers,
        as_of=as_of,
        filings=filings,
        prior_filings=prior_filings,
        last_run=last_run,
        prices=prices,
        prior_week_prices=prior_week_prices,
        baskets=baskets,
        statuses=statuses,
        metrics=metrics,
        catalysts=catalysts,
        universe_rows=universe_rows,
        price_drop_pct=drop,
        catalyst_window_days=window,
    )
    names = [row["ticker"] for row in triggered]
    llm_calls = 0
    if not names:
        return {
            "schedule": "midweek_tier2_triggers",
            "as_of": str(_parse_day(as_of) or as_of),
            "triggered": [],
            "tier2": [],
            "tickers": [],
            "llm_calls": 0,
            "use_llm": False,
        }
    promotions = [
        {"ticker": row["ticker"], "reasons": list(row["reasons"]), "trigger": row}
        for row in triggered
    ]
    if flash_fn is not None:
        for item in promotions:
            flash_fn(item)
            llm_calls += 1
    if tier2_fn is not None:
        for item in promotions:
            tier2_fn(item)
            llm_calls += 1
    return {
        "schedule": "midweek_tier2_triggers",
        "as_of": str(_parse_day(as_of) or as_of),
        "triggered": triggered,
        "tier2": promotions,
        "tickers": names,
        "llm_calls": llm_calls,
        "use_llm": llm_calls > 0,
    }
