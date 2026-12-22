"""Latest 10-K XBRL instance facts that companyfacts does not publish.

``data.sec.gov`` companyfacts keeps standard taxonomy tags and drops many
current cash-flow, debt, and depreciation lines once a filer moves the same
disclosure onto a successor standard tag or a company extension. The annual
instance still has those facts. This module reads the newest 10-K instance
and copies undimensioned annual amounts onto the matching screen tag.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from tradingagents.dataflows.sec_edgar import (
    SECEdgarUnavailableError,
    _get,
    _get_submissions,
    _resolve_cik,
    sec_user_agent,
)

# Local-name patterns, first match wins. Mapped onto the us-gaap tag the
# screen already reads. Order inside each group prefers the cash-flow total
# over a component, and a standard local name over a wider "and investments"
# line.
_CONCEPT_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        (
            r"^PaymentsToAcquirePropertyPlantAndEquipment$",
            r"^PaymentsToAcquireProductiveAssets$",
            r"^PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets$",
            r"^PaymentsToAcquirePropertyPlantEquipmentAndIntangibleAssets$",
            r"^PaymentsToAcquirePropertyAndEquipment$",
            r"^PaymentsForProceedsFromPropertyPlantAndEquipment$",
            r"^PaymentsToAcquirePropertyPlantAndEquipmentAndDevelopSoftware$",
            r"^PaymentsToAcquirePropertyPlantAndEquipmentAndOther$",
            r"^CapitalExpenditures$",
            r"^PaymentsForCapitalExpenditures$",
            r"^CapitalExpendituresAndInvestments$",
            r"^PaymentToAcquireProductiveAssetsAndInvestments$",
        ),
    ),
    (
        "PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease",
        (r"^PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease$",),
    ),
    (
        "PaymentsForSoftware",
        (r"^PaymentsForSoftware$", r"^PaymentsToDevelopSoftware$"),
    ),
    (
        "PaymentsToAcquireIntangibleAssets",
        (r"^PaymentsToAcquireIntangibleAssets$",),
    ),
    (
        "ShareBasedCompensation",
        (
            r"^ShareBasedCompensation$",
            r"^AllocatedShareBasedCompensationExpense$",
            r"^ShareBasedCompensationExpense$",
        ),
    ),
    (
        "DepreciationDepletionAndAmortization",
        (
            r"^DepreciationDepletionAndAmortization$",
            r"^DepreciationAndAmortization$",
            r"^DepreciationAmortizationAndAccretionNet$",
            r"^DepreciationAmortizationDecommissioningIncomeStatement$",
            r"^DepreciationAmortizationDecommissioning$",
            r"^OtherDepreciationAndAmortization$",
        ),
    ),
    (
        "InterestExpense",
        (
            r"^InterestExpense$",
            r"^InterestExpenseDebt$",
            r"^InterestAndDebtExpense$",
            r"^InterestExpenseNonoperating$",
            r"^InterestExpenseBorrowings$",
            r"^InterestPaidNetOfCapitalizedAmount$",
            r"^InterestCostsIncurred$",
        ),
    ),
    (
        "InterestPaidNet",
        (r"^InterestPaidNet$", r"^InterestPaid$"),
    ),
    (
        "LongTermDebtNoncurrent",
        (
            r"^LongTermDebtNoncurrent$",
            r"^UnsecuredLongTermDebt$",
            r"^ConvertibleDebtNoncurrent$",
        ),
    ),
    (
        "LongTermDebt",
        (r"^LongTermDebt$", r"^NotesPayable$"),
    ),
    (
        "LongTermDebtCurrent",
        (r"^LongTermDebtCurrent$", r"^UnsecuredDebtCurrent$", r"^DebtCurrent$"),
    ),
    (
        "LineOfCredit",
        (r"^LineOfCredit$", r"^LongTermLineOfCredit$"),
    ),
    (
        "LiabilityRelatedToSaleOfFutureRoyalties",
        (
            r"^LiabilityRelatedToSaleOfFutureRoyalties$",
            r"^RoyaltyAndDevelopmentFundingLiabilityNoncurrent$",
            r"^RoyaltyLiabilityNoncurrent$",
        ),
    ),
    (
        "RoyaltyLiabilityCurrent",
        (
            r"^RoyaltyAndDevelopmentFundingLiabilityCurrent$",
            r"^RoyaltyLiabilityCurrent$",
        ),
    ),
)

_FLOW_TARGETS = {
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquirePropertySubjectToOrAvailableForOperatingLease",
    "PaymentsForSoftware",
    "PaymentsToAcquireIntangibleAssets",
    "ShareBasedCompensation",
    "DepreciationDepletionAndAmortization",
    "InterestExpense",
    "InterestPaidNet",
}

_SKIP_LOCAL = re.compile(
    r"(TextBlock|Policy|Table|Axis|Domain|Member|Abstract|RollForward)",
    re.I,
)


def instance_cache_dir() -> Path:
    override = os.environ.get("SEC_INSTANCE_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "tradingagents" / "cache" / "sec_instances"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def _target_for(local: str) -> str | None:
    if _SKIP_LOCAL.search(local):
        return None
    for target, patterns in _CONCEPT_MAP:
        for pattern in patterns:
            if re.search(pattern, local):
                return target
    return None


def _context_periods(root: ElementTree.Element) -> dict[str, dict[str, str | bool]]:
    contexts: dict[str, dict[str, str | bool]] = {}
    for node in root.iter():
        if _local(node.tag) != "context":
            continue
        cid = node.attrib.get("id")
        if not cid:
            continue
        start = end = instant = ""
        dimensioned = False
        for child in node.iter():
            name = _local(child.tag)
            text = (child.text or "").strip()
            if name == "startDate":
                start = text[:10]
            elif name == "endDate":
                end = text[:10]
            elif name == "instant":
                instant = text[:10]
            elif name in {"explicitMember", "typedMember"}:
                dimension = child.attrib.get("dimension") or ""
                member = (child.text or "").strip()
                # A VIE breakout is not the consolidated total. The parent
                # excluding VIEs is the cash-flow statement line when the
                # filer tags that statement on the consolidation axis.
                if dimension.endswith("ConsolidatedEntitiesAxis") and member.endswith(
                    "ConsolidatedEntityExcludingVariableInterestEntitiesVIEMember"
                ):
                    continue
                dimensioned = True
        contexts[cid] = {
            "start": start,
            "end": end or instant,
            "instant": bool(instant) and not start,
            "dimensioned": dimensioned,
        }
    return contexts


def _numeric(text: str, scale: str | None, sign: str | None) -> float | None:
    raw = (text or "").strip().replace(",", "")
    if not raw or raw in {".", "-"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if scale not in (None, ""):
        try:
            value *= 10 ** int(scale)
        except ValueError:
            return None
    if sign == "-":
        value = -value
    return value


def parse_instance_facts(xml_text: str) -> dict[str, list[dict[str, Any]]]:
    """Undimensioned annual facts keyed by the screen's us-gaap tag."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return {}
    contexts = _context_periods(root)
    chosen: dict[tuple[str, str, bool], dict[str, Any]] = {}
    for node in root.iter():
        local = _local(node.tag)
        target = _target_for(local)
        if target is None:
            continue
        context = contexts.get(node.attrib.get("contextRef") or "")
        if not context or context["dimensioned"] or not context["end"]:
            continue
        instant = bool(context["instant"])
        if target in _FLOW_TARGETS and instant:
            continue
        if target not in _FLOW_TARGETS and not instant:
            continue
        if not instant:
            start = str(context["start"] or "")
            end = str(context["end"] or "")
            try:
                span = (date.fromisoformat(end) - date.fromisoformat(start)).days
            except ValueError:
                continue
            if not 300 <= span <= 380:
                continue
        value = _numeric(node.text or "", node.attrib.get("scale"), node.attrib.get("sign"))
        if value is None:
            continue
        end = str(context["end"])
        key = (target, end, instant)
        previous = chosen.get(key)
        # Prefer a standard local name when two concepts map to the same tag.
        standard = local == target or not local[:1].islower()
        if previous is not None and previous.get("standard") and not standard:
            continue
        chosen[key] = {
            "end": end,
            "start": None if instant else context["start"],
            "val": value,
            "local": local,
            "standard": standard or local == target,
        }
    grouped: dict[str, list[dict[str, Any]]] = {}
    for (target, _end, _instant), row in chosen.items():
        grouped.setdefault(target, []).append(row)
    for rows in grouped.values():
        rows.sort(key=lambda item: str(item["end"]))
    return grouped


