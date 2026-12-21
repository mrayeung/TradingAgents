"""FRED (Federal Reserve Economic Data) macro vendor.

Fetches macroeconomic time series — policy rates, Treasury yields, inflation,
labor, growth — from the St. Louis Fed's free API. Used by the news analyst to
ground macro commentary in actual numbers rather than headlines alone.

A free API key (https://fred.stlouisfed.org/docs/api/api_key.html) is read from
``FRED_API_KEY``; if it is unset the vendor raises ``FredNotConfiguredError`` so
the routing layer treats it as "unavailable" rather than a hard crash.
"""
import json
import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytz
import requests

from tradingagents.dataflows.feed_telemetry import note_cache_hit, note_live_call
from tradingagents.runtime.retry_policy import call_with_retry, raise_if_retryable

from .config import get_config
from .errors import VendorNotConfiguredError

logger = logging.getLogger(__name__)

FRED_API_BASE = "https://api.stlouisfed.org/fred"

# FRED's realtime clock runs on US Central (St. Louis Fed). It rejects a
# realtime date in its own future with a 400, so the vintage pin is clamped to
# this rather than the caller's local date (#1275). pytz (already a dependency)
# bundles its own tz database, so this works where system tzdata is absent.
FRED_TZ = pytz.timezone("America/Chicago")

# Network timeout (seconds) so a stalled request can't hang the agents,
# mirroring the Alpha Vantage client.
REQUEST_TIMEOUT = 30

# Default trailing window when the caller does not specify one. A year captures
# the trend and the year-over-year base for most monthly/quarterly series.
DEFAULT_LOOKBACK_DAYS = 365

# Rows cap for the rendered table: recent values matter most for a decision, and
# daily series (yields, VIX) over a long window would otherwise flood context.
MAX_ROWS = 40

# Policy-rate aliases do not use the monthly FEDFUNDS average. That series
# lags an FOMC move by a full month (a 4.00–4.25% target still printed as
# 3.88% while the monthly average caught up). The live report is the target
# range plus the daily effective rate.
FED_FUNDS_ALIASES = frozenset({"fed_funds_rate", "federal_funds_rate", "fed_funds"})
FED_FUNDS_REPORT_ID = "FED_FUNDS_TARGET"
FED_FUNDS_TARGET_LOWER = "DFEDTARL"
FED_FUNDS_TARGET_UPPER = "DFEDTARU"
FED_FUNDS_EFFECTIVE = "EFFR"
FED_FUNDS_EFFECTIVE_FALLBACK = "DFF"
FED_FUNDS_COMPONENTS = (
    FED_FUNDS_TARGET_LOWER,
    FED_FUNDS_TARGET_UPPER,
    FED_FUNDS_EFFECTIVE,
    FED_FUNDS_EFFECTIVE_FALLBACK,
)
# Refresh a same-day fed-funds cache after the statement, and on a short TTL
# so a morning read cannot outlive the afternoon decision.
FED_FUNDS_CACHE_TTL = timedelta(hours=6)
FOMC_STATEMENT_HOUR_ET = 14
FOMC_TZ = pytz.timezone("America/New_York")
# Decision (statement) dates. 2026 matches the desk calendar. A meeting that
# is not on this list still expires through the 6-hour TTL above.
FOMC_DECISION_DATES = (
    "2024-01-31",
    "2024-03-20",
    "2024-05-01",
    "2024-06-12",
    "2024-07-31",
    "2024-09-18",
    "2024-11-07",
    "2024-12-18",
    "2025-01-29",
    "2025-03-19",
    "2025-05-07",
    "2025-06-18",
    "2025-07-30",
    "2025-09-17",
    "2025-10-29",
    "2025-12-10",
    "2026-01-29",
    "2026-03-18",
    "2026-05-07",
    "2026-06-18",
    "2026-07-30",
    "2026-09-17",
    "2026-10-29",
    "2026-12-10",
)

