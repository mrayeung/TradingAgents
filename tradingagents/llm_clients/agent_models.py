"""Per-agent model routing from ``config/agent_models.yaml``.

Each agent has a default *slot* (quick / debate / deep). The YAML gives every
slot a model and reasoning level, then lets individual agents override any of
model, provider, reasoning or backup models. A *lane* (research or desk,
picked from ``terminal_mode``) can override slots and agents again, so the
desk can run with less reasoning than overnight research.

Resolution, later wins:  slot  →  lane slot  →  agent  →  lane agent

Enabled when ``config["agent_models_path"]`` (or env
``TRADINGAGENTS_AGENT_MODELS``) points at a YAML file; otherwise the graph
keeps its three fixed slots exactly as before.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AGENT_MODELS_ENV = "TRADINGAGENTS_AGENT_MODELS"
REASONING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh")
HIGH_REASONING_LEVELS = {"high", "xhigh", "max"}
HIGH_REASONING_MAX_TOKENS = 16384
SLOTS = ("quick", "debate", "deep")

# Every LLM agent and the slot it used before per-agent routing existed.
AGENT_SLOTS: dict[str, str] = {
    "market_analyst": "quick",
    "sentiment_analyst": "quick",
    "news_analyst": "quick",
    "fundamentals_analyst": "quick",
    "valuation_analyst": "deep",
    "market_technician": "quick",
    "bull_researcher": "debate",
    "bear_researcher": "debate",
    "research_manager": "deep",
    "trader": "quick",
    "aggressive_debator": "debate",
    "neutral_debator": "debate",
    "conservative_debator": "debate",
    "portfolio_manager": "deep",
    "portfolio_construction": "deep",
    "rebalancing": "quick",
    "reflection": "quick",
    "signal_processing": "quick",
}
ALIASES = {"social_media_analyst": "sentiment_analyst", "social": "sentiment_analyst"}
LANE_ALIASES = {"trading_desk": "desk", "desk": "desk", "research": "research"}


class AgentModelsError(ValueError):
    """The agent_models YAML is malformed."""


@dataclass(frozen=True)
class AgentModel:
    agent: str
    slot: str
    provider: str
    model: str
    reasoning: str = "off"
    fallback_models: tuple[str, ...] = field(default_factory=tuple)
    base_url: str | None = None

    @property
    def cache_key(self) -> tuple:
        return (self.provider, self.model, self.reasoning, self.fallback_models, self.base_url)


def _merge(base: dict[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    if override:
        base.update({k: v for k, v in override.items() if v is not None})
    return base


def canonical_agent(name: str) -> str:
    return ALIASES.get(name, name)


def lane_for(config: Mapping[str, Any] | None) -> str:
    mode = str((config or {}).get("terminal_mode") or "research").lower()
    return LANE_ALIASES.get(mode, "research")


def load_spec(path: str | os.PathLike) -> dict[str, Any]:
    import yaml

    data = yaml.safe_load(Path(path).read_text()) or {}
    validate_spec(data)
    return data


def _norm_reasoning(value: Any) -> Any:
    return "off" if value is False else value  # YAML 1.1 reads a bare `off` as False


def _check_body(where: str, body: Any) -> None:
    if body is None:
        return
    if not isinstance(body, Mapping):
        raise AgentModelsError(f"{where}: expected a mapping, got {type(body).__name__}")
    reasoning = _norm_reasoning(body.get("reasoning"))
    if reasoning is not None and str(reasoning) not in REASONING_LEVELS:
        raise AgentModelsError(
            f"{where}: reasoning {reasoning!r} not one of {', '.join(REASONING_LEVELS)}"
        )
    fallbacks = body.get("fallback_models")
    if fallbacks is not None and not isinstance(fallbacks, list):
        raise AgentModelsError(f"{where}: fallback_models must be a list")


def _check_agents(where: str, agents: Mapping[str, Any] | None) -> None:
    for name, body in (agents or {}).items():
        if canonical_agent(name) not in AGENT_SLOTS:
            raise AgentModelsError(f"{where}.{name}: unknown agent")
        _check_body(f"{where}.{name}", body)


def validate_spec(spec: Mapping[str, Any]) -> None:
    slots = spec.get("slots") or {}
    missing = [s for s in SLOTS if not (slots.get(s) or {}).get("model")]
    if missing:
        raise AgentModelsError(f"slots missing a model: {', '.join(missing)}")
    for name, body in slots.items():
        if name not in SLOTS:
            raise AgentModelsError(f"slots.{name}: unknown slot (use {', '.join(SLOTS)})")
        _check_body(f"slots.{name}", body)
    _check_agents("agents", spec.get("agents"))
    for lane, body in (spec.get("lanes") or {}).items():
        if lane not in LANE_ALIASES:
            raise AgentModelsError(f"lanes.{lane}: unknown lane (use research or desk)")
        for key, value in (body or {}).items():
            if key == "agents":
                _check_agents(f"lanes.{lane}.agents", value)
            elif key in SLOTS:
                _check_body(f"lanes.{lane}.{key}", value)
            else:
                raise AgentModelsError(f"lanes.{lane}.{key}: unknown key")


def resolve(agent: str, spec: Mapping[str, Any], lane: str = "research") -> AgentModel:
    name = canonical_agent(agent)
    slot = AGENT_SLOTS.get(name, "quick")
    lane_body = (spec.get("lanes") or {}).get(lane) or {}
    if not lane_body and lane == "desk":
        lane_body = (spec.get("lanes") or {}).get("trading_desk") or {}

    merged: dict[str, Any] = {"provider": spec.get("provider", "openrouter")}
    _merge(merged, (spec.get("slots") or {}).get(slot))
    _merge(merged, lane_body.get(slot))
    _merge(merged, (spec.get("agents") or {}).get(name))
    _merge(merged, (lane_body.get("agents") or {}).get(name))

    reasoning = _norm_reasoning(merged.get("reasoning", "off"))
    return AgentModel(
        agent=name,
        slot=slot,
        provider=str(merged["provider"]).lower(),
        model=str(merged["model"]),
        reasoning=str(reasoning),
        fallback_models=tuple(merged.get("fallback_models") or ()),
        base_url=merged.get("base_url"),
    )


def resolve_all(spec: Mapping[str, Any], lane: str = "research") -> dict[str, AgentModel]:
    return {agent: resolve(agent, spec, lane) for agent in AGENT_SLOTS}


def openrouter_models(choices: Iterable[AgentModel]) -> list[str]:
    """Every OpenRouter model (primary and backup) the choices can call."""
    models: list[str] = []
    for choice in choices:
        if choice.provider == "openrouter":
            models += [choice.model, *choice.fallback_models]
    return list(dict.fromkeys(models))


def spec_path(config: Mapping[str, Any] | None) -> str | None:
    return (config or {}).get("agent_models_path") or os.environ.get(AGENT_MODELS_ENV) or None


def client_kwargs(
    choice: AgentModel, base_kwargs: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Translate a resolved choice into ``create_llm_client`` kwargs."""
    kwargs = dict(base_kwargs or {})
    kwargs.pop("reasoning_effort", None)
    kwargs.pop("thinking_level", None)
    if choice.reasoning in HIGH_REASONING_LEVELS:
        # High effort can spend an 8192-token cap entirely on reasoning and
        # return an empty report. Pro nodes get a larger completion budget.
        token_key = "max_output_tokens" if choice.provider == "google" else "max_tokens"
        current = kwargs.get(token_key) or kwargs.get("max_tokens") or 0
        try:
            current_n = int(current)
        except (TypeError, ValueError):
            current_n = 0
        if current_n < HIGH_REASONING_MAX_TOKENS:
            kwargs[token_key] = HIGH_REASONING_MAX_TOKENS
        if token_key != "max_tokens":
            kwargs.pop("max_tokens", None)
    if choice.provider == "openrouter":
        kwargs["openrouter_reasoning"] = choice.reasoning
        if choice.fallback_models:
            kwargs["fallback_models"] = list(choice.fallback_models)
    elif choice.reasoning != "off":
        if choice.provider == "google":
            kwargs["thinking_level"] = choice.reasoning
        elif choice.provider in ("openai", "xai", "deepseek"):
            kwargs["reasoning_effort"] = choice.reasoning
    return kwargs


