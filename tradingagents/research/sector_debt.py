"""Config-driven sector debt rules for the research screen.

Thresholds, sector policies, and dated zero-debt allowlists live in
``config/sector_debt_rules.yaml``. Tech may carry zero debt. Everywhere
else a missing debt tag is a data gap unless the filing reports zero or
the name is on a dated allowlist.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

_RULES_PATH = Path(__file__).resolve().parents[2] / "config" / "sector_debt_rules.yaml"


@lru_cache(maxsize=1)
def load_sector_debt_rules(path: str | None = None) -> dict[str, Any]:
    rules_path = Path(path) if path else _RULES_PATH
    with rules_path.open(encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{rules_path} must be a mapping")
    return loaded


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _subtract_months(day: date, months: int) -> date:
    year, month = day.year, day.month - months
    while month <= 0:
        month += 12
        year -= 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def debt_free_entry(
    ticker: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Active debt-free allowlist row. ``verified: pending`` is not active."""
    rules = rules if rules is not None else load_sector_debt_rules()
    block = rules.get("debt_free_allowlist") or {}
    entry = block.get((ticker or "").strip().upper())
    if not isinstance(entry, dict):
        return None
    verified = entry.get("verified")
    if verified is None or str(verified).strip().lower() == "pending":
        return None
    try:
        datetime.strptime(str(verified)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    return entry


def _windowed_amount(component: dict | None, cutoff: date) -> float | None:
    if not isinstance(component, dict):
        return None
    value = component.get("value")
    period = component.get("period")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not period:
        return None
    try:
        current = date.fromisoformat(str(period)[:10]) >= cutoff
    except ValueError:
        return None
    if not current:
        return None
    return abs(float(value))


def _lease_stock(components: dict, cutoff: date, prefix: str) -> float:
    total = _windowed_amount(components.get(prefix), cutoff)
    if total is not None:
        return total
    noncurrent = _windowed_amount(components.get(f"{prefix}_noncurrent"), cutoff)
    current = _windowed_amount(components.get(f"{prefix}_current"), cutoff)
    if noncurrent is None and current is None:
        return 0.0
    return (noncurrent or 0.0) + (current or 0.0)


def apply_manual_debt_override(
    raw: dict, ticker: str, as_of: date, rules: dict[str, Any] | None = None
) -> dict:
    """Replace a missing XBRL debt stock with a filing-sourced amount.

    The override is recorded on the row (amount, source, verified date) and
    clears a stale-tag review so the name is screened on that debt.
    """
    rules = rules if rules is not None else load_sector_debt_rules()
    entry = (rules.get("manual_debt_override") or {}).get((ticker or "").strip().upper())
    if not isinstance(entry, dict) or not isinstance(raw, dict) or raw.get("unavailable"):
        return raw
    amount = entry.get("total_debt")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return raw
    updated = dict(raw)
    total = float(amount)
    updated["manual_debt_override"] = True
    updated["manual_debt_amount"] = total
    updated["manual_debt_source"] = entry.get("source")
    updated["manual_debt_verified"] = entry.get("verified")
    updated["funded_debt"] = total
    updated["financial_debt"] = total
    updated["total_debt"] = total
    updated["debt"] = total
    updated["debt_line_discontinued"] = False
    updated["debt_tag_partial"] = False
    updated["debt_unresolved"] = False
    cash = updated.get("cash")
    cash_value = float(cash) if isinstance(cash, (int, float)) and not isinstance(cash, bool) else 0.0
    updated["net_debt"] = total - cash_value
    ebitda = updated.get("ebitda")
    if isinstance(ebitda, (int, float)) and not isinstance(ebitda, bool) and ebitda:
        updated["net_debt_to_ebitda"] = updated["net_debt"] / float(ebitda)
    else:
        updated["net_debt_to_ebitda"] = None
    equity = updated.get("equity")
    operating_income = updated.get("operating_income")
    tax_rate = updated.get("tax_rate")
    if not isinstance(tax_rate, (int, float)) or isinstance(tax_rate, bool):
        tax_rate = 0.21
    if (
        isinstance(operating_income, (int, float))
        and not isinstance(operating_income, bool)
        and isinstance(equity, (int, float))
        and not isinstance(equity, bool)
    ):
        invested = float(equity) + total - cash_value
        updated["invested_capital"] = invested or None
        updated["roic"] = (
            (float(operating_income) * (1.0 - float(tax_rate))) / invested if invested else None
        )
    ends = dict(updated.get("period_ends") or {})
    stamp = str(entry.get("verified") or as_of.isoformat())[:10]
    for key in ("debt", "total_debt", "net_debt", "net_debt_to_ebitda", "roic"):
        ends[key] = stamp
    updated["period_ends"] = ends
    from tradingagents.dataflows.sec_companyfacts import _apply_operating_capital_roic

    return _apply_operating_capital_roic(updated)


def apply_debt_free_allowlist(raw: dict, ticker: str, as_of: date, rules: dict[str, Any] | None = None) -> dict:
    """Zero funded debt for a verified debt-free name.

    ``finance_leases_only`` keeps the finance-lease liability.
    ``lease_adjusted_still_applies`` also keeps operating leases in leverage.
    A pending entry is left unchanged, so the name stays in review.
    """
    entry = debt_free_entry(ticker, rules)
    if entry is None or not isinstance(raw, dict) or raw.get("unavailable"):
        return raw
    note = str(entry.get("note") or "")
    components = raw.get("debt_components") if isinstance(raw.get("debt_components"), dict) else {}
    cutoff = _subtract_months(as_of, 18)
    finance = _lease_stock(components, cutoff, "finance_lease")
    operating = _lease_stock(components, cutoff, "operating_lease") if note == "lease_adjusted_still_applies" else 0.0
    if note == "finance_leases_only":
        total = finance
    elif note == "lease_adjusted_still_applies":
        total = finance + operating
    else:
        total = 0.0
    updated = dict(raw)
    updated["debt_free_allowlisted"] = True
    updated["debt_free_basis"] = entry.get("basis")
    updated["debt_free_note"] = note or None
    updated["funded_debt"] = 0.0
    updated["financial_debt"] = 0.0
    updated["total_debt"] = total
    updated["debt"] = total
    updated["debt_line_discontinued"] = False
    updated["debt_tag_partial"] = False
    updated["debt_unresolved"] = False
    updated["low_implied_rate"] = False
    updated["debt_assumed_zero"] = False
    if note == "lease_adjusted_still_applies":
        updated["include_operating_leases"] = True
        updated["operating_leases_included_in_debt"] = operating > 0
        updated["operating_lease_liability"] = operating or None
    if note == "finance_leases_only":
        updated["finance_leases_in_debt"] = finance
    cash = updated.get("cash")
    cash_value = float(cash) if isinstance(cash, (int, float)) and not isinstance(cash, bool) else 0.0
    updated["net_debt"] = float(total) - cash_value
    ebitda = updated.get("ebitda")
    if isinstance(ebitda, (int, float)) and not isinstance(ebitda, bool) and ebitda:
        updated["net_debt_to_ebitda"] = updated["net_debt"] / float(ebitda)
    equity = updated.get("equity")
    operating_income = updated.get("operating_income")
    tax_rate = updated.get("tax_rate")
    if not isinstance(tax_rate, (int, float)) or isinstance(tax_rate, bool):
        tax_rate = 0.21
    if (
        isinstance(operating_income, (int, float))
        and not isinstance(operating_income, bool)
        and isinstance(equity, (int, float))
        and not isinstance(equity, bool)
    ):
        invested = float(equity) + float(total) - cash_value
        updated["invested_capital"] = invested or None
        if invested:
            updated["roic"] = (float(operating_income) * (1.0 - float(tax_rate))) / invested
    ends = dict(updated.get("period_ends") or {})
    stamp = ends.get("ebitda") or ends.get("cash") or ends.get("equity") or as_of.isoformat()
    for key in ("debt", "total_debt", "net_debt", "net_debt_to_ebitda"):
        ends[key] = stamp
    updated["period_ends"] = ends
    from tradingagents.dataflows.sec_companyfacts import _apply_operating_capital_roic

    return _apply_operating_capital_roic(updated)


def _allowlisted(entry: dict[str, Any] | None, as_of: date) -> bool:
    if not isinstance(entry, dict):
        return False
    raw = entry.get("reverify_by") or entry.get("verified_date")
    if not raw:
        return True
    try:
        deadline = datetime.strptime(str(raw)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    return as_of <= deadline


def _in(name: str, values: list | None) -> bool:
    return name in {str(item) for item in values or []}


def classify_debt_policy(
    ticker: str,
    tab: str,
    cluster: str,
    basket: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the debt policy for one universe name, or None when unknown."""
    rules = rules if rules is not None else load_sector_debt_rules()
    symbol = (ticker or "").strip().upper()
    tab_name = (tab or "").strip()
    cluster_name = (cluster or "").strip()
    basket_name = str(basket or "").strip()
    if not symbol and not tab_name:
        return None

    biotech = rules.get("basket2_biotech") or {}
    if basket_name == "2" and (
        tab_name == "Catalysts" or _in(cluster_name, biotech.get("clusters"))
    ):
        return {"kind": "basket2_biotech", "debt_check": False, "zero_debt_allowed": True}

    payments = rules.get("payments") or {}
    reclass = rules.get("financials_reclass") or {}
    reclassified = _in(symbol, reclass.get("tickers"))
    if not reclassified and (_in(symbol, payments.get("tickers")) or cluster_name == "Payments"):
        return {
            "kind": "payments",
            "debt_check": True,
            "zero_debt_allowed": False,
            "max_nd_ebitda": float(payments.get("max_nd_ebitda", 3.0)),
            "interest_coverage": False,
        }

    exchanges = rules.get("exchanges_data") or {}
    if _in(symbol, exchanges.get("tickers")):
        return {
            "kind": "exchanges_data",
            "debt_check": True,
            "zero_debt_allowed": False,
            "max_nd_ebitda": float(exchanges.get("max_nd_ebitda", 3.0)),
            "review_max_nd_ebitda": float(exchanges.get("review_max_nd_ebitda", 3.5)),
            "interest_coverage": False,
        }

    lp = rules.get("midstream_lp") or {}
    if _in(symbol, lp.get("tickers")):
        return {
            "kind": "midstream_lp",
            "ticker": symbol,
            "debt_check": True,
            "zero_debt_allowed": False,
            "max_nd_ebitda": float(lp.get("max_nd_ebitda", 4.0)),
            "max_unit_count_growth": float(lp.get("max_unit_count_growth", 0.02)),
            "min_self_funding": float(lp.get("min_self_funding", 0.0)),
            "min_dcf_coverage": float(lp.get("min_dcf_coverage", 1.2)),
            "account_suitability": str(lp.get("account_suitability", "taxable_only")),
            "account_suitability_reason": str(lp.get("account_suitability_reason", "K-1 / UBTI")),
            "memo_required_fields": [str(item) for item in (lp.get("memo_required_fields") or [])],
            "valuation_metrics": [
                str(item) for item in (lp.get("valuation_metrics") or ["distribution_yield", "dcf_yield", "ev_to_ebitda"])
            ],
            "distribution_cut_years": int(lp.get("distribution_cut_years", 10)),
        }

    ccorp = rules.get("midstream_ccorp") or {}
    if _in(symbol, ccorp.get("tickers")):
        return {
            "kind": "midstream_ccorp",
            "ticker": symbol,
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "interest_basis": "ebitda",
            "min_roic": float(ccorp.get("min_roic", 0.07)),
            "max_nd_ebitda": float(ccorp.get("max_nd_ebitda", 4.5)),
            "preferred_max_nd_ebitda": float(ccorp.get("preferred_max_nd_ebitda", 4.0)),
            "min_dcf_coverage": float(ccorp.get("min_dcf_coverage", 1.2)),
            "mplx_proxy": ccorp.get("mplx_proxy"),
        }

    if cluster_name == "Midstream" or tab_name == "Midstream":
        block = rules.get("midstream") or {}
        return {
            "kind": "midstream",
            "debt_check": True,
            "zero_debt_allowed": False,
            "keep_current_gate": bool(block.get("keep_current_gate", True)),
            "interest_coverage": True,
            "interest_basis": "ebitda",
        }

    utilities = rules.get("utilities") or {}
    if tab_name == "Utilities" or _in(symbol, (utilities.get("regulated_tickers") or []) + (utilities.get("merchant_tickers") or [])):
        merchant = _in(symbol, utilities.get("merchant_tickers")) or _in(
            cluster_name, utilities.get("merchant_clusters")
        )
        if merchant:
            return {
                "kind": "utilities_merchant",
                "debt_check": True,
                "zero_debt_allowed": False,
                "interest_coverage": True,
                "interest_basis": "ebitda",
                "max_nd_ebitda": float(utilities.get("merchant_max_nd_ebitda", 3.0)),
            }
        return {
            "kind": "utilities_regulated",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "interest_basis": "ebitda",
            "min_ffo_to_debt": float(utilities.get("min_ffo_to_debt", 0.12)),
            "min_rate_base_growth": float(utilities.get("min_rate_base_growth", 0.05)),
        }

    if tab_name == "Real Estate":
        return {
            "kind": "reit",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "interest_basis": "ebitda",
        }
    if _in(cluster_name, (rules.get("homebuilders") or {}).get("clusters")):
        return {"kind": "homebuilder", "debt_check": True, "zero_debt_allowed": False}
    hospitality = rules.get("hospitality") or {}
    if _in(cluster_name, hospitality.get("clusters")) or _in(symbol, hospitality.get("tickers")):
        return {"kind": "hospitality", "debt_check": True, "zero_debt_allowed": False}
    if _in(cluster_name, (rules.get("telecom") or {}).get("clusters")):
        return {
            "kind": "telecom",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "interest_basis": "ebitda",
            "max_nd_ebitda": 3.0,
        }

    if tab_name == "Financials":
        block = rules.get("financials") or {}
        if _in(cluster_name, block.get("insurer_clusters")):
            subtype = "insurer"
        elif _in(cluster_name, block.get("asset_manager_clusters")):
            subtype = "asset_manager"
        elif _in(cluster_name, block.get("bank_clusters")):
            subtype = "bank"
        else:
            subtype = "other"
        return {
            "kind": "financials",
            "subtype": subtype,
            "debt_check": False,
            "zero_debt_allowed": True,
            "corporate_leverage": False,
        }

    if tab_name == "Healthcare":
        block = rules.get("healthcare") or {}
        return {
            "kind": "healthcare",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "max_nd_ebitda": float(block.get("max_nd_ebitda", 3.0)),
            "managed_care": _in(cluster_name, block.get("managed_care_clusters")),
            "allowlist": (block.get("allowlist") or {}).get(symbol),
        }

    if tab_name == "Industrials":
        block = rules.get("industrials") or {}
        relaxed = _in(cluster_name, block.get("relaxed_clusters"))
        return {
            "kind": "industrials",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "max_nd_ebitda": float(
                block.get("relaxed_max_nd_ebitda", 3.0) if relaxed else block.get("max_nd_ebitda", 2.5)
            ),
            "captive_finance": _in(symbol, block.get("captive_finance_tickers")),
            "allowlist": (block.get("allowlist") or {}).get(symbol),
        }

    if tab_name == "Staples":
        block = rules.get("staples") or {}
        cap = float(block.get("max_nd_ebitda", 3.0))
        if _in(cluster_name, block.get("tobacco_clusters")):
            cap = float(block.get("tobacco_max_nd_ebitda", 3.5))
        return {
            "kind": "staples",
            "debt_check": True,
            "zero_debt_allowed": False,
            "interest_coverage": True,
            "max_nd_ebitda": cap,
            "allowlist": (block.get("allowlist") or {}).get(symbol),
        }

    if tab_name == "Technology" and cluster_name != "Telecom / media":
        block = rules.get("tech") or {}
        return {
            "kind": "tech",
            "debt_check": False,
            "zero_debt_allowed": True,
            "max_nd_ebitda": float(block.get("max_nd_ebitda", 3.0)),
            "net_cash_rank_bonus": float(rules.get("net_cash_rank_bonus", 0.005)),
        }

    if not tab_name:
        return None
    return {
        "kind": "corporate",
        "debt_check": True,
        "zero_debt_allowed": False,
        "max_nd_ebitda": 3.0,
    }


def _clamp_tax(raw: dict[str, Any], rules: dict[str, Any]) -> float:
    quality = rules.get("debt_quality") or {}
    cap = float(quality.get("tax_cap", 0.50))
    fallback = float(quality.get("tax_fallback", 0.21))
    tax = _num(raw.get("effective_tax_rate"))
    if tax is None:
        tax = _num(raw.get("tax_rate"))
    if tax is None:
        return fallback
    if tax > 1.0:
        tax = tax / 100.0
    if tax < 0.0:
        return 0.0
    return min(tax, cap)


def debt_quality(raw: dict[str, Any], rules: dict[str, Any] | None = None) -> dict[str, Any]:
    """ROIC minus the after-tax cost of debt, and the three quality flags."""
    rules = rules if rules is not None else load_sector_debt_rules()
    quality = rules.get("debt_quality") or {}
    total = _num(raw.get("total_debt"))
    prior = _num(raw.get("prior_total_debt"))
    interest = _num(raw.get("interest_expense"))
    roic = _num(raw.get("roic"))
    avg = None
    if total is not None and total > 0:
        avg = (total + prior) / 2.0 if prior is not None else total
    cost = None
    spread = None
    label = None
    if avg not in (None, 0) and interest is not None and interest >= 0 and roic is not None:
        cost = (interest / avg) * (1.0 - _clamp_tax(raw, rules))
        spread = roic - cost
        good = float(quality.get("good_min", 0.05))
        neutral = float(quality.get("neutral_min", 0.02))
        if spread >= good:
            label = "good"
        elif spread >= neutral:
            label = "neutral"
        else:
            label = "bad"
    flags = _quality_flags(raw, rules)
    flags.update({
        "after_tax_cost_of_debt": cost,
        "debt_quality_spread": spread,
        "debt_quality_label": label,
        "weak_debt_spread": label == "bad",
        "debt_spread_bad": label == "bad",
    })
    return flags


def _quality_flags(raw: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any]:
    total = _num(raw.get("total_debt"))
    debt_then = _num(raw.get("total_debt_3y_ago"))
    fcf = _num(raw.get("sbc_adjusted_fcf"))
    if fcf is None:
        fcf = _num(raw.get("fcf"))
    fcf_3y = _num(raw.get("sbc_adjusted_fcf_3y"))
    payouts_3y = _num(raw.get("shareholder_payouts_3y"))
    cash = _num(raw.get("cash")) or 0.0
    funded = None
    if total is not None and debt_then is not None and fcf_3y is not None and payouts_3y is not None:
        funded = payouts_3y > fcf_3y and total > debt_then

    current = _num(raw.get("debt_current"))
    year2 = _num(raw.get("debt_due_year2"))
    wall = None
    wall_proxy = None
    if current is not None or year2 is not None:
        if year2 is None:
            due = current or 0.0
            wall_proxy = "current_debt"
        else:
            due = (current or 0.0) + year2
            wall_proxy = "current_plus_year2"
        multiple = float(rules.get("maturity_wall_cash_fcf_multiple", 2))
        if fcf is not None:
            wall = due > cash + multiple * fcf

    nd = _num(raw.get("net_debt_to_ebitda"))
    prior_nd = _num(raw.get("prior_net_debt_to_ebitda"))
    creep = None
    if nd is not None and prior_nd is not None:
        creep = (nd - prior_nd) >= float(rules.get("leverage_creep_turns", 1.0)) - 1e-12
        if creep and raw.get("major_ma"):
            creep = False
    return {
        "debt_funded_payouts": funded,
        "maturity_wall": wall,
        "maturity_wall_proxy": wall_proxy,
        "leverage_creep": creep,
    }


def _reported_zero(raw: dict[str, Any]) -> bool:
    if raw.get("debt_assumed_zero"):
        return False
    total = _num(raw.get("total_debt"))
    return total is not None and total == 0.0


def _debt_observed(raw: dict[str, Any]) -> bool:
    return any(key in raw for key in ("total_debt", "debt_assumed_zero", "debt_unresolved", "debt_components"))


def _missing_debt(raw: dict[str, Any]) -> bool:
    if not _debt_observed(raw):
        return False
    if raw.get("debt_unresolved") or raw.get("debt_assumed_zero"):
        return True
    return raw.get("total_debt") is None


def _drop_leverage(reasons: list[str]) -> list[str]:
    kept = []
    for reason in reasons:
        if reason.startswith("net_debt_to_ebitda") or reason.startswith("missing net_debt"):
            continue
        kept.append(reason)
    return kept


def _exchanges_data_leverage_reason(raw: dict[str, Any], policy: dict[str, Any]) -> str | None:
    """ND/EBITDA band for exchanges and data names.

    ``<= 3.0x`` passes. ``3.0x < ratio <= 3.5x`` is ``review`` only when the
    ratio is lower than the prior year. Above 3.5x, or inside the band and
    rising / flat / missing a prior year, is a fail.
    """
    cap = float(policy.get("max_nd_ebitda", 3.0))
    review_cap = float(policy.get("review_max_nd_ebitda", 3.5))
    ratio = _num(raw.get("net_debt_to_ebitda"))
    if ratio is None:
        if _missing_debt(raw):
            return "missing total_debt"
        return "missing net_debt_to_ebitda"
    if ratio <= cap + 1e-12:
        return None
    prior = _num(raw.get("prior_net_debt_to_ebitda"))
    if ratio <= review_cap + 1e-12 and prior is not None and ratio < prior - 1e-12:
        return (
            f"review net_debt_to_ebitda {ratio:.4f} above {cap:.4f} "
            f"and at most {review_cap:.4f} while declining from {prior:.4f}"
        )
    if ratio > review_cap + 1e-12:
        return f"net_debt_to_ebitda {ratio:.4f} above max {review_cap:.4f}"
    return f"net_debt_to_ebitda {ratio:.4f} above max {cap:.4f}"


def _leverage_reason(raw: dict[str, Any], cap: float, *, captive: bool) -> str | None:
    ebitda = _num(raw.get("ebitda"))
    total = _num(raw.get("total_debt"))
    cash = _num(raw.get("cash")) or 0.0
    if captive and total is not None:
        captive_debt = _num(raw.get("captive_finance_debt")) or 0.0
        total = max(0.0, total - captive_debt)
    ratio = None
    if captive and total is not None and ebitda not in (None, 0):
        ratio = (total - cash) / ebitda
    else:
        ratio = _num(raw.get("net_debt_to_ebitda"))
    if ratio is None:
        if _missing_debt(raw):
            return "missing total_debt"
        return "missing net_debt_to_ebitda"
    if ratio > cap:
        return f"net_debt_to_ebitda {ratio:.4f} above max {cap:.4f}"
    return None


def _is_net_cash(raw: dict[str, Any]) -> bool:
    net = _num(raw.get("net_debt"))
    if net is None:
        total = _num(raw.get("total_debt"))
        cash = _num(raw.get("cash"))
        if total is not None and cash is not None:
            net = total - cash
    if net is not None:
        return net <= 0
    leverage = _num(raw.get("net_debt_to_ebitda"))
    return leverage is not None and leverage <= 0


def _low_debt(raw: dict[str, Any]) -> bool:
    total = _num(raw.get("total_debt"))
    assets = _num(raw.get("assets"))
    if total is None or assets in (None, 0):
        return False
    return total / assets < 0.05


def _add_memo(flags: dict[str, Any], field: str) -> None:
    fields = [str(item) for item in (flags.get("memo_required_fields") or [])]
    if field not in fields:
        fields.append(field)
    flags["memo_required_fields"] = fields


def _interest_coverage(
    raw: dict[str, Any],
    rules: dict[str, Any],
    *,
    basis: str = "ebit",
) -> str | None:
    block = rules.get("interest_coverage") or {}
    if _is_net_cash(raw) or _low_debt(raw):
        return "N/A"
    interest = _num(raw.get("interest_expense"))
    if interest is None:
        if _num(raw.get("total_debt")) not in (None, 0):
            return "missing interest_expense"
        return None
    if interest <= 0:
        return None
    if basis == "ebitda":
        ebitda = _num(raw.get("ebitda"))
        if ebitda is None:
            return "missing ebitda"
        cover = ebitda / interest
        floor = float(block.get("ebitda_min", 3.0))
        if cover < floor:
            return f"ebitda_interest_coverage {cover:.4f} below min {floor:.4f}"
        return None
    ebit = _num(raw.get("operating_income"))
    if ebit is None:
        ebit = _num(raw.get("ebit"))
    if ebit is None:
        return "missing interest_coverage"
    cover = ebit / interest
    review_min = float(block.get("review_min", 3.0))
    pass_min = float(block.get("pass_min", 5.0))
    if cover < review_min:
        return f"interest_coverage {cover:.4f} below min {review_min:.4f}"
    if cover < pass_min:
        return f"review interest_coverage {cover:.4f} below {pass_min:.4f}"
    return None


def _debt_rising(raw: dict[str, Any], rules: dict[str, Any]) -> bool:
    total = _num(raw.get("total_debt"))
    prior = _num(raw.get("prior_total_debt"))
    net = _num(raw.get("net_debt"))
    if net is None:
        net = _num(raw.get("net_debt_to_ebitda"))
    prior_net = _num(raw.get("prior_net_debt"))
    if prior_net is not None and prior_net < 0 and net is not None and net > 0:
        return True
    yoy = float(rules.get("debt_rising_yoy", 0.50))
    return (
        total is not None
        and prior not in (None, 0)
        and (total - prior) / abs(prior) >= yoy - 1e-12
    )


def _rate_check(raw: dict[str, Any], key: str, floor: float) -> str | None:
    value = _num(raw.get(key))
    if value is None:
        return f"missing {key}"
    if value < floor:
        gap = floor - value
        text = f"{key} {value:.4f} below min {floor:.4f}"
        sources = raw.get("sources") or {}
        if isinstance(sources, dict) and sources.get(key) == "sec_edgar_proxy" and gap <= 0.02 + 1e-9:
            return f"{text} proxy within 2pp"
        return text
    return None


def _distribution_cuts(
    raw: dict[str, Any],
    policy: dict[str, Any],
    rules: dict[str, Any],
    as_of: date,
) -> list[dict[str, Any]]:
    """Config history plus a drop in distribution per unit inside the window."""
    window = int(policy.get("distribution_cut_years", 10))
    oldest = as_of.year - window
    found: dict[int, dict[str, Any]] = {}
    ticker = str(policy.get("ticker") or "")
    configured = ((rules.get("midstream_lp") or {}).get("distribution_cuts") or {}).get(ticker) or []
    for item in configured:
        if not isinstance(item, dict):
            continue
        try:
            year = int(item.get("year"))
        except (TypeError, ValueError):
            continue
        if oldest <= year <= as_of.year:
            found[year] = {"year": year, "source": "config", "note": str(item.get("note") or "")}
    history = raw.get("distribution_per_unit_history") or []
    points: list[tuple[int, float]] = []
    if isinstance(history, list):
        for item in history:
            if not isinstance(item, dict):
                continue
            amount = _num(item.get("amount"))
            try:
                year = int(item.get("year"))
            except (TypeError, ValueError):
                continue
            if amount is None:
                continue
            points.append((year, amount))
    points.sort()
    previous: tuple[int, float] | None = None
    for year, amount in points:
        if previous is not None and amount < previous[1] and oldest <= year <= as_of.year:
            found.setdefault(
                year,
                {"year": year, "source": "distribution_per_unit", "note": ""},
            )
        previous = (year, amount)
    return [found[year] for year in sorted(found)]


def _self_funding_2y(raw: dict[str, Any]) -> float | None:
    """Average of OCF - capex - dividends over the last two years."""
    direct = _num(raw.get("self_funding_2y"))
    if direct is not None:
        return direct
    years = raw.get("self_funding_years")
    if not isinstance(years, list) or len(years) < 2:
        return None
    values: list[float] = []
    for item in years[-2:]:
        if not isinstance(item, dict):
            return None
        ocf = _num(item.get("ocf"))
        capex = _num(item.get("capex"))
        dividends = _num(item.get("dividends_paid")) or 0.0
        if ocf is None or capex is None:
            return None
        values.append(ocf - capex - dividends)
    return sum(values) / len(values)


def _apply_midstream_ccorp(
    reasons: list[str],
    raw: dict[str, Any],
    policy: dict[str, Any],
) -> tuple[list[str], dict[str, Any]]:
    """Approved C-corp gate. ROIC floor is 7%. DCF coverage is memo-only."""
    kept = []
    for reason in reasons:
        text = reason.lower()
        if (
            text.startswith("roic ")
            or text.startswith("missing roic")
            or "ocf_to_dividends" in text
            or "sbc_adjusted_fcf" in text
            or "fcf_conversion" in text
        ):
            continue
        kept.append(reason)
    floor = float(policy.get("min_roic", 0.07))
    roic = _num(raw.get("roic"))
    if roic is None:
        kept.append("missing roic")
    elif roic < floor:
        kept.append(f"roic {roic:.4f} is not above {floor:.4f}")
    cap = float(policy.get("max_nd_ebitda", 4.5))
    leverage = _leverage_reason(raw, cap, captive=False)
    kept = _drop_leverage(kept)
    if leverage:
        kept.append(leverage)
    funding = _self_funding_2y(raw)
    if funding is None:
        kept.append("missing self_funding_2y")
    elif funding < 0:
        leverage_now = _num(raw.get("net_debt_to_ebitda"))
        preferred = float(policy.get("preferred_max_nd_ebitda", 4.0))
        if leverage_now is not None and leverage_now <= preferred + 1e-12:
            kept.append(
                f"review self_funding_2y {funding:.4f} below min 0.0000 "
                f"with net_debt_to_ebitda {leverage_now:.4f}"
            )
        else:
            kept.append(f"self_funding_2y {funding:.4f} below min 0.0000")
    coverage = _num(raw.get("dcf_coverage"))
    memo: list[str] = []
    if coverage is None:
        memo.append("dcf_coverage")
    elif coverage < float(policy.get("min_dcf_coverage", 1.2)):
        kept.append(f"dcf_coverage {coverage:.4f} below min 1.2000")
    leverage_now = _num(raw.get("net_debt_to_ebitda"))
    preferred = float(policy.get("preferred_max_nd_ebitda", 4.0))
    preferred_hit = leverage_now is not None and leverage_now <= preferred + 1e-12
    flags = {
        "midstream_ccorp": True,
        "mplx_proxy": policy.get("mplx_proxy"),
        "self_funding_2y": funding,
        "memo_required_fields": memo,
        "leverage_preferred": preferred_hit,
        "leverage_preference_bonus": 0.005 if preferred_hit else 0.0,
    }
    return kept, flags


def _apply_midstream_lp(
    reasons: list[str],
    raw: dict[str, Any],
    policy: dict[str, Any],
    rules: dict[str, Any],
    as_of: date,
) -> tuple[list[str], dict[str, Any]]:
    """LP gates. Generic FCF-after-payout does not apply. C-corps are untouched."""
    kept = []
    for reason in reasons:
        text = reason.lower()
        if "sbc_adjusted_fcf" in text or "fcf_after_payout" in text or "debt_funded_payouts" in text:
            continue
        kept.append(reason)
    cap = float(policy.get("max_nd_ebitda", 4.0))
    leverage = _leverage_reason(raw, cap, captive=False)
    kept = _drop_leverage(kept)
    if leverage:
        kept.append(leverage)
    growth = _num(raw.get("unit_count_growth"))
    growth_cap = float(policy.get("max_unit_count_growth", 0.02))
    if growth is None:
        memo_later = True
    elif growth > growth_cap + 1e-12:
        kept.append(f"unit_count_growth {growth:.4f} above max {growth_cap:.4f}")
        memo_later = False
    else:
        memo_later = False
    funding = _num(raw.get("self_funding"))
    floor = float(policy.get("min_self_funding", 0.0))
    funding_missing = funding is None
    if funding is not None and funding < floor:
        kept.append(f"self_funding {funding:.4f} below min {floor:.4f}")
    coverage = _num(raw.get("dcf_coverage"))
    cover_min = float(policy.get("min_dcf_coverage", 1.2))
    memo = [str(item) for item in (policy.get("memo_required_fields") or [])]
    if memo_later and "unit_count_growth" not in memo:
        memo.append("unit_count_growth")
    if funding_missing and "self_funding" not in memo:
        memo.append("self_funding")
    if coverage is None:
        if "dcf_coverage" not in memo:
            memo.append("dcf_coverage")
    elif coverage < cover_min:
        kept.append(f"dcf_coverage {coverage:.4f} below min {cover_min:.4f}")
    cuts = _distribution_cuts(raw, policy, rules, as_of)
    flags = {
        "midstream_lp": True,
        "account_suitability": policy.get("account_suitability", "taxable_only"),
        "account_suitability_reason": policy.get("account_suitability_reason", "K-1 / UBTI"),
        "no_pe": True,
        "valuation_metrics": list(policy.get("valuation_metrics") or []),
        "rank_metric": "distribution_yield",
        "skip_debt_funded_payouts": True,
        "distribution_cut": bool(cuts),
        "distribution_cuts": cuts,
        "memo_required_fields": memo,
    }
    return kept, flags


def _unique(reasons: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for reason in reasons:
        if reason in seen:
            continue
        seen.add(reason)
        ordered.append(reason)
    return ordered


def enforce_sector_debt(
    reasons: list[str],
    raw: dict[str, Any],
    policy: dict[str, Any] | None,
    as_of: date,
    rules: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Apply one name's debt policy. Returns updated reasons and flags."""
    rules = rules if rules is not None else load_sector_debt_rules()
    flags: dict[str, Any] = {}
    if not policy:
        return list(reasons), flags
    kind = policy.get("kind")
    updated = list(reasons)

    if kind == "basket2_biotech":
        prefixes = (
            "sbc_adjusted_fcf",
            "fcf_conversion",
            "roic",
            "net_debt_to_ebitda",
            "missing sbc",
            "missing fcf",
            "missing roic",
            "missing net_debt",
        )
        updated = [
            reason for reason in updated
            if reason not in {"debt_unresolved", "debt_tag_partial"}
            and not any(reason.startswith(prefix) or f" {prefix}" in f" {reason}" for prefix in prefixes)
        ]
        runway = _num(raw.get("cash_runway"))
        minimum = float(rules.get("cash_runway_quarters", 8))
        if runway is None:
            updated.append("missing cash_runway")
        elif runway < minimum:
            updated.append(f"cash_runway {runway:.4f} below min {minimum:.4f} quarters")
        return updated, flags

    ticker = str(policy.get("ticker") or raw.get("ticker") or "").upper()
    global_zero = (rules.get("verified_zero_debt") or {}).get(ticker)
    allowlist = _allowlisted(policy.get("allowlist"), as_of) if policy.get("allowlist") else False
    if not allowlist and _allowlisted(global_zero, as_of):
        allowlist = True
    flags["zero_debt_allowlisted"] = allowlist
    tech_zero = kind == "tech" and (raw.get("debt_assumed_zero") or _reported_zero(raw))
    if allowlist or _reported_zero(raw) or tech_zero:
        updated = [reason for reason in updated if reason != "debt_unresolved"]

    if policy.get("zero_debt_allowed") or allowlist or _reported_zero(raw):
        net = _num(raw.get("net_debt"))
        if net is not None and net < 0:
            flags["net_cash"] = True
            flags["net_cash_rank_bonus"] = float(policy.get("net_cash_rank_bonus") or rules.get("net_cash_rank_bonus") or 0.0)
    elif policy.get("debt_check") and _missing_debt(raw):
        updated = _drop_leverage(updated)
        updated.append("missing total_debt")

    if kind == "utilities_merchant":
        updated = [
            reason for reason in updated
            if "ffo_to_debt" not in reason and "rate_base_growth" not in reason
        ]
        flags["rate_base_growth_status"] = "N/A"
        leverage = _leverage_reason(raw, float(policy.get("max_nd_ebitda", 3.0)), captive=False)
        updated = _drop_leverage(updated)
        known_gap = leverage == "missing net_debt_to_ebitda" and not _missing_debt(raw)
        hard_fail = bool(leverage) and leverage != "missing total_debt" and not str(leverage).startswith("missing net_debt")
        if hard_fail or known_gap:
            updated.append(leverage)

    corporate_cap = kind in {
        "industrials",
        "healthcare",
        "staples",
        "payments",
        "exchanges_data",
        "telecom",
        "corporate",
    }
    if corporate_cap and policy.get("max_nd_ebitda") is not None and not (kind == "healthcare" and policy.get("managed_care")):
        cap = float(policy["max_nd_ebitda"])
        if kind == "healthcare" and raw.get("major_ma") and raw.get("leverage_declining"):
            cap = float(rules.get("healthcare_ma_max_nd_ebitda", 3.5))
        if kind == "exchanges_data":
            leverage = _exchanges_data_leverage_reason(raw, policy)
        else:
            leverage = _leverage_reason(raw, cap, captive=bool(policy.get("captive_finance")))
        updated = _drop_leverage(updated)
        skip_missing = leverage == "missing total_debt" and (allowlist or policy.get("zero_debt_allowed"))
        if leverage and not skip_missing:
            updated.append(leverage)

    if kind == "healthcare" and policy.get("managed_care"):
        updated = _drop_leverage(updated)
        debt = _num(raw.get("total_debt"))
        equity = _num(raw.get("equity"))
        if debt is None or equity is None:
            updated.append("missing debt_to_capital")
        else:
            base = debt + equity
            ratio = debt / base if base else None
            cap = float((rules.get("healthcare") or {}).get("max_debt_to_capital", 0.45))
            if ratio is None:
                updated.append("missing debt_to_capital")
            elif ratio > cap:
                updated.append(f"debt_to_capital {ratio:.4f} above max {cap:.4f}")

    if kind == "financials":
        subtype = policy.get("subtype")
        block = rules.get("financials") or {}
        if subtype == "insurer":
            ratio = _num(raw.get("combined_ratio"))
            growth = _num(raw.get("book_value_growth"))
            if ratio is None:
                _add_memo(flags, "combined_ratio")
            elif ratio > float(block.get("max_combined_ratio", 1.0)):
                updated.append(
                    f"combined_ratio {ratio:.4f} above max {float(block.get('max_combined_ratio', 1.0)):.4f}"
                )
            if growth is None:
                _add_memo(flags, "book_value_growth")
            elif growth < float(block.get("min_book_value_growth", 0.0)):
                updated.append(
                    f"book_value_growth {growth:.4f} below min {float(block.get('min_book_value_growth', 0.0)):.4f}"
                )
        elif subtype == "asset_manager":
            growth = _num(raw.get("fee_aum_growth"))
            floor = float(block.get("min_fee_aum_growth", 0.0))
            if growth is None:
                _add_memo(flags, "fee_aum_growth")
            elif growth < floor:
                updated.append(f"fee_aum_growth {growth:.4f} below min {floor:.4f}")

    if kind == "midstream_ccorp":
        updated, ccorp_flags = _apply_midstream_ccorp(updated, raw, policy)
        flags.update(ccorp_flags)

    if kind == "midstream_lp":
        updated, lp_flags = _apply_midstream_lp(updated, raw, policy, rules, as_of)
        flags.update(lp_flags)

    if kind == "utilities_regulated":
        floor = float(policy.get("min_rate_base_growth", 0.05))
        reason = _rate_check(raw, "rate_base_growth", floor)
        updated = [item for item in updated if "rate_base_growth" not in item]
        if reason and reason.startswith("missing"):
            _add_memo(flags, "rate_base_growth")
        elif reason:
            updated.append(reason)

    if policy.get("interest_coverage"):
        coverage = _interest_coverage(
            raw,
            rules,
            basis=str(policy.get("interest_basis") or "ebit"),
        )
        if coverage == "N/A":
            flags["interest_coverage"] = "N/A"
        elif coverage:
            updated.append(coverage)

    if kind == "tech":
        flags["debt_rising"] = _debt_rising(raw, rules)
        if _is_net_cash(raw):
            updated = [
                reason for reason in updated
                if not reason.startswith("net_debt_to_ebitda") and not reason.startswith("missing net_debt")
            ]
            flags["net_cash"] = True
            flags["net_cash_rank_bonus"] = float(
                policy.get("net_cash_rank_bonus") or rules.get("net_cash_rank_bonus") or 0.0
            )

    if policy.get("debt_check"):
        quality = debt_quality(raw, rules)
        if flags.get("skip_debt_funded_payouts"):
            quality["debt_funded_payouts"] = None
        flags.update(quality)
        if kind != "midstream_lp":
            flags["rank_on_debt_quality"] = True
    if policy.get("captive_finance"):
        # CAT files the captive book inside the debt stock, so the tag is
        # complete and the leverage test uses it. PCAR's companyfacts have
        # no borrowings stock beside a finance lease, so interest makes the
        # tag look partial. That is the unseparated captive book, not a
        # missing industrial filing, and it is not a data gap. Leverage still
        # uses the tagged stock, minus captive_finance_debt when the filer
        # separates that amount.
        flags["captive_finance"] = True
        if raw.get("debt_tag_partial") is True:
            flags["captive_finance_debt_unseparated"] = True
            updated = [reason for reason in updated if reason != "debt_tag_partial"]
    return _unique(updated), flags
