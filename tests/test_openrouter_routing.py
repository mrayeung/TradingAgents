"""Daily OpenRouter host selection: gates, top-quartile speed, cheapest, hysteresis."""

from __future__ import annotations

import json

import pytest

from tradingagents.llm_clients import openrouter_routing as r

MODEL = "deepseek/deepseek-v4.1-flash-1214"
PERMASLUG = "deepseek/deepseek-v4.1-flash-20261214"


def ep(
    tag,
    tps,
    price_in,
    price_out,
    cache=0.003,
    uptime=99.9,
    quant="fp8",
    status=0,
    params=("tools", "reasoning", "max_tokens"),
    per_token=False,
):
    scale = 1e-6 if per_token else 1.0
    return {
        "tag": tag,
        "provider_name": tag.split("/")[0].title(),
        "model_id": PERMASLUG,
        "quantization": quant,
        "status": status,
        "uptime_last_1d": uptime,
        "uptime_last_30m": uptime,
        "throughput_last_30m": {"p50": tps, "p75": tps * 0.8, "p90": tps * 0.6, "p99": tps * 0.3},
        "latency_last_30m": {"p50": 400, "p75": 500, "p90": 700, "p99": 900},
        "supported_parameters": list(params),
        "pricing": {
            "prompt": str(price_in * scale),
            "completion": str(price_out * scale),
            "input_cache_read": str(cache * scale),
        },
    }


# 12 hosts; the top quartile by speed is 3 hosts: ultra (648), fast (528), mid-a (245).
ENDPOINTS = [
    ep("ultra", 648, 0.375, 1.50, cache=0.0075),
    ep("fast", 528, 0.25, 1.00, cache=0.005),
    ep("mid-a", 245, 0.05, 0.90),
    ep("mid-b", 201, 0.018, 0.20),  # cheapest overall, but not top-quartile speed
    ep("mid-c", 194, 0.088, 0.698),
    ep("mid-d", 192, 0.08, 0.10),
    ep("slow-a", 174, 0.10, 0.40),
    ep("slow-b", 168, 0.10, 0.50),
    ep("slow-c", 152, 0.036, 0.50),
    ep("q4-host", 900, 0.01, 0.05, quant="fp4"),  # fastest + cheapest, but quantized
    ep("flaky", 800, 0.01, 0.05, uptime=97.5),  # fails the uptime gate
    ep("retains", 700, 0.01, 0.05),  # not on the ZDR list
]
ZDR = [{"model_id": PERMASLUG, "tag": e["tag"]} for e in ENDPOINTS if e["tag"] != "retains"]


def fetcher(endpoints=ENDPOINTS, zdr=ZDR):
    def fetch(path):
        if path == "/endpoints/zdr":
            return {"data": zdr}
        assert path == f"/models/{MODEL}/endpoints"
        return {"data": {"id": MODEL, "endpoints": endpoints}}

    return fetch


def candidates(policy=None):
    return r.build_candidates(ENDPOINTS, r.zdr_keys(ZDR), policy or r.RoutingPolicy())


def test_gates_reject_quantized_flaky_and_non_zdr():
    reasons = {c.tag: c.rejected for c in candidates()}
    assert reasons["q4-host"] == "quantized (fp4)"
    assert reasons["flaky"].startswith("uptime 97.50%")
    assert reasons["retains"] == "not ZDR"
    assert all(reasons[t] is None for t in ("ultra", "fast", "mid-a", "mid-b"))


def test_cheapest_within_top_quartile_of_speed():
    route = r.select_route(MODEL, candidates(), r.RoutingPolicy())
    # 9 eligible -> ceil(9 * 0.25) = 3 fastest: ultra, fast, mid-a. mid-a is cheapest of those,
    # even though mid-b is cheaper overall (it isn't fast enough).
    assert route.primary == "mid-a"
    assert route.order[:3] == ["mid-a", "ultra", "fast"]
    assert set(route.order) == {
        "ultra",
        "fast",
        "mid-a",
        "mid-b",
        "mid-c",
        "mid-d",
        "slow-a",
        "slow-b",
        "slow-c",
    }
    assert "fastest 3 of 9" in route.reason


def test_uptime_exactly_99_passes():
    cands = r.build_candidates(
        [ep("edge", 300, 0.1, 0.4, uptime=99.0)], {(PERMASLUG, "edge")}, r.RoutingPolicy()
    )
    assert cands[0].rejected is None