class AgentLLMFactory:
    """Build one LLM per distinct (provider, model, reasoning, backups)."""

    def __init__(
        self,
        spec: Mapping[str, Any],
        lane: str = "research",
        base_kwargs: Mapping[str, Any] | None = None,
    ):
        self.spec = spec
        self.lane = lane
        self.base_kwargs = dict(base_kwargs or {})
        self._cache: dict[tuple, Any] = {}
        self.choices = resolve_all(spec, lane)

    @classmethod
    def from_config(
        cls, config: Mapping[str, Any], base_kwargs: Mapping[str, Any] | None = None
    ) -> AgentLLMFactory | None:
        path = spec_path(config)
        if not path:
            return None
        return cls(load_spec(path), lane_for(config), base_kwargs)

    def choice(self, agent: str) -> AgentModel:
        name = canonical_agent(agent)
        return self.choices.get(name) or resolve(name, self.spec, self.lane)

    def llm(self, agent: str) -> Any:
        choice = self.choice(agent)
        if choice.cache_key not in self._cache:
            from .factory import create_llm_client

            client = create_llm_client(
                provider=choice.provider,
                model=choice.model,
                base_url=choice.base_url,
                **client_kwargs(choice, self.base_kwargs),
            )
            self._cache[choice.cache_key] = client.get_llm()
        return self._cache[choice.cache_key]

    def slot_llm(self, slot: str) -> Any:
        representative = next(a for a, s in AGENT_SLOTS.items() if s == slot)
        base = resolve(representative, {**self.spec, "agents": {}}, self.lane)
        if base.cache_key not in self._cache:
            from .factory import create_llm_client

            client = create_llm_client(
                provider=base.provider,
                model=base.model,
                base_url=base.base_url,
                **client_kwargs(base, self.base_kwargs),
            )
            self._cache[base.cache_key] = client.get_llm()
        return self._cache[base.cache_key]

    def openrouter_models(self) -> list[str]:
        return openrouter_models(self.choices.values())

    def summary(self) -> str:
        rows = [f"agent models ({self.lane} lane):"]
        for agent, c in self.choices.items():
            backup = f" -> {', '.join(c.fallback_models)}" if c.fallback_models else ""
            rows.append(f"  {agent:<24} {c.model}{backup}  [reasoning {c.reasoning}]")
        return "\n".join(rows)
