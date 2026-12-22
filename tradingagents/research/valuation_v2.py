"""Valuation v2, Phase 1b-3 known gaps (behind a flag; see docs/VALUATION_V2_SPEC.md).

Phase 1a is the smallest change that fixes v1's main error (every DCF name
valued as ``FCF0 / (WACC - 3%)``):

1. Two-stage FCFF DCF: the company's own growth for the high-growth years,
   a linear fade to terminal growth by year 10, Gordon terminal value.
2. An EV-to-equity bridge: EV + cash - total debt, over current shares.
3. Ratings set by code from the margin of safety, not by the agents.

Phase 1b-1 adds the calibration rules from the 2026-12-20 out-of-sample
plan: measured beta, 5-year ROIC-persistence buckets, the temporary-slump
growth guard, and LTL trucking on the through-cycle path.

Phase 1b-2 adds market anchors: each name's own historical P/FCF band,
a Durable-only 70/30 DCF/band blend, reverse DCF implied growth, and the
reverse-DCF Avoid rule.

Phase 1b-3 closes the three known gaps from the out-of-sample test:
serial-acquirer acquisition spend charged to DCF FCFF0, capex above D&A
treated as fading growth capex when g1 exceeds terminal growth, and
unrestricted cash only in the equity bridge. Midstream stays on v1 until
Phase 2.

Deferred to later 1b PRs: the value-driver terminal value, the bounded AI
schema, and working-capital smoothing.

Off by default. ``TRADINGAGENTS_VALUATION_V2`` turns it on: ``all`` for every
eligible name, or a comma-separated ticker list for the pilot. When the
variable is unset, nothing here runs and v1 output is unchanged.
"""

from __future__ import annotations

import math
import os
import statistics
from dataclasses import dataclass, field
from datetime import date
from typing import Any

FLAG_ENV = "TRADINGAGENTS_VALUATION_V2"
RF_ENV = "TRADINGAGENTS_RF"

# Frameworks Phase 1a values (v1's DCF set minus dcf_plus_rnpv).
V2_FRAMEWORKS = frozenset(
    {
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
    }
)
THROUGH_CYCLE = frozenset({"through_cycle_dcf"})
# Groups that use a DCF framework today but stay on v1 in Phase 1.
# Midstream and LNG / energy infrastructure stay on v1 until Phase 2.
EXCLUDED_GROUPS = frozenset({"pharma_large", "biotech_basket2", "managed_care", "midstream", "lng"})
# Cluster labels for contracted energy infrastructure. Midstream is already
# excluded by KPI group; the cluster rule catches a remapped row.
ENERGY_INFRA_CLUSTERS = frozenset(
    {
        "midstream",
        "lng export",
        "lng",
        "lng terminals",
        "energy infrastructure",
    }
)
# Groups on a through-cycle framework that v2 values with the standard fade.
# Approved by the owner 2026-12-22 (recommended after the 2026-12-18 pilot, EME/FIX): industrial compounders
# have structurally higher margins; mid-cycle averaging undervalued them.
STANDARD_FADE_GROUPS = frozenset({"industrials"})
# Digital lenders (loans are inventory) and neoclouds (negative FCF, leverage).
EXCLUDED_TICKERS = frozenset({"SOFI", "NU", "AFRM", "CRWV", "NBIS", "IREN"})
# LTL trucking sits in waste_rails_distribution (baseline DCF) with railroads
# and waste. Freight volumes are cyclical, so v2 values LTL through-cycle.
# Railroads (UNP, CP) and waste stay on the standard fade. Screen outcomes
# are unchanged: this routing is v2-only.
LTL_THROUGH_CYCLE_CLUSTERS = frozenset({"freight"})
# Memory, storage, refiners, and oilfield services are true cyclicals.
# Technology/Storage is disk and flash; Real Estate/Storage is a REIT and
# is kept off this path by KPI group.
THROUGH_CYCLE_CLUSTERS = frozenset(
    {
        "freight",
        "memory",
        "storage",
        "refiners",
        "energy equipment",
    }
)
# KPI groups that are cyclical even when the cluster label is missing on the
# live screen record. Semis stay on the framework/cluster rule so a future
# structural-growth split is not forced through-cycle by group alone.
THROUGH_CYCLE_GROUPS = frozenset({"refiners", "oilfield_services"})
MIN_VALUATION_YEARS = 7
# A spin or restructuring that cuts revenue and does not recover is a new
# usable-history start. A one-year cyclical dip that recovers is not.
STRUCTURAL_REVENUE_DROP = 0.55
STRUCTURAL_REVENUE_RECOVERY = 0.70
# Long-run window for the slump guard: the longest available from 10 down to
# 7 years (SEC companyfacts history is often one year short of a full 10).
LONG_WINDOW_YEARS = (10, 9, 8, 7)

BETA_BENCHMARK = "SPY"
BETA_MIN_MONTHS = 36
BETA_BLUME_WEIGHT = 0.67
BETA_FLOOR = 0.70
BETA_CAP = 1.50
ROIC_DURABLE = 0.15
ROIC_PERSISTENCE_YEARS = 5
ROIC_MEDIUM_YEARS = 4

# Historical P/FCF band: 10 fiscal years, or the longest available ≥ 7.
PFCF_TARGET_YEARS = 10
PFCF_MIN_YEARS = 7
PFCF_MIN_FCF_YIELD = 0.01  # skip years with FCF/share < 1% of year-end price
PFCF_PRICE_LOOKBACK_YEARS = 12  # calendar years of daily closes so 10 FYEs fit
DCF_BLEND_WEIGHT = 0.70  # Durable only; Medium/Short stay 100% DCF
REVERSE_DCF_G_LOW = -0.10
REVERSE_DCF_G_HIGH = 0.60
REVERSE_DCF_AVOID_GAP = 0.05  # implied g1 > best 10y revenue CAGR + 5pp
# TTM revenue growth at least this far under the 3–5y g1 triggers the cap.
G1_DECELERATION_GAP = 0.03
# Cap g1 at TTM growth + 3pp. The existing 0 floor still applies.
G1_DECELERATION_CAP = 0.03
G1_DECELERATION_FLAG = "g1_deceleration_capped"
# Tier 2 Holds qualify when MoS is within this many points of Accumulate.
# The Accumulate threshold itself comes from Policy.accumulate_mos.
TIER2_NEAR_ACCUMULATE_GAP = 0.05

# Serial acquirer: 5-year cash acquisitions above 25% of cumulative FCFF,
# and material spend (above 10% of that year's FCFF) in at least 3 of 5 years.
SERIAL_ACQUIRER_YEARS = 5
SERIAL_ACQUIRER_FCFF_SHARE = 0.25
SERIAL_ACQUIRER_YEAR_SHARE = 0.10
SERIAL_ACQUIRER_MIN_YEARS = 4  # serial, not a one- to three-year deal burst


@dataclass(frozen=True)
class Policy:
    erp: float = 0.05
    beta: float = 1.0  # Fallback when 5y monthly history vs SPY is missing.
    size_premium: float = 0.01
    size_cutoff: float = 2e9
    rf_default: float = 0.045
    terminal_growth_cap: float = 0.025
    g1_cap: float = 0.20
    g1_cap_cycle: float = 0.10
    tax_floor: float = 0.15
    tax_cap: float = 0.30
    tax_default: float = 0.21
    normalize_gap: float = 0.25
    scenario_g: float = 0.03
    scenario_wacc: float = 0.005
    buy_mos: float = 0.20
    accumulate_mos: float = 0.10
    hold_floor: float = -0.10
    avoid_mos: float = -0.20


DEFAULT_POLICY = Policy()

BUCKETS = {"Short": 3, "Medium": 5, "Durable": 7}
_ORDER = ["Short", "Medium", "Durable"]


# ── flag and eligibility ─────────────────────────────────────────────────────


def flag_tickers(env: dict[str, str] | None = None) -> set[str] | None:
    """None = off; empty set = all eligible names; otherwise the pilot list."""
    raw = (env if env is not None else os.environ).get(FLAG_ENV, "").strip()
    if not raw or raw.lower() in {"0", "off", "false", "no"}:
        return None
    if raw.lower() in {"1", "all", "on", "true", "yes"}:
        return set()
    return {t.strip().upper() for t in raw.split(",") if t.strip()}


def _captive_tickers() -> set[str]:
    try:
        from tradingagents.research.sector_debt import load_sector_debt_rules  # type: ignore

        rules = load_sector_debt_rules()
    except Exception:
        try:
            from pathlib import Path

            import yaml

            path = Path(__file__).resolve().parents[2] / "config" / "sector_debt_rules.yaml"
            rules = yaml.safe_load(path.read_text()) or {}
        except Exception:
            return set()
    found: set[str] = set()
    stack: list[Any] = [rules]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "captive_finance_tickers" and isinstance(value, list):
                    found.update(str(v).upper() for v in value)
                else:
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return found


def eligible(
    ticker: str | None,
    framework: str,
    group: str,
    cluster: str | None = None,
    payload: dict | None = None,
    record: dict | None = None,
) -> tuple[bool, str]:
    if framework not in V2_FRAMEWORKS:
        return False, f"framework {framework} is not a Phase 1 DCF"
    if group in EXCLUDED_GROUPS:
        return False, f"group {group} stays on v1 in Phase 1"
    label = (cluster or "").strip().lower()
    if not label:
        label = universe_cluster(ticker).strip().lower()
    if label in ENERGY_INFRA_CLUSTERS or group in {"lng", "midstream"}:
        return False, f"cluster {label or group} stays on v1 until Phase 2"
    symbol = (ticker or "").upper()
    if symbol in EXCLUDED_TICKERS:
        return False, f"{symbol} stays on v1 in Phase 1"
    if symbol and symbol in _captive_tickers():
        return False, f"{symbol} is captive finance; stays on v1 in Phase 1"
    lending_reason = _lending_exclusion(payload, record)
    if lending_reason:
        return False, lending_reason
    return True, ""


def _lending_exclusion(payload: dict | None, record: dict | None) -> str:
    if isinstance(record, dict) and record.get("lending_balance_sheet"):
        return "deposit-taking or lending balance sheet stays on v1 until Phase 2"
    if payload is None:
        return ""
    try:
        from tradingagents.dataflows.sec_companyfacts import lending_balance_sheet

        lending = lending_balance_sheet(payload)
    except Exception:
        return ""
    if lending.get("lending_balance_sheet"):
        return str(lending.get("reason") or "lending balance sheet stays on v1 until Phase 2")
    return ""


def enabled_for(ticker: str | None, env: dict[str, str] | None = None) -> bool:
    tickers = flag_tickers(env)
    if tickers is None:
        return False
    return not tickers or (ticker or "").upper() in tickers


def universe_cluster(ticker: str | None) -> str:
    """Cluster label from ``config/universe.csv``, or empty when unknown."""
    _tab, cluster = universe_tab_cluster(ticker)
    return cluster


def universe_tab_cluster(ticker: str | None) -> tuple[str, str]:
    """``(tab, cluster)`` from ``config/universe.csv``, or empty strings."""
    symbol = (ticker or "").upper()
    if not symbol:
        return "", ""
    try:
        from tradingagents.research.universe import load_universe

        for row in load_universe():
            if row.ticker == symbol:
                return str(row.tab or ""), str(row.cluster or "")
    except Exception:
        return "", ""
    return "", ""


def is_ltl_trucking(ticker: str | None, cluster: str | None = None) -> bool:
    """LTL freight is cyclical; railroads in the same KPI group are not."""
    label = (cluster or "").strip().lower()
    if not label:
        label = universe_cluster(ticker).strip().lower()
    return label in LTL_THROUGH_CYCLE_CLUSTERS


