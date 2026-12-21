"""Guard the news analyst prompt against tool-signature drift (#1116).

The prompt used to advertise ``get_news(query, ...)`` while the tool takes a
``ticker``, tricking the LLM into hallucinating free-text query calls.
"""
import inspect

import pytest

import tradingagents.agents.analysts.news_analyst as na
from tradingagents.agents.utils.news_data_tools import get_news


@pytest.mark.unit
def test_get_news_takes_ticker_not_query():
    arg_names = set(get_news.args.keys())
    assert "ticker" in arg_names
    assert "query" not in arg_names


@pytest.mark.unit
def test_news_prompt_matches_get_news_signature():
    src = inspect.getsource(na)
    assert "get_news(ticker, start_date, end_date)" in src
    assert "get_news(query" not in src


@pytest.mark.unit
def test_news_prompt_plans_batched_searches_under_eight_calls():
    from tradingagents.runtime.guardrails import NEWS_MAX_TOOL_CALLS, NEWS_TARGET_TOOL_CALLS

    src = inspect.getsource(na)
    assert NEWS_TARGET_TOOL_CALLS == 8
    assert NEWS_MAX_TOOL_CALLS == 15
    assert "NEWS_TARGET_TOOL_CALLS" in src
    assert "NEWS_MAX_TOOL_CALLS" in src
    assert "batch them" in src
    assert "full past-week" in src
    assert "safety net" in src
    assert "deduplicated" in src
    assert "max_calls=NEWS_MAX_TOOL_CALLS" in src
    assert "dedupe_news_queries=True" in src
