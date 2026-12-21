"""Tier 0 / SEC general rules: fresh synonym tags and biotech cash runway."""

from __future__ import annotations

import pytest

from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.research.numeric_screen import run_numeric_screen
from tradingagents.research.sector_debt import classify_debt_policy


def _xbrl_series(points, *, unit="USD", instant=False, form="10-K"):
    rows = []
    for year, value in points:
        item = {
            "end": f"{year}-12-31" if isinstance(year, int) else str(year),
            "val": value,
            "form": form,
            "fp": "FY",
            "fy": year if isinstance(year, int) else 2025,
        }
        if not instant:
            end = item["end"]
            item["start"] = f"{int(end[:4]) - 1}-01-01" if end[5:] == "03-31" else f"{end[:4]}-01-01"
        rows.append(item)
    return {"units": {unit: rows}}


def _healthy_facts(year=2025, **tags):
    gaap = {
        "NetCashProvidedByUsedInOperatingActivities": _xbrl_series([(year, 100.0)]),
        "PaymentsToAcquirePropertyPlantAndEquipment": _xbrl_series([(year, 20.0)]),
        "ShareBasedCompensation": _xbrl_series([(year, 10.0)]),
        "NetIncomeLoss": _xbrl_series([(year, 50.0)]),
        "OperatingIncomeLoss": _xbrl_series([(year, 80.0)]),
        "DepreciationDepletionAndAmortization": _xbrl_series([(year, 20.0)]),
        "IncomeTaxExpenseBenefit": _xbrl_series([(year, 10.0)]),
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": _xbrl_series(
            [(year, 50.0)]
        ),
        "StockholdersEquity": _xbrl_series([(year, 200.0)], instant=True),
        "CashAndCashEquivalentsAtCarryingValue": _xbrl_series([(year, 20.0)], instant=True),
        "Assets": _xbrl_series([(year, 400.0)], instant=True),
        "LongTermDebtNoncurrent": _xbrl_series([(year, 20.0)], instant=True),
        "InterestExpense": _xbrl_series([(year, 1.0)]),
        "RevenueFromContractWithCustomerExcludingAssessedTax": _xbrl_series([(year, 200.0)]),
    }
    gaap.update(tags)
    return {"facts": {"us-gaap": gaap}}


def _gaap(facts):
    return facts["facts"]["us-gaap"]


@pytest.mark.unit
def test_newer_synonym_tag_beats_stale_higher_priority_tag():
    facts = _healthy_facts()
    gaap = _gaap(facts)
    gaap["Revenues"] = _xbrl_series([(2018, 10.0)])
    gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = _xbrl_series([(2025, 250.0)])
    gaap["PaymentsToAcquireProductiveAssets"] = _xbrl_series([(2021, 9.0)])
    gaap["PaymentsToAcquirePropertyPlantAndEquipment"] = _xbrl_series([(2025, 20.0)])
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["period_ends"]["revenue"] == "2025-12-31"
    assert parsed["revenue"] == pytest.approx(250.0)
    assert parsed["period_ends"]["latest_capex"] == "2025-12-31"
    assert parsed["latest_capex"] == pytest.approx(20.0)
    assert parsed["period_ends"]["sbc_adjusted_fcf"] == "2025-12-31"


@pytest.mark.unit
def test_ifrs_capex_purchase_replaces_stale_us_gaap_productive_assets():
    facts = _healthy_facts()
    gaap = _gaap(facts)
    del gaap["PaymentsToAcquirePropertyPlantAndEquipment"]
    gaap["PaymentsToAcquireProductiveAssets"] = _xbrl_series([(2021, 9.0)])
    facts["facts"]["ifrs-full"] = {
        "PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets": {
            "units": {
                "JPY": [{
                    "end": "2025-03-31",
                    "start": "2024-04-01",
                    "val": 50.0,
                    "form": "20-F",
                    "fp": "FY",
                    "fy": 2025,
                }]
            }
        }
    }
    for node in gaap.values():
        units = node.get("units") or {}
        if "USD" in units:
            units["JPY"] = units.pop("USD")
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["currency"] == "JPY"
    assert parsed["period_ends"]["latest_capex"] == "2025-03-31"
    assert parsed["latest_capex"] == pytest.approx(50.0)


