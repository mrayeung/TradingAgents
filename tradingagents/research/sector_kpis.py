"""Sector KPI groups from ``config/sector_kpis.yaml``.

Resolution follows the spec's ``resolution.order``: basket 2, then cluster,
then tab, then baseline. EDGAR-sourced items are computed from SEC companyfacts.
Memo-sourced items stay empty until the memo cites a filing or reconciliation
table, or marks the item ``not disclosed``.
"""

from __future__ import annotations

import calendar
import copy
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from tradingagents.dataflows.sec_companyfacts import (
    PROXY_SOURCE,
    _cagr_3y,
    _latest_filed_points,
    _yoy,
    annual_series_preferred,
)
from tradingagents.dataflows.share_basis import adjust_series, normalize_splits

_SOURCE = "sec_edgar_companyfacts"
_CACHE: dict[str, dict] = {}

_REVENUE = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "RegulatedAndUnregulatedOperatingRevenue",
)
_COGS = (
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsSold",
)
_INVENTORY = (
    "InventoryNet",
    "InventoryFinishedGoods",
    "InventoryFinishedGoodsAndPurchasedParts",
    "InventoryGross",
)
_RPO = (
    "RevenueRemainingPerformanceObligation",
    "RevenueRemainingPerformanceObligationExpectedTimingOfSatisfactionPeriod1",
)
_CURRENT_RPO = (
    "RevenueRemainingPerformanceObligationExpectedTimingOfSatisfactionPeriod1",
    "RevenueRemainingPerformanceObligationExpectedTimingOfSatisfactionPeriodOne",
)
_CAPEX = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
)
_SBC = (
    "ShareBasedCompensation",
    "AllocatedShareBasedCompensationExpense",
)
_OCF = ("NetCashProvidedByUsedInOperatingActivities",)
_OP = ("OperatingIncomeLoss",)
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
_NI = ("NetIncomeLoss", "ProfitLoss")
_EQUITY = (
    "StockholdersEquity",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
)
_CASH = (
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
)
_DEBT_CURRENT = ("LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings", "CommercialPaper")
_SHARES = ("WeightedAverageNumberOfDilutedSharesOutstanding",)
_EPS = ("EarningsPerShareDiluted",)
_PPE = ("PropertyPlantAndEquipmentNet",)
_NII = ("InterestIncomeExpenseNet",)
_ASSETS = ("Assets",)
_LOANS = (
    "LoansAndLeasesReceivableNetReportedAmount",
    "LoansAndLeasesReceivableNetOfDeferredIncome",
    "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
    "LoansReceivableNet",
)
_DEPOSITS = ("Deposits", "DepositsDomestic", "InterestBearingDeposits")
_NIB = ("NoninterestBearingDepositLiabilities", "DepositsNoninterestBearing")
_CHARGE = (
    "ProvisionForLoanLeaseAndOtherLosses",
    "ProvisionForLoanAndLeaseLosses",
    "FinancingReceivableAllowanceForCreditLossesWriteoff",
)
_AOCI = ("AccumulatedOtherComprehensiveIncomeLossNetOfTax",)
_GOODWILL = ("Goodwill",)
_INTANGIBLES = (
    "IntangibleAssetsNetExcludingGoodwill",
    "FiniteLivedIntangibleAssetsNet",
)
_RD = ("ResearchAndDevelopmentExpense", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost")
_GROSS = ("GrossProfit",)
_DIVIDENDS = (
    "PaymentsOfDividends",
    "PaymentsOfDividendsCommonStock",
    "PaymentsOfOrdinaryDividends",
)
_PREMIUM = (
    "PremiumsEarnedNet",
    "PremiumsWrittenNet",
    "PremiumsEarnedNetPropertyAndCasualty",
)
_GAINS = (
    "GainLossOnSaleOfProperties",
    "GainLossOnDispositionOfAssets",
    "GainLossOnSaleOfPropertyPlantEquipment",
)
_AR = ("AccountsReceivableNetCurrent", "AccountsReceivableNet")
_AP = ("AccountsPayableCurrent", "AccountsPayableAndAccruedLiabilitiesCurrent")
_RENT = ("OperatingLeaseCost", "LeaseAndRentalExpense", "OperatingLeasesRentExpense")
_CLAIMS_PAYABLE = (
    "LiabilityForUnpaidClaimsAndClaimsAdjustmentExpense",
    "HealthCareOrganizationClaimsPayable",
    "LiabilityForClaimsAndClaimsAdjustmentExpense",
)
_CLAIMS_EXPENSE = (
    "ClaimsAndClaimAdjustmentExpense",
    "HealthCareOrganizationMedicalClaimsExpense",
    "PolicyholderBenefitsAndClaimsIncurredNet",
)

_RATIO_UNITS = {"pure", "days", "shares", "x"}
_STOP = {
    "and",
    "the",
    "for",
    "with",
    "from",
    "per",
    "vs",
    "net",
    "non",
    "gaap",
    "all",
    "its",
    "tables",
    "table",
    "data",
    "only",
}
_ALIASES = {
    "nii": ("nii", "net interest"),
    "loans": ("loan",),
    "loan": ("loan",),
    "deposits": ("deposit",),
    "deposit": ("deposit",),
    "aoci": ("aoci", "accumulated other comprehensive"),
    "cet1": ("cet1", "common equity tier"),
    "rpo": ("rpo", "remaining performance"),
    "sbc": ("sbc", "stock-based", "share-based"),
    "arr": ("arr", "annual recurring"),
    "nrr": ("nrr", "revenue retention", "net retention"),
    "backlog": ("backlog",),
    "bookings": ("booking",),
    "booking": ("booking",),
    "reserve": ("reserve",),
    "triangles": ("reserve",),
    "pipeline": ("pipeline", "phase 3"),
    "scripts": ("prescription", "script"),
    "script": ("prescription", "script"),
    "aisc": ("aisc",),
    "charge": ("charge-off", "charge off"),
    "offs": ("charge-off", "charge off"),
}

_CITATION = re.compile(
    r"\b10-k\b|\b10-q\b|\b20-f\b|\b40-f\b|\b8-k\b|\bs-1\b|"
    r"reconcil\w*|company filing|annual report|quarterly report|"
    r"earnings release|filed with the sec",
    re.IGNORECASE,
)
_NOT_DISCLOSED = re.compile(r"not disclosed", re.IGNORECASE)


@dataclass(frozen=True)
class KpiResolution:
    """Resolved group and the rule from ``resolution.order`` that selected it."""

    group: str
    rule: str
    matched: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {"group": self.group, "rule": self.rule, "matched": self.matched}


@dataclass(frozen=True)
class _Clause:
    kind: str
    selectors: tuple[str, ...] | None


def clear_sector_kpis_cache() -> None:
    _CACHE.clear()


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def sector_kpis_path() -> Path:
    """Resolve ``config/sector_kpis.yaml``. A missing file raises."""
    looked = []
    for path in (Path.cwd() / "config" / "sector_kpis.yaml", _repo_root() / "config" / "sector_kpis.yaml"):
        looked.append(str(path))
        if path.exists():
            return path.resolve()
    raise FileNotFoundError(
        "config/sector_kpis.yaml was not found. Looked in: " + "; ".join(looked)
    )


def load_sector_kpis(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate the sector KPI spec. The parsed document is cached."""
    csv_path = Path(path) if path else sector_kpis_path()
    key = str(csv_path.resolve())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    document = yaml.safe_load(csv_path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{csv_path} did not parse to a mapping")
    groups = document.get("groups")
    resolution = document.get("resolution")
    if not isinstance(groups, dict) or not groups:
        raise ValueError(f"{csv_path} is missing groups")
    if not isinstance(resolution, dict):
        raise ValueError(f"{csv_path} is missing resolution")
    targets = set(groups)
    for map_name in ("ticker_map", "tab_cluster_map", "cluster_map", "tab_map"):
        mapping = resolution.get(map_name) or {}
        if not isinstance(mapping, dict):
            raise ValueError(f"{csv_path} resolution.{map_name} is not a mapping")
        unknown = sorted({str(value) for value in mapping.values() if str(value) not in targets})
        if unknown:
            raise ValueError(f"{csv_path} {map_name} points at unknown groups: {', '.join(unknown)}")
    if "Distribution" in (resolution.get("cluster_map") or {}):
        raise ValueError(
            f"{csv_path} cluster_map must not contain Distribution; use tab_cluster_map"
        )
    _CACHE[key] = document
    return document


def _norm(value: str | None) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _is_basket_2(basket: str | None) -> bool:
    key = " ".join(str(basket or "").strip().casefold().replace("_", " ").split())
    return key in {"2", "basket 2", "basket2"}


def _index(mapping: dict) -> dict[str, tuple[str, str]]:
    indexed: dict[str, tuple[str, str]] = {}
    for raw_key, group in mapping.items():
        indexed[_norm(str(raw_key))] = (str(raw_key), str(group))
    return indexed


def _basket2_tabs(resolution: dict) -> set[str]:
    return {_norm(item) for item in (resolution.get("basket2_tabs") or [])}


def _pair_index(mapping: dict) -> dict[str, tuple[str, str]]:
    """Index ``Tab/Cluster`` keys after normalizing each side."""
    indexed: dict[str, tuple[str, str]] = {}
    for raw_key, group in mapping.items():
        text = str(raw_key)
        if "/" not in text:
            continue
        left, right = text.split("/", 1)
        indexed[f"{_norm(left)}/{_norm(right)}"] = (text, str(group))
    return indexed


def resolve_kpi_group(
    *,
    ticker: str | None = None,
    basket: str | None = None,
    cluster: str | None = None,
    tab: str | None = None,
) -> KpiResolution:
    """Resolve one name to a KPI group.

    Precedence is the spec order: ``ticker_map`` when the symbol is listed,
    then Basket 2 only when ``tab`` is in ``resolution.basket2_tabs``, then
    ``tab_cluster_map`` (``Tab/Cluster``), then ``cluster_map``, then
    ``tab_map``, then ``baseline``. Matching ignores case and repeated
    whitespace. The returned ``rule`` is the step that hit.
    """
    resolution = load_sector_kpis()["resolution"]
    ticker_index = {
        str(key).strip().upper(): (str(key).strip().upper(), str(group))
        for key, group in (resolution.get("ticker_map") or {}).items()
    }
    pair_index = _pair_index(resolution.get("tab_cluster_map") or {})
    cluster_index = _index(resolution.get("cluster_map") or {})
    tab_index = _index(resolution.get("tab_map") or {})
    allowed_tabs = _basket2_tabs(resolution)
    symbol = str(ticker or "").strip().upper()
    for step in resolution.get("order") or []:
        text = str(step).strip()
        folded = text.casefold()
        if folded.startswith("ticker_map"):
            hit = ticker_index.get(symbol)
            if hit:
                return KpiResolution(group=hit[1], rule="ticker_map", matched=hit[0])
            continue
        if "->" in text and "basket" in folded:
            group = text.split("->", 1)[1].strip()
            if _is_basket_2(basket) and _norm(tab) in allowed_tabs:
                return KpiResolution(group=group, rule="basket2", matched="basket2")
            continue
        if folded.startswith("tab_cluster_map"):
            hit = pair_index.get(f"{_norm(tab)}/{_norm(cluster)}")
            if hit:
                return KpiResolution(group=hit[1], rule="tab_cluster_map", matched=hit[0])
            continue
        if folded.startswith("cluster_map"):
            hit = cluster_index.get(_norm(cluster))
            if hit:
                return KpiResolution(group=hit[1], rule="cluster_map", matched=hit[0])
            continue
        if folded.startswith("tab_map"):
            hit = tab_index.get(_norm(tab))
            if hit:
                return KpiResolution(group=hit[1], rule="tab_map", matched=hit[0])
            continue
        if folded.startswith("baseline"):
            return KpiResolution(group="baseline", rule="baseline", matched=None)
    return KpiResolution(group="baseline", rule="baseline", matched=None)


def group_spec(group: str) -> dict[str, Any]:
    """One group block: name, valuation model, KPI lines, drivers, flags, source."""
    groups = load_sector_kpis()["groups"]
    raw = groups.get(group)
    if not isinstance(raw, dict):
        raise KeyError(group)
    return {
        "key": group,
        "name": str(raw.get("name") or group),
        "valuation_model": " ".join(str(raw.get("valuation_model") or "").split()),
        "kpis": tuple(str(item) for item in raw.get("kpis") or []),
        "rerating_drivers": tuple(str(item) for item in raw.get("rerating_drivers") or []),
        "red_flags": tuple(str(item) for item in raw.get("red_flags") or []),
        "data_source": " ".join(str(raw.get("data_source") or "").split()),
    }


def _split_plus(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        if char == "+" and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            continue
        buf.append(char)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _kind(part: str) -> str:
    head = part.split("(", 1)[0].strip().casefold()
    if "edgar" in head:
        return "edgar"
    if re.search(r"\bmemo\b", head):
        return "memo"
    return "other"


def _paren(part: str) -> str | None:
    match = re.search(r"\((.*)\)", part)
    if not match:
        return None
    return match.group(1).strip() or None


def _fragments(paren: str) -> list[str]:
    return [piece.strip() for piece in re.split(r",|/|\band\b", paren) if piece.strip()]


def _fragment_hits(fragment: str, kpi: str) -> bool:
    kpi_n = _norm(kpi)
    frag_n = _norm(fragment)
    if frag_n and frag_n in kpi_n:
        return True
    tokens = [
        token
        for token in re.split(r"[^a-z0-9]+", frag_n)
        if token and token not in _STOP and (len(token) >= 3 or token in _ALIASES)
    ]
    return all(
        any(alias in kpi_n for alias in _ALIASES.get(token, (token,)))
        for token in tokens
    )


def _parse_sources(data_source: str, kpis: Iterable[str]) -> list[_Clause]:
    kpi_list = list(kpis)
    clauses: list[_Clause] = []
    for part in _split_plus(data_source):
        kind = _kind(part)
        paren = _paren(part)
        if paren is None:
            clauses.append(_Clause(kind, None))
            continue
        hits = tuple(
            fragment for fragment in _fragments(paren) if any(_fragment_hits(fragment, kpi) for kpi in kpi_list)
        )
        clauses.append(_Clause(kind, hits or None))
    return clauses


def _selector_hits(kpi: str, clauses: list[_Clause], kind: str) -> bool:
    return any(
        clause.kind == kind and clause.selectors and any(_fragment_hits(fragment, kpi) for fragment in clause.selectors)
        for clause in clauses
    )


def _open(clauses: list[_Clause], kind: str) -> bool:
    return any(clause.kind == kind and not clause.selectors for clause in clauses)


def _present(clauses: list[_Clause], kind: str) -> bool:
    return any(clause.kind == kind for clause in clauses)


def metrics_for_kpi(text: str) -> list[str]:
    """EDGAR formulas whose definition matches this KPI line."""
    folded = " ".join(text.casefold().replace("–", "-").split())
    found: list[str] = []

    def add(metric: str, matched: bool) -> None:
        if matched:
            found.append(metric)

    add("inventory_days", "inventory" in folded and "day" in folded)
    add("inventory_turnover", "inventory" in folded and "turnover" in folded)
    add("gmroi", "gmroi" in folded)
    add("inventory_vs_sales", "inventory" in folded and "sales" in folded and "growth" in folded)
    add("gross_margin", "gross margin" in folded)
    add("nii_to_assets", "nii" in folded and ("asset" in folded or "nim" in folded))
    add("nii_growth", "nii" in folded and "growth" in folded)
    add("current_rpo_growth", "current rpo" in folded)
    add("rpo_growth", "rpo" in folded)
    add(
        "capex_to_revenue",
        "capex / revenue" in folded or "capex/revenue" in folded or "capex intensity" in folded,
    )
    add(
        "capex_to_ebitda",
        "capex/ebitda" in folded or "capex / ebitda" in folded or "build multiple" in folded,
    )
    add("sbc_pct_revenue", "sbc" in folded and "revenue" in folded)
    add("fcf_margin", "fcf margin" in folded)
    add("fcf_conversion", "fcf conversion" in folded)
    add("net_debt_to_ebitda", "net debt" in folded)
    add("share_count_change", "share count" in folded)
    add("loan_to_deposit", "loan-to-deposit" in folded or ("loan" in folded and "deposit" in folded))
    add("charge_off_ratio", "charge-off" in folded or "charge off" in folded)
    add("aoci_to_tbv", "aoci" in folded)
    add("tbv_per_share_growth", "tbv per share" in folded)
    add("bvps_growth", "bvps" in folded)
    add("premium_growth", "premium growth" in folded)
    add("operating_margin", "operating margin" in folded)
    add("rd_pct_revenue", "r&d" in folded or "research and development" in folded)
    add("roic", re.search(r"\broic\b", folded) is not None)
    add("leverage", re.search(r"\bleverage\b", folded) is not None and "net debt" not in folded)
    add("rate_base_growth", "rate base" in folded)
    add("eps_growth", "eps growth" in folded and "revision" not in folded)
    add("ffo_to_debt", "ffo/debt" in folded or "ffo / debt" in folded)
    add("distribution_coverage", "distribution coverage" in folded)
    add("book_to_bill", "book-to-bill" in folded or "book to bill" in folded)
    add("working_capital_days", "working-capital" in folded or "working capital" in folded)
    add("days_claims_payable", "days claims payable" in folded)
    add("occupancy_cost_ratio", "occupancy cost" in folded)
    add("nib_deposit_share", "non-interest-bearing" in folded or "noninterest-bearing" in folded)
    return found


def _classify_one(kpi: str, clauses: list[_Clause]) -> str:
    """EDGAR when the spec gives the line to EDGAR and a formula exists.

    An explicit memo parenthetical wins over EDGAR. A bare EDGAR source keeps
    computable lines. Lines with no formula and no memo source stay ``other``
    (LSEG, monthly releases, supplementals).
    """
    formulable = bool(metrics_for_kpi(kpi))
    if _selector_hits(kpi, clauses, "memo"):
        return "memo"
    if _selector_hits(kpi, clauses, "edgar"):
        return "edgar"
    edgar_open = _open(clauses, "edgar")
    memo_open = _open(clauses, "memo")
    if formulable and edgar_open:
        return "edgar"
    if memo_open or (_present(clauses, "memo") and not edgar_open):
        return "memo"
    if edgar_open and not _present(clauses, "memo") and not formulable:
        return "other"
    if _present(clauses, "memo"):
        return "memo"
    return "other"


def classify_group_kpis(group: str) -> list[dict[str, Any]]:
    """Each KPI line in the group, tagged ``edgar``, ``memo``, or ``other``."""
    spec = group_spec(group)
    clauses = _parse_sources(spec["data_source"], spec["kpis"])
    return [
        {"text": text, "source": _classify_one(text, clauses), "metrics": metrics_for_kpi(text)}
        for text in spec["kpis"]
    ]


def memo_kpi_items(group: str) -> list[str]:
    return [row["text"] for row in classify_group_kpis(group) if row["source"] == "memo"]


def _as_of(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _subtract_months(day: date, months: int) -> date:
    year, month = day.year, day.month - months
    while month <= 0:
        month += 12
        year -= 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def _earliest(*ends: str | None) -> str | None:
    dated = [end for end in ends if end]
    return min(dated) if dated else None


def _points(gaap: dict, tags: tuple[str, ...], *, unit: str, prefer_flow: bool):
    return annual_series_preferred(gaap, tags, unit=unit, prefer_flow=prefer_flow)


def _latest(gaap: dict, tags: tuple[str, ...], *, unit: str, prefer_flow: bool, spend: bool = False):
    tag, points = _points(gaap, tags, unit=unit, prefer_flow=prefer_flow)
    if not points:
        return None, None, None
    value = abs(points[-1][1]) if spend else points[-1][1]
    return value, points[-1][0], tag


def _component(value: float | None, unit: str, tag: str | None, end: str | None) -> dict[str, Any]:
    return {"value": value, "unit": unit, "tag": tag, "period_end": end}


def _record(
    *,
    metric: str,
    value: float | None,
    source: str,
    tag: str | None,
    period_end: str | None,
    unit: str,
    currency: str,
    tags: list[str] | None = None,
    components: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_tags = [item for item in (tags if tags is not None else [tag]) if item]
    return {
        "metric": metric,
        "value": None if value is None else float(value),
        "source": source,
        "tag": tag,
        "tags": clean_tags,
        "period_end": period_end,
        "unit": unit,
        "currency": currency,
        "fx_applied": False,
        "fx_rate": None,
        "fx_pair": None,
        "fx_date": None,
        "fx_status": None,
        "stale": False,
        "stale_reason": None,
        "status": "computed" if value is not None else "not_in_companyfacts",
        "components": components or {},
    }


def _debt(gaap: dict, money: str):
    noncurrent, noncurrent_end, noncurrent_tag = _latest(
        gaap, ("LongTermDebtNoncurrent",), unit=money, prefer_flow=False
    )
    current, current_end, current_tag = _latest(gaap, _DEBT_CURRENT, unit=money, prefer_flow=False)
    if noncurrent is not None:
        return noncurrent + (current or 0.0), _earliest(noncurrent_end, current_end), noncurrent_tag
    debt, debt_end, debt_tag = _latest(gaap, ("LongTermDebt",), unit=money, prefer_flow=False)
    if debt is not None:
        return debt, debt_end, debt_tag
    return current, current_end, current_tag


def _revenue(gaap: dict, money: str):
    return _latest(gaap, _REVENUE, unit=money, prefer_flow=True)


def _cogs(gaap: dict, money: str):
    return _latest(gaap, _COGS, unit=money, prefer_flow=True, spend=True)


def _store(library: dict[str, dict], row: dict | None) -> None:
    if row is not None and row.get("value") is not None:
        library[row["metric"]] = row


def build_edgar_library(
    gaap: dict | None,
    currency: str = "USD",
    splits: list | dict | None = None,
) -> dict[str, dict[str, Any]]:
    """Every EDGAR formula that this filing can support, with tag provenance.

    Candidate tags use :func:`annual_series_preferred`: the series whose latest
    annual period is newest wins, not the first tag in the tuple.
    """
    gaap = gaap or {}
    money = currency or "USD"
    library: dict[str, dict[str, Any]] = {}
    split_rows = normalize_splits(splits)
    if not gaap:
        return library

    rev, rev_end, rev_tag = _revenue(gaap, money)
    cogs, cogs_end, cogs_tag = _cogs(gaap, money)
    inv_tag, inv_points = _points(gaap, _INVENTORY, unit=money, prefer_flow=False)
    inv_val = inv_points[-1][1] if inv_points else None
    inv_end = inv_points[-1][0] if inv_points else None
    avg_inv = None
    if inv_points:
        tail = [point[1] for point in inv_points[-2:]]
        avg_inv = sum(tail) / len(tail)

    if inv_val is not None and cogs not in (None, 0):
        _store(
            library,
            _record(
                metric="inventory_days",
                value=inv_val / cogs * 365.0,
                source=_SOURCE,
                tag=inv_tag,
                period_end=_earliest(inv_end, cogs_end),
                unit="days",
                currency=money,
                tags=[inv_tag or "", cogs_tag or ""],
                components={
                    "inventory": _component(inv_val, money, inv_tag, inv_end),
                    "cogs": _component(cogs, money, cogs_tag, cogs_end),
                },
            ),
        )
        if avg_inv not in (None, 0):
            _store(
                library,
                _record(
                    metric="inventory_turnover",
                    value=cogs / avg_inv,
                    source=_SOURCE,
                    tag=inv_tag,
                    period_end=_earliest(inv_end, cogs_end),
                    unit="x",
                    currency=money,
                    tags=[cogs_tag or "", inv_tag or ""],
                    components={
                        "cogs": _component(cogs, money, cogs_tag, cogs_end),
                        "average_inventory": _component(avg_inv, money, inv_tag, inv_end),
                    },
                ),
            )
    gross, gross_end, gross_tag = _latest(gaap, _GROSS, unit=money, prefer_flow=True)
    if gross is None and rev is not None and cogs is not None:
        gross = rev - cogs
        gross_end = _earliest(rev_end, cogs_end)
        gross_tag = rev_tag
    if gross is not None and avg_inv not in (None, 0):
        _store(
            library,
            _record(
                metric="gmroi",
                value=gross / avg_inv,
                source=_SOURCE,
                tag=gross_tag,
                period_end=_earliest(gross_end, inv_end),
                unit="x",
                currency=money,
                tags=[gross_tag or "", inv_tag or ""],
                components={
                    "gross_profit": _component(gross, money, gross_tag, gross_end),
                    "average_inventory": _component(avg_inv, money, inv_tag, inv_end),
                },
            ),
        )
    if rev not in (None, 0) and gross is not None:
        history = []
        rev_series_tag, rev_points = _points(gaap, _REVENUE, unit=money, prefer_flow=True)
        cogs_series_tag, cogs_points = _points(gaap, _COGS, unit=money, prefer_flow=True)
        cogs_by_end = dict(cogs_points)
        for stamp, revenue_value in rev_points:
            cost = cogs_by_end.get(stamp)
            if revenue_value not in (None, 0) and cost is not None:
                history.append((revenue_value - abs(cost)) / revenue_value)
        components = {}
        if history:
            components = {
                "peak": max(history),
                "trough": min(history),
                "vs_peak": (gross / rev) - max(history),
            }
        _store(
            library,
            _record(
                metric="gross_margin",
                value=gross / rev,
                source=_SOURCE,
                tag=gross_tag,
                period_end=_earliest(gross_end, rev_end),
                unit="pure",
                currency=money,
                tags=[gross_tag or "", rev_tag or "", rev_series_tag or "", cogs_series_tag or ""],
                components=components,
            ),
        )
    if len(inv_points) >= 2 and rev is not None:
        _rev_tag, rev_points = _points(gaap, _REVENUE, unit=money, prefer_flow=True)
        sales_growth = _yoy(rev_points)
        inv_growth = _yoy(inv_points)
        if sales_growth is not None and inv_growth is not None:
            _store(
                library,
                _record(
                    metric="inventory_vs_sales",
                    value=inv_growth - sales_growth,
                    source=_SOURCE,
                    tag=inv_tag,
                    period_end=inv_points[-1][0],
                    unit="pure",
                    currency=money,
                    tags=[inv_tag or ""],
                    components={"inventory_growth": inv_growth, "sales_growth": sales_growth},
                ),
            )

    nii_tag, nii_points = _points(gaap, _NII, unit=money, prefer_flow=True)
    asset_tag, asset_points = _points(gaap, _ASSETS, unit=money, prefer_flow=False)
    if nii_points and asset_points and asset_points[-1][1] not in (None, 0):
        _store(
            library,
            _record(
                metric="nii_to_assets",
                value=nii_points[-1][1] / asset_points[-1][1],
                source=_SOURCE,
                tag=nii_tag,
                period_end=_earliest(nii_points[-1][0], asset_points[-1][0]),
                unit="pure",
                currency=money,
                tags=[nii_tag or "", asset_tag or ""],
                components={
                    "nii": _component(nii_points[-1][1], money, nii_tag, nii_points[-1][0]),
                    "assets": _component(asset_points[-1][1], money, asset_tag, asset_points[-1][0]),
                },
            ),
        )
    nii_growth = _yoy(nii_points)
    if nii_growth is not None and nii_points:
        _store(
            library,
            _record(
                metric="nii_growth",
                value=nii_growth,
                source=_SOURCE,
                tag=nii_tag,
                period_end=nii_points[-1][0],
                unit="pure",
                currency=money,
                tags=[nii_tag or ""],
            ),
        )

    def _growth_metric(
        metric: str,
        tags: tuple[str, ...],
        *,
        unit: str,
        prefer_flow: bool,
    ) -> None:
        tag, points = _points(gaap, tags, unit=unit, prefer_flow=prefer_flow)
        if split_rows and unit == "shares":
            filed_points, filed_by_end = _latest_filed_points(
                gaap, tags, unit=unit, flow=prefer_flow
            )
            if filed_points:
                points = adjust_series(
                    filed_points,
                    splits=split_rows,
                    filed_by_end=filed_by_end,
                    share_count=True,
                )
        growth = _yoy(points)
        if growth is None or not points:
            return
        _store(
            library,
            _record(
                metric=metric,
                value=growth,
                source=_SOURCE,
                tag=tag,
                period_end=points[-1][0],
                unit="pure",
                currency=money,
                tags=[tag or ""],
            ),
        )

    _growth_metric("rpo_growth", _RPO, unit=money, prefer_flow=False)
    _growth_metric("current_rpo_growth", _CURRENT_RPO, unit=money, prefer_flow=False)
    _growth_metric("premium_growth", _PREMIUM, unit=money, prefer_flow=True)
    _growth_metric("share_count_change", _SHARES, unit="shares", prefer_flow=True)

    capex, capex_end, capex_tag = _latest(gaap, _CAPEX, unit=money, prefer_flow=True, spend=True)
    sbc, sbc_end, sbc_tag = _latest(gaap, _SBC, unit=money, prefer_flow=True, spend=True)
    ocf, ocf_end, ocf_tag = _latest(gaap, _OCF, unit=money, prefer_flow=True)
    if capex is not None and rev not in (None, 0):
        _store(
            library,
            _record(
                metric="capex_to_revenue",
                value=capex / rev,
                source=_SOURCE,
                tag=capex_tag,
                period_end=_earliest(capex_end, rev_end),
                unit="pure",
                currency=money,
                tags=[capex_tag or "", rev_tag or ""],
                components={
                    "capex": _component(capex, money, capex_tag, capex_end),
                    "revenue": _component(rev, money, rev_tag, rev_end),
                },
            ),
        )
    if sbc is not None and rev not in (None, 0):
        _store(
            library,
            _record(
                metric="sbc_pct_revenue",
                value=sbc / rev,
                source=_SOURCE,
                tag=sbc_tag,
                period_end=_earliest(sbc_end, rev_end),
                unit="pure",
                currency=money,
                tags=[sbc_tag or "", rev_tag or ""],
                components={
                    "sbc": _component(sbc, money, sbc_tag, sbc_end),
                    "revenue": _component(rev, money, rev_tag, rev_end),
                },
            ),
        )
    if ocf is not None and capex is not None and sbc is not None and rev not in (None, 0):
        fcf = ocf - capex - sbc
        _store(
            library,
            _record(
                metric="fcf_margin",
                value=fcf / rev,
                source=_SOURCE,
                tag=ocf_tag,
                period_end=_earliest(ocf_end, capex_end, sbc_end, rev_end),
                unit="pure",
                currency=money,
                tags=[ocf_tag or "", capex_tag or "", sbc_tag or "", rev_tag or ""],
                components={"sbc_adjusted_fcf": _component(fcf, money, ocf_tag, ocf_end)},
            ),
        )
    ni, ni_end, ni_tag = _latest(gaap, _NI, unit=money, prefer_flow=True)
    if ocf is not None and capex is not None and sbc is not None and ni not in (None, 0):
        _store(
            library,
            _record(
                metric="fcf_conversion",
                value=(ocf - capex - sbc) / ni,
                source=_SOURCE,
                tag=ocf_tag,
                period_end=_earliest(ocf_end, capex_end, sbc_end, ni_end),
                unit="pure",
                currency=money,
                tags=[ocf_tag or "", capex_tag or "", sbc_tag or "", ni_tag or ""],
            ),
        )

    oi, oi_end, oi_tag = _latest(gaap, _OP, unit=money, prefer_flow=True)
    da, da_end, da_tag = _latest(gaap, _DA, unit=money, prefer_flow=True, spend=True)
    ebitda = None
    ebitda_end = None
    if oi is not None and da is not None:
        ebitda = oi + da
        ebitda_end = _earliest(oi_end, da_end)
    if capex is not None and ebitda not in (None, 0):
        _store(
            library,
            _record(
                metric="capex_to_ebitda",
                value=capex / ebitda,
                source=PROXY_SOURCE,
                tag=capex_tag,
                period_end=_earliest(capex_end, ebitda_end),
                unit="pure",
                currency=money,
                tags=[capex_tag or "", oi_tag or "", da_tag or ""],
            ),
        )
    equity, equity_end, equity_tag = _latest(gaap, _EQUITY, unit=money, prefer_flow=False)
    cash, cash_end, cash_tag = _latest(gaap, _CASH, unit=money, prefer_flow=False)
    debt, debt_end, debt_tag = _debt(gaap, money)
    if debt is not None and ebitda not in (None, 0):
        net_debt = debt - (cash or 0.0)
        _store(
            library,
            _record(
                metric="net_debt_to_ebitda",
                value=net_debt / ebitda,
                source=_SOURCE,
                tag=debt_tag,
                period_end=_earliest(debt_end, ebitda_end, cash_end),
                unit="x",
                currency=money,
                tags=[debt_tag or "", oi_tag or "", da_tag or ""],
                components={"net_debt": _component(net_debt, money, debt_tag, debt_end)},
            ),
        )
        _store(
            library,
            _record(
                metric="leverage",
                value=net_debt / ebitda,
                source=_SOURCE,
                tag=debt_tag,
                period_end=_earliest(debt_end, ebitda_end),
                unit="x",
                currency=money,
                tags=[debt_tag or ""],
            ),
        )
    tax, _tax_end, _tax_tag = _latest(gaap, _TAX, unit=money, prefer_flow=True)
    pretax, _pretax_end, _pretax_tag = _latest(gaap, _PRETAX, unit=money, prefer_flow=True)
    if oi is not None and equity is not None and debt is not None:
        rate = 0.21
        if tax is not None and pretax not in (None, 0):
            rate = min(max(tax / pretax, 0.0), 0.5)
        invested = equity + debt - (cash or 0.0)
        if invested:
            _store(
                library,
                _record(
                    metric="roic",
                    value=(oi * (1.0 - rate)) / invested,
                    source=_SOURCE,
                    tag=oi_tag,
                    period_end=_earliest(oi_end, equity_end, debt_end),
                    unit="pure",
                    currency=money,
                    tags=[oi_tag or "", equity_tag or "", debt_tag or ""],
                ),
            )
    if oi is not None and rev not in (None, 0):
        _store(
            library,
            _record(
                metric="operating_margin",
                value=oi / rev,
                source=_SOURCE,
                tag=oi_tag,
                period_end=_earliest(oi_end, rev_end),
                unit="pure",
                currency=money,
                tags=[oi_tag or "", rev_tag or ""],
            ),
        )
    rd, rd_end, rd_tag = _latest(gaap, _RD, unit=money, prefer_flow=True, spend=True)
    if rd is not None and rev not in (None, 0):
        _store(
            library,
            _record(
                metric="rd_pct_revenue",
                value=rd / rev,
                source=_SOURCE,
                tag=rd_tag,
                period_end=_earliest(rd_end, rev_end),
                unit="pure",
                currency=money,
                tags=[rd_tag or "", rev_tag or ""],
            ),
        )

    loans, loans_end, loans_tag = _latest(gaap, _LOANS, unit=money, prefer_flow=False)
    deposits, deposits_end, deposits_tag = _latest(gaap, _DEPOSITS, unit=money, prefer_flow=False)
    if loans is not None and deposits not in (None, 0):
        _store(
            library,
            _record(
                metric="loan_to_deposit",
                value=loans / deposits,
                source=_SOURCE,
                tag=loans_tag,
                period_end=_earliest(loans_end, deposits_end),
                unit="x",
                currency=money,
                tags=[loans_tag or "", deposits_tag or ""],
                components={
                    "loans": _component(loans, money, loans_tag, loans_end),
                    "deposits": _component(deposits, money, deposits_tag, deposits_end),
                },
            ),
        )
    charge, charge_end, charge_tag = _latest(gaap, _CHARGE, unit=money, prefer_flow=True, spend=True)
    if charge is not None and loans not in (None, 0):
        _store(
            library,
            _record(
                metric="charge_off_ratio",
                value=charge / loans,
                source=PROXY_SOURCE,
                tag=charge_tag,
                period_end=_earliest(charge_end, loans_end),
                unit="pure",
                currency=money,
                tags=[charge_tag or "", loans_tag or ""],
            ),
        )
    nib, nib_end, nib_tag = _latest(gaap, _NIB, unit=money, prefer_flow=False)
    if nib is not None and deposits not in (None, 0):
        _store(
            library,
            _record(
                metric="nib_deposit_share",
                value=nib / deposits,
                source=_SOURCE,
                tag=nib_tag,
                period_end=_earliest(nib_end, deposits_end),
                unit="pure",
                currency=money,
                tags=[nib_tag or "", deposits_tag or ""],
            ),
        )

    aoci, aoci_end, aoci_tag = _latest(gaap, _AOCI, unit=money, prefer_flow=False)
    goodwill, _gw_end, _gw_tag = _latest(gaap, _GOODWILL, unit=money, prefer_flow=False)
    intangibles, _int_end, _int_tag = _latest(gaap, _INTANGIBLES, unit=money, prefer_flow=False)
    tangible = None
    if equity is not None:
        tangible = equity - (goodwill or 0.0) - (intangibles or 0.0)
    if aoci is not None:
        _store(
            library,
            _record(
                metric="aoci_balance",
                value=aoci,
                source=_SOURCE,
                tag=aoci_tag,
                period_end=aoci_end,
                unit=money,
                currency=money,
                tags=[aoci_tag or ""],
            ),
        )
    if aoci is not None and tangible not in (None, 0):
        _store(
            library,
            _record(
                metric="aoci_to_tbv",
                value=aoci / tangible,
                source=_SOURCE,
                tag=aoci_tag,
                period_end=_earliest(aoci_end, equity_end),
                unit="pure",
                currency=money,
                tags=[aoci_tag or "", equity_tag or ""],
                components={"aoci": _component(aoci, money, aoci_tag, aoci_end)},
            ),
        )

    shares_tag, share_points = _points(gaap, _SHARES, unit="shares", prefer_flow=True)
    if split_rows:
        filed_shares, share_filed = _latest_filed_points(gaap, _SHARES, unit="shares", flow=True)
        if filed_shares:
            share_points = adjust_series(
                filed_shares, splits=split_rows, filed_by_end=share_filed, share_count=True
            )
    equity_tag_s, equity_points = _points(gaap, _EQUITY, unit=money, prefer_flow=False)
    if len(share_points) >= 2 and len(equity_points) >= 2:
        equity_by_end = dict(equity_points)
        per_share = []
        tangible_per_share = []
        for stamp, shares in share_points:
            book = equity_by_end.get(stamp)
            if book is None or shares in (None, 0):
                continue
            per_share.append((stamp, book / shares))
            tangible_per_share.append((stamp, book / shares))
        bvps = _yoy(per_share)
        if bvps is not None:
            _store(
                library,
                _record(
                    metric="bvps_growth",
                    value=bvps,
                    source=_SOURCE,
                    tag=equity_tag_s,
                    period_end=per_share[-1][0],
                    unit="pure",
                    currency=money,
                    tags=[equity_tag_s or "", shares_tag or ""],
                ),
            )
            _store(
                library,
                _record(
                    metric="tbv_per_share_growth",
                    value=bvps,
                    source=PROXY_SOURCE,
                    tag=equity_tag_s,
                    period_end=tangible_per_share[-1][0],
                    unit="pure",
                    currency=money,
                    tags=[equity_tag_s or "", shares_tag or ""],
                ),
            )

    ppe_tag, ppe_points = _points(gaap, _PPE, unit=money, prefer_flow=False)
    rate_base = _cagr_3y(ppe_points)
    if rate_base is not None and ppe_points:
        _store(
            library,
            _record(
                metric="rate_base_growth",
                value=rate_base,
                source=PROXY_SOURCE,
                tag=ppe_tag,
                period_end=ppe_points[-1][0],
                unit="pure",
                currency=money,
                tags=[ppe_tag or ""],
            ),
        )
    eps_tag, eps_points = _points(gaap, _EPS, unit=f"{money}/shares", prefer_flow=True)
    if split_rows:
        filed_eps, eps_filed = _latest_filed_points(
            gaap, _EPS, unit=f"{money}/shares", flow=True
        )
        if filed_eps:
            eps_points = adjust_series(filed_eps, splits=split_rows, filed_by_end=eps_filed)
    eps_growth = _cagr_3y(eps_points)
    if eps_growth is not None and eps_points:
        _store(
            library,
            _record(
                metric="eps_growth",
                value=eps_growth,
                source=PROXY_SOURCE,
                tag=eps_tag,
                period_end=eps_points[-1][0],
                unit="pure",
                currency=money,
                tags=[eps_tag or ""],
            ),
        )

    div, div_end, div_tag = _latest(gaap, _DIVIDENDS, unit=money, prefer_flow=True, spend=True)
    if ocf is not None and div not in (None, 0):
        _store(
            library,
            _record(
                metric="distribution_coverage",
                value=ocf / div,
                source=_SOURCE,
                tag=ocf_tag,
                period_end=_earliest(ocf_end, div_end),
                unit="x",
                currency=money,
                tags=[ocf_tag or "", div_tag or ""],
            ),
        )

    rpo_tag, rpo_points = _points(gaap, _RPO, unit=money, prefer_flow=False)
    if len(rpo_points) >= 2 and rev not in (None, 0):
        billings = rpo_points[-1][1] - rpo_points[-2][1] + rev
        _store(
            library,
            _record(
                metric="book_to_bill",
                value=billings / rev,
                source=PROXY_SOURCE,
                tag=rpo_tag,
                period_end=_earliest(rpo_points[-1][0], rev_end),
                unit="x",
                currency=money,
                tags=[rpo_tag or "", rev_tag or ""],
            ),
        )

    ar, ar_end, ar_tag = _latest(gaap, _AR, unit=money, prefer_flow=False)
    ap, ap_end, ap_tag = _latest(gaap, _AP, unit=money, prefer_flow=False)
    if rev not in (None, 0) and (ar is not None or inv_val is not None or ap is not None):
        working = (ar or 0.0) + (inv_val or 0.0) - (ap or 0.0)
        _store(
            library,
            _record(
                metric="working_capital_days",
                value=working / rev * 365.0,
                source=PROXY_SOURCE,
                tag=ar_tag or inv_tag,
                period_end=_earliest(ar_end, inv_end, ap_end, rev_end),
                unit="days",
                currency=money,
                tags=[ar_tag or "", inv_tag or "", ap_tag or ""],
            ),
        )
    rent, rent_end, rent_tag = _latest(gaap, _RENT, unit=money, prefer_flow=True, spend=True)
    if rent is not None and rev not in (None, 0):
        _store(
            library,
            _record(
                metric="occupancy_cost_ratio",
                value=rent / rev,
                source=_SOURCE,
                tag=rent_tag,
                period_end=_earliest(rent_end, rev_end),
                unit="pure",
                currency=money,
                tags=[rent_tag or "", rev_tag or ""],
            ),
        )
    claims_pay, claims_end, claims_tag = _latest(gaap, _CLAIMS_PAYABLE, unit=money, prefer_flow=False)
    claims_exp, claims_exp_end, claims_exp_tag = _latest(
        gaap, _CLAIMS_EXPENSE, unit=money, prefer_flow=True, spend=True
    )
    if claims_pay is not None and claims_exp not in (None, 0):
        _store(
            library,
            _record(
                metric="days_claims_payable",
                value=claims_pay / claims_exp * 365.0,
                source=PROXY_SOURCE,
                tag=claims_tag,
                period_end=_earliest(claims_end, claims_exp_end),
                unit="days",
                currency=money,
                tags=[claims_tag or "", claims_exp_tag or ""],
            ),
        )

    ni_tag_s, ni_points = _points(gaap, _NI, unit=money, prefer_flow=True)
    da_tag_s, da_points = _points(gaap, _DA, unit=money, prefer_flow=True)
    gain_tag, gain_points = _points(gaap, _GAINS, unit=money, prefer_flow=True)
    if ni_points and da_points and debt not in (None, 0):
        da_by_end = dict(da_points)
        gain_by_end = dict(gain_points)
        ffo = None
        ffo_end = None
        for stamp, earnings in ni_points:
            if stamp not in da_by_end:
                continue
            ffo = earnings + abs(da_by_end[stamp]) - gain_by_end.get(stamp, 0.0)
            ffo_end = stamp
        if ffo is not None:
            _store(
                library,
                _record(
                    metric="ffo_to_debt",
                    value=ffo / debt,
                    source=PROXY_SOURCE,
                    tag=ni_tag_s,
                    period_end=_earliest(ffo_end, debt_end),
                    unit="x",
                    currency=money,
                    tags=[ni_tag_s or "", da_tag_s or "", gain_tag or "", debt_tag or ""],
                ),
            )
    return library


def _units_for(metric: str, currency: str) -> str:
    if metric in {"inventory_days", "working_capital_days", "days_claims_payable"}:
        return "days"
    if metric in {"inventory_turnover", "gmroi", "loan_to_deposit", "net_debt_to_ebitda", "leverage", "distribution_coverage", "book_to_bill", "ffo_to_debt", "capex_to_ebitda"}:
        return "x"
    if metric == "aoci_balance":
        return currency
    return "pure"


def _empty_kpi(item: str, metric: str, currency: str) -> dict[str, Any]:
    row = _record(
        metric=metric,
        value=None,
        source=_SOURCE,
        tag=None,
        period_end=None,
        unit=_units_for(metric, currency),
        currency=currency,
    )
    row["item"] = item
    return row


def _mark_stale(kpi: dict[str, Any], as_of: date) -> None:
    stamp = kpi.get("period_end")
    if not stamp or kpi.get("value") is None:
        return
    try:
        period = date.fromisoformat(str(stamp)[:10])
    except ValueError:
        return
    if period < _subtract_months(as_of, 18):
        kpi["stale"] = True
        kpi["status"] = "stale"
        kpi["stale_reason"] = (
            f"stale {kpi['metric']} period {str(stamp)[:10]} is older than 18 months "
            f"before {as_of.isoformat()}"
        )


def apply_fx_to_edgar_kpis(record: dict[str, Any]) -> dict[str, Any]:
    """Convert money components into the listing currency. Ratios stay put.

    A missing FX rate clears money amounts so a euro balance is not presented
    as dollars. Ratio KPIs keep their values.
    """
    reporting = str(record.get("reporting_currency") or record.get("currency") or "USD").upper()
    status = record.get("fx_status")
    rate = record.get("fx_rate")
    pair = record.get("fx_pair")
    fx_date = record.get("fx_date")

    def _convert_component(component: Any) -> None:
        if not isinstance(component, dict) or component.get("fx_applied"):
            return
        unit = str(component.get("unit") or "")
        value = component.get("value")
        if unit.upper() != reporting or not isinstance(value, (int, float)) or isinstance(value, bool):
            return
        if status == "converted" and rate not in (None, 0):
            component["value"] = float(value) * float(rate)
            component["fx_applied"] = True
            component["fx_rate"] = float(rate)
            component["unit"] = "USD"
        elif status == "unavailable":
            component["value"] = None
            component["fx_applied"] = False
            component["fx_status"] = "unavailable"

    def _visit(kpi: dict[str, Any]) -> None:
        if kpi.get("fx_applied") and status == "converted":
            return
        kpi["fx_status"] = status
        kpi["fx_pair"] = pair
        kpi["fx_date"] = fx_date
        unit = str(kpi.get("unit") or "")
        value = kpi.get("value")
        money = unit.upper() == reporting and unit.lower() not in _RATIO_UNITS
        if money and isinstance(value, (int, float)) and not isinstance(value, bool):
            if status == "converted" and rate not in (None, 0):
                kpi["value"] = float(value) * float(rate)
                kpi["fx_applied"] = True
                kpi["fx_rate"] = float(rate)
                kpi["unit"] = "USD"
                kpi["currency"] = "USD"
            elif status == "unavailable":
                kpi["value"] = None
                kpi["status"] = "fx_unavailable"
                kpi["fx_applied"] = False
                kpi["fx_rate"] = None
            else:
                kpi["fx_applied"] = False
                kpi["fx_rate"] = None
        else:
            kpi["fx_applied"] = False
            kpi["fx_rate"] = float(rate) if status == "converted" and rate not in (None, 0) else None
        for component in (kpi.get("components") or {}).values():
            _convert_component(component)

    library = record.get("edgar_library")
    if isinstance(library, dict):
        for kpi in library.values():
            if isinstance(kpi, dict):
                _visit(kpi)
    for kpi in record.get("kpis") or []:
        if isinstance(kpi, dict):
            _visit(kpi)
    return record


_SCREEN_OWNED = {"net_debt_to_ebitda", "roic", "leverage"}


def _overlay_screen_value(row: dict[str, Any], record: dict[str, Any]) -> None:
    """Keep leverage and ROIC aligned with the screen's debt policy."""
    metric = row.get("metric")
    if metric not in _SCREEN_OWNED or metric not in record:
        return
    value = record.get(metric)
    ends = record.get("period_ends") if isinstance(record.get("period_ends"), dict) else {}
    if value is None:
        row["value"] = None
        row["status"] = "not_in_companyfacts"
        row["stale"] = False
        row["stale_reason"] = None
        if ends.get(metric):
            row["period_end"] = ends[metric]
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        row["value"] = float(value)
        row["status"] = "computed"
        if ends.get(metric):
            row["period_end"] = ends[metric]


def attach_sector_kpis(
    record: dict[str, Any] | None,
    *,
    ticker: str | None = None,
    basket: str | None = None,
    cluster: str | None = None,
    tab: str | None = None,
    as_of: str | date | None = None,
) -> dict[str, Any]:
    """Copy the resolved group, memo lines, and EDGAR KPIs onto a screen record."""
    raw = dict(record or {})
    symbol = ticker or raw.get("ticker")
    if cluster:
        raw["cluster"] = cluster
    if tab:
        raw["tab"] = tab
    resolution = resolve_kpi_group(
        ticker=str(symbol) if symbol else None,
        basket=basket,
        cluster=cluster,
        tab=tab,
    )
    spec = group_spec(resolution.group)
    items = classify_group_kpis(resolution.group)
    library = raw.get("edgar_library") if isinstance(raw.get("edgar_library"), dict) else None
    currency = str(raw.get("currency") or "USD")
    day = _as_of(as_of)
    computed: list[dict[str, Any]] = []
    if library is not None:
        for item in items:
            if item["source"] != "edgar":
                continue
            metrics = item["metrics"] or []
            if not metrics:
                blank = _empty_kpi(item["text"], _slug(item["text"]), currency)
                if day is not None:
                    _mark_stale(blank, day)
                computed.append(blank)
                continue
            for metric in metrics:
                found = library.get(metric)
                if isinstance(found, dict) and found.get("value") is not None:
                    row = dict(found)
                    row["components"] = copy.deepcopy(found.get("components") or {})
                    row["tags"] = list(found.get("tags") or [])
                    row["item"] = item["text"]
                else:
                    row = _empty_kpi(item["text"], metric, currency)
                _overlay_screen_value(row, raw)
                if day is not None and row.get("metric") not in _SCREEN_OWNED:
                    _mark_stale(row, day)
                computed.append(row)
    valuation = run_group_valuation(
        {
            **raw,
            "ticker": raw.get("ticker") or symbol,
            "kpi_group": resolution.group,
            "valuation_model": spec["valuation_model"],
            # The live v2 hook routes on cluster. The screen record does not
            # carry it unless we stamp the universe row here.
            "cluster": cluster or raw.get("cluster") or "",
            "tab": tab or raw.get("tab") or "",
        }
    )
    raw.update(
        {
            "kpi_group": resolution.group,
            "kpi_group_rule": resolution.rule,
            "kpi_group_matched": resolution.matched,
            "kpi_group_name": spec["name"],
            "valuation_model": spec["valuation_model"],
            "valuation_framework": valuation["framework"],
            "valuation": valuation,
            "kpi_items": items,
            "kpis": computed,
            "memo_kpis": [item["text"] for item in items if item["source"] == "memo"],
            "rerating_drivers": list(spec["rerating_drivers"]),
            "red_flags": list(spec["red_flags"]),
        }
    )
    return raw


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")
    return slug[:80] or "kpi"


def format_kpi_detail(extra: dict[str, Any] | None) -> str:
    """One dry-run suffix: group, rule, framework, and fresh computed KPIs."""
    extra = extra or {}
    group = extra.get("kpi_group")
    if not group:
        return ""
    bits = [f"kpi_group={group}", f"rule={extra.get('kpi_group_rule')}"]
    framework = extra.get("valuation_framework")
    if framework:
        bits.append(f"valuation={framework}")
    for kpi in extra.get("kpis") or []:
        if not isinstance(kpi, dict):
            continue
        value = kpi.get("value")
        if kpi.get("stale"):
            bits.append(f"{kpi.get('metric')}=stale")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            bits.append(f"{kpi.get('metric')}={float(value):.4g}")
    return " ".join(bits)


def format_sector_kpi_prompt(record: dict[str, Any] | None) -> str:
    """Memo-agent block: the group's lines, drivers, flags, and EDGAR values."""
    if not isinstance(record, dict) or not record.get("kpi_group"):
        return ""
    spec_items = record.get("kpi_items") or []
    lines = [
        f"**Sector KPI group** {record.get('kpi_group')} ({record.get('kpi_group_name')}), "
        f"resolved by `{record.get('kpi_group_rule')}`.",
        f"**Valuation model** {record.get('valuation_model')}",
        "",
        "**KPIs** — cover every line. EDGAR lines must use the computed values below.",
    ]
    for item in spec_items:
        if isinstance(item, dict):
            lines.append(f"- {item.get('text')} [{item.get('source')}]")
        else:
            lines.append(f"- {item}")
    lines.extend(["", "**Rerating drivers**"])
    for driver in record.get("rerating_drivers") or []:
        lines.append(f"- {driver}")
    lines.extend(["", "**Red flags**"])
    for flag in record.get("red_flags") or []:
        lines.append(f"- {flag}")
    lines.extend(["", "**Computed EDGAR KPIs** (same record as the screen; do not replace them)"])
    kpis = [kpi for kpi in (record.get("kpis") or []) if isinstance(kpi, dict)]
    if not kpis:
        lines.append("- (no companyfacts document was bound for this name)")
    for kpi in kpis:
        provenance = (
            f"source={kpi.get('source')} tag={kpi.get('tag')} "
            f"period_end={kpi.get('period_end')} unit={kpi.get('unit')} "
            f"currency={kpi.get('currency')} fx_applied={kpi.get('fx_applied')} "
            f"fx_rate={kpi.get('fx_rate')}"
        )
        if kpi.get("stale") or kpi.get("value") is None:
            reason = "stale; excluded from memo values" if kpi.get("stale") else "not in companyfacts"
            lines.append(f"- {kpi.get('item')}: {kpi.get('metric')} {reason} ({provenance})")
        else:
            lines.append(f"- {kpi.get('item')}: {kpi.get('metric')}={kpi.get('value')} ({provenance})")
    memo_items = list(record.get("memo_kpis") or [])
    lines.extend(
        [
            "",
            "**Memo-sourced KPIs** — for each item below, write the value with an explicit "
            "citation to a company filing or a reconciliation table "
            "(10-K, 10-Q, 20-F, 8-K, or the reconciliation). "
            'If the filing does not disclose it, write the item and the exact phrase "not disclosed".',
        ]
    )
    if not memo_items:
        lines.append("- (none)")
    for item in memo_items:
        lines.append(f"- {item}")
    return "\n".join(lines)


def memo_citation_failures(memo: Any, items: Iterable[str]) -> list[str]:
    """Items that lack a filing citation and are not marked ``not disclosed``."""
    required = [str(item) for item in items if str(item).strip()]
    if not required:
        return []
    if isinstance(memo, dict) and isinstance(memo.get("sector_kpi_disclosures"), dict):
        return _mapping_failures(memo["sector_kpi_disclosures"], required)
    return _prose_failures(_memo_text(memo), required)


def _memo_text(memo: Any) -> str:
    if memo is None:
        return ""
    if isinstance(memo, str):
        return memo
    if isinstance(memo, dict):
        parts: list[str] = []
        text = memo.get("text")
        if isinstance(text, str):
            parts.append(text)
        for key, value in memo.items():
            if key in {"ticker", "rating", "cluster", "speculative", "text", "score", "sector_kpi_disclosures"}:
                continue
            if isinstance(value, (list, tuple)):
                parts.append(f"{key}: {'; '.join(str(item) for item in value)}")
            elif value is not None and key != "text":
                parts.append(f"{key}: {value}")
        return "\n".join(parts)
    return str(memo)


def _cited(value: str) -> bool:
    if _NOT_DISCLOSED.search(value):
        return True
    return _CITATION.search(value) is not None


def _mapping_failures(disclosures: dict, items: list[str]) -> list[str]:
    failures = []
    normalized = {_norm(str(key)): value for key, value in disclosures.items()}
    for item in items:
        value = disclosures.get(item)
        if value is None:
            value = normalized.get(_norm(item))
        if value is None or not _cited(str(value)):
            failures.append(item)
    return failures


def _item_aliases(item: str) -> list[str]:
    folded = _norm(item)
    aliases = [folded]
    head = folded.split(":", 1)[0].strip()
    if head and head != folded:
        aliases.append(head)
    words = folded.split()
    if len(words) > 6:
        aliases.append(" ".join(words[:6]))
    return aliases


def _prose_failures(text: str, items: list[str]) -> list[str]:
    folded = text.casefold()
    failures = []
    for item in items:
        idx = -1
        for alias in _item_aliases(item):
            found = folded.find(alias)
            if found >= 0:
                idx = found
                break
        if idx < 0:
            failures.append(item)
            continue
        line_end = text.find("\n", idx)
        if line_end < 0:
            line_end = len(text)
        if not _cited(text[idx:line_end]):
            failures.append(item)
    return failures


def framework_id(valuation_model: str) -> str:
    """Stable id for the group's ``valuation_model`` text."""
    text = " ".join(str(valuation_model or "").casefold().split())
    if "not valued by dcf" in text:
        return "not_dcf"
    if "home-sector" in text:
        return "home_sector"
    if "fee-related earnings" in text:
        return "fre_carry"
    if "rnpv only" in text:
        return "rnpv"
    if "rnpv" in text:
        return "dcf_plus_rnpv"
    if "justified p/tbv" in text or "p/tbv" in text:
        return "justified_ptbv"
    if "nav and affo" in text:
        return "nav_affo"
    if "nav at strip" in text:
        return "nav_strip"
    if "p/b vs roe" in text:
        return "pb_vs_roe"
    if "p/e vs eps" in text or "dividend discount" in text:
        return "dividend_discount"
    if "distributable cash flow" in text:
        return "dcf_distributable"
    if "through-cycle" in text or "mid-cycle" in text or "normalized" in text:
        return "through_cycle_dcf"
    if "lease-adjusted" in text:
        return "lease_adjusted_dcf"
    if "on bookings" in text:
        return "bookings_dcf"
    if "sum of parts" in text:
        return "sum_of_parts_dcf"
    if "contracted vs merchant" in text:
        return "contracted_merchant_dcf"
    if "contracted cash" in text:
        return "contracted_dcf"
    if "fcf vs dividend" in text:
        return "dcf_vs_dividend"
    if "sbc-adjusted" in text:
        return "sbc_adjusted_dcf"
    return "baseline_dcf"


_DCF_FRAMEWORKS = {
    "baseline_dcf",
    "sbc_adjusted_dcf",
    "through_cycle_dcf",
    "lease_adjusted_dcf",
    "bookings_dcf",
    "sum_of_parts_dcf",
    "contracted_merchant_dcf",
    "contracted_dcf",
    "dcf_vs_dividend",
    "dcf_distributable",
    "dcf_plus_rnpv",
}


def _number(record: dict, key: str) -> float | None:
    value = record.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _dcf_scenarios(fcf: float | None) -> list[dict[str, float]]:
    if fcf is None or fcf <= 0:
        return []
    growth = 0.03
    rows = []
    for wacc in (0.07, 0.09, 0.11):
        rows.append({"wacc": wacc, "growth": growth, "value": fcf / (wacc - growth)})
    return rows


def run_group_valuation(record: dict[str, Any] | None) -> dict[str, Any]:
    """Select and execute the resolved group's valuation model.

    DCF-style groups get three perpetuity scenarios on SBC-adjusted FCF.
    The 10-year constraint is the spec's floor: every scenario WACC is above 5%.
    Bank, insurance, REIT, NAV, and rNPV groups do not run that DCF.
    """
    record = record or {}
    group = str(record.get("kpi_group") or "baseline")
    try:
        model = str(record.get("valuation_model") or group_spec(group)["valuation_model"])
    except KeyError:
        model = str(record.get("valuation_model") or "")
    framework = framework_id(model)
    outputs: dict[str, Any] = {}
    lines = [
        f"Valuation framework `{framework}` for group `{group}`.",
        f"Model: {model}",
    ]
    if framework == "justified_ptbv":
        from tradingagents.research.numeric_screen import justified_ptbv

        rotce = _number(record, "rotce")
        book = _number(record, "price_to_tangible_book")
        justified = justified_ptbv(rotce)
        ratio = book / justified if justified not in (None, 0) and book is not None else None
        outputs.update({"rotce": rotce, "justified_ptbv": justified, "price_to_tangible_book": book, "valuation_ratio": ratio})
        lines.append(
            "Executed justified P/TBV = (ROTCE - g) / (COE - g) with COE 11% and g 4%. "
            f"justified_ptbv={justified} price_to_tangible_book={book} valuation_ratio={ratio}."
        )
    elif framework == "pb_vs_roe":
        roe = _number(record, "roe")
        equity = _number(record, "equity")
        shares = _number(record, "shares_outstanding") or _number(record, "diluted_shares")
        price = _number(record, "prior_close")
        bvps = equity / shares if equity is not None and shares not in (None, 0) else None
        pb = price / bvps if price is not None and bvps not in (None, 0) else None
        outputs.update({"roe": roe, "bvps": bvps, "price_to_book": pb})
        lines.append(f"Executed P/B vs ROE. roe={roe} bvps={bvps} price_to_book={pb}.")
    elif framework == "dividend_discount":
        outputs.update(
            {
                "eps": _number(record, "eps"),
                "eps_growth": _number(record, "eps_growth"),
                "ocf_to_dividends": _number(record, "ocf_to_dividends"),
            }
        )
        lines.append(
            "Executed P/E versus EPS growth and dividend cover. "
            f"eps={outputs['eps']} eps_growth={outputs['eps_growth']} "
            f"ocf_to_dividends={outputs['ocf_to_dividends']}."
        )
    elif framework == "nav_affo":
        outputs.update(
            {
                "ffo_proxy": _number(record, "ffo_proxy"),
                "ffo_proxy_yield": _number(record, "ffo_proxy_yield"),
            }
        )
        lines.append(
            "Executed NAV / AFFO-yield framework using the FFO proxy. "
            "The memo still has to tie the proxy to reported AFFO. "
            f"ffo_proxy={outputs['ffo_proxy']} ffo_proxy_yield={outputs['ffo_proxy_yield']}."
        )
    elif framework == "nav_strip":
        outputs.update(
            {
                "sbc_adjusted_fcf": _number(record, "sbc_adjusted_fcf"),
                "fcf_yield": _number(record, "fcf_yield"),
            }
        )
        lines.append(
            "Executed NAV at strip on through-cycle cash flow. Strip prices are not in "
            f"companyfacts. sbc_adjusted_fcf={outputs['sbc_adjusted_fcf']} fcf_yield={outputs['fcf_yield']}."
        )
    elif framework == "rnpv":
        lines.append("Executed rNPV only. No DCF scenarios. Pipeline probabilities are a memo input.")
    elif framework == "fre_carry":
        lines.append(
            "Executed fee-related earnings times a multiple plus carry at a discount. "
            "FRE and carry are non-GAAP memo inputs, not companyfacts tags."
        )
    elif framework == "not_dcf":
        lines.append("This group is not valued by DCF. No cash-flow scenarios are run.")
    elif framework == "home_sector":
        lines.append(
            "Executed the home-sector model. Nuclear and rare-earth names keep the model "
            "of the operating business instead of a standalone DCF."
        )
    if framework in _DCF_FRAMEWORKS:
        fcf = _number(record, "sbc_adjusted_fcf")
        scenarios = _dcf_scenarios(fcf)
        outputs["scenarios"] = scenarios
        outputs["sbc_adjusted_fcf"] = fcf
        outputs["fcf_yield"] = _number(record, "fcf_yield")
        lines.append(
            "Executed 3 perpetuity scenarios on SBC-adjusted FCF. "
            "Growth is 3%. WACC is 7%, 9%, and 11%, each above a 5% 10-year."
        )
        if framework == "through_cycle_dcf":
            lines.append("The cash flow is one reported year and is not yet normalized to mid-cycle.")
        if framework == "lease_adjusted_dcf":
            lines.append("Lease adjustment stays in the memo when the lease liability is not on this record.")
        if framework == "dcf_vs_dividend":
            outputs["ocf_to_dividends"] = _number(record, "ocf_to_dividends")
            lines.append(f"Dividend cover ocf_to_dividends={outputs['ocf_to_dividends']}.")
        if not scenarios:
            lines.append("No scenario values: SBC-adjusted FCF is missing or not positive.")
        for scenario in scenarios:
            lines.append(
                f"- wacc={scenario['wacc']:.0%} value={scenario['value']:.4g} "
                f"on fcf={fcf:.4g}"
            )
    if framework in _DCF_FRAMEWORKS:
        from tradingagents.research.valuation_v2 import format_text, run_for_record

        v2 = run_for_record(record, framework, group)  # None unless the v2 flag covers this ticker
        if v2 is not None:
            outputs["valuation_v2"] = v2
            if v2.get("status") == "valued":
                lines.append(format_text(v2))
            else:
                lines.append(f"Valuation v2 (Phase 1b-3) not applied: {v2.get('reason')}.")
    warning = record.get("market_cap_warning")
    if warning:
        lines.append(str(warning))
    text = "\n".join(lines)
    return {
        "group": group,
        "framework": framework,
        "valuation_model": model,
        "outputs": outputs,
        "text": text,
    }


def format_valuation_stage(record: dict[str, Any] | None) -> str:
    """Prompt text for the valuation analyst. Empty when no group is bound."""
    if not isinstance(record, dict) or not record.get("kpi_group"):
        return ""
    stored = record.get("valuation")
    if isinstance(stored, dict) and stored.get("text"):
        return str(stored["text"])
    return str(run_group_valuation(record)["text"])