def test_missing_stats_and_degraded_are_rejected():
    eps = [
        {**ep("nostats", 300, 0.1, 0.4), "throughput_last_30m": None},
        {**ep("noup", 300, 0.1, 0.4), "uptime_last_1d": None, "uptime_last_30m": None},
        ep("down", 300, 0.1, 0.4, status=-2),
        ep("notools", 300, 0.1, 0.4, params=("max_tokens",)),
    ]
    zdr = {(PERMASLUG, e["tag"]) for e in eps}
    reasons = {c.tag: c.rejected for c in r.build_candidates(eps, zdr, r.RoutingPolicy())}
    assert reasons == {
        "nostats": "no throughput data",
        "noup": "no uptime data",
        "down": "degraded status -2",
        "notools": "missing tools",
    }


def test_per_token_prices_are_normalised_to_per_million():
    cands = r.build_candidates(
        [ep("pt", 300, 0.15, 0.60, per_token=True)], {(PERMASLUG, "pt")}, r.RoutingPolicy()
    )
    assert cands[0].price_in == pytest.approx(0.15)
    assert cands[0].price_out == pytest.approx(0.60)


def test_blended_cost_weights_cached_input():
    mix = r.TokenMix(uncached_input=0.5, cached_input=0.3, output=0.2)
    assert r.blended_cost(1.0, 2.0, 0.1, mix) == pytest.approx(0.5 + 0.03 + 0.4)
    # no cache price -> cached tokens billed at the input price
    assert r.blended_cost(1.0, 2.0, 0.0, mix) == pytest.approx(0.5 + 0.3 + 0.4)


def test_hysteresis_keeps_incumbent_for_small_saving():
    eps = [
        ep("a", 500, 0.100, 0.40),
        ep("b", 490, 0.095, 0.38),
        ep("c", 100, 0.01, 0.01),
        ep("d", 90, 0.01, 0.01),
        ep("e", 80, 0.01, 0.01),
        ep("f", 70, 0.01, 0.01),
        ep("g", 60, 0.01, 0.01),
        ep("h", 50, 0.01, 0.01),
    ]
    zdr = {(PERMASLUG, e["tag"]) for e in eps}
    cands = r.build_candidates(eps, zdr, r.RoutingPolicy())
    kept = r.select_route(MODEL, cands, r.RoutingPolicy(), previous_primary="a")
    assert kept.primary == "a" and kept.reason.startswith("kept a")
    switched = r.select_route(
        MODEL, cands, r.RoutingPolicy(switch_threshold=0.01), previous_primary="a"
    )
    assert switched.primary == "b"


def test_no_eligible_host_falls_back_to_zdr_throughput_sort():
    route = r.select_route(MODEL, [], r.RoutingPolicy())
    assert route.primary is None
    assert route.provider_prefs() == {
        "zdr": True,
        "allow_fallbacks": True,
        "quantizations": list(r.ALLOWED_QUANTIZATIONS),
        "sort": "throughput",
    }


def test_refresh_writes_file_and_client_prefs(tmp_path):
    path = tmp_path / "routing.json"
    data = r.ensure_routing([MODEL], path=path, fetch=fetcher())
    assert json.loads(path.read_text())["models"][MODEL]["primary"] == "mid-a"
    prefs = r.provider_prefs_for(MODEL + ":nitro", path=path)
    assert prefs["zdr"] is True and prefs["order"][0] == "mid-a"
    assert "fp4" not in prefs["quantizations"]
    # fresh file -> no refetch
    assert r.ensure_routing([MODEL], path=path, fetch=lambda p: pytest.fail("refetched")) == data


def test_failed_fetch_keeps_previous_route(tmp_path):
    path = tmp_path / "routing.json"
    r.ensure_routing([MODEL], path=path, fetch=fetcher())
    previous = r.load_routing(path)
    previous["generated_at"] = "2000-01-01T00:00:00+00:00"
    previous["models"][MODEL]["generated_at"] = "2000-01-01T00:00:00+00:00"
    r.save_routing(previous, path)

    def broken(p):
        if p == "/endpoints/zdr":
            return {"data": ZDR}
        raise TimeoutError("down")

    data = r.ensure_routing([MODEL], path=path, fetch=broken)
    assert data["models"][MODEL]["primary"] == "mid-a"
    assert data["models"][MODEL]["stale"] is True


def test_prefs_without_file_still_require_zdr(tmp_path):
    prefs = r.provider_prefs_for(MODEL, path=tmp_path / "missing.json")
    assert prefs == {"sort": "throughput", "zdr": True, "allow_fallbacks": True}


