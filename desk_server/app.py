"""FastAPI application exposing the engine to the macOS app over localhost.

Endpoints:
  GET  /health                 liveness + schema version (used by the Docker healthcheck and the app)
  GET  /capabilities           provider/model/vendor surface (Settings UI source of truth)
  GET  /widgets.json           OpenBB Workspace widget catalogue (auto-discovered at registration)
  GET  /apps.json              OpenBB Workspace dashboard layout (tab/widget arrangement)
  GET  /journal[?ticker]       decisions journal parsed from the engine memory log
  GET  /reports[?ticker[&date]] list saved run documents, or return one full document
  GET  /search?q=              live ticker/company search (Yahoo Finance public search)
  GET  /prices?ticker=&days=   recent daily closes for the watchlist sparklines
  GET  /openrouter/models      live OpenRouter model catalog (Settings dropdown)
  POST /test                   model availability check (build client + ping)
  POST /test_fred              FRED API key connectivity check
  POST /runs                   start a run; body = resolved run-config JSON; -> {run_id}
  GET  /runs/{id}/events       SSE stream of the run's events (supports Last-Event-ID resume)
  POST /runs/{id}/cancel       request cancellation (checked between graph nodes)
  GET  /runs/{id}/state        terminal status snapshot

Portfolio Construction Endpoints:
  GET  /portfolio/signals      aggregate analyst signals across all saved reports
  GET  /portfolio/signals/flat flat analyst signals for OpenBB table widgets (analyst_verdicts inlined)
  POST /portfolio/construct    run Black-Litterman + mean-variance optimisation
  GET  /portfolio/weights      Black-Litterman optimised weights — GET alias for OpenBB table widgets
  GET  /portfolio/correlation  return-correlation matrix for a ticker set
  GET  /portfolio/sizing       Kelly-criterion position sizes with correlation penalty
  GET  /portfolio/benchmark    portfolio performance vs SPY / QQQ / DIA
  GET  /portfolio/benchmark/summary  flat metric rows for OpenBB table widgets
  GET  /portfolio/rebalance    rebalance trade list — GET alias for OpenBB table widgets
  POST /portfolio/rebalance    compute trade list from current holdings → target weights
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.middleware.base import BaseHTTPMiddleware

from desk_adapter.protocol import SCHEMA_VERSION
from desk_server.events import sse_format
from desk_server.research_routes import router as research_router
from desk_server.runner import RunHandle, run_blocking
from tradingagents.research.flags import apply_process_terminal_mode

app = FastAPI(title="TradingDesk engine", version="0.0.1")
app.include_router(research_router)
# TERMINAL_MODE=desk (or OASIS_TERMINAL_MODE) pins this process to the
# trading desk. The research default stays in place when the variable is unset.
apply_process_terminal_mode()

# Allow the local Next.js dev server (port 3000) and any production origin
# to reach the API.  Credentials are not sent, so allow_credentials=False is fine.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://pro.openbb.co",          # OpenBB Workspace custom backend
        "https://openbb.co",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Chrome 104+ Private Network Access: HTTPS origins (pro.openbb.co) require
# Access-Control-Allow-Private-Network: true in CORS preflight responses before
# they are permitted to reach http://localhost endpoints.
class _PrivateNetworkAccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

app.add_middleware(_PrivateNetworkAccessMiddleware)

_runs: dict[str, RunHandle] = {}

# S&P 500 Valuation Scorecard — 7-day in-memory cache
_scorecard_cache: dict = {"data": None, "ts": 0.0}
_SCORECARD_TTL = 7 * 24 * 3600  # 7 days

# Macro Risk & Event Dashboard — 1-hour cache
_dashboard_cache: dict = {"data": None, "ts": 0.0}
_DASHBOARD_TTL = 3600  # 1 hour

_WATCHLIST: list[str] = ["NVDA", "TSLA", "AVGO", "MU", "TLN"]
_DEFAULT_STRATEGIES: dict[str, str] = {
    "NVDA": "PMCC",
    "TSLA": "Iron Condor",
    "AVGO": "PMCC",
    "MU": "Cash-Secured Put",
    "TLN": "Wheel (Short Put)",
}

# Runs execute on a dedicated single-worker pool, NOT the event loop's default
# executor. This (a) serializes runs so two concurrent runs never race on the
# shared ``os.environ`` provider keys, and (b) keeps multi-minute runs off the
# default pool that the short /search, /prices, /test endpoints use via
# ``asyncio.to_thread`` — so the UI stays responsive while a run is in flight.
# (A queued run sits at "warming" until the active one finishes.)
_RUN_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desk-run")

# Evict a finished run from ``_runs`` this long after it completes, so an SSE
# client still has time to drain the tail but the per-run buffer (full report
# markdown + tool output) doesn't accumulate for the container's lifetime.
_RUN_RETENTION_S = 4 * 3600  # 4 hours — matches the localStorage TTL in the frontend


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "schema_version": SCHEMA_VERSION, "runs": len(_runs)}


@app.get("/capabilities")
async def capabilities() -> JSONResponse:
    # Imported lazily so /health stays cheap and import errors surface per-call.
    from desk_adapter.introspect import build_capabilities

    return JSONResponse(build_capabilities())


@app.get("/widgets.json")
async def openbb_widgets() -> JSONResponse:
    """OpenBB Workspace widget catalogue — auto-discovered at backend registration."""
    import json as _json
    from pathlib import Path
    cfg_path = Path(__file__).parent / "widgets.json"
    if not cfg_path.exists():
        raise HTTPException(status_code=404, detail="widgets.json not found")
    return JSONResponse(_json.loads(cfg_path.read_text(encoding="utf-8")))


@app.get("/apps.json")
async def openbb_apps() -> JSONResponse:
    """OpenBB Workspace dashboard layout — tab/widget arrangement."""
    import json as _json
    from pathlib import Path
    cfg_path = Path(__file__).parent / "apps.json"
    if not cfg_path.exists():
        raise HTTPException(status_code=404, detail="apps.json not found")
    return JSONResponse(_json.loads(cfg_path.read_text(encoding="utf-8")))


@app.get("/journal")
async def journal(ticker: str | None = None) -> dict:
    """The decisions journal: parsed entries from the engine's memory log.

    Each entry has date, ticker, rating, pending, raw, alpha, holding, decision,
    reflection. Pending entries (raw/alpha None) resolve on a later same-ticker
    run. Powers the app's Ticker Desk journal and watchlist.
    """
    from tradingagents.agents.utils.memory import TradingMemoryLog
    from tradingagents.default_config import DEFAULT_CONFIG

    entries = TradingMemoryLog(DEFAULT_CONFIG).load_entries()
    if ticker:
        entries = [e for e in entries if str(e.get("ticker", "")).upper() == ticker.upper()]
    entries.sort(key=lambda e: e.get("date", ""), reverse=True)
    return {"entries": entries}


@app.get("/reports")
async def reports(ticker: str | None = None, date: str | None = None) -> dict:
    """Saved run documents (the per-run full_states_log JSON).

    With ``ticker`` + ``date``: returns that run's full document (7 report
    sections + bull/bear and 3-way risk transcripts + final decision). With only
    ``ticker`` (or nothing): lists available runs as {ticker, date, rating}.
    """
    import json as _json
    from pathlib import Path

    from tradingagents.agents.utils.rating import parse_rating
    from tradingagents.dataflows.utils import safe_ticker_component
    from tradingagents.default_config import DEFAULT_CONFIG

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    if ticker and date:
        path = results_dir / safe_ticker_component(ticker) / "TradingAgentsStrategy_logs" / f"full_states_log_{date}.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail="report not found")
        return _json.loads(path.read_text(encoding="utf-8"))

    out = []
    for path in results_dir.glob("*/TradingAgentsStrategy_logs/full_states_log_*.json"):
        folder = path.parent.parent.name
        if ticker and folder.upper() != safe_ticker_component(ticker).upper():
            continue
        run_date = path.stem.replace("full_states_log_", "")
        rating = ""
        with contextlib.suppress(Exception):
            rating = parse_rating(_json.loads(path.read_text(encoding="utf-8")).get("final_trade_decision", ""))
        out.append({"ticker": folder, "date": run_date, "rating": rating})
    out.sort(key=lambda r: r["date"], reverse=True)
    return {"reports": out}


@app.get("/search")
async def search(q: str = "") -> dict:
    """Live ticker/company search via Yahoo Finance's public search endpoint.

    Powers the app's top-bar command search: real symbols + company names, so
    the user can find and add any listed instrument (no key needed). Returns
    ``{results: [{symbol, name, exchange, type}]}`` ordered by Yahoo relevance.
    """
    import json as _json
    import urllib.parse
    import urllib.request

    query = (q or "").strip()
    if not query:
        return {"results": []}

    def _fetch():
        params = urllib.parse.urlencode({"q": query, "quotesCount": 10, "newsCount": 0})
        url = f"https://query2.finance.yahoo.com/v1/finance/search?{params}"
        # Yahoo rejects the default urllib UA; present a browser-like one.
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh) TradingDesk"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = _json.loads(resp.read())
        out = []
        for quote in payload.get("quotes", []):
            symbol = quote.get("symbol")
            if not symbol:
                continue
            out.append(
                {
                    "symbol": symbol,
                    "name": quote.get("shortname") or quote.get("longname") or quote.get("name") or "",
                    "exchange": quote.get("exchDisp") or quote.get("exchange") or "",
                    "type": quote.get("typeDisp") or quote.get("quoteType") or "",
                }
            )
        return out

    try:
        return {"results": await asyncio.to_thread(_fetch)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"search failed: {exc}") from exc


@app.get("/prices")
async def prices(ticker: str = "", days: int = 30) -> dict:
    """Recent daily closing prices for a symbol (watchlist sparklines).

    Uses yfinance (already a dependency); returns ``{points: [close, ...]}``
    oldest→newest. Best-effort: an unknown/illiquid symbol just yields an empty
    list (200), so the row simply shows no sparkline. No key needed.
    """
    symbol = (ticker or "").strip()
    if not symbol:
        return {"points": []}

    def _fetch():
        import yfinance as yf

        hist = yf.Ticker(symbol).history(period=f"{max(days, 5)}d")
        return [float(c) for c in hist["Close"].dropna().tolist()]

    try:
        return {"points": await asyncio.to_thread(_fetch)}
    except Exception:  # noqa: BLE001
        return {"points": []}


@app.get("/openrouter/models")
async def openrouter_models() -> dict:
    """Live OpenRouter model catalog (public endpoint, no key needed)."""
    import json as _json
    import urllib.request

    def _fetch():
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models", headers={"User-Agent": "TradingDesk"}
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = _json.loads(resp.read())
        out = []
        for m in payload.get("data", []):
            mid = m.get("id")
            if mid:
                out.append({"label": m.get("name") or mid, "model_id": mid})
        out.sort(key=lambda x: x["model_id"])
        return out

    try:
        return {"models": await asyncio.to_thread(_fetch)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"could not fetch OpenRouter models: {exc}") from exc


@app.post("/test")
async def test_model(request: Request) -> dict:
    """Quick availability check: build the LLM client and make a tiny call.

    Body: {llm_provider, model, backend_url?, keys?}. Returns {ok} or {ok:false, error}.
    """
    body = await request.json()
    provider = body.get("llm_provider", "")
    model = body.get("model", "")
    base_url = body.get("backend_url")
    keys = {k: v for k, v in (body.get("keys") or {}).items() if v}

    def _ping():
        from tradingagents.llm_clients import create_llm_client

        # Inject the supplied keys only for this check, then restore them — so a
        # /test never leaves a key in the process env for a later run/test.
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ.update(keys)
            client = create_llm_client(provider=provider, model=model, base_url=base_url)
            client.get_llm().invoke("Reply with: OK")
            return True
        finally:
            for k, prior in saved.items():
                if prior is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prior

    try:
        await asyncio.to_thread(_ping)
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}


@app.post("/test_fred")
async def test_fred(request: Request) -> dict:
    """Validate a FRED API key by making one minimal FRED API call."""
    body = await request.json()
    key = body.get("key", "")

    def _ping():
        import json as _json
        import urllib.parse
        import urllib.request

        query = urllib.parse.urlencode({"series_id": "GDP", "api_key": key, "file_type": "json"})
        url = f"https://api.stlouisfed.org/fred/series?{query}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            _json.loads(resp.read())
        return True

    if not key:
        return {"ok": False, "error": "no key"}
    try:
        await asyncio.to_thread(_ping)
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


@app.post("/runs")
async def create_run(request: Request) -> dict:
    cfg = await request.json()
    if not cfg.get("ticker") or not cfg.get("trade_date"):
        raise HTTPException(status_code=400, detail="ticker and trade_date are required")
    run_id = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    handle = RunHandle(run_id, loop)
    _runs[run_id] = handle
    task = loop.run_in_executor(_RUN_EXECUTOR, run_blocking, handle, cfg)
    # Drop the run from _runs a while after it finishes. The done-callback runs
    # on the loop thread, so scheduling call_later from it is thread-safe.
    task.add_done_callback(lambda _t: loop.call_later(_RUN_RETENTION_S, _runs.pop, run_id, None))
    return {"run_id": run_id, "schema_version": SCHEMA_VERSION}


@app.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict:
    handle = _runs.get(run_id)
    if handle is None:
        raise HTTPException(status_code=404, detail="unknown run")
    handle.cancelled = True
    return {"cancelled": True}


@app.get("/runs/{run_id}/state")
async def run_state(run_id: str) -> dict:
    handle = _runs.get(run_id)
    if handle is None:
        # Return a terminal "error" state instead of 404 so the browser
        # stops polling for run IDs that belong to a previous container
        # instance (e.g. after a Docker rebuild wipes the in-memory _runs dict).
        return {
            "run_id": run_id,
            "status": "error",
            "done": True,
            "error_message": "Run not found — server may have restarted. Please dismiss and start a new run.",
        }
    return {
        "run_id": run_id,
        "status": handle.status,
        "done": handle.done,
        "events": handle.seq,
        "error_message": handle.error_message,
    }


@app.get("/runs/{run_id}/events")
async def run_events(run_id: str, request: Request) -> StreamingResponse:
    handle = _runs.get(run_id)
    if handle is None:
        raise HTTPException(status_code=404, detail="unknown run")

    last = request.headers.get("Last-Event-ID")
    start_idx = int(last) if last and last.isdigit() else 0

    async def gen():
        idx = start_idx
        while True:
            handle.updated.clear()
            while idx < len(handle.events):
                yield sse_format(handle.events[idx])
                idx += 1
            if handle.done and idx >= len(handle.events):
                break
            if await request.is_disconnected():
                break
            try:
                await asyncio.wait_for(handle.updated.wait(), timeout=15)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


# ─────────────────────────────────────────────────────────────────────────────
# Portfolio Construction Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/portfolio/signals")
async def portfolio_signals() -> dict:
    """Aggregate analyst conviction signals from all saved run reports.

    Returns one signal per ticker (most-recent run). Each entry includes:
    rating, conviction score, expected_return, win_prob, per-analyst verdicts,
    report age_days, and a stale flag (age > 14 days).
    """
    from pathlib import Path
    from dataclasses import asdict
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.portfolio.signals import aggregate_signals

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    def _run():
        rows = aggregate_signals(results_dir)
        out = []
        for r in rows:
            d = asdict(r)
            d["analyst_verdicts"] = asdict(r.analyst_verdicts)
            out.append(d)
        return out

    try:
        rows = await asyncio.to_thread(_run)
        return {"signals": rows}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/signals/flat")
async def portfolio_signals_flat() -> dict:
    """Flat analyst signals for OpenBB table widgets — analyst_verdicts inlined."""
    from pathlib import Path
    from dataclasses import asdict
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.portfolio.signals import aggregate_signals

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    def _run():
        rows = aggregate_signals(results_dir)
        out = []
        for r in rows:
            d = asdict(r)
            v = d.pop("analyst_verdicts", {})
            d.update(v)   # flatten: market, sentiment, news, fundamentals, valuation, market_technician, quantitative
            d.pop("report_path", None)   # internal path, not useful in OpenBB
            out.append(d)
        return out

    try:
        rows = await asyncio.to_thread(_run)
        return {"signals": rows}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/portfolio/construct")
async def portfolio_construct(request: Request) -> dict:
    """Run Black-Litterman + constrained mean-variance optimisation.

    Body JSON:
      tickers:       list[str]   — symbols to include
      risk_aversion: float       — δ (default 2.5)
      max_position:  float       — per-ticker cap (default 0.40)
      min_position:  float       — per-ticker floor (default 0.02)
      lookback_days: int         — history for covariance (default 90)
    """
    import yfinance as yf
    import pandas as pd
    from pathlib import Path
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.portfolio.signals import aggregate_signals
    from tradingagents.portfolio.black_litterman import compute_bl_returns
    from tradingagents.portfolio.optimizer import optimize_portfolio

    body = await request.json()
    tickers: list[str] = [t.upper() for t in (body.get("tickers") or [])]
    if not tickers:
        raise HTTPException(status_code=400, detail="tickers list is required")

    risk_aversion: float = float(body.get("risk_aversion", 2.5))
    max_position: float  = float(body.get("max_position", 0.40))
    min_position: float  = float(body.get("min_position", 0.02))
    lookback_days: int   = int(body.get("lookback_days", 90))

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    def _run():
        import math

        # ── Fetch price history ──────────────────────────────────────────────
        raw = yf.download(tickers, period=f"{lookback_days}d", auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            prices_df = raw["Close"] if "Close" in raw.columns.get_level_values(0) else raw
        else:
            # Single-ticker download: raw has columns [Close, High, Low, …]; keep only Close
            prices_df = raw[["Close"]] if "Close" in raw.columns else raw
            prices_df.columns = [tickers[0]]

        # ── Validate: detect tickers with no usable price data ──────────────
        invalid: list[str] = []
        valid: list[str] = []
        for t in tickers:
            col = prices_df[t] if t in prices_df.columns else pd.Series(dtype=float)
            if col.dropna().empty:
                invalid.append(t)
            else:
                valid.append(t)

        if invalid and not valid:
            # Every single ticker was unrecognised — raise a proper 422
            raise HTTPException(
                status_code=422,
                detail=f"No price data found for: {', '.join(invalid)}. "
                       "Check that you entered valid US equity tickers (e.g. AAPL, MSFT, NVDA).",
            )

        if invalid:
            # Some tickers bad, some good — drop the bad ones and continue
            prices_df = prices_df[valid]

        # ── Load analyst signals ─────────────────────────────────────────────
        signal_rows = aggregate_signals(results_dir)

        # ── Black-Litterman posterior returns ────────────────────────────────
        bl_returns = compute_bl_returns(valid, prices_df, signal_rows, risk_aversion)

        # ── Optimise ─────────────────────────────────────────────────────────
        result = optimize_portfolio(
            valid, prices_df, bl_returns, risk_aversion, max_position, min_position
        )
        result["bl_returns"] = bl_returns

        # ── Sanitise any NaN/inf that scipy or numpy may have produced ───────
        for key in ("expected_return", "volatility", "sharpe"):
            v = result.get(key)
            if v is None or (isinstance(v, float) and not math.isfinite(v)):
                result[key] = None

        if invalid:
            result["invalid_tickers"] = invalid

        return result

    try:
        result = await asyncio.to_thread(_run)
        return result
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/weights")
async def portfolio_weights(
    tickers: str = "",
    risk_aversion: float = 2.5,
    max_position: float = 0.40,
    min_position: float = 0.02,
    lookback_days: int = 90,
) -> dict:
    """Black-Litterman optimised weights — GET alias for OpenBB table widgets.

    Query params:
      tickers:       comma-separated ticker list (e.g. AAPL,MSFT,NVDA)
      risk_aversion: BL risk-aversion δ (default 2.5)
      max_position:  per-ticker weight cap (default 0.40)
      min_position:  per-ticker weight floor (default 0.02)
      lookback_days: price history for covariance (default 90)
    """
    import yfinance as yf
    import pandas as pd
    from pathlib import Path
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.portfolio.signals import aggregate_signals
    from tradingagents.portfolio.black_litterman import compute_bl_returns
    from tradingagents.portfolio.optimizer import optimize_portfolio

    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers query param is required (comma-separated)")

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    def _run():
        signal_rows = aggregate_signals(results_dir)
        signal_map = {r.ticker: r for r in signal_rows}

        raw = yf.download(ticker_list, period=f"{lookback_days}d", auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            prices_df = raw["Close"] if "Close" in raw.columns.get_level_values(0) else raw
        else:
            prices_df = raw[["Close"]] if "Close" in raw.columns else raw
            if len(ticker_list) == 1:
                prices_df.columns = [ticker_list[0]]

        valid = [t for t in ticker_list if t in prices_df.columns and not prices_df[t].dropna().empty]
        if not valid:
            raise ValueError(f"No price data found for: {', '.join(ticker_list)}")

        prices_df = prices_df[valid].dropna()
        returns_df = prices_df.pct_change().dropna()

        bl_views = {t: signal_map[t].expected_return for t in valid if t in signal_map}
        bl_returns = compute_bl_returns(returns_df, bl_views, delta=risk_aversion)
        result = optimize_portfolio(
            returns_df, bl_returns,
            max_position=max_position,
            min_position=min_position,
        )

        rows = [
            {
                "ticker": t,
                "weight": round(result["weights"].get(t, 0.0), 4),
                "bl_return": round(bl_returns.get(t, 0.0), 4),
            }
            for t in valid
        ]
        rows.sort(key=lambda r: -r["weight"])

        return {
            "weights": rows,
            "summary": {
                "expected_return": result.get("expected_return"),
                "volatility":      result.get("volatility"),
                "sharpe":          result.get("sharpe"),
            },
        }

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/correlation")
async def portfolio_correlation(tickers: str = "", days: int = 90) -> dict:
    """Return pairwise return-correlation matrix.

    Query params:
      tickers: comma-separated ticker list (e.g. AAPL,MSFT,GOOGL)
      days:    look-back window in trading days (default 90)
    """
    from tradingagents.portfolio.correlation import compute_correlation_matrix

    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers query param is required")

    def _run():
        return compute_correlation_matrix(ticker_list, days=days)

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/sizing")
async def portfolio_sizing(
    tickers: str = "",
    weights: str = "",
    days: int = 90,
) -> dict:
    """Kelly-criterion position sizes with correlation penalty.

    Query params:
      tickers: comma-separated tickers     (e.g. AAPL,MSFT,GOOGL)
      weights: comma-separated weights     (e.g. 0.4,0.35,0.25) — same order as tickers
      days:    correlation look-back days  (default 90)
    """
    from pathlib import Path
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.portfolio.signals import aggregate_signals
    from tradingagents.portfolio.correlation import compute_correlation_matrix
    from tradingagents.portfolio.sizing import compute_kelly_sizes

    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers query param is required")

    weight_vals = [float(w.strip()) for w in weights.split(",") if w.strip()]
    if len(weight_vals) != len(ticker_list):
        # Fall back to equal weights
        weight_vals = [1.0 / len(ticker_list)] * len(ticker_list)
    weight_map = dict(zip(ticker_list, weight_vals))

    results_dir = Path(DEFAULT_CONFIG["results_dir"])

    def _run():
        signal_rows = aggregate_signals(results_dir)
        corr_result = compute_correlation_matrix(ticker_list, days=days)
        positions = compute_kelly_sizes(signal_rows, weight_map, corr_result)
        return {"positions": positions}

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/benchmark")
async def portfolio_benchmark(
    tickers: str = "",
    weights: str = "",
    days: int = 90,
) -> dict:
    """Portfolio performance vs SPY / QQQ / DIA.

    Query params:
      tickers: comma-separated tickers (e.g. AAPL,MSFT,GOOGL)
      weights: comma-separated weights matching tickers order
      days:    look-back window (default 90)
    """
    from tradingagents.portfolio.benchmark import compute_benchmark_comparison

    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers query param is required")

    weight_vals = [float(w.strip()) for w in weights.split(",") if w.strip()]
    if len(weight_vals) != len(ticker_list):
        weight_vals = [1.0 / len(ticker_list)] * len(ticker_list)
    weight_map = dict(zip(ticker_list, weight_vals))

    def _run():
        return compute_benchmark_comparison(ticker_list, weight_map, days=days)

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/benchmark/summary")
async def portfolio_benchmark_summary(
    tickers: str = "",
    weights: str = "",
    days: int = 90,
) -> dict:
    """Benchmark summary as flat metric rows for OpenBB table widgets.

    Returns [{metric, portfolio, spy, qqq, dia}] rows.
    """
    from tradingagents.portfolio.benchmark import compute_benchmark_comparison

    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers query param is required")

    weight_vals = [float(w.strip()) for w in weights.split(",") if w.strip()]
    if len(weight_vals) != len(ticker_list):
        weight_vals = [1.0 / len(ticker_list)] * len(ticker_list)
    weight_map = dict(zip(ticker_list, weight_vals))

    def _run():
        result = compute_benchmark_comparison(ticker_list, weight_map, days=days)
        s = result.get("summary", {})
        rows = [
            {"metric": "Return",     "portfolio": s.get("portfolio_return"),   "spy": s.get("spy_return"),   "qqq": s.get("qqq_return"),   "dia": s.get("dia_return")},
            {"metric": "Volatility", "portfolio": s.get("portfolio_volatility"), "spy": None, "qqq": None, "dia": None},
            {"metric": "Sharpe vs SPY", "portfolio": s.get("sharpe_vs_spy"),  "spy": None, "qqq": None, "dia": None},
        ]
        return {"rows": rows}

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/portfolio/rebalance")
async def portfolio_rebalance_get(
    tickers: str = "",
    current_weights: str = "",
    target_weights: str = "",
    portfolio_value: float = 100_000,
) -> dict:
    """Rebalance trade list — GET alias for OpenBB table widgets.

    Query params:
      tickers:         comma-separated tickers (e.g. AAPL,MSFT,GOOGL)
      current_weights: comma-separated current weights matching tickers order (e.g. 0.5,0.3,0.2)
      target_weights:  comma-separated target weights matching tickers order  (e.g. 0.4,0.35,0.25)
      portfolio_value: total portfolio value in USD (default 100000)
    """
    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not ticker_list:
        raise HTTPException(status_code=400, detail="tickers is required")

    current_vals = [float(w.strip()) for w in current_weights.split(",") if w.strip()]
    target_vals  = [float(w.strip()) for w in target_weights.split(",") if w.strip()]

    if len(current_vals) != len(ticker_list):
        current_vals = [0.0] * len(ticker_list)
    if len(target_vals) != len(ticker_list):
        raise HTTPException(status_code=400, detail="target_weights length must match tickers")

    current = dict(zip(ticker_list, current_vals))
    target  = dict(zip(ticker_list, target_vals))

    all_tickers = sorted(set(current) | set(target))
    trades = []
    for ticker in all_tickers:
        current_w = current.get(ticker, 0.0)
        target_w  = target.get(ticker, 0.0)
        delta_w   = target_w - current_w
        dollar    = delta_w * portfolio_value
        if abs(dollar) < 1:
            continue
        trades.append({
            "ticker":         ticker,
            "action":         "BUY" if delta_w > 0 else "SELL",
            "current_weight": round(current_w, 4),
            "target_weight":  round(target_w, 4),
            "delta_weight":   round(delta_w, 4),
            "dollar_amount":  round(abs(dollar), 2),
        })

    trades.sort(key=lambda t: -abs(t["dollar_amount"]))
    return {"trades": trades, "portfolio_value": portfolio_value}


@app.post("/portfolio/rebalance")
async def portfolio_rebalance(request: Request) -> dict:
    """Compute the trade list needed to move from current holdings to target weights.

    Body JSON:
      current_holdings: {ticker: weight}   — current portfolio weights
      target_weights:   {ticker: weight}   — desired portfolio weights
      portfolio_value:  float              — total portfolio $ value (for $ amounts)
    """
    body = await request.json()
    current: dict[str, float] = {k.upper(): float(v) for k, v in (body.get("current_holdings") or {}).items()}
    target:  dict[str, float] = {k.upper(): float(v) for k, v in (body.get("target_weights") or {}).items()}
    portfolio_value: float = float(body.get("portfolio_value", 100_000))

    if not target:
        raise HTTPException(status_code=400, detail="target_weights is required")

    all_tickers = sorted(set(current) | set(target))
    trades = []
    for ticker in all_tickers:
        current_w = current.get(ticker, 0.0)
        target_w  = target.get(ticker, 0.0)
        delta_w   = target_w - current_w
        dollar    = delta_w * portfolio_value

        if abs(delta_w) < 0.001:    # ignore sub-0.1% changes
            continue

        trades.append({
            "ticker":       ticker,
            "action":       "BUY" if delta_w > 0 else "SELL",
            "delta_weight": round(delta_w, 4),
            "dollar_amount": round(abs(dollar), 2),
            "current_weight": round(current_w, 4),
            "target_weight":  round(target_w, 4),
        })

    trades.sort(key=lambda t: -abs(t["delta_weight"]))
    return {"trades": trades, "portfolio_value": portfolio_value}


# ── Options Action ─────────────────────────────────────────────────────────────

def _strike_step(price: float) -> float:
    if price < 25:   return 1.0
    if price < 100:  return 2.5
    if price < 500:  return 5.0
    return 10.0


def _round_strike(price: float, target: float) -> float:
    step = _strike_step(price)
    return max(step, round(target / step) * step)


def _bs_prob_otm(S: float, K: float, T: float, sigma: float) -> float:
    """Risk-neutral probability that the stock finishes above K (for calls)
    using simplified Black-Scholes d2 (risk-free rate assumed 0.05)."""
    import math
    r = 0.05
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    try:
        d2 = (math.log(S / K) + (r - 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
        # Standard normal CDF approximation (Abramowitz & Stegun)
        def _norm_cdf(x: float) -> float:
            a = 0.2316419
            b = [0.319381530, -0.356563782, 1.781477937, -1.821255978, 1.330274429]
            t = 1.0 / (1.0 + a * abs(x))
            poly = sum(b[i] * t ** (i + 1) for i in range(5))
            pdf = math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)
            cdf = 1.0 - pdf * poly
            return cdf if x >= 0 else 1.0 - cdf
        return _norm_cdf(d2)
    except Exception:
        return 0.0


def _generate_trade_ideas(
    ticker: str, price: float, atm_iv: float, rv30: float,
    dte: int, expiry: str, em: float
) -> list[dict]:
    """Return 3 structured trade ideas based on IV regime."""
    iv_rv = atm_iv / rv30 if rv30 > 0 else 1.0
    T = dte / 365

    if iv_rv >= 1.3:
        regime = "high"
    elif iv_rv <= 0.8:
        regime = "low"
    else:
        regime = "normal"

    step = _strike_step(price)

    # Anchor strikes
    atm   = _round_strike(price, price)
    c1    = _round_strike(price, price + em * 0.5)   # +½σ call
    c2    = _round_strike(price, price + em * 1.1)   # +1.1σ call (IC wing)
    c3    = _round_strike(price, price + em * 1.2)   # long wing for IC
    p1    = _round_strike(price, price - em * 0.5)   # −½σ put
    p2    = _round_strike(price, price - em * 1.1)   # −1.1σ put (IC wing)
    p3    = _round_strike(price, price - em * 1.2)   # long wing for IC

    em_pct = em / price
    prob_itm_c1 = _bs_prob_otm(price, c1, T, atm_iv)
    prob_itm_p1 = 1 - _bs_prob_otm(price, p1, T, atm_iv)

    if regime == "high":
        return [
            {
                "strategy": "Iron Condor",
                "direction": "neutral",
                "ivRegime": "High",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [
                    f"Sell {int(c2)}C  ·  Buy {int(c3)}C",
                    f"Sell {int(p2)}P  ·  Buy {int(p3)}P",
                ],
                "rationale": (
                    f"IV is {iv_rv:.1f}× realized vol — premium is expensive. "
                    f"Selling both wings beyond the ±{em_pct:.0%} expected move collects "
                    f"credit while keeping risk defined. Theta works for you each day."
                ),
                "probProfit": f"~{int((1 - em_pct * 2.2) * 100)}%",
                "maxProfit": "Net credit received",
                "maxLoss": f"${int(step)} per spread − credit",
            },
            {
                "strategy": "Cash-Secured Put",
                "direction": "bullish",
                "ivRegime": "High",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [f"Sell {int(p1)}P"],
                "rationale": (
                    f"Elevated IV inflates put premiums. Selling the {int(p1)}P "
                    f"(~{em_pct/2:.0%} below spot) gets paid to potentially buy {ticker} "
                    f"at a discount. ~{int(prob_itm_p1 * 100)}% chance of assignment."
                ),
                "probProfit": f"~{int((1 - prob_itm_p1) * 100)}%",
                "maxProfit": "Full premium collected",
                "maxLoss": f"${int(p1)} − premium (stock to zero)",
            },
            {
                "strategy": "Covered Call",
                "direction": "neutral / mildly bullish",
                "ivRegime": "High",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [f"Own 100 shares  ·  Sell {int(c1)}C"],
                "rationale": (
                    f"Selling the {int(c1)}C (~{em_pct/2:.0%} OTM) generates income "
                    f"against a long position. ~{int((1 - prob_itm_c1) * 100)}% chance "
                    f"the call expires worthless and you keep the full premium."
                ),
                "probProfit": f"~{int((1 - prob_itm_c1) * 100)}%",
                "maxProfit": f"Premium + gains to ${int(c1)}",
                "maxLoss": "Cost basis − premium (stock to zero)",
            },
        ]

    if regime == "low":
        # Debit / vol expansion strategies
        return [
            {
                "strategy": "Bull Call Spread",
                "direction": "bullish",
                "ivRegime": "Low",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [f"Buy {int(atm)}C  ·  Sell {int(c1 + step)}C"],
                "rationale": (
                    f"IV is cheap ({iv_rv:.1f}× RV) — buying is efficient. "
                    f"A bull spread captures upside to ${int(c1 + step)} at defined risk. "
                    f"Profits if {ticker} rallies more than {em_pct/2:.0%} by expiry."
                ),
                "probProfit": f"~{int(prob_itm_c1 * 100)}%",
                "maxProfit": f"${int(c1 + step - atm)} − debit paid",
                "maxLoss": "Net debit paid",
            },
            {
                "strategy": "Bear Put Spread",
                "direction": "bearish",
                "ivRegime": "Low",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [f"Buy {int(atm)}P  ·  Sell {int(p1 - step)}P"],
                "rationale": (
                    f"Cheap IV makes put spreads cost-effective. "
                    f"Profits if {ticker} falls more than {em_pct/2:.0%}. "
                    f"Defined risk with no exposure beyond the short strike."
                ),
                "probProfit": f"~{int(prob_itm_p1 * 100)}%",
                "maxProfit": f"${int(atm - (p1 - step))} − debit paid",
                "maxLoss": "Net debit paid",
            },
            {
                "strategy": "Long Straddle",
                "direction": "any direction",
                "ivRegime": "Low",
                "ivRvRatio": round(iv_rv, 2),
                "expiry": expiry,
                "dte": dte,
                "legs": [f"Buy {int(atm)}C  ·  Buy {int(atm)}P"],
                "rationale": (
                    f"IV is historically cheap vs realized moves. "
                    f"A straddle profits if {ticker} moves more than ±{em_pct:.0%} "
                    f"(the priced-in expected move). Good before binary catalysts."
                ),
                "probProfit": f"~40% (needs move > ±{em_pct:.0%})",
                "maxProfit": "Unlimited",
                "maxLoss": "Total premium paid",
            },
        ]

    # Normal IV
    return [
        {
            "strategy": "Bull Call Spread",
            "direction": "bullish",
            "ivRegime": "Normal",
            "ivRvRatio": round(iv_rv, 2),
            "expiry": expiry,
            "dte": dte,
            "legs": [f"Buy {int(atm)}C  ·  Sell {int(c1 + step)}C"],
            "rationale": (
                f"Defined-risk bullish position. Profits if {ticker} rises beyond "
                f"${int(atm)} by expiry. IV at normal levels means reasonable pricing."
            ),
            "probProfit": f"~{int(prob_itm_c1 * 100)}%",
            "maxProfit": f"${int(c1 + step - atm)} − debit",
            "maxLoss": "Net debit paid",
        },
        {
            "strategy": "Put Credit Spread",
            "direction": "neutral / bullish",
            "ivRegime": "Normal",
            "ivRvRatio": round(iv_rv, 2),
            "expiry": expiry,
            "dte": dte,
            "legs": [f"Sell {int(p1)}P  ·  Buy {int(p2)}P"],
            "rationale": (
                f"Collect premium by selling downside risk below the expected move. "
                f"~{int((1 - prob_itm_p1) * 100)}% probability the spread expires "
                f"worthless and you keep the full credit."
            ),
            "probProfit": f"~{int((1 - prob_itm_p1) * 100)}%",
            "maxProfit": "Net credit received",
            "maxLoss": f"${int(p1 - p2)} − credit",
        },
        {
            "strategy": "Short Strangle",
            "direction": "neutral",
            "ivRegime": "Normal",
            "ivRvRatio": round(iv_rv, 2),
            "expiry": expiry,
            "dte": dte,
            "legs": [f"Sell {int(c2)}C  ·  Sell {int(p2)}P"],
            "rationale": (
                f"Sell both tails beyond ±{em_pct:.0%} expected move. "
                f"Collects premium on both sides. Add protective wings to cap risk."
            ),
            "probProfit": f"~{int((1 - em_pct * 2) * 100)}%",
            "maxProfit": "Net credit received",
            "maxLoss": "Unlimited without wings — add long strangle for protection",
        },
    ]


def _options_for_ticker(ticker: str) -> dict:
    import math
    from datetime import datetime, date as dt_date
    import numpy as np
    import yfinance as yf

    t = yf.Ticker(ticker.upper())

    # Current price
    hist = t.history(period="5d")
    if hist.empty:
        raise ValueError(f"No price data for {ticker}")
    current_price = float(hist["Close"].iloc[-1])

    # 30-day realized volatility (annualized)
    hist_60 = t.history(period="90d")
    rets = hist_60["Close"].pct_change().dropna()
    rv30 = float(rets.iloc[-22:].std() * math.sqrt(252)) if len(rets) >= 5 else 0.20

    # Available expiries
    expiries = list(t.options or [])
    if not expiries:
        raise ValueError(f"{ticker} has no listed options")

    today = dt_date.today()
    expiry_data = []

    for expiry in expiries[:4]:  # process up to 4 nearest expiries
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
            dte = max((exp_date - today).days, 1)
            chain = t.option_chain(expiry)
            calls_df = chain.calls.copy()
            puts_df  = chain.puts.copy()

            # Fill NaN numeric cols
            for col in ["volume", "openInterest", "impliedVolatility", "bid", "ask", "lastPrice"]:
                for df in (calls_df, puts_df):
                    if col in df.columns:
                        df[col] = df[col].fillna(0)

            # ATM strike
            atm_idx = (calls_df["strike"] - current_price).abs().idxmin()
            atm_iv  = float(calls_df.loc[atm_idx, "impliedVolatility"])
            if atm_iv <= 0:
                atm_iv = rv30 or 0.20

            em = current_price * atm_iv * math.sqrt(dte / 365)

            # Put/call ratios
            call_vol = float(calls_df["volume"].sum())
            put_vol  = float(puts_df["volume"].sum())
            call_oi  = float(calls_df["openInterest"].sum())
            put_oi   = float(puts_df["openInterest"].sum())
            pcr_vol  = round(put_vol / call_vol, 3) if call_vol > 0 else None
            pcr_oi   = round(put_oi / call_oi, 3)  if call_oi  > 0 else None

            # Unusual activity: volume / OI > 2× or very high raw volume
            unusual = []
            for opt_type, df in [("CALL", calls_df), ("PUT", puts_df)]:
                for _, row in df.iterrows():
                    vol = float(row.get("volume", 0) or 0)
                    oi  = float(row.get("openInterest", 0) or 0)
                    iv  = float(row.get("impliedVolatility", 0) or 0)
                    bid = float(row.get("bid", 0) or 0)
                    ask = float(row.get("ask", 0) or 0)
                    ua  = vol / oi if oi > 0 else 0
                    if (ua >= 2.0 or vol >= 500) and vol > 0:
                        unusual.append({
                            "type": opt_type,
                            "strike": float(row["strike"]),
                            "expiry": expiry,
                            "iv": round(iv, 4),
                            "volume": int(vol),
                            "openInterest": int(oi),
                            "uaRatio": round(ua, 2),
                            "bid": round(bid, 2),
                            "ask": round(ask, 2),
                            "mid": round((bid + ask) / 2, 2),
                        })

            unusual.sort(key=lambda x: -x["volume"])

            # Compact chain (top 10 strikes around ATM for each side)
            atm_strike = float(calls_df.loc[atm_idx, "strike"])
            def _near_atm(df: "pd.DataFrame") -> list[dict]:
                near = df[(df["strike"] >= atm_strike * 0.85) & (df["strike"] <= atm_strike * 1.15)]
                return [
                    {
                        "strike": float(r["strike"]),
                        "bid": round(float(r.get("bid", 0) or 0), 2),
                        "ask": round(float(r.get("ask", 0) or 0), 2),
                        "mid": round((float(r.get("bid", 0) or 0) + float(r.get("ask", 0) or 0)) / 2, 2),
                        "iv": round(float(r.get("impliedVolatility", 0) or 0), 4),
                        "volume": int(float(r.get("volume", 0) or 0)),
                        "oi": int(float(r.get("openInterest", 0) or 0)),
                    }
                    for _, r in near.iterrows()
                ]

            entry = {
                "expiry": expiry,
                "dte": dte,
                "atmIV": round(atm_iv, 4),
                "atmIVPct": f"{atm_iv:.0%}",
                "expectedMove": round(em, 2),
                "expectedMovePct": round(em / current_price, 4),
                "pcrVolume": pcr_vol,
                "pcrOI": pcr_oi,
                "callVolume": int(call_vol),
                "putVolume": int(put_vol),
                "callOI": int(call_oi),
                "putOI": int(put_oi),
                "unusualActivity": unusual[:15],
                "calls": _near_atm(calls_df),
                "puts":  _near_atm(puts_df),
            }

            if not expiry_data:
                # Attach trade ideas only for the nearest expiry
                entry["tradeIdeas"] = _generate_trade_ideas(
                    ticker, current_price, atm_iv, rv30, dte, expiry, em
                )

            expiry_data.append(entry)

        except Exception as exc:  # noqa: BLE001
            expiry_data.append({"expiry": expiry, "error": str(exc)})

    iv_rv_ratio = 0.0
    if expiry_data and "atmIV" in expiry_data[0]:
        iv_rv_ratio = round(expiry_data[0]["atmIV"] / rv30, 2) if rv30 > 0 else 0.0
    if iv_rv_ratio >= 1.3:
        iv_regime = "high"
    elif iv_rv_ratio <= 0.8:
        iv_regime = "low"
    else:
        iv_regime = "normal"

    return {
        "ticker": ticker.upper(),
        "currentPrice": round(current_price, 2),
        "rv30d": round(rv30, 4),
        "rv30dPct": f"{rv30:.0%}",
        "ivRvRatio": iv_rv_ratio,
        "ivRegime": iv_regime,
        "expirations": expiry_data,
    }


@app.get("/portfolio/scorecard")
async def portfolio_scorecard(refresh: bool = False) -> dict:
    """S&P 500 Valuation Scorecard — 19 metrics vs 10-year historical averages.

    Data sources:
      FRED (needs FRED_API_KEY env var): credit spreads, treasury yield, market-cap/GDP,
        consumer confidence, payrolls, lending standards, NFCI
      yfinance: SPY info (P/E, P/B, P/S, div yield), ^GSPC price vs 200D MA, ^VIX
      Calculated: Equity Risk Premium (earnings yield − 10Y yield), Shiller CAPE approx

    Cached for 7 days (pass ?refresh=true to force refresh).
    """
    import time as _time
    now = _time.time()
    if not refresh and _scorecard_cache["data"] and (now - _scorecard_cache["ts"]) < _SCORECARD_TTL:
        return _scorecard_cache["data"]

    def _build() -> dict:
        import math
        import json as _json
        import urllib.request
        import urllib.parse

        import numpy as np
        import pandas as pd
        import yfinance as yf

        fred_key = os.environ.get("FRED_API_KEY", "")

        # ── helpers ──────────────────────────────────────────────────────────
        def safe(v):
            if v is None:
                return None
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else f
            except Exception:
                return None

        def fred_public_csv(sid: str, lim: int = 520) -> pd.Series:
            """Fetch a FRED series via the public CSV endpoint — NO API key required."""
            try:
                import io as _io
                url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; TradingDesk/1.0)"},
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    csv_text = resp.read().decode("utf-8")
                rows = csv_text.strip().splitlines()[1:]  # skip header
                data = {}
                for line in rows:
                    parts = line.split(",")
                    if len(parts) >= 2 and parts[1].strip() not in (".", ""):
                        try:
                            data[pd.Timestamp(parts[0].strip())] = float(parts[1].strip())
                        except (ValueError, TypeError):
                            pass
                s = pd.Series(data).sort_index()
                return s.tail(lim) if len(s) > lim else s
            except Exception:
                return pd.Series(dtype=float)

        def fred_series(sid: str, lim: int = 520) -> pd.Series:
            """Fetch a FRED series — uses API key if available, falls back to public CSV."""
            if fred_key:
                try:
                    q = urllib.parse.urlencode({
                        "series_id": sid, "api_key": fred_key,
                        "file_type": "json", "limit": lim, "sort_order": "desc",
                    })
                    url = f"https://api.stlouisfed.org/fred/series/observations?{q}"
                    req = urllib.request.Request(url, headers={"User-Agent": "TradingDesk/1.0"})
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        obs = _json.loads(resp.read()).get("observations", [])
                    data = {
                        pd.Timestamp(o["date"]): float(o["value"])
                        for o in obs
                        if o.get("value") not in (".", None)
                    }
                    s = pd.Series(data).sort_index()
                    if not s.empty:
                        return s
                except Exception:
                    pass
            # No API key or API failed — fall back to public CSV
            return fred_public_csv(sid, lim)

        def z_score_series(
            series: pd.Series,
            current,
            higher_is_overvalued: bool = True,
            years: int = 10,
        ):
            if series.empty or current is None:
                return None, "N/A", "Insufficient data"
            cutoff = pd.Timestamp.now() - pd.DateOffset(years=years)
            hist = series[series.index >= cutoff].dropna()
            if len(hist) < 10:
                return None, "N/A", "Insufficient history"
            mu, sigma = float(hist.mean()), float(hist.std())
            if sigma < 1e-9:
                return None, "NORMAL", ""
            z = (current - mu) / sigma
            return _classify(z, higher_is_overvalued, round(mu, 3), round(sigma, 3))

        def bench_z(current, avg: float, std: float, higher_is_overvalued: bool = True):
            if current is None:
                return None, "N/A", "Data unavailable"
            z = (current - avg) / std
            return _classify(z, higher_is_overvalued, avg, std)

        def _classify(z: float, higher_is_overvalued: bool, mu, sigma):
            if higher_is_overvalued:
                if z > 2.0:   return round(z, 2), "OVERVALUED",  f"★ EXTREME — {z:.1f}σ above avg"
                if z > 1.0:   return round(z, 2), "OVERVALUED",  f"{z:.1f}σ above 10yr avg"
                if z < -1.0:  return round(z, 2), "UNDERVALUED", f"{abs(z):.1f}σ below 10yr avg"
            else:
                if z < -2.0:  return round(z, 2), "OVERVALUED",  f"★ EXTREME — {abs(z):.1f}σ below avg"
                if z < -1.0:  return round(z, 2), "OVERVALUED",  f"{abs(z):.1f}σ below avg (stretched)"
                if z > 1.0:   return round(z, 2), "UNDERVALUED", f"{z:.1f}σ above avg (cheap)"
            return round(z, 2), "NORMAL", ""

        def row(name, category, value, unit, z, status, notes, avg=None, std=None, source=""):
            return {
                "metric": name, "category": category,
                "value": round(value, 3) if value is not None else None,
                "unit": unit,
                "avg_10yr": round(avg, 3) if avg is not None else None,
                "std_10yr": round(std, 3) if std is not None else None,
                "z_score": z, "status": status, "notes": notes, "source": source,
            }

        metrics = []
        warnings = []

        # ── yfinance: SPY info ────────────────────────────────────────────────
        spy_info: dict = {}
        try:
            spy_info = yf.Ticker("SPY").info or {}
        except Exception as e:
            warnings.append(f"SPY info: {e}")

        spx_hist = pd.DataFrame()
        try:
            spx_hist = yf.download("^GSPC", period="3y", interval="1d",
                                   auto_adjust=True, progress=False)
        except Exception as e:
            warnings.append(f"^GSPC: {e}")

        vix_val = None
        try:
            vi = yf.Ticker("^VIX").info
            vix_val = safe(vi.get("regularMarketPrice") or vi.get("previousClose"))
        except Exception:
            pass

        # ── FRED series ───────────────────────────────────────────────────────
        hy_spreads  = fred_series("BAMLH0A0HYM2")
        dgs10       = fred_series("DGS10")
        umcsent     = fred_series("UMCSENT")
        payems      = fred_series("PAYEMS")
        drtscilm    = fred_series("DRTSCILM")
        nfci        = fred_series("NFCI")
        cc_delinq   = fred_series("DRCCLACBS")       # Credit card delinquency rate (quarterly)
        mort_delinq = fred_series("DRSFRMACBN")     # Mortgage delinquency rate (quarterly)
        auto_delinq = fred_series("M09086USM156NNBR")  # Auto direct loans delinquent (monthly)
        # Commercial side — lagging / coincident / leading indicators
        cre_delinq  = fred_series("DRREACBN")    # CRE proxy: Delinquency Rate, Real Estate Loans, All Commercial Banks
        ci_delinq   = fred_series("DRBLACBS")    # C&I: Delinquency Rate, Business Loans, All Commercial Banks
        smb_tight   = fred_series("DRTSCLNM")    # SMB leading: Net % Banks Tightening C&I Standards to Small Firms (SLOOS)
        # WILL5000PRFC = Wilshire 5000 Full Cap — total dollar value of all
        # active publicly traded U.S. equities (the institutionally correct
        # numerator for the Buffett Indicator, per FRED / currentmarketvaluation.com)
        will5000    = fred_series("WILL5000PRFC", lim=520)
        gdp         = fred_series("GDP", lim=60)

        # ── Derived values ────────────────────────────────────────────────────
        trailing_pe    = safe(spy_info.get("trailingPE"))
        # SPY forwardPE from yfinance is unreliable for ETFs.
        # Use live ^SPX price ÷ consensus 12-month forward EPS estimate.
        # Source: StreetStats / Wall Street consensus (~$371.27 as of mid-2025).
        # Update FORWARD_EPS_ESTIMATE periodically as consensus shifts.
        FORWARD_EPS_ESTIMATE = 371.27
        forward_pe: float | None = None
        try:
            spx_info = yf.Ticker("^SPX").info
            spx_price = safe(spx_info.get("regularMarketPrice") or spx_info.get("previousClose"))
            if spx_price and spx_price > 0:
                forward_pe = round(spx_price / FORWARD_EPS_ESTIMATE, 2)
        except Exception as e:
            warnings.append(f"Forward P/E calc failed: {e}")
            forward_pe = safe(spy_info.get("forwardPE"))  # fallback
        price_to_book  = safe(spy_info.get("priceToBook"))
        # S&P 500 consensus aggregate fundamentals (Wall Street / FactSet method).
        # Update these figures quarterly as consensus estimates are revised.
        # Source: S&P Dow Jones Indices / FactSet earnings insight reports.
        AGGREGATE_EPS = 244.50   # S&P 500 TTM trailing EPS (index-wide)
        AGGREGATE_SPS = 2054.62  # S&P 500 TTM Sales Per Share (index-wide)

        # P/S = live ^SPX price / Aggregate Sales Per Share
        # Avoids SPY ETF limitation — yfinance returns None for priceToSalesTrailing12Months on ETFs.
        price_to_sales: float | None = None
        try:
            _spx_for_ps = safe(
                yf.Ticker("^SPX").info.get("regularMarketPrice")
                or yf.Ticker("^GSPC").info.get("regularMarketPrice")
            )
            if _spx_for_ps and AGGREGATE_SPS > 0:
                price_to_sales = round(_spx_for_ps / AGGREGATE_SPS, 2)
        except Exception as _e:
            warnings.append(f"P/S calc: {_e}")
        div_yield      = safe(spy_info.get("dividendYield"))
        if div_yield and div_yield < 0.1:
            div_yield = round(div_yield * 100, 3)

        # Price vs 200D MA %
        price_vs_200ma = None
        if not spx_hist.empty and len(spx_hist) >= 200:
            close = spx_hist["Close"].squeeze()
            ma200 = float(close.rolling(200).mean().iloc[-1])
            price = float(close.iloc[-1])
            price_vs_200ma = round((price / ma200 - 1) * 100, 2)

        y10_current = safe(dgs10.iloc[-1]) if not dgs10.empty else None

        # Equity Risk Premium = earnings yield − 10Y yield
        erp = None
        if trailing_pe and trailing_pe > 0 and y10_current:
            erp = round((1 / trailing_pe * 100) - y10_current, 2)

        # Buffett Indicator: (Wilshire 5000 Full Cap / GDP) × 100
        # Methodology: forward-fill quarterly GDP to daily, align with market cap,
        # then divide. Matches the FRED / Wall Street institutional approach.
        buffett = None
        buffett_series = pd.Series(dtype=float)
        if not will5000.empty and not gdp.empty:
            try:
                df_buff = pd.DataFrame({"MarketCap": will5000, "GDP": gdp})
                df_buff["GDP"] = df_buff["GDP"].ffill()   # quarterly → daily
                df_buff = df_buff.dropna()
                if not df_buff.empty:
                    buffett_series = (df_buff["MarketCap"] / df_buff["GDP"] * 100).dropna()
                    buffett = safe(buffett_series.iloc[-1])
            except Exception as e:
                warnings.append(f"Buffett Indicator: {e}")

        # Payroll YoY %
        payroll_yoy = None
        payroll_yoy_s = pd.Series(dtype=float)
        if not payems.empty and len(payems) >= 52:
            try:
                payroll_yoy_s = payems.pct_change(12).dropna() * 100
                payroll_yoy = safe(payroll_yoy_s.iloc[-1])
            except Exception:
                pass

        # Shiller CAPE approximation (trailing PE × 1.30 smoothing factor)
        cape_approx = round(trailing_pe * 1.30, 1) if trailing_pe else None

        # S&P 500 Net Margin — Wall Street / FactSet method: EPS ÷ SPS × 100
        # Uses same consensus aggregate figures as the P/S calculation above.
        # Update AGGREGATE_EPS and AGGREGATE_SPS quarterly as consensus shifts.
        net_margin: float | None = None
        if AGGREGATE_EPS and AGGREGATE_SPS and AGGREGATE_SPS > 0:
            net_margin = round((AGGREGATE_EPS / AGGREGATE_SPS) * 100, 2)

        cutoff10 = pd.Timestamp.now() - pd.DateOffset(years=10)

        # ── Helper to get mu/std from a FRED series ───────────────────────────
        def ms(s: pd.Series, default_mu: float, default_std: float):
            h = s[s.index >= cutoff10].dropna() if not s.empty else pd.Series(dtype=float)
            if len(h) > 10:
                return float(h.mean()), float(h.std())
            return default_mu, default_std

        # ── Synthetic Bull/Bear Composite (BofA proxy) ───────────────────────
        # Four equally-weighted pillars, each normalized to 0–10:
        #   0 = Extreme Fear / Bearish   10 = Extreme Greed / Bullish
        # Final score ≤2 → contrarian buy; ≥8 → contrarian sell.

        def norm010(val: float, lo: float, hi: float, invert: bool = False) -> float:
            val = max(lo, min(hi, val))
            s = (val - lo) / (hi - lo) * 10
            return round(10 - s if invert else s, 2)

        # Pillar 1 — CNN Fear & Greed Index (0–100; public JSON, no key needed)
        # Replaces AAII XLS which returns HTTP 403 for programmatic access.
        # F&G is a 7-component composite: price momentum, strength, breadth,
        # put/call ratio, VIX, safe-haven demand, and junk-bond demand.
        # 0 = Extreme Fear (contrarian buy)  ·  100 = Extreme Greed (contrarian sell)
        fg_score: float = 50.0  # neutral fallback (overridden by CNN or VIX proxy below)
        try:
            _fg_req = urllib.request.Request(
                "https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; TradingDesk/1.0)",
                    "Accept": "application/json",
                    "Referer": "https://edition.cnn.com/markets/fear-and-greed",
                },
            )
            with urllib.request.urlopen(_fg_req, timeout=10) as _fr:
                _fg_data = _json.loads(_fr.read())
            # Structure: {"fear_and_greed": {"score": float, "rating": str, ...}, ...}
            fg_score = float(_fg_data["fear_and_greed"]["score"])
        except Exception as _e:
            warnings.append(f"CNN Fear & Greed: {_e}")
            # Fallback: derive F&G proxy from VIX (already available via yfinance)
            # VIX 10 → score ~90, VIX 20 → score ~60, VIX 30 → score ~30, VIX 40+ → score ~0
            try:
                _vix_now = float(yf.Ticker("^VIX").info.get("regularMarketPrice") or 20)
                fg_score = round(max(0.0, min(100.0, 100.0 - (_vix_now - 10.0) * 3.0)), 1)
                warnings.append(f"F&G fallback via VIX={_vix_now:.1f} → score={fg_score}")
            except Exception:
                pass  # keep fg_score = 50.0 neutral

        # Pillar 2 — CBOE Equity Put/Call Ratio 20D MA (^PCE)
        cboe_pcr: float | None = None
        try:
            _pc_hist = yf.Ticker("^PCE").history(period="40d")
            if not _pc_hist.empty and len(_pc_hist) >= 10:
                cboe_pcr = round(float(_pc_hist["Close"].tail(20).mean()), 3)
        except Exception as _e:
            warnings.append(f"CBOE PCR: {_e}")
        if cboe_pcr is None:
            # fallback: use hy_spreads as a proxy signal direction
            cboe_pcr = 0.65  # historical median

        # Pillar 3 — S&P 500 Breadth: % of top components above 200D MA
        breadth_pct: float = 68.0  # mid-line fallback
        _TOP = ["MSFT", "AAPL", "NVDA", "AMZN", "META",
                "GOOGL", "BRK-B", "LLY", "AVGO", "JPM",
                "TSLA", "UNH", "V", "XOM", "MA"]
        try:
            _batch = yf.download(_TOP, period="1y", interval="1d",
                                 auto_adjust=True, progress=False, group_by="ticker")
            _above = 0
            for _t in _TOP:
                try:
                    _cl = _batch[_t]["Close"].dropna() if isinstance(_batch.columns, pd.MultiIndex) else _batch["Close"].dropna()
                    if len(_cl) >= 200 and float(_cl.iloc[-1]) > float(_cl.tail(200).mean()):
                        _above += 1
                except Exception:
                    pass
            breadth_pct = round((_above / len(_TOP)) * 100, 1)
        except Exception as _e:
            warnings.append(f"Breadth: {_e}")

        # Pillar 4 — HY Credit Spread (already fetched from FRED BAMLH0A0HYM2)
        _hy_for_bb = safe(hy_spreads.iloc[-1]) if not hy_spreads.empty else 3.8

        # Normalize each pillar → 0-10
        _fg_s     = norm010(fg_score,       0.0, 100.0)                 # high = greed
        _cboe_s   = norm010(cboe_pcr,       0.55,  0.95, invert=True)  # low PCR  = greed
        _bread_s  = norm010(breadth_pct,   20.0,  90.0)                 # high %   = greed
        _credit_s = norm010(_hy_for_bb,    3.0,   8.5,  invert=True)   # tight    = greed

        bb_score  = round(float(np.mean([_fg_s, _cboe_s, _bread_s, _credit_s])), 2)
        bb_components = (f"F&G:{_fg_s} · PCR:{_cboe_s} · "
                         f"Breadth:{_bread_s} · Credit:{_credit_s}")

        if bb_score <= 2.0:
            bb_status = "UNDERVALUED"
            bb_note = f"★ EXTREME FEAR — Contrarian buy | fg_raw:{round(fg_score,1)} | {bb_components}"
        elif bb_score >= 8.0:
            bb_status = "OVERVALUED"
            bb_note = f"★ EXTREME GREED — Contrarian sell | fg_raw:{round(fg_score,1)} | {bb_components}"
        else:
            bb_status = "NORMAL"
            bb_note = f"Neutral zone | fg_raw:{round(fg_score,1)} | {bb_components}"

        # Z-score: treat 5.0 as neutral mid, std 2.5
        _bb_z, _, _ = bench_z(bb_score, avg=5.0, std=2.5, higher_is_overvalued=True)

        # ── Build scorecard rows ──────────────────────────────────────────────

        # 1. Trailing P/E
        z, st, nt = bench_z(trailing_pe, avg=18.5, std=5.2)
        metrics.append(row("Trailing P/E", "Valuation Multiples", trailing_pe, "x",
                           z, st, nt, avg=18.5, std=5.2, source="yfinance SPY"))

        # 2. Forward P/E
        z, st, nt = bench_z(forward_pe, avg=15.8, std=3.8)
        metrics.append(row("Forward P/E", "Valuation Multiples", forward_pe, "x",
                           z, st, nt, avg=15.8, std=3.8,
                           source=f"^SPX ÷ consensus EPS ${FORWARD_EPS_ESTIMATE:.2f}"))

        # 3. Price-to-Book
        z, st, nt = bench_z(price_to_book, avg=2.9, std=0.8)
        metrics.append(row("Price-to-Book", "Valuation Multiples", price_to_book, "x",
                           z, st, nt, avg=2.9, std=0.8, source="yfinance SPY"))

        # 4. Price-to-Sales
        z, st, nt = bench_z(price_to_sales, avg=1.7, std=0.5)
        metrics.append(row("Price-to-Sales", "Valuation Multiples", price_to_sales, "x",
                           z, st, nt, avg=1.7, std=0.5,
                           source=f"^SPX ÷ SPS ${AGGREGATE_SPS:.2f} (FactSet consensus)"))

        # 5. Dividend Yield (lower = expensive)
        z, st, nt = bench_z(div_yield, avg=1.9, std=0.45, higher_is_overvalued=False)
        metrics.append(row("Dividend Yield", "Valuation Multiples", div_yield, "%",
                           z, st, nt, avg=1.9, std=0.45, source="yfinance SPY"))

        # 6. Shiller CAPE est.
        z, st, nt = bench_z(cape_approx, avg=17.0, std=7.0)
        if cape_approx and cape_approx > 44:
            nt = "★ ABOVE DOT-COM LEVELS"
        elif cape_approx and cape_approx > 38:
            nt = nt or "Approaching dot-com levels"
        metrics.append(row("Shiller CAPE (est.)", "Valuation Multiples", cape_approx, "x",
                           z, st, nt, avg=17.0, std=7.0, source="estimated (trailing PE × 1.3)"))

        # 7. Equity Risk Premium (lower = expensive)
        z, st, nt = bench_z(erp, avg=3.0, std=1.5, higher_is_overvalued=False)
        if erp is not None and erp < 0:
            nt = "★ NEGATIVE ERP — bonds yield more than equities"
        metrics.append(row("Equity Risk Premium", "Valuation Multiples", erp, "%",
                           z, st, nt, avg=3.0, std=1.5, source="calc: earnings yield − DGS10"))

        # 8. Price vs 200D MA
        z, st, nt = bench_z(price_vs_200ma, avg=2.0, std=9.0)
        metrics.append(row("Price vs 200D MA", "Market Technicals", price_vs_200ma, "%",
                           z, st, nt, avg=2.0, std=9.0, source="yfinance ^GSPC"))

        # 9. VIX (lower = complacency)
        z, st, nt = bench_z(vix_val, avg=18.0, std=7.0, higher_is_overvalued=False)
        if vix_val and vix_val < 12:
            nt = "★ EXTREME COMPLACENCY"
        metrics.append(row("VIX", "Market Technicals", vix_val, "pts",
                           z, st, nt, avg=18.0, std=7.0, source="yfinance ^VIX"))

        # 10. HY Credit Spreads (lower spreads = complacency)
        hy_curr = safe(hy_spreads.iloc[-1]) if not hy_spreads.empty else None
        mu_hy, std_hy = ms(hy_spreads, 4.5, 1.8)
        if not hy_spreads.empty and hy_curr is not None:
            z, st, nt = z_score_series(hy_spreads, hy_curr, higher_is_overvalued=False)
        else:
            z, st, nt = bench_z(hy_curr, avg=mu_hy, std=std_hy, higher_is_overvalued=False)
        metrics.append(row("HY Credit Spreads", "Credit & Macro", hy_curr, "%",
                           z, st, nt, avg=round(mu_hy, 2), std=round(std_hy, 2),
                           source="FRED BAMLH0A0HYM2"))

        # 11. 10Y Treasury Yield
        mu_y10, std_y10 = ms(dgs10, 2.5, 1.0)
        if not dgs10.empty and y10_current is not None:
            z, st, nt = z_score_series(dgs10, y10_current)
        else:
            z, st, nt = bench_z(y10_current, avg=mu_y10, std=std_y10)
        metrics.append(row("10Y Treasury Yield", "Credit & Macro", y10_current, "%",
                           z, st, nt, avg=round(mu_y10, 2), std=round(std_y10, 2),
                           source="FRED DGS10"))

        # 12. Market Cap / GDP (Buffett Indicator)
        mu_b, std_b = ms(buffett_series, 100.0, 30.0)
        if not buffett_series.empty and buffett is not None:
            z, st, nt = z_score_series(buffett_series, buffett)
        else:
            z, st, nt = bench_z(buffett, avg=mu_b, std=std_b)
        if buffett and buffett > 180:
            nt = "★ ABOVE DOT-COM PEAK"
        metrics.append(row("Market Cap / GDP", "Credit & Macro", buffett, "%",
                           z, st, nt, avg=round(mu_b, 1), std=round(std_b, 1),
                           source="FRED WILL5000PRFC / GDP (Buffett Indicator)"))

        # 13. Consumer Confidence
        cc_curr = safe(umcsent.iloc[-1]) if not umcsent.empty else None
        mu_cc, std_cc = ms(umcsent, 86.0, 12.0)
        if not umcsent.empty and cc_curr is not None:
            z, st, nt = z_score_series(umcsent, cc_curr)
        else:
            z, st, nt = bench_z(cc_curr, avg=mu_cc, std=std_cc)
        metrics.append(row("Consumer Confidence", "Sentiment", cc_curr, "idx",
                           z, st, nt, avg=round(mu_cc, 1), std=round(std_cc, 1),
                           source="FRED UMCSENT"))

        # 14. Bank Lending Standards (tighter = negative = risk-off; loose = overvalued)
        ls_curr = safe(drtscilm.iloc[-1]) if not drtscilm.empty else None
        mu_ls, std_ls = ms(drtscilm, 5.0, 20.0)
        if not drtscilm.empty and ls_curr is not None:
            z, st, nt = z_score_series(drtscilm, ls_curr, higher_is_overvalued=False)
        else:
            z, st, nt = bench_z(ls_curr, avg=mu_ls, std=std_ls, higher_is_overvalued=False)
        metrics.append(row("Bank Lending Standards", "Sentiment", ls_curr, "%",
                           z, st, nt, avg=round(mu_ls, 1), std=round(std_ls, 1),
                           source="FRED DRTSCILM"))

        # 15. Nat'l Financial Conditions (negative = easy; lower = more accommodative)
        nfci_curr = safe(nfci.iloc[-1]) if not nfci.empty else None
        mu_nfci, std_nfci = ms(nfci, 0.0, 0.5)
        if not nfci.empty and nfci_curr is not None:
            z, st, nt = z_score_series(nfci, nfci_curr, higher_is_overvalued=False)
        else:
            z, st, nt = bench_z(nfci_curr, avg=mu_nfci, std=std_nfci, higher_is_overvalued=False)
        metrics.append(row("Nat'l Financial Conditions", "Sentiment", nfci_curr, "idx",
                           z, st, nt, avg=round(mu_nfci, 3), std=round(std_nfci, 3),
                           source="FRED NFCI"))

        # 16. Nonfarm Payrolls YoY %
        mu_pay, std_pay = ms(payroll_yoy_s, 1.5, 1.2)
        if not payroll_yoy_s.empty and payroll_yoy is not None:
            z, st, nt = z_score_series(payroll_yoy_s, payroll_yoy)
        else:
            z, st, nt = bench_z(payroll_yoy, avg=mu_pay, std=std_pay)
        metrics.append(row("Nonfarm Payrolls YoY", "Economic", payroll_yoy, "%",
                           z, st, nt, avg=round(mu_pay, 2), std=round(std_pay, 2),
                           source="FRED PAYEMS"))

        # 17. S&P 500 Net Margin (higher = potentially stretched)
        z, st, nt = bench_z(net_margin, avg=11.5, std=2.5)
        if net_margin and net_margin > 15:
            nt = "★ RECORD-HIGH MARGINS — reversion risk"
        metrics.append(row("S&P 500 Net Margin", "Economic", net_margin, "%",
                           z, st, nt, avg=11.5, std=2.5,
                           source=f"EPS ${AGGREGATE_EPS} ÷ SPS ${AGGREGATE_SPS} (FactSet)"))

        # 18. S&P 500 Breadth (% of top 15 components above 200D MA)
        z, st, nt = bench_z(breadth_pct, avg=65.0, std=18.0)
        if breadth_pct > 85:
            nt = "★ EXTREME BREADTH EXTENSION"
        elif breadth_pct < 25:
            nt = "★ MARKET WASHOUT CONDITIONS"
        metrics.append(row("S&P 500 Market Breadth", "Sentiment", breadth_pct, "%",
                           z, st, nt, avg=65.0, std=18.0,
                           source="yfinance top-15 components vs 200D MA"))

        # 19. Synthetic Bull/Bear Composite (BofA proxy — 0–10 scale)
        metrics.append(row("Synthetic Bull/Bear", "Sentiment", bb_score, "/10",
                           _bb_z, bb_status, bb_note, avg=5.0, std=2.5,
                           source="AAII · CBOE PCR · Breadth · FRED HY spreads"))

        # 20. Credit Card Delinquency Rate (FRED DRCCLACBS — quarterly)
        # Higher delinquency = consumer stress = bearish macro signal
        cc_curr = safe(cc_delinq.iloc[-1]) if not cc_delinq.empty else None
        mu_cc_dq, std_cc_dq = ms(cc_delinq, 3.5, 1.0)
        if not cc_delinq.empty and cc_curr is not None:
            z, st, nt = z_score_series(cc_delinq, cc_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(cc_curr, avg=mu_cc_dq, std=std_cc_dq, higher_is_overvalued=True)
        if cc_curr and cc_curr > 6.0:
            nt = "★ ELEVATED — near GFC stress levels"
        metrics.append(row("Credit Card Delinquency", "Consumer Stress", cc_curr, "%",
                           z, st, nt, avg=round(mu_cc_dq, 2), std=round(std_cc_dq, 2),
                           source="FRED DRCCLACBS (quarterly)"))

        # 21. Mortgage Delinquency Rate (FRED DRSFRMACBN — quarterly)
        # Higher delinquency = housing stress = bearish macro signal
        mort_curr = safe(mort_delinq.iloc[-1]) if not mort_delinq.empty else None
        mu_mort, std_mort = ms(mort_delinq, 2.5, 1.2)
        if not mort_delinq.empty and mort_curr is not None:
            z, st, nt = z_score_series(mort_delinq, mort_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(mort_curr, avg=mu_mort, std=std_mort, higher_is_overvalued=True)
        if mort_curr and mort_curr > 5.0:
            nt = "★ ELEVATED — housing stress building"
        elif mort_curr and mort_curr < 1.5:
            nt = "Near historic lows — strong housing equity"
        metrics.append(row("Mortgage Delinquency", "Consumer Stress", mort_curr, "%",
                           z, st, nt, avg=round(mu_mort, 2), std=round(std_mort, 2),
                           source="FRED DRSFRMACBN (quarterly)"))

        # 22. Auto Loan Delinquency (FRED M09086USM156NNBR — monthly, $ millions)
        # Rising auto delinquencies signal consumer credit stress
        auto_curr = safe(auto_delinq.iloc[-1]) if not auto_delinq.empty else None
        mu_auto, std_auto = ms(auto_delinq, 3500.0, 800.0)
        if not auto_delinq.empty and auto_curr is not None:
            z, st, nt = z_score_series(auto_delinq, auto_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(auto_curr, avg=mu_auto, std=std_auto, higher_is_overvalued=True)
        if auto_curr and mu_auto > 0 and auto_curr > mu_auto * 1.3:
            nt = "★ ELEVATED — auto loan stress building"
        metrics.append(row("Auto Loan Delinquency", "Consumer Stress", auto_curr, "$M",
                           z, st, nt, avg=round(mu_auto, 0) if mu_auto else None,
                           std=round(std_auto, 0) if std_auto else None,
                           source="FRED M09086USM156NNBR (monthly)"))

        # 23. CRE Loan Delinquency — lagging indicator
        # Real estate loan delinquency at commercial banks (CRE proxy — includes
        # office, retail, multifamily). Stress shows up slowly due to long lease terms.
        cre_curr = safe(cre_delinq.iloc[-1]) if not cre_delinq.empty else None
        mu_cre, std_cre = ms(cre_delinq, 3.0, 1.5)
        if not cre_delinq.empty and cre_curr is not None:
            z, st, nt = z_score_series(cre_delinq, cre_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(cre_curr, avg=mu_cre, std=std_cre, higher_is_overvalued=True)
        if cre_curr and cre_curr > 6.0:
            nt = "★ ELEVATED — CRE distress at GFC-era levels"
        elif cre_curr and cre_curr > mu_cre * 1.4:
            nt = nt or "Rising — monitor office/retail refinancing risk"
        metrics.append(row("CRE Loan Delinquency", "Commercial Stress", cre_curr, "%",
                           z, st, nt, avg=round(mu_cre, 2), std=round(std_cre, 2),
                           source="FRED DRREACBN — Real Estate Loans (lagging)"))

        # 24. C&I Loan Delinquency — coincident indicator
        # Business loan delinquency across all commercial banks. Tracks mid-to-large
        # corporate health alongside earnings cycles and supply chain conditions.
        ci_curr = safe(ci_delinq.iloc[-1]) if not ci_delinq.empty else None
        mu_ci, std_ci = ms(ci_delinq, 1.5, 0.8)
        if not ci_delinq.empty and ci_curr is not None:
            z, st, nt = z_score_series(ci_delinq, ci_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(ci_curr, avg=mu_ci, std=std_ci, higher_is_overvalued=True)
        if ci_curr and ci_curr > 3.5:
            nt = "★ ELEVATED — corporate credit stress building"
        metrics.append(row("C&I Loan Delinquency", "Commercial Stress", ci_curr, "%",
                           z, st, nt, avg=round(mu_ci, 2), std=round(std_ci, 2),
                           source="FRED DRBLACBS — Business Loans (coincident)"))

        # 25. SMB Bank Lending Standards — leading indicator
        # Net % of banks tightening C&I standards to SMALL firms (SLOOS survey).
        # SMBs have thin reserves; tightening hits them first. Positive = tightening.
        smb_curr = safe(smb_tight.iloc[-1]) if not smb_tight.empty else None
        mu_smb, std_smb = ms(smb_tight, 5.0, 20.0)
        if not smb_tight.empty and smb_curr is not None:
            z, st, nt = z_score_series(smb_tight, smb_curr, higher_is_overvalued=True)
        else:
            z, st, nt = bench_z(smb_curr, avg=mu_smb, std=std_smb, higher_is_overvalued=True)
        if smb_curr and smb_curr > 40:
            nt = "★ EXTREME TIGHTENING — SMB credit crunch risk"
        elif smb_curr and smb_curr > 20:
            nt = nt or "Banks tightening SMB credit — watch default lag"
        elif smb_curr and smb_curr < -10:
            nt = "Banks easing — SMB credit conditions favorable"
        metrics.append(row("SMB Credit Tightening", "Commercial Stress", smb_curr, "%",
                           z, st, nt, avg=round(mu_smb, 1), std=round(std_smb, 1),
                           source="FRED DRTSCLNM — SLOOS Small Firms (leading)"))

        # ── Summary ───────────────────────────────────────────────────────────
        statuses = [m["status"] for m in metrics]
        n_ov = statuses.count("OVERVALUED")
        n_nm = statuses.count("NORMAL")
        n_uv = statuses.count("UNDERVALUED")
        heat = "EXTREME" if n_ov >= 12 else "ELEVATED" if n_ov >= 8 else "MODERATE" if n_ov >= 5 else "LOW"

        return {
            "updated_at": pd.Timestamp.now().isoformat(),
            "fred_available": bool(fred_key),
            "warnings": warnings,
            "summary": {
                "overvalued": n_ov, "normal": n_nm, "undervalued": n_uv,
                "na": statuses.count("N/A"),
                "heat_level": heat, "total": len(metrics),
            },
            "metrics": metrics,
        }

    try:
        result = await asyncio.to_thread(_build)
        _scorecard_cache["data"] = result
        _scorecard_cache["ts"] = now
        return result
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"scorecard build failed: {exc}") from exc


@app.get("/macro/data")
async def macro_data() -> dict:
    """Cross-asset macro dashboard — live data from yfinance + CBOE + optional FRED.

    Live sources (always):
      yfinance EOD (~15-min delayed intraday): yields, VIX, ETF ratios, FX, commodities
      CBOE public CSV: equity + total put/call ratio (daily, best-effort)

    Live sources (needs FRED_API_KEY env var):
      FRED: 2Y yield, CPI, Core PCE, 10Y breakeven, 10Y real yield, NFCI, national debt

    Mock placeholders (no free real-time source):
      Fed Funds futures path, GEX profile, Z-scores, McClellan/NYSI, NAAIM, AAII, term premium
    """

    def _build() -> dict:  # noqa: PLR0912, PLR0915
        import io
        import json as _json
        import math
        import urllib.parse
        import urllib.request

        import numpy as np
        import pandas as pd
        import yfinance as yf

        # ── helpers ───────────────────────────────────────────────────────
        def safe(v) -> float | None:
            if v is None:
                return None
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
            except Exception:
                return None

        def fmt_d(ts) -> str:
            return pd.Timestamp(ts).strftime("%-d %b")

        def get_col(df: pd.DataFrame, ticker: str) -> pd.Series:
            """Safely extract a Close column from a multi-ticker download."""
            try:
                if isinstance(df.columns, pd.MultiIndex):
                    return df[("Close", ticker)].dropna()
                return df["Close"].dropna()
            except Exception:
                return pd.Series(dtype=float)

        def to_records(series: pd.Series, key: str = "v") -> list[dict]:
            return [{"d": fmt_d(ts), key: safe(v)} for ts, v in series.items() if safe(v) is not None]

        def ratio_records(a: pd.Series, b: pd.Series, key: str = "ratio") -> list[dict]:
            idx = a.index.intersection(b.index)
            r = (a.reindex(idx) / b.reindex(idx)).dropna()
            return [{"d": fmt_d(ts), key: safe(v)} for ts, v in r.items() if safe(v) is not None]

        # ── batch daily download (1 year) ─────────────────────────────────
        DAILY = [
            "^TNX", "^FVX",              # 10Y / 5Y yields
            "^VIX", "^VXV",              # vol
            "^GSPC",                     # S&P 500
            "SPY", "RSP",                # cap vs equal-weight
            "SOXX", "SMH",               # semis
            "EWJ", "FEZ", "FXI", "EWY", "EWZ", "EWC", "AFK",  # intl ETFs
            "USDJPY=X", "AUDJPY=X",      # FX
            "BZ=F", "CL=F",              # crude (Brent / WTI front-month)
            "GC=F", "SI=F", "HG=F",      # Gold / Silver / Copper
        ]
        raw_d = yf.download(DAILY, period="1y", interval="1d",
                            auto_adjust=True, progress=False, group_by="ticker")

        # Intraday (today, 5-min bars)
        INTRA = ["^TNX", "^VIX", "^VXV"]
        raw_i = yf.download(INTRA, period="2d", interval="5m",
                            auto_adjust=True, progress=False, group_by="ticker")

        # Pull all columns
        tnx  = get_col(raw_d, "^TNX")
        fvx  = get_col(raw_d, "^FVX")
        vix_d = get_col(raw_d, "^VIX")
        vxv_d = get_col(raw_d, "^VXV")
        spx  = get_col(raw_d, "^GSPC")
        spy  = get_col(raw_d, "SPY")
        rsp  = get_col(raw_d, "RSP")
        soxx = get_col(raw_d, "SOXX")
        smh  = get_col(raw_d, "SMH")
        usdjpy = get_col(raw_d, "USDJPY=X")
        audjpy = get_col(raw_d, "AUDJPY=X")
        brent  = get_col(raw_d, "BZ=F")
        wti    = get_col(raw_d, "CL=F")
        gold   = get_col(raw_d, "GC=F")
        silver = get_col(raw_d, "SI=F")
        copper = get_col(raw_d, "HG=F")

        vix_i = get_col(raw_i, "^VIX")
        vxv_i = get_col(raw_i, "^VXV")
        tnx_i = get_col(raw_i, "^TNX")

        # ── Tab 1: Rates ──────────────────────────────────────────────────
        # Intraday 5Y + 10Y (5-min bars, today only)
        today = pd.Timestamp.now().date()
        vix_today = vix_i[vix_i.index.date == today]
        tnx_today = tnx_i[tnx_i.index.date == today]
        intraday_rates = []
        for ts in vix_today.index:
            y10 = safe(tnx_today.get(ts))
            y5  = safe(fvx.iloc[-1]) if not fvx.empty else None  # 5Y is EOD only
            intraday_rates.append({"t": ts.strftime("%H:%M"), "y5": y5, "y10": y10})

        # Daily yield series
        y10_series = to_records(tnx, "v")
        y5_series  = to_records(fvx, "v")

        # 10Y minus 5Y spread (proxy for curve steepness; FRED T10Y2Y overrides if key set)
        spread_idx = tnx.index.intersection(fvx.index)
        spread_series = (tnx.reindex(spread_idx) - fvx.reindex(spread_idx)).dropna()
        spread_history = [{"d": fmt_d(ts), "spread": safe(v)} for ts, v in spread_series.items() if safe(v) is not None]

        # ── Tab 2: Equities ───────────────────────────────────────────────
        # SPY/RSP ratio with 40D MA
        sr_idx = spy.index.intersection(rsp.index)
        sr = (spy.reindex(sr_idx) / rsp.reindex(sr_idx)).dropna()
        sr_ma = sr.rolling(40).mean()
        spy_rsp = [
            {"d": fmt_d(ts), "ratio": safe(sr.get(ts)), "ma200": safe(sr_ma.get(ts))}
            for ts in sr.index if safe(sr.get(ts)) is not None
        ]

        # SOXX/SMH and SOXX/SPY
        sx_idx = soxx.index.intersection(smh.index).intersection(spy.index)
        soxx_data = [
            {"d": fmt_d(ts),
             "smhRatio": safe(soxx.get(ts) / smh.get(ts) if smh.get(ts) else None),
             "spyRatio": safe(soxx.get(ts) / spy.get(ts) if spy.get(ts) else None)}
            for ts in sx_idx
            if soxx.get(ts) and smh.get(ts) and spy.get(ts)
        ]

        # International ETFs vs SPY (weekly, 0-1 normalized for overlay)
        INTL_KEYS = ["ewj", "fez", "fxi", "ewy", "ewz", "ewc", "afk"]
        INTL_UPPER = {k: k.upper() for k in INTL_KEYS}
        intl_data: dict = {}
        for k in INTL_KEYS:
            etf = get_col(raw_d, INTL_UPPER[k])
            if etf.empty or spy.empty:
                intl_data[k] = []
                continue
            idx = etf.index.intersection(spy.index)
            ratio = (etf.reindex(idx) / spy.reindex(idx)).dropna()
            mn, mx = ratio.min(), ratio.max()
            norm = ((ratio - mn) / (mx - mn + 1e-9)).round(3)
            weekly = norm.resample("W").last().dropna()
            # fx overlay: also normalize on same 0-1 scale (ratio serves as its own signal)
            intl_data[k] = [{"d": fmt_d(ts), "ratio": float(v), "fx": float(v)} for ts, v in weekly.items()]

        # ── Tab 3: Options ────────────────────────────────────────────────
        # Intraday VIX / VIX/VXV
        vix_intra_data = []
        for ts in vix_today.index:
            vv = safe(vix_today.get(ts))
            vxvv = safe(vxv_i.get(ts)) if ts in vxv_i.index else None
            if vv:
                vix_intra_data.append({
                    "t": ts.strftime("%H:%M"),
                    "vix": vv,
                    "ratio": round(vv / vxvv, 4) if vxvv else None,
                })

        # CBOE PCR (public CSV, best-effort)
        def _fetch_cboe_pcr(url: str) -> pd.Series:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 TradingDesk"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw_csv = resp.read().decode("utf-8", errors="ignore")
                lines = raw_csv.strip().split("\n")
                # Find header row containing DATE or Date
                start = 0
                for i, ln in enumerate(lines):
                    if "DATE" in ln.upper():
                        start = i
                        break
                df = pd.read_csv(
                    io.StringIO("\n".join(lines[start:])),
                    parse_dates=[0], index_col=0,
                )
                df.index.name = "DATE"
                # Find the P/C or RATIO column
                ratio_col = next((c for c in df.columns if "RATIO" in c.upper() or "P/C" in c.upper()), None)
                if ratio_col is None:
                    return pd.Series(dtype=float)
                return pd.to_numeric(df[ratio_col], errors="coerce").dropna().tail(252)
            except Exception:
                return pd.Series(dtype=float)

        eq_pcr_s  = _fetch_cboe_pcr("https://www.cboe.com/publish/scheduledtask/mktdata/datahouse/equitypc.csv")
        tot_pcr_s = _fetch_cboe_pcr("https://www.cboe.com/publish/scheduledtask/mktdata/datahouse/totalpc.csv")

        pcr_daily: list[dict] = []
        pcr_source = "mock"
        if not eq_pcr_s.empty:
            ma20 = eq_pcr_s.rolling(20).mean()
            for ts in eq_pcr_s.index:
                eq_v  = safe(eq_pcr_s.get(ts))
                tot_v = safe(tot_pcr_s.get(ts)) if ts in tot_pcr_s.index else None
                ma_v  = safe(ma20.get(ts))
                if eq_v:
                    pcr_daily.append({
                        "d": fmt_d(ts),
                        "eqPcr":  eq_v,
                        "totPcr": tot_v if tot_v else round(eq_v * 1.48, 3),
                        "ma20":   ma_v,
                    })
            pcr_source = "cboe"

        eq_pcr_last  = pcr_daily[-1]["eqPcr"]  if pcr_daily else None
        tot_pcr_last = pcr_daily[-1]["totPcr"] if pcr_daily else None
        eq_ma20_last = pcr_daily[-1]["ma20"]   if pcr_daily else None

        # ── Tab 4: FX ─────────────────────────────────────────────────────
        def weekly_merge(a: pd.Series, b: pd.Series, ka: str, kb: str) -> list[dict]:
            idx = a.index.intersection(b.index)
            aw = a.reindex(idx).resample("W").last().dropna()
            bw = b.reindex(idx).resample("W").last().dropna()
            common = aw.index.intersection(bw.index)
            return [{"d": fmt_d(ts), ka: safe(aw.get(ts)), kb: safe(bw.get(ts))} for ts in common if safe(aw.get(ts))]

        usdjpy_data = weekly_merge(usdjpy, tnx, "usdjpy", "y10")
        audjpy_data = weekly_merge(audjpy, spx, "audjpy", "spx")

        # ── Tab 5: Energy ─────────────────────────────────────────────────
        en_idx = brent.index.intersection(wti.index)
        crude_data = [
            {"d": fmt_d(ts),
             "brent": safe(brent.get(ts)),
             "wti":   safe(wti.get(ts)),
             "spread": safe(brent.get(ts) - wti.get(ts)) if safe(brent.get(ts)) and safe(wti.get(ts)) else None}
            for ts in en_idx if safe(brent.get(ts)) and safe(wti.get(ts))
        ]

        # Copper/Gold ratio (HG in USD/lb, GC in USD/oz → ratio × 1000 for sensible scale)
        cg_idx = copper.index.intersection(gold.index)
        cu_au  = (copper.reindex(cg_idx) / gold.reindex(cg_idx) * 1000).dropna()
        # Real yield proxy = 10Y nominal - 2.2% avg breakeven (replaced by FRED DFII10 if key set)
        ry_proxy = tnx.reindex(cg_idx) - 2.2
        cu_gold_data = [
            {"d": fmt_d(ts), "cuGold": safe(cu_au.get(ts)), "realYield": safe(ry_proxy.get(ts))}
            for ts in cg_idx if safe(cu_au.get(ts))
        ]

        gs_idx = gold.index.intersection(silver.index)
        gs = (gold.reindex(gs_idx) / silver.reindex(gs_idx)).dropna()
        gold_silver_data = [{"d": fmt_d(ts), "ratio": safe(v)} for ts, v in gs.items() if safe(v)]

        # ── Systemic: VIX regime ──────────────────────────────────────────
        vix_last  = safe(vix_d.iloc[-1])  if not vix_d.empty  else None
        vix_ma200 = safe(vix_d.rolling(200).mean().iloc[-1]) if len(vix_d) >= 50 else None
        vix_above_ma = bool(vix_last and vix_ma200 and vix_last > vix_ma200)

        tnx_last = safe(tnx.iloc[-1]) if not tnx.empty else None
        fvx_last = safe(fvx.iloc[-1]) if not fvx.empty else None
        yield_inverted = bool(tnx_last and fvx_last and tnx_last < fvx_last)

        # ── Optional FRED enrichment ──────────────────────────────────────
        fred_key = os.environ.get("FRED_API_KEY", "")
        fred: dict = {}
        if fred_key:
            def _fred(sid: str, lim: int = 260):
                q = urllib.parse.urlencode({
                    "series_id": sid, "api_key": fred_key,
                    "file_type": "json", "limit": lim, "sort_order": "desc",
                })
                url = f"https://api.stlouisfed.org/fred/series/observations?{q}"
                req = urllib.request.Request(url, headers={"User-Agent": "TradingDesk"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    obs = _json.loads(resp.read()).get("observations", [])
                return [{"d": o["date"][:7], "v": float(o["value"])}
                        for o in reversed(obs)
                        if o.get("value") not in (".", None)]

            for sid, key in [("DGS2","dgs2"), ("T10Y2Y","t10y2y"), ("T10YIE","t10yie"),
                              ("DFII10","dfii10"), ("CPIAUCSL","cpi"), ("PCEPILFE","pce"),
                              ("NFCI","nfci"), ("GFDEBTN","gfdebtn")]:
                with contextlib.suppress(Exception):
                    fred[key] = _fred(sid)

        return {
            "source": "live",
            "pcrSource": pcr_source,
            "hasFred": bool(fred_key and fred),
            "rates": {
                "intradayRates": intraday_rates,
                "y10Series":     y10_series,
                "y5Series":      y5_series,
                "spreadHistory": spread_history,
            },
            "equities": {
                "spyRsp":   spy_rsp,
                "soxx":     soxx_data,
                "intlData": intl_data,
            },
            "options": {
                "vixData":    vix_intra_data,
                "pcrDaily":   pcr_daily,
                "eqPcrLast":  eq_pcr_last,
                "totPcrLast": tot_pcr_last,
                "eqMa20Last": eq_ma20_last,
            },
            "fx": {
                "usdjpy": usdjpy_data,
                "audjpy": audjpy_data,
            },
            "energy": {
                "crude":       crude_data,
                "cuGold":      cu_gold_data,
                "goldSilver":  gold_silver_data,
            },
            "systemic": {
                "vixAboveMA":   vix_above_ma,
                "yieldInverted": yield_inverted,
                "vixLast":      vix_last,
            },
            "fred": fred,
        }

    try:
        return await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"macro data fetch error: {exc}") from exc


@app.get("/options/{ticker}")
async def get_options(ticker: str) -> dict:
    """Options chain, expected move, unusual activity, and AI trade ideas.

    Returns data for up to 4 nearest expiries. Trade ideas are generated for
    the nearest expiry based on IV regime (high / normal / low vs 30-day RV).

    Path params:
      ticker: stock ticker symbol (e.g. AAPL, TSLA, SPY)
    """
    def _run():
        return _options_for_ticker(ticker)

    try:
        return await asyncio.to_thread(_run)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ─────────────────────────────────────────────────────────────────────────────
# 🏠  MACRO RISK & EVENT INTELLIGENCE DASHBOARD
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/dashboard")
async def get_dashboard(refresh: bool = False) -> dict:
    """Advanced Macro & Risk Event Intelligence Dashboard.

    Returns a unified JSON payload powering the portal landing page:
      • Macro traffic lights — SOFR/IORB spread, RRP balance
      • Treasury liquidity drain — upcoming T-Bill/Note/Bond settlement amounts
        via the FiscalData Treasury API (no key required)
      • Master calendar — FOMC, CPI, Monthly OpEx, EIA NatGas (Thu), earnings
        and ex-dividend dates for the watchlist (60-day horizon)
      • Position risk matrix — event × strategy cross-reference with heuristic
        risk scoring and agent-style recommendations
      • Insider signals — cluster Open-Market buys via Finnhub
        (requires FINNHUB_API_KEY env var; skipped if absent)

    Cached 1 hour. Pass ?refresh=true to force rebuild.
    """
    import time as _time
    now = _time.time()
    if not refresh and _dashboard_cache["data"] and (now - _dashboard_cache["ts"]) < _DASHBOARD_TTL:
        return _dashboard_cache["data"]

    def _build() -> dict:  # noqa: PLR0912, PLR0915
        import json as _json
        import urllib.request

        import pandas as pd
        import yfinance as yf

        warns: list[str] = []
        today = pd.Timestamp.now().normalize()
        today_str = today.strftime("%Y-%m-%d")

        # ── FRED helper (public CSV, no API key) ────────────────────────────────
        def fred_last(sid: str) -> float | None:
            try:
                url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; TradingDesk/1.0)"},
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    lines = r.read().decode().strip().splitlines()
                for line in reversed(lines[1:]):
                    parts = line.split(",")
                    if len(parts) >= 2 and parts[1].strip() not in (".", ""):
                        return float(parts[1].strip())
            except Exception as e:
                warns.append(f"FRED {sid}: {e}")
            return None

        # ── A. Macro Traffic Light ──────────────────────────────────────────────
        sofr = fred_last("SOFR")          # % e.g. 5.30
        iorb = fred_last("IORB")          # % e.g. 5.40
        rrp_bn = fred_last("RRPONTSYD")   # billions USD

        if sofr is not None and iorb is not None:
            spread = round(sofr - iorb, 4)
            # SOFR normally 10-20bps below IORB (ample reserves).
            # Narrowing spread → fewer excess reserves → risk-off pressure.
            spread_status = "GREEN" if spread <= -0.10 else "YELLOW" if spread <= -0.03 else "RED"
        else:
            spread, spread_status = None, "UNKNOWN"

        if rrp_bn is not None:
            rrp_status = "ABUNDANT" if rrp_bn > 300 else "LOW" if rrp_bn > 50 else "CRITICAL"
        else:
            rrp_status = "UNKNOWN"

        macro_traffic = {
            "sofr": sofr,
            "iorb": iorb,
            "sofr_iorb_spread": spread,
            "spread_status": spread_status,
            "rrp_balance_bn": rrp_bn,
            "rrp_status": rrp_status,
        }

        # ── B. Treasury Liquidity Drain ─────────────────────────────────────────
        treasury_drain: dict = {
            "upcoming": [], "next_drain": None,
            "weekly_net_bn": None, "status": "UNKNOWN",
        }
        try:
            # upcoming_auctions endpoint returns the next ~90 scheduled auctions.
            # auctions_query is historical-only; filtering future issue_dates → 404.
            treas_url = (
                "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1"
                "/accounting/od/upcoming_auctions"
                f"?sort=issue_date&filter=issue_date:gte:{today_str}"
                "&fields=security_type,security_term,auction_date,issue_date,offering_amt"
                "&page%5Bnumber%5D=1&page%5Bsize%5D=25&format=json"
            )
            req = urllib.request.Request(
                treas_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; TradingDesk/1.0)",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=12) as r:
                tdata = _json.loads(r.read())

            upcoming: list[dict] = []
            for item in tdata.get("data", []):
                if item.get("security_type") in ("Bill", "Note", "Bond"):
                    amt_raw = item.get("offering_amt") or "0"
                    try:
                        # FiscalData upcoming_auctions returns offering_amt in raw dollars
                        # (not thousands or millions) → divide by 1e9 to get billions
                        amt_bn = round(float(amt_raw) / 1_000_000_000, 1)
                    except Exception:
                        amt_bn = 0.0
                    if amt_bn > 0:
                        sec_type = item.get("security_type", "")
                        sec_term = item.get("security_term", "")
                        upcoming.append({
                            "settlement_date": item.get("issue_date", ""),
                            "auction_date": item.get("auction_date", ""),
                            "type": f"{sec_type} {sec_term}".strip(),
                            "amount_bn": amt_bn,
                        })

            upcoming.sort(key=lambda x: x["settlement_date"])
            treasury_drain["upcoming"] = upcoming[:8]

            if upcoming:
                week_cutoff = (today + pd.DateOffset(days=7)).strftime("%Y-%m-%d")
                # Gross settlement = new issuance settling in the next 7 days.
                # This is NOT net reserve drain — Treasury routinely rolls $200–350B+
                # gross per week (4wk/8wk/13wk/26wk bills overlapping). Net new drain
                # = gross minus maturities; without maturity data we can't compute it
                # here. Use this as a rough liquidity-pressure indicator only.
                weekly_gross = round(
                    sum(x["amount_bn"] for x in upcoming if x["settlement_date"] <= week_cutoff), 1
                )
                treasury_drain["weekly_gross_bn"] = weekly_gross
                # Keep legacy key so older clients don't break
                treasury_drain["weekly_net_bn"] = weekly_gross

                n = upcoming[0]
                # Stress signal hierarchy (Sep-2019 template):
                #   CODE_RED  → SOFR > IORB (repo stress already in prints), OR
                #               RRP buffer exhausted (<$50B) with heavy gross issuance
                #               (>$250B gross) so settlement hits bank reserves directly.
                #   MONITOR   → RRP cushion thinning (<$150B) or very large gross week
                #               (>$300B, which is elevated but can still be routine rollover).
                #   NORMAL    → everything else.
                # NOTE: gross issuance alone is not a drain signal — Treasury rolls
                # $200–350B+ most weeks. The meaningful variable is NET new money raised
                # minus same-week maturities, which requires maturity data we don't
                # fetch here. Treat gross as a rough pressure indicator only.
                sofr_above_iorb = (
                    sofr is not None and iorb is not None and sofr > iorb
                )
                drain_status = (
                    "CODE_RED"
                    if sofr_above_iorb or ((rrp_bn or 999) < 50 and weekly_gross > 250)
                    else "MONITOR"
                    if (rrp_bn or 999) < 150 or weekly_gross > 300
                    else "NORMAL"
                )
                treasury_drain["next_drain"] = {
                    "date": n["settlement_date"],
                    "amount_bn": n["amount_bn"],
                    "type": n["type"],
                    "status": drain_status,
                }
                treasury_drain["status"] = drain_status
        except Exception as e:
            warns.append(f"TreasuryDirect: {e}")

        # ── C. Master Calendar ──────────────────────────────────────────────────
        # 2026 FOMC decision dates (announcement day)
        FOMC_2026 = [
            "2026-01-29", "2026-03-18", "2026-05-07", "2026-06-18",
            "2026-07-30", "2026-09-17", "2026-10-29", "2026-12-10",
        ]
        # 2026 BLS CPI release dates
        CPI_2026 = [
            "2026-01-14", "2026-02-11", "2026-03-11", "2026-04-10",
            "2026-05-13", "2026-06-10", "2026-07-15", "2026-08-12",
            "2026-09-11", "2026-10-14", "2026-11-12", "2026-12-10",
        ]
        # 3rd Friday of each month (monthly OpEx)
        OPEX_2026 = [
            "2026-01-16", "2026-02-20", "2026-03-20", "2026-04-17",
            "2026-05-15", "2026-06-19", "2026-07-17", "2026-08-21",
            "2026-09-18", "2026-10-16", "2026-11-20", "2026-12-18",
        ]

        cutoff_past = (today - pd.DateOffset(days=2)).strftime("%Y-%m-%d")
        cutoff_future = (today + pd.DateOffset(days=60)).strftime("%Y-%m-%d")

        calendar_events: list[dict] = []

        def cal_add(date: str, event: str, category: str, severity: str,
                    tickers: list, notes: str) -> None:
            if cutoff_past <= date <= cutoff_future:
                calendar_events.append({
                    "date": date, "event": event, "category": category,
                    "severity": severity, "tickers": tickers, "notes": notes,
                })

        for d in FOMC_2026:
            cal_add(d, "FOMC Rate Decision", "MACRO", "HIGH", [],
                    "Fed rate decision + press conference — expect broad vol expansion")
        for d in CPI_2026:
            cal_add(d, "CPI Release", "MACRO", "HIGH", [],
                    "Consumer Price Index MoM / YoY — key macro catalyst for rate path")
        for d in OPEX_2026:
            cal_add(d, "Monthly OpEx", "OPEX", "MEDIUM", list(_WATCHLIST),
                    "Monthly options expiration — pin risk + vol crush into close")

        # EIA NatGas (every Thursday)
        eia_d = today
        while eia_d.weekday() != 3:       # advance to next Thursday
            eia_d += pd.DateOffset(days=1)
        for _ in range(12):
            ds = eia_d.strftime("%Y-%m-%d")
            if ds > cutoff_future:
                break
            cal_add(ds, "EIA NatGas Inventory", "COMMODITY", "MEDIUM", ["TLN"],
                    "Weekly EIA natural gas storage — can swing TLN ±3% on surprise builds/draws")
            eia_d += pd.DateOffset(days=7)

        # Treasury settlements in calendar
        for item in treasury_drain.get("upcoming", []):
            sd = item["settlement_date"]
            if cutoff_past <= sd <= cutoff_future and item["amount_bn"] > 0:
                flag = " ⚠️ CODE RED" if treasury_drain["status"] == "CODE_RED" else ""
                cal_add(sd,
                    f"{item['type']} Settlement ${item['amount_bn']}B{flag}",
                    "LIQUIDITY",
                    "HIGH" if item["amount_bn"] > 50 else "MEDIUM",
                    [],
                    "Treasury settlement drains bank reserves — monitor SOFR/IORB spread")

        # ── D. yfinance: per-ticker earnings + ex-div ───────────────────────────
        for sym in _WATCHLIST:
            try:
                tkr = yf.Ticker(sym)
                info = tkr.info or {}

                # Earnings date (yfinance ≥0.2.x returns dict; older versions: DataFrame)
                earn_str: str | None = None
                try:
                    cal = tkr.calendar
                    if isinstance(cal, dict):
                        raw = cal.get("Earnings Date")
                        if isinstance(raw, list) and raw:
                            earn_str = pd.Timestamp(raw[0]).strftime("%Y-%m-%d")
                        elif raw is not None:
                            earn_str = pd.Timestamp(raw).strftime("%Y-%m-%d")
                    elif cal is not None and hasattr(cal, "columns"):
                        if "Earnings Date" in cal.columns:
                            earn_str = pd.Timestamp(
                                cal["Earnings Date"].iloc[0]
                            ).strftime("%Y-%m-%d")
                except Exception:
                    pass

                # Ex-dividend date (unix timestamp in info dict)
                exdiv_str: str | None = None
                exd = info.get("exDividendDate")
                if exd:
                    try:
                        exdiv_str = pd.Timestamp(exd, unit="s").strftime("%Y-%m-%d")
                    except Exception:
                        pass

                if earn_str:
                    cal_add(earn_str, f"{sym} Earnings", "EARNINGS", "HIGH", [sym],
                            "Earnings release — IV spike pre-print then crush post-print")
                if exdiv_str:
                    cal_add(exdiv_str, f"{sym} Ex-Dividend", "DIVIDEND", "LOW", [sym],
                            "Ex-div date — early assignment risk if short call is deep ITM")
            except Exception as e:
                warns.append(f"{sym} yfinance: {e}")

        # Sort before position-matrix lookup
        calendar_events.sort(key=lambda x: x["date"])

        # ── E. Position Risk Matrix ─────────────────────────────────────────────
        position_matrix: list[dict] = []

        for sym in _WATCHLIST:
            # Pull ticker-specific events + macro events in the next 60 days
            ticker_events = sorted(
                [e for e in calendar_events
                 if e["date"] >= today_str
                 and (sym in e.get("tickers", []) or e["category"] == "MACRO")],
                key=lambda x: x["date"],
            )
            nxt = ticker_events[0] if ticker_events else None
            dte = int((pd.Timestamp(nxt["date"]) - today).days) if nxt else None

            risk_level = "NORMAL"
            risk_tags: list[str] = []
            rec = "No near-term catalyst — manage theta decay and hold position."

            if nxt:
                cat = nxt["category"]
                ev = nxt["event"]

                if cat == "EARNINGS":
                    risk_tags.append("IV Crush")
                    if dte is not None and dte <= 3:
                        risk_level = "HIGH"
                        rec = (f"Earnings in {dte}d — close all short options before print "
                               "to avoid IV crush on the short leg.")
                    elif dte is not None and dte <= 14:
                        risk_level = "HIGH"
                        rec = (f"Earnings in {dte}d — evaluate rolling the short call/put "
                               "to a lower delta strike or to the month after.")
                    else:
                        risk_level = "MEDIUM"
                        rec = f"Earnings in {dte}d — monitor IV expansion as we approach print."

                elif cat == "LIQUIDITY":
                    risk_tags.append("Liquidity Drain")
                    if dte is not None and dte <= 3 and "CODE_RED" in ev:
                        risk_level = "HIGH"
                        rec = ("Code Red T-Bill settlement within 3d — reduce net delta, "
                               "raise cash buffer, and tighten stops on all short puts.")
                    elif dte is not None and dte <= 7:
                        risk_level = "MEDIUM"
                        rec = (f"Treasury settlement in {dte}d — monitor market-wide "
                               "de-risking; adjust only if position delta exceeds comfort.")
                    else:
                        rec = f"Treasury settlement in {dte}d — no immediate action; watch RRP drawdown trend."

                elif cat == "MACRO" and "FOMC" in ev:
                    risk_tags.append("Rate Shock")
                    if dte is not None and dte <= 3:
                        risk_level = "HIGH"
                        rec = ("FOMC within 3d — close gamma-heavy positions; "
                               "hold only high-theta, far-OTM spreads through the event.")
                    elif dte is not None and dte <= 10:
                        risk_level = "MEDIUM"
                        rec = (f"FOMC in {dte}d — consider buying a cheap OTM protective "
                               "put to cap downside on any short-put exposure.")
                    else:
                        rec = f"FOMC in {dte}d — no action; standard management."

                elif cat == "MACRO" and "CPI" in ev:
                    risk_tags.append("Macro Vol")
                    risk_level = "MEDIUM" if dte is not None and dte <= 3 else "LOW"
                    rec = (f"CPI release in {dte}d — hold unless near the short strike; "
                           "CPI surprises create asymmetric vol spikes.")

                elif cat == "OPEX":
                    risk_tags.append("Pin Risk")
                    if dte is not None and dte <= 2:
                        risk_level = "HIGH"
                        rec = "OpEx Friday in ≤2d — close near-the-money legs or roll to next month now."
                    elif dte is not None and dte <= 5:
                        risk_level = "MEDIUM"
                        rec = f"OpEx in {dte}d — evaluate delta neutrality; gamma accelerating into expiry."
                    else:
                        rec = f"OpEx in {dte}d — standard theta management; no action required."

                elif cat == "COMMODITY" and sym == "TLN":
                    risk_tags.append("NatGas Vol")
                    risk_level = "MEDIUM"
                    rec = (f"EIA NatGas report in {dte}d — power-gen inputs can swing TLN "
                           "±3%; hold strike unless deep ITM.")

                elif cat == "DIVIDEND":
                    risk_tags.append("Assignment Risk")
                    risk_level = "LOW" if (dte is None or dte > 7) else "MEDIUM"
                    rec = (f"Ex-div in {dte}d — verify short calls are OTM; "
                           "early assignment if intrinsic value > dividend amount.")

            position_matrix.append({
                "ticker": sym,
                "strategy": _DEFAULT_STRATEGIES.get(sym, "—"),
                "next_event": nxt["event"] if nxt else "None in 60d",
                "event_date": nxt["date"] if nxt else None,
                "days_to_event": dte,
                "risk_level": risk_level,
                "risk_tags": risk_tags,
                "recommendation": rec,
            })

        # ── F. Insider Signals (Finnhub, if API key set) ────────────────────────
        insider_signals: list[dict] = []
        fhub_key = os.environ.get("FINNHUB_API_KEY", "")

        if fhub_key:
            from_date = (today - pd.DateOffset(days=3)).strftime("%Y-%m-%d")
            EXEC_ROLES = {"CEO", "CFO", "COO", "CTO", "President", "Chairman", "Director", "VP"}
            for sym in _WATCHLIST:
                try:
                    furl = (
                        f"https://finnhub.io/api/v1/stock/insider-transactions"
                        f"?symbol={sym}&from={from_date}&token={fhub_key}"
                    )
                    req = urllib.request.Request(
                        furl,
                        headers={"User-Agent": "Mozilla/5.0 (compatible; TradingDesk/1.0)"},
                    )
                    with urllib.request.urlopen(req, timeout=8) as r:
                        idata = _json.loads(r.read())

                    buys = [
                        tx for tx in idata.get("data", [])
                        if tx.get("transactionCode") == "P"
                        and any(role in (tx.get("reportedTitle") or "") for role in EXEC_ROLES)
                        and not tx.get("is10b51", False)
                    ]
                    if len(buys) >= 2:
                        total_val = sum(
                            float(b.get("transactionPrice", 0)) * int(b.get("share", 0))
                            for b in buys
                        )
                        insider_signals.append({
                            "ticker": sym,
                            "type": "CLUSTER_BUY",
                            "officer": f"{len(buys)} insiders (48h)",
                            "action": "Open Market Purchase",
                            "shares": sum(int(b.get("share", 0)) for b in buys),
                            "value_usd": round(total_val, 0),
                            "date": buys[0].get("filingDate", ""),
                            "is_cluster": True,
                            "note": (
                                "★ Cluster buy — structural support signal; "
                                "consider cash-secured put or PMCC entry"
                            ),
                        })
                except Exception as e:
                    warns.append(f"{sym} insider: {e}")
        else:
            warns.append("FINNHUB_API_KEY not set — insider signals disabled")

        return {
            "generated_at": pd.Timestamp.now().isoformat(),
            "watchlist": list(_WATCHLIST),
            "macro_traffic": macro_traffic,
            "treasury_drain": treasury_drain,
            "calendar": calendar_events,
            "position_matrix": position_matrix,
            "insider_signals": insider_signals,
            "warnings": warns,
        }

    try:
        result = await asyncio.to_thread(_build)
        _dashboard_cache["data"] = result
        _dashboard_cache["ts"] = now
        return result
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"dashboard error: {exc}") from exc


# ── Pairs Trading Thesis ──────────────────────────────────────────────────────

@app.post("/pairs/thesis")
async def pairs_thesis(request: Request) -> JSONResponse:
    """
    Generate (or relay) a trade thesis for a stat-arb pair.

    Body:
      {
        "pair_id":    "xom-cvx",
        "ticker":     "XOM / CVX",
        "sector":     "Energy",
        "z_score":    2.31,
        "half_life":  8,
        "coint_p":    0.012,
        "beta":       0.87,
        "score":      92,
        "draft":      "Optional seed text the client already has"
      }

    If an LLM provider is configured (OPENROUTER_API_KEY or ANTHROPIC_API_KEY),
    a fresh 150-word thesis is generated from the parameters.
    Otherwise the draft text passed from the frontend is echoed back so the
    typewriter effect on the client side still works without a key.
    """
    import json as _json_mod

    body: dict = await request.json()

    ticker   = body.get("ticker", "Unknown Pair")
    sector   = body.get("sector", "")
    z_score  = float(body.get("z_score", 0))
    halflife = int(body.get("half_life", 0))
    coint_p  = float(body.get("coint_p", 0.05))
    beta     = float(body.get("beta", 1.0))
    score    = int(body.get("score", 80))
    draft    = body.get("draft", "")

    sign = "+" if z_score >= 0 else ""
    entry = abs(z_score) >= 2.0

    # ── Try OpenRouter / Anthropic for a live thesis ──────────────────────
    or_key  = os.environ.get("OPENROUTER_API_KEY", "")
    ant_key = os.environ.get("ANTHROPIC_API_KEY", "")

    system_prompt = (
        "You are a quantitative analyst at a Medallion-style hedge fund. "
        "Write a concise, precise 120-150 word trade thesis in plain text "
        "(no markdown headers). Include: pair rationale, current z-score "
        "interpretation, cointegration assessment, and specific entry/exit guidance "
        "with sizing note. End with risk flags if relevant."
    )
    user_prompt = (
        f"Pair: {ticker} | Sector: {sector}\n"
        f"Z-Score: {sign}{z_score:.2f}σ ({'ENTRY TRIGGERED' if entry else 'WATCH — approaching'})\n"
        f"Engle-Granger p={coint_p:.3f} | OU half-life={halflife}d | Kalman β={beta:.2f} | Score={score}/100\n"
        "Write the trade thesis now."
    )

    thesis_text: str = draft  # fallback

    if or_key:
        try:
            import urllib.request as _ur2
            payload = _json_mod.dumps({
                "model": "openai/gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_prompt},
                ],
                "max_tokens": 300,
                "temperature": 0.5,
            }).encode()
            req = _ur2.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=payload,
                headers={
                    "Authorization": f"Bearer {or_key}",
                    "Content-Type":  "application/json",
                    "HTTP-Referer":  "http://localhost:3000",
                },
                method="POST",
            )
            with _ur2.urlopen(req, timeout=20) as resp:
                rdata = _json_mod.loads(resp.read())
            thesis_text = rdata["choices"][0]["message"]["content"].strip()
        except Exception:
            pass  # fall through to draft/Anthropic

    elif ant_key and thesis_text == draft:
        try:
            import urllib.request as _ur2
            payload = _json_mod.dumps({
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 300,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }).encode()
            req = _ur2.Request(
                "https://api.anthropic.com/v1/messages",
                data=payload,
                headers={
                    "x-api-key":         ant_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type":      "application/json",
                },
                method="POST",
            )
            with _ur2.urlopen(req, timeout=20) as resp:
                rdata = _json_mod.loads(resp.read())
            thesis_text = rdata["content"][0]["text"].strip()
        except Exception:
            pass

    return JSONResponse({"thesis": thesis_text, "source": "llm" if thesis_text != draft else "draft"})