# Curated human-friendly aliases -> FRED series IDs. Anything not listed is used
# verbatim as a raw FRED series ID, so power users are never limited to this set.
MACRO_SERIES = {
    # Policy rate & Treasury yields. Fed funds is composed in
    # ``_fed_funds_macro_report`` from FED_FUNDS_COMPONENTS; it is not the
    # monthly FEDFUNDS average.
    "2y_treasury": "DGS2",
    "10y_treasury": "DGS10",
    "30y_treasury": "DGS30",
    "10y_2y_spread": "T10Y2Y",
    "yield_curve": "T10Y2Y",
    # Inflation
    "cpi": "CPIAUCSL",
    "core_cpi": "CPILFESL",
    "pce": "PCEPI",
    "core_pce": "PCEPILFE",
    "inflation_expectations": "T10YIE",
    # Growth & output
    "real_gdp": "GDPC1",
    "gdp": "GDP",
    "industrial_production": "INDPRO",
    # Labor
    "unemployment_rate": "UNRATE",
    "unemployment": "UNRATE",
    "nonfarm_payrolls": "PAYEMS",
    "payrolls": "PAYEMS",
    "initial_claims": "ICSA",
    # Money & markets
    "m2": "M2SL",
    "money_supply": "M2SL",
    "vix": "VIXCLS",
    "dollar_index": "DTWEXBGS",
    # Sentiment & housing
    "consumer_sentiment": "UMCSENT",
    "housing_starts": "HOUST",
    "retail_sales": "RSAFS",
}


class FredNotConfiguredError(VendorNotConfiguredError):
    """Raised when FRED is selected but no API key is configured.

    A VendorNotConfiguredError (and thus still a ValueError), so the routing
    layer's "vendor unavailable" handling and existing ValueError callers both
    keep working.
    """


def get_api_key() -> str:
    """Retrieve the FRED API key from the environment."""
    api_key = os.getenv("FRED_API_KEY")
    if not api_key:
        raise FredNotConfiguredError(
            "FRED_API_KEY environment variable is not set. Get a free key at "
            "https://fred.stlouisfed.org/docs/api/api_key.html."
        )
    return api_key


def _resolve_series_id(indicator: str) -> str:
    """Map a friendly alias to a FRED series ID, or pass a raw ID through.

    Raises ``ValueError`` when the input is neither a known alias nor a plausible
    series ID — typically a descriptive phrase the LLM passed instead (e.g.
    "bank of japan rate"). FRED IDs are short and alphanumeric, so this rejects
    it up front with guidance rather than letting it 400 the API.
    """
    key = indicator.strip().lower().replace(" ", "_").replace("-", "_")
    if key in FED_FUNDS_ALIASES:
        return FED_FUNDS_REPORT_ID
    if key in MACRO_SERIES:
        return MACRO_SERIES[key]
    candidate = indicator.strip().upper()
    # FRED series IDs never contain whitespace and are short; reject anything
    # else (a descriptive phrase the LLM passed) rather than 400ing the API.
    if not candidate or len(candidate) > 30 or any(c.isspace() for c in candidate):
        raise ValueError(
            f"'{indicator}' is not a known macro alias or a valid FRED series ID. "
            f"Use an alias (e.g. 'cpi', 'unemployment', '10y_treasury') or a raw "
            f"FRED series ID (e.g. 'CPIAUCSL')."
        )
    return candidate


def _fred_today() -> str:
    """FRED's current calendar date (US Central) as ``yyyy-mm-dd``.

    The vintage pin is clamped to this: FRED rejects a ``realtime_start`` after
    its own today with a 400, and ``curr_date`` on a live run comes from the
    caller's local clock, which can already be tomorrow in Chicago.
    """
    return datetime.now(FRED_TZ).strftime("%Y-%m-%d")


