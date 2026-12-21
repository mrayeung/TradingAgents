#!/usr/bin/env python3
"""Weekly research screen for the Mac mini.

Valuation v2 is on for this process only. EODHD and Alpha Vantage stay off
unless ``--enable-eodhd`` or ``--enable-alpha-vantage`` is passed. Results
go to ``~/tradingagents-results/``. ``--dry-run`` writes the layout and
does not screen.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from tradingagents.research.weekly_run import default_results_root, run_weekly


def _parse_tickers(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    names = [part.strip().upper() for part in raw.split(",") if part.strip()]
    return names or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Weekly Mac mini research screen.")
    parser.add_argument("--dry-run", action="store_true", help="Write paths and summary only. No screen, no LLM.")
    parser.add_argument("--tickers", default="", help="Comma-separated tickers. Default: the master universe.")
    parser.add_argument("--results-root", default="", help="Override ~/tradingagents-results.")
    parser.add_argument("--as-of", default="", help="As-of date YYYY-MM-DD. Default: today.")
    parser.add_argument("--enable-eodhd", action="store_true", help="Keep EODHD_API_KEY if it is already set.")
    parser.add_argument(
        "--enable-alpha-vantage",
        action="store_true",
        help="Keep ALPHA_VANTAGE_API_KEY if it is already set.",
    )
    args = parser.parse_args(argv)
    root = Path(args.results_root).expanduser() if args.results_root else default_results_root()
    summary = run_weekly(
        dry_run=args.dry_run,
        tickers=_parse_tickers(args.tickers),
        results_root=root,
        as_of=args.as_of or None,
        enable_eodhd=args.enable_eodhd,
        enable_alpha_vantage=args.enable_alpha_vantage,
    )
    print(
        f"weekly screen as_of={summary['as_of']} dry_run={summary['dry_run']} "
        f"screen={summary['screen']} memos={summary['memos']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
