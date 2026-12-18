import warnings
from abc import ABC, abstractmethod
from typing import Any


def truncated_empty(response) -> bool:
    """True when the model stopped at the token cap with no user-facing text.

    A tool call can legitimately have empty content. A ``finish_reason`` of
    ``length`` with neither text nor tool calls means the reasoning budget
    consumed the whole completion.
    """
    if getattr(response, "tool_calls", None):
        return False
    content = getattr(response, "content", "")
    if isinstance(content, str) and content.strip():
        return False
    if isinstance(content, list) and any(
        (isinstance(item, str) and item.strip())
        or (isinstance(item, dict) and str(item.get("text") or "").strip())
        for item in content
    ):
        return False
    meta = getattr(response, "response_metadata", None) or {}
    reason = str(meta.get("finish_reason") or meta.get("stop_reason") or "")
    return reason == "length"


def lower_reasoning_effort(level: str | None) -> str:
    """One step down. ``high`` becomes ``medium``; anything softer becomes ``low``."""
    if str(level or "") in {"high", "xhigh", "max"}:
        return "medium"
    return "low"


def normalize_content(response):
    """Normalize LLM response content to a plain string.

    Multiple providers (OpenAI Responses API, Google Gemini 3) return content
    as a list of typed blocks, e.g. [{'type': 'reasoning', ...}, {'type': 'text', 'text': '...'}].
    Downstream agents expect response.content to be a string. This extracts
    and joins the text blocks, discarding reasoning/metadata blocks.
    """
    content = response.content
    if isinstance(content, list):
        texts = [
            item.get("text", "") if isinstance(item, dict) and item.get("type") == "text"
            else item if isinstance(item, str) else ""
            for item in content
        ]
        response.content = "\n".join(t for t in texts if t)
    return response


class BaseLLMClient(ABC):
    """Abstract base class for LLM clients."""

    def __init__(self, model: str, base_url: str | None = None, **kwargs):
        self.model = model
        self.base_url = base_url
        self.kwargs = kwargs

    def get_provider_name(self) -> str:
        """Return the provider name used in warning messages."""
        provider = getattr(self, "provider", None)
        if provider:
            return str(provider)
        return self.__class__.__name__.removesuffix("Client").lower()

    def warn_if_unknown_model(self) -> None:
        """Warn when the model is outside the known list for the provider."""
        if self.validate_model():
            return

        warnings.warn(
            (
                f"Model '{self.model}' is not in the known model list for "
                f"provider '{self.get_provider_name()}'. Continuing anyway."
            ),
            RuntimeWarning,
            stacklevel=2,
        )

    @abstractmethod
    def get_llm(self) -> Any:
        """Return the configured LLM instance."""
        pass

    @abstractmethod
    def validate_model(self) -> bool:
        """Validate that the model is supported by this client."""
        pass
