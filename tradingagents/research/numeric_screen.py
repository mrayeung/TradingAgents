"""Deterministic numeric screen. No LLM.

Survivors are the only names that should proceed to the analyst pod. Rejected
names carry a reason and a revisit date.

Industrial quality gates (FCF yield is not one of them):

* SBC-adjusted free cash flow > 0. Free cash flow here is explicit net of
  stock-based compensation: ``free cash flow − SBC``.
* FCF conversion (SBC-adjusted FCF / net income) at or above
  ``min_fcf_conversion``.
* ROIC strictly above 10% (``min_roic``).
* Net debt / EBITDA at or under the configured cap.

FCF yield is stored on the row for ranking and is never a hard cut.
Basket 2 / FDA names skip the FCF gates (positive SBC-adjusted FCF and
conversion) and still face ROIC and leverage. Sector overrides replace or
relax those gates for financials, utilities, REITs, midstream, and
commodities.

Outcomes are ``pass``, ``fail``, ``data_gap``, and ``review``. A proxy rate
that misses its threshold by at most 2 percentage points is ``review``.
Missing CET1 on a bank is memo-required and is not a data gap. A reported
CET1 below the configured floor still fails.
"""

from __future__ import annotations

import calendar
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from tradingagents.dataflows.eodhd import parse_fundamentals
from tradingagents.dataflows.sec_companyfacts import (
    NO_FUNDAMENTALS_REASON,
    PROXY_SOURCE,
    apply_debt_policy,
)
from tradingagents.research.sector_debt import (
    apply_debt_free_allowlist,
    apply_manual_debt_override,
    classify_debt_policy,
    enforce_sector_debt,
    load_sector_debt_rules,
)
from tradingagents.research.sector_kpis import attach_sector_kpis
from tradingagents.research.universe import include_operating_leases_for, resolve_universe_inputs

MetricProvider = Callable[[str], dict | None]

_SECTOR_ALIASES = {
    "financial": "financials",
    "financials": "financials",
    "bank": "financials",
    "banks": "financials",
    "insurance": "financials",
    "utility": "utilities",
    "utilities": "utilities",
    "reit": "reits",
    "reits": "reits",
    "real estate": "reits",
    "midstream": "midstream",
    "mlp": "midstream",
    "commodity": "commodities",
    "commodities": "commodities",
}

_MIN_GATES = {
    "min_roe": "roe",
    "min_rotce": "rotce",
    "min_rate_base_growth": "rate_base_growth",
    "min_eps_growth": "eps_growth",
    "min_affo_yield": "affo_yield",
    "min_affo_growth": "affo_growth",
    "min_ffo_proxy_yield": "ffo_proxy_yield",
    "min_ffo_per_share_growth_3y": "ffo_per_share_growth_3y",
    "min_ffo_to_debt": "ffo_to_debt",
    "min_ocf_to_dividends": "ocf_to_dividends",
    "min_cet1": "cet1",
}
_MAX_GATES = {
    "max_price_to_tangible_book": "price_to_tangible_book",
}
# Rate proxies. A miss of at most 2 percentage points is a review, not a fail.
# Coverage ratios and leverage multiples stay hard gates.
_PROXY_RATE_METRICS = frozenset({
    "rate_base_growth",
    "eps_growth",
    "ffo_proxy_yield",
    "ffo_per_share_growth_3y",
    "ffo_to_debt",
    "affo_yield",
    "affo_growth",
})
_PROXY_REVIEW_BAND = 0.02


def _default_sector_overrides() -> dict[str, dict]:
    return {
        "financials": {
            # ROTCE is the hard gate. Missing CET1 is memo-required until a
            # 10-K / FR Y-9C source is wired. A reported CET1 below the floor
            # still fails. Rich P/TBV stays a pass but is left out of the
            # new-buy rank.
            "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda"],
            "min_rotce": 0.13,
            "min_cet1": 0.10,
            "cost_of_equity": 0.11,
            "growth": 0.04,
            "loan_deposit_spread": 0.05,
        },
        "utilities": {
            # FFO / total debt replaces the old 5.5x net-debt cap.
            "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda"],
            "min_rate_base_growth": 0.03,
            "min_eps_growth": 0.03,
            "min_ffo_to_debt": 0.12,
        },
        "reits": {
            "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic"],
            "min_ffo_proxy_yield": 0.04,
            "min_ffo_per_share_growth_3y": 0.0,
            "max_net_debt_to_ebitda": 6.5,
        },
        "midstream": {
            "skip": ["fcf_conversion"],
            "min_ocf_to_dividends": 1.5,
            "max_net_debt_to_ebitda": 4.5,
        },
        "commodities": {
            "royalty_only": True,
        },
    }


