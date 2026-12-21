"""OHLCV loader lookback: default 5y cache key stays unchanged; 10y+ is opt-in."""

from __future__ import annotations

import pandas as pd
import pytest

import tradingagents.dataflows.stockstats_utils as su

TODAY = pd.Timestamp("2026-07-18")


def _fake_download_factory(captured):
    def _fake_download(symbol, start, end, **kwargs):
        captured["start"] = start
        captured["end"] = end
        captured["auto_adjust"] = kwargs.get("auto_adjust")
        idx = pd.to_datetime([TODAY.normalize()])
        return pd.DataFrame(
            {"Open": [100.0], "High": [100.0], "Low": [100.0], "Close": [100.0], "Volume": [1]},
            index=idx,
        )

    return _fake_download


@pytest.mark.unit
def test_load_ohlcv_default_window_is_five_years(tmp_path, monkeypatch):
    monkeypatch.setattr(su, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: TODAY))
    captured = {}
    monkeypatch.setattr(su.yf, "download", _fake_download_factory(captured))
    su.load_ohlcv("AAPL", TODAY.strftime("%Y-%m-%d"))
    expected_start = (TODAY - pd.DateOffset(years=5)).strftime("%Y-%m-%d")
    assert captured["start"] == expected_start
    assert captured["auto_adjust"] is True
    cache = list(tmp_path.glob("AAPL-YFin-data-*.csv"))
    assert len(cache) == 1
    assert expected_start in cache[0].name
    assert "-unadj" not in cache[0].name


@pytest.mark.unit
def test_load_ohlcv_twelve_year_unadjusted_uses_separate_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(su, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    monkeypatch.setattr(su.pd.Timestamp, "today", staticmethod(lambda: TODAY))
    captured = {}
    monkeypatch.setattr(su.yf, "download", _fake_download_factory(captured))
    su.load_ohlcv("AAPL", TODAY.strftime("%Y-%m-%d"), years=12, auto_adjust=False)
    expected_start = (TODAY - pd.DateOffset(years=12)).strftime("%Y-%m-%d")
    assert captured["start"] == expected_start
    assert captured["auto_adjust"] is False
    cache = list(tmp_path.glob("AAPL-YFin-data-*.csv"))
    assert len(cache) == 1
    assert expected_start in cache[0].name
    assert cache[0].name.endswith("-unadj.csv")
