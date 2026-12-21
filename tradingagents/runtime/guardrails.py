"""Per-agent tool-loop limits, budgets, and payload logging.

Tool-call caps and repeat detection stop a logic loop. They are not retried.
Timeouts and cost budgets live on a thread-local ``AgentBudget`` so each agent
run, including a parallel analyst thread, has its own meter. Retry sleeps and
extra attempts charge that same budget.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
from dataclasses import dataclass

logger = logging.getLogger("tradingagents.tools")

MAX_TOOL_CALLS = 10
NEWS_MAX_TOOL_CALLS = 15
# Soft target in the News Analyst prompt. The hard cap stays at 15.
NEWS_TARGET_TOOL_CALLS = 8
MAX_IDENTICAL_TOOL_CALLS = 3
VALUATION_TIMEOUT_S = 300
RESEARCH_MANAGER_TIMEOUT_S = 300
DEFAULT_TIMEOUT_S = 180

_NEWS_QUERY_TOOLS = frozenset({
    "get_news",
    "get_global_news",
    "get_prediction_markets",
    "get_macro_indicators",
})

_local = threading.local()
_news_local = threading.local()


def begin_news_query_cache() -> None:
    """Start a News Analyst run. Identical normalized queries reuse the first result."""
    _news_local.cache = {}


def cached_news_query(name: str, args: dict, producer):
    """Return a cached news-tool payload when this run already issued the query."""
    cache = getattr(_news_local, "cache", None)
    key = normalize_news_query_key(name, args)
    if isinstance(cache, dict) and key in cache:
        return cache[key]
    result = producer()
    if isinstance(cache, dict):
        cache[key] = result
    return result


class BudgetExceeded(RuntimeError):
    """The agent ran past its timeout or cost budget. Not retried."""


@dataclass
class AgentBudget:
    """One agent's timeout, dollar budget, and token cap.

    ``usd_per_attempt`` is only the reservation for an attempt that never
    returns a usage payload (a transport error). A successful LLM response
    replaces that reservation with ``usage.cost``, or with tokens times the
    pinned model price when the provider omits cost. A missing cost is never
    recorded as a silent ``$0``.
    """

    timeout_s: float
    cost_budget: float
    usd_per_attempt: float
    token_budget: int = 0
    elapsed_s: float = 0.0
    spent_usd: float = 0.0
    attempts: int = 0
    tokens_used: int = 0
    cost_estimated: bool = False
    estimated_calls: int = 0
    unpriced_calls: int = 0

    def charge(self, seconds: float, *, attempts: int = 1) -> None:
        self.elapsed_s += max(0.0, seconds)
        self.attempts += attempts
        self.spent_usd += self.usd_per_attempt * attempts
        self._enforce()

    def settle_usage(self, observed: UsageCharge, result) -> None:
        """Count tokens and replace this attempt's reservation with real spend."""
        self.tokens_used += observed.tokens
        if self.token_budget and self.tokens_used > self.token_budget:
            raise BudgetExceeded(
                f"agent tokens {self.tokens_used} exceed {self.token_budget}"
            )
        meta = _metadata(result)
        if observed.cost is None:
            self.unpriced_calls += 1
            self.cost_estimated = True
            if meta is not None:
                meta["cost_estimated"] = True
                meta["cost_usd"] = None
            logger.warning(
                "usage.cost absent and no pinned model price; not recording $0"
            )
            return
        if observed.estimated:
            self.cost_estimated = True
            self.estimated_calls += 1
        self.spent_usd += float(observed.cost) - self.usd_per_attempt
        if meta is not None:
            meta["cost_estimated"] = observed.estimated
            meta["cost_usd"] = float(observed.cost)
        self._enforce()

    def _enforce(self) -> None:
        if self.elapsed_s > self.timeout_s:
            raise BudgetExceeded(
                f"agent timeout {self.elapsed_s:.2f}s exceeds {self.timeout_s:.2f}s "
                f"after {self.attempts} attempt(s)"
            )
        if self.spent_usd > self.cost_budget:
            raise BudgetExceeded(
                f"agent cost ${self.spent_usd:.4f} exceeds ${self.cost_budget:.4f} "
                f"after {self.attempts} attempt(s)"
            )


def timeout_for_agent(name: str, guards: dict | None = None) -> float:
    """Valuation Analyst and Research Manager run to 300s. Every other agent keeps the shared timeout."""
    guards = guards or {}
    label = str(name or "").strip().lower().replace(" ", "_")
    if label in {"valuation", "valuation_analyst"}:
        return float(guards.get("valuation_timeout_s", VALUATION_TIMEOUT_S))
    if label in {"research_manager"}:
        return float(guards.get("research_manager_timeout_s", RESEARCH_MANAGER_TIMEOUT_S))
    return float(guards.get("timeout_s", DEFAULT_TIMEOUT_S))


