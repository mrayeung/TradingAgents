"""Research-terminal endpoints.

These sit next to the existing desk routes. They call the deterministic
research modules (screen, batch rank, handoff, schedules, rejected-names
log). They do not start a background thread and they do not call an LLM.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from tradingagents.dataflows.config import get_config
from tradingagents.research.cadence import daily_code_reprice
from tradingagents.research.execution import run_handoff
from tradingagents.research.flags import terminal_mode
from tradingagents.research.pipeline import run_research_batch
from tradingagents.research.schedules import (
    due_schedules,
    run_daily_tier0,
    run_midweek_tier2_schedule,
    run_quarterly,
    run_weekly,
    run_weekly_research,
    schedule_definitions,
)
from tradingagents.research.thesis import ThesisBook
from tradingagents.research.universe import UniverseRow, append_universe_row, universe_path

router = APIRouter(tags=["research"])


class _ScreenBody(BaseModel):
    tickers: list[str]
    baskets: dict[str, str] = Field(default_factory=dict)
    metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    memos: dict[str, dict[str, Any]] = Field(default_factory=dict)
    correlation: dict[str, Any] | None = None
    as_of: str | None = None
    benchmark_prices: list[float] | None = None
    benchmark: str | None = None


class _HandoffBody(BaseModel):
    buy_list: list[dict[str, Any]]
    cash_target: float = 0.15
    catalysts: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    user_approved: bool = False
    send: bool = False


class _WeeklyBody(BaseModel):
    as_of: str
    positions: list[dict[str, Any]] = Field(default_factory=list)
    metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    catalysts: list[dict[str, Any]] = Field(default_factory=list)
    theses: list[dict[str, Any]] = Field(default_factory=list)


class _DailyBody(BaseModel):
    positions: list[dict[str, Any]] = Field(default_factory=list)
    metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    theses: list[dict[str, Any]] = Field(default_factory=list)


class _OneOffBody(BaseModel):
    ticker: str
    tab: str = ""
    cluster: str = ""
    status: str = "Candidate"
    basket: str = "1"
    metrics: dict[str, Any] = Field(default_factory=dict)
    memo: dict[str, Any] | None = None
    append: bool = False
    as_of: str | None = None


class _QuarterlyBody(BaseModel):
    tickers: list[str]
    metrics: dict[str, dict[str, Any]]
    existing_candidates: list[str] = Field(default_factory=list)
    baskets: dict[str, str] = Field(default_factory=dict)
    as_of: str | None = None


class _Tier0Body(BaseModel):
    tickers: list[str] = Field(default_factory=list)
    metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    baskets: dict[str, str] = Field(default_factory=dict)
    as_of: str | None = None


class _ResearchWeeklyBody(BaseModel):
    tickers: list[str]
    metrics: dict[str, dict[str, Any]]
    baskets: dict[str, str] = Field(default_factory=dict)
    as_of: str | None = None
    catalysts: list[dict[str, Any]] = Field(default_factory=list)
    prior: dict[str, dict[str, Any]] = Field(default_factory=dict)


class _MidweekBody(BaseModel):
    tickers: list[str]
    as_of: str
    filings: dict[str, Any] = Field(default_factory=dict)
    prior_filings: dict[str, Any] = Field(default_factory=dict)
    last_run: str | None = None
    prices: dict[str, float] = Field(default_factory=dict)
    prior_week_prices: dict[str, float] = Field(default_factory=dict)
    baskets: dict[str, str] = Field(default_factory=dict)
    statuses: dict[str, str] = Field(default_factory=dict)
    metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    catalysts: list[dict[str, Any]] = Field(default_factory=list)


def _provider_from(metrics: dict[str, dict[str, Any]]):
    folded = {key.upper(): value for key, value in metrics.items()}

    def provider(ticker: str) -> dict:
        if ticker.upper() not in folded:
            raise KeyError(ticker)
        return folded[ticker.upper()]

    return provider


@router.get("/research/flags")
def research_flags() -> dict:
    """Agent, loop, and Quant HMM switches the server is running with."""
    config = get_config()
    return {
        "terminal_mode": terminal_mode(config),
        "agents": config.get("agents", {}),
        "loops": config.get("loops", {}),
        "memory_feedback": config.get("memory_feedback", {}),
        "quant_hmm": config.get("quant_hmm", {}),
        "news_fold_in": config.get("news_fold_in", {}),
    }


@router.get("/research/schedules")
def research_schedules() -> dict:
    config = get_config()
    return {"schedules": schedule_definitions(config)}


@router.get("/research/schedules/due")
def research_schedules_due(on: str) -> dict:
    """``on`` is YYYY-MM-DD. On-demand is not clock-due."""
    config = get_config()
    try:
        from datetime import datetime

        day = datetime.strptime(on, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="on must be YYYY-MM-DD") from exc
    return {"on": on, "due": due_schedules(day, config)}


@router.post("/research/screen")
def research_screen(body: _ScreenBody) -> dict:
    """Numeric screen only. Metrics are the caller's EODHD (or fixture) rows."""
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required; the screen does not fetch inside the request")
    result = run_research_batch(
        body.tickers,
        _provider_from(body.metrics),
        baskets=body.baskets,
        config=get_config(),
        as_of=body.as_of,
        memos={},
        benchmark_prices=body.benchmark_prices,
        benchmark=body.benchmark,
    )
    return {"as_of": result["as_of"], "screen": result["screen"], "cash_overlay": result["cash_overlay"]}