@dataclass
class ScreenRow:
    ticker: str
    passed: bool
    reasons: list[str]
    revisit_date: str | None
    fcf_yield: float | None
    roic: float | None
    net_debt_to_ebitda: float | None
    catalyst: bool
    basket: str | None
    sector: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    outcome: str = "fail"

    def source_metrics(self) -> dict[str, Any]:
        """Numbers the fact checker is allowed to trust for this name."""
        source: dict[str, Any] = {}
        for key in ("fcf_yield", "roic", "net_debt_to_ebitda"):
            value = getattr(self, key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                source[key] = float(value)
        for key, value in self.extra.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                source[key] = float(value)
        if self.extra.get("cet1_memo_required"):
            source["cet1_memo_required"] = True
        fields = self.extra.get("memo_required_fields")
        if fields:
            source["memo_required_fields"] = [str(item) for item in fields]
        return source


@dataclass
class ScreenResult:
    passed: list[ScreenRow]
    rejected: list[ScreenRow]
    as_of: str
    data_gap: list[ScreenRow] = field(default_factory=list)
    review: list[ScreenRow] = field(default_factory=list)
    excluded: list[ScreenRow] = field(default_factory=list)
    not_investable: list[ScreenRow] = field(default_factory=list)
    manual_coverage: list[ScreenRow] = field(default_factory=list)

    @property
    def survivors(self) -> list[str]:
        return [row.ticker for row in self.passed]

    @property
    def review_queue(self) -> list[ScreenRow]:
        """Names with missing inputs. They are not rejections.

        Near-miss proxy rows live on ``review``, not here.
        """
        return self.data_gap

    def all_rows(self) -> list[ScreenRow]:
        return [
            *self.passed,
            *self.rejected,
            *self.data_gap,
            *self.review,
            *self.excluded,
            *self.not_investable,
            *self.manual_coverage,
        ]


def _screen_config(config: dict | None) -> dict:
    base = {
        # FCF yield is ranking-only. It is intentionally not a cut.
        "min_fcf_conversion": 0.70,
        "min_roic": 0.10,
        "max_net_debt_to_ebitda": 3.0,
        "revisit_days": 90,
        "catalyst_baskets": ["basket_2", "fda"],
        # Catalyst names skip the FCF quality gates, not ROIC or leverage.
        "catalyst_skip_metrics": ["sbc_adjusted_fcf", "fcf_conversion"],
        "sector_overrides": _default_sector_overrides(),
    }
    incoming = (config or {}).get("numeric_screen") or {}
    merged = dict(base)
    merged.update(incoming)
    if "sector_overrides" in incoming and isinstance(incoming["sector_overrides"], dict):
        sectors = {key: dict(value) for key, value in base["sector_overrides"].items()}
        for key, value in incoming["sector_overrides"].items():
            if isinstance(value, dict) and isinstance(sectors.get(key), dict):
                sectors[key] = {**sectors[key], **value}
            else:
                sectors[key] = value
        merged["sector_overrides"] = sectors
    return merged


def _as_of(value: str | date | None) -> date:
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    return datetime.strptime(value, "%Y-%m-%d").date()


def _is_catalyst(basket: str | None, baskets: Iterable[str]) -> bool:
    if not basket:
        return False
    allowed = {str(name).strip().lower() for name in baskets}
    return basket.strip().lower() in allowed


def _metric(metrics: dict[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def coerce_metrics(payload: dict | None) -> dict[str, Any]:
    """Accept a flat record, SEC companyfacts, or a stored EODHD document.

    Live research loads companyfacts plus an EOD prior close. A document
    that already has the screen fields is kept as-is.
    """
    payload = payload or {}
    flat_keys = (
        "fcf_yield",
        "roic",
        "net_debt_to_ebitda",
        "sbc_adjusted_fcf",
        "fcf_conversion",
        "unavailable",
    )
    if any(key in payload for key in flat_keys):
        return dict(payload)
    facts = payload.get("facts")
    if isinstance(facts, dict) and facts:
        from tradingagents.dataflows.sec_companyfacts import parse_companyfacts

        return parse_companyfacts(payload, prior_close=payload.get("prior_close"))
    if "Financials" in payload or "financials" in payload or "Highlights" in payload:
        return parse_fundamentals(payload)
    return dict(payload)


def _missing(metric: str, catalyst: bool, skip: set[str]) -> str | None:
    if catalyst and metric in skip:
        return None
    return f"missing {metric}"


def _normalize_sector(sector: str | None) -> str | None:
    if not sector:
        return None
    key = str(sector).strip().lower()
    return _SECTOR_ALIASES.get(key, key)


ROYALTY_MIN_FCF_MARGIN = 0.40
ROYALTY_MAX_NET_DEBT_TO_EBITDA = 2.0
ROYALTY_MIN_ROIC = 0.06
# Parser fields used only by royalty clusters. Other names drop them so a
# non-royalty row stays the industrial record.
_ROYALTY_PARSE_KEYS = (
    "royalty_fcf_margin_3y",
    "royalty_fcf_margin_years",
    "royalty_fcf_sum_3y",
    "royalty_revenue_sum_3y",
    "royalty_capex_3y_avg",
    "royalty_capex_sum_3y",
    "royalty_capex_schedule",
    "royalty_fcf_margin_basis",
)


def _royalty_fcf_margin(metrics: dict[str, Any]) -> float | None:
    """Three-year sum of royalty FCF over the sum of revenue.

    The ratio is ``royalty_fcf_margin_3y`` when companyfacts supplied the
    aligned years. A flat fixture with only the latest FCF and revenue uses
    that year's SBC-adjusted FCF / revenue. Conversion is not the royalty gate.
    """
    margin = _metric(metrics, "royalty_fcf_margin_3y")
    if margin is not None:
        return margin
    fcf = _metric(metrics, "sbc_adjusted_fcf")
    revenue = _metric(metrics, "revenue")
    if fcf is not None and revenue:
        return fcf / revenue
    return _metric(metrics, "sbc_adjusted_fcf_margin")


def _royalty_reasons(metrics: dict[str, Any]) -> list[str]:
    """Royalty and streaming names: 3-year FCF margin. ROIC is gated separately.

    No FCF-conversion penalty. Without revenue the margin cannot be formed,
    so the positive-FCF check stays in place and this list is empty.
    """
    margin = _royalty_fcf_margin(metrics)
    if margin is None and _metric(metrics, "revenue") is None:
        return []
    if margin is None:
        return ["missing sbc_adjusted_fcf_margin"]
    if margin < ROYALTY_MIN_FCF_MARGIN:
        return [
            f"sbc_adjusted_fcf_margin {margin:.4f} is below min {ROYALTY_MIN_FCF_MARGIN:.4f}"
        ]
    return []


def _drop_royalty_parse_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep royalty acquisition math off names that are not royalty clusters."""
    if not any(key in raw for key in _ROYALTY_PARSE_KEYS):
        return raw
    updated = dict(raw)
    for key in _ROYALTY_PARSE_KEYS:
        updated.pop(key, None)
    ends = dict(updated.get("period_ends") or {})
    ends.pop("royalty_fcf_margin_3y", None)
    updated["period_ends"] = ends
    return updated


def _fill_unreported_royalty_capex(raw: dict[str, Any]) -> dict[str, Any]:
    """A royalty filer with no PP&E tag has no sustaining plant spend to subtract.

    Mineral, royalty, real-estate, and intangible acquisitions are excluded
    from royalty capex. This latest-year fill only covers missing PP&E.
    """
    if not _is_royalty(raw) or _metric(raw, "sbc_adjusted_fcf") is not None:
        return raw
    if raw.get("capex") is not None or raw.get("latest_capex") is not None:
        return raw
    ocf = raw.get("latest_operating_cash_flow")
    if not isinstance(ocf, (int, float)) or isinstance(ocf, bool):
        return raw
    sbc = raw.get("latest_sbc")
    if sbc is None:
        sbc = raw.get("stock_based_compensation") or 0.0
    if not isinstance(sbc, (int, float)) or isinstance(sbc, bool):
        sbc = 0.0
    updated = dict(raw)
    updated["capex"] = 0.0
    updated["royalty_capex_not_reported"] = True
    updated["sbc_adjusted_fcf"] = float(ocf) - abs(float(sbc))
    ends = dict(updated.get("period_ends") or {})
    stamp = ends.get("latest_operating_cash_flow") or ends.get("operating_cash_flow")
    if stamp:
        ends["capex"] = stamp
        ends["sbc_adjusted_fcf"] = stamp
        ends["sbc_adjusted_fcf_margin"] = stamp
    revenue = _metric(updated, "revenue")
    if revenue:
        updated["sbc_adjusted_fcf_margin"] = updated["sbc_adjusted_fcf"] / revenue
    updated["period_ends"] = ends
    return updated


def _is_royalty(metrics: dict[str, Any]) -> bool:
    flag = metrics.get("royalty")
    if flag is True:
        return True
    if isinstance(flag, str) and flag.strip().lower() in {"true", "yes", "1", "royalty"}:
        return True
    model = str(metrics.get("business_model") or "").strip().lower()
    return model == "royalty"


def _evaluate(
    metrics: dict[str, Any],
    *,
    catalyst: bool,
    cuts: dict,
    sector: str | None,
) -> list[str]:
    catalyst_skip = {str(name) for name in cuts.get("catalyst_skip_metrics") or []}
    override = {}
    if sector:
        override = (cuts.get("sector_overrides") or {}).get(sector) or {}
    always_skip = {str(name) for name in override.get("skip") or []}

    def skipped(metric: str) -> bool:
        return metric in always_skip or (catalyst and metric in catalyst_skip)

    royalty = _is_royalty(metrics)
    if sector == "commodities" and override.get("royalty_only", True) and not royalty:
        return ["price-taker rule: only royalty names pass in commodities"]

    reasons: list[str] = []

    royalty_margin_known = royalty and (
        _metric(metrics, "revenue") is not None or _royalty_fcf_margin(metrics) is not None
    )
    if royalty:
        reasons.extend(_royalty_reasons(metrics))
    if not royalty_margin_known and not skipped("sbc_adjusted_fcf"):
        fcf = _metric(metrics, "sbc_adjusted_fcf")
        if fcf is None:
            reason = _missing("sbc_adjusted_fcf", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif fcf <= 0:
            reasons.append(
                f"sbc_adjusted_fcf {fcf:.4f} is not greater than 0 "
                "after subtracting stock-based compensation"
            )

    if royalty:
        pass
    elif not skipped("fcf_conversion") and metrics.get("fcf_quality_basis") == "sbc_adjusted_fcf_margin":
        margin = _metric(metrics, "sbc_adjusted_fcf_margin")
        quality = (load_sector_debt_rules().get("fcf_quality") or {})
        floor = float(quality.get("min_sbc_adjusted_fcf_margin", cuts.get("min_sbc_adjusted_fcf_margin", 0.0)))
        if margin is None:
            reason = _missing("sbc_adjusted_fcf_margin", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif margin < floor:
            reasons.append(
                f"sbc_adjusted_fcf_margin {margin:.4f} is below min {floor:.4f}"
            )
    elif not skipped("fcf_conversion"):
        conversion = _metric(metrics, "fcf_conversion")
        floor = float(cuts["min_fcf_conversion"])
        if conversion is None:
            reason = _missing("fcf_conversion", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif conversion < floor:
            reasons.append(
                f"fcf_conversion {conversion:.4f} below min {floor:.4f}"
            )

    if royalty and not skipped("roic"):
        roic = _metric(metrics, "roic")
        floor = ROYALTY_MIN_ROIC
        if roic is None:
            reason = _missing("roic", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif roic < floor:
            reasons.append(f"roic {roic:.4f} is below min {floor:.4f}")
    elif not royalty and not skipped("roic"):
        roic = _metric(metrics, "roic")
        floor = float(cuts["min_roic"])
        if roic is None:
            reason = _missing("roic", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif roic <= floor:
            reasons.append(f"roic {roic:.4f} is not above {floor:.4f}")

    if not skipped("net_debt_to_ebitda"):
        leverage = _metric(metrics, "net_debt_to_ebitda")
        cap = (
            ROYALTY_MAX_NET_DEBT_TO_EBITDA
            if royalty
            else float(override.get("max_net_debt_to_ebitda", cuts["max_net_debt_to_ebitda"]))
        )
        if leverage is None:
            reason = _missing("net_debt_to_ebitda", catalyst, catalyst_skip | always_skip)
            if reason:
                reasons.append(reason)
        elif leverage > cap:
            reasons.append(f"net_debt_to_ebitda {leverage:.4f} above max {cap:.4f}")

    for cfg_key, metric in _MIN_GATES.items():
        if cfg_key not in override:
            continue
        value = _metric(metrics, metric)
        floor = float(override[cfg_key])
        if metric == "cet1" and value is None:
            # Missing XBRL CET1 is memo-required. It does not block the name.
            continue
        if value is None:
            reasons.append(f"missing {metric}")
        elif value < floor:
            reasons.append(_rate_reason(metrics, metric, value, floor, below=True))

    for cfg_key, metric in _MAX_GATES.items():
        if cfg_key not in override:
            continue
        value = _metric(metrics, metric)
        cap = float(override[cfg_key])
        if value is None:
            reasons.append(f"missing {metric}")
        elif value > cap:
            reasons.append(f"{metric} {value:.4f} above max {cap:.4f}")

    # Corporate debt-tag checks do not apply to banks. Their gates are ROTCE
    # and a reported CET1. Deposit interest is not a borrowings tag.
    if sector != "financials":
        if metrics.get("debt_tag_partial") is True:
            reasons.append("debt_tag_partial")
        if metrics.get("debt_unresolved") is True:
            reasons.append("debt_unresolved")

    # fcf_yield is intentionally unread here. Ranking consumes it later.
    return reasons


def _is_proxy_rate(metrics: dict[str, Any], metric: str) -> bool:
    sources = metrics.get("sources")
    return (
        isinstance(sources, dict)
        and sources.get(metric) == PROXY_SOURCE
        and metric in _PROXY_RATE_METRICS
    )


def _rate_reason(
    metrics: dict[str, Any],
    metric: str,
    value: float,
    bound: float,
    *,
    below: bool,
) -> str:
    if below:
        text = f"{metric} {value:.4f} below min {bound:.4f}"
        gap = bound - value
    else:
        text = f"{metric} {value:.4f} above max {bound:.4f}"
        gap = value - bound
    if _is_proxy_rate(metrics, metric) and gap <= _PROXY_REVIEW_BAND + 1e-9:
        return f"{text} proxy within 2pp"
    return text


_PRICE_ONLY_REASONS = {
    "missing ffo_proxy_yield",
    "missing price_to_tangible_book",
    "missing fcf_yield",
    "missing market_cap",
}


def _is_price_only_reason(reason: str) -> bool:
    return reason.strip().lower() in _PRICE_ONLY_REASONS


def _is_data_gap(reason: str) -> bool:
    """Missing or stale inputs are a data gap. A breached threshold is a rejection."""
    text = reason.strip().lower()
    return (
        text.startswith("missing ")
        or text.startswith("stale ")
        or text == NO_FUNDAMENTALS_REASON
        or text.startswith("data fetch failed")
        or text == "debt_tag_partial"
        or text == "debt_unresolved"
    )


def _is_proxy_review(reason: str) -> bool:
    return "proxy within 2pp" in reason


def _is_review_reason(reason: str) -> bool:
    return _is_proxy_review(reason) or reason.startswith("review ")


def _subtract_months(day: date, months: int) -> date:
    year, month = day.year, day.month - months
    while month <= 0:
        month += 12
        year -= 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def _required_metrics(sector: str | None, cuts: dict, *, catalyst: bool) -> list[str]:
    override = {}
    if sector:
        override = (cuts.get("sector_overrides") or {}).get(sector) or {}
    skip = {str(name) for name in override.get("skip") or []}
    if catalyst:
        skip |= {str(name) for name in cuts.get("catalyst_skip_metrics") or []}
    keys = [
        metric
        for metric in ("sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda")
        if metric not in skip
    ]
    for cfg_key, metric in _MIN_GATES.items():
        # CET1 is memo-required when absent, so a missing or stale tag is not a gap.
        if cfg_key in override and metric != "cet1":
            keys.append(metric)
    return keys


def _is_technology_for_sbc(meta) -> bool:
    """Technology names keep a reported SBC tag. Telecom filed under that tab does not."""
    if meta is None:
        return False
    tab = (getattr(meta, "tab", "") or "").strip().lower()
    cluster = (getattr(meta, "cluster", "") or "").strip().lower()
    if tab != "technology":
        return False
    return not any(word in cluster for word in ("telecom", "media", "cable", "wireless", "carrier"))


def apply_immaterial_sbc(raw: dict, *, is_tech: bool, as_of: date) -> dict:
    """Non-tech names with no current material SBC line use SBC = 0.

    A missing or stale tag counts as not separately reported when the last
    figure is under 1% of revenue, or when no SBC line was reported at all.
    Current operating cash flow and capex then replace the stale shared year.
    """
    if is_tech or not isinstance(raw, dict) or raw.get("unavailable"):
        return raw
    revenue = raw.get("revenue")
    ends = dict(raw.get("period_ends") or {})
    sbc = raw.get("latest_sbc")
    if sbc is None:
        sbc = raw.get("stock_based_compensation")
    stamp = ends.get("latest_sbc") or ends.get("stock_based_compensation")
    missing = sbc is None or not stamp
    stale = False
    if stamp:
        try:
            stale = date.fromisoformat(str(stamp)[:10]) < _subtract_months(as_of, 18)
        except ValueError:
            stale = True
    if not (missing or stale):
        return raw
    immaterial = sbc is None or (
        isinstance(revenue, (int, float))
        and not isinstance(revenue, bool)
        and revenue > 0
        and abs(float(sbc)) < 0.01 * float(revenue)
    )
    if not immaterial:
        return raw
    updated = dict(raw)
    updated["sbc_not_separately_reported"] = True
    updated["stock_based_compensation"] = 0.0
    ocf = updated.get("latest_operating_cash_flow")
    capex = updated.get("latest_capex")
    if isinstance(ocf, (int, float)) and isinstance(capex, (int, float)):
        updated["operating_cash_flow"] = float(ocf)
        updated["capex"] = abs(float(capex))
        updated["sbc_adjusted_fcf"] = float(ocf) - abs(float(capex))
        current = ends.get("latest_operating_cash_flow")
        if current:
            ends["operating_cash_flow"] = current
            ends["capex"] = ends.get("latest_capex") or current
            ends["sbc_adjusted_fcf"] = current
            ends["stock_based_compensation"] = current
        ni = updated.get("net_income")
        low_earnings = (
            isinstance(ni, (int, float))
            and (
                ni <= 0
                or (
                    isinstance(revenue, (int, float))
                    and not isinstance(revenue, bool)
                    and revenue > 0
                    and ni < 0.02 * float(revenue)
                )
            )
        )
        if isinstance(ni, (int, float)) and ni > 0 and not low_earnings:
            updated["fcf_conversion"] = updated["sbc_adjusted_fcf"] / float(ni)
            updated["fcf_conversion_years"] = 1
            updated["fcf_quality_basis"] = "fcf_conversion"
            updated["sbc_adjusted_fcf_margin"] = None
            if current:
                ends["fcf_conversion"] = current
        elif isinstance(revenue, (int, float)) and not isinstance(revenue, bool) and revenue > 0:
            updated["sbc_adjusted_fcf_margin"] = updated["sbc_adjusted_fcf"] / float(revenue)
            updated["fcf_quality_basis"] = "sbc_adjusted_fcf_margin"
            updated["fcf_conversion"] = None
            ends.pop("fcf_conversion", None)
            if current:
                ends["sbc_adjusted_fcf_margin"] = current
    updated["period_ends"] = ends
    return updated


def _stale_reasons(metrics: dict[str, Any], keys: list[str], as_of: date) -> list[str]:
    """Required inputs older than 18 months are a data gap, not a pass or a fail."""
    ends = metrics.get("period_ends") or {}
    if not isinstance(ends, dict):
        return []
    cutoff = _subtract_months(as_of, 18)
    reasons = []
    for key in keys:
        stamp = ends.get(key)
        if not stamp:
            continue
        try:
            period = date.fromisoformat(str(stamp)[:10])
        except ValueError:
            continue
        if period < cutoff:
            reasons.append(
                f"stale {key} period {str(stamp)[:10]} is older than 18 months "
                f"before {as_of.isoformat()}"
            )
    return reasons


def _current_revenue(metrics: dict[str, Any], as_of: date) -> float | None:
    """Revenue still inside the 18-month window. A stale print counts as absent."""
    value = _metric(metrics, "revenue")
    ends = metrics.get("period_ends") or {}
    stamp = ends.get("revenue") if isinstance(ends, dict) else None
    if stamp:
        try:
            if date.fromisoformat(str(stamp)[:10]) < _subtract_months(as_of, 18):
                return None
        except ValueError:
            return None
    return value


def _is_pre_revenue(metrics: dict[str, Any], catalyst: bool, as_of: date) -> bool:
    """Basket 2 / FDA names with no current positive revenue stay out of the screen."""
    if not catalyst or "revenue" not in metrics:
        return False
    revenue = _current_revenue(metrics, as_of)
    return revenue is None or revenue <= 0


MANUAL_COVERAGE_TICKERS = frozenset({
    "DE",
    "FWONK",
    "RCI",
    "LNVGY",
    "SKHY",
    "NBIS",
    "ECO",
    "NOK",
    "SAP",
    "ONON",
    "MFG",
    "BBD",
    "SBLK",
    "ARM",
})
_CORPORATE_DEBT_FLAGS = (
    "debt_line_discontinued",
    "debt_tag_partial",
    "debt_unresolved",
    "debt_assumed_zero",
    "low_implied_rate",
    "explicit_zero_debt",
)


def _without_corporate_debt(raw: dict, reasons: list[str]) -> tuple[dict, list[str]]:
    """Financials use ROTCE and CET1. Corporate debt flags do not apply."""
    cleaned = dict(raw)
    for key in _CORPORATE_DEBT_FLAGS:
        cleaned[key] = False
    cleaned.pop("last_debt_tag", None)
    cleaned.pop("last_debt_period", None)
    kept: list[str] = []
    for reason in reasons:
        text = reason.strip().lower()
        if text in {"debt_tag_partial", "debt_unresolved", "missing total_debt"}:
            continue
        if text.startswith("review debt_line"):
            continue
        if "net_debt_to_ebitda" in text or text.startswith("missing net_debt") or text.startswith("stale net_debt"):
            continue
        if "interest_coverage" in text or "ebitda_interest" in text:
            continue
        if "debt_to_capital" in text:
            continue
        kept.append(reason)
    return cleaned, kept


def _outcome(reasons: list[str]) -> str:
    if not reasons:
        return "pass"
    if any(_is_data_gap(reason) for reason in reasons):
        return "data_gap"
    if reasons and all(_is_review_reason(reason) for reason in reasons):
        return "review"
    return "fail"


def flag_missing_bank_cet1(record: dict[str, Any], *, sector: str | None) -> dict[str, Any]:
    """Mark a bank with no usable CET1 so the memo and fact check require it."""
    if sector != "financials":
        return record
    value = record.get("cet1")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return record
    updated = dict(record)
    updated["cet1_memo_required"] = True
    fields = [str(item) for item in (updated.get("memo_required_fields") or [])]
    if "cet1" not in fields:
        fields.append("cet1")
    updated["memo_required_fields"] = fields
    return updated


def _prepare_metrics(raw: dict[str, Any], as_of: date) -> dict[str, Any]:
    """Apply the debt window unless FX already converted the monetary fields."""
    prepared = dict(raw)
    if prepared.get("fx_status") == "converted":
        return prepared
    if isinstance(prepared.get("debt_components"), dict):
        return apply_debt_policy(prepared, as_of)
    return prepared


def run_numeric_screen(
    tickers: Iterable[str] | None,
    provider: MetricProvider,
    *,
    baskets: dict[str, str] | None = None,
    sectors: dict[str, str] | None = None,
    config: dict | None = None,
    as_of: str | date | None = None,
) -> ScreenResult:
    """Screen ``tickers``. Only rows with an empty reason list pass.

    ``provider`` returns a flat metrics dict or an EODHD fundamentals payload.
    ``baskets`` maps ticker → basket id (``basket_2``, ``fda``, …).
    ``sectors`` maps ticker → sector (``financials``, ``utilities``, ``reits``,
    ``midstream``, ``commodities``) and wins over the universe. With no manual
    tag, ``tab`` and ``cluster`` from ``config/universe.csv`` select the
    override. A ``sector`` field on the metrics dict is the last fallback.
    An empty ticker list reads ``config/universe.csv``.
    """
    tickers, baskets, _meta = resolve_universe_inputs(list(tickers) if tickers else None, baskets, config)
    cuts = _screen_config(config)
    day = _as_of(as_of)
    revisit = (day + timedelta(days=int(cuts["revisit_days"]))).isoformat()
    basket_map = {ticker.upper(): basket for ticker, basket in (baskets or {}).items()}
    sector_map = {ticker.upper(): sector for ticker, sector in (sectors or {}).items()}
    passed: list[ScreenRow] = []
    rejected: list[ScreenRow] = []
    data_gap: list[ScreenRow] = []
    review: list[ScreenRow] = []
    excluded: list[ScreenRow] = []
    not_investable: list[ScreenRow] = []
    manual_coverage: list[ScreenRow] = []

    for ticker in tickers:
        symbol = ticker.strip().upper()
        basket = basket_map.get(symbol)
        catalyst = _is_catalyst(basket, cuts["catalyst_baskets"])
        try:
            raw = coerce_metrics(provider(symbol))
        except Exception as exc:  # provider failure rejects the name; it does not raise
            raw = {}
            fetch_error = f"data fetch failed: {exc}"
        else:
            fetch_error = None

        meta = _meta.get(symbol)
        if meta is not None and include_operating_leases_for(meta.ticker, meta.tab, meta.cluster):
            raw = dict(raw)
            raw["include_operating_leases"] = True
        raw = _prepare_metrics(raw, day)
        if meta is not None and meta.is_royalty_name() and raw.get("royalty") is not False:
            raw = dict(raw)
            raw["royalty"] = True
        if raw.get("royalty"):
            raw = _fill_unreported_royalty_capex(raw)
        else:
            raw = _drop_royalty_parse_fields(raw)
        if meta is not None:
            group_basket, group_cluster, group_tab = meta.basket, meta.cluster, meta.tab
        else:
            group_basket, group_cluster, group_tab = basket, None, None
        raw = attach_sector_kpis(
            raw,
            ticker=symbol,
            basket=group_basket,
            cluster=group_cluster,
            tab=group_tab,
            as_of=day,
        )
        manual = sector_map.get(symbol)
        if manual:
            sector = _normalize_sector(manual)
        elif meta is not None and meta.screen_sector():
            sector = meta.screen_sector()
        else:
            sector = _normalize_sector(raw.get("sector") if isinstance(raw.get("sector"), str) else None)
        policy = None
        if meta is not None:
            forced = _normalize_sector(manual) if manual else None
            # A manual sector that disagrees with the universe is a caller
            # override. Debt policy follows the universe tab otherwise.
            if forced is None or forced == meta.screen_sector():
                policy = classify_debt_policy(symbol, meta.tab, meta.cluster, meta.basket)
        if raw.get("royalty") and isinstance(policy, dict):
            policy = dict(policy)
            current_cap = policy.get("max_nd_ebitda")
            policy["max_nd_ebitda"] = (
                ROYALTY_MAX_NET_DEBT_TO_EBITDA
                if current_cap is None
                else min(float(current_cap), ROYALTY_MAX_NET_DEBT_TO_EBITDA)
            )
        if policy is not None and policy.get("kind") in {"payments", "exchanges_data"}:
            # V, MA, PYPL and the exchanges/data names stay on corporate
            # ROIC, FCF, and ND/EBITDA gates. They are not banks.
            sector = None
        if sector == "financials":
            ends = dict(raw.get("period_ends") or {})
            raw["period_ends"] = ends
            if _stale_reasons(raw, ["cet1"], day):
                raw["cet1"] = None
                ends.pop("cet1", None)
            raw = flag_missing_bank_cet1(raw, sector=sector)
        raw = apply_immaterial_sbc(raw, is_tech=_is_technology_for_sbc(meta), as_of=day)
        raw = apply_debt_free_allowlist(raw, symbol, day)
        raw = apply_manual_debt_override(raw, symbol, day)
        if raw.get("unavailable") == NO_FUNDAMENTALS_REASON:
            reasons = [NO_FUNDAMENTALS_REASON]
        elif fetch_error:
            reasons = [fetch_error]
        else:
            reasons = _evaluate(raw, catalyst=catalyst, cuts=cuts, sector=sector)
            required = _required_metrics(sector, cuts, catalyst=catalyst)
            if raw.get("fcf_quality_basis") == "sbc_adjusted_fcf_margin":
                required = [name for name in required if name != "fcf_conversion"]
                required.append("sbc_adjusted_fcf_margin")
            if raw.get("royalty"):
                required = [
                    name for name in required if name != "fcf_conversion"
                ]
                margin = _royalty_fcf_margin(raw)
                if _metric(raw, "revenue") is not None or margin is not None:
                    if "sbc_adjusted_fcf_margin" not in required:
                        required.append("sbc_adjusted_fcf_margin")
                    required = [name for name in required if name != "sbc_adjusted_fcf"]
                if margin is not None:
                    raw = dict(raw)
                    raw["sbc_adjusted_fcf_margin"] = margin
                    ends = dict(raw.get("period_ends") or {})
                    stamp = ends.get("royalty_fcf_margin_3y") or ends.get("sbc_adjusted_fcf")
                    if stamp:
                        ends["sbc_adjusted_fcf_margin"] = stamp
                        raw["period_ends"] = ends
            reasons = list(reasons) + _stale_reasons(raw, required, day)
            raw["ticker"] = symbol
            reasons, debt_flags = enforce_sector_debt(reasons, raw, policy, day)
            if sector != "financials" and raw.get("debt_line_discontinued"):
                reasons = [
                    reason
                    for reason in reasons
                    if reason not in {"debt_unresolved", "debt_tag_partial", "missing total_debt"}
                    and not reason.startswith("missing net_debt_to_ebitda")
                    and not reason.startswith("missing roic")
                    and not reason.startswith("stale net_debt_to_ebitda")
                    and not reason.startswith("stale roic")
                    and not reason.startswith("stale debt")
                ]
                tech_retired = (
                    isinstance(policy, dict)
                    and policy.get("kind") == "tech"
                    and raw.get("retired_borrowings_zeroed")
                )
                if not tech_retired and "review debt_line_discontinued" not in reasons:
                    reasons.append("review debt_line_discontinued")
            raw = dict(raw)
            memo_fields = [str(item) for item in (raw.get("memo_required_fields") or [])]
            for key, value in debt_flags.items():
                if key == "memo_required_fields" and isinstance(value, list):
                    for item in value:
                        text = str(item)
                        if text not in memo_fields:
                            memo_fields.append(text)
                    continue
                if value is not None:
                    raw[key] = value
            if memo_fields:
                raw["memo_required_fields"] = memo_fields
            if sector == "financials":
                raw, reasons = _without_corporate_debt(raw, reasons)
        if not raw.get("price_source"):
            raw["price_source"] = "unset"
        extra = {
            key: value
            for key, value in raw.items()
            if key not in {"fcf_yield", "roic", "net_debt_to_ebitda"}
        }
        outcome = _outcome(reasons)
        if meta is not None and meta.is_not_investable():
            outcome = "not_investable"
            extra["not_investable"] = True
            extra["universe_status"] = meta.status
        elif reasons == [NO_FUNDAMENTALS_REASON]:
            outcome = "excluded"
        manual_name = symbol in MANUAL_COVERAGE_TICKERS
        foreign_filer = raw.get("annual_form") in {"20-F", "40-F"}
        if (manual_name or foreign_filer) and raw.get("unavailable") != NO_FUNDAMENTALS_REASON:
            outcome = "manual_coverage"
            extra["needs_second_source"] = True
            if raw.get("annual_form"):
                extra["annual_form"] = raw.get("annual_form")
            if manual_name:
                extra["manual_coverage_ticker"] = True
        # Pre-revenue Basket 2 / FDA names are not data gaps and cannot pass
        # on an assumed-zero debt stock.
        if _is_pre_revenue(raw, catalyst, day) and outcome in {"pass", "data_gap", "review"}:
            outcome = "excluded"
        if outcome == "data_gap" and reasons and all(_is_price_only_reason(reason) for reason in reasons):
            extra["price_only_data_gap"] = True
        if group_tab:
            extra["universe_tab"] = group_tab
        row = ScreenRow(
            ticker=symbol,
            passed=outcome == "pass",
            reasons=reasons,
            revisit_date=revisit if outcome == "fail" else None,
            fcf_yield=_metric(raw, "fcf_yield"),
            roic=_metric(raw, "roic"),
            net_debt_to_ebitda=_metric(raw, "net_debt_to_ebitda"),
            catalyst=catalyst,
            basket=basket,
            sector=sector,
            extra=extra,
            outcome=outcome,
        )
        if outcome == "pass":
            passed.append(row)
        elif outcome == "data_gap":
            data_gap.append(row)
        elif outcome == "review":
            review.append(row)
        elif outcome == "excluded":
            excluded.append(row)
        elif outcome == "not_investable":
            not_investable.append(row)
        elif outcome == "manual_coverage":
            manual_coverage.append(row)
        else:
            rejected.append(row)

    screened = ScreenResult(
        passed=passed,
        rejected=rejected,
        data_gap=data_gap,
        review=review,
        excluded=excluded,
        not_investable=not_investable,
        manual_coverage=manual_coverage,
        as_of=day.isoformat(),
    )
    _annotate_banks(screened.all_rows(), cuts)
    _annotate_midstream_lps(screened.all_rows())
    return screened


def screen_eligible_for_data_gap_gate(row: ScreenRow) -> bool:
    """10-K filers in the screen. Catalysts (Basket 2) are outside the <15% gate.

    20-F and 40-F filers are manual coverage. Not-investable names and names
    with no companyfacts are not screen-eligible. A Catalysts tab row or a
    basket-2 / FDA row is excluded even when it files a 10-K.
    """
    if row.outcome in {"excluded", "not_investable", "manual_coverage"}:
        return False
    if row.catalyst:
        return False
    extra = row.extra or {}
    tab = str(extra.get("universe_tab") or "").strip().lower()
    if tab == "catalysts":
        return False
    basket = str(row.basket or extra.get("universe_basket") or "").strip().lower()
    if basket in {"2", "basket_2", "basket 2", "fda"}:
        return False
    return extra.get("annual_form") == "10-K"


def ten_k_data_gap_rate(rows: Iterable[ScreenRow]) -> dict[str, float | int]:
    """Fundamentals data-gap rate for the 10-K screen gate.

    Price-only gaps stay in the denominator and out of the numerator. The
    gate is the share of eligible 10-K filers whose gap is not a missing price.
    """
    eligible = [row for row in rows if screen_eligible_for_data_gap_gate(row)]
    gaps = [
        row
        for row in eligible
        if row.outcome == "data_gap" and not (row.extra or {}).get("price_only_data_gap")
    ]
    count = len(eligible)
    return {
        "eligible": count,
        "data_gap": len(gaps),
        "rate": (len(gaps) / count) if count else 0.0,
    }


def justified_ptbv(rotce: float | None, *, coe: float = 0.11, growth: float = 0.04) -> float | None:
    """Gordon-growth tangible-book multiple. None when the spread is not positive."""
    if isinstance(rotce, bool) or not isinstance(rotce, (int, float)):
        return None
    if rotce <= growth or coe <= growth:
        return None
    return (float(rotce) - growth) / (coe - growth)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * fraction
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _annotate_banks(rows: list[ScreenRow], cuts: dict) -> None:
    """Gordon P/TBV tier plus the batch loan-growth flag. Rich is still a pass."""
    block = ((cuts.get("sector_overrides") or {}).get("financials") or {})
    coe = float(block.get("cost_of_equity", 0.11))
    growth = float(block.get("growth", 0.04))
    spread = float(block.get("loan_deposit_spread", 0.05))
    banks = [row for row in rows if row.sector == "financials"]
    for row in banks:
        rotce = row.extra.get("rotce")
        book = row.extra.get("price_to_tangible_book")
        justified = justified_ptbv(rotce, coe=coe, growth=growth)
        ratio = None
        if justified not in (None, 0) and isinstance(book, (int, float)) and not isinstance(book, bool):
            ratio = float(book) / justified
        tier = None
        excluded = False
        if ratio is not None:
            if ratio <= 1.0:
                tier = "cheap"
            elif ratio <= 1.2:
                tier = "fair"
            else:
                tier = "rich"
                excluded = True
        row.extra["justified_ptbv"] = justified
        row.extra["valuation_ratio"] = ratio
        row.extra["valuation_tier"] = tier
        row.extra["excluded_from_new_buy_ranking"] = excluded
        loan = row.extra.get("loan_growth_yoy")
        deposit = row.extra.get("deposit_growth_yoy")
        row.extra["_loan_spread_fast"] = (
            isinstance(loan, (int, float)) and not isinstance(loan, bool)
            and isinstance(deposit, (int, float)) and not isinstance(deposit, bool)
            and float(loan) - float(deposit) >= spread - 1e-12
        )
    peers = [
        row for row in banks
        if isinstance(row.extra.get("loan_growth_yoy"), (int, float))
        and not isinstance(row.extra.get("loan_growth_yoy"), bool)
    ]
    cutoff = _percentile([float(row.extra["loan_growth_yoy"]) for row in peers], 0.8) if len(peers) >= 2 else None
    for row in banks:
        loan = row.extra.get("loan_growth_yoy")
        top_quintile = (
            cutoff is not None
            and isinstance(loan, (int, float))
            and not isinstance(loan, bool)
            and float(loan) >= cutoff - 1e-12
        )
        row.extra["fast_loan_growth"] = bool(row.extra.pop("_loan_spread_fast", False) or top_quintile)


def ranking_roic(value: float | None) -> float | None:
    """ROIC used for ranking. Raw ROIC above 100% is capped; the record is not."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return min(float(value), 1.0)


def sector_rank_family(row: ScreenRow) -> str:
    """Scoring family that produced ``sector_rank_score``.

    Families are not comparable on the raw score: ``valuation_ratio`` is a
    bank multiple near 1–4, while yields and debt-quality spreads sit near
    0–1. Tab ranking converts each family to a percentile first.
    """
    extra = row.extra or {}
    if extra.get("rank_metric") == "distribution_yield":
        return "distribution_yield"
    if extra.get("rank_on_debt_quality"):
        spread = extra.get("debt_quality_spread")
        if isinstance(spread, (int, float)) and not isinstance(spread, bool):
            return "debt_quality_spread"
    sector = row.sector or "industrial"
    if sector == "financials":
        return "valuation_ratio"
    if sector == "reits":
        return "ffo_proxy_yield"
    if sector == "utilities":
        return "eps_growth"
    return "fcf_yield"


def sector_rank_higher_is_better(family: str) -> bool:
    """``valuation_ratio`` is cheaper when lower. Every other family is higher-is-better."""
    return family != "valuation_ratio"


def sector_rank_score(row: ScreenRow) -> float | None:
    """Sector score. Banks use valuation_ratio (lower is cheaper).

    Debt-required sectors rank on the ROIC minus after-tax cost of debt
    spread when that spread is known. Midstream LPs rank on distribution
    yield. Tech net cash adds a small bonus on the free-cash-flow yield.
    """
    extra = row.extra or {}
    family = sector_rank_family(row)
    if family == "distribution_yield":
        value = extra.get("distribution_yield")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)
    if family == "debt_quality_spread":
        spread = extra.get("debt_quality_spread")
        roic = row.roic
        if isinstance(roic, (int, float)) and not isinstance(roic, bool) and roic > 1.0:
            spread = float(spread) - (float(roic) - 1.0)
        bonus = extra.get("leverage_preference_bonus") or 0.0
        if isinstance(bonus, (int, float)) and not isinstance(bonus, bool):
            return float(spread) + float(bonus)
        return float(spread)
    sector = row.sector or "industrial"
    bonus = extra.get("net_cash_rank_bonus") or 0.0
    if family == "valuation_ratio":
        ratio = extra.get("valuation_ratio")
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
            return None
        return float(ratio)
    if family == "ffo_proxy_yield":
        value = extra.get("ffo_proxy_yield")
    elif family == "eps_growth":
        value = extra.get("eps_growth")
    else:
        value = row.fcf_yield
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if (
        sector not in {"financials", "reits", "utilities"}
        and isinstance(bonus, (int, float))
        and not isinstance(bonus, bool)
    ):
        return float(value) + float(bonus)
    return float(value)


def debt_quality_counts(rows: Iterable[ScreenRow]) -> dict[str, int]:
    """Spread buckets and debt-quality flags across a screen."""
    counts = {
        "good": 0,
        "neutral": 0,
        "bad": 0,
        "weak_debt_spread": 0,
        "debt_funded_payouts": 0,
        "maturity_wall": 0,
        "leverage_creep": 0,
        "distribution_cut": 0,
    }
    for row in rows:
        extra = row.extra or {}
        label = extra.get("debt_quality_label")
        if label in {"good", "neutral", "bad"}:
            counts[str(label)] += 1
        for key in (
            "weak_debt_spread",
            "debt_funded_payouts",
            "maturity_wall",
            "leverage_creep",
            "distribution_cut",
        ):
            if extra.get(key) is True:
                counts[key] += 1
    return counts


def _annotate_midstream_lps(rows: list[ScreenRow]) -> None:
    """EV/EBITDA versus the other limited partnerships in this run. No P/E."""
    partnerships = [row for row in rows if row.extra.get("midstream_lp")]
    values: list[float] = []
    for row in partnerships:
        multiple = row.extra.get("ev_to_ebitda")
        if isinstance(multiple, (int, float)) and not isinstance(multiple, bool):
            values.append(float(multiple))
    if len(values) < 2:
        return
    median = _percentile(values, 0.5)
    if not median:
        return
    for row in partnerships:
        multiple = row.extra.get("ev_to_ebitda")
        if isinstance(multiple, (int, float)) and not isinstance(multiple, bool):
            row.extra["ev_to_ebitda_vs_peers"] = float(multiple) / median


def sector_outcome_counts(rows: Iterable[ScreenRow]) -> list[tuple[str, dict[str, int]]]:
    """Pass, fail, data_gap, and review counts inside each sector."""
    grouped: dict[str, dict[str, int]] = {}
    for row in rows:
        if row.outcome in {"excluded", "not_investable", "manual_coverage"}:
            continue
        sector = row.sector or "industrial"
        bucket = grouped.setdefault(
            sector,
            {"pass": 0, "fail": 0, "data_gap": 0, "review": 0},
        )
        outcome = row.outcome if row.outcome in bucket else "fail"
        bucket[outcome] += 1
    return [(sector, grouped[sector]) for sector in sorted(grouped)]


def rank_passes_by_sector(rows: list[ScreenRow]) -> list[tuple[str, list[ScreenRow]]]:
    """Rank passing names inside each sector. Higher score first."""
    groups: dict[str, list[ScreenRow]] = {}
    for row in rows:
        if row.outcome != "pass":
            continue
        groups.setdefault(row.sector or "industrial", []).append(row)
    ranked = []
    for sector in sorted(groups):
        pool = groups[sector]
        if sector == "financials":
            pool = [row for row in pool if not row.extra.get("excluded_from_new_buy_ranking")]
            ordered = sorted(
                pool,
                key=lambda row: (
                    sector_rank_score(row) if sector_rank_score(row) is not None else float("inf"),
                    row.ticker,
                ),
            )
        else:
            ordered = sorted(
                pool,
                key=lambda row: (
                    -(sector_rank_score(row) if sector_rank_score(row) is not None else float("-inf")),
                    row.ticker,
                ),
            )
        ranked.append((sector, ordered))
    return ranked
