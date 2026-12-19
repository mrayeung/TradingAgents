"""Current shares outstanding, split adjustment, and market-cap cross-check.

Valuation and the screen use the latest filing's cover share count
(``dei:EntityCommonStockSharesOutstanding``) when that print is current.
Historical per-share figures are restated onto the same split-adjusted
basis as the current price. A computed market cap that differs from the
price-source market cap by more than 20% is flagged on the record.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

MARKET_CAP_MISMATCH_THRESHOLD = 0.20
# Cover shares older than this are not "current". COKE's companyfacts DEI
# tag stops in 2016 while later 10-Qs still file other facts.
_COVER_SHARES_MAX_AGE_DAYS = 400

_PER_SHARE_RECORD_KEYS = ("eps",)
_SHARE_COUNT_RECORD_KEYS = ("diluted_shares",)


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def normalize_splits(splits: Any) -> list[tuple[date, float]]:
    """Return ``(split_date, factor)`` pairs. A 25-for-1 split has factor 25."""
    rows: list[tuple[date, float]] = []
    if splits is None:
        return rows
    if isinstance(splits, dict) or (
        hasattr(splits, "items") and not isinstance(splits, (list, tuple))
    ):
        items = splits.items()
    else:
        items = splits
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            stamp, factor = item[0], item[1]
        else:
            continue
        day = _as_date(stamp)
        try:
            ratio = float(factor)
        except (TypeError, ValueError):
            continue
        if day is None or ratio <= 0 or ratio == 1.0:
            continue
        rows.append((day, ratio))
    rows.sort(key=lambda pair: pair[0])
    return rows


def split_factor_after(splits: Any, as_of: Any) -> float:
    """Cumulative split factor for splits strictly after ``as_of``."""
    day = _as_date(as_of)
    if day is None:
        return 1.0
    factor = 1.0
    for split_day, ratio in normalize_splits(splits):
        if split_day > day:
            factor *= ratio
    return factor


def fact_needs_split_adjust(filed: Any, period_end: Any, splits: Any) -> bool:
    """True when the fact was filed before a later split and was not restated."""
    filed_day = _as_date(filed)
    end_day = _as_date(period_end)
    anchor = filed_day or end_day
    if anchor is None:
        return False
    return split_factor_after(splits, anchor) != 1.0


def adjust_per_share(value: float | None, filed: Any, period_end: Any, splits: Any) -> float | None:
    if value is None:
        return None
    if not fact_needs_split_adjust(filed, period_end, splits):
        return float(value)
    factor = split_factor_after(splits, _as_date(filed) or period_end)
    if factor in (0.0, 1.0):
        return float(value)
    return float(value) / factor


def adjust_share_count(value: float | None, filed: Any, period_end: Any, splits: Any) -> float | None:
    if value is None:
        return None
    if not fact_needs_split_adjust(filed, period_end, splits):
        return float(value)
    factor = split_factor_after(splits, _as_date(filed) or period_end)
    return float(value) * factor


def _dei(payload: dict | None) -> dict:
    facts = (payload or {}).get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return {}
    dei = facts.get("dei") or {}
    return dei if isinstance(dei, dict) else {}


def latest_cover_shares(payload: dict | None) -> dict[str, Any] | None:
    """Latest ``dei:EntityCommonStockSharesOutstanding`` print, summing classes.

    Uses every form, including 10-Q cover pages. Rows that share the newest
    ``filed`` date and ``end`` date are added so a dual-class cover is one
    current share count.
    """
    node = _dei(payload).get("EntityCommonStockSharesOutstanding") or {}
    units = node.get("units") if isinstance(node, dict) else None
    rows = []
    if isinstance(units, dict):
        for unit_rows in units.values():
            if isinstance(unit_rows, list):
                rows.extend(row for row in unit_rows if isinstance(row, dict) and row.get("val") is not None)
    if not rows:
        return None

    def _key(row: dict) -> tuple[str, str]:
        return str(row.get("filed") or ""), str(row.get("end") or "")

    newest = max(rows, key=_key)
    filed, end = _key(newest)
    total = 0.0
    forms = []
    for row in rows:
        if _key(row) != (filed, end):
            continue
        try:
            total += float(row["val"])
        except (TypeError, ValueError):
            continue
        form = str(row.get("form") or "")
        if form:
            forms.append(form)
    if total <= 0:
        return None
    return {
        "shares": total,
        "end": end[:10] if end else None,
        "filed": filed[:10] if filed else None,
        "form": forms[0] if forms else None,
        "source": "dei:EntityCommonStockSharesOutstanding",
    }


def cover_shares_are_current(cover: dict[str, Any] | None, as_of: Any) -> bool:
    if not cover:
        return False
    day = _as_date(as_of) or date.today()
    filed = _as_date(cover.get("filed"))
    end = _as_date(cover.get("end"))
    anchor = filed or end
    if anchor is None:
        return False
    return (day - anchor).days <= _COVER_SHARES_MAX_AGE_DAYS


def market_cap_mismatch(
    computed: float | None,
    provider: float | None,
    *,
    threshold: float = MARKET_CAP_MISMATCH_THRESHOLD,
) -> dict[str, Any]:
    """Compare ``price × shares`` with the price-source market cap."""
    result = {
        "market_cap_mismatch": False,
        "market_cap_mismatch_pct": None,
        "market_cap_warning": None,
    }
    if computed in (None, 0) or provider in (None, 0):
        return result
    pct = abs(float(computed) - float(provider)) / abs(float(provider))
    result["market_cap_mismatch_pct"] = pct
    if pct > threshold:
        result["market_cap_mismatch"] = True
        result["market_cap_warning"] = (
            f"market_cap_mismatch: price × shares ({float(computed):.0f}) differs from "
            f"price-source market cap ({float(provider):.0f}) by {pct:.1%} "
            f"(threshold {threshold:.0%}). Check split adjustment and share count "
            "before using per-share figures."
        )
    return result


def fetch_split_history(ticker: str) -> list[tuple[str, float]]:
    """Split history from yfinance. Empty when the quote is unavailable."""
    symbol = (ticker or "").strip().upper()
    if not symbol:
        return []
    try:
        import yfinance as yf

        series = yf.Ticker(symbol).splits
    except Exception:
        return []
    rows = []
    if series is None:
        return rows
    try:
        items = series.items()
    except Exception:
        return rows
    for stamp, factor in items:
        day = _as_date(stamp)
        try:
            ratio = float(factor)
        except (TypeError, ValueError):
            continue
        if day is None or ratio <= 0:
            continue
        rows.append((day.isoformat(), ratio))
    return rows


def fetch_price_source_quote(ticker: str) -> dict[str, Any]:
    """Price-source market cap and shares outstanding (yfinance)."""
    symbol = (ticker or "").strip().upper()
    quote = {
        "provider_market_cap": None,
        "provider_shares": None,
        "provider_price": None,
        "provider_source": None,
    }
    if not symbol:
        return quote
    try:
        import yfinance as yf

        info = yf.Ticker(symbol).info or {}
    except Exception:
        return quote
    try:
        mcap = info.get("marketCap")
        quote["provider_market_cap"] = float(mcap) if mcap not in (None, "") else None
    except (TypeError, ValueError):
        quote["provider_market_cap"] = None
    try:
        shares = info.get("sharesOutstanding")
        quote["provider_shares"] = float(shares) if shares not in (None, "") else None
    except (TypeError, ValueError):
        quote["provider_shares"] = None
    price = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
    try:
        quote["provider_price"] = float(price) if price not in (None, "") else None
    except (TypeError, ValueError):
        quote["provider_price"] = None
    if quote["provider_market_cap"] is not None or quote["provider_shares"] is not None:
        quote["provider_source"] = "yfinance"
    return quote


def resolve_current_shares(
    payload: dict | None,
    *,
    splits: Any = None,
    as_of: Any = None,
    provider_shares: float | None = None,
    diluted_shares: float | None = None,
    diluted_filed: Any = None,
    diluted_end: Any = None,
) -> dict[str, Any]:
    """Pick current shares outstanding and record the basis."""
    cover = latest_cover_shares(payload)
    splits = normalize_splits(splits)
    if cover_shares_are_current(cover, as_of):
        shares = adjust_share_count(cover["shares"], cover.get("filed"), cover.get("end"), splits)
        return {
            "shares_outstanding": shares,
            "shares_outstanding_source": cover["source"],
            "shares_outstanding_end": cover.get("end"),
            "shares_outstanding_filed": cover.get("filed"),
            "cover_shares_stale": False,
        }
    if isinstance(provider_shares, (int, float)) and not isinstance(provider_shares, bool) and provider_shares > 0:
        return {
            "shares_outstanding": float(provider_shares),
            "shares_outstanding_source": "price_source_shares_outstanding",
            "shares_outstanding_end": None,
            "shares_outstanding_filed": None,
            "cover_shares_stale": bool(cover),
        }
    if diluted_shares not in (None, 0):
        shares = adjust_share_count(float(diluted_shares), diluted_filed, diluted_end, splits)
        return {
            "shares_outstanding": shares,
            "shares_outstanding_source": "diluted_shares_fallback",
            "shares_outstanding_end": diluted_end,
            "shares_outstanding_filed": diluted_filed,
            "cover_shares_stale": bool(cover),
        }
    return {
        "shares_outstanding": None,
        "shares_outstanding_source": None,
        "shares_outstanding_end": None,
        "shares_outstanding_filed": None,
        "cover_shares_stale": bool(cover),
    }


def adjust_series(
    points: list[tuple[str, float]],
    *,
    splits: Any,
    filed_by_end: dict[str, str] | None = None,
    share_count: bool = False,
) -> list[tuple[str, float]]:
    """Split-adjust a ``(period_end, value)`` series."""
    filed_by_end = filed_by_end or {}
    adjusted = []
    for stamp, value in points:
        filed = filed_by_end.get(stamp)
        if share_count:
            new = adjust_share_count(value, filed, stamp, splits)
        else:
            new = adjust_per_share(value, filed, stamp, splits)
        if new is not None:
            adjusted.append((stamp, new))
    return adjusted
