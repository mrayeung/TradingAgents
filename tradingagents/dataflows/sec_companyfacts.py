"""SEC EDGAR XBRL companyfacts for the research screen.

US filers are read from ``data.sec.gov`` companyfacts. The screen computes
SBC-adjusted free cash flow as operating cash flow minus capex minus stock-based
compensation. There is no EODHD fundamentals call and no yfinance fallback.
A ticker with no companyfacts (non-US listing or a symbol the SEC map does
not know) is reported as ``no fundamentals source``.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from typing import Any

from tradingagents.dataflows.eodhd import is_foreign_listing
from tradingagents.dataflows.sec_edgar import SECEdgarUnavailableError, _get, _resolve_cik

NO_FUNDAMENTALS_REASON = "no fundamentals source"

_ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}

_OCF = ("NetCashProvidedByUsedInOperatingActivities",)
_CAPEX = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
)
_SBC = (
    "ShareBasedCompensation",
    "AllocatedShareBasedCompensationExpense",
)
_OP_INCOME = ("OperatingIncomeLoss",)
_DA = (
    "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortization",
    "Depreciation",
)
_TAX = ("IncomeTaxExpenseBenefit",)
_PRETAX = (
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
)
_NET_INCOME = ("NetIncomeLoss", "ProfitLoss")
_EQUITY = (
    "StockholdersEquity",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
)
_GOODWILL = ("Goodwill",)
_INTANGIBLES = (
    "IntangibleAssetsNetExcludingGoodwill",
    "FiniteLivedIntangibleAssetsNet",
)
_CASH = (
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
)
_DEBT_CURRENT = ("LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings", "CommercialPaper")
_DILUTED_SHARES = ("WeightedAverageNumberOfDilutedSharesOutstanding",)
_EPS = ("EarningsPerShareDiluted",)
_PPE = ("PropertyPlantAndEquipmentNet",)
_GAINS = (
    "GainLossOnSaleOfProperties",
    "GainLossOnDispositionOfAssets",
    "GainLossOnSaleOfPropertyPlantEquipment",
)
_DIVIDENDS = (
    "PaymentsOfDividends",
    "PaymentsOfDividendsCommonStock",
    "PaymentsOfOrdinaryDividends",
)

REIT_AFFO_CHECK = (
    "FFO proxy is net income + real-estate D&A - gains on property sales "
    "(source=sec_edgar_proxy). The memo must verify this proxy against the "
    "company's reported AFFO reconciliation."
)
PROXY_SOURCE = "sec_edgar_proxy"


def sec_lookup_symbol(ticker: str) -> str | None:
    """SEC ticker, or None when the symbol is an exchange-qualified foreign listing.

    ``BRK.B`` becomes ``BRK-B``. ``ASML.US`` becomes ``ASML``. ``CSU.TO``
    has no SEC companyfacts lookup.
    """
    symbol = (ticker or "").strip().upper()
    if not symbol or is_foreign_listing(symbol):
        return None
    if "." not in symbol:
        return symbol
    head, _, tail = symbol.rpartition(".")
    if tail == "US":
        return head
    return f"{head}-{tail}"


# Canadian and other foreign private issuers often file IFRS companyfacts.
_IFRS_TO_GAAP = {
    "CashFlowsFromUsedInOperatingActivities": "NetCashProvidedByUsedInOperatingActivities",
    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": "PaymentsToAcquirePropertyPlantAndEquipment",
    "ExpenseFromSharebasedPaymentTransactionsWithEmployees": "ShareBasedCompensation",
    "ProfitLossFromOperatingActivities": "OperatingIncomeLoss",
    "DepreciationAndAmortisationExpense": "DepreciationDepletionAndAmortization",
    "IncomeTaxExpenseContinuingOperations": "IncomeTaxExpenseBenefit",
    "ProfitLossBeforeTax": "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "ProfitLoss": "NetIncomeLoss",
    "Equity": "StockholdersEquity",
    "LongtermBorrowings": "LongTermDebtNoncurrent",
    "CurrentPortionOfLongtermBorrowings": "LongTermDebtCurrent",
    "CashAndCashEquivalents": "CashAndCashEquivalentsAtCarryingValue",
    "DilutedEarningsLossPerShare": "EarningsPerShareDiluted",
    "AdjustedWeightedAverageShares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageShares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "PropertyPlantAndEquipment": "PropertyPlantAndEquipmentNet",
    "DividendsPaidClassifiedAsFinancingActivities": "PaymentsOfDividends",
    "DividendsPaid": "PaymentsOfDividends",
}


def _gaap(payload: dict) -> dict:
    facts = payload.get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return {}
    gaap = facts.get("us-gaap") or {}
    if isinstance(gaap, dict) and gaap:
        return gaap
    ifrs = facts.get("ifrs-full") or {}
    if not isinstance(ifrs, dict) or not ifrs:
        return {}
    mapped = {}
    for source, target in _IFRS_TO_GAAP.items():
        if source in ifrs and target not in mapped:
            mapped[target] = ifrs[source]
    return mapped


def _series(gaap: dict, tag: str, unit: str) -> list[dict]:
    node = gaap.get(tag) or {}
    units = node.get("units") if isinstance(node, dict) else None
    if not isinstance(units, dict):
        return []
    rows = units.get(unit) or []
    return [row for row in rows if isinstance(row, dict)]


def _days(item: dict) -> int | None:
    start, end = item.get("start"), item.get("end")
    if not start or not end:
        return None
    try:
        return (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days
    except ValueError:
        return None


def _annual_flows(rows: list[dict]) -> list[dict]:
    chosen = []
    for item in rows:
        if str(item.get("form") or "") not in _ANNUAL_FORMS:
            continue
        span = _days(item)
        if span is None or not 300 <= span <= 380:
            continue
        if item.get("val") is None:
            continue
        chosen.append(item)
    return sorted(chosen, key=lambda item: str(item.get("end") or ""))


def _annual_instants(rows: list[dict]) -> list[dict]:
    chosen = []
    for item in rows:
        if str(item.get("form") or "") not in _ANNUAL_FORMS:
            continue
        if item.get("start") or not item.get("end") or item.get("val") is None:
            continue
        chosen.append(item)
    return sorted(chosen, key=lambda item: str(item.get("end") or ""))


def _money_unit(gaap: dict) -> str:
    """Reporting currency. USD when the filer publishes it, otherwise the majority unit."""
    counts: Counter[str] = Counter()
    for tag in (
        "NetIncomeLoss",
        "OperatingIncomeLoss",
        "StockholdersEquity",
        "NetCashProvidedByUsedInOperatingActivities",
    ):
        node = gaap.get(tag) or {}
        units = node.get("units") if isinstance(node, dict) else None
        if not isinstance(units, dict):
            continue
        for unit, rows in units.items():
            if unit in {"shares", "pure"} or str(unit).endswith("/shares"):
                continue
            counts[unit] += len(rows) if isinstance(rows, list) else 0
    if "USD" in counts:
        return "USD"
    if not counts:
        return "USD"
    return counts.most_common(1)[0][0]


def _latest_value(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> float | None:
    for tag in tags:
        rows = _annual_flows(_series(gaap, tag, unit)) if flow else _annual_instants(_series(gaap, tag, unit))
        if rows:
            try:
                return float(rows[-1]["val"])
            except (TypeError, ValueError):
                continue
    return None


def _latest_two(gaap: dict, tags: tuple[str, ...], *, unit: str) -> list[float]:
    for tag in tags:
        rows = _annual_flows(_series(gaap, tag, unit))
        if len(rows) >= 2:
            try:
                return [float(rows[-2]["val"]), float(rows[-1]["val"])]
            except (TypeError, ValueError):
                continue
        if len(rows) == 1:
            try:
                return [float(rows[-1]["val"])]
            except (TypeError, ValueError):
                continue
    return []


def _annual_points(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> list[tuple[str, float]]:
    for tag in tags:
        rows = _annual_flows(_series(gaap, tag, unit)) if flow else _annual_instants(_series(gaap, tag, unit))
        points: list[tuple[str, float]] = []
        for row in rows:
            try:
                points.append((str(row["end"])[:10], float(row["val"])))
            except (KeyError, TypeError, ValueError):
                continue
        if points:
            return points
    return []


def _cagr_3y(points: list[tuple[str, float]]) -> float | None:
    """CAGR from the annual observation three fiscal years before the latest."""
    if len(points) < 2:
        return None
    end_s, end_v = points[-1]
    try:
        target = int(end_s[:4]) - 3
    except ValueError:
        return None
    start_v = None
    for stamp, value in points:
        if stamp[:4] == str(target):
            start_v = value
    if start_v is None or start_v <= 0 or end_v <= 0:
        return None
    return (end_v / start_v) ** (1.0 / 3.0) - 1.0


def _aligned(points: list[tuple[str, float]]) -> dict[str, float]:
    return dict(points)


def _spend(value: float | None) -> float | None:
    """XBRL payment and SBC tags are positive amounts. Subtract that magnitude."""
    if value is None:
        return None
    return abs(float(value))


def parse_companyfacts(payload: dict | None, *, prior_close: float | None = None) -> dict[str, Any]:
    """Build the screen record from one companyfacts document.

    ``sbc_adjusted_fcf`` is operating cash flow minus capex minus SBC.
    Market cap and FCF yield use ``prior_close`` times diluted shares.
    Missing companyfacts (no us-gaap facts) returns the skip reason.
    """
    payload = payload or {}
    gaap = _gaap(payload)
    if not gaap:
        return {
            "unavailable": NO_FUNDAMENTALS_REASON,
            "source": "sec_edgar_companyfacts",
        }
    money = _money_unit(gaap)

    ocf = _latest_value(gaap, _OCF, unit=money, flow=True)
    capex = _spend(_latest_value(gaap, _CAPEX, unit=money, flow=True))
    sbc = _spend(_latest_value(gaap, _SBC, unit=money, flow=True))
    sbc_adjusted_fcf = None
    if ocf is not None and capex is not None and sbc is not None:
        sbc_adjusted_fcf = ocf - capex - sbc

    net_income = _latest_value(gaap, _NET_INCOME, unit=money, flow=True)
    fcf_conversion = None
    if sbc_adjusted_fcf is not None and net_income not in (None, 0):
        fcf_conversion = sbc_adjusted_fcf / net_income

    operating_income = _latest_value(gaap, _OP_INCOME, unit=money, flow=True)
    depreciation = _latest_value(gaap, _DA, unit=money, flow=True)
    ebitda = None
    if operating_income is not None and depreciation is not None:
        ebitda = operating_income + abs(depreciation)

    tax = _latest_value(gaap, _TAX, unit=money, flow=True)
    pretax = _latest_value(gaap, _PRETAX, unit=money, flow=True)
    if tax is not None and pretax not in (None, 0):
        tax_rate = min(max(tax / pretax, 0.0), 0.5)
    else:
        tax_rate = 0.21

    equity = _latest_value(gaap, _EQUITY, unit=money, flow=False)
    cash = _latest_value(gaap, _CASH, unit=money, flow=False)
    if cash is None:
        cash = 0.0
    noncurrent = _latest_value(gaap, ("LongTermDebtNoncurrent",), unit=money, flow=False)
    current_debt = _latest_value(gaap, _DEBT_CURRENT, unit=money, flow=False)
    if noncurrent is not None:
        debt = noncurrent + (current_debt or 0.0)
    else:
        # LongTermDebt already includes the current portion on most filers.
        debt = _latest_value(gaap, ("LongTermDebt",), unit=money, flow=False)
        if debt is None:
            debt = current_debt

    roic = None
    invested_capital = None
    if operating_income is not None and equity is not None and debt is not None:
        invested_capital = equity + debt - cash
        if invested_capital:
            roic = (operating_income * (1.0 - tax_rate)) / invested_capital

    net_debt = None
    if debt is not None:
        net_debt = debt - cash
    net_debt_to_ebitda = None
    if net_debt is not None and ebitda not in (None, 0):
        net_debt_to_ebitda = net_debt / ebitda

    goodwill = _latest_value(gaap, _GOODWILL, unit=money, flow=False) or 0.0
    intangibles = _latest_value(gaap, _INTANGIBLES, unit=money, flow=False) or 0.0
    tangible_book = None
    if equity is not None:
        tangible_book = equity - goodwill - intangibles

    roe = net_income / equity if net_income is not None and equity not in (None, 0) else None
    rotce = (
        net_income / tangible_book
        if net_income is not None and tangible_book not in (None, 0)
        else None
    )

    shares = _latest_value(gaap, _DILUTED_SHARES, unit="shares", flow=True)
    market_cap = None
    price_to_tangible_book = None
    fcf_yield = None
    if prior_close is not None and shares not in (None, 0):
        market_cap = float(prior_close) * float(shares)
        if tangible_book not in (None, 0):
            price_to_tangible_book = market_cap / tangible_book
        if sbc_adjusted_fcf is not None and market_cap:
            fcf_yield = sbc_adjusted_fcf / market_cap

    eps_series = _annual_points(gaap, _EPS, unit=f"{money}/shares", flow=True)
    eps = eps_series[-1][1] if eps_series else None
    # Utilities gate: 3-year CAGR of diluted EPS, not a one-year change.
    eps_growth = _cagr_3y(eps_series)
    ppe_series = _annual_points(gaap, _PPE, unit=money, flow=False)
    rate_base_growth = _cagr_3y(ppe_series)

    dividends = _spend(_latest_value(gaap, _DIVIDENDS, unit=money, flow=True))
    ocf_to_dividends = None
    if ocf is not None and dividends not in (None, 0):
        ocf_to_dividends = ocf / dividends

    ni_by_end = _aligned(_annual_points(gaap, _NET_INCOME, unit=money, flow=True))
    da_by_end = _aligned(_annual_points(gaap, _DA, unit=money, flow=True))
    gain_by_end = _aligned(_annual_points(gaap, _GAINS, unit=money, flow=True))
    share_by_end = _aligned(_annual_points(gaap, _DILUTED_SHARES, unit="shares", flow=True))
    ffo_points: list[tuple[str, float]] = []
    ffo_share_points: list[tuple[str, float]] = []
    for stamp in sorted(set(ni_by_end) & set(da_by_end)):
        ffo_value = ni_by_end[stamp] + abs(da_by_end[stamp]) - gain_by_end.get(stamp, 0.0)
        ffo_points.append((stamp, ffo_value))
        share_count = share_by_end.get(stamp)
        if share_count not in (None, 0):
            ffo_share_points.append((stamp, ffo_value / share_count))
    ffo_proxy = ffo_points[-1][1] if ffo_points else None
    ffo_per_share_growth_3y = _cagr_3y(ffo_share_points)
    ffo_proxy_yield = None
    if ffo_proxy is not None and market_cap not in (None, 0):
        ffo_proxy_yield = ffo_proxy / market_cap

    sources: dict[str, str] = {}
    for key, value in (
        ("rate_base_growth", rate_base_growth),
        ("eps_growth", eps_growth),
        ("ebitda", ebitda),
        ("ffo_proxy", ffo_proxy),
        ("ffo_proxy_yield", ffo_proxy_yield),
        ("ffo_per_share_growth_3y", ffo_per_share_growth_3y),
        ("ocf_to_dividends", ocf_to_dividends),
    ):
        if value is not None:
            sources[key] = PROXY_SOURCE

    return {
        "source": "sec_edgar_companyfacts",
        "currency": money,
        "operating_cash_flow": ocf,
        "capex": capex,
        "stock_based_compensation": sbc,
        "sbc_adjusted_fcf": sbc_adjusted_fcf,
        "fcf_conversion": fcf_conversion,
        "fcf_yield": fcf_yield,
        "roic": roic,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "net_income": net_income,
        "operating_income": operating_income,
        "ebitda": ebitda,
        "equity": equity,
        "tangible_book": tangible_book,
        "debt": debt,
        "cash": cash,
        "net_debt": net_debt,
        "invested_capital": invested_capital,
        "diluted_shares": shares,
        "prior_close": prior_close,
        "market_cap": market_cap,
        "roe": roe,
        "rotce": rotce,
        "price_to_tangible_book": price_to_tangible_book,
        "eps": eps,
        "eps_growth": eps_growth,
        "rate_base_growth": rate_base_growth,
        "ocf_to_dividends": ocf_to_dividends,
        "dividends_paid": dividends,
        "ffo_proxy": ffo_proxy,
        "ffo_proxy_yield": ffo_proxy_yield,
        "ffo_per_share_growth_3y": ffo_per_share_growth_3y,
        "sources": sources,
        "reit_affo_check": REIT_AFFO_CHECK if ffo_proxy is not None else None,
    }


def fetch_companyfacts(ticker: str) -> dict:
    """GET companyfacts for one SEC ticker. Raises when the filer is absent."""
    symbol = sec_lookup_symbol(ticker)
    if symbol is None:
        raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON)
    try:
        cik = _resolve_cik(symbol)
    except SECEdgarUnavailableError as exc:
        if "not found in SEC EDGAR" in str(exc):
            raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON) from exc
        raise
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    try:
        body = _get(url).json()
    except SECEdgarUnavailableError as exc:
        if "404" in str(exc):
            raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON) from exc
        raise
    if not isinstance(body, dict) or not _gaap(body):
        raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON)
    return body
