"""SEC EDGAR XBRL companyfacts for the research screen.

US filers are read from ``data.sec.gov`` companyfacts. The screen computes
SBC-adjusted free cash flow as operating cash flow minus capex minus stock-based
compensation. There is no EODHD fundamentals call and no yfinance fallback.
A ticker with no companyfacts (non-US listing or a symbol the SEC map does
not know) is reported as ``no fundamentals source``.
"""

from __future__ import annotations

import calendar
import re
from collections import Counter
from datetime import date
from typing import Any

from tradingagents.dataflows.eodhd import is_foreign_listing
from tradingagents.dataflows.sec_edgar import SECEdgarUnavailableError, _get, _resolve_cik

NO_FUNDAMENTALS_REASON = "no fundamentals source"

_ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}
_QUARTER_FORMS = {"10-Q", "10-Q/A", "10-K", "10-K/A"}

_OCF = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
_CAPEX = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
    "PaymentsForCapitalImprovements",
    "PaymentsToAcquireProductiveAssets",
    # Successor used after filers stop reporting PaymentsToAcquireProductiveAssets
    # (VZ: the productive-assets tag ends in 2018; this one is current).
    "PaymentsToAcquireOtherProductiveAssets",
    # Rental fleets and equipment lessors. URI reports fleet purchases here
    # after PaymentsToAcquireProductiveAssets stopped.
    "PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease",
    "PaymentsToAcquirePropertyAndEquipment",
)
# Used only after every cash PP&E tag above has stopped. Software and
# intangible purchases are the remaining investing capex line (VEEV, APP).
_CAPEX_SOFTWARE = (
    "PaymentsForSoftware",
    "PaymentsToDevelopSoftware",
    "PaymentsToAcquireIntangibleAssets",
)
# Used only for fiscal years after every tag above has stopped. Texas Pacific
# Land's PP&E capex tag ends in FY2022; land purchases continue.
_CAPEX_LATER = ("PaymentsToAcquireRealEstate",)
# Royalty and streaming clusters record these cash outflows on the capex
# schedule for audit, but they are acquisitions, not sustaining capex, so
# they are excluded from the 3-year royalty FCF margin.
# Real estate stays in ordinary capex only in a year where it already
# replaced PP&E. Royal Gold files stream and royalty purchases as
# PaymentsToAcquireMineralRights. Texas Pacific Land files
# PaymentsToAcquireRoyaltyInterestsInMiningProperties,
# PaymentsToAcquireRealEstate, and PaymentsToAcquireIntangibleAssets.
# Business combinations and equity-method investments are not this capex.
_ROYALTY_ACQUISITION_CAPEX = (
    "PaymentsToAcquireMineralRights",
    "PaymentsToAcquireRoyaltyInterestsInMiningProperties",
    "PaymentsToAcquireIntangibleAssets",
    "PaymentsToAcquireRealEstate",
)
_SBC = (
    "ShareBasedCompensation",
    "AllocatedShareBasedCompensationExpense",
    "AdjustmentsForSharebasedPayments",
)
# EmployeeStockOwnershipPlanESOPCompensationExpense is an ESOP line, not
# aggregate ASC 718 SBC. Verizon's companyfacts still report it ($666m in
# FY2025) after ShareBasedCompensation stopped in FY2016 ($400m). The only
# other current line, EmployeeBenefitsAndShareBasedCompensationNoncash
# ($1.025b in FY2025), mixes benefits with share-based pay. Neither tag is
# used as generic SBC.
_OP_INCOME = ("OperatingIncomeLoss",)
_GROSS_PROFIT = ("GrossProfit",)
_OPERATING_EXPENSES = ("OperatingExpenses",)
_COSTS_AND_EXPENSES = ("CostsAndExpenses", "OperatingCostsAndExpenses")
_COST_OF_REVENUE = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold")
_DA = (
    "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortization",
    # Post-ASC 842 successor. WMT's older D&A tags stop in FY2019.
    "DepreciationAmortizationAndAccretionNet",
    "DepreciationAmortizationDecommissioningIncomeStatement",
    "DepreciationAmortizationDecommissioning",
    "OtherDepreciationAndAmortization",
    "Depreciation",
)
_TAX = ("IncomeTaxExpenseBenefit",)
_PRETAX = (
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
)
# Domestic-only filers (NVR) never publish the combined pretax total. Use
# domestic + foreign when that pair is newer than the combined tags.
_PRETAX_DOMESTIC = ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",)
_PRETAX_FOREIGN = ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesForeign",)
_NET_INCOME = (
    "NetIncomeLoss",
    "ProfitLoss",
    # Booking's ProfitLoss stops in FY2015. Net income available to common
    # continues, and it is the figure the latest common FCF years use.
    "NetIncomeLossAvailableToCommonStockholdersBasic",
)
_EQUITY = (
    "StockholdersEquity",
    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
)
_GOODWILL = ("Goodwill",)
_INTANGIBLES = (
    "IntangibleAssetsNetExcludingGoodwill",
    "FiniteLivedIntangibleAssetsNet",
)
_CASH = (
    "CashAndCashEquivalentsAtCarryingValue",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    # PACCAR stopped tagging the two tags above. This one is current.
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
)
# Valuation v2 bridge cash. The screen still uses ``_CASH`` (newest tag wins).
# Unrestricted corporate cash is preferred even when a combined tag is newer.
_CASH_UNRESTRICTED = (
    "CashAndCashEquivalentsAtCarryingValue",
    "Cash",
    "CashAndCashEquivalents",
    # CPRT stopped tagging carrying-value cash in FY2019. The fair-value
    # disclosure is the current unrestricted cash line.
    "CashAndCashEquivalentsFairValueDisclosure",
)
_CASH_RESTRICTED_INCLUSIVE = (
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
)
_RESTRICTED_CASH = (
    "RestrictedCashAndCashEquivalents",
    "RestrictedCashAndCashEquivalentsAtCarryingValue",
    "RestrictedCash",
)
_RESTRICTED_CASH_CURRENT = (
    "RestrictedCashCurrent",
    "RestrictedCashAndCashEquivalentsCurrent",
)
_RESTRICTED_CASH_NONCURRENT = (
    "RestrictedCashNoncurrent",
    "RestrictedCashAndCashEquivalentsNoncurrent",
)
# Client, clearing, settlement and broker cash. Never added to the v2 bridge.
_CLIENT_FUNDS_CASH = (
    "FundsHeldForClients",
    "CashAndSecuritiesSegregatedUnderFederalAndOtherRegulations",
    "CashSegregatedUnderFederalAndOtherRegulations",
    "CashSegregatedUnderOtherRegulations",
    "CashAndCashEquivalentsSegregatedUnderFederalAndOtherRegulations",
    "GoodFaithAndMarginDepositsWithBrokerDealers",
    "DepositsWithClearingOrganizationsAndOthers",
)
# Cash paid for businesses. First tag that reports a fiscal year wins that year.
_ACQUISITIONS = (
    "PaymentsToAcquireBusinessesNetOfCashAcquired",
    "PaymentsToAcquireBusinessesGross",
    "PaymentsToAcquireBusinessesAndInterestInAffiliates",
    "PaymentsToAcquireBusinesses",
)
_DA_PRIMARY = (
    "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortization",
    "DepreciationAmortizationAndAccretionNet",
    "DepreciationAmortizationDecommissioningIncomeStatement",
    "DepreciationAmortizationDecommissioning",
)
_DA_DEPRECIATION = ("Depreciation",)
_DA_AMORTIZATION = ("AmortizationOfIntangibleAssets",)
# Current portion is one concept. Short-term borrowings and finance leases
# are added beside it. Commercial paper is left out so it is not stacked
# on top of ShortTermBorrowings.
_LONG_TERM_NONCURRENT = ("LongTermDebtNoncurrent", "UnsecuredLongTermDebt", "UnsecuredDebtNoncurrent")
_LONG_TERM_CURRENT = ("LongTermDebtCurrent", "DebtCurrent", "UnsecuredDebtCurrent")
_CAPITAL_LEASE_DEBT = ("LongTermDebtAndCapitalLeaseObligations",)
_CAPITAL_LEASE_DEBT_CURRENT = (
    "LongTermDebtAndCapitalLeaseObligationsCurrent",
    "LongTermDebtCurrent",
    "DebtCurrent",
)
# Combined long-term and short-term total. Used only when the split tags
# are not current, and not added on top of ShortTermBorrowings.
_COMBINED_DEBT = ("DebtLongtermAndShorttermCombinedAmount",)
_LONG_TERM_FALLBACK = ("LongTermDebt", "Borrowings")
# Totals used when the noncurrent split is no longer filed. Each is one
# stock, not added on top of the current portion.
_DEBT_AND_CAPITAL_LEASE = (
    "DebtAndCapitalLeaseObligations",
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
)
_DEBT_INSTRUMENT_CARRYING = ("DebtInstrumentCarryingAmount",)
_SHORT_TERM = ("ShortTermBorrowings", "OtherShortTermBorrowings", "LineOfCredit")
_CONVERTIBLE_NONCURRENT = (
    "ConvertibleLongTermNotesPayable",
    "ConvertibleNotesPayable",
    "ConvertibleDebtNoncurrent",
    "ConvertibleDebt",
)
_CONVERTIBLE_CURRENT = ("ConvertibleDebtCurrent",)
_LOANS_PAYABLE = ("LoansPayable",)
_SENIOR_NOTES = ("SeniorNotes", "SeniorLongTermNotes", "SeniorNotesNoncurrent")
_NOTES_PAYABLE = ("NotesPayable",)
# Graco files bank lines on ShortTermBankLoansAndNotesPayable, not on
# LongTermDebtNoncurrent. NotesPayableToBank is the same concept when a
# filer uses that label. Added beside the long-term split, not instead of it.
_BANK_NOTES = ("NotesPayableToBank", "ShortTermBankLoansAndNotesPayable")
# Alnylam-style royalty monetization. It is a financing liability, added
# beside convertibles rather than treated as operating debt.
_ROYALTY_FINANCING = (
    "LiabilityRelatedToSaleOfFutureRoyalties",
    "RoyaltyAndDevelopmentFundingLiabilityNoncurrent",
)
_FINANCE_LEASE = ("FinanceLeaseLiability",)
_FINANCE_LEASE_NONCURRENT = ("FinanceLeaseLiabilityNoncurrent",)
_FINANCE_LEASE_CURRENT = ("FinanceLeaseLiabilityCurrent",)
_OPERATING_LEASE = ("OperatingLeaseLiability",)
_OPERATING_LEASE_NONCURRENT = ("OperatingLeaseLiabilityNoncurrent",)
_OPERATING_LEASE_CURRENT = ("OperatingLeaseLiabilityCurrent",)
# True interest-expense tags win over a cash-paid figure. Inside each
# group the newest annual period wins, so a tag that stopped in an older
# year does not hide a later tag. InterestIncomeExpense*Net is net interest
# income (or a mix of income and expense), not interest expense.
_INTEREST_EXPENSE = (
    "InterestExpense",
    "InterestExpenseDebt",
    "InterestAndDebtExpense",
    "InterestExpenseNonoperating",
    "InterestExpenseBorrowings",
    "InterestExpenseNet",
)
_INTEREST_FALLBACK = (
    "InterestPaidNet",
    "InterestPaid",
    "InterestPaidNetOfCapitalizedAmount",
    # Homebuilders capitalize most coupon. Incurred interest is the
    # remaining current borrowing-cost tag when expense and cash paid stop.
    "InterestCostsIncurred",
    "RealEstateInventoryCapitalizedInterestCostsIncurred",
)
_INTEREST = _INTEREST_EXPENSE + _INTEREST_FALLBACK
_REVENUE = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
    "Revenue",
)

# SBC-adjusted FCF margin replaces FCF / net income when earnings are not a
# usable base. The screen pass line is margin >= min_sbc_adjusted_fcf_margin.
LOW_EARNINGS_REVENUE_RATIO = 0.02
MIN_SBC_ADJUSTED_FCF_MARGIN = 0.10
# Interest at or above this share of revenue (or of assets when revenue is
# not current) is a real borrowing cost. Below it, a retired debt line with
# no open notes is treated as zero borrowings.
IMMATERIAL_INTEREST_REVENUE_RATIO = 0.0025
_DILUTED_SHARES = ("WeightedAverageNumberOfDilutedSharesOutstanding",)
_EPS = ("EarningsPerShareDiluted",)
_PPE = ("PropertyPlantAndEquipmentNet",)
_CURRENT_ASSETS = ("AssetsCurrent",)
_CURRENT_LIABILITIES = ("LiabilitiesCurrent",)
_GAINS = (
    "GainLossOnSaleOfProperties",
    "GainLossOnDispositionOfAssets",
    "GainLossOnSaleOfPropertyPlantEquipment",
)
_DIVIDENDS = (
    "PaymentsOfDividends",
    "PaymentsOfDividendsCommonStock",
    "PaymentsOfOrdinaryDividends",
)
_CET1 = (
    "CommonEquityTier1CapitalRatio",
    "CommonEquityTierOneCapitalRatio",
    "BankingRegulationCommonEquityTierOneCapitalRatio",
)
_NII = ("InterestIncomeExpenseNet",)
_ASSETS = ("Assets",)
_LOANS = (
    "LoansAndLeasesReceivableNetReportedAmount",
    "LoansAndLeasesReceivableNetOfDeferredIncome",
    "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
    "LoansReceivableNet",
)
_DEPOSITS = ("Deposits", "DepositsDomestic", "InterestBearingDeposits")
# Customer deposit liabilities. Asset-side "deposits in banks" are cash, not
# a lending balance sheet.
_DEPOSIT_LIABILITIES = (
    "Deposits",
    "DepositsLiabilities",
    "InterestBearingDepositLiabilities",
    "NoninterestBearingDepositLiabilities",
    "InterestBearingDepositLiabilitiesDomestic",
    "InterestBearingDepositLiabilitiesForeign",
    "NoninterestBearingDepositLiabilitiesDomestic",
    "NoninterestBearingDepositLiabilitiesForeign",
    "CustomerDeposits",
    "CustomerDepositsCurrent",
)
_LOAN_ASSETS = (
    "LoansAndLeasesReceivableNetReportedAmount",
    "LoansAndLeasesReceivableNetOfDeferredIncome",
    "LoansReceivableNet",
    "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
    "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLossCurrent",
    "NotesAndLoansReceivableNetCurrent",
    "CreditCardReceivables",
)
_MARKETABLE_CURRENT = (
    "CashCashEquivalentsAndShortTermInvestments",
    "MarketableSecuritiesCurrent",
    "ShortTermInvestments",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "AvailableForSaleSecuritiesCurrent",
)
# Deposit or loan stock at or above this share of assets is a bank, card,
# broker-sweep, or consumer-finance balance sheet. Payments networks and
# software lenders sit below it.
LENDING_ASSET_SHARE = 0.10
CASH_RUNWAY_POSITIVE_QUARTERS = 999.0

REIT_AFFO_CHECK = (
    "FFO proxy is net income + real-estate D&A - gains on property sales "
    "(source=sec_edgar_proxy). The memo must verify this proxy against the "
    "company's reported AFFO reconciliation."
)
PROXY_SOURCE = "sec_edgar_proxy"


def sec_lookup_symbol(ticker: str) -> str | None:
    """SEC ticker, or None when the symbol is an exchange-qualified foreign listing.

    ``BRK.B`` becomes ``BRK-B``. ``ASML.US`` becomes ``ASML``. ``CSU.TO``
    has no SEC companyfacts lookup.
    """
    symbol = (ticker or "").strip().upper()
    if not symbol or is_foreign_listing(symbol):
        return None
    if "." not in symbol:
        return symbol
    head, _, tail = symbol.rpartition(".")
    if tail == "US":
        return head
    return f"{head}-{tail}"


