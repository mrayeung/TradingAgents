"""Daily OpenRouter host selection for pinned models.

The model stays pinned (results must stay comparable across runs); only the
*host* serving it is chosen each day. For every pinned model:

1. Keep endpoints that are Zero Data Retention, not heavily quantized, not
   degraded, support the parameters we send, and clear an uptime gate.
2. Rank the survivors by measured throughput and keep the top quartile
   (fastest 25%, at least one host).
3. Among those, pick the one with the lowest blended cost for our token mix
   (input-heavy, partly cached) and route to it first; the rest of the top
   quartile, then the other eligible hosts, follow fastest first as fallbacks.
4. Keep yesterday's host unless the new one is meaningfully cheaper
   (default 10%), so a warm prompt cache isn't thrown away for pennies.

The result is written to a local JSON file (outside the repo: the repo is
public) and read by ``OpenAIClient`` for provider ``openrouter``, which sends it
as the request's ``provider`` preferences with ``zdr: true`` always set.

Run daily (or let ``ensure_routing`` refresh a stale file at startup)::

    python -m tradingagents.llm_clients.openrouter_routing \
        --model deepseek/deepseek-v4.1-flash-1214 --model <pro-id>
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

API_BASE = "https://openrouter.ai/api/v1"
ROUTING_FILE_ENV = "TRADINGAGENTS_OPENROUTER_ROUTING_FILE"
DEFAULT_ROUTING_FILE = Path.home() / "tradingagents" / "cache" / "openrouter_routing.json"

# Quantizations that noticeably change model quality; hosts serving these are
# a different model in practice, so they never enter the candidate set.
DEFAULT_EXCLUDED_QUANTIZATIONS = frozenset({"int4", "fp4", "fp6"})
# Hosts often name their quantization only in the endpoint tag (``wafer/mxfp4``,
# ``x/nvfp4``, ``y/awq``) while the quantization field says "unknown".
QUANTIZED_TAG_MARKERS = ("fp4", "int4", "fp6", "awq", "gptq")
# Sent to OpenRouter so fallbacks can't land on an excluded quantization.
ALLOWED_QUANTIZATIONS = ("int8", "fp8", "fp16", "bf16", "fp32", "unknown")


@dataclass(frozen=True)
class TokenMix:
    """Share of each token kind in a typical call (sums to 1)."""

    uncached_input: float = 0.45
    cached_input: float = 0.40
    output: float = 0.15


@dataclass(frozen=True)
class RoutingPolicy:
    speed_share: float = 0.25  # keep the fastest 25% of eligible hosts
    min_uptime: float = 99.0  # percent, last 1 day (falls back to last 30m)
    switch_threshold: float = 0.10  # keep the current host unless ≥10% cheaper
    max_age_hours: float = 24.0
    require_zdr: bool = True
    excluded_quantizations: frozenset[str] = DEFAULT_EXCLUDED_QUANTIZATIONS
    required_parameters: tuple[str, ...] = ("tools",)
    mix: TokenMix = field(default_factory=TokenMix)


@dataclass
class Candidate:
    tag: str
    provider_name: str
    model_id: str
    quantization: str
    uptime: float | None
    throughput_p50: float | None
    latency_p50_ms: float | None
    price_in: float  # USD per 1M tokens
    price_out: float
    price_cache_read: float
    blended_cost: float  # USD per 1M tokens of our token mix
    zdr: bool
    rejected: str | None = None


# ── parsing ──────────────────────────────────────────────────────────────────


def _per_million(value: Any, discount: float = 0.0) -> float | None:
    """OpenRouter prices are strings; the docs disagree on per-token vs per-1M.

    Real per-token prices are far below $0.001, while per-1M prices for these
    models are cents to dollars, so the magnitude tells the unit apart.
    """
    if value in (None, ""):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if price < 0:
        return None
    if 0 < price < 0.001:
        price *= 1_000_000
    return price * (1.0 - (discount or 0.0))


def _p50(stats: Any) -> float | None:
    if isinstance(stats, Mapping):
        value = stats.get("p50")
        return float(value) if isinstance(value, int | float) else None
    return None


def _uptime(endpoint: Mapping[str, Any]) -> float | None:
    for key in ("uptime_last_1d", "uptime_last_30m"):
        value = endpoint.get(key)
        if isinstance(value, int | float):
            return float(value)
    return None


def blended_cost(price_in: float, price_out: float, price_cache: float, mix: TokenMix) -> float:
    return (
        mix.uncached_input * price_in
        + mix.cached_input * (price_cache if price_cache > 0 else price_in)
        + mix.output * price_out
    )


def zdr_keys(zdr_endpoints: Iterable[Mapping[str, Any]]) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for ep in zdr_endpoints:
        model_id = str(ep.get("model_id") or "")
        for ident in (ep.get("tag"), ep.get("provider_name")):
            if ident:
                keys.add((model_id, str(ident).lower()))
    return keys


def build_candidates(
    endpoints: Iterable[Mapping[str, Any]],
    zdr: set[tuple[str, str]],
    policy: RoutingPolicy,
) -> list[Candidate]:
    out: list[Candidate] = []
    for ep in endpoints:
        pricing = ep.get("pricing") or {}
        discount = float(pricing.get("discount") or 0.0)
        price_in = _per_million(pricing.get("prompt"), discount)
        price_out = _per_million(pricing.get("completion"), discount)
        price_cache = _per_million(pricing.get("input_cache_read"), discount) or 0.0
        model_id = str(ep.get("model_id") or "")
        tag = str(ep.get("tag") or ep.get("provider_name") or "")
        provider = str(ep.get("provider_name") or tag)
        is_zdr = (model_id, tag.lower()) in zdr or (model_id, provider.lower()) in zdr
        quant = str(ep.get("quantization") or "unknown").lower()
        cand = Candidate(
            tag=tag,
            provider_name=provider,
            model_id=model_id,
            quantization=quant,
            uptime=_uptime(ep),
            throughput_p50=_p50(ep.get("throughput_last_30m")),
            latency_p50_ms=_p50(ep.get("latency_last_30m")),
            price_in=price_in or 0.0,
            price_out=price_out or 0.0,
            price_cache_read=price_cache,
            blended_cost=0.0,
            zdr=is_zdr,
        )
        params = set(ep.get("supported_parameters") or [])
        status = ep.get("status")
        try:
            degraded = status is not None and int(status) < 0
        except (TypeError, ValueError):
            degraded = False

        if price_in is None or price_out is None:
            cand.rejected = "no price"
        elif policy.require_zdr and not is_zdr:
            cand.rejected = "not ZDR"
        elif quant in policy.excluded_quantizations:
            cand.rejected = f"quantized ({quant})"
        elif marker := next((m for m in QUANTIZED_TAG_MARKERS if m in tag.lower()), None):
            cand.rejected = f"quantized (tag {marker})"
        elif degraded:
            cand.rejected = f"degraded status {status}"
        elif missing := [p for p in policy.required_parameters if p not in params]:
            cand.rejected = f"missing {','.join(missing)}"
        elif cand.uptime is None:
            cand.rejected = "no uptime data"
        elif cand.uptime < policy.min_uptime:
            cand.rejected = f"uptime {cand.uptime:.2f}% < {policy.min_uptime}%"
        elif cand.throughput_p50 is None:
            cand.rejected = "no throughput data"
        else:
            cand.blended_cost = blended_cost(cand.price_in, cand.price_out, price_cache, policy.mix)
        out.append(cand)
    return out


# ── selection ────────────────────────────────────────────────────────────────


@dataclass
class ModelRouting:
    model: str
    primary: str | None
    order: list[str]
    reason: str
    candidates: list[Candidate]

    def provider_prefs(self) -> dict[str, Any]:
        prefs: dict[str, Any] = {
            "zdr": True,
            "allow_fallbacks": True,
            "quantizations": list(ALLOWED_QUANTIZATIONS),
        }
        if self.order:
            prefs["order"] = list(self.order)
        else:
            prefs["sort"] = "throughput"
        return prefs


def select_route(
    model: str,
    candidates: list[Candidate],
    policy: RoutingPolicy,
    previous_primary: str | None = None,
) -> ModelRouting:
    eligible = [c for c in candidates if c.rejected is None]
    if not eligible:
        return ModelRouting(
            model, None, [], "no eligible ZDR host; falling back to sort=throughput", candidates
        )

    fastest = sorted(eligible, key=lambda c: c.throughput_p50 or 0.0, reverse=True)
    top = fastest[: max(1, math.ceil(len(fastest) * policy.speed_share))]
    cheapest = min(top, key=lambda c: (c.blended_cost, -(c.throughput_p50 or 0.0)))
    primary = cheapest
    reason = f"cheapest of the fastest {len(top)} of {len(fastest)} eligible hosts"

    if previous_primary and previous_primary != cheapest.tag:
        incumbent = next((c for c in top if c.tag == previous_primary), None)
        if incumbent is not None:
            saving = (
                1.0 - cheapest.blended_cost / incumbent.blended_cost
                if incumbent.blended_cost
                else 0.0
            )
            if saving < policy.switch_threshold:
                primary = incumbent
                reason = (
                    f"kept {incumbent.tag}: {cheapest.tag} only {saving:.0%} cheaper "
                    f"(< {policy.switch_threshold:.0%})"
                )
            else:
                reason += f"; switched from {previous_primary}, {saving:.0%} cheaper"
        else:
            reason += f"; {previous_primary} left the top quartile or failed a gate"

    order = [primary.tag] + [c.tag for c in top if c.tag != primary.tag]
    order += [c.tag for c in fastest if c.tag not in order]
    return ModelRouting(model, primary.tag, order, reason, candidates)


# ── fetching ─────────────────────────────────────────────────────────────────

Fetcher = Callable[[str], Any]


def http_fetcher(api_key: str, timeout: float = 20.0) -> Fetcher:
    import requests

    from tradingagents.runtime.retry_policy import call_with_retry, raise_if_retryable

    def fetch(path: str) -> Any:
        def attempt():
            resp = requests.get(
                f"{API_BASE}{path}",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
            raise_if_retryable(resp)
            resp.raise_for_status()
            return resp

        return call_with_retry(attempt).json()

    return fetch


def refresh_routing(
    models: Iterable[str],
    fetch: Fetcher,
    policy: RoutingPolicy | None = None,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    policy = policy or RoutingPolicy()
    prev_models = (previous or {}).get("models", {})
    zdr = zdr_keys(fetch("/endpoints/zdr").get("data", [])) if policy.require_zdr else set()

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    result: dict[str, Any] = {
        "generated_at": now,
        "policy": {
            "speed_share": policy.speed_share,
            "min_uptime": policy.min_uptime,
            "switch_threshold": policy.switch_threshold,
            "excluded_quantizations": sorted(policy.excluded_quantizations),
            "token_mix": asdict(policy.mix),
        },
        # Keep every model already in the file; only the ones refreshed now change.
        "models": dict(prev_models),
    }
    for model in dict.fromkeys(m.split(":", 1)[0] for m in models):
        try:
            data = fetch(f"/models/{model}/endpoints").get("data", {})
        except Exception as exc:  # keep yesterday's route for this model
            logger.warning("OpenRouter endpoints fetch failed for %s: %s", model, exc)
            if model in prev_models:
                result["models"][model] = {**prev_models[model], "stale": True}
            continue
        candidates = build_candidates(data.get("endpoints", []), zdr, policy)
        prev_primary = (prev_models.get(model) or {}).get("primary")
        route = select_route(model, candidates, policy, prev_primary)
        result["models"][model] = {
            "generated_at": now,
            "primary": route.primary,
            "order": route.order,
            "reason": route.reason,
            "provider": route.provider_prefs(),
            "candidates": [
                asdict(c) for c in sorted(candidates, key=lambda c: c.blended_cost or 9e9)
            ],
        }
    return result


# ── storage / runtime ────────────────────────────────────────────────────────


def routing_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or os.environ.get(ROUTING_FILE_ENV) or DEFAULT_ROUTING_FILE)


def load_routing(path: str | os.PathLike | None = None) -> dict[str, Any]:
    p = routing_path(path)
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def save_routing(data: Mapping[str, Any], path: str | os.PathLike | None = None) -> Path:
    """Write atomically through a uniquely named temp file.

    A fixed temp name let parallel runs clobber each other's temp file, so one
    writer's rename failed mid-run (seen on the 2026-12-18 Tier 2 trial).
    """
    p = routing_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return p


@contextlib.contextmanager
def _routing_lock(path: Path):
    """Exclusive lock around read-refresh-write so parallel runs don't race.

    POSIX only (Mac mini, Linux, GitHub Actions); elsewhere it is a no-op and
    the atomic write still prevents a corrupt file.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def is_stale(data: Mapping[str, Any], max_age_hours: float = 24.0) -> bool:
    """True if a routing file or one model's entry is older than max_age_hours."""
    stamp = data.get("generated_at")
    if not stamp:
        return True
    try:
        age = time.time() - datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return True
    return age > max_age_hours * 3600


