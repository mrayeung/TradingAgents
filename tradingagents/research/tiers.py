"""Three-tier research lane.

Tier 0 is the deterministic numeric screen and makes no LLM call.
Tier 1 writes one Flash triage memo per passer.
Tier 2 names the passers promoted to the full multi-agent pipeline.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradingagents.llm_clients.agent_models import load_spec, spec_path
from tradingagents.research.numeric_screen import (
    ScreenResult,
    ScreenRow,
    run_numeric_screen,
    sector_rank_score,
)

PROMOTION_TOP_N = "top_n_sector"
PROMOTION_MATERIALITY = "materiality_change"
PROMOTION_CATALYST = "upcoming_catalyst"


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
    """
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


def universe_tab(row: ScreenRow) -> str:
    """Universe ``tab`` when the screen stored it, otherwise the screen sector."""
    tab = str((row.extra or {}).get("universe_tab") or "").strip()
    return tab or (row.sector or "industrial")


def rank_passes_by_tab(rows: list[ScreenRow]) -> list[tuple[str, list[ScreenRow]]]:
    """Rank passing names inside each universe tab. Higher score first.

    A tab whose passers are all financials ranks on the bank multiple,
    where a lower score is cheaper.
    """
    groups: dict[str, list[ScreenRow]] = {}
    for row in rows:
        if row.outcome != "pass":
            continue
        groups.setdefault(universe_tab(row), []).append(row)
    ranked = []
    for tab in sorted(groups):
        pool = groups[tab]
        financials = bool(pool) and all((row.sector or "") == "financials" for row in pool)
        if financials:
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
        "thesis": "",
        "key_risk": "",
        "catalyst_note": "",
        "score": sector_rank_score(row),
        "roic": row.roic,
        "fcf_yield": row.fcf_yield,
        "net_debt_to_ebitda": row.net_debt_to_ebitda,
    }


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
    """
    screen: ScreenResult = run_numeric_screen(
        tickers, provider, config=config, as_of=as_of, sectors=sectors
    )
    limit = tier2_top_n(config) if top_n is None else max(0, int(top_n))
    promotions = select_tier2(
        screen.passed,
        config=config,
        prior=prior,
        catalysts=catalysts,
        as_of=screen.as_of,
        top_n=limit,
    )
    model = flash_model_name(config)
    memos: list[dict] = []
    paths: list[str] = []
    llm_calls = 0
    if flash_fn is not None:
        for row in screen.passed:
            produced = flash_fn(row) or {}
            memo = {**triage_memo(row, model=model), **produced, "ticker": row.ticker, "model": model}
            memos.append(memo)
            llm_calls += 1
            if artifact_dir is not None:
                paths.append(str(persist_triage(memo, artifact_dir)))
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
        "tier1": {"llm_calls": llm_calls, "memos": memos, "paths": paths, "model": model},
        "tier2": {"top_n_per_sector": limit, "promoted": promotions},
        "screen": screen,
        "llm_calls": llm_calls,
    }