def activate_agent_budget(name: str, config: dict | None = None) -> AgentBudget:
    """Install this thread's budget from ``config['agent_guardrails']``."""
    guards = {}
    if isinstance(config, dict):
        raw = config.get("agent_guardrails")
        if isinstance(raw, dict):
            guards = raw
    budget = AgentBudget(
        timeout_s=timeout_for_agent(name, guards),
        cost_budget=float(guards.get("cost_budget_usd", 2.0)),
        usd_per_attempt=float(guards.get("usd_per_attempt", 0.0)),
        token_budget=int(guards.get("token_budget", 0) or 0),
    )
    _local.budget = budget
    _local.agent = name
    return budget


def current_budget() -> AgentBudget | None:
    return getattr(_local, "budget", None)


def clear_agent_budget() -> None:
    _local.budget = None
    _local.agent = None


def _takes_config(node) -> bool:
    try:
        return "config" in inspect.signature(node).parameters
    except (TypeError, ValueError):
        return False


def bind_node(name: str, node, config: dict | None):
    """Wrap a graph node so its thread carries that agent's budget.

    Plain functions are called as functions. A LangGraph ``ToolNode`` is a
    ``Runnable`` that is not callable, so it has to be entered through
    ``invoke`` or the graph raises ``TypeError: object is not callable``.
    The LangGraph ``config`` argument is forwarded when the node accepts it.
    """

    def wrapped(state, config=None, **kwargs):
        activate_agent_budget(name, guard_config)
        if not callable(node) and hasattr(node, "invoke"):
            return node.invoke(state, config, **kwargs)
        if _takes_config(node):
            return node(state, config, **kwargs)
        return node(state, **kwargs)

    guard_config = config
    wrapped.__name__ = getattr(node, "__name__", name)
    return wrapped


def tool_signature(call) -> tuple[str, str]:
    """Identity of a tool call: name plus canonical arguments."""
    if isinstance(call, dict):
        name = call.get("name")
        args = call.get("args")
    else:
        name = getattr(call, "name", None)
        args = getattr(call, "args", None)
    return str(name), json.dumps(args, sort_keys=True, default=str)


def normalize_news_query_key(name: str, args) -> tuple[str, str]:
    """Normalized search-query identity for News Analyst dedupe."""
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except json.JSONDecodeError:
            parsed = {"_raw": args}
        args = parsed
    cleaned = {}
    if isinstance(args, dict):
        for key, value in args.items():
            if isinstance(value, str):
                cleaned[str(key)] = " ".join(value.strip().lower().split())
            else:
                cleaned[str(key)] = value
    else:
        cleaned = args
    return str(name), json.dumps(cleaned, sort_keys=True, default=str)


def _effective_call_keys(calls: list[tuple[str, str]], *, dedupe_news_queries: bool) -> list[tuple[str, str]]:
    if not dedupe_news_queries:
        return list(calls)
    keys = []
    seen_news = set()
    for name, raw_args in calls:
        if name in _NEWS_QUERY_TOOLS:
            key = normalize_news_query_key(name, raw_args)
            if key in seen_news:
                continue
            seen_news.add(key)
            keys.append(key)
        else:
            keys.append((name, raw_args))
    return keys


def _calls_in(messages) -> list[tuple[str, str]]:
    found = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            found.append(tool_signature(call))
    return found


def tool_loop_stop_reason(
    messages,
    *,
    max_calls: int = MAX_TOOL_CALLS,
    max_identical: int = MAX_IDENTICAL_TOOL_CALLS,
    dedupe_news_queries: bool = False,
) -> str | None:
    """Why the next tool round must not run.

    The current assistant message is the round about to execute. Three
    identical calls are allowed; the fourth is refused. Ten tool calls are
    allowed; the eleventh is refused. A logic loop is not an HTTP retry.
    News Analyst passes ``dedupe_news_queries`` so a repeated identical
    search does not burn the cap.
    """
    if not messages:
        return None
    last = messages[-1]
    pending = [tool_signature(call) for call in (getattr(last, "tool_calls", None) or [])]
    if not pending:
        return None
    history = _calls_in(messages[:-1])
    counted_pending = _effective_call_keys(history + pending, dedupe_news_queries=dedupe_news_queries)
    if len(counted_pending) > max_calls:
        return "max_tool_calls"
    for signature in pending:
        if history.count(signature) >= max_identical:
            return "identical_tool_call"
    return None


