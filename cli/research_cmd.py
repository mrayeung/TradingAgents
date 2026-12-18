"""Research-universe CLI. Loads config/universe.csv and does not call an LLM."""

from __future__ import annotations

import os
from typing import Annotated

import typer

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.numeric_screen import ScreenResult, run_numeric_screen
from tradingagents.research.universe import append_universe_row, load_universe, universe_path


def register_research_command(app: typer.Typer) -> None:
    app.command("research")(research_universe)


def _parse_tickers(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    names = [part.strip().upper() for part in raw.split(",") if part.strip()]
    return names or None


def format_dry_run(result: ScreenResult, *, source: str) -> str:
    """Plain summary: pass/fail, the sector override, and FCF-yield rank."""
    rows = sorted(result.passed + result.rejected, key=lambda row: row.ticker)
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
        status = "pass" if row.passed else "fail"
        yield_text = "-" if row.fcf_yield is None else f"{row.fcf_yield:.4f}"
        detail = "" if row.passed else "; ".join(row.reasons)
        lines.append(f"{row.ticker:<12}{sector:<14}{status:<8}{yield_text:>10}  {detail}")
    ranked = sorted(
        (row for row in result.passed if row.fcf_yield is not None),
        key=lambda row: (-float(row.fcf_yield), row.ticker),
    )
    rank_text = ", ".join(f"{row.ticker} {row.fcf_yield:.4f}" for row in ranked) or "(none)"
    lines.append(f"passed {len(result.passed)}  failed {len(result.rejected)}")
    lines.append(f"fcf_yield rank: {rank_text}")
    return "\n".join(lines)


def _screen_source() -> str:
    if os.environ.get("EODHD_API_KEY"):
        return "eodhd"
    return "EODHD_API_KEY not set"


def _live_provider(ticker: str) -> dict:
    from tradingagents.dataflows.eodhd import fetch_fundamentals

    return fetch_fundamentals(ticker)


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
        result = run_numeric_screen(
            chosen,
            _live_provider,
            config=DEFAULT_CONFIG,
        )
        typer.echo(format_dry_run(result, source=_screen_source()))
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
