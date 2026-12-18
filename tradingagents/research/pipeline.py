"""One research batch: screen, one cash overlay, memos, fact check, ranked list.

The analyst / debate LLMs are injected as ``memo_fn``. Tests pass a stub.
A production caller can point ``memo_fn`` at ``TradingAgentsGraph.propagate``
for each survivor. The overlay runs once, on the benchmark prices, not once
per ticker.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tradingagents.research.batch_pm import rank_buy_list
from tradingagents.research.cash_overlay import cash_overlay_from_prices, cash_overlay_from_result
from tradingagents.research.fact_check import fact_check_memo, memo_to_text
from tradingagents.research.flags import batch_pm_enabled
from tradingagents.research.numeric_screen import ScreenRow, run_numeric_screen
from tradingagents.research.thesis import ThesisBook
from tradingagents.research.universe import UniverseRow, resolve_universe_inputs

MemoFn = Callable[[ScreenRow], dict]


def _memo_record(
    row: ScreenRow,
    memo: dict,
    config: dict | None,
    meta: UniverseRow | None = None,
) -> dict[str, Any]:
    text = memo_to_text(memo)
    source = row.source_metrics()
    for key in ("fair_value_low", "fair_value_high", "cash_runway", "implied_odds"):
        if key in memo and isinstance(memo[key], (int, float)) and key not in source:
            source[key] = float(memo[key])
    # Source of truth for cited fundamentals is the screen, not the memo's
    # own echo of them. Drop memo echoes of screen fields if the caller put
    # the same number on the memo — fact check compares the prose.
    for key in (
        "memo_kpis",
        "kpi_group",
        "kpi_group_rule",
        "kpis",
        "valuation_model",
        "valuation_framework",
    ):
        if key in row.extra:
            source[key] = row.extra[key]
    for kpi in row.extra.get("kpis") or []:
        if not isinstance(kpi, dict) or kpi.get("stale"):
            continue
        value = kpi.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            source.setdefault(str(kpi.get("metric")), float(value))
    check = fact_check_memo(memo if isinstance(memo, dict) else text, source, config=config)
    return {
        "ticker": row.ticker,
        "rating": memo.get("rating"),
        "score": memo.get("score"),
        "cluster": memo.get("cluster") or (meta.cluster if meta else None) or row.extra.get("cluster") or "unclustered",
        "speculative": bool(memo["speculative"]) if "speculative" in memo else bool(meta and meta.is_speculative()),
        "tab": memo.get("tab") or (meta.tab if meta else None),
        "status": memo.get("status") or (meta.status if meta else None),
        "basket": memo.get("basket") or (meta.basket if meta else None) or row.basket,
        "catalyst": row.catalyst,
        "fcf_yield": memo.get("fcf_yield", row.fcf_yield),
        "text": text,
        "fact_check": check.as_dict(),
        "source": source,
        "reit_affo_check": row.extra.get("reit_affo_check"),
    }


def run_research_batch(
    tickers: list[str] | None,
    provider,
    *,
    baskets: dict[str, str] | None = None,
    sectors: dict[str, str] | None = None,
    universe_rows: list[UniverseRow] | None = None,
    config: dict | None = None,
    as_of: str | None = None,
    memo_fn: MemoFn | None = None,
    memos: dict[str, dict] | None = None,
    correlation: dict | None = None,
    benchmark_prices: list[float] | None = None,
    benchmark_result: Any = None,
    benchmark: str | None = None,
    book: ThesisBook | None = None,
    block_on_mismatch: bool | None = None,
) -> dict[str, Any]:
    """Screen the batch, overlay cash once, fact-check memos, rank survivors.

    ``memos`` is an optional precomputed map of ticker → memo for callers
    that already ran the analyst pod. ``memo_fn`` is used otherwise. Names
    without a memo are screened but not ranked. An empty ticker list is the
    master universe file.
    """
    tickers, baskets, meta_by_ticker = resolve_universe_inputs(
        tickers, baskets, config, universe_rows
    )
    screen = run_numeric_screen(
        tickers,
        provider,
        baskets=baskets,
        sectors=sectors,
        config=config,
        as_of=as_of,
    )
    if book is not None:
        book.log_screen_rejections(screen.rejected, as_of=screen.as_of)

    if benchmark_result is not None:
        overlay = cash_overlay_from_result(benchmark_result, config, benchmark=benchmark)
    elif benchmark_prices:
        overlay = cash_overlay_from_prices(benchmark_prices, config, benchmark=benchmark)
    else:
        overlay = {
            "applied": False,
            "reason": "no_benchmark_prices",
            "cash_target": None,
            "benchmark": benchmark or ((config or {}).get("quant_hmm") or {}).get("benchmark", "SPY"),
        }

    fact_block = (config or {}).get("fact_check") or {}
    if block_on_mismatch is None:
        block_on_mismatch = bool(fact_block.get("block_on_mismatch", True))

    prepared: list[dict] = []
    fact_flagged: list[dict] = []
    supplied = {key.upper(): value for key, value in (memos or {}).items()}
    for row in screen.passed:
        memo = supplied.get(row.ticker)
        if memo is None and memo_fn is not None:
            memo = memo_fn(row)
        if not memo:
            continue
        record = _memo_record(row, memo, config, meta_by_ticker.get(row.ticker))
        if record["fact_check"]["ok"] or not block_on_mismatch:
            prepared.append(record)
        else:
            fact_flagged.append(record)

    if batch_pm_enabled(config):
        ranked = rank_buy_list(prepared, correlation=correlation, config=config)
    else:
        ranked = {
            "buy_list": [],
            "dropped": prepared,
            "constraints": {},
            "reason": "portfolio_manager disabled",
        }

    return {
        "as_of": screen.as_of,
        "screen": {
            "passed": [row.ticker for row in screen.passed],
            "rejected": [
                {
                    "ticker": row.ticker,
                    "reason": "; ".join(row.reasons),
                    "revisit_date": row.revisit_date,
                }
                for row in screen.rejected
            ],
            "data_gap": [
                {"ticker": row.ticker, "reason": "; ".join(row.reasons)}
                for row in screen.data_gap
            ],
            "review": [
                {"ticker": row.ticker, "reason": "; ".join(row.reasons)}
                for row in screen.review
            ],
            "review_queue": [row.ticker for row in screen.review_queue],
        },
        "cash_overlay": overlay,
        "memos": prepared,
        "fact_flagged": fact_flagged,
        "buy_list": ranked["buy_list"],
        "dropped": ranked["dropped"],
        "constraints": ranked.get("constraints", {}),
    }