@router.post("/research/batch")
def research_batch(body: _ScreenBody) -> dict:
    """Screen, fact-check supplied memos, and rank one batch."""
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required")
    return run_research_batch(
        body.tickers,
        _provider_from(body.metrics),
        baskets=body.baskets,
        config=get_config(),
        as_of=body.as_of,
        memos=body.memos,
        correlation=body.correlation,
        benchmark_prices=body.benchmark_prices,
        benchmark=body.benchmark,
    )


@router.post("/research/handoff")
def research_handoff(body: _HandoffBody) -> dict:
    return run_handoff(
        body.buy_list,
        cash_target=body.cash_target,
        catalysts=body.catalysts,
        user_approved=body.user_approved,
        send=body.send,
        config=get_config(),
    )


@router.post("/research/schedules/tier0")
def research_tier0(body: _Tier0Body) -> dict:
    """Daily Tier 0 numeric screen. No LLM."""
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required")
    result = run_daily_tier0(
        body.tickers or None,
        _provider_from(body.metrics),
        baskets=body.baskets,
        config=get_config(),
        as_of=body.as_of,
    )
    screen = result["screen"]
    return {
        "schedule": result["schedule"],
        "as_of": result["as_of"],
        "use_llm": False,
        "llm_calls": 0,
        "passed": [row.ticker for row in screen.passed],
        "rejected": [row.ticker for row in screen.rejected],
    }


@router.post("/research/schedules/research-weekly")
def research_weekly_full(body: _ResearchWeeklyBody) -> dict:
    """Monday weekly full Tier 0 → 1 → 2. Flash memos run only when the caller asks."""
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required")
    result = run_weekly_research(
        body.tickers,
        _provider_from(body.metrics),
        config=get_config(),
        as_of=body.as_of,
        catalysts=body.catalysts,
        prior=body.prior,
    )
    return {
        "schedule": result["schedule"],
        "tier0": result["tier0"],
        "tier1": {"llm_calls": result["tier1"]["llm_calls"], "model": result["tier1"]["model"]},
        "tier2": result["tier2"],
        "llm_calls": result["llm_calls"],
    }