# Canadian and other foreign private issuers often file IFRS companyfacts.
_IFRS_TO_GAAP = {
    "CashFlowsFromUsedInOperatingActivities": "NetCashProvidedByUsedInOperatingActivities",
    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": "PaymentsToAcquirePropertyPlantAndEquipment",
    # Sony and other IFRS 20-F filers use this combined purchase line. The
    # us-gaap productive-assets tag can stop years earlier.
    "PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets": "PaymentsToAcquirePropertyPlantAndEquipment",
    "PurchaseOfPropertyPlantAndEquipment": "PaymentsToAcquirePropertyPlantAndEquipment",
    "ExpenseFromSharebasedPaymentTransactionsWithEmployees": "ShareBasedCompensation",
    "AdjustmentsForSharebasedPayments": "ShareBasedCompensation",
    "AdjustmentsForDepreciationAndAmortisationExpense": "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortisationExpense": "DepreciationDepletionAndAmortization",
    "DepreciationExpense": "Depreciation",
    "InterestExpenseOnBorrowings": "InterestExpenseBorrowings",
    "ProfitLossFromOperatingActivities": "OperatingIncomeLoss",
    "IncomeTaxExpenseContinuingOperations": "IncomeTaxExpenseBenefit",
    "ProfitLossBeforeTax": "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "ProfitLoss": "NetIncomeLoss",
    "Equity": "StockholdersEquity",
    "LongtermBorrowings": "LongTermDebtNoncurrent",
    "CurrentPortionOfLongtermBorrowings": "LongTermDebtCurrent",
    "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings": "LongTermDebtCurrent",
    "Borrowings": "Borrowings",
    "ShorttermBorrowings": "ShortTermBorrowings",
    "FinanceCosts": "InterestExpense",
    "InterestExpense": "InterestExpense",
    "InterestRevenueExpense": "InterestIncomeExpenseNet",
    "Assets": "Assets",
    "Goodwill": "Goodwill",
    "IntangibleAssetsOtherThanGoodwill": "IntangibleAssetsNetExcludingGoodwill",
    "Revenue": "Revenue",
    "CashAndCashEquivalents": "CashAndCashEquivalentsAtCarryingValue",
    "DilutedEarningsLossPerShare": "EarningsPerShareDiluted",
    "AdjustedWeightedAverageShares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageShares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "PropertyPlantAndEquipment": "PropertyPlantAndEquipmentNet",
    "DividendsPaidClassifiedAsFinancingActivities": "PaymentsOfDividends",
    "DividendsPaid": "PaymentsOfDividends",
}


_MANUAL_COVERAGE_FORMS = {"20-F", "40-F"}


def annual_filer_form(payload: dict | None) -> str | None:
    """Current annual form: ``10-K``, ``20-F``, or ``40-F``.

    The newest annual period end decides. A 10-K on that date wins over an
    older 20-F or 40-F, so a filer that moved onto a 10-K stays in the screen.
    """
    facts = (payload or {}).get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return None
    best = ""
    forms: set[str] = set()
    for concepts in facts.values():
        if not isinstance(concepts, dict):
            continue
        for node in concepts.values():
            units = node.get("units") if isinstance(node, dict) else None
            if not isinstance(units, dict):
                continue
            for rows in units.values():
                if not isinstance(rows, list):
                    continue
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    form = str(item.get("form") or "")
                    if form not in _ANNUAL_FORMS:
                        continue
                    end = str(item.get("end") or "")[:10]
                    if not end:
                        continue
                    if end > best:
                        best = end
                        forms = {form}
                    elif end == best:
                        forms.add(form)
    if forms & {"10-K", "10-K/A"}:
        return "10-K"
    if forms & {"20-F", "20-F/A"}:
        return "20-F"
    if forms & {"40-F", "40-F/A"}:
        return "40-F"
    return None


def _latest_annual_end(node: Any) -> str:
    """Newest annual period end on one companyfacts concept, or ''."""
    if not isinstance(node, dict):
        return ""
    units = node.get("units")
    if not isinstance(units, dict):
        return ""
    best = ""
    for rows in units.values():
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict):
                continue
            if str(item.get("form") or "") not in _ANNUAL_FORMS:
                continue
            end = str(item.get("end") or "")[:10]
            if end > best:
                best = end
    return best


def _gaap(payload: dict) -> dict:
    """US-GAAP facts, with a newer IFRS concept winning tag by tag.

    A 20-F that still carries a stale us-gaap block must not hide the
    current IFRS operating cash flow, capex, or share-based payment tag.
    """
    facts = payload.get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return {}
    gaap = facts.get("us-gaap") or {}
    merged = dict(gaap) if isinstance(gaap, dict) else {}
    ifrs = facts.get("ifrs-full") or {}
    if not isinstance(ifrs, dict) or not ifrs:
        return merged
    incoming_by_target: dict[str, Any] = {}
    for source, target in _IFRS_TO_GAAP.items():
        incoming = ifrs.get(source)
        if incoming is None:
            continue
        previous = incoming_by_target.get(target)
        if previous is None or _latest_annual_end(incoming) > _latest_annual_end(previous):
            incoming_by_target[target] = incoming
    for target, incoming in incoming_by_target.items():
        current = merged.get(target)
        if current is None or _latest_annual_end(incoming) > _latest_annual_end(current):
            merged[target] = incoming
    return merged


def _series(gaap: dict, tag: str, unit: str) -> list[dict]:
    node = gaap.get(tag) or {}
    units = node.get("units") if isinstance(node, dict) else None
    if not isinstance(units, dict):
        return []
    rows = units.get(unit) or []
    return [row for row in rows if isinstance(row, dict)]


def _days(item: dict) -> int | None:
    start, end = item.get("start"), item.get("end")
    if not start or not end:
        return None
    try:
        return (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days
    except ValueError:
        return None


def _span_bucket(days: int) -> str | None:
    """Map a flow duration to a quarter, half-year YTD, nine-month YTD, or year."""
    if 60 <= days <= 120:
        return "q"
    if 150 <= days <= 210:
        return "h"
    if 240 <= days <= 300:
        return "9m"
    if 300 <= days <= 380:
        return "fy"
    return None


def discrete_quarterly_flows(rows: list[dict]) -> list[tuple[str, float, str]]:
    """Discrete fiscal quarters from 10-Q and 10-K duration facts.

    Each row is ``(period_end, amount, filed)``. A one-quarter duration is
    used as reported. Cumulative YTD facts that share a start date become
    the quarter increment: six months minus Q1, nine months minus six
    months, and Q4 = full year minus nine months. The latest ``filed`` date
    wins when the same end and span are repeated. The result is the trailing
    run of consecutive quarter-ends (about 70–110 days apart), so a missing
    quarter does not get filled with a non-adjacent period.
    """
    chosen: dict[tuple[str, str], tuple[str, float, str]] = {}
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("form") or "") not in _QUARTER_FORMS:
            continue
        start = str(item.get("start") or "")[:10]
        end = str(item.get("end") or "")[:10]
        if not start or not end or item.get("val") is None:
            continue
        span = _days(item)
        if span is None:
            continue
        bucket = _span_bucket(span)
        if bucket is None:
            continue
        try:
            value = float(item["val"])
        except (TypeError, ValueError):
            continue
        filed = str(item.get("filed") or "")[:10]
        key = (end, bucket)
        previous = chosen.get(key)
        if previous is None or filed >= previous[0]:
            chosen[key] = (filed, value, start)

    direct: dict[str, tuple[float, str]] = {}
    by_start: dict[str, list[tuple[str, float, str, str]]] = {}
    for (end, bucket), (filed, value, start) in chosen.items():
        by_start.setdefault(start, []).append((end, value, bucket, filed))
        if bucket == "q":
            direct[end] = (value, filed)

    derived: dict[str, tuple[float, str]] = {}
    for chain in by_start.values():
        chain.sort(key=lambda row: row[0])
        prev_end: str | None = None
        prev_val = 0.0
        for end, value, bucket, filed in chain:
            if prev_end is None:
                if bucket == "q":
                    derived[end] = (value, filed)
            else:
                try:
                    gap = (date.fromisoformat(end) - date.fromisoformat(prev_end)).days
                except ValueError:
                    gap = None
                if gap is not None and 60 <= gap <= 120:
                    derived[end] = (value - prev_val, filed)
            prev_end = end
            prev_val = value

    quarters = dict(derived)
    quarters.update(direct)
    ordered = sorted((end, value, filed) for end, (value, filed) in quarters.items())
    if not ordered:
        return []
    trailing = [ordered[-1]]
    for item in reversed(ordered[:-1]):
        try:
            gap = (date.fromisoformat(trailing[0][0]) - date.fromisoformat(item[0])).days
        except ValueError:
            break
        if 70 <= gap <= 110:
            trailing.insert(0, item)
        else:
            break
    return trailing


def _annual_flows(rows: list[dict]) -> list[dict]:
    chosen = []
    for item in rows:
        if str(item.get("form") or "") not in _ANNUAL_FORMS:
            continue
        span = _days(item)
        if span is None or not 300 <= span <= 380:
            continue
        if item.get("val") is None:
            continue
        chosen.append(item)
    return sorted(chosen, key=lambda item: str(item.get("end") or ""))


def _annual_instants(rows: list[dict]) -> list[dict]:
    chosen = []
    for item in rows:
        if str(item.get("form") or "") not in _ANNUAL_FORMS:
            continue
        if item.get("start") or not item.get("end") or item.get("val") is None:
            continue
        chosen.append(item)
    return sorted(chosen, key=lambda item: str(item.get("end") or ""))


def _money_unit(gaap: dict) -> str:
    """Reporting currency. USD when the filer publishes it, otherwise the majority unit."""
    counts: Counter[str] = Counter()
    for tag in (
        "NetIncomeLoss",
        "OperatingIncomeLoss",
        "StockholdersEquity",
        "NetCashProvidedByUsedInOperatingActivities",
    ):
        node = gaap.get(tag) or {}
        units = node.get("units") if isinstance(node, dict) else None
        if not isinstance(units, dict):
            continue
        for unit, rows in units.items():
            if unit in {"shares", "pure"} or str(unit).endswith("/shares"):
                continue
            counts[unit] += len(rows) if isinstance(rows, list) else 0
    if "USD" in counts:
        return "USD"
    if not counts:
        return "USD"
    return counts.most_common(1)[0][0]


def _points_for_tag(gaap: dict, tag: str, *, unit: str, flow: bool) -> list[tuple[str, float]]:
    rows = _annual_flows(_series(gaap, tag, unit)) if flow else _annual_instants(_series(gaap, tag, unit))
    points: list[tuple[str, float]] = []
    for row in rows:
        try:
            points.append((str(row["end"])[:10], float(row["val"])))
        except (KeyError, TypeError, ValueError):
            continue
    return points


def annual_series(
    gaap: dict,
    tags: tuple[str, ...] | list[str],
    *,
    unit: str,
    flow: bool,
) -> tuple[str | None, list[tuple[str, float]]]:
    """Winning tag and its annual points.

    The candidate whose latest annual period is the newest wins. Listing a
    tag first does not prefer it: a FY2015 tag loses to a FY2025 tag later
    in the list.
    """
    best_end = ""
    best_tag: str | None = None
    best: list[tuple[str, float]] = []
    for tag in tags:
        points = _points_for_tag(gaap, tag, unit=unit, flow=flow)
        if not points:
            continue
        if points[-1][0] > best_end:
            best_end = points[-1][0]
            best = points
            best_tag = tag
    return best_tag, best


def annual_series_preferred(
    gaap: dict,
    tags: tuple[str, ...] | list[str],
    *,
    unit: str,
    prefer_flow: bool,
) -> tuple[str | None, list[tuple[str, float]]]:
    """Newest annual series across instant and duration facts.

    Balance-sheet concepts prefer instants. Income and cash-flow concepts
    prefer durations. The other shape is used only when its latest period
    is strictly newer.
    """
    flow_tag, flow_points = annual_series(gaap, tags, unit=unit, flow=True)
    instant_tag, instant_points = annual_series(gaap, tags, unit=unit, flow=False)
    flow_end = flow_points[-1][0] if flow_points else ""
    instant_end = instant_points[-1][0] if instant_points else ""
    if prefer_flow:
        if flow_end >= instant_end and flow_points:
            return flow_tag, flow_points
        return instant_tag, instant_points
    if instant_end >= flow_end and instant_points:
        return instant_tag, instant_points
    return flow_tag, flow_points


