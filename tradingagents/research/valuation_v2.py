"""Valuation v2, Phase 1b-1 calibration (behind a flag; see docs/VALUATION_V2_SPEC.md).

Phase 1a is the smallest change that fixes v1's main error (every DCF name
valued as ``FCF0 / (WACC - 3%)``):

1. Two-stage FCFF DCF: the company's own growth for the high-growth years,
   a linear fade to terminal growth by year 10, Gordon terminal value.
2. An EV-to-equity bridge: EV + cash - total debt, over current shares.
3. Ratings set by code from the margin of safety, not by the agents.

Phase 1b-1 adds the calibration rules from the 2026-12-20 out-of-sample
plan: measured beta, 5-year ROIC-persistence buckets, the temporary-slump
growth guard, and LTL trucking on the through-cycle path.

Deferred to later 1b PRs: the value-driver terminal value, reverse DCF,
the historical P/FCF band, the bounded AI schema, working-capital
smoothing, serial-acquirer adjustments, and unrestricted-cash tags.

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
EXCLUDED_GROUPS = frozenset({"pharma_large", "biotech_basket2", "managed_care", "midstream"})
# Groups on a through-cycle framework that v2 values with the standard fade.
# Recommended after the 2026-12-18 pilot (EME/FIX), pending owner sign-off: industrial compounders
# have structurally higher margins; mid-cycle averaging undervalued them.
STANDARD_FADE_GROUPS = frozenset({"industrials"})
# Digital lenders (loans are inventory) and neoclouds (negative FCF, leverage).
EXCLUDED_TICKERS = frozenset({"SOFI", "NU", "AFRM", "CRWV", "NBIS", "IREN"})
# LTL trucking sits in waste_rails_distribution (baseline DCF) with railroads
# and waste. Freight volumes are cyclical, so v2 values LTL through-cycle.
# Railroads (UNP, CP) and waste stay on the standard fade. Screen outcomes
# are unchanged: this routing is v2-only.
LTL_THROUGH_CYCLE_CLUSTERS = frozenset({"freight"})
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


def eligible(ticker: str | None, framework: str, group: str) -> tuple[bool, str]:
    if framework not in V2_FRAMEWORKS:
        return False, f"framework {framework} is not a Phase 1 DCF"
    if group in EXCLUDED_GROUPS:
        return False, f"group {group} stays on v1 in Phase 1"
    symbol = (ticker or "").upper()
    if symbol in EXCLUDED_TICKERS:
        return False, f"{symbol} stays on v1 in Phase 1"
    if symbol and symbol in _captive_tickers():
        return False, f"{symbol} is captive finance; stays on v1 in Phase 1"
    return True, ""


def enabled_for(ticker: str | None, env: dict[str, str] | None = None) -> bool:
    tickers = flag_tickers(env)
    if tickers is None:
        return False
    return not tickers or (ticker or "").upper() in tickers


def universe_cluster(ticker: str | None) -> str:
    """Cluster label from ``config/universe.csv``, or empty when unknown."""
    symbol = (ticker or "").upper()
    if not symbol:
        return ""
    try:
        from tradingagents.research.universe import load_universe

        for row in load_universe():
            if row.ticker == symbol:
                return row.cluster
    except Exception:
        return ""
    return ""


def is_ltl_trucking(ticker: str | None, cluster: str | None = None) -> bool:
    """LTL freight is cyclical; railroads in the same KPI group are not."""
    label = (cluster or "").strip().lower()
    if not label:
        label = universe_cluster(ticker).strip().lower()
    return label in LTL_THROUGH_CYCLE_CLUSTERS


def uses_through_cycle(
    framework: str, group: str, ticker: str | None = None, cluster: str | None = None
) -> bool:
    if is_ltl_trucking(ticker, cluster):
        return True
    return framework in THROUGH_CYCLE and group not in STANDARD_FADE_GROUPS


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


def _year_map(points: list[tuple[str, float]]) -> dict[str, float]:
    return {end[:4]: float(value) for end, value in points}


def history_from_companyfacts(payload: dict, splits: Any = None) -> dict[str, dict[str, float]]:
    """Annual revenue, OCF, capex, SBC, interest and split-adjusted diluted
    shares by fiscal year. Share counts filed before a later split are scaled
    to today's basis (the same rule the screen uses since PR #11)."""
    from tradingagents.dataflows import sec_companyfacts as sec

    gaap = sec._gaap(payload)
    money = sec._money_unit(gaap)
    series = {
        "revenue": _year_map(sec._merged_annual_points(gaap, sec._REVENUE, unit=money, flow=True)),
        "ocf": _year_map(sec._merged_annual_points(gaap, sec._OCF, unit=money, flow=True)),
        "capex": _year_map(sec._merged_annual_points(gaap, sec._CAPEX, unit=money, flow=True)),
        "sbc": _year_map(sec._merged_annual_points(gaap, sec._SBC, unit=money, flow=True)),
        "interest": _year_map(sec._merged_annual_points(gaap, sec._INTEREST_FALLBACK, unit=money, flow=True)),
    }
    from tradingagents.dataflows.share_basis import adjust_share_count

    share_points = sec._merged_annual_points(gaap, sec._DILUTED_SHARES, unit="shares", flow=True)
    filed = sec._filed_by_end(gaap, sec._DILUTED_SHARES, unit="shares", flow=True)
    series["shares"] = {
        end[:4]: adjust_share_count(float(value), filed.get(end), end, splits or [])
        for end, value in share_points
    }
    if not series["interest"]:
        series["interest"] = _year_map(sec._merged_annual_points(gaap, sec._INTEREST_EXPENSE, unit=money, flow=True))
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