def provider_prefs_for(model: str, path: str | os.PathLike | None = None) -> dict[str, Any]:
    """Provider preferences to send with a request; ZDR is always required."""
    entry = load_routing(path).get("models", {}).get(model.split(":", 1)[0])
    prefs = dict(entry.get("provider", {})) if entry else {"sort": "throughput"}
    prefs["zdr"] = True
    prefs.setdefault("allow_fallbacks", True)
    return prefs


def ensure_routing(
    models: Iterable[str],
    path: str | os.PathLike | None = None,
    policy: RoutingPolicy | None = None,
    fetch: Fetcher | None = None,
) -> dict[str, Any]:
    """Refresh only the requested models that are missing or stale. Never raises.

    Other models already in the file are kept as they are, so clients that each
    ask for their own model don't overwrite one another's routes.
    """
    policy = policy or RoutingPolicy()
    models = list(dict.fromkeys(m.split(":", 1)[0] for m in models if m))

    def due_models(data: Mapping[str, Any]) -> list[str]:
        entries = data.get("models", {})
        return [
            m
            for m in models
            if m not in entries
            or is_stale(entries[m] if entries[m].get("generated_at") else data, policy.max_age_hours)
        ]

    current = load_routing(path)
    if not due_models(current):  # fast path: no lock needed
        return current
    p = routing_path(path)
    try:
        with _routing_lock(p):
            # Re-read inside the lock: another run may have refreshed already.
            current = load_routing(path)
            due = due_models(current)
            if not due:
                return current
            if fetch is None:
                key = os.environ.get("OPENROUTER_API_KEY")
                if not key:
                    logger.warning("OPENROUTER_API_KEY not set; keeping existing OpenRouter routing")
                    return current
                fetch = http_fetcher(key)
            try:
                fresh = refresh_routing(due, fetch, policy, previous=current)
            except Exception as exc:
                logger.warning("OpenRouter routing refresh failed: %s", exc)
                return current
            save_routing(fresh, path)
            return fresh
    except OSError as exc:  # lock or write failed: never fail the agent over routing
        logger.warning("OpenRouter routing cache write failed: %s", exc)
        return load_routing(path) or current


