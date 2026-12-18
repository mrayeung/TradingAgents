"""EODHD fundamentals for the numeric screen.

The screen needs three figures, all derived from the fundamentals payload
(no LLM):

* SBC-adjusted free cash flow = free cash flow − stock-based compensation.
  Reported free cash flow adds back non-cash SBC, so the subtraction is
  required. FCF yield (that figure / market cap) is for ranking only.
* FCF conversion = SBC-adjusted free cash flow / net income.
* ROIC = NOPAT / invested capital, with NOPAT = operating income × (1 − tax rate)
  and invested capital = equity + debt − cash.
* Net debt / EBITDA from the balance sheet and income statement.

``parse_fundamentals`` is pure and is what the tests call. ``fetch_fundamentals``
is the HTTP client and is not used unless a provider asks for the network.
"""

from __future__ import annotations

import os
import re
from typing import Any

import requests

# EODHD exchange suffixes that already appear on a symbol, or that are a
# single letter and must not be mistaken for a US class share (BRK.B).
_EXCHANGE_SUFFIXES = frozenset({
    "US", "TO", "V", "L", "DE", "F", "HK", "SS", "SZ", "T", "MX", "PA",
    "AS", "SW", "MI", "MC", "BR", "SA", "AX", "NZ", "KS", "KQ", "TW",
    "TWO", "SI", "BK", "JK", "NS", "BO", "OL", "ST", "HE", "CO", "VI",
    "IR", "IS", "TA", "WAR", "PR", "BA", "SN", "JO", "MU", "HM", "DU",
    "BE", "LS", "AT",
})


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
    if "." in symbol:
        head, _, tail = symbol.rpartition(".")
        if tail in _EXCHANGE_SUFFIXES:
            return symbol
        if re.fullmatch(r"[A-Z0-9]+", head) and re.fullmatch(r"[A-Z]", tail):
            return f"{head}-{tail}.US"
        return symbol
    return f"{symbol}.US"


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


def fetch_fundamentals(
    ticker: str,
    api_token: str | None = None,
    *,
    base_url: str = "https://eodhd.com/api",
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict:
    """GET ``/fundamentals/{SYMBOL}``. See ``normalize_eodhd_symbol``."""
    token = api_token or os.environ.get("EODHD_API_KEY") or ""
    if not token:
        raise RuntimeError("EODHD_API_KEY is not set")
    symbol = normalize_eodhd_symbol(ticker)
    url = f"{base_url.rstrip('/')}/fundamentals/{symbol}"
    client = session or requests
    response = client.get(url, params={"api_token": token, "fmt": "json"}, timeout=timeout)
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise RuntimeError(f"EODHD returned a non-object payload for {symbol}")
    return body
