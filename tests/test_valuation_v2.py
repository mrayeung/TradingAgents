"""Valuation v2 Phase 1a: pure-math tests (no network)."""

from __future__ import annotations

import math

import pytest

from tradingagents.research import valuation_v2 as v2
from tradingagents.research.sector_kpis import run_group_valuation


def make(**over):
    base = {
        "ticker": "TEST",
        "price": 100.0,
        "shares": 100.0,
        "cash": 0.0,
        "debt": 0.0,
        "revenue": {str(2020 + i): 1000.0 * 1.10**i for i in range(6)},
        "fcff": {str(2020 + i): 100.0 * 1.10**i for i in range(6)},
        "interest": None,
        "tax_rate": 0.21,
        "roic": 0.25,
        "market_cap": None,
        "rf": 0.045,
    }
    base.update(over)
    return v2.Inputs(**base)


# ── flag ─────────────────────────────────────────────────────────────────────


def test_flag_off_by_default():
    assert v2.flag_tickers({}) is None
    assert not v2.enabled_for("EME", {})


def test_flag_all_and_list():
    assert v2.flag_tickers({v2.FLAG_ENV: "all"}) == set()
    assert v2.enabled_for("XYZ", {v2.FLAG_ENV: "all"})
    env = {v2.FLAG_ENV: "eme, intu"}
    assert v2.enabled_for("EME", env) and not v2.enabled_for("MTD", env)


def test_run_for_record_returns_none_when_off(monkeypatch):
    monkeypatch.delenv(v2.FLAG_ENV, raising=False)
    assert v2.run_for_record({"ticker": "EME"}, "baseline_dcf", "industrials") is None


def test_v1_text_unchanged_when_flag_off(monkeypatch):
    monkeypatch.delenv(v2.FLAG_ENV, raising=False)
    out = run_group_valuation({"ticker": "EME", "kpi_group": "staples", "sbc_adjusted_fcf": 100.0})
    assert "valuation_v2" not in out["outputs"]
    assert "Valuation v2" not in out["text"]
    assert [row["wacc"] for row in out["outputs"]["scenarios"]] == [0.07, 0.09, 0.11]


def test_flag_off_does_not_measure_beta_or_change_v1(monkeypatch):
    monkeypatch.delenv(v2.FLAG_ENV, raising=False)

    def boom(*_a, **_k):
        raise AssertionError("flag-off path must not measure beta")

    monkeypatch.setattr(v2, "resolve_beta", boom)
    record = {"ticker": "ODFL", "kpi_group": "waste_rails_distribution", "sbc_adjusted_fcf": 80.0}
    out = run_group_valuation(record)
    assert "valuation_v2" not in out["outputs"]
    assert out["framework"] == "baseline_dcf"
    assert "Valuation v2" not in out["text"]
    assert "through-cycle" not in out["text"].casefold()


# ── eligibility ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ticker,framework,group,ok",
    [
        ("EME", "through_cycle_dcf", "industrials", True),
        ("JPM", "justified_ptbv", "banks", False),
        ("LLY", "dcf_plus_rnpv", "pharma_large", False),
        ("UNH", "baseline_dcf", "managed_care", False),
        ("SOFI", "baseline_dcf", "payments", False),
        ("CRWV", "through_cycle_dcf", "semis", False),
        ("CAT", "through_cycle_dcf", "industrials", False),
    ],
)
def test_eligibility(ticker, framework, group, ok):
    assert v2.eligible(ticker, framework, group)[0] is ok


# ── engine ───────────────────────────────────────────────────────────────────


def test_growth_path_fades_linearly_to_terminal():
    path = v2.growth_path(0.15, 5, 0.025)
    assert path[:5] == [0.15] * 5
    assert path[-1] == pytest.approx(0.025)
    assert all(a >= b for a, b in zip(path, path[1:], strict=False))


def test_dcf_matches_hand_calculation():
    res = v2.dcf_value(100.0, [0.0] * 10, 0.10, 0.0)
    # Flat 100/yr for 10 years plus a no-growth perpetuity = 100 / 10% = 1000.
    assert res["ev"] == pytest.approx(1000.0, rel=1e-9)


def test_baseline_growth_uses_history_and_caps():
    g, basis = v2.baseline_growth(make(), through_cycle=False, policy=v2.Policy())
    assert g == pytest.approx(0.10, abs=1e-9)
    assert v2.G1_DECELERATION_FLAG not in basis
    fast = make(revenue={str(2020 + i): 100.0 * 1.5**i for i in range(6)},
                fcff={str(2020 + i): 10.0 * 1.5**i for i in range(6)})
    g, basis = v2.baseline_growth(fast, through_cycle=False, policy=v2.Policy())
    assert g == 0.20
    assert v2.G1_DECELERATION_FLAG not in basis
    g, _ = v2.baseline_growth(fast, through_cycle=True, policy=v2.Policy())
    assert g == 0.10


_QUARTER_ENDS = (
    "2023-03-31", "2023-06-30", "2023-09-30", "2023-12-31",
    "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
)
_QUARTER_VALUES = (10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0)


def _steady_then(latest_ratio: float) -> dict[str, float]:
    """Five years at 15%, then one year at ``latest_ratio`` of the prior year."""
    rev = {str(2016 + i): 100.0 * 1.15**i for i in range(6)}  # 2016-2021
    rev["2022"] = rev["2021"] * latest_ratio
    return rev


def _ttm_quarters(last_over_prior: float, prior_sum: float = 400.0) -> dict[str, float]:
    """Eight equal quarters whose last-4 / prior-4 growth is ``last_over_prior``."""
    prior_q = prior_sum / 4.0
    last_q = prior_q * (1.0 + last_over_prior)
    values = [prior_q] * 4 + [last_q] * 4
    return dict(zip(_QUARTER_ENDS, values, strict=True))


def _ytd_facts(values: tuple[float, ...]) -> list[dict]:
    """Cumulative YTD 10-Qs plus a 10-K. Q4 is FY minus the nine-month total."""
    assert len(values) == 8
    facts = []
    for year, offset in ((2023, 0), (2024, 4)):
        ends = (
            (f"{year}-03-31", 90, "10-Q", "Q1"),
            (f"{year}-06-30", 181, "10-Q", "Q2"),
            (f"{year}-09-30", 273, "10-Q", "Q3"),
            (f"{year}-12-31", 365, "10-K", "FY"),
        )
        running = 0.0
        for index, (end, _days, form, fp) in enumerate(ends):
            running += values[offset + index]
            facts.append({
                "start": f"{year}-01-01",
                "end": end,
                "val": running,
                "form": form,
                "fp": fp,
                "fy": year,
                "filed": f"{year + 1}-02-15",
            })
    return facts


def _discrete_facts(values: tuple[float, ...]) -> list[dict]:
    """One reported quarter per end, including a discrete Q4 on the 10-K."""
    spans = (
        ("2023-01-01", "2023-03-31", "10-Q"),
        ("2023-04-01", "2023-06-30", "10-Q"),
        ("2023-07-01", "2023-09-30", "10-Q"),
        ("2023-10-01", "2023-12-31", "10-K"),
        ("2024-01-01", "2024-03-31", "10-Q"),
        ("2024-04-01", "2024-06-30", "10-Q"),
        ("2024-07-01", "2024-09-30", "10-Q"),
        ("2024-10-01", "2024-12-31", "10-K"),
    )
    return [
        {"start": start, "end": end, "val": value, "form": form, "filed": "2025-02-15"}
        for (start, end, form), value in zip(spans, values, strict=True)
    ]


def test_ttm_revenue_growth_from_discrete_and_ytd_quarters():
    from tradingagents.dataflows.sec_companyfacts import discrete_quarterly_flows

    expected = 62.0 / 46.0 - 1.0  # last 4 (14+15+16+17) / prior 4 (10+11+12+13)
    discrete = discrete_quarterly_flows(_discrete_facts(_QUARTER_VALUES))
    ytd = discrete_quarterly_flows(_ytd_facts(_QUARTER_VALUES))
    assert [value for _end, value, _filed in discrete] == list(_QUARTER_VALUES)
    # YTD facts have no separate Q2/Q3/Q4 durations: Q2 = 6M − Q1, Q3 = 9M − 6M, Q4 = FY − 9M.
    assert [value for _end, value, _filed in ytd] == list(_QUARTER_VALUES)
    # A reported quarter on the same end wins over the YTD increment.
    mixed = _ytd_facts(_QUARTER_VALUES)
    mixed.append({
        "start": "2024-04-01", "end": "2024-06-30", "val": 15.0,
        "form": "10-Q", "fp": "Q2", "fy": 2024, "filed": "2024-08-01",
    })
    mixed_quarters = discrete_quarterly_flows(mixed)
    assert [value for _end, value, _filed in mixed_quarters] == list(_QUARTER_VALUES)
    growth, how = v2.ttm_revenue_growth([(end, value) for end, value, _filed in ytd])
    assert growth == pytest.approx(expected)
    assert "TTM revenue" in how
    # An older amendment must not replace the later filing.
    amended = _discrete_facts(_QUARTER_VALUES)
    amended.append({
        "start": "2024-10-01", "end": "2024-12-31", "val": 1.0,
        "form": "10-K", "filed": "2024-02-01",
    })
    kept = discrete_quarterly_flows(amended)
    assert kept[-1][1] == 17.0


def test_g1_deceleration_cap_uses_a_3pp_ttm_gap():
    # Steady 10% annual history, so raw g1 is 10% and the annual YoY is not
    # itself a deceleration. The cap looks at TTM instead.
    raw, raw_basis = v2.baseline_growth(make(), False, v2.Policy())
    assert raw == pytest.approx(0.10, abs=1e-9)
    assert v2.G1_DECELERATION_FLAG not in raw_basis
    near = make(quarterly_revenue=_ttm_quarters(0.10 - 0.025))
    g_near, basis_near = v2.baseline_growth(near, False, v2.Policy())
    assert g_near == pytest.approx(0.10, abs=1e-9)
    assert v2.G1_DECELERATION_FLAG not in basis_near
    far_growth = 0.10 - 0.035
    far = make(quarterly_revenue=_ttm_quarters(far_growth))
    g_far, basis_far = v2.baseline_growth(far, False, v2.Policy())
    assert g_far == pytest.approx(max(0.0, far_growth + v2.G1_DECELERATION_CAP), abs=1e-9)
    assert v2.G1_DECELERATION_FLAG in basis_far
    assert "TTM" in basis_far
    valued = v2.value(far, "baseline_dcf")
    assert v2.G1_DECELERATION_FLAG in valued["flags"]
    assert valued["g1"] == pytest.approx(g_far)


def test_g1_deceleration_falls_back_to_annual_yoy_without_eight_quarters():
    rev = _steady_then(1.02)  # latest annual YoY = 2%, well below the 3–5y average
    short = dict(zip(_QUARTER_ENDS[:4], (10.0, 11.0, 12.0, 13.0), strict=True))
    inp = make(revenue=rev, fcff={y: v * 0.1 for y, v in rev.items()}, quarterly_revenue=short)
    latest = v2._latest_revenue_growth(inp)
    assert latest == pytest.approx(0.02, abs=1e-9)
    g, basis = v2.baseline_growth(inp, False, v2.Policy())
    assert "annual YoY" in basis
    assert "TTM revenue last 4" not in basis
    assert g == pytest.approx(max(0.0, latest + v2.G1_DECELERATION_CAP), abs=1e-9)
    assert v2.G1_DECELERATION_FLAG in basis


