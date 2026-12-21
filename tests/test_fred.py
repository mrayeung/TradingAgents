"""FRED macro vendor: alias resolution, configuration errors, output formatting,
missing-value handling, lookahead-safe windowing, and router integration.

All API access is mocked, so these run without a network connection or a key.
"""
import copy
import tempfile
import unittest
from unittest import mock

import pytest

import tradingagents.dataflows.config as config_module
import tradingagents.default_config as default_config
from tradingagents.dataflows import fred, interface
from tradingagents.dataflows.config import set_config

# A small, stable set of observations to format against.
_META = {
    "seriess": [
        {
            "title": "Unemployment Rate",
            "units_short": "%",
            "frequency": "Monthly",
            "seasonal_adjustment_short": "SA",
        }
    ]
}
_OBS = {
    "observations": [
        {"date": "2025-06-01", "value": "4.1"},
        {"date": "2025-07-01", "value": "4.3"},
        {"date": "2025-08-01", "value": "."},   # missing -> skipped
        {"date": "2025-09-01", "value": "4.4"},
    ]
}


def _request_stub(meta=_META, obs=_OBS):
    """Build a _request replacement that dispatches on the endpoint path."""
    def _impl(path, params):
        if path == "series":
            return meta
        if path == "series/observations":
            return obs
        raise AssertionError(f"unexpected FRED path: {path}")
    return _impl


@pytest.mark.unit
class FredResolutionTests(unittest.TestCase):
    def test_alias_maps_to_series_id(self):
        self.assertEqual(fred._resolve_series_id("cpi"), "CPIAUCSL")
        self.assertEqual(fred._resolve_series_id("unemployment"), "UNRATE")

    def test_alias_is_case_and_separator_insensitive(self):
        self.assertEqual(fred._resolve_series_id("Fed Funds Rate"), fred.FED_FUNDS_REPORT_ID)
        self.assertNotIn("FEDFUNDS", fred.configured_series_ids())
        self.assertIn("DFEDTARU", fred.configured_series_ids())
        self.assertIn("DFEDTARL", fred.configured_series_ids())
        self.assertIn("EFFR", fred.configured_series_ids())
        self.assertEqual(fred._resolve_series_id("10y-treasury"), "DGS10")

    def test_unknown_alias_is_treated_as_raw_series_id(self):
        # Power users can pass any FRED series ID; we uppercase by convention.
        self.assertEqual(fred._resolve_series_id("dgs30"), "DGS30")
        self.assertEqual(fred._resolve_series_id("MyCustomSeries"), "MYCUSTOMSERIES")

    def test_descriptive_phrase_is_rejected(self):
        # An LLM phrase (spaces / too long) is not a series ID — reject up front
        # with guidance rather than 400ing the API.
        for bad in ("bank of japan rate", "the unemployment number", "X" * 31):
            with self.assertRaises(ValueError):
                fred._resolve_series_id(bad)

    def test_get_macro_data_returns_guidance_on_bad_indicator(self):
        # Invalid indicator -> actionable message, not a crash (no API call).
        out = fred.get_macro_data("bank of japan rate", "2026-01-01")
        self.assertIn("FRED", out)
        self.assertIn("not a known macro alias", out)


@pytest.mark.unit
class FredConfigTests(unittest.TestCase):
    def test_missing_key_raises_not_configured(self):
        with mock.patch.dict("os.environ", {}, clear=True), \
                self.assertRaises(fred.FredNotConfiguredError):
            fred.get_api_key()

    def test_not_configured_is_a_value_error(self):
        # Routing relies on this subclassing for "vendor unavailable" handling.
        self.assertTrue(issubclass(fred.FredNotConfiguredError, ValueError))