def merge_instance_facts(
    payload: dict[str, Any],
    xml_text: str,
    *,
    form: str = "10-K",
    filed: str | None = None,
    fy: int | None = None,
) -> dict[str, Any]:
    """Copy newer instance facts onto companyfacts tags the screen already uses."""
    facts = payload.setdefault("facts", {})
    gaap = facts.setdefault("us-gaap", {})
    extracted = parse_instance_facts(xml_text)
    money_unit = "USD"
    for target, rows in extracted.items():
        # Do not open a shorter successor tag when companyfacts already has
        # the same latest year on a synonym the screen already reads.
        if target == "DepreciationDepletionAndAmortization" and target not in gaap:
            synonyms = (
                "DepreciationAndAmortization",
                "DepreciationAmortizationAndAccretionNet",
                "OtherDepreciationAndAmortization",
            )
            latest_instance = max((str(row["end"])[:10] for row in rows), default="")
            covered = False
            for synonym in synonyms:
                node_syn = gaap.get(synonym) or {}
                for unit_rows in (node_syn.get("units") or {}).values():
                    for item in unit_rows or []:
                        if str(item.get("form") or "") in {"10-K", "10-K/A"} and str(item.get("end") or "")[:10] >= latest_instance:
                            covered = True
            if covered:
                target = "DepreciationAndAmortization" if "DepreciationAndAmortization" in gaap else target
        node = gaap.setdefault(target, {"units": {}})
        units = node.setdefault("units", {})
        existing = list(units.get(money_unit) or [])
        have = {
            (str(item.get("end") or "")[:10], bool(item.get("start")))
            for item in existing
            if isinstance(item, dict)
        }
        for row in rows:
            instant = row.get("start") in (None, "")
            stamp = (str(row["end"])[:10], not instant)
            if stamp in have:
                continue
            item = {
                "end": str(row["end"])[:10],
                "val": row["val"],
                "form": form,
                "fp": "FY",
                "fy": fy or int(str(row["end"])[:4]),
                "instance_concept": row["local"],
            }
            if not instant:
                item["start"] = str(row["start"])[:10]
            if filed:
                item["filed"] = filed
            existing.append(item)
            have.add(stamp)
        units[money_unit] = existing
    # Current royalty funding is a second piece of the same liability.
    current_rows = extracted.get("RoyaltyLiabilityCurrent") or []
    if current_rows:
        node = gaap.setdefault("LiabilityRelatedToSaleOfFutureRoyalties", {"units": {}})
        units = node.setdefault("units", {})
        existing = list(units.get(money_unit) or [])
        by_end = {
            str(item.get("end") or "")[:10]: item
            for item in existing
            if isinstance(item, dict) and not item.get("start")
        }
        for row in current_rows:
            end = str(row["end"])[:10]
            prior = by_end.get(end)
            if prior is None:
                item = {
                    "end": end,
                    "val": row["val"],
                    "form": form,
                    "fp": "FY",
                    "fy": fy or int(end[:4]),
                    "instance_concept": row["local"],
                }
                if filed:
                    item["filed"] = filed
                existing.append(item)
                by_end[end] = item
            else:
                prior["val"] = float(prior.get("val") or 0.0) + float(row["val"])
        units[money_unit] = existing
    payload["instance_supplemented"] = True
    return payload


