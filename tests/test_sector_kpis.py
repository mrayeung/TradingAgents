"""Sector KPI layer: group resolution over the real universe and EDGAR KPI math
on synthetic companyfacts documents (no network)."""

from __future__ import annotations

import collections

import pytest

from tradingagents.research.sector_kpis import compute_sector_kpis, load_spec, resolve_group
from tradingagents.research.universe import load_universe

pytestmark = pytest.mark.unit


def _flow(tag_values: dict[str, list[tuple[str, float]]]) -> dict:
    """companyfacts payload with annual 10-K flow facts (FY = calendar year)."""
    gaap = {}
    for tag, points in tag_values.items():
        rows = [
            {"start": f"{end[:4]}-01-01", "end": end, "val": val, "form": "10-K"}
            for end, val in points
        ]
        gaap[tag] = {"units": {"USD": rows}}
    return gaap


def _instant(tag_values: dict[str, list[tuple[str, float]]]) -> dict:
    gaap = {}
    for tag, points in tag_values.items():
        gaap[tag] = {
            "units": {"USD": [{"end": end, "val": val, "form": "10-K"} for end, val in points]}
        }
    return gaap


def _payload(flows: dict, instants: dict | None = None) -> dict:
    gaap = _flow(flows)
    gaap.update(_instant(instants or {}))
    # NetIncomeLoss gives _money_unit a USD vote.
    gaap.setdefault(
        "NetIncomeLoss",
        {
            "units": {
                "USD": [{"start": "2025-01-01", "end": "2025-12-31", "val": 1.0, "form": "10-K"}]
            }
        },
    )
    return {"facts": {"us-gaap": gaap}}


@pytest.fixture(scope="module")
def spec():
    return load_spec()


def test_every_universe_row_resolves_to_a_defined_group(spec):
    rows = load_universe()
    assert len(rows) == 421
    groups = collections.Counter(resolve_group(row, spec) for row in rows)
    assert set(groups) <= set(spec["groups"])
    assert groups["baseline"] == 0


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"tab": "Financials", "cluster": "Large banks", "status": "Core", "basket": "1"}, "banks"),
        (
            {
                "tab": "Technology",
                "cluster": "Semi equipment",
                "status": "Candidate",
                "basket": "1",
            },
            "semis",
        ),
        ({"tab": "Technology", "cluster": "Foundry", "status": "Basket 2", "basket": "2"}, "semis"),
        (
            {"tab": "Healthcare", "cluster": "mRNA", "status": "Basket 2", "basket": "2"},
            "biotech_basket2",
        ),
        (
            {"tab": "Catalysts", "cluster": "FDA catalyst", "status": "Watch", "basket": "2"},
            "biotech_basket2",
        ),
        (
            {"tab": "Energy", "cluster": "Midstream", "status": "Candidate", "basket": "1"},
            "midstream",
        ),
        (
            {"tab": "Discretionary", "cluster": "Housing", "status": "Watch", "basket": "1"},
            "homebuilders",
        ),
        (
            {"tab": "Healthcare", "cluster": "Distribution", "status": "Candidate", "basket": "1"},
            "drug_distributors",
        ),
        (
            {"tab": "Industrials", "cluster": "Distribution", "status": "Candidate", "basket": "1"},
            "waste_rails_distribution",
        ),
        (
            {"tab": "Staples", "cluster": "Distribution", "status": "Watch", "basket": "1"},
            "staples",
        ),
        ({"tab": "Nowhere", "cluster": "Nothing", "status": "Watch", "basket": "1"}, "baseline"),
    ],
)
def test_resolution_order(spec, row, expected):
    assert resolve_group(row, spec) == expected


