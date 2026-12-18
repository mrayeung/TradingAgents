"""Per-agent model routing: YAML resolution, lanes, backups and graph wiring."""

from __future__ import annotations

from pathlib import Path

import pytest

from tradingagents.llm_clients import agent_models as am

REPO_YAML = Path(__file__).resolve().parents[1] / "config" / "agent_models.yaml"
FLASH = "deepseek/deepseek-v4.1-flash-1214"
PRO = "deepseek/deepseek-v4-pro-0813"
NEON = "google/gemini-4-neon-20261118"
SOL = "openai/gpt-6.2-sol-20261117"


@pytest.fixture
def spec():
    return am.load_spec(REPO_YAML)


def test_repo_yaml_research_lane(spec):
    got = am.resolve_all(spec, "research")
    assert set(got) == set(am.AGENT_SLOTS)
    assert got["market_analyst"].model == FLASH and got["market_analyst"].reasoning == "off"
    assert got["fundamentals_analyst"].reasoning == "low"
    assert got["bull_researcher"].model == FLASH and got["bull_researcher"].reasoning == "low"
    assert got["research_manager"].model == PRO and got["research_manager"].reasoning == "high"
    pm = got["portfolio_manager"]
    assert (pm.model, pm.fallback_models, pm.reasoning) == (NEON, (SOL,), "high")
    assert got["portfolio_construction"].model == PRO
    assert all(c.provider == "openrouter" for c in got.values())


def test_repo_yaml_desk_lane(spec):
    got = am.resolve_all(spec, "desk")
    assert got["research_manager"].reasoning == "off"
    assert got["valuation_analyst"].reasoning == "off"
    assert got["fundamentals_analyst"].reasoning == "off"
    assert got["portfolio_manager"].reasoning == "low"
    assert got["portfolio_manager"].fallback_models == (SOL,)
    assert got["bull_researcher"].reasoning == "low"


def test_lane_from_terminal_mode():
    assert am.lane_for({"terminal_mode": "trading_desk"}) == "desk"
    assert am.lane_for({"terminal_mode": "research"}) == "research"
    assert am.lane_for({}) == "research"


def test_bare_off_reads_as_off():
    spec = {
        "slots": {
            "quick": {"model": "a", "reasoning": False},
            "debate": {"model": "b"},
            "deep": {"model": "c"},
        }
    }
    am.validate_spec(spec)
    assert am.resolve("market_analyst", spec).reasoning == "off"


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"slots": {"quick": {"model": "a"}, "debate": {"model": "b"}}}, "missing a model: deep"),
        ({"agents": {"chief_wizard": {"model": "x"}}}, "unknown agent"),
        ({"agents": {"trader": {"reasoning": "extreme"}}}, "reasoning 'extreme'"),
        ({"agents": {"trader": {"fallback_models": "x"}}}, "must be a list"),
        ({"lanes": {"overnight": {}}}, "unknown lane"),
        ({"lanes": {"desk": {"turbo": {}}}}, "unknown key"),
    ],
)
def test_validation_errors(bad, message):
    spec = {"slots": {s: {"model": s} for s in am.SLOTS}, **bad}
    if "slots" in bad:
        spec["slots"] = bad["slots"]
    with pytest.raises(am.AgentModelsError, match=message):
        am.validate_spec(spec)


def test_alias_social_media_analyst(spec):
    assert am.resolve("social_media_analyst", spec).agent == "sentiment_analyst"


def test_client_kwargs_per_provider():
    orr = am.AgentModel("pm", "deep", "openrouter", NEON, "high", (SOL,))
    kw = am.client_kwargs(orr, {"callbacks": ["cb"], "reasoning_effort": "max"})
    assert kw == {
        "callbacks": ["cb"],
        "openrouter_reasoning": "high",
        "fallback_models": [SOL],
        "max_tokens": 16384,
    }
    google = am.AgentModel("pm", "deep", "google", "gemini", "low")
    assert am.client_kwargs(google) == {"thinking_level": "low"}
    off = am.AgentModel("x", "quick", "openai", "gpt", "off")
    assert am.client_kwargs(off) == {}