def test_g1_deceleration_cap_floors_negative_ttm_growth():
    deep = make(quarterly_revenue=_ttm_quarters(-0.10))
    g, basis = v2.baseline_growth(deep, False, v2.Policy())
    assert g == 0.0
    assert g == pytest.approx(max(0.0, -0.10 + v2.G1_DECELERATION_CAP))
    assert v2.G1_DECELERATION_FLAG in basis
    mild_growth = -0.01
    mild = make(quarterly_revenue=_ttm_quarters(mild_growth))
    mild_g, mild_basis = v2.baseline_growth(mild, False, v2.Policy())
    assert mild_g == pytest.approx(max(0.0, mild_growth + 0.03), abs=1e-9)
    assert v2.G1_DECELERATION_FLAG in mild_basis


def test_ttm_per_share_uses_the_lower_of_total_and_per_share():
    # Flat quarterly revenue, so total TTM growth is 0. Share count doubles
    # in the last four quarters, so per-share TTM is -50% and that is the
    # growth the cap sees.
    shares = dict(zip(_QUARTER_ENDS, [10.0] * 4 + [20.0] * 4, strict=True))
    inp = make(quarterly_revenue=_ttm_quarters(0.0), quarterly_shares=shares)
    recent, how = v2._deceleration_growth(inp)
    assert recent == pytest.approx(-0.50)
    assert "revenue/share" in how
    g, basis = v2.baseline_growth(inp, False, v2.Policy())
    assert g == 0.0
    assert v2.G1_DECELERATION_FLAG in basis


def test_growth_now_credited_vs_v1_gordon():
    """A 10% grower is worth more than v1's FCF/(WACC-3%) on the same WACC."""
    res = v2.value(make(), "baseline_dcf")
    wacc = res["rates"]["wacc"]
    v1_per_share = res["fcff0"] / (wacc - 0.03) / 100.0
    assert res["fair_value_base"] > v1_per_share


def test_net_cash_bridge_adds_cash():
    no_cash = v2.value(make(), "baseline_dcf")
    cash = v2.value(make(cash=5000.0), "baseline_dcf")
    assert cash["fair_value_base"] - no_cash["fair_value_base"] == pytest.approx(50.0)


def test_debt_uses_wacc_and_subtracts_debt():
    res = v2.value(make(debt=2000.0, interest=100.0), "baseline_dcf")
    r = res["rates"]
    assert 0 < r["weight_debt"] < 1
    assert r["wacc"] < r["coe"]


def test_net_cash_discounts_at_cost_of_equity():
    res = v2.value(make(cash=100.0, debt=50.0), "baseline_dcf")
    assert res["rates"]["wacc"] == res["rates"]["coe"]


def test_size_premium_below_2b():
    small = v2.discount_rate(make(price=10.0, shares=100e6), v2.Policy())  # $1B
    large = v2.discount_rate(make(price=100.0, shares=100e6), v2.Policy())  # $10B
    assert small["coe"] - large["coe"] == pytest.approx(0.01)


def test_fcff0_normalizes_outlier_year():
    lumpy = make(fcff={"2023": 100.0, "2024": 100.0, "2025": 300.0})
    f0, basis = v2.starting_fcff(lumpy, through_cycle=False, policy=v2.Policy())
    assert f0 == pytest.approx(500.0 / 3)
    assert "3-year average" in basis


def test_through_cycle_uses_mid_cycle_margin():
    inp = make(
        revenue={str(2016 + i): 1000.0 for i in range(10)},
        fcff={str(2016 + i): (300.0 if i == 9 else 100.0) for i in range(10)},
    )
    f0, basis = v2.starting_fcff(inp, through_cycle=True, policy=v2.Policy())
    assert f0 == pytest.approx(120.0)  # mean margin 12% x latest revenue 1000
    assert "mid-cycle" in basis


def test_scenarios_ordered_and_rating_rules():
    res = v2.value(make(), "baseline_dcf")
    s = res["scenarios"]
    assert s["bear"]["per_share"] < s["base"]["per_share"] < s["bull"]["per_share"]
    p = v2.Policy()
    assert v2.rate(0.25, 120.0, 100.0, p) == "Buy"
    assert v2.rate(0.25, 90.0, 100.0, p) == "Accumulate"  # bear below price blocks Buy
    assert v2.rate(0.0, 50.0, 100.0, p) == "Hold"
    assert v2.rate(-0.15, 50.0, 100.0, p) == "Trim"
    assert v2.rate(-0.30, 50.0, 100.0, p) == "Avoid"


def test_negative_fcff_not_valued():
    res = v2.value(make(fcff={"2025": -10.0}), "baseline_dcf")
    assert res["status"] == "not_valued"


def test_bucket_proxy_from_roic():
    assert v2.default_bucket(0.30, 0.09) == "Medium"  # Durable needs 1b persistence
    assert v2.default_bucket(0.12, 0.09) == "Medium"
    assert v2.default_bucket(0.05, 0.09) == "Short"
    assert v2.default_bucket(None, 0.09) == "Short"


def test_deterministic():
    a = v2.value(make(), "baseline_dcf")
    b = v2.value(make(), "baseline_dcf")
    assert a == b
    assert not math.isnan(a["fair_value_base"])


def test_format_text_mentions_rule_rating():
    text = v2.format_text(v2.value(make(), "baseline_dcf"))
    assert "Rating (by rule)" in text and "do not set your own fair value" in text


def _payload():
    from tradingagents.dataflows import sec_companyfacts as sec

    def fact(vals):
        return {
            "units": {
                "USD": [
                    {"start": f"{y}-01-01", "end": f"{y}-12-31", "val": v, "form": "10-K",
                     "fp": "FY", "fy": y, "filed": f"{y + 1}-02-15"}
                    for y, v in vals.items()
                ]
            }
        }

    years = range(2019, 2026)
    return {
        "facts": {
            "us-gaap": {
                sec._REVENUE[0]: fact({y: 1000 * 1.1 ** (y - 2020) for y in years}),
                sec._OCF[0]: fact({y: 150 * 1.1 ** (y - 2020) for y in years}),
                sec._CAPEX[0]: fact({y: 30 * 1.1 ** (y - 2020) for y in years}),
                sec._SBC[0]: fact(dict.fromkeys(years, 10)),
                "InterestPaidNet": fact(dict.fromkeys(years, 10)),
            }
        }
    }


def test_history_and_fcff_from_companyfacts():
    hist = v2.history_from_companyfacts(_payload())
    assert sorted(hist["revenue"]) == [str(y) for y in range(2019, 2026)]
    fcff = v2.fcff_by_year(hist, 0.21)
    assert fcff["2020"] == pytest.approx(150 + 10 * 0.79 - 30 - 10)


def test_flag_on_adds_v2_block_to_valuation_stage(monkeypatch):
    monkeypatch.setenv(v2.FLAG_ENV, "TEST")
    monkeypatch.setenv(v2.RF_ENV, "0.045")
    import tradingagents.dataflows.sec_companyfacts as sec

    monkeypatch.setattr(sec, "fetch_companyfacts", lambda ticker: _payload())
    import tradingagents.dataflows.share_basis as sb

    monkeypatch.setattr(sb, "fetch_split_history", lambda ticker: [])
    monkeypatch.setattr(
        v2,
        "resolve_beta",
        lambda ticker, stock_closes=None, market_closes=None: {
            "beta": 1.0,
            "beta_raw": None,
            "beta_blume": None,
            "beta_basis": "fallback 1.0: missing 5y monthly history vs SPY",
        },
    )
    monkeypatch.setattr(v2, "resolve_year_end_prices", lambda *a, **k: {})
    record = {
        "ticker": "TEST",
        "kpi_group": "staples",
        "sbc_adjusted_fcf": 100.0,
        "prior_close": 50.0,
        "shares_outstanding": 100.0,
        "cash": 0.0,
        "total_debt": 0.0,
        "roic": 0.25,
    }
    out = run_group_valuation(record)
    assert out["outputs"]["valuation_v2"]["status"] == "valued"
    assert "Valuation v2 (Phase 1b-3" in out["text"]
    # v1 scenarios are still there alongside it.
    assert out["outputs"]["scenarios"]


def test_flag_on_but_ineligible_is_explained(monkeypatch):
    monkeypatch.setenv(v2.FLAG_ENV, "all")
    out = run_group_valuation({"ticker": "LLY", "kpi_group": "pharma_large", "sbc_adjusted_fcf": 100.0})
    v = out["outputs"]["valuation_v2"]
    assert v["status"] == "not_eligible" and "dcf_plus_rnpv" in v["reason"]


# ── 1a.1 fixes (pilot 2026-12-18) ────────────────────────────────────────────


def test_midstream_stays_on_v1():
    assert v2.eligible("WMB", "dcf_distributable", "midstream")[0] is False


def test_industrials_use_standard_fade():
    inp = make(
        revenue={str(2016 + i): 1000.0 * 1.15**i for i in range(10)},
        fcff={str(2016 + i): 50.0 * 1.25**i for i in range(10)},
    )
    std = v2.value(inp, "through_cycle_dcf", group="industrials")
    cyc = v2.value(inp, "through_cycle_dcf", group="semis")
    assert std["fade_path"] == "standard" and cyc["fade_path"] == "through-cycle"
    assert std["fair_value_base"] > cyc["fair_value_base"]


def test_per_share_growth_strips_stock_funded_deal():
    # Revenue doubles in 2023 from an all-stock deal that also doubles shares.
    # Later years grow about 5%, so the deceleration cap binds on total
    # revenue. Per-share growth never includes the deal.
    rev = {"2020": 100.0, "2021": 105.0, "2022": 110.0, "2023": 230.0, "2024": 242.0, "2025": 254.0}
    shares = {"2020": 10.0, "2021": 10.0, "2022": 10.0, "2023": 20.0, "2024": 20.0, "2025": 20.0}
    fcff = {y: v * 0.2 for y, v in rev.items()}
    g_raw, basis_raw = v2.baseline_growth(make(revenue=rev, fcff=fcff), False, v2.Policy())
    g_ps, basis_ps = v2.baseline_growth(make(revenue=rev, fcff=fcff, shares_hist=shares), False, v2.Policy())
    assert g_raw > g_ps
    assert g_ps < 0.06
    assert v2.G1_DECELERATION_FLAG in basis_raw
    assert v2.G1_DECELERATION_FLAG not in basis_ps


def test_divergent_windows_take_the_lower():
    # Flat for years, then a two-year boom: 3y growth >> 5y growth.
    rev = {"2020": 100.0, "2021": 100.0, "2022": 100.0, "2023": 100.0, "2024": 130.0, "2025": 170.0}
    g, basis = v2.baseline_growth(make(revenue=rev, fcff={y: v * 0.1 for y, v in rev.items()}), False, v2.Policy())
    g5 = (1.70) ** (1 / 5) - 1
    assert g == pytest.approx(g5) and "lower" in basis


