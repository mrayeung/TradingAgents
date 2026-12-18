"""Tool node that logs the name, arguments, and return payload or error."""

from __future__ import annotations

from langgraph.prebuilt import ToolNode

from tradingagents.runtime.guardrails import log_tool_call, log_tool_error, log_tool_result


def _explicit_tool_error(error: Exception) -> str:
    name = getattr(error, "tool_name", None) or "tool"
    log_tool_error(name, error)
    return f"Tool error: {error}"


class LoggingToolNode(ToolNode):
    """``ToolNode`` that records every call and surfaces tool failures as text."""

    def __init__(self, tools, *, name: str = "tools", tags: list[str] | None = None):
        super().__init__(tools, name=name, tags=tags, handle_tool_errors=_explicit_tool_error)

    def invoke(self, input, config=None, **kwargs):
        messages = input.get("messages", []) if isinstance(input, dict) else []
        last = messages[-1] if messages else None
        for call in getattr(last, "tool_calls", None) or []:
            name = call.get("name") if isinstance(call, dict) else getattr(call, "name", None)
            args = call.get("args") if isinstance(call, dict) else getattr(call, "args", None)
            log_tool_call(name, args)
        try:
            result = super().invoke(input, config, **kwargs)
        except Exception as exc:
            log_tool_error("tool_node", exc)
            raise
        out = result.get("messages", []) if isinstance(result, dict) else []
        for message in out:
            content = getattr(message, "content", None)
            name = getattr(message, "name", None)
            if isinstance(content, str) and content.startswith("Tool error:"):
                log_tool_error(name, content)
            else:
                log_tool_result(name, content)
        return result
