"""Research schedules.

Three jobs, read from config (``schedules``):

* ``on_demand`` — user adds names, then numeric screen, memos, fact check,
  and the batch ranked buy list. No clock.
* ``weekly_monday_preopen`` — Monday 08:30 America/New_York, before the
  09:30 cash open. Reprice FCF yields, flag kill criteria, refresh catalysts
  inside the next 30 days.
* ``quarterly_post_earnings_13f`` — first Monday on or after the 15th of
  February, May, August, and November (after earnings season and the 13F
  deadline). Full re-screen, then memos only for names that are new
  candidates.

Nothing here starts a thread on import. ``POST /research/schedules/{id}/run``
and ``ResearchScheduler.due`` are the entry points a cron process can call.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.research.numeric_screen import ScreenResult, coerce_metrics, run_numeric_screen
from tradingagents.research.thesis import ThesisBook


def _schedule_config(config: dict | None) -> dict[str, dict]:
    block = (config or {}).get("schedules")
    if isinstance(block, dict) and block:
        return block
    return default_schedules()


def default_schedules() -> dict[str, dict]:
    return {
        "on_demand": {
            "enabled": True,
            "cadence": "on_demand",
            "cron": None,
            "timezone": "America/New_York",
            "steps": [
                "numeric_screen",
                "analyst_memos",
                "fact_check",
                "batch_pm_ranked_buy_list",
            ],
        },
        "weekly_monday_preopen": {
            "enabled": True,
            "cadence": "weekly",
            "cron": "30 8 * * 1",
            "timezone": "America/New_York",
            "description": "Monday 08:30 America/New_York, before the 09:30 open",
            "steps": [
                "reprice_fcf_yields",
                "flag_triggered_kill_criteria",
                "refresh_catalysts_30d",
            ],
        },
        "quarterly_post_earnings_13f": {
            "enabled": True,
            "cadence": "quarterly",
            "cron": "30 8 15-21 2,5,8,11 1",
            "timezone": "America/New_York",
            "months": [2, 5, 8, 11],
            "day": 15,
            "weekday": 0,
            "description": (
                "First Monday on or after the 15th of Feb, May, Aug, and Nov, "
                "after earnings and 13F season"
            ),
            "steps": [
                "full_rescreen",
                "memos_for_new_candidates",
            ],
        },
    }


def schedule_definitions(config: dict | None = None) -> list[dict[str, Any]]:
    """Enabled and disabled definitions, in config order."""
    rows = []
    for name, spec in _schedule_config(config).items():
        rows.append({"id": name, **spec})
    return rows


def _monday_on_or_after(day: date) -> date:
    return day + timedelta(days=(0 - day.weekday()) % 7)


def quarterly_run_dates(year: int, config: dict | None = None) -> list[date]:
    spec = _schedule_config(config).get("quarterly_post_earnings_13f") or {}
    months = spec.get("months") or [2, 5, 8, 11]
    day = int(spec.get("day", 15))
    dates = []
    for month in months:
        dates.append(_monday_on_or_after(date(year, int(month), day)))
    return dates


def is_due(schedule_id: str, when: date | datetime, config: dict | None = None) -> bool:
    """Whether ``when`` is a run date for ``schedule_id``.

    Weekly: Monday. The clock (08:30) is the cron field; a date-only check
    is the weekday. Quarterly: the Monday-on-or-after-the-15th dates.
    On demand is never "due" from the clock.
    """
    spec = _schedule_config(config).get(schedule_id) or {}
    if not spec.get("enabled", True):
        return False
    day = when.date() if isinstance(when, datetime) else when
    cadence = spec.get("cadence")
    if cadence == "weekly":
        return day.weekday() == 0
    if cadence == "quarterly":
        return day in quarterly_run_dates(day.year, config)
    return False


def due_schedules(when: date | datetime, config: dict | None = None) -> list[str]:
    return [
        row["id"]
        for row in schedule_definitions(config)
        if row["id"] != "on_demand" and is_due(row["id"], when, config)
    ]


def next_preopen(when: datetime, config: dict | None = None) -> datetime:
    """Next Monday 08:30 in the schedule timezone, strictly after ``when``."""
    spec = _schedule_config(config)["weekly_monday_preopen"]
    zone = ZoneInfo(spec.get("timezone") or "America/New_York")
    local = when.astimezone(zone) if when.tzinfo else when.replace(tzinfo=zone)
    hour, minute = 8, 30
    cron = spec.get("cron") or "30 8 * * 1"
    parts = cron.split()
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        minute, hour = int(parts[0]), int(parts[1])
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while candidate <= local or candidate.weekday() != 0:
        candidate += timedelta(days=1)
        candidate = candidate.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate


def reprice_fcf_yields(
    positions: Iterable[dict],
    provider: Callable[[str], dict | None],
) -> list[dict[str, Any]]:
    """Refresh SBC-adjusted FCF yield for names already on the book."""
    rows = []
    for position in positions:
        ticker = str(position.get("ticker", "")).upper()
        metrics = coerce_metrics(provider(ticker))
        rows.append({
            "ticker": ticker,
            "previous_fcf_yield": position.get("fcf_yield"),
            "fcf_yield": metrics.get("fcf_yield"),
            "roic": metrics.get("roic"),
            "net_debt_to_ebitda": metrics.get("net_debt_to_ebitda"),
        })
    return rows


def refresh_catalysts(
    events: Iterable[dict],
    as_of: str | date,
    *,
    horizon_days: int = 30,
) -> list[dict[str, Any]]:
    """Catalysts whose event date falls inside the next ``horizon_days``."""
    start = as_of if isinstance(as_of, date) else datetime.strptime(as_of, "%Y-%m-%d").date()
    upcoming = []
    for event in events:
        event_day = datetime.strptime(event["event_date"], "%Y-%m-%d").date()
        delta = (event_day - start).days
        if 0 <= delta <= horizon_days:
            upcoming.append({**event, "days_until": delta})
    upcoming.sort(key=lambda row: row["days_until"])
    return upcoming


def run_weekly(
    *,
    positions: Iterable[dict],
    provider: Callable[[str], dict | None],
    book: ThesisBook,
    metrics_by_ticker: dict[str, dict],
    catalysts: Iterable[dict],
    as_of: str,
    horizon_days: int = 30,
) -> dict[str, Any]:
    """Monday pre-open job: reprice, kill-criteria flags, 30-day catalysts."""
    return {
        "schedule": "weekly_monday_preopen",
        "as_of": as_of,
        "fcf_yields": reprice_fcf_yields(positions, provider),
        "kill_criteria": book.quarterly_kill_check(metrics_by_ticker),
        "catalysts_30d": refresh_catalysts(catalysts, as_of, horizon_days=horizon_days),
    }


def new_candidates(screen: ScreenResult, existing: Iterable[str]) -> list[str]:
    """Names that passed the full re-screen and are not already candidates."""
    held = {ticker.upper() for ticker in existing}
    return [row.ticker for row in screen.passed if row.ticker not in held]


def run_quarterly(
    tickers: Iterable[str],
    provider: Callable[[str], dict | None],
    *,
    existing_candidates: Iterable[str],
    baskets: dict[str, str] | None = None,
    config: dict | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Full re-screen. Memos are for new candidates only; the caller runs those."""
    screen = run_numeric_screen(
        tickers,
        provider,
        baskets=baskets,
        config=config,
        as_of=as_of,
    )
    fresh = new_candidates(screen, existing_candidates)
    return {
        "schedule": "quarterly_post_earnings_13f",
        "as_of": screen.as_of,
        "screen": screen,
        "new_candidates": fresh,
        "memo_for": fresh,
    }