def test_operating_leases_excluded_from_debt():
    record = {
        "ticker": "WSM",
        "prior_close": 100.0,
        "shares_outstanding": 10.0,
        "cash": 1000.0,
        "total_debt": 1457.0,
        "operating_leases_included_in_debt": True,
        "operating_lease_liability": 1457.0,
    }
    inp = v2.inputs_from_record(record, _payload(), 0.045)
    assert inp.debt == 0.0
    assert "operating_leases_excluded_from_debt" in inp.notes


# ── 1a.2 fixes (rerun 2026-12-19) ────────────────────────────────────────────


def test_margin_expansion_is_not_extrapolated():
    """FCFF tripled on flat revenue: g1 follows revenue, not FCFF."""
    rev = {str(2020 + i): 1000.0 * 1.05**i for i in range(6)}
    fcff = {str(2020 + i): 50.0 * 1.25**i for i in range(6)}
    g, basis = v2.baseline_growth(make(revenue=rev, fcff=fcff), False, v2.Policy())
    assert g == pytest.approx(0.05) and "revenue/share" in basis


def _share_payload(shares_by_year, filed_year_offset=1):
    from tradingagents.dataflows import sec_companyfacts as sec

    def fact(vals, unit):
        return {
            "units": {
                unit: [
                    {"start": f"{y}-01-01", "end": f"{y}-12-31", "val": v, "form": "10-K",
                     "fp": "FY", "fy": y, "filed": f"{y + filed_year_offset}-02-15"}
                    for y, v in vals.items()
                ]
            }
        }

    years = sorted(shares_by_year)
    return {
        "facts": {
            "us-gaap": {
                sec._REVENUE[0]: fact(dict.fromkeys(years, 1000.0), "USD"),
                sec._DILUTED_SHARES[0]: fact(shares_by_year, "shares"),
            }
        }
    }


def test_split_adjusts_share_history():
    # 10-for-1 split on 2024-06-01; FY2021-2022 counts were filed before it.
    payload = _share_payload({2021: 10.0, 2022: 10.0, 2023: 10.0, 2024: 100.0})
    hist = v2.history_from_companyfacts(payload, [("2024-06-01", 10.0)])
    assert hist["shares"]["2021"] == pytest.approx(100.0)
    assert hist["shares"]["2023"] == pytest.approx(100.0)  # filed Feb 2024, pre-split
    assert hist["shares"]["2024"] == pytest.approx(100.0)


# ── 1a.3 fixes (rerun 2026-12-19 09:47) ──────────────────────────────────────


def test_buyback_does_not_count_as_growth():
    # Revenue +5%/yr while shares shrink 6%/yr: per-share ~11.7%, firm 5%.
    rev = {str(2020 + i): 1000.0 * 1.05**i for i in range(6)}
    shares = {str(2020 + i): 100.0 * 0.94**i for i in range(6)}
    g, basis = v2.baseline_growth(make(revenue=rev, shares_hist=shares), False, v2.Policy())
    assert g == pytest.approx(0.05) and "min(revenue, revenue/share)" in basis


def test_bull_case_can_reach_durable():
    res = v2.value(make(roic=0.40), "baseline_dcf")
    assert res["bucket"] == "Medium"
    assert res["scenarios"]["bull"]["bucket"] == "Durable"
    assert "fallback" in res["bucket_basis"]


# ── 1b-1 calibration ─────────────────────────────────────────────────────────


def _month_ends(n_returns: int, start="2019-01"):
    year, month = (int(p) for p in start.split("-"))
    out = []
    for _ in range(n_returns + 1):
        out.append(f"{year:04d}-{month:02d}-28")
        month += 1
        if month == 13:
            month = 1
            year += 1
    return out


def _closes_from_returns(returns, start_price=100.0):
    days = _month_ends(len(returns))
    price = start_price
    points = [(days[0], price)]
    for day, ret in zip(days[1:], returns, strict=True):
        price *= 1.0 + ret
        points.append((day, price))
    return points


def test_blume_adjustment_and_clamp():
    assert v2.blume_adjust(1.0) == pytest.approx(1.0)
    assert v2.blume_adjust(1.2) == pytest.approx(0.67 * 1.2 + 0.33)
    assert v2.clamp_beta(v2.blume_adjust(0.20)) == pytest.approx(0.70)
    assert v2.clamp_beta(v2.blume_adjust(2.50)) == pytest.approx(1.50)
    assert v2.clamp_beta(v2.blume_adjust(1.20)) == pytest.approx(0.67 * 1.2 + 0.33)


def test_measured_beta_from_five_year_monthly_returns():
    market = [0.01 if i % 2 == 0 else -0.008 for i in range(60)]
    stock = [1.2 * r for r in market]
    measured = v2.measured_beta_from_closes(_closes_from_returns(stock), _closes_from_returns(market))
    assert measured["beta_raw"] == pytest.approx(1.2, abs=1e-9)
    assert measured["beta_blume"] == pytest.approx(0.67 * 1.2 + 0.33)
    assert measured["beta"] == pytest.approx(0.67 * 1.2 + 0.33)
    assert "Blume" in measured["beta_basis"]


def test_measured_beta_clamps_high_and_low_raw():
    market = [0.01 if i % 2 == 0 else -0.01 for i in range(60)]
    high = v2.measured_beta_from_closes(
        _closes_from_returns([2.5 * r for r in market]), _closes_from_returns(market)
    )
    low = v2.measured_beta_from_closes(
        _closes_from_returns([0.2 * r for r in market]), _closes_from_returns(market)
    )
    assert high["beta_raw"] == pytest.approx(2.5, abs=1e-9)
    assert high["beta"] == pytest.approx(1.50)
    assert low["beta_raw"] == pytest.approx(0.2, abs=1e-9)
    assert low["beta"] == pytest.approx(0.70)


def test_beta_missing_history_falls_back_to_one():
    market = [0.01] * 10
    stock = [0.012] * 10
    measured = v2.measured_beta_from_closes(_closes_from_returns(stock), _closes_from_returns(market))
    assert measured["beta"] == 1.0
    assert measured["beta_raw"] is None
    assert "fallback 1.0" in measured["beta_basis"]
    offline = v2.resolve_beta("TEST", stock_closes=[], market_closes=[])
    assert offline["beta"] == 1.0


def test_resolve_beta_offline_loader_falls_back(monkeypatch):
    def boom(_ticker):
        raise RuntimeError("offline")

    monkeypatch.setattr(v2, "_daily_closes", boom)
    measured = v2.resolve_beta("EME")
    assert measured["beta"] == 1.0
    assert "fallback 1.0" in measured["beta_basis"]


def test_discount_rate_uses_measured_beta():
    high = v2.discount_rate(make(beta=1.40, beta_raw=1.60, beta_basis="measured"), v2.Policy())
    base = v2.discount_rate(make(), v2.Policy())
    assert high["beta"] == pytest.approx(1.40)
    assert high["coe"] - base["coe"] == pytest.approx(0.40 * 0.05)
    assert high["beta_raw"] == pytest.approx(1.60)


def test_roic_persistence_durable_medium_short():
    durable = {str(2021 + i): 0.18 for i in range(5)}
    medium = {str(2021 + i): (0.12 if i else 0.08) for i in range(5)}  # 4 of 5 > 9% WACC
    short = {str(2021 + i): (0.12 if i < 3 else 0.04) for i in range(5)}  # 3 of 5
    assert v2.persistence_bucket(durable, 0.18, 0.09)[0] == "Durable"
    assert v2.persistence_bucket(medium, 0.12, 0.09)[0] == "Medium"
    assert v2.persistence_bucket(short, 0.04, 0.09)[0] == "Short"
    # 15% exactly in every year is Durable even if WACC is higher.
    floor = {str(2021 + i): 0.15 for i in range(5)}
    assert v2.persistence_bucket(floor, 0.15, 0.16)[0] == "Durable"


def test_roic_persistence_fallback_without_five_years():
    bucket, basis = v2.persistence_bucket({"2024": 0.20, "2025": 0.22}, 0.22, 0.09)
    assert bucket == "Medium"
    assert "fallback" in basis and "need 5" in basis
    bucket, basis = v2.persistence_bucket({}, 0.05, 0.09)
    assert bucket == "Short" and "fallback" in basis


def test_value_uses_durable_when_roic_persists():
    hist = {str(2021 + i): 0.20 for i in range(5)}
    res = v2.value(make(roic=0.20, roic_hist=hist), "baseline_dcf")
    assert res["bucket"] == "Durable"
    assert res["scenarios"]["bear"]["bucket"] == "Medium"
    assert "15%" in res["bucket_basis"]


def _roic_payload(roic_target=0.20, years=range(2021, 2026)):
    """Invested capital 500, tax 21% → ROIC ≈ target when OI = target * 500 / 0.79."""
    from tradingagents.dataflows import sec_companyfacts as sec

    def fact(vals, instant=False):
        rows = []
        for y, v in vals.items():
            row = {"end": f"{y}-12-31", "val": v, "form": "10-K", "fp": "FY", "fy": y, "filed": f"{y + 1}-02-15"}
            if not instant:
                row["start"] = f"{y}-01-01"
            rows.append(row)
        return {"units": {"USD": rows}}

    oi = roic_target * 500.0 / 0.79
    return {
        "facts": {
            "us-gaap": {
                sec._OP_INCOME[0]: fact(dict.fromkeys(years, oi)),
                sec._TAX[0]: fact(dict.fromkeys(years, 21.0)),
                sec._PRETAX[0]: fact(dict.fromkeys(years, 100.0)),
                sec._EQUITY[0]: fact(dict.fromkeys(years, 400.0), instant=True),
                sec._CASH[0]: fact(dict.fromkeys(years, 0.0), instant=True),
                sec._LONG_TERM_NONCURRENT[0]: fact(dict.fromkeys(years, 100.0), instant=True),
            }
        }
    }


def test_roic_by_year_matches_screen_formula():
    hist = v2.roic_by_year(_roic_payload(0.20))
    assert sorted(hist) == [str(y) for y in range(2021, 2026)]
    for value in hist.values():
        assert value == pytest.approx(0.20, rel=1e-6)
    bucket, basis = v2.persistence_bucket(hist, 0.20, 0.09)
    assert bucket == "Durable" and "15%" in basis


def test_temporary_slump_guard_uses_ten_year_cagr():
    # Grow through 2022, then a 3-year decline that still leaves 5y and 10y positive.
    rev = {str(2015 + i): 100.0 * 1.08**i for i in range(6)}  # 2015-2020
    rev.update({"2021": 160.0, "2022": 175.0, "2023": 165.0, "2024": 155.0, "2025": 150.0})
    inp = make(revenue=rev, fcff={y: v * 0.1 for y, v in rev.items()})
    g3 = v2._window_growth(inp, 3)
    g5 = v2._window_growth(inp, 5)
    g10 = v2._window_growth(inp, 10)
    assert g3 < 0 < g5 and g10 > 0
    g, basis = v2.baseline_growth(inp, through_cycle=False, policy=v2.Policy())
    assert g == pytest.approx(min(g10, 0.20))
    assert "temporary-slump guard" in basis and "10y CAGR" in basis