def _as_cost(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


@dataclass
class UsageCharge:
    """Spend taken from one LLM response. ``is_usage`` is false for HTTP bodies."""

    cost: float | None
    estimated: bool
    tokens: int
    is_usage: bool


def _metadata(result) -> dict | None:
    meta = getattr(result, "response_metadata", None)
    if isinstance(meta, dict):
        return meta
    return None


def _usage_blob(result) -> dict | None:
    meta = _metadata(result) or {}
    for key in ("token_usage", "usage"):
        nested = meta.get(key)
        if isinstance(nested, dict):
            return nested
    usage_meta = getattr(result, "usage_metadata", None)
    if isinstance(usage_meta, dict) and any(
        key in usage_meta for key in ("input_tokens", "output_tokens", "total_tokens", "cost")
    ):
        return usage_meta
    extra = getattr(result, "additional_kwargs", None)
    if isinstance(extra, dict):
        for key in ("token_usage", "usage"):
            nested = extra.get(key)
            if isinstance(nested, dict):
                return nested
    return None


def _int_field(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _token_total(usage: dict) -> int:
    prompt = _int_field(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _int_field(usage.get("completion_tokens", usage.get("output_tokens")))
    total = _int_field(usage.get("total_tokens"))
    return max(total, prompt + completion)


def _model_name(result) -> str:
    meta = _metadata(result) or {}
    name = meta.get("model_name") or meta.get("model") or ""
    return str(name).split(":", 1)[0]


def pinned_token_prices(model: str) -> tuple[float, float, float] | None:
    """USD per token ``(input, output, cache_read)`` for the pinned host.

    Prices in the routing file are USD per million tokens, taken from the
    primary candidate of the pinned model. ``None`` means there is no price
    to estimate from. A zero price is not a usable price.
    """
    if not model:
        return None
    from tradingagents.llm_clients.openrouter_routing import load_routing

    models = (load_routing().get("models") or {})
    entry = models.get(model)
    if not isinstance(entry, dict):
        return None
    candidates = entry.get("candidates") or []
    primary = entry.get("primary")
    chosen = next((c for c in candidates if c.get("tag") == primary), None)
    if chosen is None and candidates:
        chosen = candidates[0]
    if not isinstance(chosen, dict):
        return None
    price_in = float(chosen.get("price_in") or 0.0)
    price_out = float(chosen.get("price_out") or 0.0)
    price_cache = float(chosen.get("price_cache_read") or 0.0)
    if price_in <= 0 and price_out <= 0:
        return None
    million = 1_000_000.0
    return price_in / million, price_out / million, price_cache / million


def account_usage(result) -> UsageCharge:
    """Reported ``usage.cost``, else tokens times the pinned model price.

    A present cost, including ``0``, is the provider's number and is not
    estimated. When cost is absent and a pinned price exists, the estimate
    is marked ``estimated``. When neither cost nor a price exists, ``cost``
    stays ``None`` so the caller does not record ``$0``.
    """
    usage = _usage_blob(result)
    if usage is None:
        return UsageCharge(None, False, 0, False)
    tokens = _token_total(usage)
    reported = _as_cost(usage.get("cost"))
    if reported is not None:
        return UsageCharge(reported, False, tokens, True)
    prices = pinned_token_prices(_model_name(result))
    prompt = _int_field(usage.get("prompt_tokens", usage.get("input_tokens")))
    completion = _int_field(usage.get("completion_tokens", usage.get("output_tokens")))
    if prices is None or (prompt == 0 and completion == 0 and tokens == 0):
        return UsageCharge(None, True, tokens, True)
    price_in, price_out, price_cache = prices
    details = usage.get("prompt_tokens_details") or usage.get("input_token_details") or {}
    cached = _int_field(details.get("cached_tokens") or details.get("cache_read")) if isinstance(details, dict) else 0
    uncached = max(0, prompt - cached)
    estimated = uncached * price_in + cached * price_cache + completion * price_out
    return UsageCharge(estimated, True, tokens, True)


def log_tool_call(name, args) -> None:
    logger.info(
        "tool_call name=%s args=%s",
        name,
        json.dumps(args, sort_keys=True, default=str),
    )


def log_tool_result(name, payload) -> None:
    logger.info("tool_result name=%s payload=%s", name, payload)


def log_tool_error(name, error) -> None:
    logger.info("tool_error name=%s error=%s", name, error)
