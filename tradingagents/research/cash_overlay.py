"""Portfolio-level Quant HMM cash overlay.

One Markov 2.0 read per research batch, on an index benchmark (SPY or QQQ
by default), not on each stock. The overlay reads ``regime_name``
(BULL / SIDEWAYS / BEAR) straight into ``quant_hmm.cash_targets``.

``enforce_ready_gate`` defaults to false. Index ETFs spend most strides in
SIDEWAYS, so under the default stride sample floor (30 per state) SPY and
QQQ stay NOT READY even on a 15-year history. Gating the overlay on READY
would pin cash forever. The per-ticker READY check in
``regime_tools._reco_bias`` is unchanged and is consulted only when
``quant_hmm.per_ticker_ready_gate`` is on.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

from tradingagents.regime.markov2 import MarkovConfig, analyze
from tradingagents.research.flags import overlay_ready_gate

# Not a validated allocation. Downstream consumers must treat the map as a
# proposal until it has been backtested.
CASH_TARGETS_STATUS = "proposal_until_backtested"
CASH_TARGETS_NOTE = "quant_hmm.cash_targets are proposals until backtested"


def _quant_config(config: dict | None) -> dict:
    base = {
        "mode": "cash_overlay",
        "benchmark": "SPY",
        "benchmarks": ["SPY", "QQQ"],
        "enforce_ready_gate": False,
        "per_ticker_ready_gate": False,
        "run_per_ticker": False,
        "cash_targets": {"BULL": 0.05, "SIDEWAYS": 0.15, "BEAR": 0.35},
        "cash_targets_status": CASH_TARGETS_STATUS,
        "default_cash_target": 0.15,
    }
    incoming = (config or {}).get("quant_hmm") or {}
    merged = dict(base)
    merged.update(incoming)
    if "cash_targets" in incoming and isinstance(incoming["cash_targets"], dict):
        merged["cash_targets"] = {**base["cash_targets"], **incoming["cash_targets"]}
    return merged


def cash_target_for_regime(
    regime_name: str,
    config: dict | None = None,
    *,
    ready: bool = True,
) -> dict[str, Any]:
    """Map a regime name to a cash weight.

    When ``enforce_ready_gate`` is true and ``ready`` is false, no target is
    applied. Otherwise READY is ignored and ``regime_name`` selects the map.
    """
    quant = _quant_config(config)
    # Missing ``quant_hmm`` block does not gate the overlay. An explicit
    # ``enforce_ready_gate: true`` is the only way READY withholds a target.
    enforce = overlay_ready_gate(config)
    regime = str(regime_name or "").upper()
    proposal = {
        "cash_targets_status": quant.get("cash_targets_status", CASH_TARGETS_STATUS),
        "cash_targets_note": CASH_TARGETS_NOTE,
    }
    if enforce and not ready:
        return {
            "applied": False,
            "reason": "ready_gate",
            "regime_name": regime,
            "ready": bool(ready),
            "enforce_ready_gate": True,
            "cash_target": None,
            **proposal,
        }
    targets = quant["cash_targets"]
    if regime not in targets:
        cash = float(quant["default_cash_target"])
        mapped = False
    else:
        cash = float(targets[regime])
        mapped = True
    return {
        "applied": True,
        "reason": "regime_map" if mapped else "default_cash_target",
        "regime_name": regime,
        "ready": bool(ready),
        "enforce_ready_gate": enforce,
        "cash_target": cash,
        **proposal,
    }


def cash_overlay_from_result(result: Any, config: dict | None = None, *, benchmark: str | None = None) -> dict[str, Any]:
    """Build the overlay decision from a ``MarkovResult`` (or any object with the two fields)."""
    quant = _quant_config(config)
    decision = cash_target_for_regime(
        getattr(result, "regime_name", None),
        config,
        ready=bool(getattr(result, "ready", False)),
    )
    decision["benchmark"] = benchmark or quant["benchmark"]
    decision["mode"] = quant.get("mode", "cash_overlay")
    decision["min_samples"] = getattr(result, "min_samples", None)
    return decision


def cash_overlay_from_prices(
    close: Sequence[float],
    config: dict | None = None,
    *,
    benchmark: str | None = None,
    markov_config: MarkovConfig | None = None,
) -> dict[str, Any]:
    """Run Markov 2.0 once on ``close`` and map the regime to a cash target.

    The per-ticker READY gate is not applied here. ``markov_config`` defaults
    to ``MarkovConfig()``, whose stride floor is what leaves SIDEWAYS-heavy
    index series NOT READY.
    """
    series = np.asarray(list(close), dtype=float)
    result = analyze(series, markov_config or MarkovConfig())
    decision = cash_overlay_from_result(result, config, benchmark=benchmark)
    decision["n_bars"] = int(series.size)
    return decision