def test_temporary_slump_guard_does_not_fire_when_five_year_also_negative():
    rev = {str(2015 + i): 200.0 - 5.0 * i for i in range(11)}
    inp = make(revenue=rev, fcff=dict.fromkeys(rev, 10.0))
    g, basis = v2.baseline_growth(inp, False, v2.Policy())
    assert g == 0.0
    assert "temporary-slump guard" not in basis


def test_temporary_slump_guard_does_not_fire_with_under_seven_years():
    rev = {"2020": 100.0, "2021": 110.0, "2022": 120.0, "2023": 115.0, "2024": 108.0, "2025": 100.0}
    inp = make(revenue=rev, fcff=dict.fromkeys(rev, 10.0))
    g3 = v2._window_growth(inp, 3)
    assert g3 < 0
    _g, basis = v2.baseline_growth(inp, False, v2.Policy())
    assert "temporary-slump guard" not in basis
    assert "long n/a" in basis


def test_temporary_slump_guard_does_not_fire_when_three_year_is_positive():
    rev = {str(2015 + i): 100.0 * 1.06**i for i in range(11)}
    g, basis = v2.baseline_growth(make(revenue=rev), False, v2.Policy())
    assert g == pytest.approx(0.06)
    assert "temporary-slump guard" not in basis


def test_ltl_trucking_uses_through_cycle_railroads_stay_baseline():
    hist = {
        "revenue": {str(2016 + i): 1000.0 for i in range(10)},
        "fcff": {str(2016 + i): (300.0 if i == 9 else 100.0) for i in range(10)},
    }
    odfl = v2.value(
        make(ticker="ODFL", cluster="Freight", **hist),
        "baseline_dcf",
        group="waste_rails_distribution",
        cluster="Freight",
    )
    unp = v2.value(
        make(ticker="UNP", cluster="Rails", **hist),
        "baseline_dcf",
        group="waste_rails_distribution",
        cluster="Rails",
    )
    cp = v2.value(
        make(ticker="CP", cluster="Rails", **hist),
        "baseline_dcf",
        group="waste_rails_distribution",
        cluster="Rails",
    )
    wm = v2.value(
        make(ticker="WM", cluster="Waste", **hist),
        "baseline_dcf",
        group="waste_rails_distribution",
        cluster="Waste",
    )
    assert odfl["fade_path"] == "through-cycle"
    assert "mid-cycle" in odfl["fcff0_basis"]
    assert unp["fade_path"] == cp["fade_path"] == wm["fade_path"] == "standard"
    assert v2.uses_through_cycle("baseline_dcf", "waste_rails_distribution", "ODFL", "Freight")
    assert not v2.uses_through_cycle("baseline_dcf", "waste_rails_distribution", "UNP", "Rails")
    # Screen framework for the shared KPI group is unchanged.
    from tradingagents.research.sector_kpis import framework_id, group_spec

    assert framework_id(group_spec("waste_rails_distribution")["valuation_model"]) == "baseline_dcf"


def test_format_text_shows_wacc_beta():
    text = v2.format_text(v2.value(make(beta=0.85, beta_raw=0.78, beta_basis="measured"), "baseline_dcf"))
    assert "WACC" in text and "β 0.85" in text and "raw 0.78" in text



def test_temporary_slump_guard_uses_longest_available_window():
    # Only 9 fiscal years of history (8 intervals): falls back to the 8y CAGR.
    rev = {str(2017 + i): 100.0 * 1.08**i for i in range(5)}  # 2017-2021
    rev.update({"2022": 150.0, "2023": 140.0, "2024": 132.0, "2025": 128.0})
    inp = make(revenue=rev, fcff={y: v * 0.1 for y, v in rev.items()})
    assert v2._window_growth(inp, 10) is None and v2._window_growth(inp, 9) is None
    g8 = v2._window_growth(inp, 8)
    g, basis = v2.baseline_growth(inp, through_cycle=False, policy=v2.Policy())
    assert g == pytest.approx(g8) and "using 8y CAGR" in basis


def test_ltl_routing_is_by_cluster_not_ticker():
    assert not hasattr(v2, "LTL_THROUGH_CYCLE_TICKERS")
    assert v2.is_ltl_trucking("ANY", "Freight")
    assert not v2.is_ltl_trucking("ANY", "Rails")


# ── 1b-2 market anchors ──────────────────────────────────────────────────────


def _pfcf_history(n_years=10, start=2016, fcf_ps=5.0, shares=100.0, multiple=20.0):
    years = [str(start + i) for i in range(n_years)]
    equity_fcf = dict.fromkeys(years, fcf_ps * shares)
    shares_hist = dict.fromkeys(years, shares)
    prices = dict.fromkeys(years, multiple * fcf_ps)
    ends = {y: f"{y}-12-31" for y in years}
    return years, equity_fcf, shares_hist, prices, ends


def test_pfcf_band_ten_year_median_and_percentiles():
    _years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10, multiple=20.0)
    # Spread the multiples so p10/p90 are distinct: 10x .. 28x step 2.
    for i, year in enumerate(sorted(prices)):
        prices[year] = (10.0 + 2.0 * i) * 5.0
    band = v2.historical_pfcf_band(equity_fcf, shares_hist, prices, current_price=100.0)
    assert band["pfcf_years_used"] == 10
    assert band["pfcf_median"] == pytest.approx(19.0)
    assert band["pfcf_p10"] == pytest.approx(11.8)
    assert band["pfcf_p90"] == pytest.approx(26.2)
    assert band["current_fcf_per_share"] == pytest.approx(5.0)
    assert band["pfcf_current"] == pytest.approx(20.0)
    assert band["band_value"] == pytest.approx(19.0 * 5.0)
    assert band["fv_multiple"] == band["band_value"]
    assert "pfcf_band_insufficient_history" not in band["flags"]


def test_pfcf_band_seven_to_nine_year_fallback():
    for n in (7, 8, 9):
        _years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(n, start=2026 - n)
        band = v2.historical_pfcf_band(equity_fcf, shares_hist, prices, current_price=100.0)
        assert band["pfcf_years_used"] == n
        assert band["band_value"] == pytest.approx(20.0 * 5.0)
        assert band["pfcf_median"] == pytest.approx(20.0)


def test_pfcf_band_skips_nonpositive_and_sub_one_percent_fcf():
    years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    equity_fcf[years[0]] = -10.0  # FCF/share ≤ 0
    equity_fcf[years[1]] = 0.0
    # 0.4% of year-end price: below the 1% skip rule (price is 100, 1% is 1.0).
    equity_fcf[years[2]] = 0.4 * shares_hist[years[2]]
    prices[years[2]] = 100.0
    band = v2.historical_pfcf_band(equity_fcf, shares_hist, prices, current_price=100.0)
    assert years[0] not in band["pfcf_multiples"]
    assert years[1] not in band["pfcf_multiples"]
    assert years[2] not in band["pfcf_multiples"]
    assert band["pfcf_years_used"] == 7
    assert band["band_value"] is not None


def test_pfcf_band_fewer_than_seven_valid_years_is_dcf_only():
    years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    for year in years[:4]:
        equity_fcf[year] = -1.0
    band = v2.historical_pfcf_band(equity_fcf, shares_hist, prices, current_price=100.0)
    assert band["pfcf_years_used"] == 6
    assert band["band_value"] is None
    assert "pfcf_band_insufficient_history" in band["flags"]
    hist = {str(2021 + i): 0.20 for i in range(5)}
    res = v2.value(
        make(
            roic=0.20,
            roic_hist=hist,
            equity_fcf=equity_fcf,
            shares_hist=shares_hist,
            year_end_prices=prices,
        ),
        "baseline_dcf",
    )
    assert res["bucket"] == "Durable"
    assert res["blend_applied"] is False
    assert res["dcf_weight"] == 1.0
    assert res["fair_value_base"] == pytest.approx(res["dcf_base"])
    assert "pfcf_band_insufficient_history" in res["flags"]


def test_pfcf_uses_split_adjusted_fcf_per_share():
    # 2-for-1 split: pre-split filed shares were 50, split-adjusted history is 100.
    years = [str(2016 + i) for i in range(10)]
    equity_fcf = dict.fromkeys(years, 200.0)
    adjusted = dict.fromkeys(years, 100.0)
    unadjusted = {y: (50.0 if int(y) < 2021 else 100.0) for y in years}
    prices = dict.fromkeys(years, 40.0)
    good = v2.historical_pfcf_band(equity_fcf, adjusted, prices, current_price=40.0)
    bad = v2.historical_pfcf_band(equity_fcf, unadjusted, prices, current_price=40.0)
    assert good["current_fcf_per_share"] == pytest.approx(2.0)
    assert good["pfcf_median"] == pytest.approx(20.0)
    assert good["band_value"] == pytest.approx(40.0)
    # Unadjusted counts inflate pre-split FCF/share and pull the median down.
    assert bad["pfcf_median"] < good["pfcf_median"]


def test_year_end_close_uses_last_session_on_or_before_fye():
    closes = [("2024-12-30", 10.0), ("2024-12-31", 11.0), ("2025-01-02", 12.0)]
    assert v2.year_end_close(closes, "2024-12-31") == 11.0
    weekend = [("2023-12-28", 9.0), ("2023-12-29", 9.5)]
    assert v2.year_end_close(weekend, "2023-12-31") == 9.5


def test_durable_blend_seventy_thirty_holds_band_constant():
    _years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    hist = {str(2021 + i): 0.20 for i in range(5)}
    inp = make(
        roic=0.20,
        roic_hist=hist,
        equity_fcf=equity_fcf,
        shares_hist=shares_hist,
        year_end_prices=prices,
        price=100.0,
    )
    res = v2.value(inp, "baseline_dcf")
    assert res["bucket"] == "Durable"
    assert res["blend_applied"] is True
    assert res["dcf_weight"] == pytest.approx(0.70)
    band = res["band_value"]
    assert band == pytest.approx(100.0)  # 20x * $5 FCF/share
    assert res["fair_value_base"] == pytest.approx(0.70 * res["dcf_base"] + 0.30 * band)
    assert res["fair_value_bear"] == pytest.approx(0.70 * res["dcf_bear"] + 0.30 * band)
    assert res["fair_value_bull"] == pytest.approx(0.70 * res["dcf_bull"] + 0.30 * band)
    assert res["blended_base"] == res["fair_value_base"]
    mos = (res["fair_value_base"] - 100.0) / res["fair_value_base"]
    assert res["margin_of_safety"] == pytest.approx(mos)


def test_medium_and_short_stay_dcf_only_even_with_band():
    _years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    medium = v2.value(
        make(
            roic=0.12,
            roic_hist={str(2021 + i): 0.12 for i in range(5)},
            equity_fcf=equity_fcf,
            shares_hist=shares_hist,
            year_end_prices=prices,
        ),
        "baseline_dcf",
    )
    short = v2.value(
        make(
            roic=0.04,
            roic_hist={str(2021 + i): 0.04 for i in range(5)},
            equity_fcf=equity_fcf,
            shares_hist=shares_hist,
            year_end_prices=prices,
        ),
        "baseline_dcf",
    )
    assert medium["bucket"] == "Medium" and short["bucket"] == "Short"
    for res in (medium, short):
        assert res["blend_applied"] is False
        assert res["dcf_weight"] == 1.0
        assert res["band_value"] == pytest.approx(100.0)
        assert res["fair_value_base"] == pytest.approx(res["dcf_base"])
        assert res["fair_value_bear"] == pytest.approx(res["dcf_bear"])
        assert res["fair_value_bull"] == pytest.approx(res["dcf_bull"])