def _request(path: str, params: dict) -> dict:
    """GET a FRED endpoint, surfacing FRED's JSON error body on a bad request."""
    api_params = {**params, "api_key": get_api_key(), "file_type": "json"}

    def attempt():
        response = requests.get(
            f"{FRED_API_BASE}/{path}", params=api_params, timeout=REQUEST_TIMEOUT
        )
        raise_if_retryable(response)
        return response

    response = call_with_retry(attempt)
    # FRED returns 400 with a JSON {"error_message": ...} for unknown series IDs
    # or malformed params; turn that into a clear, actionable error.
    if response.status_code == 400:
        try:
            message = response.json().get("error_message", response.text)
        except ValueError:
            message = response.text
        raise ValueError(f"FRED request failed: {message}")
    response.raise_for_status()
    return response.json()


# One file per as-of date. Every ticker on that date reads this bundle.
_BUNDLE_LOCK = threading.Lock()
_BUNDLES: dict[str, dict] = {}


def configured_series_ids() -> tuple[str, ...]:
    """Unique FRED series the macro bundle prefetches, once per day.

    Fed-funds aliases resolve to a composed report, so the target range and
    the daily effective rate are prefetched beside the other aliases. The
    monthly ``FEDFUNDS`` average is not in this set.
    """
    ids = set(MACRO_SERIES.values())
    ids.update(FED_FUNDS_COMPONENTS)
    ids.discard(FED_FUNDS_REPORT_ID)
    return tuple(sorted(ids))


def _now() -> datetime:
    """Clock for cache stamps. Tests patch this; production uses UTC now."""
    return datetime.now(pytz.UTC)


def _stamp(moment: datetime | None = None) -> str:
    current = moment or _now()
    if current.tzinfo is None:
        current = pytz.UTC.localize(current)
    return current.astimezone(pytz.UTC).isoformat()


def _parse_stamp(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = pytz.UTC.localize(parsed)
    return parsed.astimezone(pytz.UTC)


def fomc_statement_at(day: str) -> datetime:
    """2:00 p.m. New York on an FOMC decision date, as UTC."""
    local = FOMC_TZ.localize(datetime.strptime(f"{day} {FOMC_STATEMENT_HOUR_ET:02d}:00", "%Y-%m-%d %H:%M"))
    return local.astimezone(pytz.UTC)


def fed_funds_cache_is_stale(
    fetched_at: datetime | None,
    now: datetime,
    *,
    as_of: str,
    today: str,
    meetings: tuple[str, ...] = FOMC_DECISION_DATES,
) -> bool:
    """Whether a cached fed-funds read must be fetched again.

    A historical ``as_of`` keeps its vintage: a later FOMC meeting must not
    rewrite a backtest. A live read is stale when an FOMC statement has
    landed since the cache was written, when the stamp is missing, or when
    the short TTL has elapsed.
    """
    if as_of < today:
        return False
    now = pytz.UTC.localize(now) if now.tzinfo is None else now.astimezone(pytz.UTC)
    if fetched_at is None:
        return True
    if fetched_at.tzinfo is None:
        fetched = pytz.UTC.localize(fetched_at)
    else:
        fetched = fetched_at.astimezone(pytz.UTC)
    for meeting in meetings:
        try:
            instant = fomc_statement_at(meeting)
        except ValueError:
            continue
        if fetched < instant <= now:
            return True
    return now - fetched > FED_FUNDS_CACHE_TTL


def parse_fred_number(raw: object) -> float | None:
    """Parse one FRED observation. ``.`` and blanks are missing values."""
    if raw in (None, "", "."):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def latest_numeric_observation(
    observations: list | None, curr_date: str
) -> tuple[str, float] | None:
    """Last numeric point on or before ``curr_date``. Missing ``.`` rows are skipped."""
    latest: tuple[str, float] | None = None
    for row in observations or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or "")
        if not day or day > curr_date:
            continue
        value = parse_fred_number(row.get("value"))
        if value is None:
            continue
        latest = (day, value)
    return latest