@pytest.mark.unit
class FredFormattingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        set_config({"data_cache_dir": self._tmp.name})
        fred.reset_fred_cache()

    def tearDown(self):
        fred.reset_fred_cache()
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        self._tmp.cleanup()

    def test_report_has_header_latest_change_and_table(self):
        with mock.patch.object(fred, "_request", side_effect=_request_stub()):
            out = fred.get_macro_data("unemployment", "2025-09-30", 365)
        self.assertIn("## FRED: Unemployment Rate (UNRATE)", out)
        self.assertIn("Units: %", out)
        self.assertIn("Frequency: Monthly (SA)", out)
        self.assertIn("**Latest:** 4.4 (2025-09-01)", out)
        # change over the window: 4.4 - 4.1 = +0.30
        self.assertIn("+0.30", out)
        self.assertIn("| 2025-06-01 | 4.1 |", out)

    def test_missing_value_is_skipped(self):
        with mock.patch.object(fred, "_request", side_effect=_request_stub()):
            out = fred.get_macro_data("unemployment", "2025-09-30", 365)
        # the "." observation must not appear as a row
        self.assertNotIn("2025-08-01", out)

    def test_empty_window_reports_no_observations(self):
        empty = {"observations": []}
        with mock.patch.object(fred, "_request", side_effect=_request_stub(obs=empty)):
            out = fred.get_macro_data("unemployment", "2025-09-30", 30)
        self.assertIn("No observations", out)

    def test_unknown_series_returns_not_found_message(self):
        # A well-formed but unknown series ID returns guidance, not a crash, so
        # the run is not aborted over an optional macro lookup.
        no_series = {"seriess": []}
        with mock.patch.object(fred, "_request", side_effect=_request_stub(meta=no_series)):
            out = fred.get_macro_data("totally_unknown_xyz", "2025-09-30", 30)
        self.assertIn("not found", out)

    def test_long_series_is_truncated_but_change_uses_full_range(self):
        # Build > MAX_ROWS observations deterministically.
        obs = {
            "observations": [
                {"date": f"2025-01-{(i % 28) + 1:02d}", "value": str(i)}
                for i in range(fred.MAX_ROWS + 10)
            ]
        }
        with mock.patch.object(fred, "_request", side_effect=_request_stub(obs=obs)):
            out = fred.get_macro_data("unemployment", "2025-12-31", 365)
        self.assertIn(f"most recent {fred.MAX_ROWS}", out)
        # change-over-window must reference the true first (0) and last value
        self.assertIn("from 0 ", out)
        body_rows = [ln for ln in out.splitlines() if ln.startswith("| 2025")]
        self.assertEqual(len(body_rows), fred.MAX_ROWS)

    def test_window_is_lookahead_safe(self):
        # observation_end must equal curr_date so a past date never pulls future data.
        captured = {}

        def _capture(path, params):
            captured[path] = params
            return _META if path == "series" else _OBS

        with mock.patch.object(fred, "_request", side_effect=_capture):
            fred.get_macro_data("unemployment", "2025-09-30", 90)
        obs_params = captured["series/observations"]
        self.assertEqual(obs_params["observation_end"], "2025-09-30")
        self.assertEqual(obs_params["observation_start"], "2025-07-02")  # 90d back

    def test_requests_pin_the_data_vintage(self):
        # #1275: both the metadata and observations requests must pin the vintage
        # to curr_date (clamped to FRED's today), or FRED serves the latest
        # revision and revision-prone series leak future information. A past
        # curr_date sits below FRED's today, so it pins through unchanged.
        captured = {}

        def _capture(path, params):
            captured[path] = params
            return _META if path == "series" else _OBS

        with mock.patch.object(fred, "_fred_today", return_value="2026-01-01"), \
                mock.patch.object(fred, "_request", side_effect=_capture):
            fred.get_macro_data("cpi", "2025-09-30", 90)

        for path in ("series", "series/observations"):
            self.assertEqual(captured[path]["realtime_start"], "2025-09-30", path)
            self.assertEqual(captured[path]["realtime_end"], "2025-09-30", path)

    def test_future_curr_date_clamps_vintage_to_fred_today(self):
        # #1275 regression: on a live run curr_date is the caller's LOCAL date,
        # which can be a day ahead of FRED's US-Central clock. Pinning the vintage
        # to that future date 400s, and the routing layer then drops macro data
        # silently. The pin must clamp to FRED's today; the observation window
        # (future bars can't exist yet) stays at curr_date.
        captured = {}

        def _capture(path, params):
            captured[path] = params
            return _META if path == "series" else _OBS

        with mock.patch.object(fred, "_fred_today", return_value="2026-08-31"), \
                mock.patch.object(fred, "_request", side_effect=_capture):
            fred.get_macro_data("cpi", "2026-09-01", 90)  # local a day ahead of Chicago

        for path in ("series", "series/observations"):
            self.assertEqual(captured[path]["realtime_start"], "2026-08-31", path)
            self.assertEqual(captured[path]["realtime_end"], "2026-08-31", path)
        # the observation window still tracks curr_date, not the clamped vintage
        self.assertEqual(captured["series/observations"]["observation_end"], "2026-09-01")

    def test_configured_series_are_fetched_once_per_day(self):
        calls = {"n": 0}

        def _count(path, params):
            calls["n"] += 1
            return _META if path == "series" else _OBS

        with mock.patch.object(fred, "_request", side_effect=_count):
            fred.get_macro_data("unemployment", "2025-09-30", 90)
            first = calls["n"]
            fred.get_macro_data("cpi", "2025-09-30", 90)
            fred.get_macro_data("fed_funds", "2025-09-30", 30)
        self.assertGreater(first, 0)
        self.assertEqual(calls["n"], first)
        fred.reset_fred_cache()
        with mock.patch.object(fred, "_request", side_effect=_count):
            fred.get_macro_data("cpi", "2025-09-30", 90)
        self.assertEqual(calls["n"], first)


