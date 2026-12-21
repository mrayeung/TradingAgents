"""Research-universe CLI. Loads config/universe.csv and does not call an LLM."""

from __future__ import annotations

import os
import time
from typing import Annotated

import typer

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.numeric_screen import (
    ScreenResult,
    debt_quality_counts,
    rank_passes_by_sector,
    run_numeric_screen,
    sector_outcome_counts,
    sector_rank_score,
)
from tradingagents.research.sector_kpis import format_kpi_detail
from tradingagents.research.tiers import select_tier2, tier2_top_n
from tradingagents.research.universe import append_universe_row, load_universe, universe_path


def register_research_command(app: typer.Typer) -> None:
    app.command("research")(research_universe)


def _parse_tickers(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    names = [part.strip().upper() for part in raw.split(",") if part.strip()]
    return names or None


def format_dry_run(result: ScreenResult, *, source: str, timing: dict | None = None) -> str:
    """Plain summary: pass/fail, the sector override, FCF-yield rank, and timing."""
    rows = sorted(result.all_rows(), key=lambda row: row.ticker)
    count = len(rows)
    lines = [
        (
            f"research dry-run  use_llm=false  names={count}  "
            f"as_of={result.as_of}  source={source}"
        ),
        f"{'ticker':<12}{'sector':<14}{'result':<8}{'fcf_yield':>10}  detail",
    ]
    for row in rows:
        sector = row.sector or "industrial"
        status = getattr(row, "outcome", "pass" if row.passed else "fail")
        yield_text = "-" if row.fcf_yield is None else f"{row.fcf_yield:.4f}"
        detail = "" if row.passed else "; ".join(row.reasons)
        if sector == "financials":
            detail = _bank_detail(row, detail)
        kpi_detail = format_kpi_detail(row.extra)
        if kpi_detail:
            detail = f"{detail} {kpi_detail}".strip()
        lines.append(f"{row.ticker:<12}{sector:<14}{status:<8}{yield_text:>10}  {detail}")
    lines.append(
        f"passed {len(result.passed)}  failed {len(result.rejected)}  "
        f"data_gap {len(result.data_gap)}  review {len(result.review)}  "
        f"excluded {len(result.excluded)}  not_investable {len(result.not_investable)}  "
        f"manual_coverage {len(result.manual_coverage)} needs second source"
    )
    lines.append("sector counts:")
    counts = sector_outcome_counts(result.all_rows())
    if not counts:
        lines.append("  (none)")
    for sector, bucket in counts:
        lines.append(
            f"  {sector}: pass {bucket['pass']}  fail {bucket['fail']}  "
            f"data_gap {bucket['data_gap']}  review {bucket['review']}"
        )
    lines.append("sector rank:")
    grouped = rank_passes_by_sector(result.passed)
    if not grouped:
        lines.append("  (none)")
    for sector, ordered in grouped:
        parts = []
        for index, row in enumerate(ordered, start=1):
            score = sector_rank_score(row)
            score_text = "-" if score is None else f"{score:.4f}"
            parts.append(f"{index} {row.ticker} {score_text}")
        lines.append(f"  {sector}: " + ", ".join(parts))
    promoted = select_tier2(result.passed, config=DEFAULT_CONFIG, as_of=result.as_of)
    lines.append(
        f"tier1_passers {len(result.passed)}  "
        f"tier2_promoted {len(promoted)}  "
        f"tier2_top_n_per_sector {tier2_top_n(DEFAULT_CONFIG)}"
    )
    if promoted:
        lines.append(
            "tier2: "
            + ", ".join(f"{item['ticker']}[{'+'.join(item['reasons'])}]" for item in promoted)
        )
    lanes = {}
    for item in promoted:
        lane = item.get("lane")
        if lane:
            lanes[str(lane)] = lanes.get(str(lane), 0) + 1
    if lanes:
        lines.append(
            "tier2_lanes "
            + "  ".join(f"{name} {lanes[name]}" for name in sorted(lanes))
        )
    from collections import Counter

    tier1_tabs = Counter(
        str((row.extra or {}).get("universe_tab") or row.sector or "industrial")
        for row in result.passed
    )
    tier2_tabs = Counter(str(item.get("tab") or "unset") for item in promoted)
    lines.append("tier counts by tab:")
    for tab in sorted(set(tier1_tabs) | set(tier2_tabs)):
        lines.append(f"  {tab}: tier1 {tier1_tabs[tab]}  tier2 {tier2_tabs[tab]}")
    from tradingagents.dataflows.eodhd import eodhd_stats

    stats = eodhd_stats()
    endpoint_text = ", ".join(
        f"{name}={count}" for name, count in sorted(stats["endpoints"].items())
    ) or "none"
    source_counts: dict[str, int] = {}
    for row in result.all_rows():
        label = str((row.extra or {}).get("price_source") or "unset")
        source_counts[label] = source_counts.get(label, 0) + 1
    source_text = "  ".join(f"{name}={count}" for name, count in sorted(source_counts.items()))
    lines.append(f"eodhd_calls {stats['calls']}  endpoints {endpoint_text}")
    lines.append(f"price_source {source_text}")
    price_only = sum(1 for row in result.all_rows() if (row.extra or {}).get("price_only_data_gap"))
    lines.append(f"price_only_data_gap {price_only}")
    quality = debt_quality_counts(result.all_rows())
    lines.append(
        "debt_quality good {good}  neutral {neutral}  bad {bad}  "
        "weak_debt_spread {weak_debt_spread}  debt_funded_payouts {debt_funded_payouts}  "
        "maturity_wall {maturity_wall}  leverage_creep {leverage_creep}  "
        "distribution_cut {distribution_cut}".format(**quality)
    )
    if timing:
        lines.append(
            "elapsed_s {elapsed_s:.3f}  universe_s {universe_s:.3f}  "
            "companyfacts_s {companyfacts_s:.3f}  eod_s {eod_s:.3f}  "
            "screen_s {screen_s:.3f}".format(**timing)
        )
        lines.append(
            "per_ticker_avg_s {per_ticker_avg_s:.3f}  extrapolated_421_s {extrapolated_421_s:.1f}".format(
                **timing
            )
        )
    return "\n".join(lines)


def _bank_detail(row, detail: str) -> str:
    extra = row.extra or {}
    bits = []
    if extra.get("valuation_tier"):
        bits.append(f"tier={extra['valuation_tier']}")
    ratio = extra.get("valuation_ratio")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
        bits.append(f"ratio={ratio:.2f}")
    if extra.get("excluded_from_new_buy_ranking"):
        bits.append("excluded_from_new_buy_ranking")
    for key in ("nii_yoy", "nii_3y_cagr", "nii_to_assets", "loan_growth_yoy", "deposit_growth_yoy"):
        value = extra.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            bits.append(f"{key}={value:.3f}")
    if extra.get("nii_declining") is True:
        bits.append("nii_declining")
    if extra.get("fast_loan_growth") is True:
        bits.append("fast_loan_growth")
    if extra.get("cet1_memo_required"):
        bits.append("cet1_memo_required")
    if not bits:
        return detail
    return (detail + " " if detail else "") + " ".join(bits)


def _screen_source() -> str:
    if os.environ.get("EODHD_API_KEY"):
        return "sec_edgar companyfacts + eodhd eod"
    return "sec_edgar companyfacts + eod prior close unavailable (EODHD_API_KEY not set)"


def _live_provider(ticker: str) -> dict:
    from tradingagents.research.metrics import load_verified_metrics

    return load_verified_metrics(ticker)


def _dry_run_timing(result: ScreenResult, *, universe_s: float, screen_s: float) -> dict:
    facts_s = 0.0
    eod_s = 0.0
    for row in result.all_rows():
        timings = row.extra.get("timings") or {}
        facts_s += float(timings.get("companyfacts_s") or 0.0)
        eod_s += float(timings.get("eod_s") or 0.0)
    count = len(result.all_rows())
    per_ticker = screen_s / count if count else 0.0
    return {
        "elapsed_s": universe_s + screen_s,
        "universe_s": universe_s,
        "companyfacts_s": facts_s,
        "eod_s": eod_s,
        "screen_s": screen_s,
        "per_ticker_avg_s": per_ticker,
        "extrapolated_421_s": universe_s + per_ticker * 421,
    }


def research_universe(
    ticker: Annotated[str | None, typer.Option("--ticker", "-t", help="One name. Omit to print the master list.")] = None,
    tickers: Annotated[str | None, typer.Option("--tickers", help="Comma-separated names for --dry-run. Default: the master universe.")] = None,
    tab: Annotated[str | None, typer.Option("--tab")] = None,
    cluster: Annotated[str | None, typer.Option("--cluster")] = None,
    status: Annotated[str | None, typer.Option("--status")] = None,
    basket: Annotated[str | None, typer.Option("--basket")] = None,
    append: Annotated[bool, typer.Option("--append", help="Append --ticker to the master universe.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Screen only. No LLM.")] = False,
):
    """Load config/universe.csv. No LLM. --dry-run screens and ranks FCF yield."""
    path = universe_path(DEFAULT_CONFIG)
    if dry_run:
        chosen = _parse_tickers(tickers) or _parse_tickers(ticker)
        universe_started = time.perf_counter()
        load_universe(path)
        universe_s = time.perf_counter() - universe_started
        screen_started = time.perf_counter()
        result = run_numeric_screen(
            chosen,
            _live_provider,
            config=DEFAULT_CONFIG,
        )
        screen_s = time.perf_counter() - screen_started
        typer.echo(
            format_dry_run(
                result,
                source=_screen_source(),
                timing=_dry_run_timing(result, universe_s=universe_s, screen_s=screen_s),
            )
        )
        return
    from cli.main import console

    if ticker and append:
        append_universe_row(
            path,
            ticker=ticker,
            tab=tab or "",
            cluster=cluster or "",
            status=status or "Candidate",
            basket=basket or "1",
        )
    rows = load_universe(path)
    if ticker:
        rows = [row for row in rows if row.ticker == ticker.strip().upper()]
    if not rows:
        console.print("[yellow]No universe rows.[/yellow]")
        return
    for row in rows:
        console.print(f"{row.ticker}\t{row.tab}\t{row.cluster}\t{row.status}\t{row.basket}")
