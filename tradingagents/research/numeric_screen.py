"""Deterministic numeric screen. No LLM.

Survivors are the only names that should proceed to the analyst pod. Rejected
names carry a reason and a revisit date. Basket 2 / FDA catalyst names skip
the FCF-yield hard cut (and only that cut, unless ``catalyst_skip_metrics``
says otherwise). Their other configured cuts still apply.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from tradingagents.dataflows.eodhd import parse_fundamentals

MetricProvider = Callable[[str], dict | None]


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
    extra: dict[str, Any] = field(default_factory=dict)

    def source_metrics(self) -> dict[str, float]:
        """Numbers the fact checker is allowed to trust for this name."""
        source: dict[str, float] = {}
        for key in ("fcf_yield", "roic", "net_debt_to_ebitda"):
            value = getattr(self, key)
            if isinstance(value, (int, float)):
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

    @property
    def survivors(self) -> list[str]:
        return [row.ticker for row in self.passed]


def _screen_config(config: dict | None) -> dict:
    base = {
        "min_fcf_yield": 0.04,
        "min_roic": 0.10,
        "max_net_debt_to_ebitda": 3.0,
        "revisit_days": 90,
        "catalyst_baskets": ["basket_2", "fda"],
        "catalyst_skip_metrics": ["fcf_yield"],
    }
    incoming = (config or {}).get("numeric_screen") or {}
    base.update(incoming)
    return base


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


def coerce_metrics(payload: dict | None) -> dict[str, Any]:
    """Accept either a flat metrics dict or a raw EODHD fundamentals document."""
    payload = payload or {}
    if any(key in payload for key in ("fcf_yield", "roic", "net_debt_to_ebitda")):
        return dict(payload)
    if "Financials" in payload or "financials" in payload or "Highlights" in payload:
        return parse_fundamentals(payload)
    return dict(payload)


def _missing(metric: str, catalyst: bool, skip: set[str]) -> str | None:
    if catalyst and metric in skip:
        return None
    return f"missing {metric}"


def _evaluate(metrics: dict[str, Any], *, catalyst: bool, cuts: dict) -> list[str]:
    skip = {str(name) for name in cuts.get("catalyst_skip_metrics") or []}
    reasons: list[str] = []

    fcf = metrics.get("fcf_yield")
    if fcf is None:
        reason = _missing("fcf_yield", catalyst, skip)
        if reason:
            reasons.append(reason)
    elif not (catalyst and "fcf_yield" in skip) and fcf < float(cuts["min_fcf_yield"]):
        reasons.append(
            f"fcf_yield {fcf:.4f} below min {float(cuts['min_fcf_yield']):.4f}"
        )

    roic = metrics.get("roic")
    if roic is None:
        reason = _missing("roic", catalyst, skip)
        if reason:
            reasons.append(reason)
    elif not (catalyst and "roic" in skip) and roic < float(cuts["min_roic"]):
        reasons.append(f"roic {roic:.4f} below min {float(cuts['min_roic']):.4f}")

    leverage = metrics.get("net_debt_to_ebitda")
    if leverage is None:
        reason = _missing("net_debt_to_ebitda", catalyst, skip)
        if reason:
            reasons.append(reason)
    elif not (catalyst and "net_debt_to_ebitda" in skip) and leverage > float(
        cuts["max_net_debt_to_ebitda"]
    ):
        reasons.append(
            "net_debt_to_ebitda "
            f"{leverage:.4f} above max {float(cuts['max_net_debt_to_ebitda']):.4f}"
        )
    return reasons


def run_numeric_screen(
    tickers: Iterable[str],
    provider: MetricProvider,
    *,
    baskets: dict[str, str] | None = None,
    config: dict | None = None,
    as_of: str | date | None = None,
) -> ScreenResult:
    """Screen ``tickers``. Only rows with an empty reason list pass.

    ``provider`` returns a flat metrics dict or an EODHD fundamentals payload.
    ``baskets`` maps ticker → basket id (``basket_2``, ``fda``, …).
    """
    cuts = _screen_config(config)
    day = _as_of(as_of)
    revisit = (day + timedelta(days=int(cuts["revisit_days"]))).isoformat()
    basket_map = {ticker.upper(): basket for ticker, basket in (baskets or {}).items()}
    passed: list[ScreenRow] = []
    rejected: list[ScreenRow] = []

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

        reasons = [fetch_error] if fetch_error else _evaluate(raw, catalyst=catalyst, cuts=cuts)
        extra = {
            key: value
            for key, value in raw.items()
            if key not in {"fcf_yield", "roic", "net_debt_to_ebitda"}
        }
        row = ScreenRow(
            ticker=symbol,
            passed=not reasons,
            reasons=reasons,
            revisit_date=None if not reasons else revisit,
            fcf_yield=raw.get("fcf_yield"),
            roic=raw.get("roic"),
            net_debt_to_ebitda=raw.get("net_debt_to_ebitda"),
            catalyst=catalyst,
            basket=basket,
            extra=extra,
        )
        (passed if row.passed else rejected).append(row)

    return ScreenResult(passed=passed, rejected=rejected, as_of=day.isoformat())