def is_through_cycle_cluster(
    ticker: str | None, cluster: str | None = None, group: str | None = None
) -> bool:
    """Cluster-based through-cycle routing for cyclical industries."""
    if (group or "") == "reits":
        return False
    label = (cluster or "").strip().lower()
    tab = ""
    if not label:
        tab, label = universe_tab_cluster(ticker)
        label = label.strip().lower()
        tab = tab.strip().lower()
    elif label == "storage":
        tab, _cluster = universe_tab_cluster(ticker)
        tab = tab.strip().lower()
    if label == "storage" and tab and tab != "technology":
        return False
    return label in THROUGH_CYCLE_CLUSTERS


def uses_through_cycle(
    framework: str, group: str, ticker: str | None = None, cluster: str | None = None
) -> bool:
    if is_ltl_trucking(ticker, cluster) or is_through_cycle_cluster(ticker, cluster, group):
        return True
    if (group or "") in THROUGH_CYCLE_GROUPS:
        return True
    return framework in THROUGH_CYCLE and group not in STANDARD_FADE_GROUPS


def usable_history_years(revenue: dict[str, float], fcff: dict[str, float]) -> list[str]:
    """Fiscal years that can support a DCF, after a spin or short listing.

    Years are the intersection of revenue and FCFF. After the latest
    structural revenue break that does not recover, only the post-break
    years count.
    """
    years = sorted(set(revenue) & set(fcff))
    if len(years) < 2:
        return years
    break_year = None
    for index in range(1, len(years)):
        prev = float(revenue[years[index - 1]])
        cur = float(revenue[years[index]])
        if prev <= 0 or cur / prev > (1.0 - STRUCTURAL_REVENUE_DROP):
            continue
        later = [float(revenue[year]) for year in years[index:]]
        if later and max(later) < STRUCTURAL_REVENUE_RECOVERY * prev:
            break_year = years[index]
    if break_year:
        years = [year for year in years if year >= break_year]
    return years


# ── inputs ───────────────────────────────────────────────────────────────────


@dataclass
class Inputs:
    ticker: str
    price: float
    shares: float
    cash: float
    debt: float
    revenue: dict[str, float]  # fiscal year -> value
    fcff: dict[str, float]
    shares_hist: dict[str, float] = field(default_factory=dict)  # diluted, by year
    interest: float | None = None
    tax_rate: float | None = None
    roic: float | None = None
    market_cap: float | None = None
    rf: float | None = None
    notes: list[str] = field(default_factory=list)
    beta: float | None = None  # Blume-adjusted and clamped; None → policy.beta
    beta_raw: float | None = None
    beta_basis: str = ""
    roic_hist: dict[str, float] = field(default_factory=dict)
    cluster: str = ""
    equity_fcf: dict[str, float] = field(default_factory=dict)  # CFO − capex − SBC
    period_ends: dict[str, str] = field(default_factory=dict)  # fiscal year → YYYY-MM-DD
    year_end_prices: dict[str, float] = field(default_factory=dict)  # split-adjusted FYE close
    cash_basis: str = ""
    cash_tag: str = ""
    restricted_cash: float = 0.0
    client_funds_cash: float = 0.0
    acquisitions: dict[str, float] = field(default_factory=dict)
    capex: dict[str, float] = field(default_factory=dict)
    da: dict[str, float] = field(default_factory=dict)
    fcff_reported: dict[str, float] = field(default_factory=dict)
    growth_capex0: float = 0.0
    growth_capex_applied: bool = False
    # Discrete quarter-end -> revenue, and the matching diluted share count
    # when companyfacts has one. Used only for the g1 deceleration cap.
    quarterly_revenue: dict[str, float] = field(default_factory=dict)
    quarterly_shares: dict[str, float] = field(default_factory=dict)


def _year_map(points: list[tuple[str, float]]) -> dict[str, float]:
    return {end[:4]: float(value) for end, value in points}


def history_from_companyfacts(
    payload: dict, splits: Any = None, fx_rate: float | None = None
) -> dict[str, dict[str, float]]:
    """Annual revenue, OCF, capex, SBC, interest and split-adjusted diluted
    shares by fiscal year. Share counts filed before a later split are scaled
    to today's basis (the same rule the screen uses since PR #11)."""
    from tradingagents.dataflows import sec_companyfacts as sec
    from tradingagents.dataflows.share_basis import (
        adjust_share_count,
        latest_cover_shares,
        scale_share_count,
    )

    gaap = sec._gaap(payload)
    money = sec._money_unit(gaap)
    series = {
        "revenue": _year_map(sec._merged_annual_points(gaap, sec._REVENUE, unit=money, flow=True)),
        "ocf": _year_map(sec._merged_annual_points(gaap, sec._OCF, unit=money, flow=True)),
        "capex": _year_map(sec._merged_annual_points(gaap, sec._CAPEX, unit=money, flow=True)),
        "sbc": _year_map(sec._merged_annual_points(gaap, sec._SBC, unit=money, flow=True)),
        "interest": _year_map(sec._merged_annual_points(gaap, sec._INTEREST_FALLBACK, unit=money, flow=True)),
        "da": sec.depreciation_by_year(payload),
        "acquisitions": sec.acquisitions_by_year(payload),
    }
    share_points = sec._merged_annual_points(gaap, sec._DILUTED_SHARES, unit="shares", flow=True)
    filed = sec._filed_by_end(gaap, sec._DILUTED_SHARES, unit="shares", flow=True)
    cover = latest_cover_shares(payload)
    reference = float(cover["shares"]) if cover and cover.get("shares") else None
    series["shares"] = {}
    for end, value in share_points:
        adjusted = adjust_share_count(float(value), filed.get(end), end, splits or [])
        series["shares"][end[:4]] = scale_share_count(adjusted, reference) or adjusted
    series["quarterly_revenue"] = {}
    best_quarter_end = ""
    for tag in sec._REVENUE:
        quarters = sec.discrete_quarterly_flows(sec._series(gaap, tag, money))
        if quarters and quarters[-1][0] > best_quarter_end:
            best_quarter_end = quarters[-1][0]
            series["quarterly_revenue"] = {end: value for end, value, _filed in quarters}
    series["quarterly_shares"] = {}
    best_share_end = ""
    for tag in sec._DILUTED_SHARES:
        quarters = sec.discrete_quarterly_flows(sec._series(gaap, tag, "shares"))
        if not quarters or quarters[-1][0] <= best_share_end:
            continue
        best_share_end = quarters[-1][0]
        scaled: dict[str, float] = {}
        for end, value, filed_on in quarters:
            adjusted = adjust_share_count(float(value), filed_on, end, splits or [])
            scaled[end] = scale_share_count(adjusted, reference) or adjusted or float(value)
        series["quarterly_shares"] = scaled
    if not series["interest"]:
        series["interest"] = _year_map(sec._merged_annual_points(gaap, sec._INTEREST_EXPENSE, unit=money, flow=True))
    if money != "USD" and fx_rate not in (None, 0):
        for key in ("revenue", "ocf", "capex", "sbc", "interest", "da", "acquisitions", "quarterly_revenue"):
            series[key] = {year: float(value) * float(fx_rate) for year, value in series[key].items()}
    return series


def fcff_by_year(history: dict[str, dict[str, float]], tax_rate: float) -> dict[str, float]:
    """FCFF = CFO + interest x (1 - t) - capex - SBC, for years with CFO and capex."""
    out: dict[str, float] = {}
    for year, ocf in history.get("ocf", {}).items():
        capex = history.get("capex", {}).get(year)
        if capex is None:
            continue
        sbc = abs(history.get("sbc", {}).get(year, 0.0))
        interest = abs(history.get("interest", {}).get(year, 0.0))
        out[year] = ocf + interest * (1 - tax_rate) - abs(capex) - sbc
    return out


def equity_fcf_by_year(history: dict[str, dict[str, float]]) -> dict[str, float]:
    """Equity FCF = CFO − capex − SBC, the same SBC-adjusted basis as the DCF."""
    out: dict[str, float] = {}
    for year, ocf in history.get("ocf", {}).items():
        capex = history.get("capex", {}).get(year)
        if capex is None:
            continue
        sbc = abs(history.get("sbc", {}).get(year, 0.0))
        out[year] = float(ocf) - abs(float(capex)) - sbc
    return out


def period_ends_from_companyfacts(payload: dict) -> dict[str, str]:
    """Fiscal year-end date (YYYY-MM-DD) keyed by the same year label as history."""
    from tradingagents.dataflows import sec_companyfacts as sec

    gaap = sec._gaap(payload)
    if not gaap:
        return {}
    money = sec._money_unit(gaap)
    points = sec._merged_annual_points(gaap, sec._OCF, unit=money, flow=True)
    if not points:
        points = sec._merged_annual_points(gaap, sec._REVENUE, unit=money, flow=True)
    return {end[:4]: str(end)[:10] for end, _value in points}


def _flow_years(gaap: dict, tags: tuple[str, ...], money: str) -> dict[str, float]:
    from tradingagents.dataflows import sec_companyfacts as sec

    return _year_map(sec._merged_annual_points(gaap, tags, unit=money, flow=True))


def _stock_years(gaap: dict, tags: tuple[str, ...], money: str) -> dict[str, float]:
    from tradingagents.dataflows import sec_companyfacts as sec

    return _year_map(sec._merged_annual_points(gaap, tags, unit=money, flow=False))


def _pretax_by_year(gaap: dict, money: str) -> dict[str, float]:
    """Combined pretax, or domestic + foreign, matching the screen's latest-year rule."""
    from tradingagents.dataflows import sec_companyfacts as sec

    standard = _flow_years(gaap, sec._PRETAX, money)
    domestic = _flow_years(gaap, sec._PRETAX_DOMESTIC, money)
    foreign = _flow_years(gaap, sec._PRETAX_FOREIGN, money)
    years = set(standard) | set(domestic) | set(foreign)
    out: dict[str, float] = {}
    for year in years:
        combined = None
        if year in domestic and year in foreign:
            combined = domestic[year] + foreign[year]
        elif year in domestic:
            combined = domestic[year]
        elif year in foreign:
            combined = foreign[year]
        if combined is not None and (year not in standard):
            out[year] = combined
        elif year in standard:
            out[year] = standard[year]
        elif combined is not None:
            out[year] = combined
    return out


def _interest_by_year(gaap: dict, money: str) -> dict[str, float]:
    from tradingagents.dataflows import sec_companyfacts as sec

    expense = _flow_years(gaap, sec._INTEREST_EXPENSE, money)
    fallback = _flow_years(gaap, sec._INTEREST_FALLBACK, money)
    years = set(expense) | set(fallback)
    out: dict[str, float] = {}
    for year in years:
        if year in expense:
            out[year] = abs(expense[year])
        elif year in fallback:
            out[year] = abs(fallback[year])
    return out


def _debt_maps(gaap: dict, money: str) -> dict[str, dict[str, float]]:
    from tradingagents.dataflows import sec_companyfacts as sec

    tags = {
        "long_term_noncurrent": sec._LONG_TERM_NONCURRENT,
        "long_term_current": sec._LONG_TERM_CURRENT,
        "capital_lease_debt": sec._CAPITAL_LEASE_DEBT,
        "capital_lease_debt_current": sec._CAPITAL_LEASE_DEBT_CURRENT,
        "combined_debt": sec._COMBINED_DEBT,
        "long_term_fallback": sec._LONG_TERM_FALLBACK,
        "debt_and_capital_lease": sec._DEBT_AND_CAPITAL_LEASE,
        "debt_instrument_carrying": sec._DEBT_INSTRUMENT_CARRYING,
        "short_term_borrowings": sec._SHORT_TERM,
        "convertible_noncurrent": sec._CONVERTIBLE_NONCURRENT,
        "convertible_current": sec._CONVERTIBLE_CURRENT,
        "loans_payable": sec._LOANS_PAYABLE,
        "senior_notes": sec._SENIOR_NOTES,
        "notes_payable": sec._NOTES_PAYABLE,
        "bank_notes": sec._BANK_NOTES,
        "royalty_financing": sec._ROYALTY_FINANCING,
        "finance_lease": sec._FINANCE_LEASE,
        "finance_lease_noncurrent": sec._FINANCE_LEASE_NONCURRENT,
        "finance_lease_current": sec._FINANCE_LEASE_CURRENT,
    }
    return {key: _stock_years(gaap, group, money) for key, group in tags.items()}