def _winning_points(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> list[tuple[str, float]]:
    """Series from the candidate tag whose latest annual period is the newest."""
    _tag, points = annual_series(gaap, tags, unit=unit, flow=flow)
    return points


def _preferred_points(
    gaap: dict,
    groups: tuple[tuple[str, ...], ...],
    *,
    unit: str,
    flow: bool,
) -> list[tuple[str, float]]:
    """First group that has an annual series. Newest tag wins inside the group."""
    for tags in groups:
        points = _winning_points(gaap, tags, unit=unit, flow=flow)
        if points:
            return points
    return []


def _latest_quarter_flow(gaap: dict, tags: tuple[str, ...], *, unit: str) -> list[tuple[str, float]]:
    """Newest 10-Q or 10-K duration fact when no annual 10-K interest tag is current."""
    best: list[tuple[str, float]] = []
    for tag in tags:
        rows = []
        for item in _series(gaap, tag, unit):
            if str(item.get("form") or "") not in _QUARTER_FORMS:
                continue
            if item.get("val") is None or not item.get("end"):
                continue
            span = _days(item)
            if span is None or span < 60:
                continue
            rows.append((str(item.get("end"))[:10], float(item["val"])))
        if not rows:
            continue
        rows.sort()
        if not best or rows[-1][0] > best[-1][0]:
            best = rows
    return best


def _interest_points(gaap: dict, *, unit: str) -> list[tuple[str, float]]:
    """Newest interest series. A stale expense tag does not hide later cash interest paid."""
    expense = _winning_points(gaap, _INTEREST_EXPENSE, unit=unit, flow=True)
    fallback = _winning_points(gaap, _INTEREST_FALLBACK, unit=unit, flow=True)
    if expense and fallback and expense[-1][0] < fallback[-1][0]:
        annual = fallback
    else:
        annual = expense or fallback
    # A 10-Q interest print is year-to-date. Use it only when the annual tag
    # is missing or more than 18 months older than that quarterly print.
    quarterly = _latest_quarter_flow(gaap, _INTEREST, unit=unit)
    if not annual:
        return quarterly
    if quarterly:
        try:
            annual_end = date.fromisoformat(annual[-1][0])
            quarter_end = date.fromisoformat(quarterly[-1][0])
        except ValueError:
            return annual
        if quarter_end > annual_end and (quarter_end - annual_end).days > 550:
            return quarterly
    return annual


def _pretax_amount(gaap: dict, unit: str) -> tuple[float | None, str | None]:
    """Combined pretax, or domestic + foreign when that pair is newer.

    NVR publishes only the domestic pretax tag. A filer that still reports
    the combined total on the same date keeps that total.
    """
    standard, standard_end = _latest_value(gaap, _PRETAX, unit=unit, flow=True)
    domestic, domestic_end = _latest_value(gaap, _PRETAX_DOMESTIC, unit=unit, flow=True)
    foreign, foreign_end = _latest_value(gaap, _PRETAX_FOREIGN, unit=unit, flow=True)
    combined: float | None = None
    combined_end: str | None = None
    if (
        domestic is not None
        and foreign is not None
        and domestic_end
        and foreign_end
        and domestic_end[:4] == foreign_end[:4]
    ):
        combined = float(domestic) + float(foreign)
        combined_end = min(domestic_end, foreign_end)
    elif domestic is not None and (foreign_end is None or (domestic_end and domestic_end >= foreign_end)):
        combined = float(domestic)
        combined_end = domestic_end
    elif foreign is not None:
        combined = float(foreign)
        combined_end = foreign_end
    if combined_end and (not standard_end or combined_end > standard_end):
        return combined, combined_end
    return standard, standard_end


def _interest_is_immaterial(
    interest: float | None,
    revenue: float | None,
    assets: float | None,
) -> bool:
    """Missing, zero, or too small to be a borrowings coupon."""
    if interest is None or interest == 0:
        return True
    if isinstance(revenue, (int, float)) and not isinstance(revenue, bool) and revenue > 0:
        return abs(float(interest)) / float(revenue) < IMMATERIAL_INTEREST_REVENUE_RATIO
    if isinstance(assets, (int, float)) and not isinstance(assets, bool) and assets > 0:
        return abs(float(interest)) / float(assets) < IMMATERIAL_INTEREST_REVENUE_RATIO
    return False


def _latest_value(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> tuple[float | None, str | None]:
    points = _winning_points(gaap, tags, unit=unit, flow=flow)
    if not points:
        return None, None
    return points[-1][1], points[-1][0]


def _annual_points(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> list[tuple[str, float]]:
    return _winning_points(gaap, tags, unit=unit, flow=flow)


def _filed_by_end(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> dict[str, str]:
    """Latest filed date for each annual period end on the winning tag."""
    tag, _points = annual_series(gaap, tags, unit=unit, flow=flow)
    if not tag:
        return {}
    rows = _annual_flows(_series(gaap, tag, unit)) if flow else _annual_instants(_series(gaap, tag, unit))
    filed: dict[str, str] = {}
    for row in rows:
        end = str(row.get("end") or "")[:10]
        stamp = str(row.get("filed") or "")[:10]
        if not end:
            continue
        prev = filed.get(end)
        if prev is None or stamp >= prev:
            filed[end] = stamp
    return filed


def _latest_filed_points(
    gaap: dict,
    tags: tuple[str, ...],
    *,
    unit: str,
    flow: bool,
) -> tuple[list[tuple[str, float]], dict[str, str]]:
    """One annual point per period end, taking the latest filed fact."""
    tag, _points = annual_series(gaap, tags, unit=unit, flow=flow)
    if not tag:
        return [], {}
    rows = _annual_flows(_series(gaap, tag, unit)) if flow else _annual_instants(_series(gaap, tag, unit))
    chosen: dict[str, tuple[str, float]] = {}
    filed: dict[str, str] = {}
    for row in rows:
        end = str(row.get("end") or "")[:10]
        stamp = str(row.get("filed") or "")[:10]
        try:
            value = float(row["val"])
        except (KeyError, TypeError, ValueError):
            continue
        if not end:
            continue
        prev = filed.get(end)
        if prev is None or stamp >= prev:
            chosen[end] = (stamp, value)
            filed[end] = stamp
    points = [(end, chosen[end][1]) for end in sorted(chosen)]
    return points, filed


def _merged_annual_points(gaap: dict, tags: tuple[str, ...], *, unit: str, flow: bool) -> list[tuple[str, float]]:
    """One point per fiscal year. The candidate whose series runs latest wins a year.

    A tag that stops in an old year still fills years the newer tag does not
    report. Booking's operating-cash-flow tag skips 2011–2015; the continuing
    operations tag covers those years, and 2023–2025 stay on the newer tag.
    """
    ranked: list[tuple[str, list[tuple[str, float]]]] = []
    for tag in tags:
        points = _points_for_tag(gaap, tag, unit=unit, flow=flow)
        if points:
            ranked.append((points[-1][0], points))
    ranked.sort()
    by_year: dict[str, tuple[str, float]] = {}
    for _latest, points in ranked:
        for end, value in points:
            year = end[:4]
            prev = by_year.get(year)
            if prev is None or end >= prev[0]:
                by_year[year] = (end, value)
    return [by_year[year] for year in sorted(by_year)]


def _latest_tagged(
    gaap: dict,
    tags: tuple[str, ...],
    *,
    unit: str,
    flow: bool,
) -> tuple[float | None, str | None, str | None]:
    best_end = ""
    best_val: float | None = None
    best_tag: str | None = None
    for tag in tags:
        points = _points_for_tag(gaap, tag, unit=unit, flow=flow)
        if not points:
            continue
        if points[-1][0] > best_end:
            best_end = points[-1][0]
            best_val = points[-1][1]
            best_tag = tag
    if best_tag is None:
        return None, None, None
    return best_val, best_end, best_tag


def _yoy(points: list[tuple[str, float]]) -> float | None:
    if len(points) < 2 or points[-2][1] == 0:
        return None
    return (points[-1][1] - points[-2][1]) / abs(points[-2][1])


def _two_year_decline(points: list[tuple[str, float]]) -> bool | None:
    """True when the latest level is below each of the two prior annual levels."""
    if len(points) < 3:
        return None
    older, middle, latest = points[-3][1], points[-2][1], points[-1][1]
    return latest < middle < older


def _cagr_3y(points: list[tuple[str, float]]) -> float | None:
    """CAGR from the annual observation three fiscal years before the latest."""
    if len(points) < 2:
        return None
    end_s, end_v = points[-1]
    try:
        target = int(end_s[:4]) - 3
    except ValueError:
        return None
    start_v = None
    for stamp, value in points:
        if stamp[:4] == str(target):
            start_v = value
    if start_v is None or start_v <= 0 or end_v <= 0:
        return None
    return (end_v / start_v) ** (1.0 / 3.0) - 1.0


def _diluted_eps_growth(points: list[tuple[str, float]]) -> float | None:
    """Three-year diluted-EPS growth. A negative base year uses the next positive print.

    When the filing has no usable three-year pair, the latest two annual
    diluted EPS observations are annualized instead of leaving the metric blank.
    """
    cagr = _cagr_3y(points)
    if cagr is not None:
        return cagr
    if len(points) < 2:
        return None
    end_s, end_v = points[-1]
    try:
        end_year = int(end_s[:4])
    except ValueError:
        return None
    target = end_year - 3
    start_v = None
    start_year = None
    for stamp, value in points:
        try:
            year = int(stamp[:4])
        except ValueError:
            continue
        if year < target or year >= end_year or value <= 0:
            continue
        start_v = value
        start_year = year
        break
    if start_v and end_v > 0 and start_year is not None:
        years = end_year - start_year
        if years > 0:
            return (end_v / start_v) ** (1.0 / years) - 1.0
    prev_s, prev_v = points[-2]
    if prev_v == 0:
        return None
    try:
        gap = max(end_year - int(prev_s[:4]), 1)
    except ValueError:
        gap = 1
    if prev_v > 0 and end_v > 0:
        return (end_v / prev_v) ** (1.0 / gap) - 1.0
    return (end_v - prev_v) / abs(prev_v)


def _absolute_year_map(gaap: dict, tag: str, unit: str) -> dict[str, tuple[str, float]]:
    """One absolute annual amount per fiscal year for a single cash-flow tag."""
    chosen: dict[str, tuple[str, float]] = {}
    for end, value in _points_for_tag(gaap, tag, unit=unit, flow=True):
        year = end[:4]
        prev = chosen.get(year)
        if prev is None or end >= prev[0]:
            chosen[year] = (end, abs(float(value)))
    return chosen


def build_royalty_fcf_margin(
    *,
    ocf_years: dict[str, tuple[str, float]],
    sbc_years: dict[str, tuple[str, float]],
    revenue_years: dict[str, tuple[str, float]],
    capex_years: dict[str, tuple[str, float]],
    primary_capex_years: dict[str, tuple[str, float]],
    acquisition_by_tag: dict[str, dict[str, tuple[str, float]]],
) -> dict[str, Any]:
    """Three-year royalty FCF margin, using the FCF-conversion sum convention.

    Numerator is the sum of SBC-adjusted free cash flow. Denominator is the
    sum of revenue. The window is the last three fiscal years that have
    operating cash flow, stock-based compensation, and non-zero revenue
    together. One or two aligned years are used when three do not exist.
    A year with zero revenue is left out.

    Capex for a year is the screen's ordinary capex (PP&E, or real estate in
    a year after PP&E has stopped). Acquisitions of mineral rights, royalty
    interests, intangible assets, and real estate that is not already inside
    that ordinary capex are recorded on the schedule and excluded from the
    FCF ratio. Missing PP&E is zero. The reported average capex is the
    arithmetic mean of those annual ordinary-capex totals over the same years.
    """
    aligned = [
        year
        for year in sorted(set(ocf_years) & set(sbc_years) & set(revenue_years))
        if revenue_years[year][1] not in (None, 0)
    ]
    window = aligned[-3:]
    successor_years = set(capex_years) - set(primary_capex_years)
    schedule: list[dict[str, Any]] = []
    fcf_sum = 0.0
    revenue_sum = 0.0
    capex_sum = 0.0
    for year in window:
        ocf_end, ocf = ocf_years[year]
        _sbc_end, sbc = sbc_years[year]
        revenue_end, revenue = revenue_years[year]
        standard = abs(capex_years[year][1]) if year in capex_years else 0.0
        lines: dict[str, float] = {}
        added = 0.0
        for tag, years in acquisition_by_tag.items():
            point = years.get(year)
            if point is None:
                continue
            amount = point[1]
            if amount == 0:
                continue
            lines[tag] = amount
            if tag == "PaymentsToAcquireRealEstate" and year in successor_years:
                continue
            added += amount
        # Acquisitions stay on the schedule for audit and are excluded from
        # royalty capex / FCF. Ordinary capex is PP&E, or successor real estate.
        total_capex = standard
        fcf = ocf - total_capex - abs(sbc)
        fcf_sum += fcf
        revenue_sum += revenue
        capex_sum += total_capex
        schedule.append({
            "year": year,
            "period_end": revenue_end or ocf_end,
            "standard_capex": standard,
            "added_acquisition_capex": added,
            "capex": total_capex,
            "operating_cash_flow": ocf,
            "stock_based_compensation": abs(sbc),
            "sbc_adjusted_fcf": fcf,
            "revenue": revenue,
            "lines": lines,
        })
    count = len(window)
    margin = fcf_sum / revenue_sum if count and revenue_sum != 0 else None
    period_end = schedule[-1]["period_end"] if schedule else None
    return {
        "royalty_fcf_margin_3y": margin,
        "royalty_fcf_margin_years": count,
        "royalty_fcf_sum_3y": fcf_sum if count else None,
        "royalty_revenue_sum_3y": revenue_sum if count else None,
        "royalty_capex_3y_avg": (capex_sum / count) if count else None,
        "royalty_capex_sum_3y": capex_sum if count else None,
        "royalty_capex_schedule": schedule,
        "royalty_fcf_margin_basis": "sum(sbc_adjusted_fcf) / sum(revenue) over aligned fiscal years",
        "royalty_fcf_margin_period_end": period_end,
    }


def _by_year(points: list[tuple[str, float]], *, absolute: bool = False) -> dict[str, float]:
    values: dict[str, float] = {}
    for stamp, value in points:
        amount = abs(value) if absolute else value
        values[stamp[:4]] = amount
    return values


def _aligned(points: list[tuple[str, float]]) -> dict[str, float]:
    return dict(points)


def _stamp(periods: dict[str, str], name: str, *ends: str | None) -> None:
    dated = [end for end in ends if end]
    if dated:
        periods[name] = min(dated)


def _spend(value: float | None) -> float | None:
    """XBRL payment and SBC tags are positive amounts. Subtract that magnitude."""
    if value is None:
        return None
    return abs(float(value))


def _coerce_day(value: date | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _subtract_months(day: date, months: int) -> date:
    year, month = day.year, day.month - months
    while month <= 0:
        month += 12
        year -= 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def _interest_component(gaap: dict, money: str) -> dict[str, Any]:
    """Expense tags first, unless cash interest paid is from a later year."""
    points = _interest_points(gaap, unit=money)
    if not points:
        return {"value": None, "period": None, "tag": None}
    end, value = points[-1]
    _expense_val, expense_end, expense_tag = _latest_tagged(
        gaap, _INTEREST_EXPENSE, unit=money, flow=True
    )
    _paid_val, paid_end, paid_tag = _latest_tagged(
        gaap, _INTEREST_FALLBACK, unit=money, flow=True
    )
    tag = expense_tag
    if paid_end and (not expense_end or paid_end > expense_end):
        tag = paid_tag
    return {"value": abs(float(value)), "period": end, "tag": tag}


def _component(
    gaap: dict,
    tags: tuple[str, ...],
    *,
    unit: str,
    flow: bool,
    absolute: bool = False,
) -> dict[str, Any]:
    value, end, tag = _latest_tagged(gaap, tags, unit=unit, flow=flow)
    if value is not None and absolute:
        value = abs(float(value))
    return {"value": value, "period": end, "tag": tag}


_MATURITY_TAGS = (
    "LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths",
    "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo",
    "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearThree",
    "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFour",
    "LongTermDebtMaturitiesRepaymentsOfPrincipalInYearFive",
    "LongTermDebtMaturitiesRepaymentsOfPrincipalAfterYearFive",
)


def _maturity_ladder(gaap: dict, money: str) -> dict[str, Any]:
    """Sum of the current principal-maturity ladder when no debt stock is tagged."""
    total = 0.0
    periods: list[str] = []
    found = False
    for tag in _MATURITY_TAGS:
        value, end, _tag = _latest_tagged(gaap, (tag,), unit=money, flow=False)
        if value is None or not end:
            continue
        found = True
        total += abs(float(value))
        periods.append(end)
    if not found:
        return {"value": None, "period": None, "tag": None}
    return {
        "value": total,
        "period": min(periods),
        "tag": "LongTermDebtMaturitiesRepaymentsOfPrincipal",
    }


def debt_components(gaap: dict, money: str) -> dict[str, dict[str, Any]]:
    """Latest annual observation for each total-debt ingredient."""
    return {
        "long_term_noncurrent": _component(gaap, _LONG_TERM_NONCURRENT, unit=money, flow=False),
        "long_term_current": _component(gaap, _LONG_TERM_CURRENT, unit=money, flow=False),
        "capital_lease_debt": _component(gaap, _CAPITAL_LEASE_DEBT, unit=money, flow=False),
        "capital_lease_debt_current": _component(
            gaap, _CAPITAL_LEASE_DEBT_CURRENT, unit=money, flow=False
        ),
        "combined_debt": _component(gaap, _COMBINED_DEBT, unit=money, flow=False),
        "long_term_fallback": _component(gaap, _LONG_TERM_FALLBACK, unit=money, flow=False),
        "debt_and_capital_lease": _component(gaap, _DEBT_AND_CAPITAL_LEASE, unit=money, flow=False),
        "debt_instrument_carrying": _component(
            gaap, _DEBT_INSTRUMENT_CARRYING, unit=money, flow=False
        ),
        "short_term_borrowings": _component(gaap, _SHORT_TERM, unit=money, flow=False),
        "convertible_noncurrent": _component(gaap, _CONVERTIBLE_NONCURRENT, unit=money, flow=False),
        "convertible_current": _component(gaap, _CONVERTIBLE_CURRENT, unit=money, flow=False),
        "loans_payable": _component(gaap, _LOANS_PAYABLE, unit=money, flow=False),
        "senior_notes": _component(gaap, _SENIOR_NOTES, unit=money, flow=False),
        "notes_payable": _component(gaap, _NOTES_PAYABLE, unit=money, flow=False),
        "bank_notes": _component(gaap, _BANK_NOTES, unit=money, flow=False),
        "royalty_financing": _component(gaap, _ROYALTY_FINANCING, unit=money, flow=False),
        "finance_lease": _component(gaap, _FINANCE_LEASE, unit=money, flow=False),
        "finance_lease_noncurrent": _component(
            gaap, _FINANCE_LEASE_NONCURRENT, unit=money, flow=False
        ),
        "finance_lease_current": _component(gaap, _FINANCE_LEASE_CURRENT, unit=money, flow=False),
        "operating_lease": _component(gaap, _OPERATING_LEASE, unit=money, flow=False),
        "operating_lease_noncurrent": _component(
            gaap, _OPERATING_LEASE_NONCURRENT, unit=money, flow=False
        ),
        "operating_lease_current": _component(
            gaap, _OPERATING_LEASE_CURRENT, unit=money, flow=False
        ),
        "interest_expense": _interest_component(gaap, money),
        "maturity_ladder": _maturity_ladder(gaap, money),
        "assets": _component(gaap, _ASSETS, unit=money, flow=False),
        "equity": _component(gaap, _EQUITY, unit=money, flow=False),
        "cash": _component(gaap, _CASH, unit=money, flow=False),
    }


def _in_window(period: str | None, cutoff: date | None) -> bool:
    if not period:
        return False
    if cutoff is None:
        return True
    try:
        return date.fromisoformat(str(period)[:10]) >= cutoff
    except ValueError:
        return False


def _piece(component: dict | None, cutoff: date | None) -> tuple[float | None, str | None]:
    if not isinstance(component, dict):
        return None, None
    value = component.get("value")
    period = component.get("period")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, None
    if not _in_window(None if period is None else str(period), cutoff):
        return None, None
    return abs(float(value)), None if period is None else str(period)[:10]


def _lease_amount(
    components: dict[str, dict[str, Any]],
    cutoff: date | None,
    *,
    total_key: str,
    noncurrent_key: str,
    current_key: str,
) -> tuple[float | None, str | None]:
    """One lease total, or the split, never both."""
    total, total_period = _piece(components.get(total_key), cutoff)
    if total is not None:
        return total, total_period
    noncurrent, noncurrent_period = _piece(components.get(noncurrent_key), cutoff)
    current, current_period = _piece(components.get(current_key), cutoff)
    if noncurrent is None and current is None:
        return None, None
    periods = [period for period in (noncurrent_period, current_period) if period]
    return (noncurrent or 0.0) + (current or 0.0), min(periods) if periods else None


def _assemble_total_debt(
    components: dict[str, dict[str, Any]],
    cutoff: date | None,
) -> dict[str, Any]:
    """Financial debt from the current tags, without stacking alternate totals.

    Preference:

    1. ``LongTermDebtNoncurrent`` plus one current portion.
    2. ``LongTermDebtAndCapitalLeaseObligations`` plus one current portion.
       Finance-lease tags are not added again.
    3. ``DebtLongtermAndShorttermCombinedAmount`` alone. Short-term
       borrowings are already inside that total.
    4. ``LongTermDebt`` / IFRS ``Borrowings``, plus short-term borrowings.

    A single finance-lease tag wins over its current/noncurrent split.
    """
    periods: list[str] = []

    def piece(key: str) -> tuple[float | None, str | None]:
        return _piece(components.get(key), cutoff)

    def remember(period: str | None) -> None:
        if period:
            periods.append(period)

    noncurrent, noncurrent_period = piece("long_term_noncurrent")
    current, current_period = piece("long_term_current")
    capital, capital_period = piece("capital_lease_debt")
    capital_current, capital_current_period = piece("capital_lease_debt_current")
    combined, combined_period = piece("combined_debt")
    fallback, fallback_period = piece("long_term_fallback")
    debt_and_leases, debt_and_leases_period = piece("debt_and_capital_lease")
    carrying, carrying_period = piece("debt_instrument_carrying")
    short_term, short_period = piece("short_term_borrowings")
    bank_notes, bank_notes_period = piece("bank_notes")
    add_finance_lease = True
    if noncurrent is not None:
        long_term = noncurrent + (current or 0.0)
        remember(noncurrent_period)
        if current is not None:
            remember(current_period)
        if short_term is not None:
            remember(short_period)
        financial = long_term + (short_term or 0.0)
        if short_term is None and bank_notes is not None:
            financial += bank_notes
            remember(bank_notes_period)
        # A current LongTermDebt total that is materially larger than the
        # noncurrent split is the complete stock. RKLB's noncurrent tag is a
        # small leftover while LongTermDebt is the notes balance.
        if (
            fallback is not None
            and fallback_period
            and noncurrent_period
            and fallback_period >= noncurrent_period
            and fallback > financial * 1.15
            and noncurrent < fallback * 0.05
        ):
            financial = fallback + (short_term or 0.0)
            remember(fallback_period)
    elif capital is not None:
        long_term = capital + (capital_current or 0.0)
        remember(capital_period)
        if capital_current is not None:
            remember(capital_current_period)
        if short_term is not None:
            remember(short_period)
        financial = long_term + (short_term or 0.0)
        add_finance_lease = False
    elif debt_and_leases is not None:
        # Already includes capital leases and current maturities.
        financial = debt_and_leases
        remember(debt_and_leases_period)
        add_finance_lease = False
    elif carrying is not None:
        # Debt instruments only. Finance leases are added beside this total.
        financial = carrying
        remember(carrying_period)
    elif combined is not None:
        financial = combined
        remember(combined_period)
    elif fallback is not None:
        remember(fallback_period)
        if short_term is not None:
            remember(short_period)
        financial = fallback + (short_term or 0.0)
    elif current is not None or short_term is not None:
        if current is not None:
            remember(current_period)
        if short_term is not None:
            remember(short_period)
        financial = (current or 0.0) + (short_term or 0.0)
        if short_term is None and bank_notes is not None:
            financial += bank_notes
            remember(bank_notes_period)
        convertible_nc, convertible_nc_period = piece("convertible_noncurrent")
        convertible_c, convertible_c_period = piece("convertible_current")
        if convertible_nc is not None or convertible_c is not None:
            financial += (convertible_nc or 0.0) + (convertible_c or 0.0)
            remember(convertible_nc_period)
            remember(convertible_c_period)
        # A current revolver is not the whole stock when senior notes are a
        # larger long-term carrying amount. Do not add a smaller notes line
        # on top of short-term borrowings that already include it.
        senior, senior_period = piece("senior_notes")
        notes, notes_period = piece("notes_payable")
        extra = None
        extra_period = None
        if senior is not None and senior > financial:
            extra, extra_period = senior, senior_period
        elif notes is not None and notes > financial:
            extra, extra_period = notes, notes_period
        if extra is not None:
            financial += extra
            remember(extra_period)
    elif bank_notes is not None:
        financial = bank_notes
        remember(bank_notes_period)
    else:
        financial = None

    if financial is None:
        # Convertibles, loans payable, and notes are the debt stock for
        # issuers that do not file the standard long-term debt tags.
        # Senior notes and notes payable are alternate totals, so the
        # larger one is kept instead of adding them together.
        convertible_nc, convertible_nc_period = piece("convertible_noncurrent")
        convertible_c, convertible_c_period = piece("convertible_current")
        loans, loans_period = piece("loans_payable")
        senior, senior_period = piece("senior_notes")
        notes, notes_period = piece("notes_payable")
        royalty, royalty_period = piece("royalty_financing")
        parts: list[float] = []
        if convertible_nc is not None or convertible_c is not None:
            parts.append((convertible_nc or 0.0) + (convertible_c or 0.0))
            remember(convertible_nc_period)
            remember(convertible_c_period)
        if loans is not None:
            parts.append(loans)
            remember(loans_period)
        if senior is not None and notes is not None:
            parts.append(max(senior, notes))
            remember(senior_period if senior >= notes else notes_period)
        elif senior is not None:
            parts.append(senior)
            remember(senior_period)
        elif notes is not None:
            parts.append(notes)
            remember(notes_period)
        if royalty is not None:
            parts.append(royalty)
            remember(royalty_period)
        if parts:
            financial = sum(parts)

    if financial is None:
        ladder, ladder_period = piece("maturity_ladder")
        if ladder:
            financial = ladder
            remember(ladder_period)

    if add_finance_lease and financial is not None:
        lease, lease_period = _lease_amount(
            components,
            cutoff,
            total_key="finance_lease",
            noncurrent_key="finance_lease_noncurrent",
            current_key="finance_lease_current",
        )
        if lease is not None:
            financial += lease
            remember(lease_period)
    elif add_finance_lease and financial is None:
        lease, lease_period = _lease_amount(
            components,
            cutoff,
            total_key="finance_lease",
            noncurrent_key="finance_lease_noncurrent",
            current_key="finance_lease_current",
        )
        if lease is not None:
            financial = lease
            remember(lease_period)

    return {
        "total_debt": financial,
        "debt_period": min(periods) if periods else None,
    }


def _anchor_period(components: dict[str, dict[str, Any]], cutoff: date | None) -> str | None:
    periods = []
    for key in ("assets", "equity", "cash"):
        _amount, period = _piece(components.get(key), cutoff)
        if period:
            periods.append(period)
    return max(periods) if periods else None


def _operating_lease_amount(
    components: dict[str, dict[str, Any]],
    cutoff: date | None,
) -> tuple[float | None, str | None]:
    return _lease_amount(
        components,
        cutoff,
        total_key="operating_lease",
        noncurrent_key="operating_lease_noncurrent",
        current_key="operating_lease_current",
    )


_NOTE_KEYS = (
    "long_term_noncurrent",
    "long_term_current",
    "capital_lease_debt",
    "capital_lease_debt_current",
    "combined_debt",
    "long_term_fallback",
    "debt_and_capital_lease",
    "debt_instrument_carrying",
    "short_term_borrowings",
    "convertible_noncurrent",
    "convertible_current",
    "loans_payable",
    "senior_notes",
    "notes_payable",
    "bank_notes",
    "royalty_financing",
)


_DEBT_STOCK_KEYS = (
    "long_term_noncurrent",
    "long_term_current",
    "capital_lease_debt",
    "capital_lease_debt_current",
    "combined_debt",
    "long_term_fallback",
    "debt_and_capital_lease",
    "debt_instrument_carrying",
    "short_term_borrowings",
    "convertible_noncurrent",
    "convertible_current",
    "loans_payable",
    "senior_notes",
    "notes_payable",
    "bank_notes",
    "royalty_financing",
    "finance_lease",
    "finance_lease_noncurrent",
    "finance_lease_current",
)


def _last_debt_observation(components: dict[str, dict[str, Any]]) -> tuple[str | None, str | None]:
    """Newest debt-stock concept, ignoring the 18-month window."""
    last_period: str | None = None
    last_tag: str | None = None
    for key in _DEBT_STOCK_KEYS:
        comp = components.get(key) or {}
        period = comp.get("period")
        value = comp.get("value")
        if not period or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value == 0:
            continue
        stamp = str(period)[:10]
        if last_period is None or stamp > last_period:
            last_period = stamp
            last_tag = str(comp.get("tag") or key)
    return last_tag, last_period


def _borrowings_note_state(
    components: dict[str, dict[str, Any]],
    cutoff: date | None,
) -> tuple[bool, bool, str | None, str | None]:
    """Whether a borrowings tag is open, and whether the line has ended.

    Operating leases are not borrowings. A current explicit zero is not an
    ended line. A stale positive tag, or a zero whose own filing stopped,
    is an ended line when nothing positive is still open.
    """
    note_open = False
    any_tag = False
    stale_period: str | None = None
    stale_tag: str | None = None
    for key in _NOTE_KEYS:
        comp = components.get(key) or {}
        value = comp.get("value")
        period = comp.get("period")
        if value is None or not period or isinstance(value, bool):
            continue
        any_tag = True
        stamp = str(period)[:10]
        try:
            in_window = cutoff is None or date.fromisoformat(stamp) >= cutoff
        except ValueError:
            continue
        amount = abs(float(value))
        if in_window and amount:
            note_open = True
        elif not in_window and (stale_period is None or stamp > stale_period):
            stale_period = stamp
            stale_tag = str(comp.get("tag") or key)
    ended = bool(any_tag and not note_open and stale_period and cutoff is not None)
    return note_open, ended, stale_tag, stale_period


def apply_debt_policy(record: dict[str, Any], as_of: date | str | None = None) -> dict[str, Any]:
    """Window each debt tag to 18 months and recompute leverage, ROIC, and the rate check.

    Zero debt is assumed only when the balance sheet is current, no debt
    tag is current, no interest expense is current, and any older debt was
    under 5% of current assets. Otherwise a missing current debt tag is
    ``debt_unresolved``. The 2%–12% check uses financial debt before
    operating leases are added for casinos, retail, restaurants, and hotels.
    """
    components = record.get("debt_components")
    if not isinstance(components, dict):
        return record
    day = _coerce_day(as_of)
    cutoff = _subtract_months(day, 18) if day is not None else None
    assembled = _assemble_total_debt(components, cutoff)
    financial = assembled["total_debt"]
    anchor = _anchor_period(components, cutoff)
    assumed_zero = False
    unresolved = False
    explicit_zero_debt = False
    discontinued = False
    last_tag: str | None = None
    last_period: str | None = None
    interest, interest_period = _piece(components.get("interest_expense"), cutoff)
    # A later 10-Q coupon does not reopen a balance sheet that has no debt tag.
    if (
        financial is None
        and interest_period
        and anchor
        and interest_period > anchor
    ):
        interest = None
    if financial is None and day is not None and anchor is not None:
        historical = _assemble_total_debt(components, None)["total_debt"]
        assets_now, _assets_period = _piece(components.get("assets"), cutoff)
        revenue_now = record.get("revenue")
        no_interest = (
            interest is None
            or interest == 0
            or _interest_is_immaterial(interest, revenue_now, assets_now)
        )
        if historical is None:
            small_history = True
        elif isinstance(assets_now, (int, float)) and assets_now:
            small_history = float(historical) / float(assets_now) < 0.05
        else:
            small_history = False
        equity_now, _equity_period = _piece(components.get("equity"), cutoff)
        cash_now, _cash_period = _piece(components.get("cash"), cutoff)
        complete_balance_sheet = (
            assets_now is not None and equity_now is not None and cash_now is not None
        )
        explicit_zero = no_interest and (historical is None or historical == 0)
        # A current 10-K balance sheet with cash, equity, and assets, and no
        # current debt tag, is a reported zero even when an old lease or note
        # tag is still in companyfacts.
        if explicit_zero or (complete_balance_sheet and no_interest and small_history):
            financial = 0.0
            assumed_zero = False
            explicit_zero_debt = True
            debt_period = anchor
        elif no_interest and small_history:
            financial = 0.0
            assumed_zero = True
            debt_period = anchor
        else:
            last_tag, last_period = _last_debt_observation(components)
            discontinued = bool(
                last_period
                and cutoff is not None
                and date.fromisoformat(last_period) < cutoff
            )
            if discontinued:
                unresolved = False
                debt_period = last_period
            else:
                unresolved = True
                debt_period = assembled["debt_period"]
    else:
        debt_period = assembled["debt_period"]
        last_tag, last_period = None, None

    note_open, borrowings_ended, ended_tag, ended_period = _borrowings_note_state(components, cutoff)
    assets_for_interest, _assets_for_interest_period = _piece(components.get("assets"), cutoff)
    revenue_for_interest = record.get("revenue")
    revenue_stamp = (record.get("period_ends") or {}).get("revenue")
    if revenue_stamp and cutoff is not None:
        try:
            if date.fromisoformat(str(revenue_stamp)[:10]) < cutoff:
                revenue_for_interest = None
        except ValueError:
            revenue_for_interest = None
    if not isinstance(revenue_for_interest, (int, float)) or isinstance(revenue_for_interest, bool):
        revenue_for_interest = None
    retired_borrowings_zeroed = False
    # A retired borrowings line with no later notes and immaterial interest
    # is zero. A leftover finance lease under 5% of assets is not kept.
    # Operating leases are added afterwards when the universe asks for them.
    if (
        not note_open
        and borrowings_ended
        and not assumed_zero
        and not explicit_zero_debt
        and _interest_is_immaterial(interest, revenue_for_interest, assets_for_interest)
    ):
        small_stock = financial is None or (
            isinstance(assets_for_interest, (int, float))
            and assets_for_interest
            and float(financial) / float(assets_for_interest) < 0.05
        )
        if small_stock:
            financial = 0.0
            discontinued = True
            unresolved = False
            assumed_zero = False
            explicit_zero_debt = False
            retired_borrowings_zeroed = True
            last_tag = ended_tag or last_tag
            last_period = ended_period or last_period
            debt_period = anchor or ended_period or debt_period

    lease_added = 0.0
    lease_period = None
    if record.get("include_operating_leases") is True and financial is not None:
        lease_amount, lease_period = _operating_lease_amount(components, cutoff)
        if lease_amount:
            lease_added = lease_amount
    total = None if financial is None else float(financial) + lease_added

    updated = dict(record)
    ends = dict(record.get("period_ends") or {})
    updated["period_ends"] = ends
    updated["debt_components"] = components
    updated["financial_debt"] = financial
    updated["total_debt"] = total
    updated["debt"] = total
    updated["debt_assumed_zero"] = assumed_zero
    updated["explicit_zero_debt"] = explicit_zero_debt or (
        financial == 0 and not assumed_zero and not retired_borrowings_zeroed
    )
    updated["debt_unresolved"] = unresolved
    updated["debt_line_discontinued"] = discontinued
    updated["retired_borrowings_zeroed"] = retired_borrowings_zeroed
    if discontinued:
        updated["last_debt_tag"] = last_tag
        updated["last_debt_period"] = last_period
    updated["operating_leases_included_in_debt"] = lease_added > 0
    updated["operating_lease_liability"] = lease_added if lease_added else None
    updated["interest_expense"] = interest
    if interest_period:
        ends["interest_expense"] = interest_period
    if lease_period and lease_added:
        ends["operating_lease_liability"] = lease_period

    cash = updated.get("cash")
    cash_value = float(cash) if isinstance(cash, (int, float)) and not isinstance(cash, bool) else 0.0
    net_debt = None if total is None else float(total) - cash_value
    updated["net_debt"] = net_debt
    ebitda = updated.get("ebitda")
    if net_debt is not None and isinstance(ebitda, (int, float)) and not isinstance(ebitda, bool) and ebitda:
        updated["net_debt_to_ebitda"] = net_debt / float(ebitda)
        if assumed_zero and anchor:
            ends["net_debt_to_ebitda"] = anchor
        elif debt_period:
            ebitda_end = ends.get("ebitda")
            ends["net_debt_to_ebitda"] = min(debt_period, ebitda_end) if ebitda_end else debt_period
    else:
        updated["net_debt_to_ebitda"] = None

    equity = updated.get("equity")
    operating_income = updated.get("operating_income")
    tax_rate = updated.get("tax_rate")
    if not isinstance(tax_rate, (int, float)) or isinstance(tax_rate, bool):
        tax_rate = 0.21
    invested = None
    roic = None
    if (
        total is not None
        and isinstance(operating_income, (int, float))
        and not isinstance(operating_income, bool)
        and isinstance(equity, (int, float))
        and not isinstance(equity, bool)
    ):
        invested = float(equity) + float(total) - cash_value
        if invested:
            roic = (float(operating_income) * (1.0 - float(tax_rate))) / invested
    updated["invested_capital"] = invested
    updated["roic"] = roic
    if total is not None and debt_period:
        ends["debt"] = debt_period
        ends["total_debt"] = debt_period
        ends["net_debt"] = debt_period

    implied = None
    partial = False
    low_implied = False
    if (
        financial is not None
        and financial > 0
        and interest is not None
        and interest > 0
    ):
        implied = interest / float(financial)
        # Both tags are inside the 18-month window. A low coupon is a flag,
        # not a missing debt line. A rate above 12% is partial only when a
        # current carrying amount or LongTermDebt total is materially larger
        # than the assembled stock. A complete tagged balance with a high
        # coupon is a quality flag, not a missing-tag gap.
        if implied < 0.02 - 1e-12:
            low_implied = True
            partial = False
        elif implied > 0.12 + 1e-12:
            independent = None
            for key in ("debt_instrument_carrying", "long_term_fallback", "combined_debt"):
                amount, _period = _piece(components.get(key), cutoff)
                if amount is not None:
                    independent = amount if independent is None else max(independent, amount)
            convertible_only = (
                _piece(components.get("convertible_noncurrent"), cutoff)[0] is not None
                or _piece(components.get("convertible_current"), cutoff)[0] is not None
            ) and all(
                _piece(components.get(key), cutoff)[0] in (None, 0)
                for key in (
                    "long_term_noncurrent",
                    "long_term_fallback",
                    "combined_debt",
                    "short_term_borrowings",
                )
            )
            matched_total = independent is not None and independent <= float(financial) * 1.15
            # Capital-lease obligation tags are the borrowings line for some
            # retailers after the notes tag stops. A lone finance-lease
            # leftover is not enough: PCAR's captive coupon still looks partial.
            capital_lease, _capital_period = _piece(components.get("capital_lease_debt"), cutoff)
            capital_lease_current, _capital_current_period = _piece(
                components.get("capital_lease_debt_current"), cutoff
            )
            lease_stock = (capital_lease or 0.0) + (capital_lease_current or 0.0)
            lease_majority = bool(financial) and lease_stock >= 0.5 * float(financial)
            partial = not (matched_total or convertible_only or lease_majority)
        else:
            partial = False
    # A leftover finance lease is not a current borrowings line. Copart,
    # Ollie's, EMCOR, GE Vernova, and Sprouts still file a lease after the
    # notes tag stopped, and that lease must not keep them in data_gap.
    if not assumed_zero and not explicit_zero_debt and cutoff is not None:
        note_open = False
        for key in _NOTE_KEYS:
            amount, _note_period = _piece(components.get(key), cutoff)
            if amount:
                note_open = True
                break
        note_tag, note_period = _last_debt_observation(
            {key: components.get(key) for key in _NOTE_KEYS}
        )
        if (
            not note_open
            and note_period
            and date.fromisoformat(note_period) < cutoff
        ):
            discontinued = True
            unresolved = False
            partial = False
            low_implied = False
            last_tag, last_period = note_tag, note_period
            updated["debt_unresolved"] = False
            updated["debt_line_discontinued"] = True
            updated["last_debt_tag"] = note_tag
            updated["last_debt_period"] = note_period
    updated["implied_interest_rate"] = implied
    updated["low_implied_rate"] = low_implied
    updated["debt_tag_partial"] = partial
    ffo_proxy = updated.get("ffo_proxy")
    if (
        isinstance(ffo_proxy, (int, float))
        and not isinstance(ffo_proxy, bool)
        and total not in (None, 0)
    ):
        updated["ffo_to_debt"] = float(ffo_proxy) / float(total)
        sources = dict(updated.get("sources") or {})
        sources["ffo_to_debt"] = PROXY_SOURCE
        updated["sources"] = sources
        ffo_end = ends.get("ffo_proxy") or debt_period
        if ffo_end:
            ends["ffo_to_debt"] = ffo_end
    else:
        updated["ffo_to_debt"] = None
    if as_of is not None and day is not None:
        updated["debt_policy_as_of"] = day.isoformat()
    return _apply_operating_capital_roic(updated)


def _apply_operating_capital_roic(record: dict[str, Any]) -> dict[str, Any]:
    """Replace ROIC when equity or invested capital is not positive.

    Buyback compounders can report negative equity. Return on operating
    capital is NOPAT divided by net PP&E plus net working capital.
    Net working capital is max(0, non-cash current assets minus non-debt
    current liabilities). If that sum is not positive, the denominator is
    net PP&E alone when that balance is positive.
    """
    equity = record.get("equity")
    invested = record.get("invested_capital")
    negative_equity = isinstance(equity, (int, float)) and not isinstance(equity, bool) and equity <= 0
    negative_invested = (
        isinstance(invested, (int, float)) and not isinstance(invested, bool) and invested <= 0
    )
    record["roic_operating_capital"] = False
    if not (negative_equity or negative_invested):
        return record
    operating_income = record.get("operating_income")
    if not isinstance(operating_income, (int, float)) or isinstance(operating_income, bool):
        return record
    tax_rate = record.get("tax_rate")
    if not isinstance(tax_rate, (int, float)) or isinstance(tax_rate, bool):
        tax_rate = 0.21
    nopat = float(operating_income) * (1.0 - float(tax_rate))
    ppe = record.get("net_ppe")
    current_assets = record.get("current_assets")
    current_liabilities = record.get("current_liabilities")
    cash = record.get("cash") if isinstance(record.get("cash"), (int, float)) else 0.0
    short_term = record.get("short_term_debt")
    short_term = float(short_term) if isinstance(short_term, (int, float)) else 0.0
    nwc = None
    if (
        isinstance(current_assets, (int, float))
        and not isinstance(current_assets, bool)
        and isinstance(current_liabilities, (int, float))
        and not isinstance(current_liabilities, bool)
    ):
        nwc = max(0.0, (float(current_assets) - float(cash)) - (float(current_liabilities) - short_term))
    ppe_value = float(ppe) if isinstance(ppe, (int, float)) and not isinstance(ppe, bool) else None
    denominator = None
    basis = None
    if ppe_value is not None and ppe_value > 0 and nwc is not None and ppe_value + nwc > 0:
        denominator = ppe_value + nwc
        basis = "net_ppe_plus_nwc"
    elif ppe_value is not None and ppe_value > 0:
        denominator = ppe_value
        basis = "net_ppe"
    if denominator is None:
        return record
    record["roic"] = nopat / denominator
    record["roic_operating_capital"] = True
    record["operating_capital"] = denominator
    record["operating_capital_denominator"] = basis
    record["net_working_capital"] = nwc
    record["nopat"] = nopat
    return record


def parse_companyfacts(
    payload: dict | None,
    *,
    prior_close: float | None = None,
    as_of: date | str | None = None,
    splits: list | dict | None = None,
    provider_market_cap: float | None = None,
    provider_shares: float | None = None,
    filing_cover: dict | None = None,
) -> dict[str, Any]:
    """Build the screen record from one companyfacts document.

    ``sbc_adjusted_fcf`` is operating cash flow minus capex minus SBC.
    Market cap and FCF yield use ``prior_close`` times current shares
    outstanding (latest cover ``dei:EntityCommonStockSharesOutstanding``
    when that print is current). Per-share history is split-adjusted when
    ``splits`` is supplied. Missing companyfacts (no us-gaap facts) returns
    the skip reason.
    """
    payload = payload or {}
    gaap = _gaap(payload)
    if not gaap:
        return {
            "unavailable": NO_FUNDAMENTALS_REASON,
            "source": "sec_edgar_companyfacts",
        }
    money = _money_unit(gaap)
    period_ends: dict[str, str] = {}

    def take(tags: tuple[str, ...], *, unit: str, flow: bool, spend: bool = False) -> tuple[float | None, str | None]:
        value, end = _latest_value(gaap, tags, unit=unit, flow=flow)
        if spend:
            value = _spend(value)
        return value, end

    def keep(name: str, value: float | None, end: str | None) -> float | None:
        if value is not None and end:
            period_ends[name] = end
        return value

    def _by_fiscal_year(tags: tuple[str, ...], *, flow: bool) -> dict[str, tuple[str, float]]:
        chosen: dict[str, tuple[str, float]] = {}
        for stamp, value in _merged_annual_points(gaap, tags, unit=money, flow=flow):
            chosen[stamp[:4]] = (stamp, value)
        return chosen

    # Each input already uses the newest candidate tag. FCF is then the newest
    # fiscal year that has all three inputs, so a leftover old tag cannot be
    # divided into a newer net-income year.
    latest_ocf, latest_ocf_end = take(_OCF, unit=money, flow=True)
    latest_capex, latest_capex_end = take(_CAPEX, unit=money, flow=True)
    latest_software, latest_software_end = take(_CAPEX_SOFTWARE, unit=money, flow=True)
    if latest_software_end and (not latest_capex_end or latest_software_end > latest_capex_end):
        latest_capex, latest_capex_end = latest_software, latest_software_end
    fleet_capex, fleet_end = take(
        ("PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease",),
        unit=money,
        flow=True,
    )
    if (
        fleet_capex is not None
        and fleet_end
        and latest_capex_end
        and fleet_end[:4] == latest_capex_end[:4]
        and latest_capex is not None
    ):
        latest_capex = abs(latest_capex) + abs(fleet_capex)
    elif fleet_capex is not None and fleet_end and (not latest_capex_end or fleet_end > latest_capex_end):
        latest_capex, latest_capex_end = fleet_capex, fleet_end
    if latest_capex is not None:
        latest_capex = abs(latest_capex)
    latest_sbc, latest_sbc_end = take(_SBC, unit=money, flow=True)
    if latest_sbc is not None:
        latest_sbc = abs(latest_sbc)
    ocf_years = _by_fiscal_year(_OCF, flow=True)
    capex_years = _by_fiscal_year(_CAPEX, flow=True)
    later_capex_years = _by_fiscal_year(_CAPEX_LATER, flow=True)
    software_capex_years = _by_fiscal_year(_CAPEX_SOFTWARE, flow=True)
    primary_capex_years = dict(capex_years)
    if capex_years and later_capex_years:
        last_capex_year = max(capex_years)
        for year, point in later_capex_years.items():
            if year > last_capex_year:
                capex_years[year] = point
    if software_capex_years:
        last_capex_year = max(capex_years) if capex_years else ""
        for year, point in software_capex_years.items():
            if year > last_capex_year:
                capex_years[year] = point
    fleet_years = _by_fiscal_year(
        ("PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease",),
        flow=True,
    )
    for year, point in fleet_years.items():
        current = capex_years.get(year)
        if current is None:
            capex_years[year] = point
        elif current[0][:4] == point[0][:4]:
            capex_years[year] = (max(current[0], point[0]), abs(current[1]) + abs(point[1]))
    sbc_years = _by_fiscal_year(_SBC, flow=True)
    revenue_years = _by_fiscal_year(_REVENUE, flow=True)
    acquisition_by_tag = {
        tag: _absolute_year_map(gaap, tag, money) for tag in _ROYALTY_ACQUISITION_CAPEX
    }
    royalty_margin = build_royalty_fcf_margin(
        ocf_years=ocf_years,
        sbc_years=sbc_years,
        revenue_years=revenue_years,
        capex_years=capex_years,
        primary_capex_years=primary_capex_years,
        acquisition_by_tag=acquisition_by_tag,
    )
    if royalty_margin.get("royalty_fcf_margin_period_end"):
        period_ends["royalty_fcf_margin_3y"] = royalty_margin["royalty_fcf_margin_period_end"]
    ni_years = _by_fiscal_year(_NET_INCOME, flow=True)
    shared_fcf_years = sorted(set(ocf_years) & set(capex_years) & set(sbc_years))
    ocf = capex = sbc = sbc_adjusted_fcf = None
    ocf_end = capex_end = sbc_end = None
    net_income, ni_end = take(_NET_INCOME, unit=money, flow=True)
    fcf_conversion = None
    fcf_conversion_years = 0
    if shared_fcf_years:
        year = shared_fcf_years[-1]
        ocf_end, ocf = ocf_years[year]
        capex_end, capex = capex_years[year]
        capex = abs(capex)
        sbc_end, sbc = sbc_years[year]
        sbc = abs(sbc)
        sbc_adjusted_fcf = ocf - capex - sbc
    # Conversion is the sum of aligned FCF over the sum of net income for up
    # to the last three fiscal years that have all four inputs. Fewer than
    # three aligned years still produce a ratio from the years that exist.
    # A year with zero net income is skipped. The displayed FCF stays the
    # latest year that has OCF, capex, and SBC.
    aligned_income_years = [
        year
        for year in shared_fcf_years
        if year in ni_years and ni_years[year][1] not in (None, 0)
    ]
    conversion_window = aligned_income_years[-3:]
    if conversion_window:
        fcf_sum = 0.0
        ni_sum = 0.0
        for year in conversion_window:
            fcf_sum += ocf_years[year][1] - abs(capex_years[year][1]) - abs(sbc_years[year][1])
            ni_sum += ni_years[year][1]
        if ni_sum != 0:
            fcf_conversion = fcf_sum / ni_sum
            fcf_conversion_years = len(conversion_window)
            period_ends["fcf_conversion"] = ni_years[conversion_window[-1]][0]
    ocf = keep("operating_cash_flow", ocf, ocf_end)
    capex = keep("capex", capex, capex_end)
    sbc = keep("stock_based_compensation", sbc, sbc_end)
    net_income = keep("net_income", net_income, ni_end)
    if sbc_adjusted_fcf is not None and ocf_end and capex_end and sbc_end:
        period_ends["sbc_adjusted_fcf"] = min(ocf_end, capex_end, sbc_end)
    if latest_ocf_end:
        period_ends["latest_operating_cash_flow"] = latest_ocf_end
    if latest_capex_end:
        period_ends["latest_capex"] = latest_capex_end
    if latest_sbc_end:
        period_ends["latest_sbc"] = latest_sbc_end
    if fcf_conversion is not None and "fcf_conversion" not in period_ends and ni_end:
        period_ends["fcf_conversion"] = ni_end

    operating_income, oi_end = take(_OP_INCOME, unit=money, flow=True)
    depreciation, da_end = take(_DA, unit=money, flow=True)
    pretax_for_ebit, pretax_for_ebit_end = _pretax_amount(gaap, money)
    interest_points = _interest_points(gaap, unit=money)
    interest_for_ebit = abs(interest_points[-1][1]) if interest_points else None
    interest_for_ebit_end = interest_points[-1][0] if interest_points else None
    gross_profit, gross_end = take(_GROSS_PROFIT, unit=money, flow=True)
    operating_expenses, opex_end = take(_OPERATING_EXPENSES, unit=money, flow=True)
    costs_and_expenses, costs_end = take(_COSTS_AND_EXPENSES, unit=money, flow=True)
    cost_of_revenue, cogs_end = take(_COST_OF_REVENUE, unit=money, flow=True)
    revenue_for_ebit, revenue_for_ebit_end = take(_REVENUE, unit=money, flow=True)
    tax_for_ebit, tax_for_ebit_end = take(_TAX, unit=money, flow=True)
    # GAAP EBIT when OperatingIncomeLoss is missing or older than the current
    # statement period. Order: pretax income + interest expense, then gross
    # profit minus operating expenses, then revenue minus costs and expenses.
    # The substitute is used only when its period is newer than the reported
    # operating income (Biogen's OperatingIncomeLoss stops in FY2021).
    ebit_fallback = False
    ebit_fallback_method = None
    current_ends = [end for end in (pretax_for_ebit_end, revenue_for_ebit_end, ni_end) if end]
    current_period = max(current_ends) if current_ends else None
    oi_is_stale = operating_income is None or (
        bool(oi_end) and bool(current_period) and oi_end < current_period
    )

    def _fallback_candidate(value: float | None, end: str | None) -> tuple[float, str] | None:
        if value is None or not end:
            return None
        if operating_income is not None and oi_end and end <= oi_end:
            return None
        return float(value), end

    if oi_is_stale:
        candidates: list[tuple[str, tuple[float, str] | None]] = []
        if pretax_for_ebit is not None and interest_for_ebit is not None:
            dated = [end for end in (pretax_for_ebit_end, interest_for_ebit_end) if end]
            if dated:
                candidates.append((
                    "pretax_plus_interest",
                    _fallback_candidate(
                        float(pretax_for_ebit) + float(interest_for_ebit),
                        min(dated),
                    ),
                ))
        if gross_profit is not None and operating_expenses is not None and opex_end and gross_end:
            candidates.append((
                "gross_profit_minus_operating_expenses",
                _fallback_candidate(float(gross_profit) - abs(float(operating_expenses)), min(gross_end, opex_end)),
            ))
        if revenue_for_ebit is not None and costs_and_expenses is not None and costs_end and revenue_for_ebit_end:
            candidates.append((
                "revenue_minus_costs_and_expenses",
                _fallback_candidate(
                    float(revenue_for_ebit) - abs(float(costs_and_expenses)),
                    min(revenue_for_ebit_end, costs_end),
                ),
            ))
        if (
            revenue_for_ebit is not None
            and cost_of_revenue is not None
            and cogs_end
            and revenue_for_ebit_end
            and operating_expenses is not None
            and opex_end
        ):
            candidates.append((
                "revenue_minus_cogs_and_operating_expenses",
                _fallback_candidate(
                    float(revenue_for_ebit) - abs(float(cost_of_revenue)) - abs(float(operating_expenses)),
                    min(revenue_for_ebit_end, cogs_end, opex_end),
                ),
            ))
        ni_for_ebit, ni_for_ebit_end = net_income, ni_end
        if (
            ni_for_ebit is not None
            and tax_for_ebit is not None
            and interest_for_ebit is not None
            and ni_for_ebit_end
            and tax_for_ebit_end
            and interest_for_ebit_end
            and interest_for_ebit_end[:4] >= ni_for_ebit_end[:4]
        ):
            candidates.append((
                "net_income_plus_tax_plus_interest",
                _fallback_candidate(
                    float(ni_for_ebit) + float(tax_for_ebit) + float(interest_for_ebit),
                    min(ni_for_ebit_end, tax_for_ebit_end, interest_for_ebit_end),
                ),
            ))
        ranked: list[tuple[str, float, str]] = []
        for method, chosen in candidates:
            if chosen is None:
                continue
            # Stale interest must not drag EBIT back to an old year
            # (PACCAR's InterestExpenseDebt stops in FY2011 while pretax is current).
            if method == "pretax_plus_interest" and (
                interest_for_ebit_end
                and pretax_for_ebit_end
                and interest_for_ebit_end < pretax_for_ebit_end
                and chosen[1] < pretax_for_ebit_end
            ):
                continue
            # Revenue minus total costs can go negative when the cost tag
            # includes interest and depreciation. A profitable filer does not
            # have negative EBIT from that identity.
            if (
                method.startswith("revenue_minus")
                and chosen[0] < 0
                and isinstance(net_income, (int, float))
                and net_income > 0
            ):
                continue
            ranked.append((method, chosen[0], chosen[1]))
        if ranked:
            newest = max(item[2] for item in ranked)
            preferred = [item for item in ranked if item[2] == newest]
            method, value, end = preferred[0]
            operating_income, oi_end = value, end
            ebit_fallback = True
            ebit_fallback_method = method
    operating_income = keep("operating_income", operating_income, oi_end)
    depreciation = keep("depreciation", depreciation, da_end)
    ebitda = None
    if operating_income is not None and depreciation is not None:
        ebitda = operating_income + abs(depreciation)
        _stamp(period_ends, "ebitda", oi_end, da_end)
        _stamp(period_ends, "depreciation", da_end)

    tax, _tax_end = take(_TAX, unit=money, flow=True)
    pretax, _pretax_end = _pretax_amount(gaap, money)
    if tax is not None and pretax not in (None, 0):
        tax_rate = min(max(tax / pretax, 0.0), 0.5)
    else:
        tax_rate = 0.21

    equity, equity_end = take(_EQUITY, unit=money, flow=False)
    cash, cash_end = take(_CASH, unit=money, flow=False)
    assets, assets_end = take(_ASSETS, unit=money, flow=False)
    equity = keep("equity", equity, equity_end)
    cash = keep("cash", cash, cash_end)
    assets = keep("assets", assets, assets_end)
    net_ppe, net_ppe_end = take(_PPE, unit=money, flow=False)
    current_assets, current_assets_end = take(_CURRENT_ASSETS, unit=money, flow=False)
    current_liabilities, current_liabilities_end = take(_CURRENT_LIABILITIES, unit=money, flow=False)
    current_portion, _current_portion_end = take(("LongTermDebtCurrent", "DebtCurrent"), unit=money, flow=False)
    borrowings, _borrowings_end = take(("ShortTermBorrowings", "OtherShortTermBorrowings"), unit=money, flow=False)
    lease_current, _lease_current_end = take(("FinanceLeaseLiabilityCurrent",), unit=money, flow=False)
    short_term_debt = sum(
        abs(float(part))
        for part in (current_portion, borrowings, lease_current)
        if isinstance(part, (int, float)) and not isinstance(part, bool)
    )
    if cash is None:
        cash = 0.0
    # Composite debt, ROIC, and the interest-rate check are applied once the
    # record exists. See apply_debt_policy.
    components = debt_components(gaap, money)

    goodwill, _gw_end = take(_GOODWILL, unit=money, flow=False)
    intangibles, _int_end = take(_INTANGIBLES, unit=money, flow=False)
    goodwill = goodwill or 0.0
    intangibles = intangibles or 0.0
    tangible_book = None
    if equity is not None:
        tangible_book = equity - goodwill - intangibles

    roe = net_income / equity if net_income is not None and equity not in (None, 0) else None
    rotce = (
        net_income / tangible_book
        if net_income is not None and tangible_book not in (None, 0)
        else None
    )
    if rotce is not None:
        _stamp(period_ends, "rotce", ni_end, equity_end)
    cet1, cet1_end = take(_CET1, unit="pure", flow=False)
    if cet1 is None:
        cet1, cet1_end = take(_CET1, unit="pure", flow=True)
    if cet1 is not None and cet1 > 1.5:
        cet1 = cet1 / 100.0
    cet1 = keep("cet1", cet1, cet1_end)

    from tradingagents.dataflows.share_basis import (
        adjust_series,
        adjust_share_count,
        market_cap_mismatch,
        normalize_splits,
        resolve_current_shares,
    )

    split_rows = normalize_splits(splits)
    shares, shares_end = take(_DILUTED_SHARES, unit="shares", flow=True)
    diluted_filed = None
    if shares_end:
        diluted_filed = _filed_by_end(gaap, _DILUTED_SHARES, unit="shares", flow=True).get(shares_end)
    from tradingagents.dataflows.share_basis import latest_cover_shares, scale_share_count

    cover_ref = latest_cover_shares(payload)
    share_reference = None
    if isinstance(provider_shares, (int, float)) and not isinstance(provider_shares, bool) and provider_shares > 0:
        share_reference = float(provider_shares)
    elif cover_ref and cover_ref.get("shares"):
        share_reference = float(cover_ref["shares"])
    elif (
        isinstance(provider_market_cap, (int, float))
        and prior_close not in (None, 0)
        and provider_market_cap
    ):
        share_reference = float(provider_market_cap) / float(prior_close)
    else:
        eps_guess, _eps_end = take(_EPS, unit=f"{money}/shares", flow=True)
        ni_guess, _ni_end = take(_NET_INCOME, unit=money, flow=True)
        if eps_guess not in (None, 0) and ni_guess not in (None, 0):
            share_reference = abs(float(ni_guess) / float(eps_guess))
    if shares is not None:
        shares = scale_share_count(float(shares), share_reference)
    shares = keep("diluted_shares", shares, shares_end)
    day = as_of
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day[:10])
        except ValueError:
            day = date.today()
    if day is None:
        day = date.today()
    share_basis = resolve_current_shares(
        payload,
        splits=split_rows,
        as_of=day,
        provider_shares=provider_shares,
        diluted_shares=shares,
        diluted_filed=diluted_filed,
        diluted_end=shares_end,
        filing_cover=filing_cover,
    )
    current_shares = share_basis.get("shares_outstanding")
    market_cap = None
    price_to_tangible_book = None
    fcf_yield = None
    mcap_shares = current_shares if current_shares not in (None, 0) else shares
    if prior_close is not None and mcap_shares not in (None, 0):
        market_cap = float(prior_close) * float(mcap_shares)
        if tangible_book not in (None, 0):
            price_to_tangible_book = market_cap / tangible_book
        if sbc_adjusted_fcf is not None and market_cap:
            fcf_yield = sbc_adjusted_fcf / market_cap
    mismatch = market_cap_mismatch(market_cap, provider_market_cap)
    if share_basis.get("cover_shares_stale") and not mismatch.get("market_cap_warning"):
        mismatch = dict(mismatch)
        mismatch["market_cap_warning"] = (
            "cover_shares_stale: latest dei:EntityCommonStockSharesOutstanding is not "
            "from a current filing; current shares fell back to "
            f"{share_basis.get('shares_outstanding_source')}."
        )

    eps_series, eps_filed = _latest_filed_points(gaap, _EPS, unit=f"{money}/shares", flow=True)
    if not eps_series:
        eps_series = _annual_points(gaap, _EPS, unit=f"{money}/shares", flow=True)
        eps_filed = _filed_by_end(gaap, _EPS, unit=f"{money}/shares", flow=True)
    if split_rows:
        eps_series = adjust_series(eps_series, splits=split_rows, filed_by_end=eps_filed)
    eps = eps_series[-1][1] if eps_series else None
    # Utilities gate: 3-year CAGR of diluted EPS, not a one-year change.
    eps_growth = _diluted_eps_growth(eps_series)
    ppe_series = _annual_points(gaap, _PPE, unit=money, flow=False)
    rate_base_growth = _cagr_3y(ppe_series)

    dividends, div_end = take(_DIVIDENDS, unit=money, flow=True, spend=True)
    dividends = keep("dividends_paid", dividends, div_end)
    revenue, revenue_end = take(_REVENUE, unit=money, flow=True)
    revenue = keep("revenue", revenue, revenue_end)
    sbc_adjusted_fcf_margin = None
    fcf_quality_basis = "fcf_conversion"
    low_earnings = isinstance(net_income, (int, float)) and (
        net_income <= 0
        or (
            isinstance(revenue, (int, float))
            and revenue > 0
            and net_income < LOW_EARNINGS_REVENUE_RATIO * revenue
        )
    )
    if low_earnings and sbc_adjusted_fcf is not None and isinstance(revenue, (int, float)) and revenue > 0:
        sbc_adjusted_fcf_margin = sbc_adjusted_fcf / revenue
        fcf_quality_basis = "sbc_adjusted_fcf_margin"
        fcf_conversion = None
        period_ends.pop("fcf_conversion", None)
        if period_ends.get("sbc_adjusted_fcf"):
            period_ends["sbc_adjusted_fcf_margin"] = period_ends["sbc_adjusted_fcf"]
    ocf_to_dividends = None
    if ocf is not None and dividends not in (None, 0):
        ocf_to_dividends = ocf / dividends
        _stamp(period_ends, "ocf_to_dividends", ocf_end, div_end)
    if ppe_series:
        period_ends["rate_base_growth"] = ppe_series[-1][0]
    if eps_series:
        period_ends["eps_growth"] = eps_series[-1][0]

    ni_by_end = _aligned(_annual_points(gaap, _NET_INCOME, unit=money, flow=True))
    da_by_end = _aligned(_annual_points(gaap, _DA, unit=money, flow=True))
    gain_by_end = _aligned(_annual_points(gaap, _GAINS, unit=money, flow=True))
    share_points, share_filed = _latest_filed_points(
        gaap, _DILUTED_SHARES, unit="shares", flow=True
    )
    if not share_points:
        share_points = _annual_points(gaap, _DILUTED_SHARES, unit="shares", flow=True)
        share_filed = _filed_by_end(gaap, _DILUTED_SHARES, unit="shares", flow=True)
    if share_reference and share_points:
        share_points = [
            (stamp, scale_share_count(value, share_reference) or value)
            for stamp, value in share_points
        ]
    if split_rows:
        share_points = adjust_series(
            share_points, splits=split_rows, filed_by_end=share_filed, share_count=True
        )
        if shares is not None:
            shares = adjust_share_count(shares, diluted_filed, shares_end, split_rows)
    share_by_end = _aligned(share_points)
    ffo_points: list[tuple[str, float]] = []
    ffo_share_points: list[tuple[str, float]] = []
    for stamp in sorted(set(ni_by_end) & set(da_by_end)):
        ffo_value = ni_by_end[stamp] + abs(da_by_end[stamp]) - gain_by_end.get(stamp, 0.0)
        ffo_points.append((stamp, ffo_value))
        share_count = share_by_end.get(stamp)
        if share_count not in (None, 0):
            ffo_share_points.append((stamp, ffo_value / share_count))
    ffo_proxy = ffo_points[-1][1] if ffo_points else None
    if ffo_points:
        period_ends["ffo_proxy"] = ffo_points[-1][0]
        period_ends["ffo_proxy_yield"] = ffo_points[-1][0]
    if ffo_share_points:
        period_ends["ffo_per_share_growth_3y"] = ffo_share_points[-1][0]
    ffo_per_share_growth_3y = _cagr_3y(ffo_share_points)
    ffo_proxy_yield = None
    if ffo_proxy is not None and market_cap not in (None, 0):
        ffo_proxy_yield = ffo_proxy / market_cap

    nii_points = _annual_points(gaap, _NII, unit=money, flow=True)
    asset_points = _annual_points(gaap, _ASSETS, unit=money, flow=False)
    loan_points = _annual_points(gaap, _LOANS, unit=money, flow=False)
    deposit_points = _annual_points(gaap, _DEPOSITS, unit=money, flow=False)
    nii_yoy = _yoy(nii_points)
    nii_3y_cagr = _cagr_3y(nii_points)
    nii_to_assets = None
    if nii_points and asset_points and asset_points[-1][1] not in (None, 0):
        nii_to_assets = nii_points[-1][1] / asset_points[-1][1]
    nii_declining = _two_year_decline(nii_points)
    loan_growth_yoy = _yoy(loan_points)
    deposit_growth_yoy = _yoy(deposit_points)

    debt_stock = _annual_points(
        gaap,
        (
            "DebtLongtermAndShorttermCombinedAmount",
            "LongTermDebtAndCapitalLeaseObligations",
            "LongTermDebtNoncurrent",
            "LongTermDebt",
        ),
        unit=money,
        flow=False,
    )
    prior_total_debt = debt_stock[-2][1] if len(debt_stock) >= 2 else None
    debt_current, _debt_current_end = _latest_value(
        gaap, ("LongTermDebtCurrent", "DebtCurrent"), unit=money, flow=False
    )
    debt_due_year2, _year2_end = _latest_value(
        gaap,
        ("LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo",),
        unit=money,
        flow=False,
    )
    if debt_due_year2 is None:
        debt_due_year2, _year2_end = _latest_value(
            gaap,
            ("LongTermDebtMaturitiesRepaymentsOfPrincipalInYearTwo",),
            unit=money,
            flow=True,
        )
    buybacks, _buyback_end = _latest_value(
        gaap,
        ("PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"),
        unit=money,
        flow=True,
    )
    share_buybacks = abs(buybacks) if buybacks is not None else None
    dps_tags = ("CommonStockDividendsPerShareCashPaid", "CommonStockDividendsPerShareDeclared")
    distribution_points, dps_filed = _latest_filed_points(
        gaap, dps_tags, unit=f"{money}/shares", flow=True
    )
    if not distribution_points:
        distribution_points = _annual_points(
            gaap, dps_tags, unit=f"{money}/shares", flow=True
        )
        dps_filed = _filed_by_end(gaap, dps_tags, unit=f"{money}/shares", flow=True)
    if split_rows:
        distribution_points = adjust_series(
            distribution_points, splits=split_rows, filed_by_end=dps_filed
        )
    distribution_per_unit_history = [
        {"year": int(stamp[:4]), "amount": amount}
        for stamp, amount in distribution_points
        if stamp[:4].isdigit()
    ]
    unit_points = _annual_points(
        gaap,
        (
            "CommonUnitsOutstanding",
            "LimitedPartnerUnitsOutstanding",
            "CommonLimitedPartnerUnitsOutstanding",
        ),
        unit="shares",
        flow=False,
    )
    unit_count_growth = _yoy(unit_points)
    ocf_years = _by_year(_annual_points(gaap, _OCF, unit=money, flow=True))
    capex_years = _by_year(_annual_points(gaap, _CAPEX, unit=money, flow=True), absolute=True)
    sbc_years = _by_year(_annual_points(gaap, _SBC, unit=money, flow=True), absolute=True)
    buyback_years = _by_year(
        _annual_points(
            gaap,
            ("PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"),
            unit=money,
            flow=True,
        ),
        absolute=True,
    )
    dividend_years = _by_year(_annual_points(gaap, _DIVIDENDS, unit=money, flow=True), absolute=True)
    fcf_years = sorted(set(ocf_years) & set(capex_years) & set(sbc_years))
    sbc_adjusted_fcf_3y = None
    shareholder_payouts_3y = None
    if len(fcf_years) >= 3:
        window = fcf_years[-3:]
        sbc_adjusted_fcf_3y = sum(
            ocf_years[year] - capex_years[year] - sbc_years[year] for year in window
        )
        shareholder_payouts_3y = sum(
            buyback_years.get(year, 0.0) + dividend_years.get(year, 0.0) for year in window
        )
    self_funding_2y = None
    funding_years = sorted(set(ocf_years) & set(capex_years))
    if len(funding_years) >= 2:
        window = funding_years[-2:]
        self_funding_2y = sum(
            ocf_years[year] - capex_years[year] - dividend_years.get(year, 0.0)
            for year in window
        ) / 2.0
    total_debt_3y_ago = None
    if debt_stock:
        try:
            target_year = str(int(debt_stock[-1][0][:4]) - 3)
        except ValueError:
            target_year = ""
        for stamp, value in debt_stock:
            if stamp[:4] == target_year:
                total_debt_3y_ago = value

    from tradingagents.research.sector_kpis import build_edgar_library

    edgar_library = build_edgar_library(gaap, money, splits=split_rows)

    sources: dict[str, str] = {}
    for key, value in (
        ("rate_base_growth", rate_base_growth),
        ("eps_growth", eps_growth),
        ("ebitda", ebitda),
        ("ffo_proxy", ffo_proxy),
        ("ffo_proxy_yield", ffo_proxy_yield),
        ("ffo_per_share_growth_3y", ffo_per_share_growth_3y),
        ("ocf_to_dividends", ocf_to_dividends),
        ("nii_to_assets", nii_to_assets),
    ):
        if value is not None:
            sources[key] = PROXY_SOURCE

    record = {
        "source": "sec_edgar_companyfacts",
        "currency": money,
        "operating_cash_flow": ocf,
        "capex": capex,
        "stock_based_compensation": sbc,
        "latest_operating_cash_flow": latest_ocf,
        "latest_capex": latest_capex,
        "latest_sbc": latest_sbc,
        "sbc_adjusted_fcf": sbc_adjusted_fcf,
        "fcf_conversion": fcf_conversion,
        "fcf_conversion_years": fcf_conversion_years,
        "royalty_fcf_margin_3y": royalty_margin.get("royalty_fcf_margin_3y"),
        "royalty_fcf_margin_years": royalty_margin.get("royalty_fcf_margin_years"),
        "royalty_fcf_sum_3y": royalty_margin.get("royalty_fcf_sum_3y"),
        "royalty_revenue_sum_3y": royalty_margin.get("royalty_revenue_sum_3y"),
        "royalty_capex_3y_avg": royalty_margin.get("royalty_capex_3y_avg"),
        "royalty_capex_sum_3y": royalty_margin.get("royalty_capex_sum_3y"),
        "royalty_capex_schedule": royalty_margin.get("royalty_capex_schedule"),
        "royalty_fcf_margin_basis": royalty_margin.get("royalty_fcf_margin_basis"),
        "annual_form": annual_filer_form(payload),
        "sbc_adjusted_fcf_margin": sbc_adjusted_fcf_margin,
        "fcf_quality_basis": fcf_quality_basis,
        "fcf_yield": fcf_yield,
        "net_income": net_income,
        "operating_income": operating_income,
        "ebit_fallback": ebit_fallback,
        "ebit_fallback_method": ebit_fallback_method,
        "ebitda": ebitda,
        "equity": equity,
        "tangible_book": tangible_book,
        "cash": cash,
        "net_ppe": net_ppe,
        "current_assets": current_assets,
        "current_liabilities": current_liabilities,
        "short_term_debt": short_term_debt or None,
        "assets": assets,
        "tax_rate": tax_rate,
        "debt_components": components,
        "diluted_shares": shares,
        "shares_outstanding": current_shares,
        "shares_outstanding_source": share_basis.get("shares_outstanding_source"),
        "shares_outstanding_end": share_basis.get("shares_outstanding_end"),
        "shares_outstanding_filed": share_basis.get("shares_outstanding_filed"),
        "shares_outstanding_classes": share_basis.get("shares_outstanding_classes"),
        "classes_summed": share_basis.get("classes_summed"),
        "cover_shares_stale": share_basis.get("cover_shares_stale"),
        "prior_close": prior_close,
        "market_cap": market_cap,
        "provider_market_cap": provider_market_cap,
        "market_cap_mismatch": mismatch.get("market_cap_mismatch"),
        "market_cap_mismatch_pct": mismatch.get("market_cap_mismatch_pct"),
        "market_cap_warning": mismatch.get("market_cap_warning"),
        "split_adjusted": bool(split_rows),
        "roe": roe,
        "rotce": rotce,
        "price_to_tangible_book": price_to_tangible_book,
        "eps": eps,
        "eps_growth": eps_growth,
        "rate_base_growth": rate_base_growth,
        "ocf_to_dividends": ocf_to_dividends,
        "dividends_paid": dividends,
        "revenue": revenue,
        "ffo_proxy": ffo_proxy,
        "ffo_proxy_yield": ffo_proxy_yield,
        "ffo_per_share_growth_3y": ffo_per_share_growth_3y,
        "sources": sources,
        "reit_affo_check": REIT_AFFO_CHECK if ffo_proxy is not None else None,
        "cet1": cet1,
        "nii_yoy": nii_yoy,
        "nii_3y_cagr": nii_3y_cagr,
        "nii_to_assets": nii_to_assets,
        "nii_declining": nii_declining,
        "loan_growth_yoy": loan_growth_yoy,
        "deposit_growth_yoy": deposit_growth_yoy,
        "prior_total_debt": prior_total_debt,
        "total_debt_3y_ago": total_debt_3y_ago,
        "sbc_adjusted_fcf_3y": sbc_adjusted_fcf_3y,
        "shareholder_payouts_3y": shareholder_payouts_3y,
        "self_funding_2y": self_funding_2y,
        "debt_current": debt_current,
        "debt_due_year2": debt_due_year2,
        "share_buybacks": share_buybacks,
        "distribution_per_unit_history": distribution_per_unit_history,
        "unit_count_growth": unit_count_growth,
        "period_ends": period_ends,
        "edgar_library": edgar_library,
    }
    cash_like, cash_like_end = cash_and_marketable_securities(payload)
    burn_ocf = latest_ocf if latest_ocf is not None else ocf
    burn_capex = latest_capex if latest_capex is not None else capex
    runway = compute_cash_runway(cash_like, burn_ocf, burn_capex)
    if runway is not None and cash_like_end:
        period_ends["cash_runway"] = cash_like_end
    lending = lending_balance_sheet(payload)
    record["cash_runway"] = runway
    record["cash_and_marketable_securities"] = cash_like
    record["deposit_liabilities"] = lending.get("deposits")
    record["loans_receivable"] = lending.get("loans")
    record["lending_balance_sheet"] = lending.get("lending_balance_sheet")
    record = apply_debt_policy(record, as_of)
    record["prior_net_debt_to_ebitda"] = _prior_net_debt_to_ebitda(gaap, money, record)
    return record


def _point_before(points: list[tuple[str, float]], current_end: str | None) -> tuple[str, float] | None:
    if not current_end:
        return points[-2] if len(points) >= 2 else None
    prior = [point for point in points if point[0] < current_end]
    return prior[-1] if prior else None


def _prior_net_debt_to_ebitda(gaap: dict, money: str, record: dict[str, Any]) -> float | None:
    """Prior fiscal year's ND/EBITDA from the same filing, or None if incomplete."""
    ends = record.get("period_ends") if isinstance(record.get("period_ends"), dict) else {}
    current_end = str(ends.get("net_debt_to_ebitda") or ends.get("ebitda") or ends.get("cash") or "")[:10] or None
    debt_points = _annual_points(
        gaap,
        (
            "DebtLongtermAndShorttermCombinedAmount",
            "LongTermDebtAndCapitalLeaseObligations",
            "LongTermDebtNoncurrent",
            "LongTermDebt",
        ),
        unit=money,
        flow=False,
    )
    cash_points = _annual_points(gaap, _CASH, unit=money, flow=False)
    oi_points = _annual_points(gaap, _OP_INCOME, unit=money, flow=True)
    da_points = _annual_points(gaap, _DA, unit=money, flow=True)
    prior_debt = record.get("prior_total_debt")
    if not isinstance(prior_debt, (int, float)) or isinstance(prior_debt, bool):
        found = _point_before(debt_points, current_end)
        prior_debt = found[1] if found else None
        prior_debt_end = found[0] if found else None
    else:
        prior_debt = float(prior_debt)
        found = _point_before(debt_points, current_end)
        prior_debt_end = found[0] if found else None
    prior_cash_point = _point_before(cash_points, current_end)
    prior_oi = _point_before(oi_points, current_end)
    if prior_debt is None or prior_oi is None:
        return None
    da_by_end = dict(da_points)
    prior_da = da_by_end.get(prior_oi[0])
    if prior_da is None:
        prior_da_point = _point_before(da_points, current_end)
        prior_da = prior_da_point[1] if prior_da_point else None
    if prior_da is None:
        return None
    ebitda = float(prior_oi[1]) + abs(float(prior_da))
    if not ebitda:
        return None
    cash = float(prior_cash_point[1]) if prior_cash_point else 0.0
    _ = prior_debt_end
    return (float(prior_debt) - cash) / ebitda


def _latest_instant_point(gaap: dict, tags: tuple[str, ...], money: str) -> tuple[str | None, str | None, float | None]:
    """Newest annual instant across ``tags``: (tag, period, value)."""
    best_end = ""
    best_tag: str | None = None
    best_val: float | None = None
    for tag in tags:
        points = _points_for_tag(gaap, tag, unit=money, flow=False)
        if not points:
            continue
        end, value = points[-1]
        if end > best_end:
            best_end = end
            best_tag = tag
            best_val = float(value)
    if best_tag is None:
        return None, None, None
    return best_tag, best_end, best_val


def _instant_on_period(gaap: dict, tags: tuple[str, ...], money: str, period: str | None) -> float | None:
    """Value of the first tag that reports ``period``.

    A stale prior-year balance is not reused. CPRT last tagged restricted
    cash in FY2022; subtracting that figure from FY2026 cash understated
    the bridge.
    """
    if period:
        for tag in tags:
            for end, value in _points_for_tag(gaap, tag, unit=money, flow=False):
                if end == period:
                    return float(value)
        return None
    _tag, _end, value = _latest_instant_point(gaap, tags, money)
    return value


def _restricted_cash_amount(gaap: dict, money: str, period: str | None) -> float:
    combined = _instant_on_period(gaap, _RESTRICTED_CASH, money, period)
    if combined is not None:
        return abs(float(combined))
    current = _instant_on_period(gaap, _RESTRICTED_CASH_CURRENT, money, period) or 0.0
    noncurrent = _instant_on_period(gaap, _RESTRICTED_CASH_NONCURRENT, money, period) or 0.0
    return abs(float(current)) + abs(float(noncurrent))


def _client_funds_cash_amount(gaap: dict, money: str, period: str | None) -> float:
    total = 0.0
    for tag in _CLIENT_FUNDS_CASH:
        value = None
        if period:
            for end, point in _points_for_tag(gaap, tag, unit=money, flow=False):
                if end == period:
                    value = float(point)
                    break
        if value is None:
            points = _points_for_tag(gaap, tag, unit=money, flow=False)
            if points and (period is None or points[-1][0][:4] == str(period)[:4]):
                value = float(points[-1][1])
        if value is not None:
            total += abs(value)
    return total


def _latest_instant_amount(gaap: dict, tags: tuple[str, ...], money: str) -> tuple[float | None, str | None]:
    _tag, end, value = _latest_instant_point(gaap, tags, money)
    if value is None:
        return None, None
    return abs(float(value)), end


def lending_balance_sheet(payload: dict | None) -> dict[str, Any]:
    """Deposit and loan stocks versus assets, for the v2 Phase 2 exclusion."""
    gaap = _gaap(payload or {})
    empty = {
        "deposits": None,
        "loans": None,
        "assets": None,
        "deposit_share": None,
        "loan_share": None,
        "lending_balance_sheet": False,
        "reason": "",
    }
    if not gaap:
        return empty
    money = _money_unit(gaap)
    assets, assets_end = _latest_instant_amount(gaap, _ASSETS, money)
    deposits, deposit_end = _latest_instant_amount(gaap, _DEPOSIT_LIABILITIES, money)
    combined, combined_end = _latest_instant_amount(
        gaap, ("Deposits", "DepositsLiabilities", "InterestBearingDepositLiabilities"), money
    )
    if combined is not None:
        deposits, deposit_end = combined, combined_end
    else:
        parts = []
        part_end = None
        for tag in (
            "InterestBearingDepositLiabilitiesDomestic",
            "InterestBearingDepositLiabilitiesForeign",
            "NoninterestBearingDepositLiabilitiesDomestic",
            "NoninterestBearingDepositLiabilitiesForeign",
            "NoninterestBearingDepositLiabilities",
            "CustomerDeposits",
            "CustomerDepositsCurrent",
        ):
            value, end = _latest_instant_amount(gaap, (tag,), money)
            if value is None or not end:
                continue
            if assets_end and end[:4] < assets_end[:4]:
                continue
            parts.append(value)
            part_end = end if part_end is None else max(part_end, end)
        if parts:
            deposits, deposit_end = sum(parts), part_end
    loans, loan_end = _latest_instant_amount(gaap, _LOAN_ASSETS, money)
    if deposits is not None and assets_end and deposit_end and deposit_end[:4] < assets_end[:4]:
        deposits = None
    if loans is not None and assets_end and loan_end and loan_end[:4] < assets_end[:4]:
        loans = None
    deposit_share = (deposits / assets) if deposits is not None and assets not in (None, 0) else None
    loan_share = (loans / assets) if loans is not None and assets not in (None, 0) else None
    lending = bool(
        (deposit_share is not None and deposit_share >= LENDING_ASSET_SHARE)
        or (loan_share is not None and loan_share >= LENDING_ASSET_SHARE)
    )
    reason = ""
    if lending and deposit_share is not None and deposit_share >= LENDING_ASSET_SHARE:
        reason = (
            f"deposit liabilities {deposit_share:.1%} of assets; "
            "lending balance sheet stays on v1 until Phase 2"
        )
    elif lending:
        reason = (
            f"loans receivable {loan_share:.1%} of assets; "
            "lending balance sheet stays on v1 until Phase 2"
        )
    return {
        "deposits": deposits,
        "loans": loans,
        "assets": assets,
        "deposit_share": deposit_share,
        "loan_share": loan_share,
        "lending_balance_sheet": lending,
        "reason": reason,
    }


def cash_and_marketable_securities(payload: dict | None) -> tuple[float | None, str | None]:
    """Unrestricted cash plus current marketable securities."""
    gaap = _gaap(payload or {})
    if not gaap:
        return None, None
    money = _money_unit(gaap)
    combined, combined_end = _latest_instant_amount(
        gaap, ("CashCashEquivalentsAndShortTermInvestments",), money
    )
    cash, cash_end = _latest_instant_amount(gaap, _CASH_UNRESTRICTED, money)
    if cash is None:
        cash, cash_end = _latest_instant_amount(gaap, _CASH, money)
    marketable = None
    marketable_end = None
    for tag in (
        "MarketableSecuritiesCurrent",
        "ShortTermInvestments",
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
        "AvailableForSaleSecuritiesCurrent",
    ):
        value, end = _latest_instant_amount(gaap, (tag,), money)
        if value is None:
            continue
        if marketable_end is None or (end and end > marketable_end):
            marketable, marketable_end = value, end
    if combined is not None and (
        cash is None or (combined_end and cash_end and combined_end[:4] >= cash_end[:4])
    ):
        return combined, combined_end
    total = 0.0
    found = False
    period = cash_end
    if cash is not None:
        total += cash
        found = True
    if marketable is not None and (
        cash_end is None or marketable_end is None or marketable_end[:4] >= cash_end[:4]
    ):
        total += marketable
        found = True
        if marketable_end and (period is None or marketable_end > period):
            period = marketable_end
    if not found:
        return None, combined_end or cash_end
    return total, period


def compute_cash_runway(
    cash_like: float | None,
    operating_cash_flow: float | None,
    capex: float | None,
) -> float | None:
    """Quarters of cash at the current burn. Cash-flow-positive names get 999."""
    if cash_like is None or operating_cash_flow is None:
        return None
    spend = abs(float(capex)) if capex is not None else 0.0
    burn = max(0.0, -(float(operating_cash_flow) - spend))
    if burn <= 0:
        return CASH_RUNWAY_POSITIVE_QUARTERS
    if cash_like < 0:
        return 0.0
    return 4.0 * float(cash_like) / burn


def resolve_unrestricted_cash(payload: dict) -> dict[str, Any]:
    """Corporate cash for the valuation v2 EV-to-equity bridge.

    Prefer an unrestricted cash tag for the latest balance-sheet date. Client
    funds, clearing deposits, settlement cash and restricted cash stay out.
    When only a restricted-inclusive tag is current, subtract restricted and
    client-fund cash and flag ``cash_basis_assumed``. The screen's ``cash``
    field is unchanged.
    """
    gaap = _gaap(payload)
    empty = {
        "cash": None,
        "period": None,
        "cash_tag": None,
        "cash_basis": "missing",
        "unrestricted_cash": None,
        "restricted_cash": 0.0,
        "client_funds_cash": 0.0,
        "combined_cash": None,
        "flags": [],
    }
    if not gaap:
        return empty
    money = _money_unit(gaap)
    u_tag, u_end, u_val = _latest_instant_point(gaap, _CASH_UNRESTRICTED, money)
    c_tag, c_end, c_val = _latest_instant_point(gaap, _CASH_RESTRICTED_INCLUSIVE, money)
    latest_end = max([end for end in (u_end, c_end) if end], default=None)
    flags: list[str] = []
    restricted = _restricted_cash_amount(gaap, money, latest_end)
    client_funds = _client_funds_cash_amount(gaap, money, latest_end)
    unrestricted_current = (
        u_val is not None
        and u_end is not None
        and (c_end is None or u_end[:4] >= c_end[:4])
    )
    if unrestricted_current:
        cash = max(0.0, float(u_val))
        basis = f"unrestricted tag {u_tag}"
        tag = u_tag
        period = u_end
        excluded = restricted + client_funds
        if excluded > 0 and excluded >= 0.01 * max(cash, 1.0):
            flags.append("client_funds_excluded")
    elif c_val is not None:
        cash = max(0.0, float(c_val) - restricted - client_funds)
        basis = (
            f"restricted-inclusive tag {c_tag} minus restricted cash "
            f"{restricted:.4g} minus client-fund cash {client_funds:.4g}"
        )
        tag = c_tag
        period = c_end
        flags.append("cash_basis_assumed")
        excluded = restricted + client_funds
        if excluded > 0 and excluded >= 0.01 * max(float(c_val), 1.0):
            flags.append("client_funds_excluded")
    elif u_val is not None:
        cash = max(0.0, float(u_val))
        basis = f"stale unrestricted tag {u_tag}"
        tag = u_tag
        period = u_end
        flags.append("cash_basis_assumed")
    else:
        return empty
    return {
        "cash": cash,
        "period": period,
        "cash_tag": tag,
        "cash_basis": basis,
        "unrestricted_cash": None if u_val is None else float(u_val),
        "restricted_cash": restricted,
        "client_funds_cash": client_funds,
        "combined_cash": None if c_val is None else float(c_val),
        "flags": flags,
    }


def acquisitions_by_year(payload: dict) -> dict[str, float]:
    """Cash spent on business acquisitions, one figure per fiscal year.

    ``PaymentsToAcquireBusinessesNetOfCashAcquired`` wins a year when present.
    Synonyms fill years the primary tag does not cover (ACN after FY2020).
    """
    gaap = _gaap(payload)
    if not gaap:
        return {}
    money = _money_unit(gaap)
    by_year: dict[str, float] = {}
    for tag in _ACQUISITIONS:
        for end, value in _merged_annual_points(gaap, (tag,), unit=money, flow=True):
            year = end[:4]
            if year not in by_year:
                by_year[year] = abs(float(value))
    return by_year


def depreciation_by_year(payload: dict) -> dict[str, float]:
    """Cash-flow D&A by fiscal year for the growth-capex split.

    Prefer a combined D&A tag. When a filer only tags depreciation (MSFT),
    add amortization of intangibles when that tag is present for the year.
    """
    gaap = _gaap(payload)
    if not gaap:
        return {}
    money = _money_unit(gaap)
    primary = {
        tag: _year_map_local(_merged_annual_points(gaap, (tag,), unit=money, flow=True))
        for tag in _DA_PRIMARY
    }
    depreciation = _year_map_local(
        _merged_annual_points(gaap, _DA_DEPRECIATION, unit=money, flow=True)
    )
    amortization = _year_map_local(
        _merged_annual_points(gaap, _DA_AMORTIZATION, unit=money, flow=True)
    )
    years = set(depreciation) | set(amortization)
    for series in primary.values():
        years.update(series)
    out: dict[str, float] = {}
    for year in years:
        chosen = None
        for tag in _DA_PRIMARY:
            if year in primary[tag]:
                chosen = abs(float(primary[tag][year]))
                break
        if chosen is None and year in depreciation:
            chosen = abs(float(depreciation[year]))
            if year in amortization:
                chosen += abs(float(amortization[year]))
        if chosen is not None and chosen > 0:
            out[year] = chosen
    return out


def _year_map_local(points: list[tuple[str, float]]) -> dict[str, float]:
    return {end[:4]: float(value) for end, value in points}


def _fetch_companyfacts_cik(cik: str) -> dict:
    padded = str(cik).zfill(10)
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{padded}.json"
    try:
        body = _get(url).json()
    except SECEdgarUnavailableError as exc:
        if "404" in str(exc):
            raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON) from exc
        raise
    if not isinstance(body, dict):
        raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON)
    return body


def annual_history_years(payload: dict | None) -> list[str]:
    """Distinct fiscal years with an annual revenue, operating cash flow, or asset print."""
    gaap = _gaap(payload or {})
    if not gaap:
        return []
    money = _money_unit(gaap)
    years: set[str] = set()
    for tags, flow in ((_REVENUE, True), (_OCF, True), (_ASSETS, False)):
        for end, _value in _merged_annual_points(gaap, tags, unit=money, flow=flow):
            years.add(end[:4])
    return sorted(years)


def companyfacts_are_sparse(payload: dict | None) -> bool:
    """True when a successor CIK has too little annual history to screen."""
    gaap = _gaap(payload or {})
    years = annual_history_years(payload)
    return (not gaap) or len(gaap) < 150 or len(years) < 3


def merge_companyfacts(successor: dict, predecessor: dict) -> dict:
    """Predecessor history plus any newer successor facts, tag by tag."""
    merged = {
        "cik": successor.get("cik") or predecessor.get("cik"),
        "entityName": successor.get("entityName") or predecessor.get("entityName"),
        "facts": {},
        "predecessor_cik": str(predecessor.get("cik") or ""),
        "successor_cik": str(successor.get("cik") or ""),
    }
    succ_facts = successor.get("facts") if isinstance(successor.get("facts"), dict) else {}
    pred_facts = predecessor.get("facts") if isinstance(predecessor.get("facts"), dict) else {}
    taxonomies = set(succ_facts) | set(pred_facts)
    for taxonomy in taxonomies:
        succ_tax = succ_facts.get(taxonomy) if isinstance(succ_facts.get(taxonomy), dict) else {}
        pred_tax = pred_facts.get(taxonomy) if isinstance(pred_facts.get(taxonomy), dict) else {}
        out_tax: dict = {}
        for tag in set(succ_tax) | set(pred_tax):
            succ_node = succ_tax.get(tag) if isinstance(succ_tax.get(tag), dict) else {}
            pred_node = pred_tax.get(tag) if isinstance(pred_tax.get(tag), dict) else {}
            succ_units = succ_node.get("units") if isinstance(succ_node.get("units"), dict) else {}
            pred_units = pred_node.get("units") if isinstance(pred_node.get("units"), dict) else {}
            units: dict = {}
            for unit in set(succ_units) | set(pred_units):
                rows = []
                for source in (pred_units.get(unit) or [], succ_units.get(unit) or []):
                    if isinstance(source, list):
                        rows.extend(row for row in source if isinstance(row, dict))
                units[unit] = rows
            node = dict(pred_node or succ_node)
            node["units"] = units
            out_tax[tag] = node
        merged["facts"][taxonomy] = out_tax
    return merged


_HOLDING_NAME_WORDS = {
    "holdings",
    "holding",
    "group",
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "company",
    "co",
    "ltd",
    "plc",
    "the",
    "lp",
}


def _company_name_key(name: str) -> str:
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name or ""))
    tokens = re.findall(r"[a-z0-9]+", spaced.casefold())
    kept = [token for token in tokens if token not in _HOLDING_NAME_WORDS]
    return "".join(kept)


