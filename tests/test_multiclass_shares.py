"""Multi-class cover shares: 1:1 sums and BRK.B economic weighting."""

from __future__ import annotations

import pytest

from tradingagents.dataflows.sec_companyfacts import parse_companyfacts
from tradingagents.dataflows.share_basis import (
    class_economic_weight,
    parse_filing_cover_shares,
    resolve_current_shares,
    scale_share_count,
)


def _context(cid: str, instant: str, member: str | None) -> str:
    dimension = ""
    if member:
        dimension = (
            "<xbrli:scenario>"
            f'<xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">{member}</xbrldi:explicitMember>'
            "</xbrli:scenario>"
        )
    return (
        f'<xbrli:context id="{cid}">'
        "<xbrli:entity><xbrli:identifier>0000000000</xbrli:identifier></xbrli:entity>"
        f"<xbrli:period><xbrli:instant>{instant}</xbrli:instant></xbrli:period>"
        f"{dimension}</xbrli:context>"
    )


def _fact(cid: str, value: str, *, scale: str | None = None) -> str:
    scale_attr = f' scale="{scale}"' if scale is not None else ""
    return (
        f'<ix:nonFraction unitRef="shares" contextRef="{cid}" decimals="INF" '
        f'name="dei:EntityCommonStockSharesOutstanding" format="ixt:num-dot-decimal"{scale_attr}>'
        f"{value}</ix:nonFraction>"
    )


def _cover_html(contexts: list[str], facts: list[str]) -> str:
    return "<html><body>" + "".join(contexts) + "".join(facts) + "</body></html>"


@pytest.mark.unit
def test_one_to_one_multiclass_cover_sums_every_class():
    html = _cover_html(
        [
            _context("c-a", "2026-10-16", "us-gaap:CommonClassAMember"),
            _context("c-b", "2026-10-16", "us-gaap:CommonClassBMember"),
        ],
        [_fact("c-a", "2,214,472,367"), _fact("c-b", "341,768,886")],
    )
    parsed = parse_filing_cover_shares(html, ticker="META")
    assert parsed["shares"] == pytest.approx(2_556_241_253)
    assert {row["class"] for row in parsed["classes"]} == {"A", "B"}
    assert class_economic_weight("META", "A") == 1.0
    assert class_economic_weight("COKE", "B") == 1.0
    assert class_economic_weight("GOOGL", "C") == 1.0
    assert class_economic_weight("NKE", "B") == 1.0


@pytest.mark.unit
def test_googl_scale_millions_are_expanded_before_summing():
    html = _cover_html(
        [
            _context("c-a", "2026-10-21", "us-gaap:CommonClassAMember"),
            _context("c-b", "2026-10-21", "us-gaap:CommonClassBMember"),
            _context("c-c", "2026-10-21", "goog:CapitalClassCMember"),
        ],
        [
            _fact("c-a", "5,888", scale="6"),
            _fact("c-b", "827", scale="6"),
            _fact("c-c", "5,579", scale="6"),
        ],
    )
    parsed = parse_filing_cover_shares(html, ticker="GOOGL")
    assert parsed["shares"] == pytest.approx(12_294_000_000)
    assert [row["class"] for row in parsed["classes"]] == ["A", "B", "C"]


@pytest.mark.unit
def test_brk_b_weights_class_a_at_1500_class_b_shares():
    html = _cover_html(
        [
            _context("c-a", "2026-10-28", "us-gaap:CommonClassAMember"),
            _context("c-b", "2026-10-28", "us-gaap:CommonClassBMember"),
        ],
        [_fact("c-a", "480,476"), _fact("c-b", "1,403,805,594")],
    )
    parsed = parse_filing_cover_shares(html, ticker="BRK.B")
    expected = 480_476 * 1500 + 1_403_805_594
    assert parsed["shares"] == pytest.approx(expected)
    assert class_economic_weight("BRK.B", "A") == 1500.0
    assert class_economic_weight("BRK-B", "B") == 1.0
    # A raw sum of the two classes is far below the Class B equivalent count.
    assert expected > (480_476 + 1_403_805_594) * 1.4


@pytest.mark.unit
def test_filing_cover_beats_stale_companyfacts_dei():
    html = _cover_html(
        [
            _context("c-1", "2026-10-23", "coke:CommonClassUndefinedMember"),
            _context("c-2", "2026-10-23", "us-gaap:CommonClassBMember"),
        ],
        [_fact("c-1", "56,517,334"), _fact("c-2", "10,046,960")],
    )
    cover = parse_filing_cover_shares(html, ticker="COKE")
    cover["filed"] = "2026-11-04"
    stale_facts = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "end": "2016-03-04",
                                "val": 7_141_447,
                                "form": "10-K",
                                "filed": "2016-03-18",
                            }
                        ]
                    }
                }
            },
            "us-gaap": {},
        }
    }
    resolved = resolve_current_shares(
        stale_facts,
        as_of="2026-12-18",
        filing_cover=cover,
        provider_shares=56_517_334,
    )
    assert resolved["shares_outstanding"] == pytest.approx(66_564_294)
    assert resolved["shares_outstanding_source"] == "filing_dei:EntityCommonStockSharesOutstanding"
    assert resolved["cover_shares_stale"] is False


