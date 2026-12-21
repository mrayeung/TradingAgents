import os

from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from tradingagents.agents.utils.agent_utils import (
    get_global_news,
    get_instrument_context_from_state,
    get_language_instruction,
    get_macro_indicators,
    get_news,
    get_prediction_markets,
)
from tradingagents.agents.utils.analyst_turn import invoke_analyst
from tradingagents.runtime.guardrails import (
    NEWS_MAX_TOOL_CALLS,
    NEWS_TARGET_TOOL_CALLS,
    begin_news_query_cache,
)


def _folded_responsibilities() -> str:
    """Sentiment and Market analyst briefs, absorbed by News when configured.

    The standalone Sentiment Analyst and Market Analyst modules stay in the
    tree. This text is how the research terminal gives News their context
    without scheduling those nodes. Empty when ``news_fold_in`` is absent
    or both switches are off.
    """
    from tradingagents.dataflows.config import get_config

    fold = get_config().get("news_fold_in") or {}
    parts: list[str] = []
    if fold.get("absorb_sentiment"):
        parts.append(
            " You also cover the Sentiment Analyst's brief: retail versus "
            "institutional tone, whether the headlines and prediction-market "
            "odds agree, and any shift in positioning the news implies. Do "
            "not invent social posts; ground the read in get_news and "
            "get_prediction_markets."
        )
    if fold.get("absorb_market"):
        parts.append(
            " You also cover the Market Analyst's brief at the level the "
            "headlines support: the prevailing trend, the levels the story "
            "is reacting to, and whether the macro prints confirm or fight "
            "that tape. This is context for the research memo, not a trade "
            "trigger and not a substitute for the Market Technician's entry "
            "timing later in the handoff."
        )
    return "".join(parts)


def create_news_analyst(llm):
    def news_analyst_node(state):
        prior = state.get("messages") or []
        if not any(getattr(message, "tool_call_id", None) for message in prior):
            begin_news_query_cache()
        current_date = state["trade_date"]
        asset_type = state.get("asset_type", "stock")
        asset_label = "company" if asset_type == "stock" else "asset"
        instrument_context = get_instrument_context_from_state(state)

        tools = [get_news, get_global_news, get_prediction_markets]
        macro_clause = ""
        if os.environ.get("FRED_API_KEY"):
            tools.insert(2, get_macro_indicators)
            macro_clause = (
                " get_macro_indicators(indicator, curr_date, look_back_days) to ground "
                "macro commentary in actual data from FRED (e.g. 'cpi', 'core_pce', "
                "'unemployment', 'fed_funds_rate', '10y_treasury', 'yield_curve'); "
                "call each distinct indicator at most once, and"
            )
        else:
            macro_clause = ""

        search_plan = (
            f" Plan the searches before calling any tool and batch them. "
            f"Stay at or under {NEWS_TARGET_TOOL_CALLS} tool calls for this name. "
            f"The hard cap is {NEWS_MAX_TOOL_CALLS}; treat that as a safety net, not a budget. "
            "Issue one get_news(ticker, start_date, end_date) covering the full past-week "
            "window, not a separate call per day or per headline. Issue one "
            "get_global_news(curr_date, look_back_days, limit) for the same window. "
            "If macro tools are available, fetch only the few indicators the thesis "
            "actually needs, each once. Use get_prediction_markets at most twice, for "
            "distinct topics. Do not repeat a query, a near-duplicate date window, or a "
            "narrow follow-up that the first payload already covers. Identical queries "
            "are deduplicated and still count against the plan. After the planned batch "
            "returns, write the report from that evidence."
        )

        system_message = (
            f"You are a news researcher tasked with analyzing recent news and trends over the past week. Please write a comprehensive report of the current state of the world that is relevant for trading and macroeconomics. Use the available tools: get_news(ticker, start_date, end_date) for {asset_label}-specific news by ticker symbol, get_global_news(curr_date, look_back_days, limit) for broader macroeconomic news,{macro_clause} get_prediction_markets(topic, limit) for live market-implied probabilities of forward-looking events (e.g. 'Fed rate cut', 'recession 2026', geopolitical or sector events). Provide specific, actionable insights with supporting evidence to help traders make informed decisions."
            + search_plan
            + """ Make sure to append a Markdown table at the end of the report to organize key points in the report, organized and easy to read."""
            + _folded_responsibilities()
            + get_language_instruction()
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress."
                    " If you or any other assistant has the FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** or deliverable,"
                    " prefix your response with FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** so the team knows to stop."
                    " You have access to the following tools: {tool_names}."
                    " Today's date is {current_date}; treat it as 'now' for all analysis and tool-call date ranges. {instrument_context}\n"
                    "{system_message}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        result = invoke_analyst(
            llm,
            prompt,
            state["messages"],
            tools,
            max_calls=NEWS_MAX_TOOL_CALLS,
            dedupe_news_queries=True,
        )

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content

        return {
            "messages": [result],
            "news_report": report,
        }

    return news_analyst_node