@pytest.mark.unit
def test_biotech_cash_runway_uses_cash_and_marketable_securities():
    facts = _healthy_facts()
    gaap = _gaap(facts)
    gaap["CashAndCashEquivalentsAtCarryingValue"] = _xbrl_series([(2025, 40.0)], instant=True)
    gaap["AvailableForSaleSecuritiesDebtSecuritiesCurrent"] = _xbrl_series([(2025, 60.0)], instant=True)
    gaap["NetCashProvidedByUsedInOperatingActivities"] = _xbrl_series([(2025, -30.0)])
    gaap["PaymentsToAcquirePropertyPlantAndEquipment"] = _xbrl_series([(2025, 10.0)])
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    # cash 40 + current marketable securities 60; burn = -(-30 - 10) = 40.
    assert parsed["cash_and_marketable_securities"] == pytest.approx(100.0)
    assert parsed["cash_runway"] == pytest.approx(10.0)

    profitable = parse_companyfacts(_healthy_facts(), as_of="2026-12-18")
    assert profitable["cash_runway"] == pytest.approx(999.0)

    policy = classify_debt_policy("MRNA", "Healthcare", "mRNA", "2")
    assert policy["kind"] == "basket2_biotech"
    screened = run_numeric_screen(
        ["MRNA"],
        lambda ticker: {
            **parsed,
            "period_ends": {**(parsed.get("period_ends") or {}), "revenue": "2025-12-31"},
        },
        baskets={"MRNA": "2"},
        as_of="2026-12-18",
    )
    row = screened.all_rows()[0]
    assert "missing cash_runway" not in row.reasons


def _facts_with_years(years, *, tag_pad=0):
    def series(value):
        return {
            "units": {
                "USD": [
                    {
                        "end": f"{year}-12-31",
                        "start": f"{year}-01-01",
                        "val": value,
                        "form": "10-K",
                        "fp": "FY",
                        "fy": year,
                        "filed": f"{year + 1}-02-15",
                    }
                    for year in years
                ]
            }
        }

    gaap = {
        "Revenues": series(1000.0),
        "NetCashProvidedByUsedInOperatingActivities": series(100.0),
        "PaymentsToAcquirePropertyPlantAndEquipment": series(20.0),
        "Assets": {
            "units": {
                "USD": [
                    {
                        "end": f"{year}-12-31",
                        "val": 500.0,
                        "form": "10-K",
                        "fp": "FY",
                        "fy": year,
                    }
                    for year in years
                ]
            }
        },
    }
    for i in range(tag_pad):
        gaap[f"PadTag{i}"] = series(1.0)
    return {"cik": "1", "entityName": "Successor", "facts": {"us-gaap": gaap}}


@pytest.mark.unit
def test_sparse_successor_cik_merges_predecessor_history(monkeypatch):
    from tradingagents.dataflows import sec_companyfacts as sec

    successor = _facts_with_years([2026], tag_pad=5)
    successor["cik"] = "2115436"
    predecessor = _facts_with_years(list(range(2016, 2026)), tag_pad=160)
    predecessor["cik"] = "34088"
    predecessor["entityName"] = "Predecessor Operating Corp"

    monkeypatch.setattr(sec, "_resolve_cik", lambda ticker: "0002115436")
    monkeypatch.setattr(
        sec,
        "_fetch_companyfacts_cik",
        lambda cik: successor if str(cik).zfill(10) == "0002115436" else predecessor,
    )
    monkeypatch.setattr(
        sec,
        "find_predecessor_cik",
        lambda cik, name, search_hits=None: "0000034088",
    )
    monkeypatch.setattr(
        "tradingagents.dataflows.sec_edgar._get_submissions",
        lambda cik: {"name": "Example Holdings Corp"},
    )
    merged = sec.fetch_companyfacts("SUCC")
    years = sec.annual_history_years(merged)
    assert "2016" in years and "2025" in years and "2026" in years
    assert merged["predecessor_cik"] in {"34088", "0000034088"}
    parsed = parse_companyfacts(merged, as_of="2026-12-21")
    assert parsed["revenue"] == pytest.approx(1000.0)
    assert parsed["period_ends"]["revenue"] >= "2025-12-31"


@pytest.mark.unit
def test_predecessor_name_match_drops_holdings_and_splits_camel_case():
    from tradingagents.dataflows.sec_companyfacts import find_predecessor_cik

    found = find_predecessor_cik(
        "0002115436",
        "ExampleMobil Holdings Corp",
        search_hits=[
            ("0002115436", "ExampleMobil Holdings Corp"),
            ("0000034088", "EXAMPLE MOBIL CORP"),
        ],
    )
    assert found == "0000034088"
