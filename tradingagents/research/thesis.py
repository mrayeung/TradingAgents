"""Thesis tracker and the rejected-names log.

Code, not an LLM. A thesis stores measurable kill criteria. The quarterly
check compares those criteria with fresh metrics. A thesis opened a year
earlier is due for review. Rejections from the numeric screen (or anywhere
else) are stored as ticker, reason, and revisit date.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_OPS = {
    "<": lambda actual, target: actual < target,
    "<=": lambda actual, target: actual <= target,
    ">": lambda actual, target: actual > target,
    ">=": lambda actual, target: actual >= target,
    "==": lambda actual, target: actual == target,
    "!=": lambda actual, target: actual != target,
}


def criterion_triggered(criterion: dict, metrics: dict) -> bool:
    """True when the live metric has crossed the kill threshold.

    A missing metric does not trigger: the quarterly job records it as
    unchecked rather than as a kill.
    """
    metric = criterion.get("metric")
    op = criterion.get("op")
    target = criterion.get("value")
    if metric not in metrics or op not in _OPS or target is None:
        return False
    actual = metrics[metric]
    if actual is None or isinstance(actual, bool):
        return False
    return bool(_OPS[op](float(actual), float(target)))


def _parse_day(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return datetime.strptime(value, "%Y-%m-%d").date()


class ThesisBook:
    """In-memory book with an optional JSONL rejected-names log."""

    def __init__(self, rejected_log_path: str | Path | None = None):
        self.path = Path(rejected_log_path) if rejected_log_path else None
        self.rejections: list[dict[str, Any]] = []
        self.theses: list[dict[str, Any]] = []
        if self.path and self.path.exists():
            self.rejections = self._read_log()

    def _read_log(self) -> list[dict[str, Any]]:
        rows = []
        if not self.path or not self.path.exists():
            return rows
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
        return rows

    def log_rejection(
        self,
        ticker: str,
        reason: str,
        revisit_date: str,
        **extra: Any,
    ) -> dict[str, Any]:
        row = {
            "ticker": ticker.strip().upper(),
            "reason": reason,
            "revisit_date": revisit_date,
            **extra,
        }
        self.rejections.append(row)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
        return row

    def log_screen_rejections(self, rows: list, *, as_of: str | None = None) -> list[dict]:
        written = []
        for row in rows:
            reason = "; ".join(row.reasons) if getattr(row, "reasons", None) else "rejected"
            written.append(
                self.log_rejection(
                    row.ticker,
                    reason,
                    row.revisit_date or "",
                    as_of=as_of,
                    basket=getattr(row, "basket", None),
                )
            )
        return written

    def open_thesis(
        self,
        ticker: str,
        kill_criteria: list[dict],
        opened_on: str,
        *,
        review_after_days: int = 365,
        memo: str = "",
    ) -> dict[str, Any]:
        thesis = {
            "ticker": ticker.strip().upper(),
            "kill_criteria": list(kill_criteria),
            "opened_on": opened_on,
            "review_after_days": int(review_after_days),
            "memo": memo,
        }
        self.theses.append(thesis)
        return thesis

    def quarterly_kill_check(self, metrics_by_ticker: dict[str, dict]) -> list[dict[str, Any]]:
        """Return theses whose kill criteria have fired on the supplied metrics."""
        flagged = []
        for thesis in self.theses:
            metrics = metrics_by_ticker.get(thesis["ticker"]) or metrics_by_ticker.get(
                thesis["ticker"].upper(), {}
            )
            triggered = [
                criterion
                for criterion in thesis["kill_criteria"]
                if criterion_triggered(criterion, metrics)
            ]
            if triggered:
                flagged.append({
                    "ticker": thesis["ticker"],
                    "triggered": triggered,
                    "opened_on": thesis["opened_on"],
                })
        return flagged

    def annual_reviews_due(self, as_of: str | date) -> list[dict[str, Any]]:
        """Theses whose age has reached ``review_after_days`` (default one year)."""
        day = _parse_day(as_of)
        due = []
        for thesis in self.theses:
            opened = _parse_day(thesis["opened_on"])
            horizon = int(thesis.get("review_after_days", 365))
            if day >= opened + timedelta(days=horizon):
                due.append({**thesis, "review_on": day.isoformat()})
        return due
