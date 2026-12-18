"""Sector KPI layer: resolve each ticker to a KPI group and compute the
EDGAR-sourced KPIs for that group.

``config/sector_kpis.yaml`` is the spec (exported from the watchlist Sheet's
"Sector KPIs" tab). Each group lists its valuation model, KPIs, re-rating
drivers and red flags. This module covers two things:

1. ``resolve_group`` maps a universe row to one group key.
2. ``compute_sector_kpis`` computes the KPIs that standard SEC XBRL
   companyfacts can supply for that group. Every value carries provenance
   (source, XBRL tag, fiscal period end). KPIs the spec marks for the memo
   (deposit beta, NRR, AISC, sales per square foot, ...) are not estimated
   here: they are listed under ``memo_required`` for the memo agents.

No LLM and no network: callers pass the companyfacts document they already
fetched for the numeric screen.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from tradingagents.dataflows.sec_companyfacts import _gaap, _money_unit, _points_for_tag

SOURCE = "sec_edgar"

# --- XBRL tag candidates (newest-period tag wins, as in the screen) ---------
_REVENUE = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "SalesRevenueNet",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
)
_COGS = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold")
_GROSS_PROFIT = ("GrossProfit",)
_INVENTORY = ("InventoryNet", "InventoryFinishedGoodsNetOfReserves")
_RPO = ("RevenueRemainingPerformanceObligation",)
_CAPEX = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")
_SBC = ("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense")
_LOANS = (
    "LoansAndLeasesReceivableNetReportedAmount",
    "LoansAndLeasesReceivableNetOfDeferredIncome",
    "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
)
_DEPOSITS = ("Deposits",)
_AOCI = ("AccumulatedOtherComprehensiveIncomeLossNetOfTax",)
_EQUITY = ("StockholdersEquity",)

# KPI ids computed for every group, and the extra ids per group.
BASE_KPIS = ("revenue_growth_yoy", "capex_to_revenue", "sbc_pct_revenue")
GROUP_KPIS: dict[str, tuple[str, ...]] = {
    "semis": (
        "gross_margin",
        "gross_margin_vs_5y_range",
        "inventory_days",
        "inventory_vs_sales_growth",
        "rpo_growth_yoy",
    ),
    "software": ("gross_margin", "rpo_growth_yoy"),
    "internet_platforms": ("gross_margin",),
    "retail": (
        "gross_margin",
        "gross_margin_change",
        "inventory_days",
        "inventory_turnover",
        "gmroi",
        "inventory_vs_sales_growth",
    ),
    "auto_parts": ("gross_margin", "inventory_days", "inventory_turnover", "gmroi"),
    "staples": ("gross_margin", "gross_margin_change", "inventory_days"),
    "industrials": (
        "gross_margin",
        "inventory_days",
        "inventory_vs_sales_growth",
        "rpo_growth_yoy",
    ),
    "aero_defense": ("gross_margin", "rpo_growth_yoy"),
    "devices_tools": ("gross_margin", "inventory_days", "rpo_growth_yoy"),
    "drug_distributors": ("gross_margin", "inventory_days"),
    "pharma_large": ("gross_margin",),
    "banks": ("loan_to_deposit", "aoci_to_equity"),
}

# Financials: revenue-based ratios are not meaningful for banks.
_NO_BASE = {"banks", "insurers"}


@dataclass
class KPIValue:
    value: float | None
    source: str = SOURCE
    tags: tuple[str, ...] = ()
    period_end: str | None = None
    reason: str | None = None  # set when value is None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "value": self.value,
            "source": self.source,
            "tags": list(self.tags),
            "period_end": self.period_end,
        }
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass
class SectorKPIResult:
    ticker: str
    group: str
    valuation_model: str
    kpis: dict[str, KPIValue] = field(default_factory=dict)
    memo_required: list[str] = field(default_factory=list)
    rerating_drivers: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "group": self.group,
            "valuation_model": self.valuation_model,
            "kpis": {name: kpi.as_dict() for name, kpi in self.kpis.items()},
            "memo_required": self.memo_required,
            "rerating_drivers": self.rerating_drivers,
            "red_flags": self.red_flags,
        }


# --- spec loading and group resolution --------------------------------------


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def spec_path(config: Mapping[str, Any] | None = None) -> Path:
    configured = (config or {}).get("sector_kpis_file")
    return Path(configured) if configured else _repo_root() / "config" / "sector_kpis.yaml"


def load_spec(
    path: str | Path | None = None, config: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Read the KPI spec. A missing file raises; there is no silent default."""
    p = Path(path) if path else spec_path(config)
    if not p.exists():
        raise FileNotFoundError(f"sector KPI spec not found: {p}")
    with p.open(encoding="utf-8") as handle:
        spec = yaml.safe_load(handle) or {}
    if "groups" not in spec or "baseline" not in spec["groups"]:
        raise ValueError(f"{p} must define groups including 'baseline'")
    return spec


