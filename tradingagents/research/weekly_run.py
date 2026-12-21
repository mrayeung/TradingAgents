"""Weekly Mac mini screen runner.

The repo default leaves ``TRADINGAGENTS_VALUATION_V2`` unset. This runner
turns it on for its own process (``all``), drops EODHD and Alpha Vantage
unless the operator opts in, and writes the screen plus Tier 2 packets
under ``~/tradingagents-results/``.

``--dry-run`` writes the directory layout and a summary without screening
and without an LLM call.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

_ENV_KEYS = ("TRADINGAGENTS_VALUATION_V2", "EODHD_API_KEY", "ALPHA_VANTAGE_API_KEY")


def default_results_root() -> Path:
    return Path.home() / "tradingagents-results"


def weekly_paths(results_root: Path, day: str) -> dict[str, Path]:
    root = Path(results_root)
    return {
        "screen": root / "screens" / f"{day}.md",
        "memos": root / "memos" / day,
        "summary": root / "summary.json",
        "log": root / "logs" / f"{day}.log",
    }


def apply_weekly_env(*, enable_eodhd: bool, enable_alpha_vantage: bool) -> dict[str, str | None]:
    """Set v2 on for this process and drop the two vendor keys unless enabled.

    Returns the previous values so the caller can restore them. The repo
    default is unchanged because this never writes a config file.
    """
    previous = {key: os.environ.get(key) for key in _ENV_KEYS}
    os.environ["TRADINGAGENTS_VALUATION_V2"] = "all"
    if not enable_eodhd:
        os.environ.pop("EODHD_API_KEY", None)
    if not enable_alpha_vantage:
        os.environ.pop("ALPHA_VANTAGE_API_KEY", None)
    return previous


def restore_env(previous: dict[str, str | None]) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _summary(
    *,
    day: str,
    dry_run: bool,
    tickers: list[str] | None,
    paths: dict[str, Path],
    enable_eodhd: bool,
    enable_alpha_vantage: bool,
    promoted: int = 0,
    memos_written: int = 0,
) -> dict[str, Any]:
    return {
        "as_of": day,
        "dry_run": dry_run,
        "valuation_v2": "all",
        "eodhd_enabled": enable_eodhd,
        "alpha_vantage_enabled": enable_alpha_vantage,
        "tickers": tickers,
        "screen": str(paths["screen"]),
        "memos": str(paths["memos"]),
        "log": str(paths["log"]),
        "promoted": promoted,
        "memos_written": memos_written,
    }


def _write_log(path: Path, lines: Iterable[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    body = "\n".join(f"{stamp} {line}" for line in lines) + "\n"
    path.write_text(body, encoding="utf-8")


def _write_outputs(paths: dict[str, Path], report: str, summary: dict[str, Any], log_lines: list[str]) -> None:
    paths["screen"].parent.mkdir(parents=True, exist_ok=True)
    paths["memos"].mkdir(parents=True, exist_ok=True)
    paths["screen"].write_text(report, encoding="utf-8")
    paths["summary"].write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    _write_log(paths["log"], log_lines)


def render_dry_run_report(*, day: str, tickers: list[str] | None, enable_eodhd: bool, enable_alpha_vantage: bool) -> str:
    scope = "the master universe" if not tickers else ", ".join(tickers)
    eodhd = "enabled" if enable_eodhd else "unset"
    alpha = "enabled" if enable_alpha_vantage else "unset"
    return (
        f"# Weekly screen {day} (dry run)\n\n"
        "No screen and no LLM call were made.\n\n"
        "- TRADINGAGENTS_VALUATION_V2: all (this process only; the repo default stays off)\n"
        f"- EODHD_API_KEY: {eodhd}\n"
        f"- ALPHA_VANTAGE_API_KEY: {alpha}\n"
        f"- Scope: {scope}\n"
        f"- Tier 2 memos directory: memos/{day}/\n"
    )


def _memo_packet(item: dict[str, Any], row_extra: dict | None) -> str:
    extra = row_extra or {}
    payload = extra.get("valuation_v2")
    if not isinstance(payload, dict):
        valuation = extra.get("valuation")
        outputs = valuation.get("outputs") if isinstance(valuation, dict) else {}
        nested = outputs.get("valuation_v2") if isinstance(outputs, dict) else None
        payload = nested if isinstance(nested, dict) else {}
    lines = [
        f"# {item.get('ticker')} Tier 2 packet",
        "",
        f"- Lane: {item.get('lane') or 'legacy'}",
        f"- Tab: {item.get('tab')}",
        f"- Universe tab: {item.get('universe_tab') or item.get('tab')}",
        f"- Reasons: {', '.join(item.get('reasons') or [])}",
        f"- Rating: {item.get('rating') or payload.get('rating') or 'n/a'}",
        f"- Margin of safety: {item.get('margin_of_safety') if item.get('margin_of_safety') is not None else 'n/a'}",
        "",
        "Code packet only. This runner does not call the analyst LLMs.",
    ]
    if payload:
        from tradingagents.research.valuation_v2 import format_text

        lines.extend(["", format_text(payload)])
    if extra:
        from tradingagents.research.metrics import format_verified_metrics

        lines.extend(["", format_verified_metrics(extra)])
    return "\n".join(lines) + "\n"


def render_screen_report(result: dict[str, Any], *, day: str) -> str:
    """Markdown screen with the DCF v2 lane and the Non-DCF lane separated."""
    screen = result.get("screen")
    tier2 = (result.get("tier2") or {}).get("promoted") or []
    passed = list(getattr(screen, "passed", []) or [])
    lines = [
        f"# Weekly screen {day}",
        "",
        f"Passed: {len(passed)}",
        f"Tier 2 promoted: {len(tier2)}",
        "",
        "## DCF v2",
        "",
    ]
    dcf = [item for item in tier2 if item.get("lane") == "dcf"]
    non_dcf = [item for item in tier2 if item.get("lane") == "non_dcf"]
    legacy = [item for item in tier2 if not item.get("lane")]
    if not dcf:
        lines.append("No DCF name cleared the Valuation v2 rating gate.")
    for item in dcf:
        mos = item.get("margin_of_safety")
        mos_text = "n/a" if not isinstance(mos, (int, float)) else f"{float(mos):.1%}"
        lines.append(
            f"- {item['ticker']} {item.get('rating')} "
            f"MoS {mos_text} ({item.get('universe_tab')})"
        )
    lines.extend(["", "## Non-DCF", ""])
    if not non_dcf:
        lines.append("No non-DCF name was promoted on the legacy ranking.")
    for item in non_dcf:
        lines.append(
            f"- {item['ticker']} [{'+'.join(item.get('reasons') or [])}] "
            f"universe tab {item.get('universe_tab')}"
        )
    if legacy:
        lines.extend(["", "## Legacy (v2 off)", ""])
        for item in legacy:
            lines.append(f"- {item['ticker']} tab {item.get('tab')} [{'+'.join(item.get('reasons') or [])}]")
    lines.append("")
    return "\n".join(lines)


def run_weekly(
    *,
    dry_run: bool = False,
    tickers: list[str] | None = None,
    results_root: Path | None = None,
    as_of: str | None = None,
    enable_eodhd: bool = False,
    enable_alpha_vantage: bool = False,
) -> dict[str, Any]:
    """Write the weekly artifacts. Restores the process environment afterward."""
    day = (as_of or date.today().isoformat())[:10]
    root = Path(results_root) if results_root is not None else default_results_root()
    paths = weekly_paths(root, day)
    names = [str(ticker).strip().upper() for ticker in (tickers or []) if str(ticker).strip()] or None
    previous = apply_weekly_env(
        enable_eodhd=enable_eodhd, enable_alpha_vantage=enable_alpha_vantage
    )
    try:
        if dry_run:
            summary = _summary(
                day=day,
                dry_run=True,
                tickers=names,
                paths=paths,
                enable_eodhd=enable_eodhd,
                enable_alpha_vantage=enable_alpha_vantage,
            )
            report = render_dry_run_report(
                day=day,
                tickers=names,
                enable_eodhd=enable_eodhd,
                enable_alpha_vantage=enable_alpha_vantage,
            )
            _write_outputs(
                paths,
                report,
                summary,
                ["dry-run", f"tickers={names or 'universe'}", f"screen={paths['screen']}"],
            )
            return summary

        from tradingagents.default_config import DEFAULT_CONFIG
        from tradingagents.research.metrics import load_verified_metrics
        from tradingagents.research.schedules import run_weekly_research

        result = run_weekly_research(
            names,
            load_verified_metrics,
            config=DEFAULT_CONFIG,
            as_of=day,
            artifact_dir=str(paths["memos"]),
        )
        promoted = list((result.get("tier2") or {}).get("promoted") or [])
        by_ticker = {}
        screen = result.get("screen")
        for row in list(getattr(screen, "passed", []) or []):
            by_ticker[row.ticker] = row
        written = 0
        for item in promoted:
            row = by_ticker.get(item.get("ticker"))
            extra = dict(row.extra) if row is not None else {}
            memo_path = paths["memos"] / f"{item['ticker']}.md"
            memo_path.parent.mkdir(parents=True, exist_ok=True)
            memo_path.write_text(_memo_packet(item, extra), encoding="utf-8")
            written += 1
        summary = _summary(
            day=day,
            dry_run=False,
            tickers=names,
            paths=paths,
            enable_eodhd=enable_eodhd,
            enable_alpha_vantage=enable_alpha_vantage,
            promoted=len(promoted),
            memos_written=written,
        )
        _write_outputs(
            paths,
            render_screen_report(result, day=day),
            summary,
            [f"promoted={len(promoted)}", f"memos={written}", f"screen={paths['screen']}"],
        )
        return summary
    finally:
        restore_env(previous)
