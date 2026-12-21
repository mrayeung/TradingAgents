"""Three-tier research lane.

Tier 0 is the deterministic numeric screen and makes no LLM call.
Tier 1 writes one Flash triage memo per passer and drops only named red flags.
Tier 2 names the passers promoted to the full multi-agent pipeline.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradingagents.llm_clients.agent_models import load_spec, spec_path
from tradingagents.research.numeric_screen import (
    ScreenResult,
    ScreenRow,
    run_numeric_screen,
    sector_rank_family,
    sector_rank_higher_is_better,
    sector_rank_score,
)

logger = logging.getLogger(__name__)

TIER1_RED_FLAGS = (
    "fraud_or_restatement",
    "major_litigation",
    "broken_model",
    "dividend_cut",
    "going_concern",
)
_TIER1_RED_FLAG_SET = frozenset(TIER1_RED_FLAGS)

# A dividend reset within this window of a spin-off / separation / completed
# disposal 8-K is not a ``dividend_cut`` drop. Honeywell's 2026-06-29 8-K
# followed by its August 2026 dividend reset is the motivating case.
TIER1_DIVIDEND_CUT_SPINOFF_MONTHS = 6
_SPINOFF_8K_ITEM = "2.01"
_SPINOFF_8K_WORDS = (
    "spin-off",
    "spinoff",
    "spin off",
    "separation",
    "disposal",
    "disposition",
)
_DATE_IN_TEXT = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")

PROMOTION_TOP_N = "top_n_sector"
PROMOTION_MATERIALITY = "materiality_change"
PROMOTION_CATALYST = "upcoming_catalyst"
PROMOTION_V2_GATE = "valuation_v2_gate"
DCF_V2_TAB = "DCF v2"
NON_DCF_TAB = "Non-DCF"


def tier2_top_n(config: dict | None = None) -> int:
    """Top passers per sector that promote to Tier 2. Default 3."""
    env = os.environ.get("TRADINGAGENTS_TIER2_TOP_N_PER_SECTOR")
    if env not in (None, ""):
        return max(0, int(env))
    block = (config or {}).get("research_pipeline") or {}
    return max(0, int(block.get("tier2_top_n_per_sector", 3)))


def _pipeline(config: dict | None) -> dict:
    return (config or {}).get("research_pipeline") or {}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _parse_day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _add_months(day: date, months: int) -> date:
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def _bundled_quick_model() -> str | None:
    path = Path(__file__).resolve().parents[2] / "config" / "agent_models.yaml"
    if not path.is_file():
        return None
    model = ((load_spec(path).get("slots") or {}).get("quick") or {}).get("model")
    return str(model) if model else None


def flash_model_name(config: dict | None = None) -> str:
    """Quick/Flash model for Tier 1. Reads the YAML slot and does not call a provider."""
    config = config or {}
    explicit = _pipeline(config).get("tier1_model")
    if explicit:
        return str(explicit)
    path = spec_path(config)
    if path:
        model = ((load_spec(path).get("slots") or {}).get("quick") or {}).get("model")
        if model:
            return str(model)
    bundled = _bundled_quick_model()
    if bundled:
        return bundled
    return str(config.get("quick_think_llm") or "deepseek/deepseek-v4.1-flash-1214")


def v2_payload(row: ScreenRow) -> dict | None:
    """Valuation v2 result stored on a screen row, if the flag produced one."""
    extra = row.extra or {}
    direct = extra.get("valuation_v2")
    if isinstance(direct, dict) and direct.get("status"):
        return direct
    valuation = extra.get("valuation")
    if isinstance(valuation, dict):
        outputs = valuation.get("outputs") if isinstance(valuation.get("outputs"), dict) else {}
        nested = outputs.get("valuation_v2")
        if isinstance(nested, dict) and nested.get("status"):
            return nested
    return None


def v2_gate_active(rows: Iterable[ScreenRow]) -> bool:
    """The rating gate turns on only when a passer actually carries a v2 result.

    With ``TRADINGAGENTS_VALUATION_V2`` unset, rows have no v2 payload and
    Tier 2 keeps the legacy per-tab ranking.
    """
    return any(v2_payload(row) is not None for row in rows if row.outcome == "pass")


def _row_framework(row: ScreenRow) -> str:
    extra = row.extra or {}
    framework = str(extra.get("valuation_framework") or "")
    if framework:
        return framework
    valuation = extra.get("valuation")
    if isinstance(valuation, dict):
        return str(valuation.get("framework") or "")
    return ""


def is_non_dcf_row(row: ScreenRow) -> bool:
    """Banks, insurers, rNPV, NAV, REITs, and other names v2 does not rate.

    A DCF name that v2 tried and could not value (``not_valued`` / ``error``)
    stays on the DCF lane and fails the rating gate. It is not moved onto
    the legacy tab.
    """
    payload = v2_payload(row)
    if payload is not None and str(payload.get("status")) == "not_eligible":
        return True
    framework = _row_framework(row)
    if not framework:
        return False
    from tradingagents.research.valuation_v2 import V2_FRAMEWORKS

    return framework not in V2_FRAMEWORKS


def select_tier2(
    passed: list[ScreenRow],
    *,
    config: dict | None = None,
    prior: dict[str, dict] | None = None,
    catalysts: list[dict] | None = None,
    as_of: date | str | None = None,
    top_n: int | None = None,
) -> list[dict[str, Any]]:
    """Passers that earn a full multi-agent run, with every reason kept.

    Missing catalyst dates and missing prior snapshots do not raise.
    A ticker that qualifies more than once appears once, with all tags.

    When any passer carries a Valuation v2 result, DCF names promote only
    on Buy, Accumulate, or a Hold within 5pp of the Accumulate margin of
    safety. Those names are reported on the ``DCF v2`` tab. Non-DCF names
    keep this function's previous per-tab ranking and are reported together
    on the ``Non-DCF`` tab.
    """
    if v2_gate_active(passed):
        return _select_tier2_v2(
            passed,
            config=config,
            prior=prior,
            catalysts=catalysts,
            as_of=as_of,
            top_n=top_n,
        )
    return _select_tier2_ranked(
        passed,
        config=config,
        prior=prior,
        catalysts=catalysts,
        as_of=as_of,
        top_n=top_n,
    )


def _select_tier2_ranked(
    passed: list[ScreenRow],
    *,
    config: dict | None = None,
    prior: dict[str, dict] | None = None,
    catalysts: list[dict] | None = None,
    as_of: date | str | None = None,
    top_n: int | None = None,
) -> list[dict[str, Any]]:
    """Legacy promotion: top passers per tab, plus materiality and catalysts."""
    limit = tier2_top_n(config) if top_n is None else max(0, int(top_n))
    block = _pipeline(config)
    window = int(block.get("catalyst_window_days", 30))
    day = _parse_day(as_of) or date.today()
    prior = {str(key).upper(): value for key, value in (prior or {}).items() if isinstance(value, dict)}
    reasons: dict[str, list[str]] = {}
    rows = {row.ticker: row for row in passed if row.outcome == "pass"}

    for _tab, ordered in rank_passes_by_tab(passed):
        for row in ordered[:limit]:
            reasons.setdefault(row.ticker, []).append(PROMOTION_TOP_N)

    for row in rows.values():
        if _material_change(row, prior.get(row.ticker), block):
            reasons.setdefault(row.ticker, []).append(PROMOTION_MATERIALITY)
        if _upcoming_catalyst(row, catalysts, day, window):
            reasons.setdefault(row.ticker, []).append(PROMOTION_CATALYST)

    promoted = []
    for ticker in sorted(reasons):
        row = rows[ticker]
        promoted.append({
            "ticker": ticker,
            "tab": universe_tab(row),
            "sector": row.sector or "industrial",
            "score": sector_rank_score(row),
            "reasons": list(dict.fromkeys(reasons[ticker])),
        })
    return promoted


def _select_tier2_v2(
    passed: list[ScreenRow],
    *,
    config: dict | None = None,
    prior: dict[str, dict] | None = None,
    catalysts: list[dict] | None = None,
    as_of: date | str | None = None,
    top_n: int | None = None,
) -> list[dict[str, Any]]:
    """DCF names by the v2 rating gate; non-DCF names on the legacy ranking."""
    from tradingagents.research.valuation_v2 import tier2_v2_qualifies

    dcf_rows: list[ScreenRow] = []
    non_dcf_rows: list[ScreenRow] = []
    for row in passed:
        if row.outcome != "pass":
            continue
        if is_non_dcf_row(row):
            non_dcf_rows.append(row)
        else:
            dcf_rows.append(row)

    promoted: list[dict[str, Any]] = []
    for row in dcf_rows:
        payload = v2_payload(row) or {}
        if not tier2_v2_qualifies(payload):
            continue
        mos = payload.get("margin_of_safety")
        promoted.append({
            "ticker": row.ticker,
            "tab": DCF_V2_TAB,
            "lane": "dcf",
            "universe_tab": universe_tab(row),
            "sector": row.sector or "industrial",
            "score": sector_rank_score(row),
            "reasons": [PROMOTION_V2_GATE],
            "rating": payload.get("rating"),
            "margin_of_safety": mos if isinstance(mos, (int, float)) and not isinstance(mos, bool) else None,
            "valuation_status": payload.get("status"),
        })

    legacy = _select_tier2_ranked(
        non_dcf_rows,
        config=config,
        prior=prior,
        catalysts=catalysts,
        as_of=as_of,
        top_n=top_n,
    )
    for item in legacy:
        item["universe_tab"] = item.get("tab")
        item["tab"] = NON_DCF_TAB
        item["lane"] = "non_dcf"
    promoted.extend(legacy)
    promoted.sort(key=lambda item: (str(item.get("lane")), str(item.get("ticker"))))
    return promoted


def universe_tab(row: ScreenRow) -> str:
    """Universe ``tab`` when the screen stored it, otherwise the screen sector."""
    tab = str((row.extra or {}).get("universe_tab") or "").strip()
    return tab or (row.sector or "industrial")


def family_percentile(
    score: float | None,
    family_scores: list[float],
    *,
    higher_is_better: bool,
) -> float:
    """Average-rank percentile of ``score`` inside one scoring family.

    Formula, with ``n`` scored members of the family:

    * ``n == 0`` or ``score`` is missing: ``0.0`` (ranks last).
    * ``n == 1``: ``0.5``.
    * Otherwise sort the family best-first (higher score first when
      ``higher_is_better``, else lower score first). Tied scores share the
      average of the 1-based ranks they occupy. Percentile =
      ``(n - average_rank) / (n - 1)``, so the unique best is ``1.0``, the
      unique worst is ``0.0``, and an all-tied family is ``0.5``.

    Ties in the later tab sort break by ticker ascending.
    """
    scored = [float(value) for value in family_scores]
    n = len(scored)
    if score is None or n == 0:
        return 0.0
    if n == 1:
        return 0.5
    value = float(score)
    if higher_is_better:
        better = sum(1 for item in scored if item > value)
        tied = sum(1 for item in scored if item == value)
    else:
        better = sum(1 for item in scored if item < value)
        tied = sum(1 for item in scored if item == value)
    if tied <= 0:
        return 0.0
    average_rank = better + (tied + 1) / 2.0
    return (n - average_rank) / (n - 1)


def rank_passes_by_tab(rows: list[ScreenRow]) -> list[tuple[str, list[ScreenRow]]]:
    """Rank passing names inside each universe tab by family percentile.

    Rows with ``excluded_from_new_buy_ranking`` are dropped, matching
    ``rank_passes_by_sector``. Each remaining passer is converted to a
    percentile inside its scoring family (see :func:`family_percentile`):
    ``valuation_ratio`` is lower-is-better; yields, ``eps_growth``, and
    ``debt_quality_spread`` are higher-is-better. Tabs then sort by that
    percentile descending, ticker ascending. Mixed tabs such as Financials
    therefore compare a payments debt-quality spread with a bank multiple
    on a common 0–1 scale.
    """
    eligible: list[ScreenRow] = []
    for row in rows:
        if row.outcome != "pass":
            continue
        if (row.extra or {}).get("excluded_from_new_buy_ranking"):
            continue
        eligible.append(row)

    families: dict[str, list[float]] = {}
    for row in eligible:
        score = sector_rank_score(row)
        if score is None:
            continue
        families.setdefault(sector_rank_family(row), []).append(score)

    percentiles: dict[str, float] = {}
    for row in eligible:
        family = sector_rank_family(row)
        percentiles[row.ticker] = family_percentile(
            sector_rank_score(row),
            families.get(family) or [],
            higher_is_better=sector_rank_higher_is_better(family),
        )

    groups: dict[str, list[ScreenRow]] = {}
    for row in eligible:
        groups.setdefault(universe_tab(row), []).append(row)
    ranked = []
    for tab in sorted(groups):
        ordered = sorted(
            groups[tab],
            key=lambda row: (-percentiles.get(row.ticker, 0.0), row.ticker),
        )
        ranked.append((tab, ordered))
    return ranked


def _material_change(row: ScreenRow, previous: dict | None, block: dict) -> bool:
    if not previous:
        return False
    if str(previous.get("outcome") or "") != "pass":
        return True
    score = sector_rank_score(row)
    prior_score = _num(previous.get("score"))
    delta = _num(block.get("materiality_score_delta"))
    if (
        score is not None
        and prior_score is not None
        and delta is not None
        and abs(score - prior_score) >= delta
    ):
        return True
    pairs = (
        ("roic", row.roic, "materiality_roic_delta"),
        ("fcf_yield", row.fcf_yield, "materiality_fcf_delta"),
        ("net_debt_to_ebitda", row.net_debt_to_ebitda, "materiality_leverage_delta"),
    )
    for key, current, threshold_key in pairs:
        old = _num(previous.get(key))
        new = _num(current)
        threshold = _num(block.get(threshold_key))
        if old is not None and new is not None and threshold is not None and abs(new - old) >= threshold:
            return True
    old_filing = str(previous.get("filing_period") or "")
    new_filing = str((row.extra or {}).get("filing_period") or "")
    if old_filing and new_filing and old_filing != new_filing:
        return True
    old_price = _num(previous.get("price"))
    new_price = _num((row.extra or {}).get("price") or (row.extra or {}).get("prior_close"))
    move = _num(block.get("materiality_price_pct"))
    return bool(
        old_price not in (None, 0)
        and new_price is not None
        and move is not None
        and abs(new_price - old_price) / abs(float(old_price)) >= move
    )


def _upcoming_catalyst(
    row: ScreenRow,
    catalysts: list[dict] | None,
    as_of: date,
    window_days: int,
) -> bool:
    dates: list[date] = []
    extra = row.extra or {}
    for key in ("event_date", "earnings_date", "catalyst_date"):
        parsed = _parse_day(extra.get(key))
        if parsed:
            dates.append(parsed)
    for item in catalysts or []:
        if str(item.get("ticker") or "").upper() != row.ticker:
            continue
        parsed = _parse_day(item.get("event_date") or item.get("date"))
        if parsed:
            dates.append(parsed)
    for event_day in dates:
        gap = (event_day - as_of).days
        if 0 <= gap <= window_days:
            return True
    return False


def triage_memo(row: ScreenRow, *, model: str) -> dict[str, Any]:
    """Compact structured memo. The caller supplies the model text separately."""
    return {
        "ticker": row.ticker,
        "sector": row.sector or "industrial",
        "model": model,
        "tier": 1,
        "verdict": "watch",
        "decision": "keep",
        "reason": "",
        "red_flag_type": None,
        "thesis": "",
        "key_risk": "",
        "catalyst_note": "",
        "score": sector_rank_score(row),
        "roic": row.roic,
        "fcf_yield": row.fcf_yield,
        "net_debt_to_ebitda": row.net_debt_to_ebitda,
    }


def _coerce_flash_payload(produced: Any) -> dict[str, Any]:
    if produced is None:
        return {}
    if isinstance(produced, dict):
        return dict(produced)
    if isinstance(produced, str):
        text = produced.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"reason": text}
        return dict(parsed) if isinstance(parsed, dict) else {"reason": text}
    return {}


def tier1_triage_prompt(
    row: ScreenRow,
    *,
    evidence: Mapping[str, Any] | None = None,
    as_of: date | str | None = None,
) -> str:
    """Flash instructions for one Tier 1 passer, including the dividend-cut rule."""
    packet = dict(evidence or {})
    extra = row.extra or {}
    for key in (
        "filings",
        "eight_ks",
        "recent_8k",
        "sec_filings",
        "dividend_cut_date",
        "dividend_date",
    ):
        if key not in packet and extra.get(key) is not None:
            packet[key] = extra[key]
    day = _parse_day(as_of)
    as_of_text = day.isoformat() if day else "the screen date"
    evidence_text = json.dumps(packet, default=str, sort_keys=True) if packet else "{}"
    flags = ", ".join(TIER1_RED_FLAGS)
    return (
        f"You are the Tier 1 red-flag filter for {row.ticker}. "
        f"Today is {as_of_text}. Drop the name only for one of these named "
        f"red flags: {flags}. Valuation, cyclicality, macro, and mild "
        "deceleration stay keep.\n"
        "dividend_cut: drop a genuine dividend cut or suspension. Do not drop "
        "a dividend reduction that is a reset within "
        f"{TIER1_DIVIDEND_CUT_SPINOFF_MONTHS} months of a spin-off, separation, "
        "or completed disposal. Qualifying evidence is an 8-K with Item 2.01 "
        "(completion of acquisition or disposition of assets) or an 8-K whose "
        "text announces or completes a spin-off or separation. Example: "
        "Honeywell's 2026-06-29 8-K followed by its August 2026 dividend reset "
        "is keep, not dividend_cut. A cut with no such 8-K, or a cut more than "
        f"{TIER1_DIVIDEND_CUT_SPINOFF_MONTHS} months after that 8-K, is drop.\n"
        "Return JSON with decision (keep or drop), red_flag_type, reason, "
        "and dividend_cut_date when a cut is cited.\n"
        f"Evidence packet: {evidence_text}"
    )


def _item_codes(raw: Any) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        parts = re.split(r"[,;/]| and ", raw)
    elif isinstance(raw, Iterable) and not isinstance(raw, (bytes, Mapping)):
        parts = [str(item) for item in raw]
    else:
        parts = [str(raw)]
    codes = set()
    for part in parts:
        text = part.strip().lower().replace("item", "").strip()
        if text:
            codes.add(text)
    return codes


def _filing_text(filing: Mapping[str, Any]) -> str:
    chunks = []
    for key in ("description", "title", "text", "summary", "headline", "items_text"):
        value = filing.get(key)
        if value:
            chunks.append(str(value))
    items = filing.get("items")
    if items:
        chunks.append(str(items))
    return " ".join(chunks).casefold()


def _is_spinoff_or_disposal_8k(filing: Mapping[str, Any]) -> bool:
    form = str(filing.get("form") or filing.get("filing_form") or "").strip().upper()
    if form and form not in {"8-K", "8-K/A"}:
        return False
    if not form:
        # Evidence packets sometimes omit the form and only list 8-K rows.
        form = "8-K"
    codes = _item_codes(filing.get("items") or filing.get("item") or filing.get("items_text"))
    if _SPINOFF_8K_ITEM in codes:
        return True
    text = _filing_text(filing)
    return any(word in text for word in _SPINOFF_8K_WORDS)


def _iter_filings(source: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(source, Mapping):
        nested = (
            source.get("filings")
            or source.get("eight_ks")
            or source.get("recent_8k")
            or source.get("sec_filings")
            or source.get("8-K")
            or source.get("8k")
        )
        if nested is not None and nested is not source:
            rows.extend(_iter_filings(nested))
        elif source.get("form") or source.get("date") or source.get("filed") or source.get("items"):
            rows.append(dict(source))
        return rows
    if isinstance(source, Iterable) and not isinstance(source, (str, bytes)):
        for item in source:
            if isinstance(item, Mapping):
                rows.append(dict(item))
            else:
                rows.extend(_iter_filings(item))
    return rows


def _filing_day(filing: Mapping[str, Any]) -> date | None:
    return _parse_day(
        filing.get("date")
        or filing.get("filed")
        or filing.get("filing_date")
        or filing.get("filed_date")
    )


def _dividend_cut_day(
    payload: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
    as_of: date | str | None,
) -> date | None:
    for source in (payload, evidence or {}):
        for key in ("dividend_cut_date", "dividend_date", "cut_date", "event_date"):
            parsed = _parse_day(source.get(key))
            if parsed:
                return parsed
    reason = str(payload.get("reason") or "")
    match = _DATE_IN_TEXT.search(reason)
    if match:
        parsed = _parse_day(match.group(1))
        if parsed:
            return parsed
    return _parse_day(as_of)


def dividend_cut_excused_by_spinoff(
    payload: Mapping[str, Any] | None,
    evidence: Mapping[str, Any] | None = None,
    *,
    as_of: date | str | None = None,
) -> bool:
    """True when a cited dividend cut falls within 6 months of a qualifying 8-K.

    The post-check runs only when structured 8-K dates (and items or spin-off
    text) are present. Missing evidence leaves the Flash decision unchanged.
    """
    payload = payload or {}
    packets: list[Any] = [payload]
    if evidence:
        packets.append(evidence)
        nested = evidence.get("evidence") if isinstance(evidence, Mapping) else None
        if nested:
            packets.append(nested)
    if isinstance(payload.get("evidence"), Mapping):
        packets.append(payload["evidence"])
    filings: list[dict[str, Any]] = []
    for packet in packets:
        filings.extend(_iter_filings(packet))
    qualifying = [
        filing
        for filing in filings
        if _filing_day(filing) is not None and _is_spinoff_or_disposal_8k(filing)
    ]
    if not qualifying:
        return False
    cut_day = _dividend_cut_day(payload, evidence if isinstance(evidence, Mapping) else None, as_of)
    if cut_day is None:
        return False
    for filing in qualifying:
        event_day = _filing_day(filing)
        if event_day is None:
            continue
        window_end = _add_months(event_day, TIER1_DIVIDEND_CUT_SPINOFF_MONTHS)
        if event_day <= cut_day <= window_end:
            return True
    return False


def normalize_tier1_triage(
    produced: Any,
    *,
    evidence: Mapping[str, Any] | None = None,
    as_of: date | str | None = None,
) -> dict[str, Any]:
    """Force a Flash payload onto ``keep`` / ``drop`` plus a named red flag.

    A drop is honoured only when ``red_flag_type`` is one of
    :data:`TIER1_RED_FLAGS`. Valuation, cyclicality, macro, mild
    deceleration, and any other concern stay ``keep``. A missing decision
    (legacy mock memos) is ``keep`` so dry-run and offline tests stay
    deterministic.

    A ``dividend_cut`` drop is reversed when structured 8-K evidence shows a
    spin-off, separation, or completed disposal within
    :data:`TIER1_DIVIDEND_CUT_SPINOFF_MONTHS` of the cut.
    """
    payload = _coerce_flash_payload(produced)
    raw_decision = str(payload.get("decision") or payload.get("verdict") or "").strip().casefold()
    red_flag = str(payload.get("red_flag_type") or "").strip().casefold() or None
    reason = str(payload.get("reason") or payload.get("key_risk") or "").strip()
    wants_drop = raw_decision == "drop"
    named = red_flag in _TIER1_RED_FLAG_SET
    if wants_drop and named:
        decision = "drop"
    else:
        decision = "keep"
        if wants_drop and not named:
            red_flag = None
    if (
        decision == "drop"
        and red_flag == "dividend_cut"
        and dividend_cut_excused_by_spinoff(payload, evidence, as_of=as_of)
    ):
        decision = "keep"
        red_flag = None
        note = (
            "dividend reset within "
            f"{TIER1_DIVIDEND_CUT_SPINOFF_MONTHS} months of a spin-off, "
            "separation, or completed disposal 8-K"
        )
        reason = f"{reason}; {note}" if reason else note
        payload["dividend_cut_spinoff_exception"] = True
    payload["decision"] = decision
    payload["reason"] = reason
    payload["red_flag_type"] = red_flag if decision == "drop" else None
    if decision == "drop":
        payload["verdict"] = "drop"
    elif payload.get("dividend_cut_spinoff_exception") or not payload.get("verdict"):
        payload["verdict"] = "watch"
    return payload


def tier1_keeps(memo: dict[str, Any] | None) -> bool:
    """True unless the normalized memo is a named-red-flag drop."""
    if not isinstance(memo, dict):
        return True
    return str(memo.get("decision") or "keep").strip().casefold() != "drop"


def persist_triage(memo: dict[str, Any], artifact_dir: str | Path) -> Path:
    path = Path(artifact_dir) / "tier1" / f"{memo['ticker']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(memo, default=str), encoding="utf-8")
    return path


def run_tiered_research(
    tickers: list[str] | None,
    provider,
    *,
    config: dict | None = None,
    as_of: str | None = None,
    flash_fn: Callable[[ScreenRow], dict] | None = None,
    tier2_fn: Callable[[dict], Any] | None = None,
    prior: dict[str, dict] | None = None,
    catalysts: list[dict] | None = None,
    artifact_dir: str | Path | None = None,
    top_n: int | None = None,
    sectors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Tier 0 screen, optional Tier 1 memos, and the Tier 2 promotion list.

    ``flash_fn`` is one call per passer. ``tier2_fn`` is not called here
    unless the caller passes it. Neither function is invoked for Tier 0.
    When ``flash_fn`` is omitted, every Tier 0 passer stays in the Tier 2
    pool (dry-run / offline). When it is supplied, only ``keep`` names
    reach :func:`select_tier2`.
    """
    screen: ScreenResult = run_numeric_screen(
        tickers, provider, config=config, as_of=as_of, sectors=sectors
    )
    limit = tier2_top_n(config) if top_n is None else max(0, int(top_n))
    model = flash_model_name(config)
    memos: list[dict] = []
    paths: list[str] = []
    drops: list[dict[str, Any]] = []
    kept: list[ScreenRow] = list(screen.passed)
    llm_calls = 0
    if flash_fn is not None:
        kept = []
        by_ticker = {row.ticker: row for row in screen.passed}
        for row in screen.passed:
            produced = normalize_tier1_triage(
                flash_fn(row) or {},
                evidence=row.extra or {},
                as_of=screen.as_of,
            )
            memo = {
                **triage_memo(row, model=model),
                **produced,
                "ticker": row.ticker,
                "model": model,
            }
            memos.append(memo)
            llm_calls += 1
            if artifact_dir is not None:
                paths.append(str(persist_triage(memo, artifact_dir)))
            if tier1_keeps(memo):
                kept.append(by_ticker[row.ticker])
            else:
                drop = {
                    "ticker": row.ticker,
                    "red_flag_type": memo.get("red_flag_type"),
                    "reason": memo.get("reason") or "",
                }
                drops.append(drop)
                logger.info(
                    "tier1 drop ticker=%s red_flag_type=%s reason=%s",
                    drop["ticker"],
                    drop["red_flag_type"],
                    drop["reason"],
                )
    promotions = select_tier2(
        kept,
        config=config,
        prior=prior,
        catalysts=catalysts,
        as_of=screen.as_of,
        top_n=limit,
    )
    if tier2_fn is not None:
        for item in promotions:
            tier2_fn(item)
    return {
        "tier0": {
            "llm_calls": 0,
            "counts": {
                "pass": len(screen.passed),
                "fail": len(screen.rejected),
                "review": len(screen.review),
                "data_gap": len(screen.data_gap),
                "excluded": len(screen.excluded),
                "not_investable": len(screen.not_investable),
                "manual_coverage": len(screen.manual_coverage),
            },
        },
        "tier1": {
            "llm_calls": llm_calls,
            "memos": memos,
            "paths": paths,
            "model": model,
            "drops": drops,
            "kept": [row.ticker for row in kept],
            "drop_count": len(drops),
            "keep_count": len(kept),
        },
        "tier2": {"top_n_per_sector": limit, "promoted": promotions},
        "screen": screen,
        "llm_calls": llm_calls,
    }