@pytest.mark.unit
class FredRoutingTests(unittest.TestCase):
    def setUp(self):
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)

    def tearDown(self):
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)

    def test_macro_category_routes_to_fred(self):
        self.assertEqual(
            interface.get_category_for_method("get_macro_indicators"), "macro_data"
        )
        set_config({"data_vendors": {"macro_data": "fred"}})
        with mock.patch.dict(
            interface.VENDOR_METHODS,
            {"get_macro_indicators": {"fred": lambda *a, **k: "MACRO_OK"}},
            clear=False,
        ):
            out = interface.route_to_vendor("get_macro_indicators", "cpi", "2026-06-01", 365)
        self.assertEqual(out, "MACRO_OK")

    def test_not_configured_degrades_gracefully(self):
        # macro_data is optional: with only fred and no key, the router degrades
        # to a sentinel instead of aborting the run — a missing optional key must
        # not crash an analysis.
        set_config({"data_vendors": {"macro_data": "fred"}})

        def _unconfigured(*a, **k):
            raise fred.FredNotConfiguredError("FRED_API_KEY not set")

        with mock.patch.dict(
            interface.VENDOR_METHODS,
            {"get_macro_indicators": {"fred": _unconfigured}},
            clear=False,
        ):
            out = interface.route_to_vendor("get_macro_indicators", "cpi", "2026-06-01", 365)
        self.assertIn("DATA_UNAVAILABLE", out)


