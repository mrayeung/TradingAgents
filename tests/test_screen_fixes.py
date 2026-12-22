"""Screen fixes for EBIT, retired borrowings, component debt, royalty gates, and the data-gap gate."""

import pytest

from tests.test_research_terminal import _cfg, _healthy_facts, _xbrl_series
from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.research.numeric_screen import (
    ROYALTY_MIN_ROIC,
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
    assert parsed["explicit_zero_debt"] is True
    assert row.outcome == "pass"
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
def test_royalty_gate_applies_roic_floor_skips_conversion_and_caps_leverage():
    def royalty(**extra):
        base = {
            "royalty": True,
            "revenue": 100.0,
            "sbc_adjusted_fcf": 50.0,
            "fcf_conversion": 0.20,
            "roic": 0.08,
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
                "roic": "2025-12-31",
            },
            "annual_form": "10-K",
        }
        base.update(extra)
        return base

    assert pytest.approx(0.06) == ROYALTY_MIN_ROIC

    passing = run_numeric_screen(["RGLD"], lambda ticker: royalty(), config=_cfg(), as_of="2026-12-18")
    assert passing.passed[0].outcome == "pass"
    assert passing.passed[0].roic == pytest.approx(0.08)

    at_floor = run_numeric_screen(
        ["TPL"],
        lambda ticker: royalty(roic=0.06),
        config=_cfg(),
        as_of="2026-12-18",
    )
    assert at_floor.passed[0].outcome == "pass"
    assert at_floor.passed[0].roic == pytest.approx(0.06)

    thin_roic = run_numeric_screen(
        ["RGLD"],
        lambda ticker: royalty(roic=0.059),
        config=_cfg(),
        as_of="2026-12-18",
    )
    assert thin_roic.all_rows()[0].outcome == "fail"
    assert any(reason.startswith("roic ") for reason in thin_roic.all_rows()[0].reasons)
    assert any("0.0600" in reason for reason in thin_roic.all_rows()[0].reasons)

    missing_roic = run_numeric_screen(
        ["TPL"],
        lambda ticker: royalty(roic=None),
        config=_cfg(),
        as_of="2026-12-18",
    )
    assert missing_roic.all_rows()[0].outcome == "data_gap"
    assert "missing roic" in missing_roic.all_rows()[0].reasons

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
    assert row.roic is not None and row.roic >= ROYALTY_MIN_ROIC
    assert not any(reason.startswith("roic ") for reason in row.reasons)
    assert not any("fcf_conversion" in reason for reason in row.reasons)