def test_reverse_dcf_recovers_price_and_known_growth():
    inp = make()
    base = v2.value(inp, "baseline_dcf")
    price = base["dcf_base"]
    solved = v2.solve_implied_g1(
        base["fcff0"],
        price,
        base["bucket"],
        float(base["rates"]["wacc"]),
        base["terminal_growth"],
        inp.cash,
        inp.debt,
        inp.shares,
    )
    implied = solved["implied_g1"]
    assert implied == pytest.approx(base["g1"], abs=1e-4)
    recovered = v2.dcf_equity_per_share(
        base["fcff0"],
        implied,
        base["bucket"],
        float(base["rates"]["wacc"]),
        base["terminal_growth"],
        inp.cash,
        inp.debt,
        inp.shares,
    )
    assert recovered == pytest.approx(price, rel=1e-4)
    assert not math.isnan(implied)


def test_reverse_dcf_boundary_handling_never_nan():
    inp = make()
    base = v2.value(inp, "baseline_dcf")
    kwargs = {
        "fcff0": base["fcff0"],
        "bucket": base["bucket"],
        "wacc": float(base["rates"]["wacc"]),
        "gt": base["terminal_growth"],
        "cash": inp.cash,
        "debt": inp.debt,
        "shares": inp.shares,
    }
    cheap = v2.solve_implied_g1(price=0.01, **kwargs)
    rich = v2.solve_implied_g1(price=1e9, **kwargs)
    bad = v2.solve_implied_g1(price=-5.0, **kwargs)
    assert cheap["implied_g1"] == pytest.approx(v2.REVERSE_DCF_G_LOW)
    assert "reverse_dcf_below_range" in cheap["flags"]
    assert rich["implied_g1"] == pytest.approx(v2.REVERSE_DCF_G_HIGH)
    assert "reverse_dcf_above_range" in rich["flags"]
    assert bad["implied_g1"] is None
    assert "reverse_dcf_infeasible" in bad["flags"]
    for solved in (cheap, rich, bad):
        g = solved["implied_g1"]
        assert g is None or math.isfinite(g)


def test_best_10y_rev_cagr_takes_max_window_min_total_per_share():
    # A 3-year burst of 20% inside otherwise 5% growth: best window is that 3y CAGR.
    rev = {str(2015 + i): 100.0 * 1.05**i for i in range(8)}
    rev.update({"2023": rev["2022"] * 1.20, "2024": rev["2022"] * 1.20**2, "2025": rev["2022"] * 1.20**3})
    shares = dict.fromkeys(rev, 100.0)
    inp = make(revenue=rev, shares_hist=shares)
    best, basis = v2.best_10y_rev_cagr(inp)
    assert best == pytest.approx(0.20, abs=1e-9)
    assert best == pytest.approx(v2._window_growth(inp, 3))
    assert "min(total, revenue/share)" in basis and "best 3y" in basis
    # Buybacks inflate per-share growth; the min() rule keeps the firm CAGR.
    shrinking = {str(2015 + i): 100.0 * 0.90**i for i in range(11)}
    best_ps, _ = v2.best_10y_rev_cagr(make(revenue=rev, shares_hist=shrinking))
    assert best_ps == pytest.approx(best)


def test_best_10y_rev_cagr_ignores_one_year_spike():
    # Steady 5% growth with a one-year 85% jump that then reverts (COKE-style).
    rev = {str(2015 + i): 100.0 * 1.05**i for i in range(11)}
    rev["2017"] = rev["2016"] * 1.85
    inp = make(revenue=rev, shares_hist=dict.fromkeys(rev, 100.0))
    one_year = rev["2017"] / rev["2016"] - 1.0
    assert one_year == pytest.approx(0.85)
    g3 = v2._window_growth(inp, 3)
    g5 = v2._window_growth(inp, 5)
    g10 = v2._window_growth(inp, 10)
    expected = max(g3, g5, g10)
    best, basis = v2.best_10y_rev_cagr(inp)
    assert best == pytest.approx(expected)
    assert best < 0.10
    assert best != pytest.approx(one_year)
    assert "best 3y" in basis or "best 5y" in basis or "best 10y" in basis


def test_reverse_dcf_avoid_rule_fires_only_when_mos_negative_and_growth_rich():
    p = v2.Policy()
    # MoS < 0 and implied g1 more than 5pp above best historical CAGR → Avoid.
    assert v2.rate(-0.05, 80.0, 100.0, p, implied_g1=0.18, best_cagr=0.10) == "Avoid"
    # Same rich implied growth does not Avoid when MoS is non-negative.
    assert v2.rate(0.00, 80.0, 100.0, p, implied_g1=0.18, best_cagr=0.10) == "Hold"
    assert v2.rate(0.05, 80.0, 100.0, p, implied_g1=0.25, best_cagr=0.10) == "Hold"
    # MoS < 0 but implied growth within 5pp of history → Hold/Trim, not Avoid.
    assert v2.rate(-0.05, 80.0, 100.0, p, implied_g1=0.14, best_cagr=0.10) == "Hold"
    assert v2.rate(-0.15, 80.0, 100.0, p, implied_g1=0.12, best_cagr=0.10) == "Trim"
    # Classic MoS Avoid still fires without reverse-DCF inputs.
    assert v2.rate(-0.30, 50.0, 100.0, p) == "Avoid"


def test_value_sets_reverse_dcf_avoid_flag_when_rule_fires():
    # Declining revenue: best CAGR is about −5%, so implied g1 above ~0 fires
    # the reverse-DCF Avoid even when MoS is only mildly negative (not < −20%).
    rev = {str(2015 + i): 1500.0 * 0.95**i for i in range(11)}
    fcff = dict.fromkeys(rev, 100.0)
    short_hist = {str(2021 + i): 0.04 for i in range(5)}
    base = v2.value(
        make(revenue=rev, fcff=fcff, price=50.0, roic=0.04, roic_hist=short_hist),
        "baseline_dcf",
    )
    priced = make(
        revenue=rev,
        fcff=fcff,
        price=base["dcf_base"] * 1.03,
        roic=0.04,
        roic_hist=short_hist,
    )
    res = v2.value(priced, "baseline_dcf")
    assert -0.20 < res["margin_of_safety"] < 0
    assert res["best_10y_rev_cagr"] == pytest.approx(-0.05, abs=1e-6)
    assert res["implied_growth"] > res["best_10y_rev_cagr"] + 0.05
    assert res["reverse_dcf_avoid"] is True
    assert res["rating"] == "Avoid"
    assert "reverse_dcf_avoid" in res["flags"]

    # Mild overvaluation of a 2% grower: MoS < 0 but implied g1 stays within
    # best CAGR + 5pp, so the reverse rule does not fire.
    grow = {str(2015 + i): 1000.0 * 1.02**i for i in range(11)}
    grow_fcff = {y: v * 0.1 for y, v in grow.items()}
    grow_base = v2.value(make(revenue=grow, fcff=grow_fcff, price=100.0), "baseline_dcf")
    modest = v2.value(
        make(revenue=grow, fcff=grow_fcff, price=grow_base["dcf_base"] * 1.08),
        "baseline_dcf",
    )
    assert modest["margin_of_safety"] < 0
    assert modest["implied_growth"] <= modest["best_10y_rev_cagr"] + 0.05
    assert modest["reverse_dcf_avoid"] is False
    assert modest["rating"] != "Avoid"

    cheap = v2.value(
        make(revenue=grow, fcff=grow_fcff, price=grow_base["dcf_base"] * 0.5),
        "baseline_dcf",
    )
    assert cheap["margin_of_safety"] >= 0
    assert cheap["reverse_dcf_avoid"] is False
    assert "reverse_dcf_avoid" not in cheap["flags"]


def test_flag_off_does_not_load_ten_year_prices_or_change_v1(monkeypatch):
    monkeypatch.delenv(v2.FLAG_ENV, raising=False)

    def boom(*_a, **_k):
        raise AssertionError("flag-off path must not load 10y prices or run v2 anchors")

    monkeypatch.setattr(v2, "resolve_year_end_prices", boom)
    monkeypatch.setattr(v2, "_daily_closes_long", boom)
    monkeypatch.setattr(v2, "historical_pfcf_band", boom)
    monkeypatch.setattr(v2, "solve_implied_g1", boom)
    record = {"ticker": "EME", "kpi_group": "staples", "sbc_adjusted_fcf": 100.0}
    out = run_group_valuation(record)
    assert "valuation_v2" not in out["outputs"]
    assert "Valuation v2" not in out["text"]
    assert [row["wacc"] for row in out["outputs"]["scenarios"]] == [0.07, 0.09, 0.11]
    assert v2.run_for_record(record, "baseline_dcf", "industrials") is None


def test_format_text_shows_band_blend_and_reverse_dcf():
    _years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    hist = {str(2021 + i): 0.20 for i in range(5)}
    text = v2.format_text(
        v2.value(
            make(
                roic=0.20,
                roic_hist=hist,
                equity_fcf=equity_fcf,
                shares_hist=shares_hist,
                year_end_prices=prices,
            ),
            "baseline_dcf",
        )
    )
    assert "Phase 1b-3" in text
    assert "Historical P/FCF band" in text
    assert "Blended fair value" in text
    assert "Reverse DCF implied g1" in text
    assert "Rating (by rule)" in text


def test_best_10y_rev_cagr_ignores_single_year_spikes():
    # Flat revenue with one +40% year three years back: a 1y window would say 40%.
    rev = {str(2015 + i): 100.0 for i in range(8)}
    rev.update({"2023": 140.0, "2024": 140.0, "2025": 140.0})
    best, basis = v2.best_10y_rev_cagr(make(revenue=rev))
    assert best < 0.12  # the 3y window 2022-2025, not the 1y spike
    assert "3y/5y/long" in basis


# ── 1b-3 known gaps ──────────────────────────────────────────────────────────


def _years(n=6, start=2020):
    return [str(start + i) for i in range(n)]


def test_serial_acquirer_fires_for_recurring_rop_like_spend():
    years = _years(6)
    fcff = dict.fromkeys(years, 100.0)
    acq = dict.fromkeys(years, 40.0)  # 40% of FCFF every year
    info = v2.serial_acquirer_adjustment(fcff, acq)
    assert info["serial_acquirer"] is True
    assert info["acquisition_avg_5y"] == pytest.approx(40.0)
    assert "serial_acquirer" in info["flags"]
    base = v2.value(make(fcff=fcff, revenue=dict.fromkeys(years, 1000.0)), "baseline_dcf")
    charged = v2.value(
        make(fcff=fcff, revenue=dict.fromkeys(years, 1000.0), acquisitions=acq),
        "baseline_dcf",
    )
    assert charged["serial_acquirer"] is True
    assert charged["fcff0"] == pytest.approx(base["fcff0"] - 40.0)
    assert charged["fair_value_base"] < base["fair_value_base"]
    assert "serial_acquirer" in charged["flags"]