def test_retail_inventory_kpis(spec):
    payload = _payload(
        {
            "Revenues": [("2024-12-31", 1000.0), ("2025-12-31", 1100.0)],
            "CostOfRevenue": [("2024-12-31", 600.0), ("2025-12-31", 680.0)],
        },
        {"InventoryNet": [("2024-12-31", 150.0), ("2025-12-31", 190.0)]},
    )
    out = compute_sector_kpis(
        "tjx", {"tab": "Discretionary", "cluster": "Off-price"}, payload, spec
    )
    k = out.kpis
    assert out.group == "retail" and out.ticker == "TJX"
    assert k["inventory_days"].value == pytest.approx(190 / 680 * 365)
    assert k["inventory_turnover"].value == pytest.approx(680 / 170)
    assert k["gmroi"].value == pytest.approx(420 / 170)
    # inventory +26.7% vs sales +10% -> positive spread (red flag direction)
    assert k["inventory_vs_sales_growth"].value == pytest.approx(40 / 150 - 0.10)
    assert k["gross_margin_change"].value == pytest.approx(420 / 1100 - 0.40)
    assert k["inventory_days"].tags == ("InventoryNet", "CostOfRevenue")
    assert k["inventory_days"].period_end == "2025-12-31"
    assert "Sales per square foot" in out.memo_required


def test_semis_margin_position_and_rpo(spec):
    years = ["2021", "2022", "2023", "2024", "2025"]
    rev = [(f"{y}-12-31", 100.0) for y in years]
    cogs = [(f"{y}-12-31", c) for y, c in zip(years, [60.0, 50.0, 55.0, 45.0, 40.0], strict=True)]
    payload = _payload(
        {"Revenues": rev, "CostOfRevenue": cogs},
        {"RevenueRemainingPerformanceObligation": [("2024-12-31", 200.0), ("2025-12-31", 150.0)]},
    )
    out = compute_sector_kpis(
        "LRCX", {"tab": "Technology", "cluster": "Semi equipment"}, payload, spec
    )
    assert out.kpis["gross_margin"].value == pytest.approx(0.60)
    assert out.kpis["gross_margin_vs_5y_range"].value == pytest.approx(
        1.0
    )  # at 5-year high: late cycle
    assert out.kpis["rpo_growth_yoy"].value == pytest.approx(-0.25)


def test_banks_skip_revenue_ratios_and_compute_balance_sheet_kpis(spec):
    payload = _payload(
        {},
        {
            "LoansAndLeasesReceivableNetReportedAmount": [("2025-12-31", 800.0)],
            "Deposits": [("2025-12-31", 1000.0)],
            "AccumulatedOtherComprehensiveIncomeLossNetOfTax": [("2025-12-31", -20.0)],
            "StockholdersEquity": [("2025-12-31", 200.0)],
        },
    )
    out = compute_sector_kpis("JPM", {"tab": "Financials", "cluster": "Large banks"}, payload, spec)
    assert "capex_to_revenue" not in out.kpis
    assert out.kpis["loan_to_deposit"].value == pytest.approx(0.8)
    assert out.kpis["aoci_to_equity"].value == pytest.approx(-0.1)
    assert out.valuation_model.startswith("Instead of DCF: justified P/TBV")


def test_newest_tag_wins_over_stale_tag(spec):
    payload = _payload(
        {
            "SalesRevenueNet": [("2014-12-31", 50.0), ("2015-12-31", 60.0)],
            "Revenues": [("2024-12-31", 100.0), ("2025-12-31", 120.0)],
        }
    )
    out = compute_sector_kpis("X", {"tab": "Industrials", "cluster": "Machinery"}, payload, spec)
    assert out.kpis["revenue_growth_yoy"].value == pytest.approx(0.20)
    assert out.kpis["revenue_growth_yoy"].tags == ("Revenues",)


def test_missing_data_is_explicit_not_estimated(spec):
    out = compute_sector_kpis(
        "CSU.TO", {"tab": "Technology", "cluster": "Vertical software"}, None, spec
    )
    assert all(kpi.value is None for kpi in out.kpis.values())
    assert all(kpi.reason == "no fundamentals source" for kpi in out.kpis.values())
    assert out.memo_required  # memo still owns the spec KPIs


def test_load_spec_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_spec(tmp_path / "nope.yaml")
