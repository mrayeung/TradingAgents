"""EODHD end-of-day prices for the research screen.

Fundamentals come from SEC EDGAR companyfacts, not from EODHD. This module
normalizes symbols and reads the EOD prior close. ``/fundamentals`` is not
called. ``parse_fundamentals`` remains for callers that already hold an
EODHD-shaped document; the live research path does not fetch one.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests

from tradingagents.dataflows.feed_telemetry import note_cache_hit, note_live_call
from tradingagents.runtime.retry_policy import call_with_retry, raise_if_retryable

_SECRET_QUERY = re.compile(r"(api_token|apikey|token)=([^&\s\"']+)", re.IGNORECASE)


def redact_eodhd_secrets(text: str) -> str:
    """Strip query credentials so a 402 URL cannot leak the API key into logs."""
    return _SECRET_QUERY.sub(r"\1=REDACTED", text)


def redact_exception(exc: Exception) -> Exception:
    message = redact_eodhd_secrets(str(exc))
    if message == str(exc):
        return exc
    return exc.__class__(message)

# EODHD exchange suffixes that already appear on a symbol, or that are a
# single letter and must not be mistaken for a US class share (BRK.B).
_EXCHANGE_SUFFIXES = frozenset({
    "US", "TO", "V", "L", "DE", "F", "HK", "SS", "SZ", "T", "MX", "PA",
    "AS", "SW", "MI", "MC", "BR", "SA", "AX", "NZ", "KS", "KQ", "TW",
    "TWO", "SI", "BK", "JK", "NS", "BO", "OL", "ST", "HE", "CO", "VI",
    "IR", "IS", "TA", "WAR", "PR", "BA", "SN", "JO", "MU", "HM", "DU",
    "BE", "LS", "AT",
})


_STATS: dict[str, Any] = {"calls": 0, "endpoints": Counter()}


def reset_eodhd_stats() -> None:
    """Clear the per-run call counter. Tests and a fresh screen start here."""
    _STATS["calls"] = 0
    _STATS["endpoints"] = Counter()


def eodhd_stats() -> dict[str, Any]:
    """Calls made this run and the endpoint families that were hit.

    A cache hit is not a call. ``/eod/`` covers single-name bars and FX
    pairs. ``/eod-bulk-last-day/`` is recorded only when that fetch runs.
    """
    return {
        "calls": int(_STATS["calls"]),
        "endpoints": dict(_STATS["endpoints"]),
    }


def _note_call(endpoint: str, *, counts_as_call: bool = True) -> None:
    if counts_as_call:
        _STATS["calls"] = int(_STATS["calls"]) + 1
    _STATS["endpoints"][endpoint] = int(_STATS["endpoints"].get(endpoint, 0)) + 1


def prior_close_cache_dir() -> Path:
    """Per-day prior-close cache. Override with ``EODHD_CACHE_DIR``."""
    raw = os.environ.get("EODHD_CACHE_DIR")
    if raw:
        return Path(raw)
    return Path.home() / ".cache" / "tradingagents" / "eodhd"


def _prior_close_path(cache_dir: Path, symbol: str, day: str) -> Path:
    return cache_dir / day / f"{normalize_eodhd_symbol(symbol)}.json"


def _read_cached_bar(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("close") is None:
        return None
    return {
        "close": float(payload["close"]),
        "date": str(payload.get("date") or ""),
        "price_source": "eodhd_eod_cache",
    }


def _write_cached_bar(path: Path, bar: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"close": bar["close"], "date": bar["date"]}),
        encoding="utf-8",
    )


def normalize_eodhd_symbol(ticker: str) -> str:
    """Turn a universe ticker into the symbol EODHD expects.

    A bare US listing becomes ``AAPL.US``. A class share such as ``BRK.B``
    becomes ``BRK-B.US``. A symbol that already names an exchange
    (``CSU.TO``, ``2050.HK``, ``6324.T``, ``SHA0.DE``, ``AC.MX``,
    ``601689.SS``) is left unchanged.
    """
    symbol = (ticker or "").strip().upper()
    if not symbol:
        return symbol
    if symbol.endswith(".FOREX"):
        return symbol
    if "." in symbol:
        head, _, tail = symbol.rpartition(".")
        if tail in _EXCHANGE_SUFFIXES:
            return symbol
        if re.fullmatch(r"[A-Z0-9]+", head) and re.fullmatch(r"[A-Z]", tail):
            return f"{head}-{tail}.US"
        return symbol
    return f"{symbol}.US"


def is_foreign_listing(ticker: str) -> bool:
    """True when the symbol already names an exchange other than the US."""
    symbol = (ticker or "").strip().upper()
    if "." not in symbol:
        return False
    tail = symbol.rpartition(".")[2]
    return tail in _EXCHANGE_SUFFIXES and tail != "US"


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text or text.lower() in {"none", "null", "nm", "n/a", "na"}:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _lookup(row: dict | None, *names: str) -> float | None:
    if not isinstance(row, dict):
        return None
    folded = {str(key).lower(): val for key, val in row.items()}
    for name in names:
        if name.lower() in folded:
            parsed = _num(folded[name.lower()])
            if parsed is not None:
                return parsed
    return None


def _latest_row(statement: dict | None) -> dict:
    """Newest yearly column. EODHD keys yearly rows by ISO date."""
    if not isinstance(statement, dict):
        return {}
    yearly = statement.get("yearly")
    if isinstance(yearly, dict) and yearly:
        key = sorted(yearly.keys())[-1]
        row = yearly[key]
        if isinstance(row, dict):
            out = dict(row)
            out.setdefault("date", key)
            return out
        return {}
    if isinstance(yearly, list) and yearly:
        rows = [r for r in yearly if isinstance(r, dict)]
        if not rows:
            return {}
        return sorted(rows, key=lambda r: str(r.get("date", "")))[-1]
    return {}


def parse_fundamentals(payload: dict | None) -> dict[str, Any]:
    """Extract screen metrics from an EODHD fundamentals document.

    Returns a dict with ``fcf_yield``, ``roic``, ``net_debt_to_ebitda``, and
    the components used to compute them. Missing inputs stay ``None``; the
    screen decides whether that is a rejection.
    """
    payload = payload or {}
    financials = payload.get("Financials") or payload.get("financials") or {}
    highlights = payload.get("Highlights") or payload.get("highlights") or {}

    cash_row = _latest_row(financials.get("Cash_Flow") or financials.get("cash_flow") or {})
    income_row = _latest_row(
        financials.get("Income_Statement") or financials.get("income_statement") or {}
    )
    balance_row = _latest_row(
        financials.get("Balance_Sheet") or financials.get("balance_sheet") or {}
    )

    market_cap = _lookup(
        highlights,
        "MarketCapitalization",
        "marketCapitalization",
        "market_cap",
    )
    free_cash_flow = _lookup(cash_row, "freeCashFlow", "freeCashflow", "free_cash_flow")
    sbc = _lookup(
        cash_row,
        "stockBasedCompensation",
        "stockbasedcompensation",
        "shareBasedCompensation",
    )
    sbc = 0.0 if sbc is None and free_cash_flow is not None else sbc

    fcf_yield = None
    sbc_adjusted_fcf = None
    if free_cash_flow is not None and sbc is not None and market_cap not in (None, 0):
        sbc_adjusted_fcf = free_cash_flow - sbc
        fcf_yield = sbc_adjusted_fcf / market_cap

    ebit = _lookup(income_row, "operatingIncome", "ebit", "operating_income")
    tax = _lookup(income_row, "incomeTaxExpense", "taxProvision", "income_tax_expense")
    pretax = _lookup(income_row, "incomeBeforeTax", "income_before_tax")
    if tax is not None and pretax not in (None, 0):
        tax_rate = min(max(tax / pretax, 0.0), 0.5)
    else:
        tax_rate = 0.21

    equity = _lookup(balance_row, "totalStockholderEquity", "totalStockholdersEquity")
    debt = _lookup(
        balance_row,
        "shortLongTermDebtTotal",
        "shortLongTermDebt",
        "totalDebt",
    )
    if debt is None:
        short_debt = _lookup(balance_row, "shortTermDebt") or 0.0
        long_debt = _lookup(balance_row, "longTermDebt") or 0.0
        if _lookup(balance_row, "shortTermDebt") is not None or _lookup(balance_row, "longTermDebt") is not None:
            debt = short_debt + long_debt
    cash = _lookup(balance_row, "cash", "cashAndEquivalents", "cashAndShortTermInvestments")
    if cash is None:
        cash = 0.0

    roic = None
    invested_capital = None
    if ebit is not None and equity is not None and debt is not None:
        invested_capital = equity + debt - cash
        if invested_capital:
            roic = (ebit * (1.0 - tax_rate)) / invested_capital

    ebitda = _lookup(income_row, "ebitda", "EBITDA")
    net_debt = _lookup(balance_row, "netDebt", "net_debt")
    if net_debt is None and debt is not None:
        net_debt = debt - cash

    net_debt_to_ebitda = None
    if net_debt is not None and ebitda not in (None, 0):
        net_debt_to_ebitda = net_debt / ebitda

    net_income = _lookup(income_row, "netIncome", "net_income")
    # Conversion uses cash flow after SBC, not the unadjusted free-cash-flow line.
    fcf_conversion = None
    if sbc_adjusted_fcf is not None and net_income not in (None, 0):
        fcf_conversion = sbc_adjusted_fcf / net_income

    return {
        "fcf_yield": fcf_yield,
        "roic": roic,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "sbc_adjusted_fcf": sbc_adjusted_fcf,
        "fcf_conversion": fcf_conversion,
        "free_cash_flow": free_cash_flow,
        "stock_based_compensation": sbc,
        "net_income": net_income,
        "market_cap": market_cap,
        "ebitda": ebitda,
        "net_debt": net_debt,
        "invested_capital": invested_capital,
        "period": cash_row.get("date") or income_row.get("date"),
    }


def fetch_eod_bar(
    symbol: str,
    api_token: str | None = None,
    *,
    on_date: str | None = None,
    base_url: str = "https://eodhd.com/api",
    timeout: float = 30.0,
    session: requests.Session | None = None,
    cache_dir: Path | str | None = None,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """One EOD bar: ``{"close", "date", "price_source"}``.

    ``symbol`` may be an equity ticker or a ``PAIR.FOREX`` code. The request
    is always ``/eod/``, never ``/fundamentals``. A hit in the per-day
    on-disk cache does not call EODHD. There is no synthetic price fallback.
    """
    token = api_token or os.environ.get("EODHD_API_KEY") or ""
    day = (on_date or date.today().isoformat())[:10]
    root = Path(cache_dir) if cache_dir is not None else prior_close_cache_dir()
    cached_path = _prior_close_path(root, symbol, day) if use_cache else None
    cached = _read_cached_bar(cached_path) if cached_path is not None else None
    if cached is not None:
        note_cache_hit("eodhd")
        return cached
    if not token:
        return None
    coded = normalize_eodhd_symbol(symbol)
    url = f"{base_url.rstrip('/')}/eod/{coded}"
    end = date.fromisoformat(day)
    start = end - timedelta(days=14)
    client = session or requests
    note_live_call("eodhd")
    _note_call("/eod/")
    if coded.endswith(".FOREX"):
        _note_call(coded, counts_as_call=False)

    def attempt():
        response = client.get(
            url,
            params={
                "api_token": token,
                "fmt": "json",
                "period": "d",
                "order": "d",
                "from": start.isoformat(),
                "to": end.isoformat(),
            },
            timeout=timeout,
        )
        raise_if_retryable(response)
        response.raise_for_status()
        return response

    try:
        response = call_with_retry(attempt)
    except Exception as exc:
        raise redact_exception(exc) from None
    body = response.json()
    rows = [row for row in body if isinstance(row, dict) and row.get("close") is not None] if isinstance(body, list) else []
    if not rows:
        return None
    # Always take the latest close on or before the as-of day, including that
    # day's bar when it is already published. The old undated path skipped a
    # bar whose date equalled today, so a Dec 18 run kept the Dec 17 close.
    target = (on_date or day)[:10]
    eligible = [row for row in rows if str(row.get("date") or "")[:10] <= target]
    chosen = max(eligible, key=lambda row: str(row.get("date") or "")) if eligible else rows[0]
    bar = {
        "close": float(chosen["close"]),
        "date": str(chosen.get("date") or ""),
        "price_source": "eodhd_eod",
    }
    if cached_path is not None:
        _write_cached_bar(cached_path, bar)
    return bar


def fetch_bulk_last_day(
    exchange: str,
    api_token: str | None = None,
    *,
    on_date: str | None = None,
    base_url: str = "https://eodhd.com/api",
    timeout: float = 60.0,
    session: requests.Session | None = None,
    cache_dir: Path | str | None = None,
) -> int:
    """Fill the per-day cache from ``/eod-bulk-last-day/{exchange}``.

    Not used by the default one-name prior-close path. Returns how many
    symbols were written. A missing API key writes nothing and makes no call.
    """
    token = api_token or os.environ.get("EODHD_API_KEY") or ""
    if not token:
        return 0
    day = (on_date or date.today().isoformat())[:10]
    root = Path(cache_dir) if cache_dir is not None else prior_close_cache_dir()
    code = exchange.strip().upper()
    url = f"{base_url.rstrip('/')}/eod-bulk-last-day/{code}"
    client = session or requests
    note_live_call("eodhd")
    _note_call("/eod-bulk-last-day/")

    def attempt():
        response = client.get(url, params={"api_token": token, "fmt": "json"}, timeout=timeout)
        raise_if_retryable(response)
        response.raise_for_status()
        return response

    try:
        response = call_with_retry(attempt)
    except Exception as exc:
        raise redact_exception(exc) from None
    body = response.json()
    written = 0
    if not isinstance(body, list):
        return 0
    for row in body:
        if not isinstance(row, dict) or row.get("close") is None:
            continue
        symbol = str(row.get("code") or row.get("symbol") or "").strip()
        if not symbol:
            continue
        _write_cached_bar(
            _prior_close_path(root, symbol, day),
            {"close": float(row["close"]), "date": str(row.get("date") or day)},
        )
        written += 1
    return written


def fetch_fx_to_usd(
    reporting_currency: str,
    on_date: str | None,
    api_token: str | None = None,
    *,
    session: requests.Session | None = None,
) -> dict[str, Any] | None:
    """USD value of one unit of ``reporting_currency`` on ``on_date``.

    Tries ``EURUSD.FOREX`` first, then the inverse ``USDEUR.FOREX``.
    """
    code = reporting_currency.strip().upper()
    if code == "USD":
        return {"fx_rate": 1.0, "fx_pair": "USDUSD", "fx_date": on_date}
    direct = fetch_eod_bar(f"{code}USD.FOREX", api_token, on_date=on_date, session=session)
    if direct and direct["close"]:
        return {"fx_rate": direct["close"], "fx_pair": f"{code}USD.FOREX", "fx_date": direct["date"]}
    inverse = fetch_eod_bar(f"USD{code}.FOREX", api_token, on_date=on_date, session=session)
    if inverse and inverse["close"]:
        return {
            "fx_rate": 1.0 / inverse["close"],
            "fx_pair": f"USD{code}.FOREX",
            "fx_date": inverse["date"],
        }
    return None


def fetch_prior_close(
    ticker: str,
    api_token: str | None = None,
    *,
    base_url: str = "https://eodhd.com/api",
    timeout: float = 30.0,
    session: requests.Session | None = None,
    cache_dir: Path | str | None = None,
    use_cache: bool = True,
) -> float | None:
    """Latest completed EOD close. Returns None when ``EODHD_API_KEY`` is unset.

    The request is ``/eod/{SYMBOL}``. The fundamentals endpoint is not used.
    Same-day repeats read the on-disk cache and do not call EODHD again.
    """
    bar = fetch_eod_bar(
        ticker,
        api_token,
        base_url=base_url,
        timeout=timeout,
        session=session,
        cache_dir=cache_dir,
        use_cache=use_cache,
    )
    if bar is None:
        return None
    return float(bar["close"])