def format_fed_funds_report(
    *,
    lower: tuple[str, float] | None,
    upper: tuple[str, float] | None,
    effective: tuple[str, float] | None,
    effective_series: str | None,
    curr_date: str,
) -> str:
    """Markdown for the target range and the daily effective rate.

    Values are already in percent, the same units FRED publishes (4.25 means
    4.25%, not 425%). Monthly FEDFUNDS is never filled in here.
    """
    lines = [
        "## FRED: Federal Funds target range and effective rate "
        f"({FED_FUNDS_TARGET_LOWER}/{FED_FUNDS_TARGET_UPPER}/{FED_FUNDS_EFFECTIVE})",
        "- Units: %",
        "- Frequency: Daily",
        f"- Window end: {curr_date}",
        "- Monthly FEDFUNDS is not used; it lags the post-meeting target.",
    ]
    if lower is not None and upper is not None:
        lines.append(
            f"- Target range: {lower[1]:.2f}–{upper[1]:.2f}% "
            f"({FED_FUNDS_TARGET_LOWER} {lower[0]}, {FED_FUNDS_TARGET_UPPER} {upper[0]})"
        )
    elif upper is not None:
        lines.append(f"- Target upper bound ({FED_FUNDS_TARGET_UPPER}): {upper[1]:.2f}% ({upper[0]})")
    elif lower is not None:
        lines.append(f"- Target lower bound ({FED_FUNDS_TARGET_LOWER}): {lower[1]:.2f}% ({lower[0]})")
    else:
        lines.append("- Target range: unavailable (no DFEDTARL/DFEDTARU observation in the window).")
    if effective is not None and effective_series:
        lines.append(
            f"- Effective rate ({effective_series}): {effective[1]:.2f}% ({effective[0]})"
        )
    else:
        lines.append("- Effective rate: unavailable (no EFFR or DFF observation in the window).")
    return "\n".join(lines) + "\n"


def reset_fred_cache() -> None:
    """Drop the in-process bundle. Disk files stay until the date rolls."""
    with _BUNDLE_LOCK:
        _BUNDLES.clear()


def _bundle_path(day: str) -> Path:
    root = Path(get_config()["data_cache_dir"]) / "fred"
    return root / f"{day}.json"


def _read_bundle(day: str) -> dict | None:
    path = _bundle_path(day)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("series"), dict):
        return None
    return payload


def _write_bundle(day: str, bundle: dict) -> None:
    path = _bundle_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bundle), encoding="utf-8")


def _fetch_series(series_id: str, start: str, end: str, realtime: dict) -> dict:
    """Two HTTP calls: series metadata and the observation window."""
    note_live_call("fred")
    meta = _request("series", {"series_id": series_id, **realtime})
    note_live_call("fred")
    observations = _request(
        "series/observations",
        {
            "series_id": series_id,
            "observation_start": start,
            "observation_end": end,
            "sort_order": "asc",
            **realtime,
        },
    )
    return {"meta": meta, "observations": observations.get("observations", [])}


def load_fred_bundle(curr_date: str, look_back_days: int) -> dict:
    """Shared daily bundle of the configured series.

    The first caller of a date fetches every configured series. Later callers
    on that date, including other tickers, read memory or ``fred/<date>.json``
    and make no HTTP request. A longer window than the stored one refetches.
    """
    end_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    start = (end_dt - timedelta(days=look_back_days)).strftime("%Y-%m-%d")
    pit = min(curr_date, _fred_today())
    with _BUNDLE_LOCK:
        bundle = _BUNDLES.get(curr_date)
        if bundle is None:
            bundle = _read_bundle(curr_date)
            if bundle is not None:
                _BUNDLES[curr_date] = bundle
        covers = (
            bundle is not None
            and bundle.get("pit") == pit
            and str(bundle.get("observation_start") or "9999-99-99") <= start
            and str(bundle.get("observation_end") or "") >= curr_date
        )
        realtime = {"realtime_start": pit, "realtime_end": pit}
        if covers:
            refreshed = _refresh_fed_funds_if_needed(bundle, curr_date, start, realtime)
            if not refreshed:
                note_cache_hit("fred")
            return bundle
        series: dict[str, dict] = {}
        for series_id in configured_series_ids():
            series[series_id] = _fetch_series(series_id, start, curr_date, realtime)
        fetched = _stamp()
        bundle = {
            "day": curr_date,
            "pit": pit,
            "observation_start": start,
            "observation_end": curr_date,
            "fetched_at": fetched,
            "fed_funds_fetched_at": fetched,
            "series": series,
        }
        _BUNDLES[curr_date] = bundle
        _write_bundle(curr_date, bundle)
        return bundle