def _debt_components_for_year(maps: dict[str, dict[str, float]], year: str) -> dict[str, dict[str, Any]]:
    period = f"{year}-12-31"
    components: dict[str, dict[str, Any]] = {}
    for key, series in maps.items():
        value = series.get(year)
        components[key] = {
            "value": value,
            "period": period if value is not None else None,
            "tag": key,
        }
    return components


def _screen_tax_rate(tax: float | None, pretax: float | None) -> float:
    if tax is not None and pretax not in (None, 0):
        return min(max(tax / pretax, 0.0), 0.5)
    return 0.21


def _operating_capital_roic(
    nopat: float,
    ppe: float | None,
    current_assets: float | None,
    current_liabilities: float | None,
    cash: float,
    short_term_debt: float,
) -> float | None:
    """Same denominator as ``_apply_operating_capital_roic``."""
    nwc = None
    if current_assets is not None and current_liabilities is not None:
        nwc = max(0.0, (current_assets - cash) - (current_liabilities - short_term_debt))
    denominator = None
    if ppe is not None and ppe > 0 and nwc is not None and ppe + nwc > 0:
        denominator = ppe + nwc
    elif ppe is not None and ppe > 0:
        denominator = ppe
    if denominator is None:
        return None
    return nopat / denominator


def roic_by_year(payload: dict) -> dict[str, float]:
    """Annual ROIC from companyfacts, using the screen's NOPAT / invested-capital rule.

    NOPAT is operating income after the screen tax rate (effective rate
    clamped to 0–50%, else 21%). Invested capital is equity + total debt −
    cash. When equity or invested capital is not positive, the denominator
    is operating capital (net PP&E plus non-negative net working capital).
    """
    from tradingagents.dataflows import sec_companyfacts as sec

    gaap = sec._gaap(payload)
    if not gaap:
        return {}
    money = sec._money_unit(gaap)
    oi = _flow_years(gaap, sec._OP_INCOME, money)
    tax = _flow_years(gaap, sec._TAX, money)
    pretax = _pretax_by_year(gaap, money)
    interest = _interest_by_year(gaap, money)
    equity = _stock_years(gaap, sec._EQUITY, money)
    cash = _stock_years(gaap, sec._CASH, money)
    ppe = _stock_years(gaap, sec._PPE, money)
    current_assets = _stock_years(gaap, sec._CURRENT_ASSETS, money)
    current_liabilities = _stock_years(gaap, sec._CURRENT_LIABILITIES, money)
    current_portion = _stock_years(gaap, ("LongTermDebtCurrent", "DebtCurrent"), money)
    borrowings = _stock_years(gaap, sec._SHORT_TERM, money)
    lease_current = _stock_years(gaap, ("FinanceLeaseLiabilityCurrent",), money)
    debt_maps = _debt_maps(gaap, money)

    years = set(oi) | set(pretax)
    out: dict[str, float] = {}
    for year in sorted(years):
        operating_income = oi.get(year)
        if operating_income is None and year in pretax and year in interest:
            operating_income = pretax[year] + interest[year]
        if operating_income is None:
            continue
        tax_rate = _screen_tax_rate(tax.get(year), pretax.get(year))
        nopat = float(operating_income) * (1.0 - tax_rate)
        eq = equity.get(year)
        cash_value = float(cash.get(year) or 0.0)
        assembled = sec._assemble_total_debt(_debt_components_for_year(debt_maps, year), None)
        debt = assembled.get("total_debt")
        debt_value = float(debt) if isinstance(debt, (int, float)) else 0.0
        invested = None
        if eq is not None:
            invested = float(eq) + debt_value - cash_value
        short_term = sum(
            abs(float(part))
            for part in (current_portion.get(year), borrowings.get(year), lease_current.get(year))
            if isinstance(part, (int, float))
        )
        negative_equity = eq is not None and eq <= 0
        negative_invested = invested is not None and invested <= 0
        if eq is not None and invested and not negative_equity and not negative_invested:
            out[year] = nopat / invested
            continue
        if negative_equity or negative_invested or eq is None:
            roic = _operating_capital_roic(
                nopat,
                ppe.get(year),
                current_assets.get(year),
                current_liabilities.get(year),
                cash_value,
                short_term,
            )
            if roic is not None:
                out[year] = roic
    return out


def resolve_rf(policy: Policy = DEFAULT_POLICY) -> tuple[float, str]:
    raw = os.environ.get(RF_ENV)
    if raw:
        try:
            return float(raw), "env"
        except ValueError:
            pass
    try:
        from tradingagents.dataflows.fred import load_fred_bundle

        bundle = load_fred_bundle(date.today().isoformat(), 30)
        obs = (bundle.get("series", {}).get("DGS10") or {}).get("observations") or []
        for row in reversed(obs):
            value = row.get("value")
            if value not in (None, ".", ""):
                return float(value) / 100.0, "FRED DGS10"
    except Exception:
        pass
    return policy.rf_default, "default"


# ── beta ─────────────────────────────────────────────────────────────────────


def month_end_closes(points: list[tuple[str, float]]) -> dict[str, float]:
    """Last close in each calendar month. ``points`` are ``(YYYY-MM-DD, close)``."""
    by_month: dict[str, float] = {}
    for day, close in sorted(points, key=lambda row: row[0]):
        if close is None:
            continue
        try:
            value = float(close)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        by_month[str(day)[:7]] = value
    return by_month


def monthly_returns(points: list[tuple[str, float]]) -> dict[str, float]:
    closes = month_end_closes(points)
    months = sorted(closes)
    out: dict[str, float] = {}
    for prev, cur in zip(months, months[1:], strict=False):
        start = closes[prev]
        if start > 0:
            out[cur] = closes[cur] / start - 1.0
    return out


def raw_beta(
    stock_returns: dict[str, float],
    market_returns: dict[str, float],
    min_months: int = BETA_MIN_MONTHS,
) -> float | None:
    keys = sorted(set(stock_returns) & set(market_returns))
    if len(keys) < min_months:
        return None
    xs = [market_returns[k] for k in keys]
    ys = [stock_returns[k] for k in keys]
    mean_x = statistics.fmean(xs)
    mean_y = statistics.fmean(ys)
    var = sum((x - mean_x) ** 2 for x in xs)
    if var <= 0:
        return None
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return cov / var


def blume_adjust(raw: float) -> float:
    return BETA_BLUME_WEIGHT * raw + (1.0 - BETA_BLUME_WEIGHT)


def clamp_beta(value: float) -> float:
    return _clamp(value, BETA_FLOOR, BETA_CAP)


def measured_beta_from_closes(
    stock_closes: list[tuple[str, float]],
    market_closes: list[tuple[str, float]],
) -> dict[str, Any]:
    """5-year monthly beta vs the benchmark, Blume-adjusted and clamped."""
    fallback = {
        "beta": 1.0,
        "beta_raw": None,
        "beta_blume": None,
        "beta_basis": "fallback 1.0: missing 5y monthly history vs SPY",
    }
    raw = raw_beta(monthly_returns(stock_closes), monthly_returns(market_closes))
    if raw is None or not math.isfinite(raw):
        return fallback
    blume = blume_adjust(raw)
    used = clamp_beta(blume)
    basis = (
        f"5y monthly vs SPY raw {raw:.3f}, Blume {blume:.3f}, "
        f"clamped [{BETA_FLOOR:.2f}, {BETA_CAP:.2f}] → {used:.3f}"
    )
    return {"beta": used, "beta_raw": raw, "beta_blume": blume, "beta_basis": basis}


def _daily_closes(ticker: str) -> list[tuple[str, float]]:
    """Daily closes from the existing 5-year OHLCV cache (split- and dividend-adjusted)."""
    from tradingagents.dataflows.stockstats_utils import load_ohlcv

    frame = load_ohlcv(ticker, date.today().isoformat())
    rows: list[tuple[str, float]] = []
    if frame is None or getattr(frame, "empty", True):
        return rows
    for _, row in frame.iterrows():
        day = str(row.get("Date") or "")[:10]
        close = row.get("Close")
        try:
            value = float(close)
        except (TypeError, ValueError):
            continue
        if day and value > 0:
            rows.append((day, value))
    return rows


def resolve_beta(
    ticker: str,
    stock_closes: list[tuple[str, float]] | None = None,
    market_closes: list[tuple[str, float]] | None = None,
) -> dict[str, Any]:
    """Measured beta, or 1.0 when history is missing or the price cache is offline."""
    fallback = {
        "beta": 1.0,
        "beta_raw": None,
        "beta_blume": None,
        "beta_basis": "fallback 1.0: missing 5y monthly history vs SPY",
    }
    try:
        stock = stock_closes if stock_closes is not None else _daily_closes(ticker)
        market = market_closes if market_closes is not None else _daily_closes(BETA_BENCHMARK)
        if not stock or not market:
            return fallback
        return measured_beta_from_closes(stock, market)
    except Exception:
        return fallback


