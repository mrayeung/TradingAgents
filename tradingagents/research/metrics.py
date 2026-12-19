"""One verified metric record per ticker.

SEC EDGAR companyfacts supply the fundamentals. EODHD supplies the prior
close only, and only from the EOD endpoint. The screen, the daily reprice,
fact check, and the research memo tools all read this record. yfinance is
not called.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any

from tradingagents.dataflows.eodhd import fetch_eod_bar, fetch_fx_to_usd
from tradingagents.dataflows.sec_companyfacts import (
    NO_FUNDAMENTALS_REASON,
    apply_debt_policy,
    fetch_companyfacts,
    parse_companyfacts,
    sec_lookup_symbol,
)
from tradingagents.dataflows.sec_edgar import SECEdgarUnavailableError

_CACHE: dict[str, dict[str, Any]] = {}
_UNIVERSE_INDEX: dict[str, Any] | None = None


def _universe_index() -> dict[str, Any]:
    """One read of config/universe.csv for the process."""
    global _UNIVERSE_INDEX
    if _UNIVERSE_INDEX is None:
        from tradingagents.research.universe import load_universe

        try:
            _UNIVERSE_INDEX = {row.ticker: row for row in load_universe()}
        except (FileNotFoundError, ValueError):
            _UNIVERSE_INDEX = {}
    return _UNIVERSE_INDEX


def _operating_leases_for_ticker(ticker: str) -> bool:
    from tradingagents.research.universe import include_operating_leases_for

    symbol = (ticker or "").strip().upper()
    row = _universe_index().get(symbol)
    if row is None:
        return include_operating_leases_for(symbol, "", "")
    return include_operating_leases_for(row.ticker, row.tab, row.cluster)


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
        "shares_outstanding",
        "classes_summed",
        "market_cap",
        "provider_market_cap",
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
        "cet1",
        "total_debt",
        "interest_expense",
        "implied_interest_rate",
        "eps",
        "eps_growth",
        "rate_base_growth",
        "ffo_proxy",
        "ffo_proxy_yield",
        "ffo_per_share_growth_3y",
        "ffo_to_debt",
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
    if record.get("debt_assumed_zero"):
        lines.append(
            "debt_assumed_zero: true. No current debt tag; total_debt is 0."
        )
    warning = record.get("market_cap_warning")
    if warning:
        lines.append(str(warning))
    elif record.get("market_cap_mismatch"):
        lines.append("market_cap_mismatch: true")
    if record.get("cet1_memo_required"):
        lines.append(
            "CET1 is memo-required. Cite Common Equity Tier 1 from the 10-K or "
            "FR Y-9C. XBRL did not report a current ratio."
        )
    if record.get("kpi_group"):
        lines.append(
            f"kpi_group: {record.get('kpi_group')} rule={record.get('kpi_group_rule')} "
            f"valuation={record.get('valuation_framework')}"
        )
    for kpi in record.get("kpis") or []:
        if not isinstance(kpi, dict) or kpi.get("value") is None or kpi.get("stale"):
            continue
        lines.append(
            f"{kpi.get('metric')}: {kpi.get('value')} source={kpi.get('source')} "
            f"tag={kpi.get('tag')} period_end={kpi.get('period_end')} "
            f"unit={kpi.get('unit')} currency={kpi.get('currency')} "
            f"fx_applied={kpi.get('fx_applied')} fx_rate={kpi.get('fx_rate')}"
        )
    return "\n".join(lines)


_FX_RATIOS = ("fcf_yield", "price_to_tangible_book", "ffo_proxy_yield")
_FX_AMOUNTS = (
    "sbc_adjusted_fcf",
    "ffo_proxy",
    "tangible_book",
    "operating_cash_flow",
    "net_income",
    "ebitda",
    "eps",
    "equity",
    "debt",
    "total_debt",
    "interest_expense",
    "cash",
    "net_debt",
    "capex",
    "stock_based_compensation",
)


def apply_listing_fx(
    record: dict[str, Any],
    *,
    price_currency: str = "USD",
    fx_rate: float | None = None,
    fx_pair: str | None = None,
    fx_date: str | None = None,
) -> dict[str, Any]:
    """Convert filer-currency amounts into the listing currency before price ratios.

    Growth rates stay as-is. When a rate is required and missing, the
    price-linked ratios are cleared so currencies are not mixed.
    """
    reporting = str(record.get("currency") or price_currency).upper()
    record["reporting_currency"] = reporting
    record["price_currency"] = price_currency
    record["fx_rate"] = None
    record["fx_pair"] = None
    record["fx_date"] = None
    if reporting == price_currency:
        record["fx_status"] = "not_required"
        _apply_edgar_fx(record)
        return record
    if fx_rate in (None, 0):
        record["fx_status"] = "unavailable"
        for key in _FX_RATIOS:
            record[key] = None
        _apply_edgar_fx(record)
        return record
    record["fx_status"] = "converted"
    record["fx_rate"] = float(fx_rate)
    record["fx_pair"] = fx_pair
    record["fx_date"] = fx_date
    for key in _FX_AMOUNTS:
        value = record.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            record[key] = float(value) * float(fx_rate)
    market_cap = record.get("market_cap")
    if isinstance(record.get("sbc_adjusted_fcf"), (int, float)) and market_cap:
        record["fcf_yield"] = record["sbc_adjusted_fcf"] / market_cap
    if isinstance(record.get("tangible_book"), (int, float)) and record["tangible_book"] and market_cap:
        record["price_to_tangible_book"] = market_cap / record["tangible_book"]
    if isinstance(record.get("ffo_proxy"), (int, float)) and market_cap:
        record["ffo_proxy_yield"] = record["ffo_proxy"] / market_cap
    _apply_edgar_fx(record)
    return record


def _apply_edgar_fx(record: dict[str, Any]) -> None:
    from tradingagents.research.sector_kpis import apply_fx_to_edgar_kpis

    apply_fx_to_edgar_kpis(record)


def _attach_universe_kpis(record: dict[str, Any]) -> dict[str, Any]:
    """Bind the universe row's KPI group so memo tools read the screen record."""
    from tradingagents.research.sector_kpis import attach_sector_kpis

    ticker = str(record.get("ticker") or "").upper()
    meta = _universe_index().get(ticker)
    attached = attach_sector_kpis(
        record,
        ticker=ticker,
        basket=meta.basket if meta else None,
        cluster=meta.cluster if meta else None,
        tab=meta.tab if meta else None,
        as_of=date.today(),
    )
    record.clear()
    record.update(attached)
    return record