def _fed_funds_components_missing(bundle: dict) -> bool:
    series = bundle.get("series") or {}
    return any(series_id not in series for series_id in FED_FUNDS_COMPONENTS)


def _refresh_fed_funds_if_needed(bundle: dict, curr_date: str, start: str, realtime: dict) -> bool:
    """Refetch the policy-rate series when the cache is missing them or stale.

    Returns True when a live refetch ran. Other series in the daily bundle
    stay as they were. A historical as-of date is not invalidated by a later
    FOMC meeting; a missing component is still fetched at that date's vintage.
    """
    fetched = _parse_stamp(bundle.get("fed_funds_fetched_at") or bundle.get("fetched_at"))
    missing = _fed_funds_components_missing(bundle)
    stale = fed_funds_cache_is_stale(fetched, _now(), as_of=curr_date, today=_fred_today())
    if not missing and not stale:
        return False
    for series_id in FED_FUNDS_COMPONENTS:
        bundle.setdefault("series", {})[series_id] = _fetch_series(
            series_id, start, curr_date, realtime
        )
    bundle["fed_funds_fetched_at"] = _stamp()
    _BUNDLES[curr_date] = bundle
    _write_bundle(curr_date, bundle)
    return True


def _series_latest(bundle: dict, series_id: str, curr_date: str) -> tuple[str, float] | None:
    entry = (bundle.get("series") or {}).get(series_id) or {}
    return latest_numeric_observation(entry.get("observations"), curr_date)


def _fed_funds_macro_report(curr_date: str, look_back_days: int) -> str:
    bundle = load_fred_bundle(curr_date, look_back_days)
    lower = _series_latest(bundle, FED_FUNDS_TARGET_LOWER, curr_date)
    upper = _series_latest(bundle, FED_FUNDS_TARGET_UPPER, curr_date)
    effective = _series_latest(bundle, FED_FUNDS_EFFECTIVE, curr_date)
    effective_series = FED_FUNDS_EFFECTIVE if effective is not None else None
    if effective is None:
        effective = _series_latest(bundle, FED_FUNDS_EFFECTIVE_FALLBACK, curr_date)
        if effective is not None:
            effective_series = FED_FUNDS_EFFECTIVE_FALLBACK
    return format_fed_funds_report(
        lower=lower,
        upper=upper,
        effective=effective,
        effective_series=effective_series,
        curr_date=curr_date,
    )


