"""Deterministic fact check of a research memo against source figures.

Every number that the memo attaches to a known metric is compared with the
verified record (SEC EDGAR companyfacts plus the EODHD EOD prior close). A
citation that disagrees by
more than the configured tolerance is a mismatch. Numbers that are not tied
to a known metric are left unchecked — there is nothing to verify them
against. The function never calls a model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Label in the memo → source key. Order matters: longer labels first so
# "net debt/ebitda" wins over a bare "ebitda" substring.
_LABELS: tuple[tuple[str, str], ...] = (
    ("common equity tier one", "cet1"),
    ("common equity tier 1", "cet1"),
    ("sbc-adjusted fcf yield", "fcf_yield"),
    ("sbc adjusted fcf yield", "fcf_yield"),
    ("free cash flow yield", "fcf_yield"),
    ("fcf yield", "fcf_yield"),
    ("return on tangible common equity", "rotce"),
    ("return on invested capital", "roic"),
    ("eps growth", "eps_growth"),
    ("rotce", "rotce"),
    ("roic", "roic"),
    ("net debt/ebitda", "net_debt_to_ebitda"),
    ("net debt to ebitda", "net_debt_to_ebitda"),
    ("nd/ebitda", "net_debt_to_ebitda"),
    ("cash runway", "cash_runway"),
    ("implied odds", "implied_odds"),
    ("fair value", "fair_value"),
    ("fair-value", "fair_value"),
    ("inventory days", "inventory_days"),
    ("gmroi", "gmroi"),
    ("nii/assets", "nii_to_assets"),
    ("nii / assets", "nii_to_assets"),
    ("rpo growth", "rpo_growth"),
    ("capex/revenue", "capex_to_revenue"),
    ("capex / revenue", "capex_to_revenue"),
    ("cet-1", "cet1"),
    ("cet1", "cet1"),
)

_REQUIRED_TOKENS = {
    "cet1": ("cet1", "cet-1", "common equity tier 1", "common equity tier one"),
}

_NUMBER = re.compile(r"(?<![\w.])(-?\d+(?:\.\d+)?)\s*(%|x)?(?![\w.])", re.IGNORECASE)


@dataclass
class FactMismatch:
    metric: str
    memo_value: float
    source_value: float
    context: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "memo_value": self.memo_value,
            "source_value": self.source_value,
            "context": self.context,
        }


@dataclass
class FactCheck:
    mismatches: list[FactMismatch] = field(default_factory=list)
    checked: list[dict[str, Any]] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.missing_required

    def as_text(self) -> str:
        if self.note and not self.checked and not self.mismatches and not self.missing_required:
            return self.note
        if not self.mismatches and not self.missing_required:
            return f"Fact check passed ({len(self.checked)} cited figure(s) matched source data)."
        lines = []
        if self.mismatches:
            lines.append("Fact check flagged mismatches:")
            for item in self.mismatches:
                lines.append(
                    f"- {item.metric}: memo {item.memo_value} vs source {item.source_value} "
                    f"({item.context!r})"
                )
        if self.missing_required:
            lines.append(
                "Fact check missing required memo fields: " + ", ".join(self.missing_required)
            )
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mismatches": [item.as_dict() for item in self.mismatches],
            "checked": list(self.checked),
            "missing_required": list(self.missing_required),
            "note": self.note,
        }


def missing_memo_fields(text: str, source: dict[str, Any] | None) -> list[str]:
    """Fields the memo must cite because XBRL did not supply them."""
    source = source or {}
    required = [str(item) for item in (source.get("memo_required_fields") or [])]
    if source.get("cet1_memo_required") and "cet1" not in required:
        required.append("cet1")
    lowered = text.lower()
    missing = []
    for name in required:
        tokens = _REQUIRED_TOKENS.get(name, (name.lower(),))
        if not any(token in lowered for token in tokens):
            missing.append(name)
    return missing


def _tolerances(config: dict | None) -> tuple[float, float]:
    block = (config or {}).get("fact_check") or {}
    return (
        float(block.get("relative_tolerance", 0.05)),
        float(block.get("absolute_tolerance", 0.005)),
    )


def memo_to_text(memo: Any) -> str:
    if memo is None:
        return ""
    if isinstance(memo, str):
        return memo
    if isinstance(memo, dict):
        parts: list[str] = []
        text = memo.get("text")
        if isinstance(text, str):
            parts.append(text)
        for key, value in memo.items():
            if key in {"ticker", "rating", "cluster", "speculative", "text", "score"}:
                continue
            if isinstance(value, (list, tuple)):
                parts.append(f"{key}: {'; '.join(str(item) for item in value)}")
            elif value is not None:
                parts.append(f"{key}: {value}")
        return "\n".join(parts)
    return str(memo)


def _scale(raw: float, unit: str | None, source: float) -> float:
    """Treat a percent sign as a fraction when the source looks like a ratio."""
    if unit == "%" or (unit is None and abs(source) <= 1.5 and abs(raw) > 1.5):
        return raw / 100.0
    return raw


def _close(cited: float, source: float, relative: float, absolute: float) -> bool:
    span = max(absolute, abs(source) * relative)
    return abs(cited - source) <= span


def _source_for(metric: str, source: dict[str, Any]) -> list[float]:
    if metric == "fair_value":
        values = []
        for key in ("fair_value", "fair_value_low", "fair_value_high"):
            if isinstance(source.get(key), (int, float)):
                values.append(float(source[key]))
        return values
    value = source.get(metric)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [float(value)]
    return []


def fact_check_memo(
    memo: Any,
    source: dict[str, Any] | None,
    *,
    config: dict | None = None,
    relative_tolerance: float | None = None,
    absolute_tolerance: float | None = None,
) -> FactCheck:
    """Compare cited figures in ``memo`` with ``source``.

    ``source`` keys are the screen / EODHD names (``fcf_yield``, ``roic``,
    ``net_debt_to_ebitda``, optional ``fair_value_low`` / ``fair_value_high``).
    """
    relative, absolute = _tolerances(config)
    if relative_tolerance is not None:
        relative = relative_tolerance
    if absolute_tolerance is not None:
        absolute = absolute_tolerance

    text = memo_to_text(memo)
    source = source or {}
    missing = missing_memo_fields(text, source)
    if not text.strip():
        return FactCheck(note="Fact check skipped: memo is empty.", missing_required=missing)
    if not source:
        return FactCheck(note="Fact check skipped: no source metrics bound.", missing_required=missing)

    result = FactCheck(missing_required=missing)
    lowered = text.lower()
    label_hits = _label_hits(lowered)
    seen_flags: set[tuple] = set()

    for clause_start, clause_end in _clause_spans(text):
        labels = [
            (idx, end, metric)
            for idx, end, metric in label_hits
            if clause_start <= idx and end <= clause_end
        ]
        numbers = [
            (clause_start + match.start(), clause_start + match.end(), match)
            for match in _NUMBER.finditer(text[clause_start:clause_end])
        ]
        # Each number binds to the nearest label inside this clause, so
        # "84.5% ROIC, 163.8% ROTCE" does not cross the comma.
        assigned: dict[int, tuple[int, tuple]] = {}
        for num_start, num_end, match in numbers:
            best_i = None
            best_dist = None
            for index, (idx, end, _metric) in enumerate(labels):
                if num_end <= idx:
                    dist = idx - num_end
                elif end <= num_start:
                    dist = num_start - end
                else:
                    dist = 0
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_i = index
            if best_i is None or best_dist is None:
                continue
            previous = assigned.get(best_i)
            if previous is None or best_dist < previous[0]:
                assigned[best_i] = (best_dist, (num_start, num_end, match))
        for index, (idx, end, metric) in enumerate(labels):
            pick = assigned.get(index)
            if pick is None:
                continue
            _dist, (num_start, num_end, match) = pick
            expected = _source_for(metric, source)
            if not expected:
                continue
            raw = float(match.group(1))
            unit = (match.group(2) or "").lower() or None
            cited = _scale(raw, unit, expected[0])
            matched = any(_close(cited, target, relative, absolute) for target in expected)
            left = min(idx, num_start)
            right = max(end, num_end)
            context = text[left:right].replace("\n", " ")
            record = {
                "metric": metric,
                "memo_value": cited,
                "source_value": expected[0] if len(expected) == 1 else expected,
                "context": context,
            }
            result.checked.append(record)
            if not matched:
                flag = (metric, round(cited, 6), round(float(expected[0]), 6))
                if flag in seen_flags:
                    continue
                seen_flags.add(flag)
                result.mismatches.append(
                    FactMismatch(
                        metric=metric,
                        memo_value=cited,
                        source_value=float(expected[0]),
                        context=context,
                    )
                )
    from tradingagents.research.sector_kpis import memo_citation_failures

    for item in memo_citation_failures(memo, source.get("memo_kpis") or []):
        context = f'{item}: missing a filing citation or "not disclosed"'
        result.checked.append(
            {
                "metric": "memo_kpi",
                "memo_value": 0.0,
                "source_value": 1.0,
                "context": context,
            }
        )
        result.mismatches.append(
            FactMismatch(
                metric="memo_kpi",
                memo_value=0.0,
                source_value=1.0,
                context=context,
            )
        )
    return result


def _clause_spans(text: str) -> list[tuple[int, int]]:
    """Spans split on comma, semicolon, period, newline, and parentheses."""
    spans: list[tuple[int, int]] = []
    start = 0
    for index, char in enumerate(text):
        if char in ",;\n()" or (
            char == "."
            and (index + 1 >= len(text) or not text[index + 1].isdigit())
        ):
            if index > start:
                spans.append((start, index))
            start = index + 1
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _label_hits(lowered: str) -> list[tuple[int, int, str]]:
    """Label spans that are not inside a longer token, longest label first."""
    hits: list[tuple[int, int, str]] = []
    taken: list[tuple[int, int]] = []
    for label, metric in _LABELS:
        start = 0
        while True:
            idx = lowered.find(label, start)
            if idx < 0:
                break
            end = idx + len(label)
            start = end
            before = lowered[idx - 1] if idx else ""
            after = lowered[end] if end < len(lowered) else ""
            if before.isalnum() or after.isalnum():
                continue
            if any(not (end <= lo or idx >= hi) for lo, hi in taken):
                continue
            hits.append((idx, end, metric))
            taken.append((idx, end))
    hits.sort(key=lambda item: item[0])
    return hits


def fact_check_node(state: dict) -> dict:
    """Graph node. Reads ``investment_plan`` and ``source_fundamentals``."""
    from tradingagents.dataflows.config import get_config

    source = state.get("source_fundamentals") or {}
    if not isinstance(source, dict):
        source = {}
    report = fact_check_memo(state.get("investment_plan", ""), source, config=get_config())
    return {"fact_check_report": report.as_text(), "fact_check": report.as_dict()}
