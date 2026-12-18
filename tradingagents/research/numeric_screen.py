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
"""

from __future__ import annotations

import calendar
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from tradingagents.dataflows.eodhd import parse_fundamentals
from tradingagents.dataflows.sec_companyfacts import NO_FUNDAMENTALS_REASON
from tradingagents.research.universe import resolve_universe_inputs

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
    "min_ocf_to_dividends": "ocf_to_dividends",
    "min_cet1": "cet1",
}
_MAX_GATES = {
    "max_price_to_tangible_book": "price_to_tangible_book",
}


def _default_sector_overrides() -> dict[str, dict]:
    return {
        "financials": {
            # ROTCE and CET1 are the hard gates. Rich P/TBV stays a pass
            # but is left out of the new-buy rank.
            "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda"],
            "min_rotce": 0.13,
            "min_cet1": 0.10,
            "cost_of_equity": 0.11,
            "growth": 0.04,
            "loan_deposit_spread": 0.05,
        },
        "utilities": {
            "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic"],
            "min_rate_base_growth": 0.03,
            "min_eps_growth": 0.03,
            "max_net_debt_to_ebitda": 5.5,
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

    def source_metrics(self) -> dict[str, float]:
        """Numbers the fact checker is allowed to trust for this name."""
        source: dict[str, float] = {}
        for key in ("fcf_yield", "roic", "net_debt_to_ebitda"):
            value = getattr(self, key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                source[key] = float(value)
        for key, value in self.extra.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                source[key] = float(value)
        return source


@dataclass
class ScreenResult:
    passed: list[ScreenRow]
    rejected: list[ScreenRow]
    as_of: str
    data_gap: list[ScreenRow] = field(default_factory=list)

    @property
    def survivors(self) -> list[str]:
        return [row.ticker for row in self.passed]

    @property
    def review_queue(self) -> list[ScreenRow]:
        """Names with missing inputs. They are not rejections."""
        return self.data_gap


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

    if sector == "commodities" and override.get("royalty_only", True) and not _is_royalty(metrics):
        return ["price-taker rule: only royalty names pass in commodities"]

    reasons: list[str] = []

    if not skipped("sbc_adjusted_fcf"):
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

    if not skipped("fcf_conversion"):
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

    if not skipped("roic"):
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
        cap = float(override.get("max_net_debt_to_ebitda", cuts["max_net_debt_to_ebitda"]))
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
        if value is None:
            reasons.append(f"missing {metric}")
        elif value < floor:
            reasons.append(f"{metric} {value:.4f} below min {floor:.4f}")

    for cfg_key, metric in _MAX_GATES.items():
        if cfg_key not in override:
            continue
        value = _metric(metrics, metric)
        cap = float(override[cfg_key])
        if value is None:
            reasons.append(f"missing {metric}")
        elif value > cap:
            reasons.append(f"{metric} {value:.4f} above max {cap:.4f}")

    # fcf_yield is intentionally unread here. Ranking consumes it later.
    return reasons


def _is_data_gap(reason: str) -> bool:
    """Missing or stale inputs are a review item. A breached threshold is a rejection."""
    text = reason.strip().lower()
    return (
        text.startswith("missing ")
        or text.startswith("stale ")
        or text == NO_FUNDAMENTALS_REASON
        or text.startswith("data fetch failed")
    )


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
        if cfg_key in override:
            keys.append(metric)
    return keys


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


def _outcome(reasons: list[str]) -> str:
    if not reasons:
        return "pass"
    if any(_is_data_gap(reason) for reason in reasons):
        return "data_gap"
    return "fail"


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
        if meta is not None and meta.is_royalty_name() and raw.get("royalty") is not False:
            raw = dict(raw)
            raw["royalty"] = True
        manual = sector_map.get(symbol)
        if manual:
            sector = _normalize_sector(manual)
        elif meta is not None and meta.screen_sector():
            sector = meta.screen_sector()
        else:
            sector = _normalize_sector(raw.get("sector") if isinstance(raw.get("sector"), str) else None)
        if raw.get("unavailable") == NO_FUNDAMENTALS_REASON:
            reasons = [NO_FUNDAMENTALS_REASON]
        elif fetch_error:
            reasons = [fetch_error]
        else:
            reasons = _evaluate(raw, catalyst=catalyst, cuts=cuts, sector=sector)
            reasons = list(reasons) + _stale_reasons(
                raw,
                _required_metrics(sector, cuts, catalyst=catalyst),
                day,
            )
        extra = {
            key: value
            for key, value in raw.items()
            if key not in {"fcf_yield", "roic", "net_debt_to_ebitda"}
        }
        outcome = _outcome(reasons)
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
        else:
            rejected.append(row)

    screened = passed + rejected + data_gap
    _annotate_banks(screened, cuts)
    return ScreenResult(passed=passed, rejected=rejected, data_gap=data_gap, as_of=day.isoformat())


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


def sector_rank_score(row: ScreenRow) -> float | None:
    """Sector score. Banks use valuation_ratio (lower is cheaper)."""
    sector = row.sector or "industrial"
    if sector == "financials":
        ratio = row.extra.get("valuation_ratio")
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
            return None
        return float(ratio)
    if sector == "reits":
        value = row.extra.get("ffo_proxy_yield")
    elif sector == "utilities":
        value = row.extra.get("eps_growth")
    else:
        value = row.fcf_yield
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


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