def _latest_10k(cik: str) -> tuple[str, str, str] | None:
    submissions = _get_submissions(cik)
    recent = (submissions.get("filings") or {}).get("recent") or {}
    for form, accession, filed, report in zip(
        recent.get("form") or [],
        recent.get("accessionNumber") or [],
        recent.get("filingDate") or [],
        recent.get("reportDate") or [],
        strict=False,
    ):
        if form == "10-K":
            return str(accession), str(filed), str(report)
    return None


def fetch_latest_10k_instance(ticker: str) -> tuple[str, str, str] | None:
    """Return ``(xml, filed, report_date)`` for the newest 10-K, using a disk cache."""
    symbol = (ticker or "").strip().upper()
    cik = _resolve_cik(symbol)
    latest = _latest_10k(cik)
    if latest is None:
        return None
    accession, filed, report = latest
    cache = instance_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{symbol}_{accession.replace('-', '')}.xml"
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace"), filed, report
    nodash = accession.replace("-", "")
    index_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{nodash}/index.json"
    index = _get(index_url).json()
    names = [item.get("name") for item in (index.get("directory") or {}).get("item") or []]
    xml_name = next((name for name in names if str(name).endswith("_htm.xml")), None)
    if not xml_name:
        return None
    import requests

    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{nodash}/{xml_name}"
    response = requests.get(
        url,
        headers={"User-Agent": sec_user_agent(), "Accept": "application/xml"},
        timeout=60,
    )
    if response.status_code >= 400:
        raise SECEdgarUnavailableError(f"SEC EDGAR HTTP error {response.status_code} for {url}")
    path.write_text(response.text, encoding="utf-8")
    meta = cache / f"{symbol}_{nodash}.json"
    meta.write_text(json.dumps({"filed": filed, "report": report, "accession": accession}))
    return response.text, filed, report


def supplement_from_latest_10k(ticker: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Fill companyfacts holes from the newest 10-K instance. Network errors leave the payload unchanged."""
    try:
        fetched = fetch_latest_10k_instance(ticker)
    except Exception:
        return payload
    if not fetched:
        return payload
    xml_text, filed, report = fetched
    fy = None
    try:
        fy = int(str(report)[:4])
    except ValueError:
        fy = None
    return merge_instance_facts(payload, xml_text, filed=filed, fy=fy)