@pytest.mark.unit
def test_royalty_fcf_margin_is_three_year_sum_excluding_acquisition_capex():
    """Sum of royalty FCF over sum of revenue for the last three aligned years.

    2022 is outside the window. Ordinary capex stays PP&E only, so mineral
    and royalty purchases are recorded and then excluded from the FCF ratio.
    """
    facts = _healthy_facts(
        NetCashProvidedByUsedInOperatingActivities=_xbrl_series(
            [(2022, 100.0), (2023, 200.0), (2024, 300.0), (2025, 400.0)]
        ),
        PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series(
            [(2022, 10.0), (2023, 10.0), (2024, 10.0), (2025, 10.0)]
        ),
        PaymentsToAcquireMineralRights=_xbrl_series(
            [(2022, 1000.0), (2023, 20.0), (2024, 30.0), (2025, 40.0)]
        ),
        PaymentsToAcquireRoyaltyInterestsInMiningProperties=_xbrl_series(
            [(2023, 5.0), (2024, 0.0), (2025, 7.0)]
        ),
        ShareBasedCompensation=_xbrl_series([(2022, 1.0), (2023, 2.0), (2024, 3.0), (2025, 4.0)]),
        NetIncomeLoss=_xbrl_series([(2022, 50.0), (2023, 80.0), (2024, 90.0), (2025, 100.0)]),
        RevenueFromContractWithCustomerExcludingAssessedTax=_xbrl_series(
            [(2022, 500.0), (2023, 600.0), (2024, 700.0), (2025, 800.0)]
        ),
        OperatingIncomeLoss=_xbrl_series([(2025, 80.0)]),
        LongTermDebtNoncurrent=_xbrl_series([(2025, 20.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 1.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    # Standard capex is still the FY2025 PP&E line. Conversion uses that capex:
    # FCF 188+287+386 = 861, net income 80+90+100 = 270.
    assert parsed["capex"] == pytest.approx(10.0)
    assert parsed["fcf_conversion"] == pytest.approx(861.0 / 270.0)
    # Royalty window is 2023-2025. Capex is PP&E only: 10, 10, 10.
    # Acquisitions 25, 30, 47 stay on the schedule and do not reduce FCF.
    assert parsed["royalty_fcf_margin_years"] == 3
    assert [row["year"] for row in parsed["royalty_capex_schedule"]] == ["2023", "2024", "2025"]
    assert [row["standard_capex"] for row in parsed["royalty_capex_schedule"]] == pytest.approx(
        [10.0, 10.0, 10.0]
    )
    assert [row["added_acquisition_capex"] for row in parsed["royalty_capex_schedule"]] == pytest.approx(
        [25.0, 30.0, 47.0]
    )
    assert [row["capex"] for row in parsed["royalty_capex_schedule"]] == pytest.approx([10.0, 10.0, 10.0])
    assert parsed["royalty_capex_3y_avg"] == pytest.approx(10.0)
    assert parsed["royalty_fcf_sum_3y"] == pytest.approx(188.0 + 287.0 + 386.0)
    assert parsed["royalty_revenue_sum_3y"] == pytest.approx(600.0 + 700.0 + 800.0)
    assert parsed["royalty_fcf_margin_3y"] == pytest.approx((188.0 + 287.0 + 386.0) / 2100.0)
    assert parsed["period_ends"]["royalty_fcf_margin_3y"] == "2025-12-31"
    assert parsed["roic"] is not None and parsed["roic"] >= ROYALTY_MIN_ROIC

    royalty = run_numeric_screen(["RGLD"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = royalty.all_rows()[0]
    assert row.outcome == "pass"
    assert row.extra["sbc_adjusted_fcf_margin"] == pytest.approx(parsed["royalty_fcf_margin_3y"])
    assert not any("0.4000" in reason for reason in row.reasons)
    assert not any(reason.startswith("roic ") for reason in row.reasons)
    assert not any("fcf_conversion" in reason for reason in row.reasons)

    industrial = run_numeric_screen(["EMR"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    industrial_row = industrial.all_rows()[0]
    assert "royalty_fcf_margin_3y" not in industrial_row.extra
    assert "royalty_capex_schedule" not in industrial_row.extra
    assert not any("sbc_adjusted_fcf_margin" in reason for reason in industrial_row.reasons)


@pytest.mark.unit
def test_royalty_real_estate_successor_is_not_double_counted():
    facts = _healthy_facts(
        NetCashProvidedByUsedInOperatingActivities=_xbrl_series(
            [(2023, 100.0), (2024, 110.0), (2025, 120.0)]
        ),
        PaymentsToAcquirePropertyPlantAndEquipment=_xbrl_series([(2022, 19.0)]),
        PaymentsToAcquireRealEstate=_xbrl_series([(2023, 20.0), (2024, 2.0), (2025, 36.0)]),
        PaymentsToAcquireRoyaltyInterestsInMiningProperties=_xbrl_series(
            [(2023, 4.0), (2024, 5.0), (2025, 6.0)]
        ),
        PaymentsToAcquireIntangibleAssets=_xbrl_series([(2023, 1.0), (2024, 0.0), (2025, 0.0)]),
        ShareBasedCompensation=_xbrl_series([(2023, 1.0), (2024, 1.0), (2025, 1.0)]),
        RevenueFromContractWithCustomerExcludingAssessedTax=_xbrl_series(
            [(2023, 100.0), (2024, 100.0), (2025, 100.0)]
        ),
        NetIncomeLoss=_xbrl_series([(2023, 50.0), (2024, 50.0), (2025, 50.0)]),
        OperatingIncomeLoss=_xbrl_series([(2025, 80.0)]),
        LongTermDebtNoncurrent=_xbrl_series([(2025, 20.0)], instant=True),
        InterestExpense=_xbrl_series([(2025, 1.0)]),
    )
    parsed = parse_companyfacts(facts, as_of="2026-12-18")
    assert parsed["capex"] == pytest.approx(36.0)
    # 2025 ordinary capex is successor real estate. Royalty interests are
    # recorded and excluded, so capex stays 36 rather than 42.
    latest = parsed["royalty_capex_schedule"][-1]
    assert latest["year"] == "2025"
    assert latest["standard_capex"] == pytest.approx(36.0)
    assert latest["added_acquisition_capex"] == pytest.approx(6.0)
    assert latest["capex"] == pytest.approx(36.0)
    assert latest["lines"]["PaymentsToAcquireRealEstate"] == pytest.approx(36.0)
    assert latest["lines"]["PaymentsToAcquireRoyaltyInterestsInMiningProperties"] == pytest.approx(6.0)
    # 2023 ordinary capex is successor real estate. Royalty interests and
    # intangibles are excluded from the capex total.
    first = parsed["royalty_capex_schedule"][0]
    assert first["standard_capex"] == pytest.approx(20.0)
    assert first["added_acquisition_capex"] == pytest.approx(5.0)
    assert first["capex"] == pytest.approx(20.0)
    fcf_sum = sum(item["sbc_adjusted_fcf"] for item in parsed["royalty_capex_schedule"])
    assert parsed["royalty_fcf_margin_3y"] == pytest.approx(fcf_sum / 300.0)
    screened = run_numeric_screen(["TPL"], lambda ticker: parsed, config=_cfg(), as_of="2026-12-18")
    row = screened.all_rows()[0]
    assert row.extra["sbc_adjusted_fcf_margin"] == pytest.approx(fcf_sum / 300.0)
    assert row.roic is not None and row.roic >= ROYALTY_MIN_ROIC
    assert not any(reason.startswith("roic ") for reason in row.reasons)


@pytest.mark.unit
def test_captive_finance_partial_debt_tag_is_not_a_data_gap():
    """PCAR matches CAT: an unseparated captive book is not debt_tag_partial data gap.

    ETN is an industrial that is not on the captive list, so the same partial
    tag stays a data gap. DE is captive and also manual coverage.
    """
    rules = load_sector_debt_rules()
    assert "PCAR" in rules["industrials"]["captive_finance_tickers"]
    assert "CAT" in rules["industrials"]["captive_finance_tickers"]
    payload = {
        "fcf_yield": 0.08,
        "roic": 0.22,
        "net_debt_to_ebitda": -1.53,
        "sbc_adjusted_fcf": 50.0,
        "fcf_conversion": 0.98,
        "debt_tag_partial": True,
        "total_debt": 0.9,
        "financial_debt": 0.9,
        "cash": 6307.0,
        "net_debt": -6306.1,
        "interest_expense": 692.8,
        "ebitda": 4114.0,
        "operating_income": 4000.0,
        "annual_form": "10-K",
    }
    screened = run_numeric_screen(
        ["PCAR", "CAT", "ETN", "DE"],
        lambda ticker: dict(payload),
        config=_cfg(),
        as_of="2026-12-18",
    )
    by_ticker = {row.ticker: row for row in screened.all_rows()}
    assert by_ticker["PCAR"].outcome == "pass"
    assert by_ticker["PCAR"].extra["captive_finance"] is True
    assert by_ticker["PCAR"].extra["captive_finance_debt_unseparated"] is True
    assert "debt_tag_partial" not in by_ticker["PCAR"].reasons
    assert by_ticker["CAT"].outcome == "pass"
    assert "debt_tag_partial" not in by_ticker["CAT"].reasons
    assert by_ticker["ETN"].outcome == "data_gap"
    assert by_ticker["ETN"].reasons == ["debt_tag_partial"]
    assert by_ticker["DE"].outcome == "manual_coverage"
    assert "debt_tag_partial" not in by_ticker["DE"].reasons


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