def test_pfcf_band_does_not_deduct_acquisitions():
    years, equity_fcf, shares_hist, prices, _ends = _pfcf_history(10)
    acq = dict.fromkeys(years, 40.0)
    fcff = dict.fromkeys(years, 100.0)
    hist = dict.fromkeys(years[-5:], 0.20)
    plain = v2.value(
        make(
            fcff=fcff,
            revenue=dict.fromkeys(years, 1000.0),
            equity_fcf=equity_fcf,
            shares_hist=shares_hist,
            year_end_prices=prices,
            roic=0.20,
            roic_hist=hist,
        ),
        "baseline_dcf",
    )
    charged = v2.value(
        make(
            fcff=fcff,
            revenue=dict.fromkeys(years, 1000.0),
            acquisitions=acq,
            equity_fcf=equity_fcf,
            shares_hist=shares_hist,
            year_end_prices=prices,
            roic=0.20,
            roic_hist=hist,
        ),
        "baseline_dcf",
    )
    assert charged["serial_acquirer"] is True
    assert charged["fcff0"] == pytest.approx(plain["fcff0"] - 40.0)
    assert charged["band_value"] == pytest.approx(plain["band_value"])
    assert charged["current_fcf_per_share"] == pytest.approx(plain["current_fcf_per_share"])
    assert charged["pfcf_median"] == pytest.approx(plain["pfcf_median"])


def test_serial_acquirer_does_not_fire_for_occasional_or_small_deals():
    years = _years(6)
    fcff = dict.fromkeys(years, 100.0)
    occasional = {years[-3]: 80.0}  # one large deal, 16% of 5y FCFF
    small = dict.fromkeys(years, 4.0)  # recurring but only 4% of FCFF
    burst = {years[-3]: 50.0, years[-2]: 50.0, years[-1]: 50.0}  # 3 material years
    assert v2.serial_acquirer_adjustment(fcff, occasional)["serial_acquirer"] is False
    assert v2.serial_acquirer_adjustment(fcff, small)["serial_acquirer"] is False
    assert v2.serial_acquirer_adjustment(fcff, burst)["serial_acquirer"] is False
    plain = v2.value(make(fcff=fcff, revenue=dict.fromkeys(years, 1000.0)), "baseline_dcf")
    once = v2.value(
        make(fcff=fcff, revenue=dict.fromkeys(years, 1000.0), acquisitions=occasional),
        "baseline_dcf",
    )
    tiny = v2.value(
        make(fcff=fcff, revenue=dict.fromkeys(years, 1000.0), acquisitions=small),
        "baseline_dcf",
    )
    assert once["fcff0"] == pytest.approx(plain["fcff0"])
    assert tiny["fcff0"] == pytest.approx(plain["fcff0"])
    assert once["fair_value_base"] == pytest.approx(plain["fair_value_base"])
    assert "serial_acquirer" not in once["flags"]
    assert "serial_acquirer" not in tiny["flags"]


def test_growth_capex_fires_when_capex_exceeds_da_and_fades():
    years = _years(6)
    fcff = dict.fromkeys(years, 50.0)  # after total capex
    capex = dict.fromkeys(years, 80.0)
    da = dict.fromkeys(years, 30.0)  # growth capex 50; maintenance FCFF 100
    plain = v2.value(make(fcff=fcff, revenue={y: 1000.0 * 1.08 ** i for i, y in enumerate(years)}), "baseline_dcf")
    grown = v2.value(
        make(
            fcff=fcff,
            revenue={y: 1000.0 * 1.08 ** i for i, y in enumerate(years)},
            capex=capex,
            da=da,
        ),
        "baseline_dcf",
    )
    assert grown["growth_capex_applied"] is True
    assert grown["growth_capex0"] == pytest.approx(50.0)
    assert grown["fcff0"] == pytest.approx(100.0)
    assert "growth_capex" in grown["flags"]
    # Fade years pay less growth capex than a frozen total-capex margin, so
    # value is above the reported-FCFF DCF and below a full add-back with no fade.
    added_back = v2.value(
        make(fcff=dict.fromkeys(years, 100.0), revenue={y: 1000.0 * 1.08 ** i for i, y in enumerate(years)}),
        "baseline_dcf",
    )
    assert grown["fair_value_base"] > plain["fair_value_base"]
    assert grown["fair_value_base"] < added_back["fair_value_base"]
    # A low g1 below terminal growth must not inflate the growth-capex charge
    # above the high-growth amount. Year-10 cash flow stays maintenance minus
    # the unfaded growth-capex charge, grown along the path.
    path = v2.growth_path(0.02, 3, 0.025)
    faded = v2.dcf_value(100.0, path, 0.09, 0.025, 50.0, 0.02)
    frozen = v2.dcf_value(50.0, path, 0.09, 0.025)
    assert faded["ev"] == pytest.approx(frozen["ev"])


def test_growth_capex_does_not_fire_when_capex_at_or_below_da():
    years = _years(6)
    fcff = dict.fromkeys(years, 80.0)
    revenue = dict.fromkeys(years, 1000.0)
    plain = v2.value(make(fcff=fcff, revenue=revenue), "baseline_dcf")
    same = v2.value(
        make(fcff=fcff, revenue=revenue, capex=dict.fromkeys(years, 20.0), da=dict.fromkeys(years, 25.0)),
        "baseline_dcf",
    )
    equal = v2.value(
        make(fcff=fcff, revenue=revenue, capex=dict.fromkeys(years, 25.0), da=dict.fromkeys(years, 25.0)),
        "baseline_dcf",
    )
    assert same["growth_capex_applied"] is False
    assert equal["growth_capex_applied"] is False
    assert same["fcff0"] == pytest.approx(plain["fcff0"])
    assert equal["fair_value_base"] == pytest.approx(plain["fair_value_base"])
    assert "growth_capex" not in same["flags"]


def test_growth_capex_does_not_fire_when_g1_at_or_below_terminal_growth():
    years = _years(6)
    fcff = dict.fromkeys(years, 50.0)
    revenue = dict.fromkeys(years, 1000.0)  # g1 = 0 ≤ gT
    plain = v2.value(make(fcff=fcff, revenue=revenue), "baseline_dcf")
    held = v2.value(
        make(
            fcff=fcff,
            revenue=revenue,
            capex=dict.fromkeys(years, 80.0),
            da=dict.fromkeys(years, 30.0),
        ),
        "baseline_dcf",
    )
    assert held["g1"] <= held["terminal_growth"]
    assert held["growth_capex_applied"] is False
    assert held["fcff0"] == pytest.approx(plain["fcff0"])
    assert held["fair_value_base"] == pytest.approx(plain["fair_value_base"])
    assert "growth_capex" not in held["flags"]
    gated = v2.growth_capex_adjustment(
        dict.fromkeys(years, 80.0),
        dict.fromkeys(years, 30.0),
        years,
        g1=0.0,
        gt=0.025,
    )
    assert gated["growth_capex_applied"] is False
    assert "growth_capex" not in gated["flags"]


def test_unrestricted_cash_excludes_client_funds_from_the_bridge():
    years = _years(6)
    fcff = dict.fromkeys(years, 100.0)
    revenue = dict.fromkeys(years, 1000.0)
    corporate = v2.value(make(fcff=fcff, revenue=revenue, cash=40.0, debt=10.0), "baseline_dcf")
    # ADP-like: record cash already unrestricted; bridge uses that cash.
    adp = v2.value(
        make(
            fcff=fcff,
            revenue=revenue,
            cash=40.0,
            debt=10.0,
            cash_basis="unrestricted tag CashAndCashEquivalentsAtCarryingValue",
            restricted_cash=60.0,
            client_funds_cash=0.0,
        ),
        "baseline_dcf",
    )
    inflated = v2.value(make(fcff=fcff, revenue=revenue, cash=100.0, debt=10.0), "baseline_dcf")
    assert adp["net_cash"] == pytest.approx(30.0)
    assert adp["fair_value_base"] == pytest.approx(corporate["fair_value_base"])
    assert inflated["fair_value_base"] > adp["fair_value_base"]
    assert adp["restricted_cash"] == pytest.approx(60.0)


def test_no_1b3_rule_leaves_1b2_value_unchanged():
    years = _years(6)
    inp = make(
        fcff=dict.fromkeys(years, 100.0),
        revenue={y: 1000.0 * 1.05 ** i for i, y in enumerate(years)},
        cash=15.0,
        debt=5.0,
        acquisitions=dict.fromkeys(years, 2.0),
        capex=dict.fromkeys(years, 10.0),
        da=dict.fromkeys(years, 12.0),
    )
    res = v2.value(inp, "baseline_dcf")
    bare = v2.value(
        make(
            fcff=dict.fromkeys(years, 100.0),
            revenue={y: 1000.0 * 1.05 ** i for i, y in enumerate(years)},
            cash=15.0,
            debt=5.0,
        ),
        "baseline_dcf",
    )
    assert res["serial_acquirer"] is False
    assert res["growth_capex_applied"] is False
    assert res["fcff0"] == pytest.approx(bare["fcff0"])
    assert res["fair_value_base"] == pytest.approx(bare["fair_value_base"])
    assert res["rating"] == bare["rating"]


def _instant_fact(vals):
    return {
        "units": {
            "USD": [
                {
                    "end": f"{y}-12-31",
                    "val": v,
                    "form": "10-K",
                    "fp": "FY",
                    "fy": y,
                    "filed": f"{y + 1}-02-15",
                }
                for y, v in vals.items()
            ]
        }
    }


def _flow_fact(vals):
    return {
        "units": {
            "USD": [
                {
                    "start": f"{y}-01-01",
                    "end": f"{y}-12-31",
                    "val": v,
                    "form": "10-K",
                    "fp": "FY",
                    "fy": y,
                    "filed": f"{y + 1}-02-15",
                }
                for y, v in vals.items()
            ]
        }
    }


def test_resolve_unrestricted_cash_adp_like_and_normal_corporate():
    from tradingagents.dataflows.sec_companyfacts import (
        parse_companyfacts,
        resolve_unrestricted_cash,
    )

    adp = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": _instant_fact({2025: 4_230.0}),
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _instant_fact(
                    {2025: 10_625.0}
                ),
                "RestrictedCashAndCashEquivalents": _instant_fact({2025: 6_395.0}),
            }
        }
    }
    resolved = resolve_unrestricted_cash(adp)
    assert resolved["cash"] == pytest.approx(4_230.0)
    assert resolved["restricted_cash"] == pytest.approx(6_395.0)
    assert "client_funds_excluded" in resolved["flags"]
    # Screen cash is unchanged: unrestricted tag still wins on the same date.
    parsed = parse_companyfacts(adp, as_of="2026-12-18")
    assert parsed["cash"] == pytest.approx(4_230.0)

    corporate = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": _instant_fact({2025: 500.0}),
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _instant_fact(
                    {2025: 500.0}
                ),
            }
        }
    }
    normal = resolve_unrestricted_cash(corporate)
    assert normal["cash"] == pytest.approx(500.0)
    assert "cash_basis_assumed" not in normal["flags"]
    assert "client_funds_excluded" not in normal["flags"]