def _field(row: Any, name: str) -> str:
    if isinstance(row, Mapping):
        return str(row.get(name) or "")
    return str(getattr(row, name, "") or "")


def resolve_group(row: Any, spec: Mapping[str, Any]) -> str:
    """Map a universe row (UniverseRow or dict) to a KPI group key.

    Order: Basket 2 in a biotech tab -> biotech_basket2; then
    tab_cluster_map ("Tab/Cluster", for clusters shared across tabs); then
    cluster_map; then tab_map; then baseline.
    """
    resolution = spec.get("resolution") or {}
    groups = spec.get("groups") or {}
    tab, cluster = _field(row, "tab"), _field(row, "cluster")
    basket, status = _field(row, "basket").strip().lower(), _field(row, "status").strip().lower()
    speculative = basket in {"2", "basket 2", "basket_2"} or status == "basket 2"
    if speculative and tab in set(resolution.get("basket2_tabs") or ()):
        return "biotech_basket2"
    group = (
        (resolution.get("tab_cluster_map") or {}).get(f"{tab}/{cluster}")
        or (resolution.get("cluster_map") or {}).get(cluster)
        or (resolution.get("tab_map") or {}).get(tab)
    )
    return group if group in groups else "baseline"


# --- KPI computation ---------------------------------------------------------


def _series(
    gaap: dict, tags: tuple[str, ...], unit: str, *, flow: bool
) -> tuple[list[tuple[str, float]], str | None]:
    """Newest-period series across candidate tags, plus the tag that won."""
    best: list[tuple[str, float]] = []
    best_tag: str | None = None
    for tag in tags:
        points = _points_for_tag(gaap, tag, unit=unit, flow=flow)
        if points and (not best or points[-1][0] > best[-1][0]):
            best, best_tag = points, tag
    return best, best_tag


def _missing(*names: str) -> KPIValue:
    return KPIValue(None, reason="missing " + ", ".join(names))


def _ratio(num: float | None, den: float | None) -> float | None:
    if num is None or den in (None, 0):
        return None
    return num / den


def _growth(points: list[tuple[str, float]]) -> float | None:
    if len(points) < 2 or points[-2][1] == 0:
        return None
    return (points[-1][1] - points[-2][1]) / abs(points[-2][1])


def _cogs_series(
    gaap: dict, unit: str, revenue: dict[str, float]
) -> tuple[dict[str, float], tuple[str, ...]]:
    cogs, tag = _series(gaap, _COGS, unit, flow=True)
    if cogs:
        return dict(cogs), (tag,) if tag else ()
    gross, gtag = _series(gaap, _GROSS_PROFIT, unit, flow=True)
    derived = {end: revenue[end] - gp for end, gp in gross if end in revenue}
    return derived, tuple(t for t in (gtag,) if t)


