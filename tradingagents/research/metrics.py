"""One verified metric record per ticker.

SEC EDGAR companyfacts supply the fundamentals. EODHD supplies the prior
close only, and only from the EOD endpoint. The screen, the daily reprice,
fact check, and the research memo tools all read this record. yfinance is
not called.
"""

from __future__ import annotations

import time
from typing import Any

from tradingagents.dataflows.eodhd import fetch_prior_close
from tradingagents.dataflows.sec_companyfacts import (
    NO_FUNDAMENTALS_REASON,
    fetch_companyfacts,
    parse_companyfacts,
    sec_lookup_symbol,
)
from tradingagents.dataflows.sec_edgar import SECEdgarUnavailableError

_CACHE: dict[str, dict[str, Any]] = {}


def clear_verified_metrics_cache() -> None:
    _CACHE.clear()


def remember_verified_metrics(ticker: str, record: dict[str, Any]) -> dict[str, Any]:
    """Store a record so a later lookup returns the same object."""
    key = (ticker or "").strip().upper()
    stored = dict(record)
    stored.setdefault("ticker", key)
    _CACHE[key] = stored
    return stored


def format_verified_metrics(record: dict[str, Any]) -> str:
    """Text form of the record. Memo tools return this instead of yfinance."""
    if record.get("unavailable") == NO_FUNDAMENTALS_REASON:
        return NO_FUNDAMENTALS_REASON
    lines = [
        "Verified metric record. Source: SEC EDGAR companyfacts and EODHD EOD prior close.",
        "Do not replace these figures with another fundamentals vendor.",
    ]
    for key in (
        "prior_close",
        "diluted_shares",
        "market_cap",
        "operating_cash_flow",
        "capex",
        "stock_based_compensation",
        "sbc_adjusted_fcf",
        "fcf_conversion",
        "fcf_yield",
        "roic",
        "net_debt_to_ebitda",
        "net_income",
        "roe",
        "rotce",
        "price_to_tangible_book",
        "eps",
        "eps_growth",
        "rate_base_growth",
        "ffo_proxy",
        "ffo_proxy_yield",
        "ffo_per_share_growth_3y",
        "ocf_to_dividends",
        "ebitda",
    ):
        if key in record and record[key] is not None:
            origin = (record.get("sources") or {}).get(key)
            suffix = f" source={origin}" if origin else ""
            lines.append(f"{key}: {record[key]}{suffix}")
    note = record.get("reit_affo_check")
    if note:
        lines.append(str(note))
    return "\n".join(lines)


def load_verified_metrics(
    ticker: str,
    *,
    facts: dict | None = None,
    prior_close: float | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Return the shared record for ``ticker``.

    Pass ``facts`` and ``prior_close`` in tests to skip the network. A foreign
    listing or a symbol with no companyfacts returns ``unavailable`` set to
    ``no fundamentals source`` and does not call EODHD fundamentals or yfinance.
    """
    key = (ticker or "").strip().upper()
    if use_cache and facts is None and prior_close is None and key in _CACHE:
        return _CACHE[key]

    timings = {"companyfacts_s": 0.0, "eod_s": 0.0}
    if sec_lookup_symbol(key) is None:
        record = {
            "ticker": key,
            "unavailable": NO_FUNDAMENTALS_REASON,
            "source": "sec_edgar_companyfacts",
            "timings": timings,
        }
        if use_cache:
            _CACHE[key] = record
        return record

    started = time.perf_counter()
    try:
        document = facts if facts is not None else fetch_companyfacts(key)
    except SECEdgarUnavailableError as exc:
        timings["companyfacts_s"] = time.perf_counter() - started
        if NO_FUNDAMENTALS_REASON not in str(exc):
            raise
        record = {
            "ticker": key,
            "unavailable": NO_FUNDAMENTALS_REASON,
            "source": "sec_edgar_companyfacts",
            "timings": timings,
        }
        if use_cache:
            _CACHE[key] = record
        return record
    timings["companyfacts_s"] = time.perf_counter() - started

    price = prior_close
    if price is None:
        priced = time.perf_counter()
        price = fetch_prior_close(key)
        timings["eod_s"] = time.perf_counter() - priced

    record = parse_companyfacts(document, prior_close=price)
    record["ticker"] = key
    record["timings"] = timings
    if record.get("unavailable") == NO_FUNDAMENTALS_REASON:
        if use_cache:
            _CACHE[key] = record
        return record
    record["price_source"] = "eodhd_eod" if price is not None else "eodhd_eod_unavailable"
    if use_cache:
        _CACHE[key] = record
    return record
