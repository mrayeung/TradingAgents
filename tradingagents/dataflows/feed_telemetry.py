"""Per-run counts of cache hits, live HTTP calls, and rate-limit wait time.

Feeds are ``fred``, ``finnhub``, ``google_news``, ``yfinance``,
``sec_edgar``, and ``eodhd``. A cache hit is not a live call. The summary
is one log line a screen or research run can print at the end.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

FEEDS = ("fred", "finnhub", "google_news", "yfinance", "sec_edgar", "eodhd")

_LOCK = threading.Lock()
_FEEDS: dict[str, dict[str, int]] = {}
_WAIT_S = 0.0


def _blank() -> dict[str, dict[str, int]]:
    return {feed: {"cache_hits": 0, "live_calls": 0} for feed in FEEDS}


def reset_feed_telemetry() -> None:
    """Start a run. Tests and the screen command call this once."""
    global _WAIT_S
    with _LOCK:
        _FEEDS.clear()
        _FEEDS.update(_blank())
        _WAIT_S = 0.0


def _bucket(feed: str) -> dict[str, int]:
    if feed not in _FEEDS:
        _FEEDS[feed] = {"cache_hits": 0, "live_calls": 0}
    return _FEEDS[feed]


def note_cache_hit(feed: str, count: int = 1) -> None:
    with _LOCK:
        bucket = _bucket(feed)
        bucket["cache_hits"] += count


def note_live_call(feed: str, count: int = 1) -> None:
    with _LOCK:
        bucket = _bucket(feed)
        bucket["live_calls"] += count


def note_rate_limit_wait(seconds: float) -> None:
    """Add seconds a caller slept to stay under a feed's rate cap."""
    global _WAIT_S
    if seconds <= 0:
        return
    with _LOCK:
        _WAIT_S += float(seconds)


def feed_telemetry() -> dict[str, Any]:
    """Snapshot of cache hits, live calls, and total rate-limit wait."""
    with _LOCK:
        feeds = {
            feed: {
                "cache_hits": int(row["cache_hits"]),
                "live_calls": int(row["live_calls"]),
            }
            for feed, row in _FEEDS.items()
        }
        for feed in FEEDS:
            feeds.setdefault(feed, {"cache_hits": 0, "live_calls": 0})
        wait_s = float(_WAIT_S)
    return {"feeds": feeds, "rate_limit_wait_s": wait_s}


def format_feed_summary() -> str:
    """One line: ``feed calls: fred cache=0 live=2 | ... | rate_limit_wait_s=0.000``."""
    snap = feed_telemetry()
    parts = [
        f"{feed} cache={row['cache_hits']} live={row['live_calls']}"
        for feed, row in snap["feeds"].items()
        if feed in FEEDS
    ]
    parts.append(f"rate_limit_wait_s={snap['rate_limit_wait_s']:.3f}")
    return "feed calls: " + " | ".join(parts)


def log_feed_summary() -> str:
    """Log the summary and return the same line."""
    text = format_feed_summary()
    logger.info(text)
    return text


reset_feed_telemetry()
