"""Per-day EODHD prior-close cache and call telemetry."""

from datetime import date, timedelta

import pytest

from tradingagents.dataflows.eodhd import (
    eodhd_stats,
    fetch_bulk_last_day,
    fetch_eod_bar,
    reset_eodhd_stats,
)


class _Response:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _Session:
    def __init__(self, body):
        self.body = body
        self.urls: list[str] = []

    def get(self, url, params=None, timeout=None):
        self.urls.append(url)
        return _Response(self.body)


@pytest.fixture(autouse=True)
def _reset_stats():
    reset_eodhd_stats()
    yield
    reset_eodhd_stats()


@pytest.mark.unit
def test_cache_miss_then_hit_does_not_call_again(monkeypatch, tmp_path):
    monkeypatch.setenv("EODHD_API_KEY", "test-token")
    session = _Session([{"date": "2026-12-17", "close": 12.5}])
    first = fetch_eod_bar("NOW", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    second = fetch_eod_bar("NOW", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    assert first["close"] == 12.5
    assert first["price_source"] == "eodhd_eod"
    assert second["price_source"] == "eodhd_eod_cache"
    assert second["close"] == 12.5
    assert session.urls == ["https://eodhd.com/api/eod/NOW.US"]
    assert eodhd_stats() == {"calls": 1, "endpoints": {"/eod/": 1}}


@pytest.mark.unit
def test_cache_rolls_over_on_the_next_day(monkeypatch, tmp_path):
    monkeypatch.setenv("EODHD_API_KEY", "test-token")
    session = _Session([{"date": "2026-12-17", "close": 10.0}])
    fetch_eod_bar("TOL", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    session.body = [{"date": "2026-12-18", "close": 11.0}]
    nxt = date(2026, 12, 18) + timedelta(days=1)
    bar = fetch_eod_bar("TOL", session=session, cache_dir=tmp_path, on_date=nxt.isoformat())
    assert bar["close"] == 11.0
    assert bar["price_source"] == "eodhd_eod"
    assert len(session.urls) == 2
    assert eodhd_stats()["calls"] == 2
    assert eodhd_stats()["endpoints"]["/eod/"] == 2


@pytest.mark.unit
def test_missing_key_makes_no_call_and_has_no_synthetic_price(monkeypatch, tmp_path):
    monkeypatch.delenv("EODHD_API_KEY", raising=False)
    session = _Session([{"date": "2026-12-17", "close": 99.0}])
    assert fetch_eod_bar("MGM", session=session, cache_dir=tmp_path) is None
    assert session.urls == []
    assert eodhd_stats()["calls"] == 0


@pytest.mark.unit
def test_fx_pair_and_bulk_endpoint_are_counted(monkeypatch, tmp_path):
    monkeypatch.setenv("EODHD_API_KEY", "test-token")
    session = _Session([{"date": "2026-12-17", "close": 1.1}])
    bar = fetch_eod_bar("EURUSD.FOREX", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    assert bar["price_source"] == "eodhd_eod"
    bulk = _Session([
        {"code": "TD", "date": "2026-12-17", "close": 80.0},
        {"code": "CM", "date": "2026-12-17", "close": 90.0},
    ])
    written = fetch_bulk_last_day("US", session=bulk, cache_dir=tmp_path, on_date="2026-12-18")
    assert written == 2
    assert bulk.urls == ["https://eodhd.com/api/eod-bulk-last-day/US"]
    cached = fetch_eod_bar("TD", session=session, cache_dir=tmp_path, on_date="2026-12-18")
    assert cached["price_source"] == "eodhd_eod_cache"
    assert cached["close"] == 80.0
    stats = eodhd_stats()
    assert stats["calls"] == 2
    assert stats["endpoints"]["/eod/"] == 1
    assert stats["endpoints"]["EURUSD.FOREX"] == 1
    assert stats["endpoints"]["/eod-bulk-last-day/"] == 1
    assert "https://eodhd.com/api/eod/TD.US" not in session.urls