def test_openrouter_client_sends_routing(tmp_path, monkeypatch):
    from tradingagents.llm_clients.openai_client import OpenAIClient

    path = tmp_path / "routing.json"
    r.ensure_routing([MODEL], path=path, fetch=fetcher())
    monkeypatch.setenv(r.ROUTING_FILE_ENV, str(path))
    monkeypatch.setenv("TRADINGAGENTS_OPENROUTER_AUTO_ROUTING", "0")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    llm = OpenAIClient(MODEL, provider="openrouter").get_llm()
    assert llm.extra_body["provider"]["order"][0] == "mid-a"
    assert llm.extra_body["provider"]["zdr"] is True


def test_configured_models_reads_slots():
    cfg = {
        "llm_provider": "openrouter",
        "quick_think_llm": MODEL,
        "deep_think_llm": "deepseek/deepseek-v4-pro",
        "debate_llm_provider": None,
        "debate_llm_model": None,
    }
    assert r.configured_models(cfg) == [MODEL, "deepseek/deepseek-v4-pro"]
    assert r.configured_models({**cfg, "llm_provider": "openai"}) == []


OTHER = "google/gemini-4-neon-20261118"


def two_model_fetcher():
    def fetch(path):
        if path == "/endpoints/zdr":
            zdr = ZDR + [{"model_id": OTHER, "tag": "google-vertex"}]
            return {"data": zdr}
        if path == f"/models/{OTHER}/endpoints":
            other = {**ep("google-vertex", 140, 3.0, 15.0), "model_id": OTHER}
            return {"data": {"id": OTHER, "endpoints": [other]}}
        return fetcher()(path)

    return fetch


def test_separate_refreshes_do_not_overwrite_each_other(tmp_path):
    path = tmp_path / "routing.json"
    r.ensure_routing([MODEL], path=path, fetch=two_model_fetcher())
    r.ensure_routing([OTHER], path=path, fetch=two_model_fetcher())
    models = r.load_routing(path)["models"]
    assert set(models) == {MODEL, OTHER}
    assert models[MODEL]["primary"] == "mid-a"
    assert models[OTHER]["primary"] == "google-vertex"


def test_only_stale_models_are_refetched(tmp_path):
    path = tmp_path / "routing.json"
    r.ensure_routing([MODEL, OTHER], path=path, fetch=two_model_fetcher())
    data = r.load_routing(path)
    data["models"][OTHER]["generated_at"] = "2000-01-01T00:00:00+00:00"
    r.save_routing(data, path)
    calls = []

    def counting(p):
        calls.append(p)
        return two_model_fetcher()(p)

    r.ensure_routing([MODEL, OTHER], path=path, fetch=counting)
    assert f"/models/{OTHER}/endpoints" in calls
    assert f"/models/{MODEL}/endpoints" not in calls


def test_quantized_tag_rejected_even_if_field_unknown():
    eps = [ep("wafer/mxfp4", 900, 0.01, 0.05, quant="unknown"), ep("x/nvfp4", 800, 0.01, 0.05)]
    zdr = {(PERMASLUG, e["tag"]) for e in eps}
    reasons = {c.tag: c.rejected for c in r.build_candidates(eps, zdr, r.RoutingPolicy())}
    assert reasons == {"wafer/mxfp4": "quantized (tag fp4)", "x/nvfp4": "quantized (tag fp4)"}


def test_parallel_refreshes_do_not_race(tmp_path):
    """Many runs refreshing at once must not crash, corrupt, or drop models."""
    import threading

    path = tmp_path / "routing.json"
    calls = []
    errors = []
    base = two_model_fetcher()

    def counting(p):
        calls.append(p)
        return base(p)

    def worker(model):
        try:
            r.ensure_routing([model], path=path, fetch=counting)
        except Exception as exc:  # pragma: no cover - the failure we guard against
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(m,)) for m in [MODEL, OTHER] * 8]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    data = r.load_routing(path)
    assert set(data["models"]) == {MODEL, OTHER}
    # Each model is fetched once: later runs see the refresh made under the lock.
    assert sum(c.startswith("/models/") for c in calls) == 2
    assert not list(tmp_path.glob("*.tmp"))


def test_save_routing_uses_unique_temp_files(tmp_path):
    path = tmp_path / "routing.json"
    r.save_routing({"models": {}}, path)
    r.save_routing({"models": {"a": {}}}, path)
    assert r.load_routing(path) == {"models": {"a": {}}}
    assert not list(tmp_path.glob("*.tmp"))
