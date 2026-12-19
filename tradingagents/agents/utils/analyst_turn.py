"""Shared analyst tool-loop finish.

When the shared guard refuses another tool call, the analyst is invoked once
more with tools unbound and told to write the report from what it already has.
The report field is then not left empty.
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage

from tradingagents.runtime.guardrails import MAX_TOOL_CALLS, tool_loop_stop_reason

FINAL_REPORT_INSTRUCTION = (
    "Tool limit reached. Write the final report from the tool outputs already "
    "gathered. Do not call tools."
)


def invoke_analyst(
    llm,
    prompt,
    messages,
    tools,
    *,
    max_calls: int = MAX_TOOL_CALLS,
    dedupe_news_queries: bool = False,
):
    """Run one analyst turn. A tripped tool guard writes the report with no tools."""
    if tool_loop_stop_reason(
        messages,
        max_calls=max_calls,
        dedupe_news_queries=dedupe_news_queries,
    ):
        note = HumanMessage(content=FINAL_REPORT_INSTRUCTION)
        result = (prompt | llm).invoke(list(messages) + [note])
        if getattr(result, "tool_calls", None):
            result = AIMessage(content=getattr(result, "content", "") or "")
        return result
    return (prompt | llm.bind_tools(tools)).invoke(messages)
