"""Valuation v2, Phase 1a (behind a flag; see docs/VALUATION_V2_SPEC.md).

Phase 1a is the smallest change that fixes v1's main error (every DCF name
valued as ``FCF0 / (WACC - 3%)``):

1. Two-stage FCFF DCF: the company's own growth for the high-growth years,
   a linear fade to terminal growth by year 10, Gordon terminal value.
2. An EV-to-equity bridge: EV + cash - total debt, over current shares.
3. Ratings set by code from the margin of safety, not by the agents.

Deferred to Phase 1b: beta, ROIC-persistence buckets, the value-driver
terminal value, reverse DCF, the historical P/FCF band, the bounded AI
schema, working-capital smoothing, and serial-acquirer adjustments.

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


@dataclass(frozen=True)
class Policy:
    erp: float = 0.05
    beta: float = 1.0  # Phase 1a: market beta for everyone; Phase 1b measures it.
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
    total = _cagr(inp.revenue, years)
    per_share = _cagr(_per_share(inp.revenue, inp.shares_hist), years) if inp.shares_hist else None
    vals = [v for v in (total, per_share) if v is not None]
    return min(vals) if vals else None


def baseline_growth(inp: Inputs, through_cycle: bool, policy: Policy) -> tuple[float, str]:
    """Revenue-per-share growth over 3 and 5 years.

    Revenue only, not FCFF: FCFF growth in a margin-expansion phase (EME, FIX,
    COKE in 2021-25) would be extrapolated for 7+ years. Here FCFF grows with
    revenue at today's margin. Per share strips stock-funded deals. When the
    two windows differ by more than 5pp, the lower is used.
    """
    g3 = _window_growth(inp, 3)
    g5 = _window_growth(inp, 5)
    vals = [v for v in (g3, g5) if v is not None]
    if not vals:
        g, how = 0.0, "no usable history"
    elif len(vals) == 2 and abs(g3 - g5) > 0.05:
        g, how = min(vals), "lower of 3y/5y (windows differ >5pp)"
    else:
        g, how = statistics.fmean(vals), "average of 3y/5y"
    cap = policy.g1_cap_cycle if through_cycle else policy.g1_cap
    g3s = "n/a" if g3 is None else f"{g3:.2%}"
    g5s = "n/a" if g5 is None else f"{g5:.2%}"
    return _clamp(g, 0.0, cap), f"min(revenue, revenue/share) CAGR 3y {g3s}, 5y {g5s}; {how}"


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


def discount_rate(inp: Inputs, policy: Policy) -> dict[str, float]:
    rf = inp.rf if inp.rf is not None else policy.rf_default
    mcap = inp.market_cap or inp.price * inp.shares
    size = policy.size_premium if mcap and mcap < policy.size_cutoff else 0.0
    coe = rf + policy.beta * policy.erp + size
    tax = inp.tax_rate if inp.tax_rate is not None else policy.tax_default
    tax = _clamp(tax, policy.tax_floor, policy.tax_cap)
    if inp.debt <= inp.cash or inp.debt <= 0:
        # Net cash: discount at the cost of equity (intentional, conservative).
        return {"rf": rf, "coe": coe, "kd_after_tax": 0.0, "weight_debt": 0.0, "wacc": coe, "tax": tax}
    kd = (abs(inp.interest) / inp.debt) if inp.interest else rf
    kd = _clamp(kd, rf, rf + 0.06)
    wd = inp.debt / (inp.debt + mcap)
    wacc = (1 - wd) * coe + wd * kd * (1 - tax)
    return {"rf": rf, "coe": coe, "kd_after_tax": kd * (1 - tax), "weight_debt": wd, "wacc": wacc, "tax": tax}


def default_bucket(roic: float | None, wacc: float) -> str:
    """Phase 1a proxy from current ROIC, capped at Medium.

    Durable (7 high-growth years) needs evidence of ROIC persistence, which
    Phase 1b measures. Until then the base case tops out at Medium; the bull
    case still steps up to Durable.
    """
    if roic is not None and roic > wacc:
        return "Medium"
    return "Short"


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
    inp: Inputs, framework: str, policy: Policy = DEFAULT_POLICY, group: str = ""
) -> dict[str, Any]:
    through_cycle = framework in THROUGH_CYCLE and group not in STANDARD_FADE_GROUPS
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
    wacc = rates["wacc"]
    gt = min(policy.terminal_growth_cap, rates["rf"])
    bucket = default_bucket(inp.roic, wacc)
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
            "rates": rates,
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
        return f"Valuation v2 (Phase 1a): not valued — {result.get('reason')}."
    s = result["scenarios"]
    r = result["rates"]
    lines = [
        "Valuation v2 (Phase 1a, code-computed; use these numbers verbatim, do not set your own fair value or rating):",
        f"- FCFF0 {result['fcff0']:.4g} ({result['fcff0_basis']}); g1 {result['g1']:.2%} ({result['g1_basis']}); "
        f"fade bucket {result['bucket']} ({result['fade_path']} path); terminal growth {result['terminal_growth']:.2%}.",
        f"- WACC {r['wacc']:.2%} (rf {r['rf']:.2%}, cost of equity {r['coe']:.2%}, debt weight {r['weight_debt']:.0%}); "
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
    return Inputs(
        ticker=str(record.get("ticker") or ""),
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
        return value(inp, framework, group=group)
    except Exception as exc:  # never break v1 over the pilot
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}


# The pilot runs through the normal screen and Tier 2 with the flag set, e.g.
#   TRADINGAGENTS_VALUATION_V2=EME,INTU,MTD,COKE,WSM,WMB,SPGI,FIX
# Each memo's valuation stage then carries the v2 block, and the record's
# valuation outputs carry ``valuation_v2`` for the pilot table.