def _search_company_ciks(query: str) -> list[tuple[str, str]]:
    """SEC company-search hits as ``(cik, title)``. Empty on any failure."""
    text = " ".join(str(query or "").split())
    if not text:
        return []
    from urllib.parse import quote

    url = (
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company="
        f"{quote(text)}&type=10-K&dateb=&owner=exclude&count=20&output=atom"
    )
    try:
        raw = _get(url).text
    except Exception:
        return []
    hits: list[tuple[str, str]] = []
    cik_match = re.search(r"<cik>(\d+)</cik>", raw, flags=re.IGNORECASE)
    name_match = re.search(r"<conformed-name>([^<]+)</conformed-name>", raw, flags=re.IGNORECASE)
    if cik_match:
        hits.append((cik_match.group(1).zfill(10), name_match.group(1) if name_match else ""))
        return hits
    for cik, title in re.findall(
        r"CIK=(\d+).*?<title[^>]*>([^<]+)</title>",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        hits.append((str(cik).zfill(10), title))
    return hits


def find_predecessor_cik(
    successor_cik: str,
    successor_name: str,
    *,
    search_hits: list[tuple[str, str]] | None = None,
) -> str | None:
    """Predecessor CIK whose name matches the successor after dropping Holdings."""
    succ = str(successor_cik).zfill(10)
    key = _company_name_key(successor_name)
    if not key:
        return None
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", successor_name or "")
    queries = [successor_name, spaced, " ".join(
        token for token in re.findall(r"[A-Za-z0-9]+", spaced) if token.casefold() not in _HOLDING_NAME_WORDS
    )]
    hits = list(search_hits) if search_hits is not None else []
    if search_hits is None:
        seen_q = set()
        for query in queries:
            folded = query.casefold().strip()
            if not folded or folded in seen_q:
                continue
            seen_q.add(folded)
            hits.extend(_search_company_ciks(query))
    candidates: list[str] = []
    for cik, title in hits:
        padded = str(cik).zfill(10)
        if padded == succ:
            continue
        title_key = _company_name_key(title) if title else ""
        if title_key and title_key != key and key not in title_key and title_key not in key:
            continue
        if padded not in candidates:
            candidates.append(padded)
    return candidates[0] if candidates else None


def fetch_companyfacts(ticker: str) -> dict:
    """GET companyfacts for one SEC ticker. Raises when the filer is absent.

    When the ticker map points at a sparse successor CIK after a holding-
    company reorganization, predecessor facts are merged in.
    """
    symbol = sec_lookup_symbol(ticker)
    if symbol is None:
        raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON)
    try:
        cik = _resolve_cik(symbol)
    except SECEdgarUnavailableError as exc:
        if "not found in SEC EDGAR" in str(exc):
            raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON) from exc
        raise
    body = _fetch_companyfacts_cik(cik)
    if not _gaap(body):
        raise SECEdgarUnavailableError(NO_FUNDAMENTALS_REASON)
    if not companyfacts_are_sparse(body):
        if _needs_instance_supplement(body):
            from tradingagents.dataflows.sec_xbrl_instance import supplement_from_latest_10k

            return supplement_from_latest_10k(ticker, body)
        return body
    try:
        from tradingagents.dataflows.sec_edgar import _get_submissions

        submissions = _get_submissions(cik)
        name = str(submissions.get("name") or body.get("entityName") or "")
    except Exception:
        name = str(body.get("entityName") or "")
    predecessor = find_predecessor_cik(cik, name)
    merged = body
    if predecessor:
        try:
            older = _fetch_companyfacts_cik(predecessor)
        except Exception:
            older = None
        if older is not None and len(annual_history_years(older)) > len(annual_history_years(body)):
            merged = merge_companyfacts(body, older)
    if _needs_instance_supplement(merged):
        from tradingagents.dataflows.sec_xbrl_instance import supplement_from_latest_10k

        return supplement_from_latest_10k(ticker, merged)
    return merged