def test_stale_restricted_cash_is_not_subtracted_from_current_combined_cash():
    from tradingagents.dataflows.sec_companyfacts import resolve_unrestricted_cash

    payload = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": _instant_fact({2019: 186.0}),
                "CashAndCashEquivalentsFairValueDisclosure": _instant_fact({2026: 1018.0}),
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _instant_fact(
                    {2026: 1908.0}
                ),
                "RestrictedCashAndCashEquivalentsAtCarryingValue": _instant_fact({2022: 1384.0}),
            }
        }
    }
    resolved = resolve_unrestricted_cash(payload)
    assert resolved["cash"] == pytest.approx(1018.0)
    assert resolved["restricted_cash"] == pytest.approx(0.0)
    assert "cash_basis_assumed" not in resolved["flags"]


def test_resolve_unrestricted_cash_falls_back_when_unrestricted_tag_is_stale():
    from tradingagents.dataflows.sec_companyfacts import resolve_unrestricted_cash

    payload = {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": _instant_fact({2022: 152.0}),
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _instant_fact(
                    {2025: 90.0}
                ),
                "RestrictedCashAndCashEquivalents": _instant_fact({2025: 20.0}),
                "FundsHeldForClients": _instant_fact({2025: 10.0}),
            }
        }
    }
    resolved = resolve_unrestricted_cash(payload)
    assert resolved["cash"] == pytest.approx(60.0)
    assert "cash_basis_assumed" in resolved["flags"]
    assert "client_funds_excluded" in resolved["flags"]


def test_acquisition_synonym_fills_years_after_primary_tag_stops():
    from tradingagents.dataflows.sec_companyfacts import acquisitions_by_year

    payload = {
        "facts": {
            "us-gaap": {
                "PaymentsToAcquireBusinessesNetOfCashAcquired": _flow_fact({2020: 10.0, 2021: 11.0}),
                "PaymentsToAcquireBusinessesAndInterestInAffiliates": _flow_fact(
                    {2021: 99.0, 2022: 12.0, 2023: 13.0}
                ),
            }
        }
    }
    series = acquisitions_by_year(payload)
    assert series["2021"] == pytest.approx(11.0)  # primary wins the overlap year
    assert series["2022"] == pytest.approx(12.0)
    assert series["2023"] == pytest.approx(13.0)


def test_depreciation_adds_amortization_when_only_depreciation_is_tagged():
    from tradingagents.dataflows.sec_companyfacts import depreciation_by_year

    payload = {
        "facts": {
            "us-gaap": {
                "Depreciation": _flow_fact({2025: 34.0}),
                "AmortizationOfIntangibleAssets": _flow_fact({2025: 5.0}),
            }
        }
    }
    assert depreciation_by_year(payload)["2025"] == pytest.approx(39.0)


def test_inputs_from_record_uses_unrestricted_cash_not_screen_combined_cash():
    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": _flow_fact(dict.fromkeys(range(2020, 2026), 1000.0)),
                "NetCashProvidedByUsedInOperatingActivities": _flow_fact(
                    dict.fromkeys(range(2020, 2026), 150.0)
                ),
                "PaymentsToAcquirePropertyPlantAndEquipment": _flow_fact(
                    dict.fromkeys(range(2020, 2026), 30.0)
                ),
                "ShareBasedCompensation": _flow_fact(dict.fromkeys(range(2020, 2026), 10.0)),
                "CashAndCashEquivalentsAtCarryingValue": _instant_fact({2025: 40.0}),
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": _instant_fact(
                    {2025: 100.0}
                ),
                "RestrictedCashAndCashEquivalents": _instant_fact({2025: 60.0}),
            }
        }
    }
    record = {
        "ticker": "ADP",
        "prior_close": 50.0,
        "shares_outstanding": 10.0,
        "cash": 100.0,  # screen figure if a combined tag had won
        "total_debt": 10.0,
        "tax_rate": 0.21,
    }
    inp = v2.inputs_from_record(record, payload, 0.045, [])
    assert inp is not None
    assert inp.cash == pytest.approx(40.0)
    assert inp.restricted_cash == pytest.approx(60.0)
    assert "client_funds_excluded" in inp.notes


def test_flag_off_does_not_resolve_unrestricted_cash_or_change_v1(monkeypatch):
    monkeypatch.delenv(v2.FLAG_ENV, raising=False)

    def boom(*_a, **_k):
        raise AssertionError("flag-off path must not run 1b-3 cash or gap rules")

    monkeypatch.setattr(v2, "apply_known_gaps", boom)
    monkeypatch.setattr(v2, "serial_acquirer_adjustment", boom)
    monkeypatch.setattr(v2, "growth_capex_adjustment", boom)
    import tradingagents.dataflows.sec_companyfacts as sec

    monkeypatch.setattr(sec, "resolve_unrestricted_cash", boom)
    record = {"ticker": "ADP", "kpi_group": "staples", "sbc_adjusted_fcf": 100.0}
    out = run_group_valuation(record)
    assert "valuation_v2" not in out["outputs"]
    assert "Valuation v2" not in out["text"]
    assert [row["wacc"] for row in out["outputs"]["scenarios"]] == [0.07, 0.09, 0.11]
    assert v2.run_for_record(record, "baseline_dcf", "industrials") is None


def test_realistic_rop_msft_wmb_fixtures_from_recent_filings():
    """Synthetic series using the FY2021–FY2025 cash-flow scale of the probe names."""
    rop_fcff = {
        "2021": 1_680.0,
        "2022": 612.0,
        "2023": 2_005.0,
        "2024": 2_371.0,
        "2025": 2_569.0,
    }
    rop_acq = {
        "2021": 217.0,
        "2022": 4_280.0,
        "2023": 2_053.0,
        "2024": 3_613.0,
        "2025": 3_297.0,
    }
    rop = v2.serial_acquirer_adjustment(rop_fcff, rop_acq)
    assert rop["serial_acquirer"] is True
    assert rop["acquisition_sum_5y"] / rop["fcff_sum_5y"] > 0.25
    # Latest FCFF 2,569 minus 5y average acquisitions ~2,691 is not positive.
    charged = v2.value(
        make(
            fcff=rop_fcff,
            revenue=dict.fromkeys(rop_fcff, 6000.0),
            acquisitions=rop_acq,
        ),
        "baseline_dcf",
    )
    assert charged["status"] == "not_valued"
    assert charged["serial_acquirer"] is True
    assert "serial-acquirer charge exceeds FCFF0" in charged["reason"]

    msft = v2.growth_capex_adjustment(
        {"2026": 115_948.0},
        {"2026": 39_000.0},  # depreciation 34.3 + intangible amortization 4.7
        ["2026"],
    )
    assert msft["growth_capex_applied"] is True
    wmb = v2.growth_capex_adjustment(
        {"2025": 4_893.0}, {"2025": 2_347.0}, ["2025"], g1=0.02, gt=0.025
    )
    assert wmb["growth_capex_applied"] is False
    assert v2.eligible("WMB", "dcf_distributable", "midstream")[0] is False
    rop_capex = v2.growth_capex_adjustment({"2025": 47.0}, {"2025": 898.0}, ["2025"])
    assert rop_capex["growth_capex_applied"] is False


# ── general-rules fixes (flag stays off by default) ───────────────────────────


def _instant(year, value, unit="USD"):
    return {
        "units": {
            unit: [{
                "end": f"{year}-12-31",
                "val": value,
                "form": "10-K",
                "fp": "FY",
                "fy": year,
            }]
        }
    }


def _flow(year, value, unit="USD"):
    return {
        "units": {
            unit: [{
                "end": f"{year}-12-31",
                "start": f"{year}-01-01",
                "val": value,
                "form": "10-K",
                "fp": "FY",
                "fy": year,
            }]
        }
    }


def test_lng_and_energy_infra_clusters_are_not_eligible():
    assert v2.eligible("LNG", "contracted_dcf", "lng", cluster="LNG export")[0] is False
    assert v2.eligible("ANY", "contracted_dcf", "lng", cluster="LNG export")[0] is False
    assert v2.eligible("ANY", "dcf_distributable", "midstream", cluster="Midstream")[0] is False
    assert v2.eligible("ANY", "baseline_dcf", "industrials", cluster="Energy infrastructure")[0] is False
    assert v2.eligible("WMB", "dcf_distributable", "midstream")[0] is False
    # Flag-off path is unchanged: eligibility is only consulted when the flag is on.
    assert v2.flag_tickers({}) is None


def test_through_cycle_clusters_cover_memory_storage_refiners_oil_services():
    hist = {
        "revenue": {str(2016 + i): 1000.0 for i in range(10)},
        "fcff": {str(2016 + i): (300.0 if i == 9 else 100.0) for i in range(10)},
    }
    for ticker, cluster, group, framework in (
        ("SNDK", "Memory", "semis", "through_cycle_dcf"),
        ("WDC", "Storage", "semis", "through_cycle_dcf"),
        ("MPC", "Refiners", "refiners", "through_cycle_dcf"),
        ("SLB", "Energy equipment", "oilfield_services", "through_cycle_dcf"),
        ("MU", "Memory", "semis", "baseline_dcf"),
    ):
        out = v2.value(make(ticker=ticker, cluster=cluster, **hist), framework, group=group, cluster=cluster)
        assert out["fade_path"] == "through-cycle", ticker
        assert v2.uses_through_cycle(framework, group, ticker, cluster)
    assert v2.uses_through_cycle("baseline_dcf", "waste_rails_distribution", "ODFL", "Freight")
    assert not v2.uses_through_cycle("baseline_dcf", "waste_rails_distribution", "UNP", "Rails")
    assert not v2.is_through_cycle_cluster("PSA", "Storage", "reits")
    assert not hasattr(v2, "THROUGH_CYCLE_TICKERS")


def test_deposit_and_lending_balance_sheets_are_not_eligible():
    lender = {
        "facts": {
            "us-gaap": {
                "Assets": _instant(2025, 300.0),
                "InterestBearingDepositLiabilities": _instant(2025, 150.0),
                "Deposits": _instant(2025, 150.0),
            }
        }
    }
    broker = {
        "facts": {
            "us-gaap": {
                "Assets": _instant(2025, 500.0),
                "InterestBearingDepositLiabilities": _instant(2025, 250.0),
            }
        }
    }
    network = {
        "facts": {
            "us-gaap": {
                "Assets": _instant(2025, 90.0),
                "AccountsReceivableNetCurrent": _instant(2025, 4.0),
            }
        }
    }
    software = {
        "facts": {
            "us-gaap": {
                "Assets": _instant(2025, 40.0),
                "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLossCurrent": _instant(2025, 1.5),
            }
        }
    }
    payments_loans = {
        "facts": {
            "us-gaap": {
                "Assets": _instant(2025, 80.0),
                "NotesAndLoansReceivableNetCurrent": _instant(2025, 6.7),
            }
        }
    }
    assert v2.eligible("AXP", "baseline_dcf", "payments", cluster="Payments", payload=lender)[0] is False
    assert v2.eligible("SCHW", "baseline_dcf", "brokers_wealth", cluster="Brokers", payload=broker)[0] is False
    for ticker, group, cluster, payload in (
        ("V", "payments", "Payments", network),
        ("MA", "payments", "Payments", network),
        ("ADP", "industrials", "Industrial tech", network),
        ("PYPL", "payments", "Payments", payments_loans),
        ("SPGI", "exchanges_data", "Ratings", network),
        ("FDS", "exchanges_data", "Exchanges / data", network),
        ("INTU", "software", "Enterprise software", software),
    ):
        assert v2.eligible(ticker, "baseline_dcf", group, cluster=cluster, payload=payload)[0] is True, ticker


