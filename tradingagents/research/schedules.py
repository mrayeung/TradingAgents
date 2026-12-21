"""Research schedules.

Research mode does not re-run LLM memos on a twice-daily clock. The jobs
are:

* ``on_demand`` — a name is added, then numeric screen, memos, fact check,
  and the batch ranked buy list. No clock.
* ``daily_code_only_reprice`` — every day, ``use_llm: false``. Reprice FCF
  yields and flag a buy-threshold cross or a kill criterion.
* ``daily_tier0_code_screen`` — every day, ``use_llm: false``. Deterministic
  Tier 0 numeric screen only.
* ``event_driven_memo`` — a new LLM memo only when a Holding or Candidate
  reports earnings or has a dated catalyst. Not clock-due.
* ``weekly_monday_preopen`` — Monday 08:30 America/New_York, before the
  09:30 cash open.
* ``quarterly_post_earnings_13f`` — first Monday on or after the 20th of
  February, May, August, and November.
* ``research_weekly`` — Monday 03:00 America/Los_Angeles. Full Tier 0
  code screen, Tier 1 Flash triage, then Tier 2 promotion.
* ``midweek_tier2_triggers`` — Wednesday 18:00 America/Los_Angeles.
  Tier 2 only for tickers that match a filing, price-drop, or Basket 2
  catalyst trigger. Zero LLM calls when nothing triggers.
* ``research_nightly`` — disabled. Former 00:30 America/Los_Angeles
  nightly Tier 0 → 1 → 2 clock. Definition kept so it can be re-enabled.
* ``trading_desk_weekly`` — Monday 05:30 America/Los_Angeles, only when
  trading-desk mode is explicitly opted in.
* ``trading_desk_on_demand`` — desk lane with no clock, same opt-in.
* ``trading_desk_twice_daily`` — disabled. Former 05:30 and 12:30
  America/Los_Angeles weekday clocks. Definition kept so they can be
  re-enabled.

Nothing here starts a thread on import.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.research.flags import trading_agents_opted_in
from tradingagents.research.numeric_screen import ScreenResult, coerce_metrics, run_numeric_screen
from tradingagents.research.thesis import ThesisBook
from tradingagents.research.tiers import run_tiered_research
from tradingagents.research.triggers import run_midweek_tier2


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
            "use_llm": True,
            "cron": None,
            "timezone": "America/New_York",
            "description": "When a name is added",
            "steps": [
                "numeric_screen",
                "analyst_memos",
                "fact_check",
                "batch_pm_ranked_buy_list",
            ],
        },
        "daily_code_only_reprice": {
            "enabled": True,
            "cadence": "daily",
            "use_llm": False,
            "cron": "0 6 * * *",
            "timezone": "America/New_York",
            "buy_fcf_yield_threshold": 0.05,
            "description": "Code-only FCF reprice and threshold or kill-criterion flags",
            "steps": [
                "reprice_fcf_yields",
                "flag_buy_threshold",
                "flag_triggered_kill_criteria",
            ],
        },
        "daily_tier0_code_screen": {
            "enabled": True,
            "cadence": "daily",
            "use_llm": False,
            "cron": "0 6 * * *",
            "timezone": "America/Los_Angeles",
            "times": ["06:00"],
            "description": (
                "Daily 06:00 America/Los_Angeles. Deterministic Tier 0 code "
                "screen only. No LLM."
            ),
            "steps": ["tier0_code_screen"],
        },
        "event_driven_memo": {
            "enabled": True,
            "cadence": "event",
            "use_llm": True,
            "cron": None,
            "timezone": "America/New_York",
            "description": (
                "New LLM memo only when a Holding or Candidate reports earnings "
                "or has a dated catalyst"
            ),
            "steps": ["llm_memo_for_event"],
        },
        "weekly_monday_preopen": {
            "enabled": True,
            "cadence": "weekly",
            "cron": "30 8 * * 1",
            "timezone": "America/New_York",
            "weekday": 0,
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
            "cron": "30 8 20-26 2,5,8,11 1",
            "timezone": "America/New_York",
            "months": [2, 5, 8, 11],
            "day": 20,
            "weekday": 0,
            "description": (
                "First Monday on or after the 20th of Feb, May, Aug, and Nov, "
                "after earnings and 13F season"
            ),
            "steps": [
                "full_rescreen",
                "memos_for_new_candidates",
            ],
        },
        "research_weekly": {
            "enabled": True,
            "cadence": "weekly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "weekday": 0,
            "times": ["03:00"],
            "cron": "0 3 * * 1",
            "concurrency": 8,
            "description": (
                "Monday 03:00 America/Los_Angeles, on Friday's closes and before "
                "the Monday 05:30 desk run. Tier 0 code screen, "
                "Tier 1 Flash triage, Tier 2 promotion."
            ),
            "steps": [
                "tier0_code_screen",
                "tier1_flash_triage",
                "tier2_promote",
            ],
        },
        "midweek_tier2_triggers": {
            "enabled": True,
            "cadence": "midweek",
            "use_llm": True,
            "trigger_only": True,
            "timezone": "America/Los_Angeles",
            "weekday": 2,
            "times": ["18:00"],
            "cron": "0 18 * * 3",
            "price_drop_pct": 0.10,
            "catalyst_window_days": 7,
            "description": (
                "Wednesday 18:00 America/Los_Angeles. Tier 2 only for tickers "
                "with a new 10-K/10-Q, a >=10% weekly price drop, or a Basket 2 "
                "catalyst within 7 days. Zero LLM calls when none trigger."
            ),
            "steps": [
                "evaluate_midweek_triggers",
                "tier2_triggered_only",
            ],
        },
        "research_nightly": {
            "enabled": False,
            "cadence": "nightly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "times": ["00:30"],
            "cron": "30 0 * * *",
            "concurrency": 8,
            "description": (
                "DISABLED. Former 00:30 America/Los_Angeles nightly clock. "
                "Tier 0 code screen, Tier 1 Flash triage, Tier 2 promotion. "
                "Re-enable by setting enabled: true."
            ),
            "steps": [
                "tier0_code_screen",
                "tier1_flash_triage",
                "tier2_promote",
            ],
        },
        "trading_desk_weekly": {
            "enabled": True,
            "requires_trading_desk": True,
            "cadence": "weekly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "weekday": 0,
            "times": ["05:30"],
            "cron": "30 5 * * 1",
            "description": (
                "Monday 05:30 America/Los_Angeles trading-desk pass. "
                "Requires an explicit trading-desk opt-in."
            ),
            "steps": ["trading_desk_llm_pass"],
        },
        "trading_desk_on_demand": {
            "enabled": True,
            "requires_trading_desk": True,
            "cadence": "on_demand",
            "use_llm": True,
            "cron": None,
            "timezone": "America/Los_Angeles",
            "description": (
                "On-demand trading-desk pass. Requires an explicit "
                "trading-desk opt-in. No clock."
            ),
            "steps": ["trading_desk_llm_pass"],
        },
        "trading_desk_twice_daily": {
            "enabled": False,
            "requires_trading_desk": True,
            "cadence": "twice_daily",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "times": ["05:30", "12:30"],
            "cron": ["30 5 * * 1-5", "30 12 * * 1-5"],
            "description": (
                "DISABLED. Former 5:30 AM PT pre-open and 12:30 PM PT early "
                "afternoon clocks. Re-enable by setting enabled: true."
            ),
            "steps": ["trading_desk_llm_pass"],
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
    day = int(spec.get("day", 20))
    dates = []
    for month in months:
        dates.append(_monday_on_or_after(date(year, int(month), day)))
    return dates


def _schedule_enabled(spec: dict, config: dict | None) -> bool:
    """Honor ``enabled: false`` first. Desk clocks also need an opt-in."""
    if not bool(spec.get("enabled", True)):
        return False
    if spec.get("requires_trading_desk"):
        return trading_agents_opted_in(config)
    return True


def _local_when(when: datetime, spec: dict) -> datetime:
    zone = ZoneInfo(spec.get("timezone") or "America/Los_Angeles")
    return when.astimezone(zone) if when.tzinfo else when.replace(tzinfo=zone)


def _slot_matches(when: date | datetime, spec: dict) -> bool:
    """Date-only checks skip the clock. Datetimes must land on a listed time."""
    times = spec.get("times") or []
    if not times or not isinstance(when, datetime):
        return True
    local = _local_when(when, spec)
    slot = f"{local.hour:02d}:{local.minute:02d}"
    return slot in set(times)


def _local_day(when: date | datetime, spec: dict) -> date:
    if isinstance(when, datetime) and spec.get("timezone"):
        return _local_when(when, spec).date()
    return when.date() if isinstance(when, datetime) else when


def is_due(schedule_id: str, when: date | datetime, config: dict | None = None) -> bool:
    """Whether ``when`` is a run date for ``schedule_id``.

    Weekly: the configured weekday (Monday unless ``weekday`` is set).
    Mid-week: Wednesday unless ``weekday`` is set. Quarterly: the Monday
    on or after the 20th. Daily: every calendar day. Nightly and
    twice-daily clocks need a datetime on a listed slot. Disabled
    schedules, on-demand jobs, and event-driven memos are never due.
    """
    spec = _schedule_config(config).get(schedule_id) or {}
    if not _schedule_enabled(spec, config):
        return False
    day = _local_day(when, spec)
    cadence = spec.get("cadence")
    if cadence == "daily":
        return _slot_matches(when, spec)
    if cadence in {"weekly", "midweek"}:
        weekday = spec.get("weekday")
        if weekday is None:
            weekday = 2 if cadence == "midweek" else 0
        if day.weekday() != int(weekday):
            return False
        return _slot_matches(when, spec)
    if cadence == "quarterly":
        return day in quarterly_run_dates(day.year, config)
    if cadence in {"twice_daily", "nightly"}:
        if not isinstance(when, datetime):
            return False
        local = _local_when(when, spec)
        slot = f"{local.hour:02d}:{local.minute:02d}"
        times = set(spec.get("times") or [])
        if slot not in times:
            return False
        if cadence == "twice_daily":
            return local.weekday() < 5
        return True
    return False


def due_schedules(when: date | datetime, config: dict | None = None) -> list[str]:
    return [
        row["id"]
        for row in schedule_definitions(config)
        if row.get("cadence") not in {"on_demand", "event"} and is_due(row["id"], when, config)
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


def run_daily_tier0(
    tickers: Iterable[str] | None,
    provider: Callable[[str], dict | None],
    *,
    baskets: dict[str, str] | None = None,
    config: dict | None = None,
    as_of: str | None = None,
    sectors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Daily Tier 0 numeric screen. Makes no LLM call."""
    screen = run_numeric_screen(
        list(tickers) if tickers is not None else None,
        provider,
        baskets=baskets,
        config=config,
        as_of=as_of,
        sectors=sectors,
    )
    return {
        "schedule": "daily_tier0_code_screen",
        "as_of": screen.as_of,
        "use_llm": False,
        "llm_calls": 0,
        "screen": screen,
    }


def run_weekly_research(
    tickers: list[str] | None,
    provider,
    *,
    config: dict | None = None,
    as_of: str | None = None,
    flash_fn: Callable | None = None,
    tier2_fn: Callable | None = None,
    prior: dict[str, dict] | None = None,
    catalysts: list[dict] | None = None,
    artifact_dir: str | None = None,
    top_n: int | None = None,
    sectors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Monday weekly full Tier 0 → 1 → 2 research lane."""
    result = run_tiered_research(
        tickers,
        provider,
        config=config,
        as_of=as_of,
        flash_fn=flash_fn,
        tier2_fn=tier2_fn,
        prior=prior,
        catalysts=catalysts,
        artifact_dir=artifact_dir,
        top_n=top_n,
        sectors=sectors,
    )
    result["schedule"] = "research_weekly"
    return result


def run_midweek_tier2_schedule(
    tickers: Iterable[str],
    **kwargs: Any,
) -> dict[str, Any]:
    """Wednesday trigger-only Tier 2. See ``run_midweek_tier2``."""
    return run_midweek_tier2(tickers, **kwargs)