def test_factory_shares_clients(spec, monkeypatch):
    built = []

    class FakeClient:
        def __init__(self, provider, model, base_url=None, **kw):
            built.append(
                (model, kw.get("openrouter_reasoning"), tuple(kw.get("fallback_models", ())))
            )

        def get_llm(self):
            return built[-1]

    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", FakeClient)
    f = am.AgentLLMFactory(spec, "research")
    for agent in am.AGENT_SLOTS:
        f.llm(agent)
    # flash/off, flash/low, pro/high, neon(+sol)/high
    assert sorted(set(built)) == sorted(
        {(FLASH, "off", ()), (FLASH, "low", ()), (PRO, "high", ()), (NEON, "high", (SOL,))}
    )
    assert f.llm("trader") is f.llm("market_analyst")
    assert f.slot_llm("deep") == (PRO, "high", ())


def test_openrouter_models_include_backups(spec):
    from tradingagents.llm_clients.openrouter_routing import configured_models

    assert set(configured_models({"agent_models_path": str(REPO_YAML)})) == {FLASH, PRO, NEON, SOL}


def test_openrouter_request_body(monkeypatch, tmp_path):
    from tradingagents.llm_clients.openai_client import OpenAIClient

    monkeypatch.setenv("TRADINGAGENTS_OPENROUTER_AUTO_ROUTING", "0")
    monkeypatch.setenv("TRADINGAGENTS_OPENROUTER_ROUTING_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    pm = OpenAIClient(
        NEON, provider="openrouter", openrouter_reasoning="high", fallback_models=[SOL]
    ).get_llm()
    assert pm.extra_body["models"] == [NEON, SOL]
    assert pm.extra_body["reasoning"] == {"effort": "high"}
    assert pm.extra_body["provider"]["zdr"] is True
    quick = OpenAIClient(FLASH, provider="openrouter", openrouter_reasoning="off").get_llm()
    assert quick.extra_body["reasoning"] == {"enabled": False}
    assert "models" not in quick.extra_body


def test_graph_setup_uses_agent_llm():
    from tradingagents.graph.setup import GraphSetup

    plain = GraphSetup("quick", "deep", "debate", {}, None)
    assert plain._llm("portfolio_manager", "deep") == "deep"
    routed = GraphSetup("quick", "deep", "debate", {}, None, agent_llm=lambda a: f"llm:{a}")
    assert routed._llm("portfolio_manager", "deep") == "llm:portfolio_manager"


def test_disabled_without_path(monkeypatch):
    monkeypatch.delenv(am.AGENT_MODELS_ENV, raising=False)
    assert am.AgentLLMFactory.from_config({"agent_models_path": None}) is None


def test_graph_skips_default_slot_clients_when_yaml_on(monkeypatch):
    """With agent_models on, the config's default models (e.g. gpt-5.5) are never built."""
    import tradingagents.graph.trading_graph as tg

    built = []

    class FakeClient:
        def __init__(self, provider, model, base_url=None, **kw):
            built.append(model)

        def get_llm(self):
            return f"llm:{built[-1]}"

    monkeypatch.setattr(tg, "create_llm_client", FakeClient)
    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", FakeClient)
    monkeypatch.setattr(tg.TradingAgentsGraph, "_create_tool_nodes", lambda self: {})

    class StopAfterModels(Exception):
        pass

    def stop(self):
        raise StopAfterModels

    monkeypatch.setattr(tg, "TradingMemoryLog", lambda cfg: stop(None))
    config = {
        **tg.DEFAULT_CONFIG,
        "agent_models_path": str(REPO_YAML),
        "deep_think_llm": "gpt-5.5",
        "quick_think_llm": "gpt-5.4-mini",
    }
    with pytest.raises(StopAfterModels):
        tg.TradingAgentsGraph(config=config)
    assert "gpt-5.5" not in built and "gpt-5.4-mini" not in built
    assert set(built) <= {FLASH, PRO, NEON}
