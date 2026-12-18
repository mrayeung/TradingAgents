"""Research-universe CLI. Loads config/universe.csv and does not call an LLM."""

from __future__ import annotations

from typing import Annotated

import typer

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.research.universe import append_universe_row, load_universe, universe_path


def register_research_command(app: typer.Typer) -> None:
    app.command("research")(research_universe)


def research_universe(
    ticker: Annotated[str | None, typer.Option("--ticker", "-t", help="One name. Omit to print the master list.")] = None,
    tab: Annotated[str | None, typer.Option("--tab")] = None,
    cluster: Annotated[str | None, typer.Option("--cluster")] = None,
    status: Annotated[str | None, typer.Option("--status")] = None,
    basket: Annotated[str | None, typer.Option("--basket")] = None,
    append: Annotated[bool, typer.Option("--append", help="Append --ticker to the master universe.")] = False,
):
    """Load config/universe.csv. No LLM."""
    from cli.main import console

    path = universe_path(DEFAULT_CONFIG)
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
