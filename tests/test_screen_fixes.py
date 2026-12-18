"""Screen fixes for EBIT, retired borrowings, component debt, royalty gates, and the data-gap gate."""

import pytest

from tests.test_research_terminal import _cfg, _healthy_facts, _xbrl_series
from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.research.numeric_screen import (
    ScreenRow,
    run_numeric_screen,
    screen_eligible_for_data_gap_gate,
    ten_k_data_gap_rate,
)
from tradingagents.research.sector_debt import (
    classify_debt_policy,
    debt_free_entry,
    load_sector_debt_rules,
)


def _gaap(facts):
    return facts["facts"]["us-gaap"]


@pytest.mark.unit
def test_nvr_domestic_pretax_plus_interest_paid_is_ebit():
    facts = _healthy_facts()
    gaap = _gaap(facts)
    del gaap["OperatingIncomeLoss"]
    del gaap["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"]
    gaap["IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic"] = _xbrl_series([(2025, 80.0)])
    gaap["InterestPaidNet"] = _xbrl_series([(2025, 20.0)])
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["ebit_fallback"] is True
    assert parsed["ebit_fallback_method"] == "pretax_plus_interest"
    assert parsed["operating_income"] == pytest.approx(100.0)
    assert parsed["period_ends"]["operating_income"] == "2025-12-31"
    assert parsed["period_ends"]["ebitda"] == "2025-12-31"

    screened = run_numeric_screen(["NVR"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.extra["manual_debt_override"] is True
    assert row.extra["total_debt"] == pytest.approx(910_000_000)
    assert row.roic is not None
    assert "missing roic" not in row.reasons


@pytest.mark.unit
def test_pcar_is_not_allowlisted_and_stale_interest_does_not_set_ebit():
    rules = load_sector_debt_rules()
    assert debt_free_entry("PCAR", rules) is None
    policy = classify_debt_policy("PCAR", "Industrials", "Trucks", "1", rules)
    assert policy["captive_finance"] is True
    assert "PCAR" not in (rules.get("debt_free_allowlist") or {})

    facts = _healthy_facts()
    gaap = _gaap(facts)
    del gaap["OperatingIncomeLoss"]
    gaap["InterestExpenseDebt"] = _xbrl_series([(2011, 192.0)])
    gaap["InterestPaid"] = _xbrl_series([(2025, 30.0)])
    gaap["FinanceLeaseLiability"] = _xbrl_series([(2025, 0.9)], instant=True)
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["ebit_fallback"] is True
    assert parsed["period_ends"]["operating_income"] == "2025-12-31"
    assert parsed["operating_income"] == pytest.approx(80.0)
    assert parsed["interest_expense"] == pytest.approx(30.0)
    assert parsed["debt_tag_partial"] is True
    assert parsed["total_debt"] == pytest.approx(0.9)

    del gaap["InterestPaid"]
    stale = parse_companyfacts(facts, as_of="2026-12-18")
    assert stale.get("period_ends", {}).get("operating_income") != "2011-12-31"
    assert stale["ebit_fallback"] is False


@pytest.mark.unit
def test_retired_borrowings_zero_tech_and_hold_non_tech_for_review():
    def facts(interest, revenue):
        return _healthy_facts(
            NotesPayable=_xbrl_series([(2021, 0.0)], instant=True),
            LongTermDebtNoncurrent=_xbrl_series([(2019, 40.0)], instant=True),
            FinanceLeaseLiability=_xbrl_series([(2025, 2.0)], instant=True),
            InterestExpenseNonoperating=_xbrl_series([(2025, interest)]),
            RevenueFromContractWithCustomerExcludingAssessedTax=_xbrl_series([(2025, revenue)]),
            OperatingLeaseLiability=_xbrl_series([(2025, 30.0)], instant=True),
        )

    tech = parse_companyfacts(facts(1.0, 1000.0), as_of="2026-12-18")
    assert tech["retired_borrowings_zeroed"] is True
    assert tech["total_debt"] == pytest.approx(0.0)
    assert tech["debt_line_discontinued"] is True
    assert tech["debt_unresolved"] is False
    screened = run_numeric_screen(["P"], lambda ticker: tech, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.outcome == "pass"
    assert "review debt_line_discontinued" not in row.reasons
    assert row.extra.get("debt_free_allowlisted") is not True

    non_tech = parse_companyfacts(facts(1.0, 1000.0), as_of="2026-12-18")
    screened = run_numeric_screen(["DECK"], lambda ticker: non_tech, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.outcome == "review"
    assert "review debt_line_discontinued" in row.reasons
    assert row.extra["total_debt"] == pytest.approx(0.0)
    assert row.roic is not None
    assert row not in screened.data_gap
    assert debt_free_entry("DECK", load_sector_debt_rules()) is None

    material = parse_companyfacts(facts(20.0, 1000.0), as_of="2026-12-18")
    assert material["retired_borrowings_zeroed"] is not True
    assert material["total_debt"] != 0
    screened = run_numeric_screen(["UTHR"], lambda ticker: material, config=_cfg(), as_of="2026-12-18")
    assert screened.all_rows()[0].outcome == "review"


@pytest.mark.unit
def test_deck_operating_lease_is_not_unresolved_debt():
    facts = _healthy_facts(
        NotesPayable=_xbrl_series([(2021, 0.0)], instant=True),
        OperatingLeaseLiability=_xbrl_series([(2025, 375.0)], instant=True),
        InterestExpenseNonoperating=_xbrl_series([(2025, 2.5)]),
        RevenueFromContractWithCustomerExcludingAssessedTax=_xbrl_series([(2025, 2000.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["debt_unresolved"] is False
    assert parsed["total_debt"] == pytest.approx(0.0)
    assert parsed["roic"] is not None
    screened = run_numeric_screen(["DECK"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.outcome == "review"
    assert row.outcome != "data_gap"
    assert "missing roic" not in row.reasons
    assert "missing total_debt" not in row.reasons


@pytest.mark.unit
def test_bank_notes_are_added_to_the_long_term_split():
    parsed = parse_companyfacts(
        _healthy_facts(
            LongTermDebtNoncurrent=_xbrl_series([(2023, 0.0)], instant=True),
            LongTermDebtCurrent=_xbrl_series([(2025, 1.6)], instant=True),
            ShortTermBankLoansAndNotesPayable=_xbrl_series([(2025, 23.0)], instant=True),
            InterestExpenseNonoperating=_xbrl_series([(2025, 2.8)]),
        ),
        as_of="2026-12-18",
    )
    assert parsed["total_debt"] == pytest.approx(24.6)
    assert parsed["debt_tag_partial"] is False
    assert parsed["implied_interest_rate"] == pytest.approx(2.8 / 24.6)
    screened = run_numeric_screen(["GGG"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    assert "debt_tag_partial" not in screened.all_rows()[0].reasons


@pytest.mark.unit
def test_capex_uses_a_later_real_estate_tag_after_ppe_stops():
    facts = _healthy_facts()
    gaap = _gaap(facts)
    gaap["PaymentsToAcquirePropertyPlantAndEquipment"] = _xbrl_series([(2022, 19.0)])
    gaap["PaymentsToAcquireRealEstate"] = _xbrl_series([(2023, 20.0), (2024, 2.0), (2025, 36.0)])
    gaap["NetCashProvidedByUsedInOperatingActivities"] = _xbrl_series(
        [(2022, 400.0), (2023, 420.0), (2024, 480.0), (2025, 546.0)]
    )
    gaap["ShareBasedCompensation"] = _xbrl_series(
        [(2022, 8.0), (2023, 10.0), (2024, 12.0), (2025, 15.0)]
    )
    gaap["NetIncomeLoss"] = _xbrl_series(
        [(2022, 400.0), (2023, 410.0), (2024, 450.0), (2025, 480.0)]
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["period_ends"]["sbc_adjusted_fcf"] == "2025-12-31"
    assert parsed["period_ends"]["fcf_conversion"] == "2025-12-31"
    assert parsed["capex"] == pytest.approx(36.0)
    assert parsed["sbc_adjusted_fcf"] == pytest.approx(546.0 - 36.0 - 15.0)


@pytest.mark.unit
def test_royalty_gate_skips_roic_and_conversion_and_caps_leverage():
    def royalty(**extra):
        base = {
            "royalty": True,
            "revenue": 100.0,
            "sbc_adjusted_fcf": 50.0,
            "fcf_conversion": 0.20,
            "roic": 0.04,
            "net_debt_to_ebitda": 1.5,
            "ebitda": 40.0,
            "total_debt": 80.0,
            "financial_debt": 80.0,
            "cash": 20.0,
            "net_debt": 60.0,
            "operating_income": 10.0,
            "period_ends": {
                "sbc_adjusted_fcf": "2025-12-31",
                "revenue": "2025-12-31",
                "ebitda": "2025-12-31",
                "net_debt_to_ebitda": "2025-12-31",
            },
            "annual_form": "10-K",
        }
        base.update(extra)
        return base

    passing = run_numeric_screen(["RGLD"], lambda ticker: royalty(), config=_cfg(), as_of="2026-12-18")
    assert passing.passed[0].outcome == "pass"
    assert passing.passed[0].roic == pytest.approx(0.04)

    thin = run_numeric_screen(
        ["TPL"],
        lambda ticker: royalty(sbc_adjusted_fcf=30.0),
        config=_cfg(),
        as_of="2026-12-18",
    )
    assert thin.all_rows()[0].outcome == "fail"
    assert any("0.4000" in reason for reason in thin.all_rows()[0].reasons)

    levered = run_numeric_screen(
        ["RGLD"],
        lambda ticker: royalty(net_debt_to_ebitda=2.5),
        config=_cfg(),
        as_of="2026-12-18",
    )
    assert levered.all_rows()[0].outcome == "fail"
    assert any("2.0000" in reason for reason in levered.all_rows()[0].reasons)

    no_capex = _healthy_facts(
        RevenueFromContractWithCustomerExcludingAssessedTax=_xbrl_series([(2025, 100.0)]),
        LongTermDebtNoncurrent=_xbrl_series([(2025, 20.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 1.0)]),
    )
    del _gaap(no_capex)["PaymentsToAcquirePropertyPlantAndEquipment"]
    parsed = parse_companyfacts(no_capex, as_of="2026-12-18")
    assert parsed["sbc_adjusted_fcf"] is None
    screened = run_numeric_screen(["RGLD"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.extra["royalty_capex_not_reported"] is True
    assert row.extra["capex"] == pytest.approx(0.0)
    assert row.extra["sbc_adjusted_fcf"] == pytest.approx(90.0)
    assert "missing sbc_adjusted_fcf" not in row.reasons
    assert not any(reason.startswith("roic ") for reason in row.reasons)
    assert not any("fcf_conversion" in reason for reason in row.reasons)


@pytest.mark.unit
def test_catalysts_basket_2_are_outside_the_data_gap_gate():
    def row(ticker, outcome, **extra):
        payload = {"annual_form": "10-K", "universe_tab": "Healthcare"}
        payload.update(extra)
        return ScreenRow(
            ticker=ticker,
            passed=outcome == "pass",
            reasons=["missing roic"] if outcome == "data_gap" else [],
            revisit_date=None,
            fcf_yield=None,
            roic=None,
            net_debt_to_ebitda=None,
            catalyst=bool(payload.get("catalyst")),
            basket=payload.get("basket"),
            sector=None,
            extra=payload,
            outcome=outcome,
        )

    industrial = row("AAA", "data_gap")
    price_only = row("BBB", "data_gap", price_only_data_gap=True)
    catalyst = row("PVLA", "data_gap", universe_tab="Catalysts", basket="basket_2", catalyst=True)
    basket = row("HIMS", "data_gap", basket="2", catalyst=True)
    foreign = row("FNV", "manual_coverage", annual_form="40-F")
    passer = row("CCC", "pass")
    assert screen_eligible_for_data_gap_gate(industrial) is True
    assert screen_eligible_for_data_gap_gate(price_only) is True
    assert screen_eligible_for_data_gap_gate(catalyst) is False
    assert screen_eligible_for_data_gap_gate(basket) is False
    assert screen_eligible_for_data_gap_gate(foreign) is False
    rate = ten_k_data_gap_rate([industrial, price_only, catalyst, basket, foreign, passer])
    assert rate["eligible"] == 3
    assert rate["data_gap"] == 1
    assert rate["rate"] == pytest.approx(1 / 3)