@pytest.mark.unit
class FedFundsRefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        set_config({"data_cache_dir": self._tmp.name})
        fred.reset_fred_cache()

    def tearDown(self):
        fred.reset_fred_cache()
        config_module._config = copy.deepcopy(default_config.DEFAULT_CONFIG)
        self._tmp.cleanup()

    def test_parse_skips_missing_and_keeps_percent_units(self):
        self.assertIsNone(fred.parse_fred_number("."))
        self.assertIsNone(fred.parse_fred_number(""))
        self.assertEqual(fred.parse_fred_number("4.25"), 4.25)
        observations = [
            {"date": "2026-12-09", "value": "3.75"},
            {"date": "2026-12-10", "value": "4.00"},
            {"date": "2026-12-11", "value": "."},
        ]
        self.assertEqual(fred.latest_numeric_observation(observations, "2026-12-11"), ("2026-12-10", 4.0))

    def test_report_uses_target_range_not_a_stale_monthly_average(self):
        text = fred.format_fed_funds_report(
            lower=("2026-12-10", 4.0),
            upper=("2026-12-10", 4.25),
            effective=("2026-12-10", 4.10),
            effective_series="EFFR",
            curr_date="2026-12-10",
        )
        self.assertIn("4.00–4.25%", text)
        self.assertIn("EFFR", text)
        self.assertIn("4.10%", text)
        self.assertNotIn("3.88", text)
        self.assertIn("Monthly FEDFUNDS is not used", text)

    def test_fomc_statement_invalidates_a_live_cache_only(self):
        from datetime import timedelta

        statement = fred.fomc_statement_at("2026-12-10")
        before = statement - timedelta(hours=2)
        after = statement + timedelta(hours=1)
        self.assertTrue(
            fred.fed_funds_cache_is_stale(before, after, as_of="2026-12-10", today="2026-12-10")
        )
        # A backtest as-of before the meeting keeps the vintage.
        self.assertFalse(
            fred.fed_funds_cache_is_stale(before, after, as_of="2026-12-09", today="2026-12-10")
        )
        # Written at the statement, still inside the short TTL: not stale.
        self.assertFalse(
            fred.fed_funds_cache_is_stale(
                after, after + timedelta(hours=1), as_of="2026-12-10", today="2026-12-10"
            )
        )
        # No meeting, but the short TTL has elapsed.
        later = statement + timedelta(days=1, hours=8)
        self.assertTrue(
            fred.fed_funds_cache_is_stale(
                later - timedelta(hours=7), later, as_of="2026-12-11", today="2026-12-11"
            )
        )
        self.assertTrue(
            fred.fed_funds_cache_is_stale(None, after, as_of="2026-12-10", today="2026-12-10")
        )

    def test_live_read_refetches_fed_funds_after_the_statement(self):
        from datetime import timedelta

        statement = fred.fomc_statement_at("2026-12-10")
        clock = {"now": statement - timedelta(hours=2)}
        calls = []

        def _capture(path, params):
            calls.append((path, params.get("series_id")))
            series_id = params.get("series_id")
            if path == "series":
                return _META
            if series_id == "DFEDTARL":
                return {"observations": [{"date": "2026-12-10", "value": "4.00"}]}
            if series_id == "DFEDTARU":
                return {"observations": [{"date": "2026-12-10", "value": "4.25"}]}
            if series_id == "EFFR":
                return {"observations": [{"date": "2026-12-10", "value": "4.10"}]}
            if series_id == "DFF":
                return {"observations": [{"date": "2026-12-10", "value": "4.11"}]}
            return _OBS

        with mock.patch.object(fred, "_fred_today", return_value="2026-12-10"), \
                mock.patch.object(fred, "_now", side_effect=lambda: clock["now"]), \
                mock.patch.object(fred, "_request", side_effect=_capture):
            first = fred.get_macro_data("fed_funds", "2026-12-10", 30)
            upper_after_first = sum(1 for path, sid in calls if sid == "DFEDTARU")
            fred.get_macro_data("fed_funds", "2026-12-10", 30)
            upper_after_second = sum(1 for path, sid in calls if sid == "DFEDTARU")
            clock["now"] = statement + timedelta(hours=1)
            second = fred.get_macro_data("fed_funds", "2026-12-10", 30)
            upper_after_third = sum(1 for path, sid in calls if sid == "DFEDTARU")

        self.assertIn("4.00–4.25%", first)
        self.assertIn("4.00–4.25%", second)
        self.assertEqual(upper_after_second, upper_after_first)
        self.assertGreater(upper_after_third, upper_after_second)
        self.assertNotIn("3.88", second)


if __name__ == "__main__":
    unittest.main()