def compute_sector_kpis(
    ticker: str, row: Any, payload: Mapping[str, Any] | None, spec: Mapping[str, Any]
) -> SectorKPIResult:
    group = resolve_group(row, spec)
    gspec = (spec.get("groups") or {}).get(group) or {}
    result = SectorKPIResult(
        ticker=ticker.strip().upper(),
        group=group,
        valuation_model=str(gspec.get("valuation_model") or ""),
        rerating_drivers=list(gspec.get("rerating_drivers") or []),
        red_flags=list(gspec.get("red_flags") or []),
    )
    wanted = (() if group in _NO_BASE else BASE_KPIS) + GROUP_KPIS.get(group, ())
    gaap = _gaap(dict(payload or {}))
    if not gaap:
        for name in wanted:
            result.kpis[name] = KPIValue(None, reason="no fundamentals source")
    else:
        unit = _money_unit(gaap)
        _fill(result, wanted, gaap, unit)
    # Everything in the spec beyond what EDGAR supplied is the memo's job.
    computed = {name for name, kpi in result.kpis.items() if kpi.value is not None}
    result.memo_required = [k for k in (gspec.get("kpis") or []) if not _covered(k, computed)]
    return result


def _covered(spec_kpi: str, computed: set[str]) -> bool:
    text = spec_kpi.lower()
    hints = {
        "inventory_days": "inventory turnover and days",
        "gmroi": "gmroi",
        "loan_to_deposit": "loan-to-deposit",
        "aoci_to_equity": "aoci",
        "capex_to_revenue": "capex / revenue",
    }
    return any(name in computed and hint in text for name, hint in hints.items())