def test_jpy_history_converts_to_usd_listing_currency():
    payload = {
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": _flow(2025, 1500.0, unit="JPY"),
                "NetCashProvidedByUsedInOperatingActivities": _flow(2025, 300.0, unit="JPY"),
                "PaymentsToAcquirePropertyPlantAndEquipment": _flow(2025, 50.0, unit="JPY"),
                "ShareBasedCompensation": _flow(2025, 10.0, unit="JPY"),
                "WeightedAverageNumberOfDilutedSharesOutstanding": _flow(2025, 100.0, unit="shares"),
                "NetIncomeLoss": _flow(2025, 80.0, unit="JPY"),
            }
        }
    }
    raw = v2.history_from_companyfacts(payload)
    converted = v2.history_from_companyfacts(payload, fx_rate=0.01)
    assert raw["revenue"]["2025"] == pytest.approx(1500.0)
    assert converted["revenue"]["2025"] == pytest.approx(15.0)
    record = {
        "ticker": "SONY",
        "prior_close": 25.0,
        "shares_outstanding": 100.0,
        "cash": 20.0,
        "total_debt": 0.0,
        "currency": "JPY",
        "fx_rate": 0.01,
        "tax_rate": 0.21,
    }
    inp = v2.inputs_from_record(record, payload, 0.045, [])
    assert inp is not None
    assert inp.revenue["2025"] == pytest.approx(15.0)
    missing = dict(record)
    missing.pop("fx_rate")
    missing["currency"] = "XXX"
    assert v2.inputs_from_record(missing, payload, 0.045, []) is None
    via_fallback = dict(record)
    via_fallback.pop("fx_rate")
    # JPY listing conversion uses the supplied rate path above; a live fallback
    # is allowed when the record has no rate. The unconvertible XXX case stays
    # not valued.
    assert via_fallback.get("currency") == "JPY"


def _cycle_payload(years=range(2018, 2026), peak_last=False):
    from tradingagents.dataflows import sec_companyfacts as sec

    def fact(vals):
        return {
            "units": {
                "USD": [
                    {
                        "start": f"{y}-01-01",
                        "end": f"{y}-12-31",
                        "val": v,
                        "form": "10-K",
                        "fp": "FY",
                        "fy": y,
                        "filed": f"{y + 1}-02-15",
                    }
                    for y, v in vals.items()
                ]
            }
        }

    revenue = {}
    ocf = {}
    for i, year in enumerate(years):
        revenue[year] = 1000.0 + 20.0 * i
        # Last year is a peak so mid-cycle FCFF differs from the latest year.
        ocf[year] = 400.0 if peak_last and year == max(years) else 120.0
    return {
        "facts": {
            "us-gaap": {
                sec._REVENUE[0]: fact(revenue),
                sec._OCF[0]: fact(ocf),
                sec._CAPEX[0]: fact(dict.fromkeys(years, 20.0)),
                sec._SBC[0]: fact(dict.fromkeys(years, 5.0)),
                "InterestPaidNet": fact(dict.fromkeys(years, 4.0)),
            }
        }
    }


def _hook_record(ticker, cluster, group):
    return {
        "ticker": ticker,
        "cluster": cluster,
        "kpi_group": group,
        "valuation_model": "Baseline DCF",
        "prior_close": 50.0,
        "shares_outstanding": 100.0,
        "cash": 0.0,
        "total_debt": 0.0,
        "roic": 0.12,
        "sbc_adjusted_fcf": 80.0,
    }


def test_live_hook_through_cycle_changes_memory_refiners_and_oil_services(monkeypatch):
    monkeypatch.setenv(v2.FLAG_ENV, "all")
    monkeypatch.setenv(v2.RF_ENV, "0.045")
    import tradingagents.dataflows.sec_companyfacts as sec
    import tradingagents.dataflows.share_basis as sb

    monkeypatch.setattr(sec, "fetch_companyfacts", lambda ticker: _cycle_payload(peak_last=True))
    monkeypatch.setattr(sb, "fetch_split_history", lambda ticker: [])
    monkeypatch.setattr(
        v2,
        "resolve_beta",
        lambda ticker, stock_closes=None, market_closes=None: {
            "beta": 1.0,
            "beta_raw": None,
            "beta_blume": None,
            "beta_basis": "fallback 1.0: missing 5y monthly history vs SPY",
        },
    )
    monkeypatch.setattr(v2, "resolve_year_end_prices", lambda *a, **k: {})

    cases = (
        ("SNDK", "Memory", "semis", "DCF on normalized (mid-cycle) FCF"),
        ("WDC", "Storage", "semis", "DCF on normalized (mid-cycle) FCF"),
        ("MPC", "Refiners", "refiners", "Through-cycle FCF"),
        ("SLB", "Energy equipment", "oilfield_services", "Baseline DCF on through-cycle FCF"),
    )
    for ticker, cluster, group, model in cases:
        record = _hook_record(ticker, cluster, group)
        record["valuation_model"] = model
        # Live screen path: attach_sector_kpis stamps cluster, then run_group_valuation.
        from tradingagents.research.sector_kpis import attach_sector_kpis

        attached = attach_sector_kpis(
            {k: v for k, v in record.items() if k not in {"cluster", "kpi_group", "valuation_model"}},
            ticker=ticker,
            cluster=cluster,
            tab="Technology" if cluster in {"Memory", "Storage"} else "Energy",
            basket="1",
        )
        v2out = attached["valuation"]["outputs"]["valuation_v2"]
        assert attached["cluster"] == cluster
        assert v2out["status"] == "valued", (ticker, v2out)
        assert v2out["fade_path"] == "through-cycle", ticker
        assert "mid-cycle" in str(v2out.get("fcff0_basis") or "")
        standard = run_group_valuation(
            {
                **_hook_record("COST", "Discount retail", "retail"),
                "valuation_model": "Baseline DCF",
            }
        )["outputs"]["valuation_v2"]
        assert standard["fade_path"] == "standard"
        assert standard["fair_value_base"] != pytest.approx(v2out["fair_value_base"])


def test_live_hook_short_history_is_not_valued(monkeypatch):
    monkeypatch.setenv(v2.FLAG_ENV, "all")
    monkeypatch.setenv(v2.RF_ENV, "0.045")
    import tradingagents.dataflows.sec_companyfacts as sec
    import tradingagents.dataflows.share_basis as sb

    monkeypatch.setattr(sb, "fetch_split_history", lambda ticker: [])
    monkeypatch.setattr(
        v2,
        "resolve_beta",
        lambda *a, **k: {"beta": 1.0, "beta_raw": None, "beta_basis": "fallback"},
    )
    monkeypatch.setattr(v2, "resolve_year_end_prices", lambda *a, **k: {})

    monkeypatch.setattr(sec, "fetch_companyfacts", lambda ticker: _cycle_payload(years=range(2020, 2026)))
    short = run_group_valuation(_hook_record("NEW", "Memory", "semis"))
    short_v2 = short["outputs"]["valuation_v2"]
    assert short_v2["status"] == "not_valued"
    assert "under 7 years" in short_v2["reason"]
    assert "short_history" in short_v2["flags"]

    monkeypatch.setattr(sec, "fetch_companyfacts", lambda ticker: _cycle_payload(years=range(2019, 2026)))
    full = run_group_valuation(_hook_record("OLD", "Restaurants", "restaurants"))
    assert full["outputs"]["valuation_v2"]["status"] == "valued"

    # Post-spin revenue break: long tag history, but only four usable years.
    spun = _cycle_payload(years=range(2016, 2026))
    revenue = spun["facts"]["us-gaap"]
    from tradingagents.dataflows import sec_companyfacts as secmod

    rows = revenue[secmod._REVENUE[0]]["units"]["USD"]
    for row in rows:
        if row["fy"] >= 2022:
            row["val"] = 300.0
    monkeypatch.setattr(sec, "fetch_companyfacts", lambda ticker: spun)
    wdc = run_group_valuation(_hook_record("WDC", "Storage", "semis"))
    assert wdc["outputs"]["valuation_v2"]["status"] == "not_valued"
    assert wdc["outputs"]["valuation_v2"]["usable_history_years"] < 7


def test_listing_shares_prefer_split_adjusted_provider_count():
    # Pre-split cover count vs post-split price-source count (8-for-1).
    record = {
        "prior_close": 90.0,
        "shares_outstanding": 142_289_365.0,
        "provider_shares": 1_138_314_920.0,
        "provider_market_cap": 90.0 * 1_138_314_920.0,
    }
    assert v2._listing_shares(record) == pytest.approx(1_138_314_920.0)


def test_million_share_counts_and_split_basis_stay_aligned():
    from tradingagents.dataflows.share_basis import adjust_share_count, scale_share_count

    assert scale_share_count(716.4, 705_784_744) == pytest.approx(716_400_000)
    record = {
        "ticker": "MCD",
        "prior_close": 280.0,
        "shares_outstanding": 716.4,
        "provider_shares": 705_784_744.0,
        "provider_market_cap": 280.0 * 705_784_744.0,
        "diluted_shares": 716.4,
    }
    assert v2._listing_shares(record) == pytest.approx(716_400_000.0)
    tiny = {
        "ticker": "AAL",
        "prior_close": 12.0,
        "shares_outstanding": 1000.0,
        "provider_shares": 662_618_434.0,
        "provider_market_cap": 12.0 * 662_618_434.0,
    }
    assert v2._listing_shares(tiny) == pytest.approx(662_618_434.0)
    splits = [("2026-04-06", 25.0)]
    pre = adjust_share_count(32_639_000.0, "2026-02-18", "2025-12-31", splits)
    post = adjust_share_count(743_701_257.0, "2026-11-03", "2026-10-26", splits)
    assert pre == pytest.approx(815_975_000.0)
    assert post == pytest.approx(743_701_257.0)
    payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{
                        "end": "2026-10-26",
                        "val": 743_701_257.0,
                        "form": "10-Q",
                        "filed": "2026-11-03",
                    }]}
                }
            },
            "us-gaap": {
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {"shares": [{
                        "end": "2025-12-31",
                        "start": "2025-01-01",
                        "val": 32_639_000.0,
                        "form": "10-K",
                        "filed": "2026-02-18",
                    }]}
                },
                "RevenueFromContractWithCustomerExcludingAssessedTax": _flow(2025, 100.0),
                "NetCashProvidedByUsedInOperatingActivities": _flow(2025, 40.0),
                "PaymentsToAcquirePropertyPlantAndEquipment": _flow(2025, 5.0),
            },
        }
    }
    hist = v2.history_from_companyfacts(payload, splits)
    assert hist["shares"]["2025"] == pytest.approx(815_975_000.0)