@pytest.mark.unit
def test_parse_companyfacts_uses_injected_multiclass_cover_for_market_cap():
    payload = {
        "facts": {
            "us-gaap": {
                "NetCashProvidedByUsedInOperatingActivities": {
                    "units": {"USD": [{"end": "2025-12-31", "start": "2025-01-01", "val": 100.0, "form": "10-K", "filed": "2026-02-18"}]}
                },
                "PaymentsToAcquirePropertyPlantAndEquipment": {
                    "units": {"USD": [{"end": "2025-12-31", "start": "2025-01-01", "val": 30.0, "form": "10-K", "filed": "2026-02-18"}]}
                },
                "ShareBasedCompensation": {
                    "units": {"USD": [{"end": "2025-12-31", "start": "2025-01-01", "val": 10.0, "form": "10-K", "filed": "2026-02-18"}]}
                },
                "NetIncomeLoss": {
                    "units": {"USD": [{"end": "2025-12-31", "start": "2025-01-01", "val": 50.0, "form": "10-K", "filed": "2026-02-18"}]}
                },
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {"shares": [{"end": "2025-12-31", "start": "2025-01-01", "val": 10.0, "form": "10-K", "filed": "2026-02-18"}]}
                },
            }
        }
    }
    cover = {
        "shares": 66_564_294.0,
        "end": "2026-10-23",
        "filed": "2026-11-04",
        "form": "10-Q",
        "source": "filing_dei:EntityCommonStockSharesOutstanding",
        "classes_summed": "B:10046960+common:56517334",
        "classes": [],
    }
    price = 223.96
    record = parse_companyfacts(
        payload,
        prior_close=price,
        as_of="2026-12-18",
        filing_cover=cover,
        provider_market_cap=price * 66_564_294,
    )
    assert record["shares_outstanding"] == pytest.approx(66_564_294)
    assert record["market_cap"] == pytest.approx(price * 66_564_294)
    assert record["market_cap_mismatch"] is False


def _legal_entity_context(cid: str, instant: str, member: str) -> str:
    return (
        f'<xbrli:context id="{cid}">'
        "<xbrli:entity><xbrli:identifier>0000000000</xbrli:identifier></xbrli:entity>"
        f"<xbrli:period><xbrli:instant>{instant}</xbrli:instant></xbrli:period>"
        "<xbrli:scenario>"
        f'<xbrldi:explicitMember dimension="dei:LegalEntityAxis">{member}</xbrldi:explicitMember>'
        "</xbrli:scenario>"
        "</xbrli:context>"
    )


@pytest.mark.unit
def test_subsidiary_cover_print_does_not_replace_parent_shares():
    html = _cover_html(
        [
            (
                '<xbrli:context id="parent">'
                "<xbrli:entity><xbrli:identifier>0000000000</xbrli:identifier></xbrli:entity>"
                "<xbrli:period><xbrli:instant>2026-10-16</xbrli:instant></xbrli:period>"
                "</xbrli:context>"
            ),
            _legal_entity_context("sub", "2026-10-16", "aal:AmericanAirlinesIncMember"),
        ],
        [_fact("parent", "662,618,434"), _fact("sub", "1,000")],
    )
    parsed = parse_filing_cover_shares(html, ticker="AAL")
    assert parsed["shares"] == pytest.approx(662_618_434)


@pytest.mark.unit
def test_diluted_shares_reported_in_millions_are_scaled():
    assert scale_share_count(716.4, 705_784_744) == pytest.approx(716_400_000)
    payload = {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [{
                        "end": "2026-09-30",
                        "val": 705_784_744,
                        "form": "10-Q",
                        "filed": "2026-11-06",
                    }]}
                }
            },
            "us-gaap": {
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {"shares": [{
                        "end": "2025-12-31",
                        "start": "2025-01-01",
                        "val": 716.4,
                        "form": "10-K",
                        "filed": "2026-02-24",
                    }]}
                },
                "NetIncomeLoss": {
                    "units": {"USD": [{
                        "end": "2025-12-31",
                        "start": "2025-01-01",
                        "val": 8_563_000_000,
                        "form": "10-K",
                        "filed": "2026-02-24",
                    }]}
                },
                "EarningsPerShareDiluted": {
                    "units": {"USD/shares": [{
                        "end": "2025-12-31",
                        "start": "2025-01-01",
                        "val": 11.95,
                        "form": "10-K",
                        "filed": "2026-02-24",
                    }]}
                },
            },
        }
    }
    record = parse_companyfacts(payload, as_of="2026-12-21", prior_close=280.0)
    assert record["diluted_shares"] == pytest.approx(716_400_000)
    assert record["shares_outstanding"] == pytest.approx(705_784_744)
