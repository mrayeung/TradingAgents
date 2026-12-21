"""Current shares outstanding, split adjustment, and market-cap cross-check.

Valuation and the screen use the latest filing's cover share count
(``dei:EntityCommonStockSharesOutstanding``) when that print is current.
Multi-class covers are read from the latest 10-K/10-Q iXBRL because SEC
companyfacts often drops dimensioned DEI rows. Historical per-share figures
are restated onto the same split-adjusted basis as the current price. A
computed market cap that differs from the price-source market cap by more
than 20% is flagged on the record.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from html import unescape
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


_SHARE_SCALES = (1.0, 1_000.0, 1_000_000.0, 1_000_000_000.0)
_SHARE_SCALE_TOLERANCE = 0.35
_SHARE_DISAGREE_RATIO = 1.5


def scale_share_count(value: float | None, reference: float | None) -> float | None:
    """Lift a thousands/millions XBRL print onto the same units as ``reference``.

    Some 10-K weighted-average diluted counts are filed as millions (716.4
    instead of 716,400,000). A cover or price-source count in actual shares
    is the reference. The scale that lands within 35% of the reference wins.
    """
    if value is None:
        return None
    reported = float(value)
    if reported <= 0:
        return reported
    if reference in (None, 0):
        return reported
    ref = abs(float(reference))
    best = reported
    best_gap = abs(reported - ref) / ref
    for scale in _SHARE_SCALES:
        scaled = reported * scale
        gap = abs(scaled - ref) / ref
        if gap < best_gap:
            best = scaled
            best_gap = gap
    if best_gap <= _SHARE_SCALE_TOLERANCE:
        return best
    return reported


def share_counts_disagree(left: float | None, right: float | None) -> bool:
    """True when two share counts differ by more than 1.5x."""
    if left in (None, 0) or right in (None, 0):
        return False
    ratio = abs(float(left)) / abs(float(right))
    return ratio > _SHARE_DISAGREE_RATIO or ratio < 1.0 / _SHARE_DISAGREE_RATIO


def _dei(payload: dict | None) -> dict:
    facts = (payload or {}).get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return {}
    dei = facts.get("dei") or {}
    return dei if isinstance(dei, dict) else {}


_IX_FACT_RE = re.compile(
    r"<ix:nonFraction\b([^>]*)>(.*?)</ix:nonFraction>",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_RE = re.compile(r"""([:\w]+)\s*=\s*["']([^"']*)["']""")
_CONTEXT_RE = re.compile(
    r"<(?:xbrli:)?context\b([^>]*)>(.*?)</(?:xbrli:)?context>",
    re.IGNORECASE | re.DOTALL,
)
_MEMBER_RE = re.compile(
    r"<(?:xbrldi:)?explicitMember\b([^>]*)>([^<]+)</(?:xbrldi:)?explicitMember>",
    re.IGNORECASE,
)
_INSTANT_RE = re.compile(r"<(?:xbrli:)?instant>([^<]+)</(?:xbrli:)?instant>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
# Berkshire Class A converts into 1,500 Class B shares. Other multi-class
# names in this universe (COKE, GOOGL, META, NKE) have 1:1 economic rights.
_BRK_A_TO_B = 1500.0
_COVER_CACHE: dict[str, dict[str, Any] | None] = {}


def yahoo_symbol(ticker: str) -> str:
    """Yahoo Finance symbol. ``BRK.B`` is quoted as ``BRK-B``."""
    symbol = (ticker or "").strip().upper()
    if symbol in {"BRK.B", "BRK.A"}:
        return symbol.replace(".", "-")
    return symbol


def sec_symbol(ticker: str) -> str:
    symbol = (ticker or "").strip().upper()
    if "." not in symbol:
        return symbol
    head, _, tail = symbol.rpartition(".")
    if tail == "US":
        return head
    return f"{head}-{tail}"


def _attrs(blob: str) -> dict[str, str]:
    return {key.lower(): value for key, value in _ATTR_RE.findall(blob or "")}


def _class_label(member: str | None) -> str:
    text = str(member or "").split(":")[-1]
    folded = text.lower()
    if "classamember" in folded or folded.endswith("classa"):
        return "A"
    if "classbmember" in folded or folded.endswith("classb"):
        return "B"
    if "classcmember" in folded or folded.endswith("classc"):
        return "C"
    if not text or "undefined" in folded or folded in {"commonstockmember", "commonclassmember"}:
        return "common"
    return text


def class_economic_weight(ticker: str, class_label: str) -> float:
    """Listed-share units per cover share of ``class_label``."""
    symbol = (ticker or "").strip().upper().replace("-", ".")
    label = (class_label or "common").upper()
    if symbol == "BRK.B":
        return _BRK_A_TO_B if label == "A" else 1.0
    if symbol == "BRK.A":
        return 1.0 if label == "A" else 1.0 / _BRK_A_TO_B
    return 1.0


def _parse_ix_number(raw: str, attrs: dict[str, str]) -> float | None:
    text = unescape(_TAG_RE.sub("", raw or "")).strip()
    text = text.replace(",", "").replace("\xa0", "").replace(" ", "")
    if not text or text in {"-", "—"}:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    scale = attrs.get("scale")
    if scale not in (None, ""):
        try:
            value *= 10 ** int(scale)
        except ValueError:
            return None
    if str(attrs.get("sign") or "").strip() == "-":
        value = -value
    return value


def _cover_contexts(html: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for match in _CONTEXT_RE.finditer(html or ""):
        attrs = _attrs(match.group(1))
        cid = attrs.get("id")
        if not cid:
            continue
        body = match.group(2)
        instant = _INSTANT_RE.search(body)
        members = []
        for member in _MEMBER_RE.finditer(body):
            member_attrs = _attrs(member.group(1))
            members.append({
                "dimension": member_attrs.get("dimension") or "",
                "member": member.group(2).strip(),
            })
        found[cid] = {
            "instant": (instant.group(1).strip()[:10] if instant else None),
            "members": members,
        }
    return found


def parse_filing_cover_shares(html: str, *, ticker: str = "") -> dict[str, Any] | None:
    """Sum dimensioned ``dei:EntityCommonStockSharesOutstanding`` rows on a cover.

    Each share class on the latest instant is kept. ``ticker`` selects the
    economic weight: BRK.B counts one Class A share as 1,500 Class B shares.
    """
    if not html:
        return None
    contexts = _cover_contexts(html)
    rows: list[dict[str, Any]] = []
    for match in _IX_FACT_RE.finditer(html):
        attrs = _attrs(match.group(1))
        name = attrs.get("name") or ""
        if name.split(":")[-1] != "EntityCommonStockSharesOutstanding":
            continue
        value = _parse_ix_number(match.group(2), attrs)
        if value is None or value <= 0:
            continue
        context = contexts.get(attrs.get("contextref") or "") or {}
        member = None
        subsidiary = False
        for item in context.get("members") or []:
            dimension = str(item.get("dimension") or "")
            if "LegalEntityAxis" in dimension:
                # Airline covers also tag the operating subsidiary (1,000
                # shares). That print is not the listed parent.
                subsidiary = True
            if "ClassOfStock" in dimension or "StatementClassOfStock" in dimension:
                member = item.get("member")
        rows.append({
            "shares": float(value),
            "class": _class_label(member),
            "member": member,
            "end": context.get("instant"),
            "subsidiary": subsidiary,
        })
    if not rows:
        return None
    parent_rows = [row for row in rows if not row.get("subsidiary")]
    if parent_rows:
        rows = parent_rows
    latest_end = max((str(row.get("end") or "") for row in rows), default="")
    chosen = [row for row in rows if str(row.get("end") or "") == latest_end] or rows
    # One print per class. A repeated cover fact does not double-count.
    by_class: dict[str, dict[str, Any]] = {}
    for row in chosen:
        by_class[str(row["class"])] = row
    classes = []
    total = 0.0
    for label in sorted(by_class):
        row = by_class[label]
        weight = class_economic_weight(ticker, label)
        economic = float(row["shares"]) * weight
        total += economic
        classes.append({
            "class": label,
            "shares": float(row["shares"]),
            "weight": weight,
            "economic_shares": economic,
            "member": row.get("member"),
        })
    if total <= 0:
        return None
    return {
        "shares": total,
        "end": latest_end or None,
        "classes": classes,
        "classes_summed": "+".join(
            f"{item['class']}:{item['shares']:.0f}"
            + ("" if item["weight"] == 1.0 else f"x{item['weight']:g}")
            for item in classes
        ),
        "source": "filing_dei:EntityCommonStockSharesOutstanding",
    }


def fetch_latest_filing_cover_shares(ticker: str) -> dict[str, Any] | None:
    """Latest 10-K/10-Q cover share count, summed across classes."""
    symbol = sec_symbol(ticker)
    if not symbol:
        return None
    if symbol in _COVER_CACHE:
        cached = _COVER_CACHE[symbol]
        return dict(cached) if isinstance(cached, dict) else None
    try:
        from tradingagents.dataflows.sec_edgar import (
            _SEC_ARCHIVE,
            _get_submissions,
            _request,
            _resolve_cik,
            sec_user_agent,
        )

        cik = _resolve_cik(symbol)
        recent = (_get_submissions(cik).get("filings") or {}).get("recent") or {}
        filing = None
        for form, filed, accession, doc, report in zip(
            recent.get("form") or [],
            recent.get("filingDate") or [],
            recent.get("accessionNumber") or [],
            recent.get("primaryDocument") or [],
            recent.get("reportDate") or [],
            strict=False,
        ):
            if form in {"10-K", "10-K/A", "10-Q", "10-Q/A"} and accession and doc:
                filing = {
                    "form": form,
                    "filed": filed,
                    "accession": str(accession).replace("-", ""),
                    "doc": doc,
                    "report": report,
                }
                break
        if filing is None:
            _COVER_CACHE[symbol] = None
            return None
        url = f"{_SEC_ARCHIVE}/{int(cik)}/{filing['accession']}/{filing['doc']}"
        html = _request(url, {"User-Agent": sec_user_agent()}).text
        parsed = parse_filing_cover_shares(html, ticker=ticker)
        if parsed is None:
            _COVER_CACHE[symbol] = None
            return None
        parsed["filed"] = filing["filed"]
        parsed["form"] = filing["form"]
        parsed["source"] = "filing_dei:EntityCommonStockSharesOutstanding"
        _COVER_CACHE[symbol] = parsed
        return dict(parsed)
    except Exception:
        _COVER_CACHE[symbol] = None
        return None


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
    symbol = yahoo_symbol(ticker)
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
    symbol = yahoo_symbol(ticker)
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
    filing_cover: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pick current shares outstanding and record the basis."""
    facts_cover = latest_cover_shares(payload)
    cover = filing_cover if isinstance(filing_cover, dict) and filing_cover.get("shares") else facts_cover
    splits = normalize_splits(splits)
    reference = None
    if isinstance(provider_shares, (int, float)) and not isinstance(provider_shares, bool) and provider_shares > 0:
        reference = float(provider_shares)
    elif facts_cover and facts_cover.get("shares"):
        reference = float(facts_cover["shares"])
    elif diluted_shares not in (None, 0):
        reference = float(diluted_shares)
    if cover and cover.get("shares") is not None:
        scaled_cover = scale_share_count(float(cover["shares"]), reference)
        if scaled_cover is not None:
            cover = dict(cover)
            cover["shares"] = scaled_cover
        # A subsidiary 1,000-share print, or any cover 10x away from the
        # price-source / companyfacts count, is not the listed share count.
        if reference and share_counts_disagree(cover.get("shares"), reference):
            if facts_cover and not share_counts_disagree(facts_cover.get("shares"), reference):
                cover = facts_cover
            elif isinstance(provider_shares, (int, float)) and provider_shares > 0:
                cover = None
    if cover_shares_are_current(cover, as_of):
        shares = adjust_share_count(cover["shares"], cover.get("filed"), cover.get("end"), splits)
        shares = scale_share_count(shares, reference) or shares
        return {
            "shares_outstanding": shares,
            "shares_outstanding_source": cover["source"],
            "shares_outstanding_end": cover.get("end"),
            "shares_outstanding_filed": cover.get("filed"),
            "shares_outstanding_classes": cover.get("classes"),
            "classes_summed": cover.get("classes_summed"),
            "cover_shares_stale": False,
        }
    if isinstance(provider_shares, (int, float)) and not isinstance(provider_shares, bool) and provider_shares > 0:
        return {
            "shares_outstanding": float(provider_shares),
            "shares_outstanding_source": "price_source_shares_outstanding",
            "shares_outstanding_end": None,
            "shares_outstanding_filed": None,
            "shares_outstanding_classes": None,
            "classes_summed": None,
            "cover_shares_stale": bool(cover),
        }
    if diluted_shares not in (None, 0):
        shares = adjust_share_count(float(diluted_shares), diluted_filed, diluted_end, splits)
        shares = scale_share_count(shares, reference) or shares
        return {
            "shares_outstanding": shares,
            "shares_outstanding_source": "diluted_shares_fallback",
            "shares_outstanding_end": diluted_end,
            "shares_outstanding_filed": diluted_filed,
            "shares_outstanding_classes": None,
            "classes_summed": None,
            "cover_shares_stale": bool(cover),
        }
    return {
        "shares_outstanding": None,
        "shares_outstanding_source": None,
        "shares_outstanding_end": None,
        "shares_outstanding_filed": None,
        "shares_outstanding_classes": None,
        "classes_summed": None,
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