def load_verified_metrics(
    ticker: str,
    *,
    facts: dict | None = None,
    prior_close: float | None = None,
    prior_close_date: str | None = None,
    fx_rate: float | None = None,
    fx_pair: str | None = None,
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
            "price_source": "not_requested",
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
            "price_source": "not_requested",
            "timings": timings,
        }
        if use_cache:
            _CACHE[key] = record
        return record
    timings["companyfacts_s"] = time.perf_counter() - started

    price = prior_close
    price_date = prior_close_date
    price_source = "supplied" if prior_close is not None else "eodhd_eod_unavailable"
    if price is None:
        priced = time.perf_counter()
        bar = fetch_eod_bar(key)
        timings["eod_s"] = time.perf_counter() - priced
        if bar:
            price = bar["close"]
            price_date = bar["date"]
            price_source = str(bar.get("price_source") or "eodhd_eod")
    splits = None
    quote: dict = {}
    if facts is None and prior_close is None:
        from tradingagents.dataflows.share_basis import (
            fetch_price_source_quote,
            fetch_split_history,
        )

        splits = fetch_split_history(key)
        quote = fetch_price_source_quote(key)
    filing_cover = None
    if facts is None:
        from tradingagents.dataflows.share_basis import fetch_latest_filing_cover_shares

        filing_cover = fetch_latest_filing_cover_shares(key)
    record = parse_companyfacts(
        document,
        prior_close=price,
        as_of=date.today(),
        splits=splits,
        provider_market_cap=quote.get("provider_market_cap"),
        provider_shares=quote.get("provider_shares"),
        filing_cover=filing_cover,
    )
    record["ticker"] = key
    if splits is not None:
        record["split_history"] = splits
    if quote:
        record["provider_shares"] = quote.get("provider_shares")
        record["provider_price_source"] = quote.get("provider_source")
    if _operating_leases_for_ticker(key):
        record["include_operating_leases"] = True
        record = apply_debt_policy(record, date.today())
    record["prior_close_date"] = price_date
    record["price_source"] = price_source
    record["timings"] = timings
    if record.get("unavailable") == NO_FUNDAMENTALS_REASON:
        if use_cache:
            _CACHE[key] = record
        return record
    reporting = str(record.get("currency") or "USD").upper()
    rate, pair, fx_date = fx_rate, fx_pair, price_date
    if reporting != "USD" and rate is None and price is not None:
        quoted = fetch_fx_to_usd(reporting, price_date)
        if quoted:
            rate = quoted["fx_rate"]
            pair = quoted["fx_pair"]
            fx_date = quoted["fx_date"]
    apply_listing_fx(record, fx_rate=rate, fx_pair=pair, fx_date=fx_date)
    _attach_universe_kpis(record)
    if use_cache:
        _CACHE[key] = record
    return record
