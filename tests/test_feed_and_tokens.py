"""High-reasoning token retry, feed telemetry, and EODHD secret redaction."""

from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI

from tradingagents.dataflows.eodhd import redact_eodhd_secrets, redact_exception
from tradingagents.dataflows.feed_telemetry import (
    format_feed_summary,
    note_cache_hit,
    note_live_call,
    note_rate_limit_wait,
    reset_feed_telemetry,
)
from tradingagents.llm_clients.base_client import lower_reasoning_effort, truncated_empty
from tradingagents.llm_clients.openai_client import NormalizedChatOpenAI


def test_high_reasoning_empty_length_retries_at_medium(monkeypatch):
    seen = []

    def fake_invoke(self, value, config=None, **kwargs):
        extra = kwargs.get("extra_body") or {}
        seen.append((extra.get("reasoning") or {}).get("effort"))
        if len(seen) == 1:
            return AIMessage(content="", response_metadata={"finish_reason": "length"})
        return AIMessage(content="final report", response_metadata={"finish_reason": "stop"})

    monkeypatch.setattr(ChatOpenAI, "invoke", fake_invoke)
    client = NormalizedChatOpenAI(model="deepseek/deepseek-v4-pro", api_key="test-key")
    client.extra_body = {"reasoning": {"effort": "high", "enabled": True}}
    result = client.invoke("prompt")
    assert seen == [None, "medium"]
    assert result.content == "final report"
    assert lower_reasoning_effort("high") == "medium"
    assert lower_reasoning_effort("medium") == "low"
    assert truncated_empty(AIMessage(content="ok", response_metadata={"finish_reason": "length"})) is False


def test_feed_telemetry_counts_every_feed():
    reset_feed_telemetry()
    note_cache_hit("fred", 4)
    note_live_call("fred", 44)
    note_live_call("finnhub", 2)
    note_live_call("sec_edgar", 2)
    note_live_call("yfinance")
    note_cache_hit("eodhd")
    note_live_call("google_news")
    note_rate_limit_wait(1.5)
    text = format_feed_summary()
    assert "fred cache=4 live=44" in text
    assert "finnhub cache=0 live=2" in text
    assert "sec_edgar cache=0 live=2" in text
    assert "yfinance cache=0 live=1" in text
    assert "google_news cache=0 live=1" in text
    assert "eodhd cache=1 live=0" in text
    assert "rate_limit_wait_s=1.500" in text


def test_eodhd_error_redacts_the_token():
    url = "https://eodhd.com/api/eod/AAPL.US?api_token=super-secret&apikey=other&token=third&fmt=json"
    redacted = redact_eodhd_secrets(url)
    assert "super-secret" not in redacted
    assert "other" not in redacted
    assert "third" not in redacted
    assert "api_token=REDACTED" in redacted
    error = redact_exception(RuntimeError(f"402 for url: {url}"))
    assert "super-secret" not in str(error)
