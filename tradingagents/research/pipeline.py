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

MemoFn = Callable[[ScreenRow], dict]


def _memo_record(row: ScreenRow, memo: dict, config: dict | None) -> dict[str, Any]:
    text = memo_to_text(memo)
    source = row.source_metrics()
    for key in ("fair_value_low", "fair_value_high", "cash_runway", "implied_odds"):
        if key in memo and isinstance(memo[key], (int, float)) and key not in source:
            source[key] = float(memo[key])
    # Source of truth for cited fundamentals is the screen, not the memo's
    # own echo of them. Drop memo echoes of screen fields if the caller put
    # the same number on the memo — fact check compares the prose.
    check = fact_check_memo(text, source, config=config)
    return {
        "ticker": row.ticker,
        "rating": memo.get("rating"),
        "score": memo.get("score"),
        "cluster": memo.get("cluster") or row.extra.get("cluster") or "unclustered",
        "speculative": bool(memo.get("speculative")),
        "catalyst": row.catalyst,
        "basket": row.basket,
        "fcf_yield": memo.get("fcf_yield", row.fcf_yield),
        "text": text,
        "fact_check": check.as_dict(),
        "source": source,
    }


def run_research_batch(
    tickers: list[str],
    provider,
    *,
    baskets: dict[str, str] | None = None,
    sectors: dict[str, str] | None = None,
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
    without a memo are screened but not ranked.
    """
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
        record = _memo_record(row, memo, config)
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
        },
        "cash_overlay": overlay,
        "memos": prepared,
        "fact_flagged": fact_flagged,
        "buy_list": ranked["buy_list"],
        "dropped": ranked["dropped"],
        "constraints": ranked.get("constraints", {}),
    }