def configured_models(config: Mapping[str, Any]) -> list[str]:
    """Pinned OpenRouter models (with backups) from agent_models.yaml or the slots."""
    from .agent_models import load_spec, openrouter_models, resolve_all, spec_path

    path = spec_path(config)
    if path:
        spec = load_spec(path)
        lanes = [resolve_all(spec, lane).values() for lane in ("research", "desk")]
        return list(dict.fromkeys(m for choices in lanes for m in openrouter_models(choices)))
    models: list[str] = []
    if str(config.get("llm_provider", "")).lower() == "openrouter":
        models += [config.get("quick_think_llm"), config.get("deep_think_llm")]
    debate_provider = config.get("debate_llm_provider") or config.get("llm_provider")
    if str(debate_provider or "").lower() == "openrouter":
        models.append(config.get("debate_llm_model") or config.get("quick_think_llm"))
    return [m for m in dict.fromkeys(models) if m]


def format_report(data: Mapping[str, Any]) -> str:
    lines = [f"OpenRouter routing, generated {data.get('generated_at', '?')}"]
    for model, entry in data.get("models", {}).items():
        lines.append(f"\n{model}: primary={entry.get('primary')}  ({entry.get('reason')})")
        lines.append("  host                       $/1M mix   tok/s   uptime  quant   status")
        for c in entry.get("candidates", []):
            cost = f"{c['blended_cost']:.4f}" if not c.get("rejected") else "-"
            tps = f"{c['throughput_p50']:.0f}" if c.get("throughput_p50") else "-"
            up = f"{c['uptime']:.2f}" if c.get("uptime") is not None else "-"
            status = c.get("rejected") or ("PRIMARY" if c["tag"] == entry.get("primary") else "ok")
            lines.append(
                f"  {c['tag'][:26]:<26} {cost:>9} {tps:>7} {up:>8}  {c['quantization']:<6} {status}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", action="append", help="pinned OpenRouter model id (repeatable)")
    parser.add_argument(
        "--out", help=f"routing file (default ${ROUTING_FILE_ENV} or {DEFAULT_ROUTING_FILE})"
    )
    parser.add_argument("--speed-share", type=float, default=0.25)
    parser.add_argument("--min-uptime", type=float, default=99.0)
    parser.add_argument("--switch-threshold", type=float, default=0.10)
    args = parser.parse_args(argv)

    models = args.model
    if not models:
        from tradingagents.default_config import DEFAULT_CONFIG

        models = configured_models(DEFAULT_CONFIG)
    if not models:
        parser.error("no OpenRouter models given and none configured")
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        parser.error("OPENROUTER_API_KEY is not set")

    policy = RoutingPolicy(
        speed_share=args.speed_share,
        min_uptime=args.min_uptime,
        switch_threshold=args.switch_threshold,
    )
    data = refresh_routing(models, http_fetcher(key), policy, previous=load_routing(args.out))
    path = save_routing(data, args.out)
    print(format_report(data))
    print(f"\nwritten to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