def baseline_growth(inp: Inputs, through_cycle: bool, policy: Policy) -> tuple[float, str]:
    """Revenue growth over 3 and 5 years, with a temporary-slump guard.

    Revenue only, not FCFF: FCFF growth in a margin-expansion phase (EME, FIX,
    COKE in 2021-25) would be extrapolated for 7+ years. Here FCFF grows with
    revenue at today's margin. Each window uses the lower of total and
    per-share revenue (1a.3). When the 3- and 5-year windows differ by more
    than 5pp, the lower is used. If the 3-year CAGR is negative while the
    5-year and 10-year CAGRs are positive, the 10-year CAGR is used instead
    so a temporary slump does not lock g1 at zero.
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
    g3s = "n/a" if g3 is None else f"{g3:.2%}"
    g5s = "n/a" if g5 is None else f"{g5:.2%}"
    g10s = "n/a" if g10 is None else f"{g10:.2%} ({long_years}y)"
    return (
        _clamp(g, 0.0, cap),
        f"min(revenue, revenue/share) CAGR 3y {g3s}, 5y {g5s}, long {g10s}; {how}",
    )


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


def dcf_value(fcff0: float, path: list[float], wacc: float, gt: float) -> dict[str, float]:
    pv = 0.0
    cf = fcff0
    for t, g in enumerate(path, start=1):
        cf *= 1 + g
        pv += cf / (1 + wacc) ** t
    tv = cf * (1 + gt) / (wacc - gt)
    pv_tv = tv / (1 + wacc) ** len(path)
    ev = pv + pv_tv
    return {"ev": ev, "pv_explicit": pv, "pv_terminal": pv_tv, "tv_share": pv_tv / ev if ev else math.nan}


def rate(mos: float, bear_value: float, price: float, policy: Policy) -> str:
    if mos >= policy.buy_mos and bear_value >= price:
        return "Buy"
    if mos >= policy.accumulate_mos:
        return "Accumulate"
    if mos >= policy.hold_floor:
        return "Hold"
    if mos < policy.avoid_mos:
        return "Avoid"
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
    fcff0, fcff_basis = starting_fcff(inp, through_cycle, policy)
    out: dict[str, Any] = {
        "ticker": inp.ticker,
        "framework": framework,
        "fade_path": "through-cycle" if through_cycle else "standard",
        "fcff0_basis": fcff_basis,
    }
    if fcff0 is None or fcff0 <= 0 or inp.shares <= 0:
        out.update({"status": "not_valued", "reason": "FCFF0 missing or not positive, or no shares"})
        return out
    g1, g_basis = baseline_growth(inp, through_cycle, policy)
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
        res = dcf_value(fcff0, growth_path(g, BUCKETS[b], gt), w, gt)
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
    base = scenarios["base"]["per_share"]
    mos = (base - inp.price) / base if base > 0 else -math.inf
    flags = []
    if scenarios["base"]["tv_share"] > 0.80:
        flags.append("tv_share_above_80pct")
    out.update(
        {
            "status": "valued",
            "price": inp.price,
            "fcff0": fcff0,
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
            "fair_value_base": base,
            "margin_of_safety": mos,
            "rating": rate(mos, scenarios["bear"]["per_share"], inp.price, policy),
            "flags": flags + list(inp.notes),
        }
    )
    return out


def format_text(result: dict[str, Any]) -> str:
    if result.get("status") != "valued":
        return f"Valuation v2 (Phase 1b-1): not valued — {result.get('reason')}."
    s = result["scenarios"]
    r = result["rates"]
    beta = r.get("beta")
    beta_s = "n/a" if beta is None else f"{float(beta):.2f}"
    raw = r.get("beta_raw")
    raw_s = "" if raw is None else f", raw {float(raw):.2f}"
    lines = [
        "Valuation v2 (Phase 1b-1, code-computed; use these numbers verbatim, do not set your own fair value or rating):",
        f"- FCFF0 {result['fcff0']:.4g} ({result['fcff0_basis']}); g1 {result['g1']:.2%} ({result['g1_basis']}); "
        f"fade bucket {result['bucket']} ({result.get('bucket_basis', '')}; {result['fade_path']} path); "
        f"terminal growth {result['terminal_growth']:.2%}.",
        f"- WACC {float(r['wacc']):.2%} (β {beta_s}{raw_s}; rf {float(r['rf']):.2%}, "
        f"cost of equity {float(r['coe']):.2%}, debt weight {float(r['weight_debt']):.0%}); "
        f"net cash {result['net_cash']:.4g}.",
        f"- Fair value per share: bear {s['bear']['per_share']:.2f} / base {s['base']['per_share']:.2f} / "
        f"bull {s['bull']['per_share']:.2f}; price {result['price']:.2f}; margin of safety {result['margin_of_safety']:.1%}.",
        f"- Terminal value share of EV (base) {s['base']['tv_share']:.0%}. Rating (by rule): {result['rating']}.",
    ]
    if result.get("flags"):
        lines.append(f"- Flags: {', '.join(result['flags'])}.")
    return "\n".join(lines)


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
    shares = num("shares_outstanding") or num("diluted_shares")
    if not price or not shares:
        return None
    hist = history_from_companyfacts(payload, splits)
    debt = num("total_debt") or 0.0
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
    return Inputs(
        ticker=ticker,
        price=price,
        shares=shares,
        cash=num("cash") or 0.0,
        debt=debt,
        revenue=hist.get("revenue", {}),
        fcff=fcff_by_year(hist, tax_used),
        shares_hist=hist.get("shares", {}),
        interest=num("interest_expense") or (hist["interest"][interest_years[-1]] if interest_years else None),
        tax_rate=tax,
        roic=num("roic"),
        market_cap=num("market_cap"),
        rf=rf,
        notes=notes,
        roic_hist=roic_by_year(payload),
        cluster=cluster,
    )


def run_for_record(record: dict[str, Any], framework: str, group: str) -> dict[str, Any] | None:
    """v1 hook. Returns None (v1 unchanged) unless the flag covers this ticker."""
    ticker = record.get("ticker")
    if not enabled_for(ticker):
        return None
    ok, why = eligible(ticker, framework, group)
    if not ok:
        return {"status": "not_eligible", "reason": why}
    try:
        from tradingagents.dataflows.sec_companyfacts import fetch_companyfacts

        payload = fetch_companyfacts(str(ticker))
        rf, _src = resolve_rf()
        try:
            from tradingagents.dataflows.share_basis import fetch_split_history

            splits = fetch_split_history(str(ticker))
        except Exception:
            splits = []
        inp = inputs_from_record(record, payload, rf, splits)
        if inp is None:
            return {"status": "not_valued", "reason": "price or shares missing"}
        measured = resolve_beta(str(ticker))
        inp.beta = float(measured["beta"])
        inp.beta_raw = measured.get("beta_raw")
        inp.beta_basis = str(measured.get("beta_basis") or "")
        cluster = str(record.get("cluster") or inp.cluster or "")
        return value(inp, framework, group=group, cluster=cluster)
    except Exception as exc:  # never break v1 over the pilot
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}


# The pilot runs through the normal screen and Tier 2 with the flag set, e.g.
#   TRADINGAGENTS_VALUATION_V2=EME,INTU,MTD,COKE,WSM,WMB,SPGI,FIX
# Each memo's valuation stage then carries the v2 block, and the record's
# valuation outputs carry ``valuation_v2`` for the pilot table.