@router.post("/research/schedules/midweek-tier2")
def research_midweek_tier2(body: _MidweekBody) -> dict:
    """Mid-week Tier 2 for triggered tickers only. Zero LLM calls when none fire."""
    return run_midweek_tier2_schedule(
        body.tickers,
        as_of=body.as_of,
        filings=body.filings,
        prior_filings=body.prior_filings,
        last_run=body.last_run,
        prices=body.prices,
        prior_week_prices=body.prior_week_prices,
        baskets=body.baskets,
        statuses=body.statuses,
        metrics=body.metrics,
        catalysts=body.catalysts,
        config=get_config(),
    )


@router.post("/research/schedules/daily")
def research_daily(body: _DailyBody) -> dict:
    """Code-only FCF reprice. No LLM."""
    book = ThesisBook()
    for thesis in body.theses:
        book.open_thesis(
            thesis["ticker"],
            thesis.get("kill_criteria") or [],
            thesis.get("opened_on") or "1970-01-01",
        )
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required")
    return daily_code_reprice(
        body.positions,
        _provider_from(body.metrics),
        config=get_config(),
        book=book,
        metrics_by_ticker=body.metrics,
    )


@router.post("/research/one-off")
def research_one_off(body: _OneOffBody) -> dict:
    """Screen one ad-hoc name. ``append`` writes it onto the master universe."""
    if not body.metrics:
        raise HTTPException(status_code=400, detail="metrics are required")
    config = get_config()
    row = UniverseRow(
        ticker=body.ticker.strip().upper(),
        tab=body.tab.strip(),
        cluster=body.cluster.strip() or "unclustered",
        status=body.status.strip() or "Candidate",
        basket=str(body.basket).strip() or "1",
    )
    appended = False
    if body.append:
        append_universe_row(universe_path(config), **row.as_dict())
        appended = True
    memo = dict(body.memo) if body.memo else {
        "ticker": row.ticker,
        "rating": "Hold",
        "text": "",
        "cluster": row.cluster,
        "tab": row.tab,
        "status": row.status,
        "basket": row.basket,
    }
    result = run_research_batch(
        [row.ticker],
        _provider_from({row.ticker: body.metrics}),
        universe_rows=[row],
        config=config,
        as_of=body.as_of,
        memos={row.ticker: memo},
    )
    pool = result["memos"] or result["fact_flagged"]
    return {
        "universe_row": row.as_dict(),
        "appended": appended,
        "as_of": result["as_of"],
        "screen": result["screen"],
        "buy_list": result["buy_list"],
        "fact_check": pool[0].get("fact_check") if pool else None,
    }


@router.post("/research/schedules/weekly")
def research_weekly(body: _WeeklyBody) -> dict:
    book = ThesisBook()
    for thesis in body.theses:
        book.open_thesis(
            thesis["ticker"],
            thesis.get("kill_criteria") or [],
            thesis.get("opened_on") or body.as_of,
            review_after_days=int(thesis.get("review_after_days", 365)),
        )
    return run_weekly(
        positions=body.positions,
        provider=_provider_from(body.metrics),
        book=book,
        metrics_by_ticker=body.metrics,
        catalysts=body.catalysts,
        as_of=body.as_of,
    )


@router.post("/research/schedules/quarterly")
def research_quarterly(body: _QuarterlyBody) -> dict:
    result = run_quarterly(
        body.tickers,
        _provider_from(body.metrics),
        existing_candidates=body.existing_candidates,
        baskets=body.baskets,
        config=get_config(),
        as_of=body.as_of,
    )
    screen = result["screen"]
    return {
        "schedule": result["schedule"],
        "as_of": result["as_of"],
        "new_candidates": result["new_candidates"],
        "passed": [row.ticker for row in screen.passed],
        "rejected": [
            {"ticker": row.ticker, "reason": "; ".join(row.reasons), "revisit_date": row.revisit_date}
            for row in screen.rejected
        ],
    }


@router.get("/research/thesis/rejected")
def research_rejected() -> dict:
    """Rejected-names log: ticker, reason, revisit date."""
    config = get_config()
    path = (config.get("thesis_tracker") or {}).get("rejected_log_path")
    book = ThesisBook(path)
    return {"rejections": book.rejections}