def _needs_instance_supplement(payload: dict) -> bool:
    """True when a current statement year is missing capex, D&A, interest, debt, or SBC."""
    gaap = _gaap(payload)
    if not gaap:
        return False
    money = _money_unit(gaap)
    statement_ends = []
    for tags, flow in ((_REVENUE, True), (_OCF, True), (_ASSETS, False)):
        points = _winning_points(gaap, tags, unit=money, flow=flow)
        if points:
            statement_ends.append(points[-1][0])
    if not statement_ends:
        return True
    current = max(statement_ends)
    debt_tags = (
        _LONG_TERM_NONCURRENT
        + _LONG_TERM_FALLBACK
        + _NOTES_PAYABLE
        + _CONVERTIBLE_NONCURRENT
        + _COMBINED_DEBT
        + _DEBT_AND_CAPITAL_LEASE
    )
    debt_points = _winning_points(gaap, debt_tags, unit=money, flow=False)
    interest_points = _winning_points(gaap, _INTEREST, unit=money, flow=True)
    for tags, flow in (
        (_CAPEX + _CAPEX_SOFTWARE, True),
        (_DA, True),
        (_SBC, True),
    ):
        points = _winning_points(gaap, tags, unit=money, flow=flow)
        if not points or points[-1][0] < current:
            return True
    debt_current = bool(debt_points and debt_points[-1][0] >= current and debt_points[-1][1])
    interest_current = bool(interest_points and interest_points[-1][0] >= current)
    if debt_current and not interest_current:
        return True
    return bool(interest_current and not debt_current)