# ── market anchors (Phase 1b-2) ──────────────────────────────────────────────


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _quantile(sorted_vals: list[float], q: float) -> float | None:
    """Linear-interpolated quantile. ``q`` is in [0, 1]."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    weight = pos - lo
    return float(sorted_vals[lo]) * (1.0 - weight) + float(sorted_vals[hi]) * weight


def year_end_close(closes: list[tuple[str, float]], fiscal_year_end: str) -> float | None:
    """Last split-adjusted close on or before the fiscal year-end date."""
    target = str(fiscal_year_end or "")[:10]
    if not target:
        return None
    chosen: float | None = None
    chosen_day = ""
    for day, close in closes:
        stamp = str(day)[:10]
        if not stamp or stamp > target:
            continue
        if not _finite(close) or float(close) <= 0:
            continue
        if stamp >= chosen_day:
            chosen_day = stamp
            chosen = float(close)
    return chosen


def year_end_prices_from_closes(
    closes: list[tuple[str, float]],
    period_ends: dict[str, str],
    years: list[str] | None = None,
) -> dict[str, float]:
    """Map fiscal year → year-end close. Missing period ends fall back to Dec 31."""
    labels = years if years is not None else sorted(period_ends)
    out: dict[str, float] = {}
    for year in labels:
        fye = period_ends.get(year) or f"{year}-12-31"
        price = year_end_close(closes, fye)
        if price is not None:
            out[year] = price
    return out


def _daily_closes_long(ticker: str) -> list[tuple[str, float]]:
    """Daily split-adjusted closes covering 10+ fiscal year-ends.

    Uses the OHLCV cache with a 12-year window and ``auto_adjust=False`` so
    closes are split-adjusted and not dividend-adjusted. Offline or missing
    history returns an empty list; the band then falls back to DCF-only.
    """
    from tradingagents.dataflows.stockstats_utils import load_ohlcv

    frame = load_ohlcv(
        ticker,
        date.today().isoformat(),
        years=PFCF_PRICE_LOOKBACK_YEARS,
        auto_adjust=False,
    )
    rows: list[tuple[str, float]] = []
    if frame is None or getattr(frame, "empty", True):
        return rows
    for _, row in frame.iterrows():
        day = str(row.get("Date") or "")[:10]
        close = row.get("Close")
        try:
            value = float(close)
        except (TypeError, ValueError):
            continue
        if day and value > 0:
            rows.append((day, value))
    return rows


def resolve_year_end_prices(
    ticker: str,
    period_ends: dict[str, str],
    years: list[str],
    closes: list[tuple[str, float]] | None = None,
) -> dict[str, float]:
    """Year-end prices from supplied closes or the 12-year OHLCV cache."""
    try:
        series = closes if closes is not None else _daily_closes_long(ticker)
        if not series:
            return {}
        return year_end_prices_from_closes(series, period_ends, years)
    except Exception:
        return {}


def fcf_per_share_by_year(
    equity_fcf: dict[str, float],
    shares_hist: dict[str, float],
    fallback_shares: float | None = None,
) -> dict[str, float]:
    """Equity FCF per split-adjusted share. Years without a share count are dropped."""
    out: dict[str, float] = {}
    for year, fcf in equity_fcf.items():
        shares = shares_hist.get(year)
        if shares is None or shares <= 0:
            shares = fallback_shares
        if shares is None or shares <= 0 or not _finite(fcf):
            continue
        out[year] = float(fcf) / float(shares)
    return out


def historical_pfcf_band(
    equity_fcf: dict[str, float],
    shares_hist: dict[str, float],
    year_end_prices: dict[str, float],
    current_price: float,
    fallback_shares: float | None = None,
) -> dict[str, Any]:
    """Own-history P/FCF band over the last 10 fiscal years (minimum 7 valid).

    ``P/FCF = fiscal year-end price ÷ fiscal-year equity FCF per share``.
    Years with FCF/share ≤ 0 or below 1% of the year-end price are skipped.
    Fewer than 7 valid years → ``band_value`` is None (DCF-only).
    """
    empty = {
        "pfcf_years_used": 0,
        "pfcf_median": None,
        "pfcf_p10": None,
        "pfcf_p90": None,
        "pfcf_current": None,
        "pfcf_current_percentile": None,
        "band_value": None,
        "fv_multiple": None,
        "current_fcf_per_share": None,
        "pfcf_multiples": {},
        "pfcf_basis": "insufficient history",
        "flags": ["pfcf_band_insufficient_history"],
    }
    fcf_ps = fcf_per_share_by_year(equity_fcf, shares_hist, fallback_shares)
    years = sorted(set(fcf_ps) & set(year_end_prices))
    window = years[-PFCF_TARGET_YEARS:]
    multiples: dict[str, float] = {}
    for year in window:
        price = year_end_prices.get(year)
        per_share = fcf_ps.get(year)
        if price is None or per_share is None or price <= 0:
            continue
        if per_share <= 0 or per_share < PFCF_MIN_FCF_YIELD * price:
            continue
        multiples[year] = price / per_share
    values = [multiples[y] for y in sorted(multiples)]
    latest_year = sorted(fcf_ps)[-1] if fcf_ps else None
    current_fcf_ps = fcf_ps.get(latest_year) if latest_year else None
    pfcf_current = None
    if (
        current_fcf_ps is not None
        and current_fcf_ps > 0
        and current_price
        and current_price > 0
    ):
        pfcf_current = current_price / current_fcf_ps
    if len(values) < PFCF_MIN_YEARS:
        empty["pfcf_years_used"] = len(values)
        empty["pfcf_multiples"] = multiples
        empty["current_fcf_per_share"] = current_fcf_ps
        empty["pfcf_current"] = pfcf_current
        empty["pfcf_basis"] = (
            f"{len(values)} valid P/FCF years in the last {len(window)} "
            f"(need {PFCF_MIN_YEARS})"
        )
        return empty
    ordered = sorted(values)
    median = statistics.median(ordered)
    p10 = _quantile(ordered, 0.10)
    p90 = _quantile(ordered, 0.90)
    percentile = None
    if pfcf_current is not None:
        percentile = 100.0 * sum(1 for m in values if m <= pfcf_current) / len(values)
    band_value = None
    flags: list[str] = []
    if current_fcf_ps is not None and current_fcf_ps > 0 and median is not None and median > 0:
        band_value = median * current_fcf_ps
    else:
        flags.append("pfcf_current_fcf_nonpositive")
    return {
        "pfcf_years_used": len(values),
        "pfcf_median": median,
        "pfcf_p10": p10,
        "pfcf_p90": p90,
        "pfcf_current": pfcf_current,
        "pfcf_current_percentile": percentile,
        "band_value": band_value,
        "fv_multiple": band_value,
        "current_fcf_per_share": current_fcf_ps,
        "pfcf_multiples": multiples,
        "pfcf_basis": (
            f"median of {len(values)} own-history P/FCF years "
            f"(window {window[0]}–{window[-1]})"
        ),
        "flags": flags,
    }


def best_10y_rev_cagr(inp: Inputs) -> tuple[float | None, str]:
    """Best trailing revenue CAGR over the 3y, 5y and long window.

    Definition (general, never ticker-specific): the maximum of the 3-year,
    5-year and long-run CAGR, each ending at the latest fiscal year. The long
    window is 10 years, or the longest available from 9 down to 7. Each window
    uses ``min(total revenue CAGR, revenue-per-share CAGR)`` — the same 1a.3
    rule as g1. Single-year and other short bursts are excluded on purpose:
    one boom year would make the reverse-DCF Avoid test too loose.
    """
    candidates: list[tuple[int, float]] = []
    for span in (3, 5):
        g = _window_growth(inp, span)
        if g is not None:
            candidates.append((span, g))
    for span in LONG_WINDOW_YEARS:
        g = _window_growth(inp, span)
        if g is not None:
            candidates.append((span, g))
            break
    if not candidates:
        return None, "no usable 3y/5y/long revenue window"
    best_span, best = max(candidates, key=lambda c: c[1])
    windows = ", ".join(f"{s}y {g:.2%}" for s, g in candidates)
    basis = (
        f"max of min(total, revenue/share) CAGR over 3y/5y/long windows "
        f"({windows}); best {best_span}y"
    )
    return best, basis


def dcf_equity_per_share(
    fcff0: float,
    g1: float,
    bucket: str,
    wacc: float,
    gt: float,
    cash: float,
    debt: float,
    shares: float,
    growth_capex0: float = 0.0,
) -> float | None:
    """Base-path DCF equity value per share at a chosen g1. None if not finite."""
    if shares <= 0 or wacc <= gt:
        return None
    try:
        res = dcf_value(
            fcff0, growth_path(g1, BUCKETS[bucket], gt), wacc, gt, growth_capex0, g1
        )
        equity = res["ev"] + cash - debt
        per_share = equity / shares
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if not _finite(per_share):
        return None
    return float(per_share)


def solve_implied_g1(
    fcff0: float,
    price: float,
    bucket: str,
    wacc: float,
    gt: float,
    cash: float,
    debt: float,
    shares: float,
    g_low: float = REVERSE_DCF_G_LOW,
    g_high: float = REVERSE_DCF_G_HIGH,
    growth_capex0: float = 0.0,
) -> dict[str, Any]:
    """Solve for the base-case g1 that equates DCF value to today's price.

    Holds the fade bucket, WACC and gT fixed. Bisection over ``[g_low, g_high]``.
    Out-of-range and infeasible cases return a bound or None — never NaN.
    """
    result: dict[str, Any] = {
        "implied_growth": None,
        "implied_g1": None,
        "reverse_dcf_basis": "",
        "flags": [],
    }
    if price is None or price <= 0 or fcff0 is None or fcff0 <= 0 or shares <= 0:
        result["reverse_dcf_basis"] = "price, FCFF0 or shares missing"
        result["flags"] = ["reverse_dcf_infeasible"]
        return result
    v_low = dcf_equity_per_share(
        fcff0, g_low, bucket, wacc, gt, cash, debt, shares, growth_capex0
    )
    v_high = dcf_equity_per_share(
        fcff0, g_high, bucket, wacc, gt, cash, debt, shares, growth_capex0
    )
    if v_low is None or v_high is None:
        result["reverse_dcf_basis"] = "DCF value not finite at the search bounds"
        result["flags"] = ["reverse_dcf_infeasible"]
        return result
    if v_low > price:
        result.update(
            {
                "implied_growth": g_low,
                "implied_g1": g_low,
                "reverse_dcf_basis": (
                    f"price {price:.4g} is below DCF value at g1 {g_low:.0%}; "
                    "implied growth is at or below the search floor"
                ),
                "flags": ["reverse_dcf_below_range"],
            }
        )
        return result
    if v_high < price:
        result.update(
            {
                "implied_growth": g_high,
                "implied_g1": g_high,
                "reverse_dcf_basis": (
                    f"price {price:.4g} is above DCF value at g1 {g_high:.0%}; "
                    "implied growth is at or above the search cap"
                ),
                "flags": ["reverse_dcf_above_range"],
            }
        )
        return result
    lo, hi = g_low, g_high
    mid = 0.5 * (lo + hi)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        value_mid = dcf_equity_per_share(
            fcff0, mid, bucket, wacc, gt, cash, debt, shares, growth_capex0
        )
        if value_mid is None:
            result["reverse_dcf_basis"] = "DCF value not finite during bisection"
            result["flags"] = ["reverse_dcf_infeasible"]
            return result
        if value_mid < price:
            lo = mid
        else:
            hi = mid
        if abs(hi - lo) < 1e-10:
            break
    implied = 0.5 * (lo + hi)
    if not _finite(implied):
        result["reverse_dcf_basis"] = "solver produced a non-finite growth rate"
        result["flags"] = ["reverse_dcf_infeasible"]
        return result
    result.update(
        {
            "implied_growth": implied,
            "implied_g1": implied,
            "reverse_dcf_basis": (
                f"bisection on base DCF over [{g_low:.0%}, {g_high:.0%}], "
                f"bucket {bucket}, WACC {wacc:.2%}, gT {gt:.2%}"
            ),
            "flags": [],
        }
    )
    return result


def blend_fair_values(
    bucket: str,
    dcf_bear: float,
    dcf_base: float,
    dcf_bull: float,
    band_value: float | None,
) -> dict[str, Any]:
    """Durable names blend 70% DCF / 30% band. Medium and Short stay DCF-only."""
    use_band = (
        bucket == "Durable"
        and band_value is not None
        and _finite(band_value)
        and float(band_value) > 0
    )
    weight = DCF_BLEND_WEIGHT if use_band else 1.0
    band = float(band_value) if use_band else None

    def _mix(dcf: float) -> float:
        if not use_band:
            return dcf
        return weight * dcf + (1.0 - weight) * float(band)

    return {
        "dcf_weight": weight,
        "band_value": band if use_band else band_value,
        "blended_bear": _mix(dcf_bear),
        "blended_base": _mix(dcf_base),
        "blended_bull": _mix(dcf_bull),
        "blend_applied": use_band,
    }


# ── Phase 1b-3 known gaps ────────────────────────────────────────────────────


def maintenance_fcff_by_year(
    history: dict[str, dict[str, float]], tax_rate: float
) -> tuple[dict[str, float], dict[str, float]]:
    """FCFF after maintenance capex, and growth capex, for years with D&A.

    Maintenance capex is ``min(capex, D&A)``. Growth capex is the excess of
    capex over D&A. Years without D&A keep reported capex and zero growth capex.
    """
    reported = fcff_by_year(history, tax_rate)
    maint: dict[str, float] = {}
    growth: dict[str, float] = {}
    for year, fcff in reported.items():
        capex = abs(float(history.get("capex", {}).get(year, 0.0)))
        da = history.get("da", {}).get(year)
        if da is None or float(da) <= 0:
            maint[year] = fcff
            growth[year] = 0.0
            continue
        da_value = abs(float(da))
        growth_capex = max(0.0, capex - da_value)
        maint[year] = fcff + growth_capex
        growth[year] = growth_capex
    return maint, growth


def serial_acquirer_adjustment(
    fcff: dict[str, float], acquisitions: dict[str, float]
) -> dict[str, Any]:
    """Charge recurring acquisition spend when the 5-year test fires.

    Spec: if acquisition spend over 5 years exceeds 25% of cumulative FCFF,
    subtract the 5-year average acquisition spend from FCFF0. A one- to
    three-year deal burst is not serial: material spend (above 10% of that
    year's FCFF) must appear in at least 4 of the 5 years.
    """
    empty = {
        "serial_acquirer": False,
        "acquisition_avg_5y": 0.0,
        "acquisition_sum_5y": 0.0,
        "fcff_sum_5y": None,
        "acquisition_years_material": 0,
        "serial_acquirer_basis": "insufficient history or spend below the serial-acquirer test",
        "flags": [],
    }
    years = sorted(fcff)[-SERIAL_ACQUIRER_YEARS:]
    if len(years) < SERIAL_ACQUIRER_YEARS:
        empty["serial_acquirer_basis"] = (
            f"{len(years)} FCFF years (need {SERIAL_ACQUIRER_YEARS})"
        )
        return empty
    acq_sum = 0.0
    fcff_sum = 0.0
    material = 0
    for year in years:
        spend = abs(float(acquisitions.get(year, 0.0)))
        cash = float(fcff[year])
        acq_sum += spend
        fcff_sum += cash
        hurdle = SERIAL_ACQUIRER_YEAR_SHARE * abs(cash) if cash else 0.0
        if spend > 0 and (cash <= 0 or spend > hurdle):
            material += 1
    share = (acq_sum / fcff_sum) if fcff_sum > 0 else None
    fires = (
        fcff_sum > 0
        and acq_sum > SERIAL_ACQUIRER_FCFF_SHARE * fcff_sum
        and material >= SERIAL_ACQUIRER_MIN_YEARS
    )
    avg = acq_sum / len(years)
    basis = (
        f"5y acquisitions {acq_sum:.4g} vs FCFF {fcff_sum:.4g} "
        f"({share:.1%}); material years {material}/{SERIAL_ACQUIRER_YEARS}"
        if share is not None
        else f"5y acquisitions {acq_sum:.4g}; cumulative FCFF not positive"
    )
    flags = ["serial_acquirer"] if fires else []
    return {
        "serial_acquirer": fires,
        "acquisition_avg_5y": avg if fires else 0.0,
        "acquisition_sum_5y": acq_sum,
        "fcff_sum_5y": fcff_sum,
        "acquisition_years_material": material,
        "serial_acquirer_basis": basis,
        "flags": flags,
    }


def growth_capex_adjustment(
    capex: dict[str, float],
    da: dict[str, float],
    years: list[str],
    g1: float | None = None,
    gt: float | None = None,
) -> dict[str, Any]:
    """Fire when latest capex exceeds D&A and g1 exceeds terminal growth.

    If ``g1 <= gT``, total capex stays in FCFF and ``growth_capex`` is not set.
    """
    empty = {
        "growth_capex_applied": False,
        "capex_latest": None,
        "da_latest": None,
        "growth_capex_latest": 0.0,
        "growth_capex_basis": "capex at or below D&A, or D&A missing",
        "flags": [],
    }
    if not years:
        return empty
    latest = years[-1]
    capex_latest = capex.get(latest)
    da_latest = da.get(latest)
    if capex_latest is None or da_latest is None or float(da_latest) <= 0:
        empty["capex_latest"] = None if capex_latest is None else abs(float(capex_latest))
        empty["da_latest"] = None if da_latest is None else abs(float(da_latest))
        if capex_latest is not None and (da_latest is None or float(da_latest) <= 0):
            empty["flags"] = ["da_missing"]
            empty["growth_capex_basis"] = "D&A missing; total capex stays in FCFF"
        return empty
    capex_value = abs(float(capex_latest))
    da_value = abs(float(da_latest))
    growth = max(0.0, capex_value - da_value)
    if capex_value <= da_value:
        return {
            "growth_capex_applied": False,
            "capex_latest": capex_value,
            "da_latest": da_value,
            "growth_capex_latest": 0.0,
            "growth_capex_basis": (
                f"latest capex {capex_value:.4g} ≤ D&A {da_value:.4g}; "
                "total capex stays in FCFF"
            ),
            "flags": [],
        }
    if g1 is not None and gt is not None and g1 <= gt:
        return {
            "growth_capex_applied": False,
            "capex_latest": capex_value,
            "da_latest": da_value,
            "growth_capex_latest": 0.0,
            "growth_capex_basis": (
                f"latest capex {capex_value:.4g} > D&A {da_value:.4g}, but "
                f"g1 {g1:.2%} ≤ gT {gt:.2%}; total capex stays in FCFF"
            ),
            "flags": [],
        }
    return {
        "growth_capex_applied": True,
        "capex_latest": capex_value,
        "da_latest": da_value,
        "growth_capex_latest": growth,
        "growth_capex_basis": (
            f"latest capex {capex_value:.4g} > D&A {da_value:.4g}; "
            f"maintenance capex = D&A, growth capex {growth:.4g} fades with g"
        ),
        "flags": ["growth_capex"],
    }


def apply_known_gaps(
    inp: Inputs, g1: float | None = None, gt: float | None = None
) -> dict[str, Any]:
    """1b-3 cash-flow adjustments. Does not mutate ``inp``.

    The P/FCF band keeps reported equity FCF. Acquisition spend is charged
    only to DCF FCFF0. Growth capex splits only when ``g1 > gT``.
    """
    reported = dict(inp.fcff_reported or inp.fcff)
    growth_info = growth_capex_adjustment(inp.capex, inp.da, sorted(reported), g1, gt)
    growth_by_year: dict[str, float] = {}
    if growth_info["growth_capex_applied"]:
        fcff = {}
        for year, value in reported.items():
            capex = abs(float(inp.capex.get(year, 0.0)))
            da = inp.da.get(year)
            if da is None or float(da) <= 0:
                fcff[year] = value
                growth_by_year[year] = 0.0
                continue
            growth_capex = max(0.0, capex - abs(float(da)))
            fcff[year] = value + growth_capex
            growth_by_year[year] = growth_capex
    else:
        fcff = reported
    serial = serial_acquirer_adjustment(reported, inp.acquisitions)
    charge = float(serial["acquisition_avg_5y"]) if serial["serial_acquirer"] else 0.0
    flags = list(growth_info.get("flags") or []) + list(serial.get("flags") or [])
    return {
        "fcff": fcff,
        "fcff_reported": reported,
        "equity_fcf": dict(inp.equity_fcf),
        "growth": growth_info,
        "growth_by_year": growth_by_year,
        "serial": serial,
        "acquisition_charge": charge,
        "flags": flags,
    }


def starting_growth_capex(
    growth_by_year: dict[str, float], fcff_basis: str, through_cycle: bool
) -> float:
    years = sorted(growth_by_year)
    if not years:
        return 0.0
    if through_cycle:
        window = [growth_by_year[y] for y in years[-10:]]
        return statistics.fmean(window) if window else 0.0
    if fcff_basis.startswith("3-year average"):
        last3 = [growth_by_year[y] for y in years[-3:]]
        return statistics.fmean(last3) if last3 else 0.0
    return float(growth_by_year[years[-1]])


# ── engine ───────────────────────────────────────────────────────────────────


def _cagr(series: dict[str, float], years: int) -> float | None:
    keys = sorted(series)
    if len(keys) < 2:
        return None
    span = min(years, len(keys) - 1)
    first, last = series[keys[-1 - span]], series[keys[-1]]
    if first <= 0 or last <= 0:
        return None
    return (last / first) ** (1 / span) - 1


def _has_span(series: dict[str, float], years: int) -> bool:
    return len(series) >= years + 1


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _per_share(series: dict[str, float], shares: dict[str, float]) -> dict[str, float]:
    """Per-share values where both exist. Stock-funded deals add revenue and
    shares together, so per-share growth strips most acquired growth out."""
    if not shares:
        return series
    out = {y: v / shares[y] for y, v in series.items() if shares.get(y)}
    return out or series


def _window_growth(inp: Inputs, years: int) -> float | None:
    """The lower of total and per-share revenue growth.

    FCFF is a whole-firm cash flow, so growth must be whole-firm growth.
    Total revenue overstates it after stock-funded deals (SPGI/IHS Markit);
    per-share revenue overstates it after big buybacks (COKE's 2024
    repurchase). The lower of the two removes both.
    """
    if years >= 7 and not _has_span(inp.revenue, years):
        return None
    total = _cagr(inp.revenue, years)
    per_share = None
    if inp.shares_hist:
        share_series = _per_share(inp.revenue, inp.shares_hist)
        if years >= 7 and not _has_span(share_series, years):
            per_share = None
        else:
            per_share = _cagr(share_series, years)
    vals = [v for v in (total, per_share) if v is not None]
    return min(vals) if vals else None


def _latest_revenue_growth(inp: Inputs) -> float | None:
    """Most recent annual YoY, on the same total-vs-per-share rule as g1.

    Used for the deceleration cap only when eight clean quarters are missing.
    """
    return _window_growth(inp, 1)


def ttm_revenue_growth(
    quarters: list[tuple[str, float]],
    shares: dict[str, float] | None = None,
) -> tuple[float | None, str]:
    """Trailing-twelve-month revenue growth: last 4 quarters / prior 4 − 1.

    With quarterly diluted share counts on the same eight ends, growth is the
    lower of total TTM revenue and TTM revenue per share. Per share uses the
    average of the four quarterly diluted counts in each window (each count
    is that quarter's weighted average, on the same split-adjusted basis as
    annual ``shares_hist``). Without those counts, only total TTM revenue is
    used.
    """
    if len(quarters) < 8:
        return None, ""
    window = list(quarters[-8:])
    prior = window[:4]
    last = window[4:]
    prior_rev = sum(value for _end, value in prior)
    last_rev = sum(value for _end, value in last)
    if prior_rev <= 0:
        return None, ""
    total = last_rev / prior_rev - 1.0
    per_share = None
    share_map = shares or {}

    def _share(end: str) -> float | None:
        value = share_map.get(end)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        return float(value)

    if all(_share(end) is not None for end, _value in window):
        def per_window(chunk: list[tuple[str, float]]) -> float:
            revenue = sum(value for _end, value in chunk)
            average = statistics.fmean(_share(end) or 0.0 for end, _value in chunk)
            return revenue / average

        prior_ps = per_window(prior)
        last_ps = per_window(last)
        if prior_ps > 0:
            per_share = last_ps / prior_ps - 1.0
    if per_share is not None:
        return min(total, per_share), (
            "TTM min(revenue, revenue/share) last 4 quarters vs prior 4; "
            "per share is revenue over the average quarterly diluted count"
        )
    return total, "TTM revenue last 4 quarters vs prior 4"


def _deceleration_growth(inp: Inputs) -> tuple[float | None, str]:
    """TTM revenue growth, or latest annual YoY when eight quarters are missing."""
    ordered = sorted((str(end), float(value)) for end, value in (inp.quarterly_revenue or {}).items())
    if ordered:
        # Stored quarters are already discrete. Keep only the trailing run of
        # consecutive ends so a missing quarter is not summed into the TTM.
        trailing = [ordered[-1]]
        for end, value in reversed(ordered[:-1]):
            try:
                gap = (date.fromisoformat(trailing[0][0]) - date.fromisoformat(end)).days
            except ValueError:
                break
            if 70 <= gap <= 110:
                trailing.insert(0, (end, value))
            else:
                break
        growth, how = ttm_revenue_growth(trailing, inp.quarterly_shares)
        if growth is not None:
            return growth, how
    annual = _latest_revenue_growth(inp)
    if annual is None:
        return None, ""
    return annual, "latest annual YoY (fewer than 8 clean quarters)"


def baseline_growth(inp: Inputs, through_cycle: bool, policy: Policy) -> tuple[float, str]:
    """Revenue growth over 3 and 5 years, with a temporary-slump guard.

    Revenue only, not FCFF: FCFF growth in a margin-expansion phase (EME, FIX,
    COKE in 2021-25) would be extrapolated for 7+ years. Here FCFF grows with
    revenue at today's margin. Each window uses the lower of total and
    per-share revenue (1a.3). When the 3- and 5-year windows differ by more
    than 5pp, the lower is used. If the 3-year CAGR is negative while the
    5-year and 10-year CAGRs are positive, the 10-year CAGR is used instead
    so a temporary slump does not lock g1 at zero.

    When trailing-twelve-month revenue growth (last four quarters over the
    prior four) is at least 3pp below that 3–5y figure, g1 is capped at
    ``max(0, TTM + 3pp)`` and the basis records ``g1_deceleration_capped``.
    Fewer than eight clean quarters falls back to the latest annual YoY,
    with the same 3pp rule. The slump guard is left alone: it already
    exists so one soft patch does not zero a long positive record.
    """
    g3 = _window_growth(inp, 3)
    g5 = _window_growth(inp, 5)
    g10, long_years = None, None
    for span in LONG_WINDOW_YEARS:
        g10 = _window_growth(inp, span)
        if g10 is not None:
            long_years = span
            break
    slump = g3 is not None and g3 < 0 and g5 is not None and g5 > 0 and g10 is not None and g10 > 0
    vals = [v for v in (g3, g5) if v is not None]
    if slump:
        g, how = g10, (
            f"temporary-slump guard: 3y negative, 5y and {long_years}y positive; "
            f"using {long_years}y CAGR"
        )
    elif not vals:
        g, how = 0.0, "no usable history"
    elif len(vals) == 2 and abs(g3 - g5) > 0.05:
        g, how = min(vals), "lower of 3y/5y (windows differ >5pp)"
    else:
        g, how = statistics.fmean(vals), "average of 3y/5y"
    cap = policy.g1_cap_cycle if through_cycle else policy.g1_cap
    if not slump:
        recent, recent_how = _deceleration_growth(inp)
        if recent is not None and recent <= g - G1_DECELERATION_GAP:
            capped = max(0.0, recent + G1_DECELERATION_CAP)
            # A result the ordinary 0–20% (or cycle) clamp would have produced
            # anyway is not a deceleration event. A gap of exactly 3pp caps
            # at the uncapped g1 and still records the flag.
            if capped <= g and capped < cap:
                g = capped
                how = (
                    f"{how}; {G1_DECELERATION_FLAG}: {recent_how} {recent:.2%} "
                    f"is at least {G1_DECELERATION_GAP:.0%} below the 3–5y figure; "
                    f"cap at max(0, recent+{G1_DECELERATION_CAP:.0%})"
                )
    g3s = "n/a" if g3 is None else f"{g3:.2%}"
    g5s = "n/a" if g5 is None else f"{g5:.2%}"
    g10s = "n/a" if g10 is None else f"{g10:.2%} ({long_years}y)"
    return (
        _clamp(g, 0.0, cap),
        f"min(revenue, revenue/share) CAGR 3y {g3s}, 5y {g5s}, long {g10s}; {how}",
    )


def tier2_hold_floor(policy: Policy | None = None) -> float:
    """Lowest Hold margin of safety that still promotes to Tier 2.

    Accumulate starts at ``policy.accumulate_mos``. Holds within 5pp of that
    line qualify; the 5pp gap is the rule, the Accumulate line is not copied
    as a literal.
    """
    chosen = policy or DEFAULT_POLICY
    return float(chosen.accumulate_mos) - TIER2_NEAR_ACCUMULATE_GAP


def tier2_v2_qualifies(result: dict | None, policy: Policy | None = None) -> bool:
    """True for a valued v2 Buy, Accumulate, or near-Accumulate Hold.

    Trim, Avoid, ``not_valued``, and anything without a DCF rating do not
    qualify. Non-DCF names are a separate lane; this predicate does not
    accept them.
    """
    if not isinstance(result, dict) or result.get("status") != "valued":
        return False
    rating = str(result.get("rating") or "")
    if rating in {"Buy", "Accumulate"}:
        return True
    if rating != "Hold":
        return False
    mos = result.get("margin_of_safety")
    if isinstance(mos, bool) or not isinstance(mos, (int, float)):
        return False
    return float(mos) >= tier2_hold_floor(policy)


def starting_fcff(inp: Inputs, through_cycle: bool, policy: Policy) -> tuple[float | None, str]:
    years = sorted(inp.fcff)
    if not years:
        return None, "no FCFF history"
    if through_cycle:
        margins = [inp.fcff[y] / inp.revenue[y] for y in years[-10:] if inp.revenue.get(y)]
        latest_rev = inp.revenue.get(sorted(inp.revenue)[-1]) if inp.revenue else None
        if margins and latest_rev:
            m = statistics.fmean(margins)
            return m * latest_rev, f"mid-cycle FCFF margin {m:.4f} over {len(margins)}y x latest revenue"
    latest = inp.fcff[years[-1]]
    last3 = [inp.fcff[y] for y in years[-3:]]
    avg3 = statistics.fmean(last3)
    if avg3 and abs(latest - avg3) / abs(avg3) > policy.normalize_gap:
        return avg3, f"3-year average (latest {latest:.4g} differs >{policy.normalize_gap:.0%})"
    return latest, f"latest fiscal year {years[-1]}"


def discount_rate(inp: Inputs, policy: Policy) -> dict[str, float | str | None]:
    rf = inp.rf if inp.rf is not None else policy.rf_default
    beta = inp.beta if inp.beta is not None else policy.beta
    mcap = inp.market_cap or inp.price * inp.shares
    size = policy.size_premium if mcap and mcap < policy.size_cutoff else 0.0
    coe = rf + beta * policy.erp + size
    tax = inp.tax_rate if inp.tax_rate is not None else policy.tax_default
    tax = _clamp(tax, policy.tax_floor, policy.tax_cap)
    basis = inp.beta_basis or (
        "measured beta" if inp.beta is not None else "default beta 1.0 (history not supplied)"
    )
    rates: dict[str, float | str | None] = {
        "rf": rf,
        "beta": beta,
        "beta_raw": inp.beta_raw,
        "beta_basis": basis,
        "coe": coe,
        "tax": tax,
    }
    if inp.debt <= inp.cash or inp.debt <= 0:
        # Net cash: discount at the cost of equity (intentional, conservative).
        rates.update({"kd_after_tax": 0.0, "weight_debt": 0.0, "wacc": coe})
        return rates
    kd = (abs(inp.interest) / inp.debt) if inp.interest else rf
    kd = _clamp(kd, rf, rf + 0.06)
    wd = inp.debt / (inp.debt + mcap)
    wacc = (1 - wd) * coe + wd * kd * (1 - tax)
    rates.update({"kd_after_tax": kd * (1 - tax), "weight_debt": wd, "wacc": wacc})
    return rates


def default_bucket(roic: float | None, wacc: float) -> str:
    """Fallback when fewer than 5 years of ROIC history exist.

    Durable needs 5-year persistence. Until that history is available the
    base case tops out at Medium; the bull case can still step up to Durable.
    """
    if roic is not None and roic > wacc:
        return "Medium"
    return "Short"


def persistence_bucket(
    roic_hist: dict[str, float] | None, current_roic: float | None, wacc: float
) -> tuple[str, str]:
    """Default fade bucket from measured ROIC persistence.

    Durable: ROIC ≥ 15% in each of the last 5 years.
    Medium: ROIC > WACC in at least 4 of the last 5 years.
    Short: everything else.
    Fewer than 5 years of history falls back to the current-ROIC proxy.
    """
    hist = roic_hist or {}
    years = sorted(hist)[-ROIC_PERSISTENCE_YEARS:]
    values = [hist[y] for y in years]
    if len(values) < ROIC_PERSISTENCE_YEARS:
        bucket = default_bucket(current_roic, wacc)
        return (
            bucket,
            f"fallback: {len(values)} years of ROIC history (need {ROIC_PERSISTENCE_YEARS}); "
            f"current-ROIC proxy → {bucket}",
        )
    if all(v >= ROIC_DURABLE for v in values):
        return "Durable", "ROIC ≥ 15% in each of the last 5 years"
    above = sum(1 for v in values if v > wacc)
    if above >= ROIC_MEDIUM_YEARS:
        return "Medium", f"ROIC > WACC in {above} of the last 5 years"
    return "Short", f"ROIC > WACC in {above} of the last 5 years"


def growth_path(g1: float, high_years: int, gt: float, horizon: int = 10) -> list[float]:
    path = []
    fade_years = horizon - high_years
    for year in range(1, horizon + 1):
        if year <= high_years:
            path.append(g1)
        else:
            step = (year - high_years) / fade_years
            path.append(g1 + (gt - g1) * step)
    return path


def dcf_value(
    fcff0: float,
    path: list[float],
    wacc: float,
    gt: float,
    growth_capex0: float = 0.0,
    g1: float | None = None,
) -> dict[str, float]:
    """Two-stage FCFF DCF. Optional growth capex fades with the year's growth.

    When ``growth_capex0`` is 0 the path is the 1a/1b-2 reported-FCFF path.
    When the growth-capex rule fires, ``fcff0`` is after maintenance capex
    (D&A) and each year's     growth capex is ``growth_capex0`` scaled by firm
    growth and by ``min(1, g_t / g1)``. High-growth years still pay today's
    growth capex; fade years pay less when growth declines. The charge never
    rises above the high-growth amount if the path ticks up toward gT.
    """
    pv = 0.0
    cf_maint = fcff0
    cf = fcff0
    gc0 = float(growth_capex0 or 0.0)
    for t, g in enumerate(path, start=1):
        cf_maint *= 1 + g
        gc = 0.0
        if gc0 and fcff0:
            scale = cf_maint / fcff0
            # Fade only reduces the growth-capex charge. If g1 is below gT the
            # path can rise toward terminal growth; that must not increase the
            # charge above the high-growth amount (WMB g1 ~2% vs gT 2.5%).
            factor = min(1.0, max(g, 0.0) / g1) if g1 is not None and g1 > 0 else 1.0
            gc = gc0 * scale * factor
        cf = cf_maint - gc
        pv += cf / (1 + wacc) ** t
    tv = cf * (1 + gt) / (wacc - gt)
    pv_tv = tv / (1 + wacc) ** len(path)
    ev = pv + pv_tv
    return {"ev": ev, "pv_explicit": pv, "pv_terminal": pv_tv, "tv_share": pv_tv / ev if ev else math.nan}


def rate(
    mos: float,
    bear_value: float,
    price: float,
    policy: Policy,
    implied_g1: float | None = None,
    best_cagr: float | None = None,
) -> str:
    if mos >= policy.buy_mos and bear_value >= price:
        return "Buy"
    if mos >= policy.accumulate_mos:
        return "Accumulate"
    reverse_avoid = (
        mos < 0
        and implied_g1 is not None
        and best_cagr is not None
        and _finite(implied_g1)
        and _finite(best_cagr)
        and implied_g1 > best_cagr + REVERSE_DCF_AVOID_GAP
    )
    if mos < policy.avoid_mos or reverse_avoid:
        return "Avoid"
    if mos >= policy.hold_floor:
        return "Hold"
    return "Trim"


def value(
    inp: Inputs,
    framework: str,
    policy: Policy = DEFAULT_POLICY,
    group: str = "",
    cluster: str = "",
) -> dict[str, Any]:
    cluster = cluster or inp.cluster
    through_cycle = uses_through_cycle(framework, group, inp.ticker, cluster)
    g1_preview, _g_basis_preview = baseline_growth(inp, through_cycle, policy)
    rates_preview = discount_rate(inp, policy)
    gt_preview = min(policy.terminal_growth_cap, float(rates_preview["rf"]))
    gaps = apply_known_gaps(inp, g1_preview, gt_preview)
    work = Inputs(
        ticker=inp.ticker,
        price=inp.price,
        shares=inp.shares,
        cash=inp.cash,
        debt=inp.debt,
        revenue=inp.revenue,
        fcff=gaps["fcff"],
        shares_hist=inp.shares_hist,
        interest=inp.interest,
        tax_rate=inp.tax_rate,
        roic=inp.roic,
        market_cap=inp.market_cap,
        rf=inp.rf,
        notes=list(inp.notes),
        beta=inp.beta,
        beta_raw=inp.beta_raw,
        beta_basis=inp.beta_basis,
        roic_hist=inp.roic_hist,
        cluster=inp.cluster,
        equity_fcf=gaps["equity_fcf"],
        period_ends=inp.period_ends,
        year_end_prices=inp.year_end_prices,
        cash_basis=inp.cash_basis,
        cash_tag=inp.cash_tag,
        restricted_cash=inp.restricted_cash,
        client_funds_cash=inp.client_funds_cash,
        acquisitions=inp.acquisitions,
        capex=inp.capex,
        da=inp.da,
        fcff_reported=gaps["fcff_reported"],
        quarterly_revenue=dict(inp.quarterly_revenue),
        quarterly_shares=dict(inp.quarterly_shares),
    )
    reported_inp = Inputs(
        ticker=inp.ticker,
        price=inp.price,
        shares=inp.shares,
        cash=inp.cash,
        debt=inp.debt,
        revenue=inp.revenue,
        fcff=gaps["fcff_reported"],
    )
    fcff0, fcff_basis = starting_fcff(reported_inp, through_cycle, policy)
    growth_capex0 = 0.0
    if gaps["growth"]["growth_capex_applied"] and fcff0 is not None:
        growth_capex0 = starting_growth_capex(
            gaps["growth_by_year"], fcff_basis, through_cycle
        )
        # Keep the 1a FCFF0 normalize rule on reported cash flow, then add
        # back the matching growth capex. The DCF deducts that growth capex
        # in high-growth years and fades it later.
        fcff0 = fcff0 + growth_capex0
        fcff_basis = (
            f"{fcff_basis}; growth capex {growth_capex0:.4g} added back to "
            "maintenance FCFF0 and faded with g"
        )
    acquisition_charge = float(gaps["acquisition_charge"] or 0.0)
    fcff0_before_acquisitions = fcff0
    if fcff0 is not None and acquisition_charge:
        fcff0 = fcff0 - acquisition_charge
        fcff_basis = (
            f"{fcff_basis}; serial acquirer: minus 5y average acquisition spend "
            f"{acquisition_charge:.4g}"
        )
    out: dict[str, Any] = {
        "ticker": inp.ticker,
        "framework": framework,
        "fade_path": "through-cycle" if through_cycle else "standard",
        "fcff0_basis": fcff_basis,
    }
    if fcff0 is None or fcff0 <= 0 or inp.shares <= 0:
        reason = "FCFF0 missing or not positive, or no shares"
        if (
            fcff0_before_acquisitions is not None
            and fcff0_before_acquisitions > 0
            and acquisition_charge
            and (fcff0 is None or fcff0 <= 0)
        ):
            reason = (
                "serial-acquirer charge exceeds FCFF0 "
                f"({fcff0_before_acquisitions:.4g} minus 5y average acquisitions "
                f"{acquisition_charge:.4g})"
            )
        out.update(
            {
                "status": "not_valued",
                "reason": reason,
                "fcff0_before_acquisitions": fcff0_before_acquisitions,
                "serial_acquirer": bool(gaps["serial"]["serial_acquirer"]),
                "acquisition_avg_5y": gaps["serial"]["acquisition_avg_5y"],
                "acquisition_sum_5y": gaps["serial"]["acquisition_sum_5y"],
                "fcff_sum_5y": gaps["serial"]["fcff_sum_5y"],
                "acquisition_years_material": gaps["serial"]["acquisition_years_material"],
                "serial_acquirer_basis": gaps["serial"]["serial_acquirer_basis"],
                "growth_capex_applied": bool(gaps["growth"]["growth_capex_applied"]),
                "growth_capex_basis": gaps["growth"]["growth_capex_basis"],
                "cash_basis": inp.cash_basis,
                "flags": list(gaps.get("flags") or []) + list(inp.notes),
            }
        )
        return out
    g1, g_basis = baseline_growth(work, through_cycle, policy)
    rates = discount_rate(inp, policy)
    wacc = float(rates["wacc"])
    gt = min(policy.terminal_growth_cap, float(rates["rf"]))
    bucket, bucket_basis = persistence_bucket(inp.roic_hist, inp.roic, wacc)
    idx = _ORDER.index(bucket)
    scenarios: dict[str, dict[str, Any]] = {}
    for name, dg, dstep, dw in (
        ("bear", -policy.scenario_g, -1, policy.scenario_wacc),
        ("base", 0.0, 0, 0.0),
        ("bull", policy.scenario_g, 1, -policy.scenario_wacc),
    ):
        g = _clamp(g1 + dg, 0.0, 0.25)
        b = _ORDER[max(0, min(2, idx + dstep))]
        w = wacc + dw
        res = dcf_value(fcff0, growth_path(g, BUCKETS[b], gt), w, gt, growth_capex0, g)
        equity = res["ev"] + inp.cash - inp.debt
        scenarios[name] = {
            "g1": g,
            "bucket": b,
            "wacc": w,
            "ev": res["ev"],
            "tv_share": res["tv_share"],
            "equity": equity,
            "per_share": equity / inp.shares,
        }
    dcf_bear = scenarios["bear"]["per_share"]
    dcf_base = scenarios["base"]["per_share"]
    dcf_bull = scenarios["bull"]["per_share"]
    band = historical_pfcf_band(
        work.equity_fcf,
        inp.shares_hist,
        inp.year_end_prices,
        inp.price,
        fallback_shares=inp.shares,
    )
    blend = blend_fair_values(
        bucket, dcf_bear, dcf_base, dcf_bull, band.get("band_value")
    )
    reverse = solve_implied_g1(
        fcff0,
        inp.price,
        bucket,
        wacc,
        gt,
        inp.cash,
        inp.debt,
        inp.shares,
        growth_capex0=growth_capex0,
    )
    best_cagr, best_cagr_basis = best_10y_rev_cagr(work)
    fair_bear = float(blend["blended_bear"])
    fair_base = float(blend["blended_base"])
    fair_bull = float(blend["blended_bull"])
    mos = (fair_base - inp.price) / fair_base if fair_base > 0 else -math.inf
    implied = reverse.get("implied_g1")
    flags = []
    if scenarios["base"]["tv_share"] > 0.80:
        flags.append("tv_share_above_80pct")
    flags.extend(band.get("flags") or [])
    flags.extend(reverse.get("flags") or [])
    flags.extend(gaps.get("flags") or [])
    reverse_avoid = (
        mos < 0
        and implied is not None
        and best_cagr is not None
        and _finite(implied)
        and _finite(best_cagr)
        and float(implied) > float(best_cagr) + REVERSE_DCF_AVOID_GAP
    )
    if reverse_avoid:
        flags.append("reverse_dcf_avoid")
    if G1_DECELERATION_FLAG in str(g_basis):
        flags.append(G1_DECELERATION_FLAG)
    rating = rate(
        mos,
        fair_bear,
        inp.price,
        policy,
        implied_g1=implied if _finite(implied) else None,
        best_cagr=best_cagr,
    )
    out.update(
        {
            "status": "valued",
            "price": inp.price,
            "fcff0": fcff0,
            "fcff0_before_acquisitions": fcff0_before_acquisitions,
            "fcff0_reported": starting_fcff(
                Inputs(
                    ticker=inp.ticker,
                    price=inp.price,
                    shares=inp.shares,
                    cash=inp.cash,
                    debt=inp.debt,
                    revenue=inp.revenue,
                    fcff=gaps["fcff_reported"],
                ),
                through_cycle,
                policy,
            )[0],
            "serial_acquirer": bool(gaps["serial"]["serial_acquirer"]),
            "acquisition_avg_5y": gaps["serial"]["acquisition_avg_5y"],
            "acquisition_sum_5y": gaps["serial"]["acquisition_sum_5y"],
            "fcff_sum_5y": gaps["serial"]["fcff_sum_5y"],
            "acquisition_years_material": gaps["serial"]["acquisition_years_material"],
            "serial_acquirer_basis": gaps["serial"]["serial_acquirer_basis"],
            "growth_capex_applied": bool(gaps["growth"]["growth_capex_applied"]),
            "growth_capex0": growth_capex0,
            "capex_latest": gaps["growth"]["capex_latest"],
            "da_latest": gaps["growth"]["da_latest"],
            "growth_capex_basis": gaps["growth"]["growth_capex_basis"],
            "cash_basis": inp.cash_basis,
            "cash_tag": inp.cash_tag,
            "restricted_cash": inp.restricted_cash,
            "client_funds_cash": inp.client_funds_cash,
            "g1": g1,
            "g1_basis": g_basis,
            "terminal_growth": gt,
            "bucket": bucket,
            "bucket_basis": bucket_basis,
            "rates": rates,
            "beta": rates["beta"],
            "beta_raw": rates["beta_raw"],
            "beta_basis": rates["beta_basis"],
            "net_cash": inp.cash - inp.debt,
            "scenarios": scenarios,
            "dcf_bear": dcf_bear,
            "dcf_base": dcf_base,
            "dcf_bull": dcf_bull,
            "pfcf_years_used": band["pfcf_years_used"],
            "pfcf_median": band["pfcf_median"],
            "pfcf_p10": band["pfcf_p10"],
            "pfcf_p90": band["pfcf_p90"],
            "pfcf_current": band["pfcf_current"],
            "pfcf_current_percentile": band["pfcf_current_percentile"],
            "pfcf_basis": band["pfcf_basis"],
            "current_fcf_per_share": band["current_fcf_per_share"],
            "band_value": blend["band_value"] if blend["blend_applied"] else band.get("band_value"),
            "fv_multiple": band.get("fv_multiple"),
            "dcf_weight": blend["dcf_weight"],
            "blend_applied": blend["blend_applied"],
            "blended_bear": fair_bear,
            "blended_base": fair_base,
            "blended_bull": fair_bull,
            "fair_value_bear": fair_bear,
            "fair_value_base": fair_base,
            "fair_value_bull": fair_bull,
            "implied_growth": implied,
            "implied_g1": implied,
            "reverse_dcf_basis": reverse.get("reverse_dcf_basis"),
            "best_10y_rev_cagr": best_cagr,
            "best_10y_rev_cagr_basis": best_cagr_basis,
            "reverse_dcf_avoid": reverse_avoid,
            "margin_of_safety": mos,
            "rating": rating,
            "flags": flags + list(inp.notes),
        }
    )
    return out


def format_text(result: dict[str, Any]) -> str:
    if result.get("status") != "valued":
        return f"Valuation v2 (Phase 1b-3): not valued — {result.get('reason')}."
    s = result["scenarios"]
    r = result["rates"]
    beta = r.get("beta")
    beta_s = "n/a" if beta is None else f"{float(beta):.2f}"
    raw = r.get("beta_raw")
    raw_s = "" if raw is None else f", raw {float(raw):.2f}"
    dcf_bear = result.get("dcf_bear", s["bear"]["per_share"])
    dcf_base = result.get("dcf_base", s["base"]["per_share"])
    dcf_bull = result.get("dcf_bull", s["bull"]["per_share"])
    lines = [
        "Valuation v2 (Phase 1b-3, code-computed; use these numbers verbatim, do not set your own fair value or rating):",
        f"- FCFF0 {result['fcff0']:.4g} ({result['fcff0_basis']}); g1 {result['g1']:.2%} ({result['g1_basis']}); "
        f"fade bucket {result['bucket']} ({result.get('bucket_basis', '')}; {result['fade_path']} path); "
        f"terminal growth {result['terminal_growth']:.2%}.",
        f"- WACC {float(r['wacc']):.2%} (β {beta_s}{raw_s}; rf {float(r['rf']):.2%}, "
        f"cost of equity {float(r['coe']):.2%}, debt weight {float(r['weight_debt']):.0%}); "
        f"net cash {result['net_cash']:.4g}.",
        f"- DCF fair value per share: bear {float(dcf_bear):.2f} / base {float(dcf_base):.2f} / "
        f"bull {float(dcf_bull):.2f}.",
    ]
    band = result.get("band_value")
    years_used = result.get("pfcf_years_used") or 0
    if band is not None and _finite(band):
        median = result.get("pfcf_median")
        p10 = result.get("pfcf_p10")
        p90 = result.get("pfcf_p90")
        current = result.get("pfcf_current")
        pct = result.get("pfcf_current_percentile")
        median_s = "n/a" if median is None else f"{float(median):.1f}x"
        p10_s = "n/a" if p10 is None else f"{float(p10):.1f}x"
        p90_s = "n/a" if p90 is None else f"{float(p90):.1f}x"
        current_s = "n/a" if current is None else f"{float(current):.1f}x"
        pct_s = "n/a" if pct is None else f"{float(pct):.0f}th"
        lines.append(
            f"- Historical P/FCF band ({years_used}y): median {median_s}, "
            f"p10 {p10_s}, p90 {p90_s}; current {current_s} ({pct_s} percentile); "
            f"band value {float(band):.2f}."
        )
    else:
        lines.append(
            f"- Historical P/FCF band: unavailable ({result.get('pfcf_basis') or 'insufficient history'})."
        )
    weight = result.get("dcf_weight", 1.0)
    lines.append(
        f"- Blended fair value per share (DCF weight {float(weight):.0%}): "
        f"bear {float(result.get('fair_value_bear', dcf_bear)):.2f} / "
        f"base {float(result['fair_value_base']):.2f} / "
        f"bull {float(result.get('fair_value_bull', dcf_bull)):.2f}; "
        f"price {result['price']:.2f}; margin of safety {result['margin_of_safety']:.1%}."
    )
    implied = result.get("implied_growth")
    best = result.get("best_10y_rev_cagr")
    implied_s = "n/a" if implied is None or not _finite(implied) else f"{float(implied):.2%}"
    best_s = "n/a" if best is None or not _finite(best) else f"{float(best):.2%}"
    lines.append(
        f"- Reverse DCF implied g1 {implied_s}; best 10y revenue CAGR {best_s}."
    )
    lines.append(
        f"- Terminal value share of EV (base) {s['base']['tv_share']:.0%}. Rating (by rule): {result['rating']}."
    )
    if result.get("serial_acquirer"):
        lines.append(
            f"- Serial acquirer: 5y average acquisition spend "
            f"{float(result.get('acquisition_avg_5y') or 0.0):.4g} charged to FCFF0 "
            f"({result.get('serial_acquirer_basis')})."
        )
    if result.get("growth_capex_applied"):
        lines.append(
            f"- Growth capex: {result.get('growth_capex_basis')}; "
            f"FCFF0 growth-capex charge {float(result.get('growth_capex0') or 0.0):.4g}."
        )
    if result.get("cash_basis"):
        lines.append(
            f"- Bridge cash basis: {result.get('cash_basis')}; "
            f"restricted cash {float(result.get('restricted_cash') or 0.0):.4g}; "
            f"client-fund cash {float(result.get('client_funds_cash') or 0.0):.4g}."
        )
    if result.get("flags"):
        lines.append(f"- Flags: {', '.join(result['flags'])}.")
    return "\n".join(lines)


def _listing_shares(record: dict[str, Any]) -> float | None:
    """Current shares on the listing basis, with a market-cap sanity check."""
    from tradingagents.dataflows.share_basis import scale_share_count, share_counts_disagree

    def num(key: str) -> float | None:
        value = record.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    shares = num("shares_outstanding") or num("diluted_shares")
    price = num("prior_close")
    provider_shares = num("provider_shares")
    provider_mcap = num("provider_market_cap")
    implied = None
    if provider_shares not in (None, 0):
        implied = provider_shares
    elif provider_mcap not in (None, 0) and price not in (None, 0):
        implied = provider_mcap / price
    if shares is None:
        return implied
    if implied not in (None, 0):
        shares = scale_share_count(shares, implied) or shares
        if share_counts_disagree(shares, implied) or abs(shares - implied) / implied > 0.25:
            return implied
    return shares


def _listing_fx_rate(record: dict[str, Any], payload: dict) -> tuple[float | None, str]:
    """USD per unit of reporting currency. Empty reason means conversion is ready."""
    from tradingagents.dataflows.sec_companyfacts import _gaap, _money_unit

    reporting = str(record.get("reporting_currency") or record.get("currency") or "").upper()
    if not reporting:
        reporting = _money_unit(_gaap(payload))
    if reporting in {"", "USD"}:
        return 1.0, ""
    rate = record.get("fx_rate")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
        return float(rate), ""
    try:
        from tradingagents.dataflows.eodhd import fetch_fx_to_usd

        quoted = fetch_fx_to_usd(reporting, str(record.get("prior_close_date") or "") or None)
    except Exception:
        quoted = None
    if quoted and quoted.get("fx_rate"):
        return float(quoted["fx_rate"]), ""
    fallback = _yfinance_fx_to_usd(reporting)
    if fallback:
        return fallback, ""
    return None, f"reporting currency {reporting} cannot be converted to the USD listing"


def _yfinance_fx_to_usd(code: str) -> float | None:
    """USD value of one unit of ``code`` from the yfinance FX fallback."""
    symbol = (code or "").strip().upper()
    if not symbol or symbol == "USD":
        return 1.0
    try:
        import yfinance as yf

        direct = yf.Ticker(f"{symbol}USD=X").history(period="5d")
        if direct is not None and not direct.empty:
            close = float(direct["Close"].iloc[-1])
            if close > 0:
                return close
        inverse = yf.Ticker(f"USD{symbol}=X").history(period="5d")
        if inverse is not None and not inverse.empty:
            close = float(inverse["Close"].iloc[-1])
            if close > 0:
                return 1.0 / close
    except Exception:
        return None
    return None


def inputs_from_record(
    record: dict[str, Any], payload: dict, rf: float | None, splits: Any = None
) -> Inputs | None:
    """Build inputs from a screen record plus its companyfacts payload."""

    def num(key: str) -> float | None:
        value = record.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    price = num("prior_close")
    shares = _listing_shares(record)
    if not price or not shares:
        return None
    fx_rate, fx_reason = _listing_fx_rate(record, payload)
    if fx_reason:
        record["_v2_fx_reason"] = fx_reason
        return None
    hist = history_from_companyfacts(payload, splits, fx_rate=fx_rate)
    debt = num("total_debt") or 0.0
    converted = str(record.get("fx_status") or "") == "converted"
    if fx_rate not in (None, 1.0) and not converted:
        debt = debt * float(fx_rate)
    notes: list[str] = []
    lease = num("operating_lease_liability")
    if record.get("operating_leases_included_in_debt") and lease:
        # FCFF is after rent, so operating leases stay out of debt (no double count).
        debt = max(0.0, debt - lease)
        notes.append("operating_leases_excluded_from_debt")
    tax = num("tax_rate")
    tax_used = _clamp(tax if tax is not None else Policy.tax_default, Policy.tax_floor, Policy.tax_cap)
    interest_years = sorted(hist.get("interest", {}))
    ticker = str(record.get("ticker") or "")
    cluster = str(record.get("cluster") or "") or universe_cluster(ticker)
    cash = num("cash") or 0.0
    if fx_rate not in (None, 1.0) and not converted:
        cash = cash * float(fx_rate)
    cash_basis = "screen cash"
    cash_tag = ""
    restricted_cash = 0.0
    client_funds_cash = 0.0
    try:
        from tradingagents.dataflows.sec_companyfacts import resolve_unrestricted_cash

        resolved = resolve_unrestricted_cash(payload)
        if resolved.get("cash") is not None:
            cash = float(resolved["cash"])
            cash_basis = str(resolved.get("cash_basis") or "")
            cash_tag = str(resolved.get("cash_tag") or "")
            restricted_cash = float(resolved.get("restricted_cash") or 0.0)
            client_funds_cash = float(resolved.get("client_funds_cash") or 0.0)
            if fx_rate not in (None, 1.0):
                cash *= float(fx_rate)
                restricted_cash *= float(fx_rate)
                client_funds_cash *= float(fx_rate)
            for flag in resolved.get("flags") or []:
                if flag not in notes:
                    notes.append(flag)
    except Exception:
        notes.append("cash_basis_assumed")
        cash_basis = "screen cash; unrestricted tags unavailable"
    fcff = fcff_by_year(hist, tax_used)
    return Inputs(
        ticker=ticker,
        price=price,
        shares=shares,
        cash=cash,
        debt=debt,
        revenue=hist.get("revenue", {}),
        fcff=fcff,
        shares_hist=hist.get("shares", {}),
        interest=(
            (num("interest_expense") * float(fx_rate) if num("interest_expense") is not None and fx_rate not in (None, 1.0) and not converted else num("interest_expense"))
            or (hist["interest"][interest_years[-1]] if interest_years else None)
        ),
        tax_rate=tax,
        roic=num("roic"),
        market_cap=num("market_cap"),
        rf=rf,
        notes=notes,
        roic_hist=roic_by_year(payload),
        cluster=cluster,
        equity_fcf=equity_fcf_by_year(hist),
        period_ends=period_ends_from_companyfacts(payload),
        cash_basis=cash_basis,
        cash_tag=cash_tag,
        restricted_cash=restricted_cash,
        client_funds_cash=client_funds_cash,
        acquisitions=hist.get("acquisitions", {}),
        capex=hist.get("capex", {}),
        da=hist.get("da", {}),
        fcff_reported=fcff,
        quarterly_revenue=hist.get("quarterly_revenue", {}),
        quarterly_shares=hist.get("quarterly_shares", {}),
    )


def run_for_record(record: dict[str, Any], framework: str, group: str) -> dict[str, Any] | None:
    """v1 hook. Returns None (v1 unchanged) unless the flag covers this ticker."""
    ticker = record.get("ticker")
    if not enabled_for(ticker):
        return None
    cluster = str(record.get("cluster") or "") or universe_cluster(str(ticker) if ticker else None)
    ok, why = eligible(ticker, framework, group, cluster=cluster, record=record)
    if not ok:
        return {"status": "not_eligible", "reason": why}
    try:
        from tradingagents.dataflows.sec_companyfacts import fetch_companyfacts

        payload = fetch_companyfacts(str(ticker))
        ok, why = eligible(
            ticker, framework, group, cluster=cluster, payload=payload, record=record
        )
        if not ok:
            return {"status": "not_eligible", "reason": why}
        rf, _src = resolve_rf()
        try:
            from tradingagents.dataflows.share_basis import fetch_split_history

            splits = fetch_split_history(str(ticker))
        except Exception:
            splits = []
        inp = inputs_from_record(record, payload, rf, splits)
        if inp is None:
            reason = str(record.get("_v2_fx_reason") or "price or shares missing")
            return {"status": "not_valued", "reason": reason}
        usable = usable_history_years(inp.revenue, inp.fcff)
        if len(usable) < MIN_VALUATION_YEARS:
            return {
                "status": "not_valued",
                "reason": (
                    f"usable annual history {len(usable)}y is under "
                    f"{MIN_VALUATION_YEARS} years"
                ),
                "flags": ["short_history"],
                "usable_history_years": len(usable),
            }
        measured = resolve_beta(str(ticker))
        inp.beta = float(measured["beta"])
        inp.beta_raw = measured.get("beta_raw")
        inp.beta_basis = str(measured.get("beta_basis") or "")
        years = sorted(set(inp.equity_fcf) | set(inp.period_ends) | set(inp.revenue))
        inp.year_end_prices = resolve_year_end_prices(
            str(ticker), inp.period_ends, years
        )
        cluster = str(record.get("cluster") or inp.cluster or cluster or "")
        return value(inp, framework, group=group, cluster=cluster)
    except Exception as exc:  # never break v1 over the pilot
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}


# The pilot runs through the normal screen and Tier 2 with the flag set, e.g.
#   TRADINGAGENTS_VALUATION_V2=EME,INTU,MTD,COKE,WSM,WMB,SPGI,FIX
# Each memo's valuation stage then carries the v2 block, and the record's
# valuation outputs carry ``valuation_v2`` for the pilot table.