def _fill(result: SectorKPIResult, wanted: tuple[str, ...], gaap: dict, unit: str) -> None:
    rev_pts, rev_tag = _series(gaap, _REVENUE, unit, flow=True)
    revenue = dict(rev_pts)
    rev_end = rev_pts[-1][0] if rev_pts else None
    rev_now = rev_pts[-1][1] if rev_pts else None
    k = result.kpis

    def tags(*names: str | None) -> tuple[str, ...]:
        return tuple(n for n in names if n)

    if "revenue_growth_yoy" in wanted:
        g = _growth(rev_pts)
        k["revenue_growth_yoy"] = (
            KPIValue(g, tags=tags(rev_tag), period_end=rev_end)
            if g is not None
            else _missing("revenue history")
        )

    if "capex_to_revenue" in wanted:
        capex, ctag = _series(gaap, _CAPEX, unit, flow=True)
        val = _ratio(abs(capex[-1][1]) if capex else None, rev_now)
        k["capex_to_revenue"] = (
            KPIValue(val, tags=tags(ctag, rev_tag), period_end=rev_end)
            if val is not None
            else _missing("capex or revenue")
        )

    if "sbc_pct_revenue" in wanted:
        sbc, stag = _series(gaap, _SBC, unit, flow=True)
        val = _ratio(abs(sbc[-1][1]) if sbc else None, rev_now)
        k["sbc_pct_revenue"] = (
            KPIValue(val, tags=tags(stag, rev_tag), period_end=rev_end)
            if val is not None
            else _missing("SBC or revenue")
        )

    needs_cogs = {
        "gross_margin",
        "gross_margin_change",
        "gross_margin_vs_5y_range",
        "inventory_days",
        "inventory_turnover",
        "gmroi",
    }
    cogs, cogs_tags = _cogs_series(gaap, unit, revenue) if needs_cogs & set(wanted) else ({}, ())
    margins = {
        end: (revenue[end] - c) / revenue[end] for end, c in cogs.items() if revenue.get(end)
    }
    margin_ends = sorted(margins)

    if "gross_margin" in wanted:
        if margin_ends:
            end = margin_ends[-1]
            k["gross_margin"] = KPIValue(
                margins[end], tags=tags(rev_tag, *cogs_tags), period_end=end
            )
        else:
            k["gross_margin"] = _missing("revenue or cost of revenue")

    if "gross_margin_change" in wanted:
        if len(margin_ends) >= 2:
            end = margin_ends[-1]
            k["gross_margin_change"] = KPIValue(
                margins[end] - margins[margin_ends[-2]],
                tags=tags(rev_tag, *cogs_tags),
                period_end=end,
            )
        else:
            k["gross_margin_change"] = _missing("two years of gross margin")

    if "gross_margin_vs_5y_range" in wanted:
        window = margin_ends[-5:]
        if len(window) >= 3:
            lo, hi = min(margins[e] for e in window), max(margins[e] for e in window)
            pos = (margins[window[-1]] - lo) / (hi - lo) if hi > lo else 0.5
            # 1.0 = at the 5-year high (late-cycle signal for semis), 0.0 = at the low
            k["gross_margin_vs_5y_range"] = KPIValue(
                pos, tags=tags(rev_tag, *cogs_tags), period_end=window[-1]
            )
        else:
            k["gross_margin_vs_5y_range"] = _missing("3+ years of gross margin")

    inv_pts, inv_tag = _series(gaap, _INVENTORY, unit, flow=False)
    inventory = dict(inv_pts)
    if "inventory_days" in wanted or "inventory_turnover" in wanted or "gmroi" in wanted:
        end = inv_pts[-1][0] if inv_pts else None
        prev = inv_pts[-2][1] if len(inv_pts) >= 2 else None
        avg_inv = (
            (inventory[end] + prev) / 2
            if end and prev is not None
            else (inventory.get(end) if end else None)
        )
        cogs_now = cogs.get(end) if end else None
        if cogs_now is None and cogs:
            # Fiscal year-end dates can differ by a day between instant and flow facts.
            near = [e for e in cogs if end and abs(int(e[:4]) - int(end[:4])) == 0]
            cogs_now = cogs[near[-1]] if near else None
        t = tags(inv_tag, *cogs_tags)
        if "inventory_days" in wanted:
            val = _ratio(inventory.get(end) if end else None, cogs_now)
            k["inventory_days"] = (
                KPIValue(val * 365, tags=t, period_end=end)
                if val is not None
                else _missing("inventory or cost of revenue")
            )
        if "inventory_turnover" in wanted:
            val = _ratio(cogs_now, avg_inv)
            k["inventory_turnover"] = (
                KPIValue(val, tags=t, period_end=end)
                if val is not None
                else _missing("inventory or cost of revenue")
            )
        if "gmroi" in wanted:
            rev_y = revenue.get(end) if end else None
            if rev_y is None and end:
                same_year = [e for e in revenue if e[:4] == end[:4]]
                rev_y = revenue[same_year[-1]] if same_year else None
            gp = (rev_y - cogs_now) if rev_y is not None and cogs_now is not None else None
            val = _ratio(gp, avg_inv)
            k["gmroi"] = (
                KPIValue(val, tags=tags(inv_tag, rev_tag, *cogs_tags), period_end=end)
                if val is not None
                else _missing("gross profit or inventory")
            )

    if "inventory_vs_sales_growth" in wanted:
        ig, sg = _growth(inv_pts), _growth(rev_pts)
        if ig is not None and sg is not None:
            # Positive = inventory growing faster than sales (red flag for retail and semis)
            k["inventory_vs_sales_growth"] = KPIValue(
                ig - sg, tags=tags(inv_tag, rev_tag), period_end=inv_pts[-1][0]
            )
        else:
            k["inventory_vs_sales_growth"] = _missing("inventory or revenue history")

    if "rpo_growth_yoy" in wanted:
        rpo, rtag = _series(gaap, _RPO, unit, flow=False)
        g = _growth(rpo)
        k["rpo_growth_yoy"] = (
            KPIValue(g, tags=tags(rtag), period_end=rpo[-1][0])
            if g is not None
            else _missing("RPO history")
        )

    if "loan_to_deposit" in wanted:
        loans, ltag = _series(gaap, _LOANS, unit, flow=False)
        deps, dtag = _series(gaap, _DEPOSITS, unit, flow=False)
        val = _ratio(loans[-1][1] if loans else None, deps[-1][1] if deps else None)
        k["loan_to_deposit"] = (
            KPIValue(val, tags=tags(ltag, dtag), period_end=loans[-1][0] if loans else None)
            if val is not None
            else _missing("loans or deposits")
        )

    if "aoci_to_equity" in wanted:
        aoci, atag = _series(gaap, _AOCI, unit, flow=False)
        eq, etag = _series(gaap, _EQUITY, unit, flow=False)
        val = _ratio(aoci[-1][1] if aoci else None, eq[-1][1] if eq else None)
        k["aoci_to_equity"] = (
            KPIValue(val, tags=tags(atag, etag), period_end=aoci[-1][0] if aoci else None)
            if val is not None
            else _missing("AOCI or equity")
        )