def get_macro_data(
    indicator: str,
    curr_date: str,
    look_back_days: int | None = None,
) -> str:
    """Fetch a FRED macroeconomic series as a formatted markdown report.

    Args:
        indicator: A friendly alias (e.g. "cpi", "unemployment", "10y_treasury")
            or a raw FRED series ID (e.g. "CPIAUCSL", "DGS10").
        curr_date: The as-of date (yyyy-mm-dd). It bounds the observation window
            AND pins the data vintage: FRED is queried with the realtime bounds
            set to ``curr_date`` (clamped to FRED's own today) so a historical
            run sees the values that were actually published by that date, not
            later revisions. Without this, revision-prone series (CPI, GDP, ...)
            would leak future information into a backtest (#1275).
        look_back_days: Trailing window length; ``None`` uses DEFAULT_LOOKBACK_DAYS.

    Returns:
        A markdown report with the series title, units, frequency, the latest
        value, the change over the window, and a recent observation table.
    """
    if look_back_days is None:
        look_back_days = DEFAULT_LOOKBACK_DAYS

    end_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    start_date = (end_dt - timedelta(days=look_back_days)).strftime("%Y-%m-%d")

    # Pin the data vintage. FRED defaults both realtime bounds to today, serving
    # the LATEST revision of every observation; a single-day realtime interval
    # asks for the values known as of the pin instead, on both the metadata and
    # observations requests (#1275). Clamp to FRED's today: on a live run
    # curr_date is the caller's local date, which can be a day ahead of Chicago,
    # and a realtime date in FRED's future 400s -> the routing layer would then
    # drop macro data silently. A past curr_date is unaffected, so historical
    # point-in-time behaviour is preserved.
    pit = min(curr_date, _fred_today())
    realtime = {"realtime_start": pit, "realtime_end": pit}

    # Invalid LLM-supplied indicator: return guidance rather than raising, so a
    # bad argument doesn't abort the run (the routing layer also degrades macro
    # data, but a specific message is more useful to the analyst).
    try:
        series_id = _resolve_series_id(indicator)
    except ValueError as e:
        return f"FRED: {e}"

    if series_id == FED_FUNDS_REPORT_ID:
        return _fed_funds_macro_report(curr_date, look_back_days)

    bundle = load_fred_bundle(curr_date, look_back_days)
    entry = bundle["series"].get(series_id)
    if entry is None:
        with _BUNDLE_LOCK:
            entry = _fetch_series(series_id, start_date, curr_date, realtime)
            bundle["series"][series_id] = entry
            _write_bundle(curr_date, bundle)
    meta = (entry.get("meta") or {}).get("seriess") or []
    if not meta:
        return (
            f"FRED series '{series_id}' not found. Pass a known alias "
            f"(e.g. 'cpi', 'unemployment') or a valid FRED series ID."
        )
    info = meta[0]
    title = info.get("title", series_id)
    units = info.get("units_short") or info.get("units", "")
    frequency = info.get("frequency", "")
    seasonal = info.get("seasonal_adjustment_short", "")

    observations = [
        row
        for row in entry.get("observations") or []
        if start_date <= str(row.get("date") or "") <= curr_date
    ]

    # FRED encodes a missing observation as ".".
    points = [
        (o["date"], o["value"])
        for o in observations
        if o.get("value") not in (".", None, "")
    ]

    header = (
        f"## FRED: {title} ({series_id})\n"
        f"- Units: {units}\n"
        f"- Frequency: {frequency}"
        f"{f' ({seasonal})' if seasonal else ''}\n"
        f"- Window: {start_date} to {curr_date}\n"
    )

    if not points:
        return header + (
            f"\nNo observations for {series_id} in this window at the {pit} "
            f"vintage. The series may report less frequently than the window "
            f"(try a longer look_back_days), or have no vintage published by "
            f"then (unpublished as of {pit}, or before ALFRED coverage begins)."
        )

    first_date, first_val = points[0]
    last_date, last_val = points[-1]
    try:
        delta = float(last_val) - float(first_val)
        base = float(first_val)
        pct = f" ({delta / base * 100:+.2f}%)" if base != 0 else ""
        summary = (
            f"\n**Latest:** {last_val} ({last_date}) | "
            f"**Change over window:** {delta:+.2f}{pct} "
            f"from {first_val} ({first_date})\n"
        )
    except ValueError:
        summary = f"\n**Latest:** {last_val} ({last_date})\n"

    shown = points
    note = ""
    if len(points) > MAX_ROWS:
        shown = points[-MAX_ROWS:]
        note = f"\n_(showing the most recent {MAX_ROWS} of {len(points)} observations)_\n"

    table = (
        "\n| Date | Value |\n| --- | --- |\n"
        + "\n".join(f"| {d} | {v} |" for d, v in shown)
        + "\n"
    )

    return header + summary + note + table
